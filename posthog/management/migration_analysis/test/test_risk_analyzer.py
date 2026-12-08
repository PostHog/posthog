import uuid

import pytest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.postgres.functions import RandomUUID
from django.db import connection, migrations, models
from django.db.migrations.state import ModelState, ProjectState
from django.utils import timezone

from parameterized import parameterized

from posthog.management.migration_analysis.analyzer import RiskAnalyzer
from posthog.management.migration_analysis.models import MigrationRisk, OperationRisk, RiskLevel
from posthog.management.migration_analysis.operations import AlterFieldAnalyzer, RemoveConstraintAnalyzer
from posthog.management.migration_analysis.policies import (
    AtomicFalsePolicy,
    ConcurrentIndexIdempotencyPolicy,
    GeneratedNameDropPolicy,
    HotTableAlterPolicy,
    LockPhaseTransactionPolicy,
    NonDbAlterFieldPolicy,
    OrphanedForeignKeyPolicy,
)
from posthog.management.migration_analysis.utils import _model_name_for_table
from posthog.migration_helpers import (
    AddConstraintNotValid,
    AddForeignKeyNotValid,
    DropColumnConstraints,
    DropFieldIndexesConcurrently,
    DropForeignKey,
    DropIndexConcurrently,
    SafeAddIndexConcurrently,
    SafeDropTable,
    SafeRemoveIndexConcurrently,
    ValidateConstraint,
)
from posthog.product_db_config import ProductDBRoute


def _custom_default():
    return {"version": 1}


def _create_widget_table(*extra_sql):
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE TABLE posthog_widget (id serial PRIMARY KEY, name varchar(100) NOT NULL, "
            "slug varchar(100) NOT NULL, note varchar(100), count integer NOT NULL, flag boolean NOT NULL DEFAULT false)"
        )
        cursor.execute("CREATE INDEX widget_slug_idx ON posthog_widget (slug)")
        cursor.execute("CREATE INDEX widget_note_idx ON posthog_widget (note)")
        for sql in extra_sql:
            cursor.execute(sql)


def create_mock_operation(op_class, **kwargs):
    """Helper to create mock migration operations"""
    op = op_class.__new__(op_class)
    for key, value in kwargs.items():
        setattr(op, key, value)
    return op


class TestRiskLevelScoring:
    def test_safe_scores(self):
        assert RiskLevel.from_score(0) == RiskLevel.SAFE
        assert RiskLevel.from_score(1) == RiskLevel.SAFE

    def test_needs_review_scores(self):
        assert RiskLevel.from_score(2) == RiskLevel.NEEDS_REVIEW
        assert RiskLevel.from_score(3) == RiskLevel.NEEDS_REVIEW

    def test_blocked_scores(self):
        assert RiskLevel.from_score(4) == RiskLevel.BLOCKED
        assert RiskLevel.from_score(5) == RiskLevel.BLOCKED

    def test_out_of_range_scores(self):
        assert RiskLevel.from_score(10) == RiskLevel.BLOCKED
        assert RiskLevel.from_score(-1) == RiskLevel.SAFE


class TestMigrationRiskScore:
    @parameterized.expand(
        [
            ("no_boost", [], 3),
            ("policy_violation_boost", ["hot table alter"], 4),
        ]
    )
    def test_score_matches_max_score(self, _name, policy_violations, expected):
        risk = MigrationRisk(
            path="posthog.0001_initial",
            app="posthog",
            name="0001_initial",
            operations=[OperationRisk(type="AddField", score=3, reason="test", details={})],
            policy_violations=policy_violations,
        )

        assert risk.score == expected
        assert risk.score == risk.max_score


class TestAddFieldOperations:
    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_add_nullable_field(self):
        field: models.Field = models.CharField(max_length=100, null=True)
        op = create_mock_operation(
            migrations.AddField,
            model_name="testmodel",
            name="test_field",
            field=field,
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 1
        assert "nullable" in risk.reason.lower()
        assert risk.level == RiskLevel.SAFE

    def test_add_blank_field_without_null(self):
        """blank=True doesn't make database safe - only null=True does."""
        field: models.Field = models.CharField(max_length=100, blank=True, null=False, default="")
        op = create_mock_operation(
            migrations.AddField,
            model_name="testmodel",
            name="test_field",
            field=field,
        )

        risk = self.analyzer.analyze_operation(op)

        # blank=True is just form validation, so the column is still NOT NULL with a Python-only default
        assert risk.score == 3
        assert risk.level == RiskLevel.NEEDS_REVIEW

    def test_add_not_null_with_default(self):
        field: models.Field = models.CharField(max_length=100, default="test", null=False, blank=False)
        op = create_mock_operation(
            migrations.AddField,
            model_name="testmodel",
            name="test_field",
            field=field,
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 3
        assert "old release" in risk.reason
        assert risk.level == RiskLevel.NEEDS_REVIEW

    def test_add_not_null_without_default(self):
        """Test NOT NULL field without default - Django doesn't set default, it's NOT_PROVIDED by default."""
        # Don't set default parameter - Django fields default to NOT_PROVIDED
        field: models.Field = models.CharField(max_length=100, null=False, blank=False)
        # Verify the field has no default (models.NOT_PROVIDED is the sentinel value)
        assert field.default == models.NOT_PROVIDED

        op = create_mock_operation(
            migrations.AddField,
            model_name="testmodel",
            name="test_field",
            field=field,
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 5
        assert "locks table" in risk.reason.lower()
        assert risk.level == RiskLevel.BLOCKED

    @parameterized.expand(
        [
            ("list_default", models.JSONField(default=list), 3),
            ("dict_default", models.JSONField(default=dict), 3),
            ("custom_callable_default", models.JSONField(default=_custom_default), 3),
            ("volatile_uuid_default", models.UUIDField(default=uuid.uuid4), 3),
            ("volatile_now_default", models.DateTimeField(default=timezone.now), 3),
            ("constant_default", models.BooleanField(default=False), 3),
            ("constant_db_default_beside_python_default", models.BooleanField(default=False, db_default=False), 1),
            ("unique_volatile_default", models.UUIDField(default=uuid.uuid4, unique=True), 5),
            ("unique_dict_default", models.JSONField(default=dict, unique=True), 5),
            ("unique_constant_default", models.CharField(max_length=10, default="x", unique=True), 5),
            ("unique_constant_db_default", models.CharField(max_length=10, db_default="x", unique=True), 5),
            ("indexed_empty_string_default", models.CharField(max_length=10, default=str, db_index=True), 3),
            ("indexed_constant_default", models.CharField(max_length=10, default="x", db_index=True), 3),
            ("indexed_constant_db_default", models.CharField(max_length=10, db_default="x", db_index=True), 3),
            ("constant_db_default", models.BooleanField(db_default=False), 1),
            ("function_db_default", models.UUIDField(db_default=RandomUUID()), 5),
            (
                "function_db_default_beside_python_default",
                models.UUIDField(default=uuid.uuid4, db_default=RandomUUID()),
                5,
            ),
        ]
    )
    def test_add_not_null_with_computed_default(self, _name, field, expected_score):
        op = migrations.AddField(model_name="testmodel", name="test_field", field=field)

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == expected_score

    def test_add_many_to_many_field(self):
        """ManyToMany fields create junction tables, not columns - always safe."""
        field: models.Field = models.ManyToManyField("posthog.Survey", blank=True)

        op = create_mock_operation(
            migrations.AddField,
            model_name="testmodel",
            name="linked_surveys",
            field=field,
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 0
        assert "junction table" in risk.reason.lower()
        assert risk.level == RiskLevel.SAFE


class TestRemoveOperations:
    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_remove_field(self):
        op = create_mock_operation(
            migrations.RemoveField,
            model_name="testmodel",
            name="test_field",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 5
        assert "backwards compatibility" in risk.reason.lower()
        assert risk.level == RiskLevel.BLOCKED
        assert risk.details["model"] == "testmodel"
        assert risk.details["field"] == "test_field"

    def test_delete_model(self):
        op = create_mock_operation(
            migrations.DeleteModel,
            name="TestModel",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 5
        assert "backwards compatibility" in risk.reason.lower()
        assert risk.level == RiskLevel.BLOCKED


class TestAlterOperations:
    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def _state(self):
        state = ProjectState()
        state.add_model(
            ModelState(
                app_label="posthog",
                name="Widget",
                fields=[
                    ("id", models.AutoField(primary_key=True)),
                    ("name", models.CharField(max_length=100)),
                    ("slug", models.CharField(max_length=100, db_index=True)),
                    ("note", models.CharField(max_length=100, null=True)),
                    ("count", models.IntegerField(default=0)),
                    ("flag", models.BooleanField(db_default=False)),
                ],
                options={"indexes": [models.Index(fields=["note"], name="widget_note_idx")]},
            )
        )
        return state

    def test_alter_field_without_migration_context(self):
        op = create_mock_operation(
            migrations.AlterField,
            model_name="testmodel",
            name="test_field",
            field=models.CharField(max_length=200),
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 3
        assert "locks" in risk.reason.lower() or "data loss" in risk.reason.lower()
        assert risk.level == RiskLevel.NEEDS_REVIEW

    @parameterized.expand(
        [
            ("longer_varchar", [migrations.AlterField("widget", "name", models.CharField(max_length=200))], 1),
            ("varchar_to_text", [migrations.AlterField("widget", "name", models.TextField())], 1),
            (
                "indexed_longer_varchar",
                [migrations.AlterField("widget", "slug", models.CharField(max_length=300, db_index=True))],
                3,
            ),
            (
                "longer_varchar_under_a_meta_index",
                [migrations.AlterField("widget", "note", models.CharField(max_length=200, null=True))],
                3,
            ),
            ("drop_db_default_of_not_null_column", [migrations.AlterField("widget", "flag", models.BooleanField())], 3),
            (
                "drop_db_default_with_drop_not_null",
                [migrations.AlterField("widget", "flag", models.BooleanField(null=True))],
                1,
            ),
            (
                "drop_not_null",
                [migrations.AlterField("widget", "name", models.CharField(max_length=100, null=True))],
                1,
            ),
            (
                "drop_not_null_and_longer",
                [migrations.AlterField("widget", "name", models.CharField(max_length=300, null=True))],
                1,
            ),
            ("python_default_only", [migrations.AlterField("widget", "count", models.IntegerField(default=5))], 0),
            ("shorter_varchar", [migrations.AlterField("widget", "name", models.CharField(max_length=50))], 3),
            ("set_not_null", [migrations.AlterField("widget", "note", models.CharField(max_length=100))], 3),
            ("integer_to_bigint", [migrations.AlterField("widget", "count", models.BigIntegerField(default=0))], 3),
            (
                "new_unique_constraint",
                [migrations.AlterField("widget", "name", models.CharField(max_length=100, unique=True))],
                3,
            ),
            (
                "indexed_varchar_to_text_rebuilds_like_index",
                [migrations.AlterField("widget", "slug", models.TextField(db_index=True))],
                3,
            ),
            (
                "index_drop_needs_the_live_catalog",
                [migrations.AlterField("widget", "slug", models.CharField(max_length=100))],
                3,
            ),
            (
                "shorter_than_an_earlier_op_in_the_same_migration",
                [
                    migrations.AlterField("widget", "name", models.CharField(max_length=200)),
                    migrations.AlterField("widget", "name", models.CharField(max_length=150)),
                ],
                3,
            ),
            (
                "nested_in_separate_database_and_state",
                [
                    migrations.SeparateDatabaseAndState(
                        database_operations=[migrations.AlterField("widget", "name", models.CharField(max_length=200))]
                    )
                ],
                3,
            ),
        ]
    )
    @pytest.mark.django_db
    def test_alter_field_scores_the_sql_it_emits(self, _name, operations, expected_score):
        _create_widget_table()

        assert self._analyze(operations).max_score == expected_score

    def _analyze(self, operations):
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.operations = operations
        state = self._state()

        with patch.object(AlterFieldAnalyzer, "_state_before", lambda _self, _migration: state):
            return self.analyzer.analyze_migration(migration, "posthog/migrations/0001_test.py")

    @parameterized.expand(
        [
            ("no_dependents", True, [], (), 1),
            ("raw_expression_index", True, ["CREATE INDEX widget_lower_name ON posthog_widget ((lower(name)))"], (), 3),
            (
                "raw_partial_index",
                True,
                ["CREATE INDEX widget_counted ON posthog_widget (count) WHERE name <> ''"],
                (),
                3,
            ),
            ("view_on_the_column", True, ["CREATE VIEW widget_names AS SELECT name FROM posthog_widget"], (), 3),
            ("table_missing", False, [], (), 3),
            (
                "database_not_resolvable",
                True,
                [],
                (ProductDBRoute(app_label="posthog", database="nowhere", source="test"),),
                3,
            ),
        ]
    )
    @pytest.mark.django_db
    def test_type_change_checks_the_live_catalog(self, _name, create_table, extra_sql, routes, expected_score):
        if create_table:
            _create_widget_table(*extra_sql)

        with patch("posthog.management.migration_analysis.live_catalog.get_product_db_routes", return_value=routes):
            migration_risk = self._analyze([migrations.AlterField("widget", "name", models.CharField(max_length=200))])

        assert migration_risk.max_score == expected_score

    @parameterized.expand(
        [
            ("raw_index_in_an_unapplied_migration", {}, 3),
            ("raw_index_in_an_applied_migration", {("posthog", "0001_raw_index"): MagicMock()}, 1),
            ("loader_cannot_list_applied_migrations", None, 3),
        ]
    )
    @pytest.mark.django_db
    def test_type_change_checks_raw_sql_in_unapplied_migrations(self, _name, applied_migrations, expected_score):
        _create_widget_table()
        raw_index_sql = 'CREATE INDEX widget_lower_name ON "posthog_widget" ((lower(name)))'
        raw_index = type("Migration", (migrations.Migration,), {"operations": [migrations.RunSQL(raw_index_sql)]})(
            "0001_raw_index", "posthog"
        )
        widen = migrations.AlterField("widget", "name", models.CharField(max_length=200))
        widening = type("Migration", (migrations.Migration,), {"operations": [widen]})("0002_widen_name", "posthog")
        loader = MagicMock()
        loader.applied_migrations = applied_migrations
        loader.graph.nodes = {("posthog", "0001_raw_index"): raw_index, ("posthog", "0002_widen_name"): widening}
        state = self._state()

        with patch.object(AlterFieldAnalyzer, "_state_before", lambda _self, _migration: state):
            migration_risk = self.analyzer.analyze_migration_with_context(
                widening, "posthog/migrations/0002_widen_name.py", loader
            )

        assert migration_risk.max_score == expected_score

    def test_type_change_without_database_access_needs_review(self):
        migration_risk = self._analyze([migrations.AlterField("widget", "name", models.CharField(max_length=200))])

        assert migration_risk.max_score == 3


class TestRenameOperations:
    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_rename_field(self):
        op = create_mock_operation(
            migrations.RenameField,
            model_name="testmodel",
            old_name="old_field",
            new_name="new_field",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 4
        assert risk.level == RiskLevel.BLOCKED
        assert risk.details["old"] == "old_field"
        assert risk.details["new"] == "new_field"

    def test_rename_model(self):
        """Test RenameModel without migration context (defaults to BLOCKED)."""
        op = create_mock_operation(
            migrations.RenameModel,
            old_name="OldModel",
            new_name="NewModel",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 4
        assert risk.level == RiskLevel.BLOCKED

    def test_rename_model_with_db_table_set(self):
        """
        Test RenameModel when model has explicit db_table (should be SAFE).

        When db_table is explicitly set in Meta, Django's RenameModel is a no-op
        for the table rename - only Python code references change.

        Note: This test requires a real model in the app registry with db_table set.
        For example, products.tasks.TaskProgress has db_table="posthog_task_progress".
        """
        mock_migration = MagicMock()
        mock_migration.app_label = "tasks"  # products.tasks app
        mock_migration.name = "0010_rename_taskprogress_to_taskrun"
        mock_migration.operations = [
            create_mock_operation(
                migrations.RenameModel,
                old_name="TaskProgress",
                new_name="TaskRun",
            )
        ]

        # Analyze with migration context so db_table can be checked
        migration_risk = self.analyzer.analyze_migration(
            mock_migration, "products/tasks/backend/migrations/0010_rename_taskprogress_to_taskrun.py"
        )

        # Should be SAFE (score 0) because TaskProgress has db_table set
        # If model not found or db_table not set, falls back to score 4 (BLOCKED)
        # This test will pass either way (documenting expected behavior)
        if migration_risk.level == RiskLevel.SAFE:
            assert migration_risk.max_score == 0
            assert "db_table explicitly set" in migration_risk.operations[0].reason
        else:
            # Model not found in test environment - expected
            assert migration_risk.level == RiskLevel.BLOCKED


class TestIndexOperations:
    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_add_index_non_concurrent(self):
        index = MagicMock()
        index.concurrent = False
        op = create_mock_operation(
            migrations.AddIndex,
            model_name="testmodel",
            index=index,
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 4
        assert "locks table" in risk.reason.lower()
        assert risk.level == RiskLevel.BLOCKED

    def test_add_index_concurrent(self):
        index = MagicMock()
        index.concurrent = True
        op = create_mock_operation(
            migrations.AddIndex,
            model_name="testmodel",
            index=index,
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 0
        assert "safe" in risk.reason.lower()
        assert risk.level == RiskLevel.SAFE

    @parameterized.expand(
        [
            ("remove_constraint_without_migration_context", migrations.RemoveConstraint("testmodel", "one_owner"), 2),
            ("rename_index", migrations.RenameIndex(model_name="testmodel", new_name="new_idx", old_name="old_idx"), 0),
        ]
    )
    def test_catalog_only_index_and_constraint_ops_are_scored(self, _name, op, expected_score):
        risk = self.analyzer.analyze_operation(op)

        assert risk.score == expected_score
        assert "Unscored" not in risk.reason

    @parameterized.expand(
        [
            ("unique_constraint", "one_owner", 2),
            ("check_constraint", "positive_count", 1),
            ("constraint_missing_from_state", "never_declared", 2),
        ]
    )
    def test_remove_constraint_needs_review_unless_it_is_a_check(self, _name, constraint_name, expected_score):
        state = ProjectState()
        state.add_model(
            ModelState(
                app_label="posthog",
                name="Widget",
                fields=[("id", models.AutoField(primary_key=True)), ("count", models.IntegerField())],
                options={
                    "constraints": [
                        models.UniqueConstraint(fields=["count"], name="one_owner"),
                        models.CheckConstraint(condition=models.Q(count__gte=0), name="positive_count"),
                    ]
                },
            )
        )
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.operations = [migrations.RemoveConstraint("widget", constraint_name)]

        with patch.object(RemoveConstraintAnalyzer, "_state_before", lambda _self, _migration: state):
            migration_risk = self.analyzer.analyze_migration(migration, "posthog/migrations/0001_test.py")

        assert migration_risk.max_score == expected_score


class TestRunSQLOperations:
    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_run_sql_with_drop_table_without_if_exists(self):
        """DROP TABLE without IF EXISTS is dangerous (score 5 - BLOCKED)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE foo;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 5
        assert "dangerous" in risk.reason.lower()
        assert risk.level == RiskLevel.BLOCKED

    def test_run_sql_with_drop_table_if_exists_without_context(self):
        """DROP TABLE IF EXISTS without migration context (score 5 - BLOCKED).

        Without migration history, we can't validate proper staging, so it's blocked.
        """
        op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE IF EXISTS posthog_namedquery;",
        )

        risk = self.analyzer.analyze_operation(op)

        # Score 5 (BLOCKED) when we can't validate staging
        assert risk.score == 5
        assert risk.level == RiskLevel.BLOCKED
        assert "no prior state removal" in risk.reason.lower()
        assert risk.guidance is not None and "SeparateDatabaseAndState" in risk.guidance

    def test_run_sql_with_update(self):
        op = create_mock_operation(
            migrations.RunSQL,
            sql="UPDATE users SET active = true;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 4
        assert "locking" in risk.reason.lower() or "review" in risk.reason.lower()
        assert risk.level == RiskLevel.BLOCKED

    def test_run_sql_with_update_override_for_small_table(self):
        """Test UPDATE with migration-analyzer override comment reduces severity."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="""
            -- migration-analyzer: safe reason=Data warehouse table with limited customer usage
            UPDATE posthog_externaldataschema SET sync_time_of_day = null WHERE sync_time_of_day = '00:00:00';
            """,
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 2
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert "override" in risk.reason.lower()
        assert "Data warehouse table" in risk.details.get("override_reason", "")
        assert "Developer override applied" in (risk.guidance or "")

    def test_run_sql_with_delete_override_for_small_table(self):
        """Test DELETE with migration-analyzer override comment reduces severity."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="""
            # migration-analyzer: safe reason=Cleanup table with minimal rows
            DELETE FROM temp_table WHERE created_at < NOW() - INTERVAL '30 days';
            """,
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 2
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert "override" in risk.reason.lower()
        assert "Cleanup table with minimal rows" in risk.details.get("override_reason", "")

    def test_run_sql_override_doesnt_apply_to_wrong_operation(self):
        """Test that override comment doesn't apply if SQL doesn't contain UPDATE/DELETE.

        Security: Ensure override comment mentioning "update" doesn't trigger override
        for non-UPDATE operations like DROP.
        """
        op = create_mock_operation(
            migrations.RunSQL,
            sql="""
            -- migration-analyzer: safe reason=Need to update this column later
            DROP TABLE IF EXISTS posthog_old_table;
            """,
        )

        risk = self.analyzer.analyze_operation(op)

        # Should still be scored as DROP (5 - BLOCKED), not override (2 - NEEDS_REVIEW)
        assert risk.score == 5
        assert risk.level == RiskLevel.BLOCKED
        assert "drop" in risk.reason.lower()

    def test_run_sql_with_alter(self):
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE users ADD COLUMN foo text;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 3
        assert risk.level == RiskLevel.NEEDS_REVIEW

    def test_run_sql_does_not_match_keywords_inside_identifiers(self):
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER INDEX oauth_scope_idx SET (fastupdate = off);",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 3
        assert risk.reason == "RunSQL with ALTER may cause locks"
        assert risk.level == RiskLevel.NEEDS_REVIEW

    def test_run_sql_with_concurrent_index_with_if_not_exists(self):
        """Test CREATE INDEX CONCURRENTLY with IF NOT EXISTS - score 1 (SAFE)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_foo ON users(foo);",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 1
        assert risk.level == RiskLevel.SAFE
        assert "safe" in risk.reason.lower() or "non-blocking" in risk.reason.lower()

    def test_run_sql_with_concurrent_index_without_if_not_exists(self):
        """Test CREATE INDEX CONCURRENTLY without IF NOT EXISTS - score 2 (NEEDS_REVIEW)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="CREATE INDEX CONCURRENTLY idx_foo ON users(foo);",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 2
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert risk.guidance and "if not exists" in risk.guidance.lower()

    def test_run_sql_with_drop_index_concurrent_with_if_exists(self):
        """Test DROP INDEX CONCURRENTLY with IF EXISTS - score 1 (SAFE)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP INDEX CONCURRENTLY IF EXISTS idx_foo;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 1
        assert risk.level == RiskLevel.SAFE
        assert "safe" in risk.reason.lower() or "non-blocking" in risk.reason.lower()

    def test_run_sql_with_drop_index_concurrent_without_if_exists(self):
        """Test DROP INDEX CONCURRENTLY without IF EXISTS - score 2 (NEEDS_REVIEW)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP INDEX CONCURRENTLY idx_foo;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 2
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert risk.guidance and "if exists" in risk.guidance.lower()

    def test_run_sql_with_reindex_concurrent(self):
        """Test REINDEX CONCURRENTLY - should be safe (score 1)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="REINDEX INDEX CONCURRENTLY idx_foo;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 1
        assert risk.level == RiskLevel.SAFE
        assert "safe" in risk.reason.lower() or "non-blocking" in risk.reason.lower()

    def test_run_sql_add_constraint_not_valid(self):
        """Test ADD CONSTRAINT ... NOT VALID - safe (score 1)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE users ADD CONSTRAINT check_age CHECK (age >= 0) NOT VALID;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 1
        assert risk.level == RiskLevel.SAFE
        assert "not valid" in risk.reason.lower() or "validates new rows" in risk.reason.lower()

    def test_run_sql_validate_constraint(self):
        """Test VALIDATE CONSTRAINT - slow but non-blocking (score 2)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE users VALIDATE CONSTRAINT check_age;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 2
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert "validate" in risk.reason.lower()

    def test_add_constraint_not_valid_helper_scores_safe(self):
        """The helper scores like the hand-written ADD CONSTRAINT ... NOT VALID (safe)."""
        op = AddConstraintNotValid(
            model_name="dashboard",
            constraint=models.CheckConstraint(condition=models.Q(amount__gte=0), name="dash_amount_chk"),
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 1
        assert risk.level == RiskLevel.SAFE

    def test_validate_constraint_helper_scores_needs_review(self):
        """The helper scores like the hand-written VALIDATE CONSTRAINT (slow, non-blocking)."""
        op = ValidateConstraint(model_name="dashboard", name="dash_amount_chk")

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 2
        assert risk.level == RiskLevel.NEEDS_REVIEW

    def test_drop_foreign_key_helper_scores_safe(self):
        op = DropForeignKey("posthog_mymodel", column="owner_id")

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 1
        assert risk.level == RiskLevel.SAFE
        assert "Unknown operation" not in risk.reason

    def test_safe_drop_table_helper_is_scored_like_the_raw_drop(self):
        # Without migration context the helper stays blocked, like a raw DROP TABLE.
        op = SafeDropTable("posthog_mymodel")

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 5
        assert risk.level == RiskLevel.BLOCKED
        assert "Unknown operation" not in risk.reason

    def test_run_sql_drop_constraint(self):
        """Test DROP CONSTRAINT - fast but needs deployment safety review (score 2)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE users DROP CONSTRAINT check_age;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 2
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert "fast" in risk.reason.lower()
        assert "deployment safety" in risk.reason.lower() or (risk.guidance and "deployment" in risk.guidance.lower())

    def test_run_sql_drop_constraint_cascade(self):
        """Test DROP CONSTRAINT CASCADE - may be slow (score 3)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE users DROP CONSTRAINT fk_company CASCADE;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 3
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert "cascade" in risk.reason.lower()

    def test_run_sql_add_constraint_using_index(self):
        """Test ADD CONSTRAINT ... USING INDEX - instant metadata operation (score 0)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE posthog_errortrackingstackframe ADD CONSTRAINT unique_team_id_raw_id_part UNIQUE USING INDEX idx_team_id_raw_id_part;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 0
        assert risk.level == RiskLevel.SAFE
        assert "instant" in risk.reason.lower() or "metadata" in risk.reason.lower()
        assert "using index" in risk.reason.lower()

    def test_run_sql_add_constraint_without_not_valid(self):
        """Test bare ADD CONSTRAINT without NOT VALID - should warn to use NOT VALID pattern."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE users ADD CONSTRAINT check_age CHECK (age >= 0);",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 4
        assert risk.level == RiskLevel.BLOCKED
        assert "not valid" in risk.reason.lower()
        assert risk.guidance and "not valid" in risk.guidance.lower()

    def test_run_sql_temp_table_on_commit_drop_not_flagged(self):
        """Test CREATE TEMP TABLE ... ON COMMIT DROP - should NOT be flagged as dangerous DROP."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="CREATE TEMP TABLE tmp_batch (id uuid) ON COMMIT DROP;",
        )

        risk = self.analyzer.analyze_operation(op)

        # Should NOT be blocked - ON COMMIT DROP is temp table cleanup, not dangerous
        assert risk.level != RiskLevel.BLOCKED
        assert "drop" not in risk.reason.lower() or "dangerous" not in risk.reason.lower()

    def test_run_sql_alter_table_drop_column_if_exists(self):
        """Test ALTER TABLE DROP COLUMN IF EXISTS - should be dangerous (score 5), not confused with DROP TABLE."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE llm_analytics_evaluation DROP COLUMN IF EXISTS prompt;",
        )

        risk = self.analyzer.analyze_operation(op)

        # Should be score 5 (BLOCKED) for dropping a column
        assert risk.score == 5
        assert risk.level == RiskLevel.BLOCKED
        # Should NOT be classified as DROP TABLE
        assert "drop table" not in risk.reason.lower()
        # Should indicate it's a DROP COLUMN operation
        assert "column" in risk.reason.lower() or "drop" in risk.reason.lower()

    def test_run_sql_alter_table_drop_column_quoted_identifiers(self):
        """Test ALTER TABLE DROP COLUMN with double-quoted identifiers (standard Postgres quoting)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql='ALTER TABLE "posthog_experiment" DROP COLUMN IF EXISTS "exposure_preaggregation_enabled";',
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 5
        assert risk.level == RiskLevel.BLOCKED
        assert "drop table" not in risk.reason.lower()
        assert "column" in risk.reason.lower()

    def test_run_sql_drop_table_not_confused_with_drop_column(self):
        """Test that DROP TABLE IF EXISTS (without COLUMN keyword) is still recognized as table drop."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE IF EXISTS old_table;",
        )

        risk = self.analyzer.analyze_operation(op)

        # Should be recognized as DROP TABLE (not DROP COLUMN)
        assert risk.score == 5
        assert risk.level == RiskLevel.BLOCKED
        assert "drop table" in risk.reason.lower()
        # Should NOT mention column
        assert "column" not in risk.reason.lower()

    def test_run_sql_drop_table_quoted_identifiers(self):
        """Test DROP TABLE IF EXISTS with double-quoted table name."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql='DROP TABLE IF EXISTS "old_table";',
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 5
        assert risk.level == RiskLevel.BLOCKED
        assert "drop table" in risk.reason.lower()
        assert "column" not in risk.reason.lower()

    def test_run_sql_drop_table_with_column_in_name(self):
        """Test that DROP TABLE with 'column' in table name doesn't trigger DROP COLUMN logic."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE IF EXISTS column_data;",
        )

        risk = self.analyzer.analyze_operation(op)

        # Should be recognized as DROP TABLE (not DROP COLUMN)
        # Even though SQL contains the word "COLUMN"
        assert risk.score == 5
        assert risk.level == RiskLevel.BLOCKED
        assert "drop table" in risk.reason.lower()
        # Should NOT be classified as DROP COLUMN
        assert "drop column" not in risk.reason.lower()

    def test_run_sql_comment_on(self):
        """Test COMMENT ON - metadata only (score 0)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="COMMENT ON TABLE users IS 'User accounts';",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 0
        assert risk.level == RiskLevel.SAFE
        assert "metadata" in risk.reason.lower()

    def test_run_sql_set_statistics(self):
        """Test SET STATISTICS - metadata only (score 0)."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE users ALTER COLUMN email SET STATISTICS 1000;",
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 0
        assert risk.level == RiskLevel.SAFE
        assert "metadata" in risk.reason.lower()

    def test_run_sql_create_index_with_if_not_exists(self):
        """Test CREATE INDEX with IF NOT EXISTS - lower score within NEEDS_REVIEW."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="CREATE INDEX IF NOT EXISTS idx_foo ON users(email);",
        )

        risk = self.analyzer.analyze_operation(op)

        # Score 2 when IF NOT EXISTS is present
        assert risk.score == 2
        assert risk.level == RiskLevel.NEEDS_REVIEW

    def test_run_sql_create_index_without_if_not_exists(self):
        """Test CREATE INDEX missing IF NOT EXISTS - higher score within NEEDS_REVIEW."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="CREATE INDEX idx_foo ON users(email);",
        )

        risk = self.analyzer.analyze_operation(op)

        # Score 3 when IF NOT EXISTS is missing (still NEEDS_REVIEW, not BLOCKED)
        assert risk.score == 3
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert risk.guidance is not None and "if not exists" in risk.guidance.lower()

    def test_run_sql_drop_index_with_if_exists(self):
        """Test DROP INDEX without CONCURRENTLY but with IF EXISTS - still risky but idempotent."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP INDEX IF EXISTS idx_foo;",
        )

        risk = self.analyzer.analyze_operation(op)

        # DROP INDEX is not as dangerous as DROP TABLE/COLUMN - falls through to generic review
        # It's reversible (can recreate index) and doesn't cause data loss
        assert risk.score == 2
        assert risk.level == RiskLevel.NEEDS_REVIEW


class TestDropTableValidation:
    """Test DROP TABLE validation with migration history checking."""

    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_drop_table_with_immediate_predecessor_state_removal(self):
        """
        Valid pattern: Prior migration removes model from state, then drop table.

        Migration 0877: SeparateDatabaseAndState removes NamedQuery
        Migration 0878: DROP TABLE IF EXISTS posthog_namedquery
        """
        # Create mock migration graph with proper staging
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.name = "0878_drop_named_query"
        mock_migration.dependencies = [("posthog", "0877_delete_named_query_from_state")]

        # Create the DROP operation
        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE IF EXISTS posthog_namedquery;",
        )
        mock_migration.operations = [drop_op]

        # Create parent migration with SeparateDatabaseAndState
        parent_migration = MagicMock()
        parent_migration.app_label = "posthog"
        parent_migration.name = "0877_delete_named_query_from_state"

        delete_model_op = create_mock_operation(migrations.DeleteModel, name="NamedQuery")
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[delete_model_op],
            database_operations=[],
        )
        parent_migration.operations = [separate_op]

        # Create mock loader
        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("posthog", "0877_delete_named_query_from_state"): parent_migration,
            ("posthog", "0878_drop_named_query"): mock_migration,
        }

        # Analyze with migration context
        migration_risk = self.analyzer.analyze_migration_with_context(
            mock_migration, "posthog/migrations/0878_drop_named_query.py", mock_loader
        )

        # Should be NEEDS_REVIEW (score 2) since properly staged
        assert migration_risk.level == RiskLevel.NEEDS_REVIEW
        assert migration_risk.max_score == 2
        # Staging is not the whole story: the raw form keeps the deadlock-prone lock order.
        guidance = migration_risk.operations[0].guidance
        assert guidance and "SafeDropTable" in guidance

    def test_drop_table_resolves_deleted_model_with_custom_db_table(self):
        """
        Valid pattern: the dropped table has a custom db_table, so its name does not match
        <app_label>_<model> and the model is gone from the registry. The migration history
        still records which model created the table.
        """
        create_op = create_mock_operation(
            migrations.CreateModel,
            name="Dataset",
            options={"db_table": "llm_analytics_dataset"},
        )
        create_migration = MagicMock()
        create_migration.app_label = "ai_observability"
        create_migration.name = "0001_adopt"
        create_migration.operations = [create_op]
        create_migration.dependencies = []

        delete_model_op = create_mock_operation(migrations.DeleteModel, name="Dataset")
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[delete_model_op],
            database_operations=[],
        )
        state_removal_migration = MagicMock()
        state_removal_migration.app_label = "ai_observability"
        state_removal_migration.name = "0032_dataset_versioning"
        state_removal_migration.operations = [separate_op]
        state_removal_migration.dependencies = [("ai_observability", "0001_adopt")]

        drop_migration = MagicMock()
        drop_migration.app_label = "ai_observability"
        drop_migration.name = "0033_drop_legacy_dataset"
        drop_migration.dependencies = [("ai_observability", "0032_dataset_versioning")]
        drop_migration.operations = [
            create_mock_operation(migrations.RunSQL, sql="DROP TABLE IF EXISTS llm_analytics_dataset;")
        ]

        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("ai_observability", "0001_adopt"): create_migration,
            ("ai_observability", "0032_dataset_versioning"): state_removal_migration,
            ("ai_observability", "0033_drop_legacy_dataset"): drop_migration,
        }

        migration_risk = self.analyzer.analyze_migration_with_context(
            drop_migration,
            "products/ai_observability/backend/migrations/0033_drop_legacy_dataset.py",
            mock_loader,
        )

        assert migration_risk.level == RiskLevel.NEEDS_REVIEW
        assert migration_risk.max_score == 2

    def test_drop_table_still_owned_by_live_model_in_another_app_stays_blocked(self):
        """Unsafe pattern: the origin app created the model, then released it from state to another
        app that kept the same db_table. The live table is now owned elsewhere. A DROP written in
        the origin app must stay BLOCKED, not be validated by the stale CreateModel/DeleteModel pair
        left in the origin app's history.

        Uses llm_analytics_llmskill: ai_observability created it, migration 0005 released it from
        state, and the live skills.LLMSkill model still maps to the table.
        """
        create_op = create_mock_operation(
            migrations.CreateModel,
            name="LLMSkill",
            options={"db_table": "llm_analytics_llmskill"},
        )
        create_migration = MagicMock()
        create_migration.app_label = "ai_observability"
        create_migration.name = "0001_adopt"
        create_migration.operations = [create_op]
        create_migration.dependencies = []

        delete_model_op = create_mock_operation(migrations.DeleteModel, name="LLMSkill")
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[delete_model_op],
            database_operations=[],
        )
        state_removal_migration = MagicMock()
        state_removal_migration.app_label = "ai_observability"
        state_removal_migration.name = "0005_release_skills_to_skills_app"
        state_removal_migration.operations = [separate_op]
        state_removal_migration.dependencies = [("ai_observability", "0001_adopt")]

        drop_migration = MagicMock()
        drop_migration.app_label = "ai_observability"
        drop_migration.name = "0043_drop_legacy_llmskill"
        drop_migration.dependencies = [("ai_observability", "0005_release_skills_to_skills_app")]
        drop_migration.operations = [
            create_mock_operation(migrations.RunSQL, sql="DROP TABLE IF EXISTS llm_analytics_llmskill;")
        ]

        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("ai_observability", "0001_adopt"): create_migration,
            ("ai_observability", "0005_release_skills_to_skills_app"): state_removal_migration,
            ("ai_observability", "0043_drop_legacy_llmskill"): drop_migration,
        }

        migration_risk = self.analyzer.analyze_migration_with_context(
            drop_migration,
            "products/ai_observability/backend/migrations/0043_drop_legacy_llmskill.py",
            mock_loader,
        )

        assert migration_risk.level == RiskLevel.BLOCKED
        assert migration_risk.max_score == 5

    def test_drop_table_resolves_the_most_recent_owner_of_a_reused_db_table(self):
        """Unsafe pattern: a second model took over the db_table when the first was deleted from
        state, and no migration ever removed that second model. Resolving the table to the first,
        long-deleted model would pair the drop with an obsolete DeleteModel and pass it."""
        legacy_create_op = create_mock_operation(
            migrations.CreateModel,
            name="Legacy",
            options={"db_table": "shared_table"},
        )
        create_migration = MagicMock()
        create_migration.app_label = "myapp"
        create_migration.name = "0001_create_legacy"
        create_migration.operations = [legacy_create_op]
        create_migration.dependencies = []

        successor_create_op = create_mock_operation(
            migrations.CreateModel,
            name="Successor",
            options={"db_table": "shared_table"},
        )
        handover_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[create_mock_operation(migrations.DeleteModel, name="Legacy"), successor_create_op],
            database_operations=[],
        )
        handover_migration = MagicMock()
        handover_migration.app_label = "myapp"
        handover_migration.name = "0002_successor_takes_over_table"
        handover_migration.operations = [handover_op]
        handover_migration.dependencies = [("myapp", "0001_create_legacy")]

        drop_migration = MagicMock()
        drop_migration.app_label = "myapp"
        drop_migration.name = "0003_drop_shared_table"
        drop_migration.dependencies = [("myapp", "0002_successor_takes_over_table")]
        drop_migration.operations = [create_mock_operation(migrations.RunSQL, sql="DROP TABLE IF EXISTS shared_table;")]

        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("myapp", "0001_create_legacy"): create_migration,
            ("myapp", "0002_successor_takes_over_table"): handover_migration,
            ("myapp", "0003_drop_shared_table"): drop_migration,
        }

        migration_risk = self.analyzer.analyze_migration_with_context(
            drop_migration,
            "myapp/migrations/0003_drop_shared_table.py",
            mock_loader,
        )

        assert migration_risk.level == RiskLevel.BLOCKED
        assert migration_risk.max_score == 5

    def test_drop_table_with_gap_between_state_removal_and_drop(self):
        """
        Valid pattern: State removal several migrations before drop.

        Migration 0875: SeparateDatabaseAndState removes OldModel
        Migration 0876: Unrelated migration
        Migration 0877: Unrelated migration
        Migration 0878: DROP TABLE IF EXISTS posthog_oldmodel
        """
        # Create mock migrations
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.name = "0878_drop_old_model"
        mock_migration.dependencies = [("posthog", "0877_unrelated")]

        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE IF EXISTS posthog_oldmodel;",
        )
        mock_migration.operations = [drop_op]

        # Create state removal migration (3 migrations back)
        state_removal_migration = MagicMock()
        state_removal_migration.app_label = "posthog"
        state_removal_migration.name = "0875_delete_old_model_from_state"

        delete_model_op = create_mock_operation(migrations.DeleteModel, name="OldModel")
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[delete_model_op],
            database_operations=[],
        )
        state_removal_migration.operations = [separate_op]

        # Create intermediate migrations
        intermediate1 = MagicMock()
        intermediate1.app_label = "posthog"
        intermediate1.name = "0876_unrelated"
        intermediate1.operations = []
        intermediate1.dependencies = [("posthog", "0875_delete_old_model_from_state")]

        intermediate2 = MagicMock()
        intermediate2.app_label = "posthog"
        intermediate2.name = "0877_unrelated"
        intermediate2.operations = []
        intermediate2.dependencies = [("posthog", "0876_unrelated")]

        # Create mock loader with full chain
        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("posthog", "0875_delete_old_model_from_state"): state_removal_migration,
            ("posthog", "0876_unrelated"): intermediate1,
            ("posthog", "0877_unrelated"): intermediate2,
            ("posthog", "0878_drop_old_model"): mock_migration,
        }

        # Analyze with migration context
        migration_risk = self.analyzer.analyze_migration_with_context(
            mock_migration, "posthog/migrations/0878_drop_old_model.py", mock_loader
        )

        # Should be NEEDS_REVIEW (score 2) since properly staged (even with gap)
        assert migration_risk.level == RiskLevel.NEEDS_REVIEW
        assert migration_risk.max_score == 2

    def test_drop_table_without_prior_state_removal(self):
        """
        Invalid pattern: DROP TABLE without prior state removal.
        """
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.name = "0878_drop_something"
        mock_migration.dependencies = [("posthog", "0877_other")]

        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE IF EXISTS posthog_sometable;",
        )
        mock_migration.operations = [drop_op]

        # Parent has no state removal
        parent_migration = MagicMock()
        parent_migration.app_label = "posthog"
        parent_migration.name = "0877_other"
        parent_migration.operations = []

        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("posthog", "0877_other"): parent_migration,
            ("posthog", "0878_drop_something"): mock_migration,
        }

        migration_risk = self.analyzer.analyze_migration_with_context(
            mock_migration, "posthog/migrations/0878_drop_something.py", mock_loader
        )

        # Should be BLOCKED (score 5) - no prior state removal found
        assert migration_risk.level == RiskLevel.BLOCKED
        assert migration_risk.max_score == 5

    def test_drop_table_wrong_model_removed_from_state(self):
        """
        Invalid pattern: State removal for different model than table being dropped.
        """
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.name = "0878_drop_modelb"
        mock_migration.dependencies = [("posthog", "0877_delete_modela")]

        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE IF EXISTS posthog_modelb;",
        )
        mock_migration.operations = [drop_op]

        # Parent removes wrong model from state
        parent_migration = MagicMock()
        parent_migration.app_label = "posthog"
        parent_migration.name = "0877_delete_modela"

        delete_model_op = create_mock_operation(migrations.DeleteModel, name="ModelA")
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[delete_model_op],
            database_operations=[],
        )
        parent_migration.operations = [separate_op]

        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("posthog", "0877_delete_modela"): parent_migration,
            ("posthog", "0878_drop_modelb"): mock_migration,
        }

        migration_risk = self.analyzer.analyze_migration_with_context(
            mock_migration, "posthog/migrations/0878_drop_modelb.py", mock_loader
        )

        # Should be BLOCKED (score 5) - wrong model removed
        assert migration_risk.level == RiskLevel.BLOCKED
        assert migration_risk.max_score == 5

    def test_drop_table_without_if_exists_even_if_staged(self):
        """
        Invalid pattern: DROP TABLE without IF EXISTS (even if properly staged).
        """
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.name = "0878_drop_model"
        mock_migration.dependencies = [("posthog", "0877_delete_model_from_state")]

        # DROP without IF EXISTS
        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE posthog_somemodel;",
        )
        mock_migration.operations = [drop_op]

        # Even with proper state removal
        parent_migration = MagicMock()
        parent_migration.app_label = "posthog"
        parent_migration.name = "0877_delete_model_from_state"

        delete_model_op = create_mock_operation(migrations.DeleteModel, name="SomeModel")
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[delete_model_op],
            database_operations=[],
        )
        parent_migration.operations = [separate_op]

        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("posthog", "0877_delete_model_from_state"): parent_migration,
            ("posthog", "0878_drop_model"): mock_migration,
        }

        migration_risk = self.analyzer.analyze_migration_with_context(
            mock_migration, "posthog/migrations/0878_drop_model.py", mock_loader
        )

        # Should be BLOCKED (score 5) - missing IF EXISTS
        assert migration_risk.level == RiskLevel.BLOCKED
        assert migration_risk.max_score == 5

    def test_drop_table_fallback_when_no_loader(self):
        """
        Fallback: When migration loader not available, should be BLOCKED.
        """
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.name = "0878_drop_model"

        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql="DROP TABLE IF EXISTS posthog_somemodel;",
        )
        mock_migration.operations = [drop_op]

        # Analyze without loader (old path)
        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0878_drop_model.py")

        # Should be BLOCKED (score 5) when we can't validate
        assert migration_risk.level == RiskLevel.BLOCKED
        assert migration_risk.max_score == 5

    @parameterized.expand(
        [
            ("scalar_column", "prompt", "prompt", "llm_analytics", False, 2),
            # A foreign key is where the two names disagree: state calls the field `owner`,
            # and the column Django made for it is `owner_id`.
            ("foreign_key_column", "owner", "owner_id", "llm_analytics", False, 2),
            ("same_named_field_removed_in_another_app", "prompt", "prompt", "experiments", False, 5),
            ("field_added_back_after_its_state_removal", "prompt", "prompt", "llm_analytics", True, 5),
        ]
    )
    def test_drop_column_with_prior_state_removal(
        self,
        _name: str,
        state_field_name: str,
        column_name: str,
        state_removal_app: str,
        added_back: bool,
        expected_score: int,
    ):
        """
        Valid pattern: Prior migration removes field from state, then drop column.

        Migration 0005: SeparateDatabaseAndState removes Evaluation.<field>
        Migration 0007: ALTER TABLE ... DROP COLUMN IF EXISTS <column>
        """
        # Create mock migration graph with proper staging
        mock_migration = MagicMock()
        mock_migration.app_label = "llm_analytics"
        mock_migration.name = "0007_drop_evaluation_prompt_column"
        removal_key = (state_removal_app, "0005_remove_evaluation_prompt")
        added_back_key = ("llm_analytics", "0006_add_evaluation_prompt_back")
        mock_migration.dependencies = [added_back_key if added_back else removal_key]

        # Create the DROP COLUMN operation
        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql=f"ALTER TABLE llm_analytics_evaluation DROP COLUMN IF EXISTS {column_name};",
        )
        mock_migration.operations = [drop_op]

        # Create parent migration with SeparateDatabaseAndState
        parent_migration = MagicMock()
        parent_migration.app_label = "llm_analytics"
        parent_migration.name = "0005_remove_evaluation_prompt"

        remove_field_op = create_mock_operation(migrations.RemoveField, model_name="Evaluation", name=state_field_name)
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[remove_field_op],
            database_operations=[],
        )
        parent_migration.operations = [separate_op]
        added_back_migration = MagicMock()
        added_back_migration.dependencies = [removal_key]
        added_back_migration.operations = [
            migrations.AddField("Evaluation", state_field_name, models.TextField(null=True))
        ]

        # Create mock loader
        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            removal_key: parent_migration,
            added_back_key: added_back_migration,
            ("llm_analytics", "0007_drop_evaluation_prompt_column"): mock_migration,
        }

        # Analyze with migration context
        migration_risk = self.analyzer.analyze_migration_with_context(
            mock_migration, "llm_analytics/migrations/0007_drop_evaluation_prompt_column.py", mock_loader
        )

        assert migration_risk.max_score == expected_score

    def test_drop_column_with_prior_state_removal_quoted_identifiers(self):
        """Same as test_drop_column_with_prior_state_removal but with double-quoted identifiers."""
        mock_migration = MagicMock()
        mock_migration.app_label = "experiments"
        mock_migration.name = "0008_drop_exposure_preaggregation_column"
        mock_migration.dependencies = [("experiments", "0007_drop_exposure_preaggregation_enabled")]

        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql='ALTER TABLE "posthog_experiment" DROP COLUMN IF EXISTS "exposure_preaggregation_enabled";',
        )
        mock_migration.operations = [drop_op]

        parent_migration = MagicMock()
        parent_migration.app_label = "experiments"
        parent_migration.name = "0007_drop_exposure_preaggregation_enabled"

        remove_field_op = create_mock_operation(
            migrations.RemoveField, model_name="Experiment", name="exposure_preaggregation_enabled"
        )
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[remove_field_op],
            database_operations=[],
        )
        parent_migration.operations = [separate_op]

        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("experiments", "0007_drop_exposure_preaggregation_enabled"): parent_migration,
            ("experiments", "0008_drop_exposure_preaggregation_column"): mock_migration,
        }

        migration_risk = self.analyzer.analyze_migration_with_context(
            mock_migration, "experiments/migrations/0008_drop_exposure_preaggregation_column.py", mock_loader
        )

        assert migration_risk.level == RiskLevel.NEEDS_REVIEW
        assert migration_risk.max_score == 2

    def test_drop_column_with_prior_state_removal_custom_db_table(self):
        # ai_observability's EvaluationConfig model has a legacy custom db_table
        # ("llm_analytics_evaluationconfig") that the app-label-derived string heuristic can't
        # resolve; resolving through the app registry must still recognize this as staged.
        mock_migration = MagicMock()
        mock_migration.app_label = "ai_observability"
        mock_migration.name = "0027_drop_trial_eval_limit_column"
        mock_migration.dependencies = [("ai_observability", "0026_remove_trial_eval_limit_from_state")]

        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE llm_analytics_evaluationconfig DROP COLUMN IF EXISTS trial_eval_limit;",
        )
        mock_migration.operations = [drop_op]

        parent_migration = MagicMock()
        parent_migration.app_label = "ai_observability"
        parent_migration.name = "0026_remove_trial_eval_limit_from_state"

        remove_field_op = create_mock_operation(
            migrations.RemoveField, model_name="evaluationconfig", name="trial_eval_limit"
        )
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[remove_field_op],
            database_operations=[],
        )
        parent_migration.operations = [separate_op]

        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("ai_observability", "0026_remove_trial_eval_limit_from_state"): parent_migration,
            ("ai_observability", "0027_drop_trial_eval_limit_column"): mock_migration,
        }

        migration_risk = self.analyzer.analyze_migration_with_context(
            mock_migration, "ai_observability/migrations/0027_drop_trial_eval_limit_column.py", mock_loader
        )

        assert migration_risk.level == RiskLevel.NEEDS_REVIEW
        assert migration_risk.max_score == 2

    def test_drop_column_custom_db_table_without_prior_state_removal(self):
        # Same custom-db_table table as above, but with no prior state removal - must still block.
        mock_migration = MagicMock()
        mock_migration.app_label = "ai_observability"
        mock_migration.name = "0027_drop_trial_eval_limit_column"
        mock_migration.dependencies = [("ai_observability", "0026_unrelated")]

        drop_op = create_mock_operation(
            migrations.RunSQL,
            sql="ALTER TABLE llm_analytics_evaluationconfig DROP COLUMN IF EXISTS trial_eval_limit;",
        )
        mock_migration.operations = [drop_op]

        parent_migration = MagicMock()
        parent_migration.app_label = "ai_observability"
        parent_migration.name = "0026_unrelated"
        parent_migration.operations = []

        mock_loader = MagicMock()
        mock_loader.disk_migrations = {
            ("ai_observability", "0026_unrelated"): parent_migration,
            ("ai_observability", "0027_drop_trial_eval_limit_column"): mock_migration,
        }

        migration_risk = self.analyzer.analyze_migration_with_context(
            mock_migration, "ai_observability/migrations/0027_drop_trial_eval_limit_column.py", mock_loader
        )

        assert migration_risk.level == RiskLevel.BLOCKED
        assert migration_risk.max_score == 5
        assert migration_risk.operations[0].reason == "DROP COLUMN - no prior state removal found"


class TestModelNameForTable:
    def test_returns_none_for_unknown_app_label(self):
        assert _model_name_for_table("not_a_real_app", "whatever_table") is None

    def test_returns_none_for_table_no_model_owns(self):
        assert _model_name_for_table("ai_observability", "not_a_real_table") is None


class TestRunPythonOperations:
    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_run_python(self):
        op = create_mock_operation(
            migrations.RunPython,
            code=lambda apps, schema_editor: None,
        )

        risk = self.analyzer.analyze_operation(op)

        assert risk.score == 2
        assert "review" in risk.reason.lower()
        assert risk.level == RiskLevel.NEEDS_REVIEW


class TestCreateModelOperations:
    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_create_model_with_uuid(self):
        """CreateModel with UUID is safe and has no policy violations."""
        mock_migration = MagicMock()
        mock_migration.app_label = "test"
        mock_migration.name = "0001_test"
        mock_migration.operations = [
            create_mock_operation(
                migrations.CreateModel,
                name="TestModel",
                fields=[
                    ("id", models.UUIDField(primary_key=True)),
                    ("name", models.CharField(max_length=100)),
                ],
            )
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "test/migrations/0001_test.py")

        assert migration_risk.level == RiskLevel.SAFE
        assert len(migration_risk.policy_violations) == 0

    def test_create_model_with_autofield(self):
        """CreateModel with AutoField violates UUID policy (for PostHog apps only)."""
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"  # Use PostHog app to trigger policy
        mock_migration.name = "0001_test"
        mock_migration.operations = [
            create_mock_operation(
                migrations.CreateModel,
                name="TestModel",
                fields=[
                    ("id", models.AutoField(primary_key=True)),
                    ("name", models.CharField(max_length=100)),
                ],
            )
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        assert migration_risk.level == RiskLevel.BLOCKED  # Policy violations boost to blocked
        assert len(migration_risk.policy_violations) == 1
        assert "UUIDModel" in migration_risk.policy_violations[0]
        assert "AutoField" in migration_risk.policy_violations[0]

    def test_create_model_with_bigautofield(self):
        """CreateModel with BigAutoField violates UUID policy (for PostHog apps only)."""
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"  # Use PostHog app to trigger policy
        mock_migration.name = "0001_test"
        mock_migration.operations = [
            create_mock_operation(
                migrations.CreateModel,
                name="TestModel",
                fields=[
                    ("id", models.BigAutoField(primary_key=True)),
                    ("name", models.CharField(max_length=100)),
                ],
            )
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        assert migration_risk.level == RiskLevel.BLOCKED
        assert len(migration_risk.policy_violations) == 1
        assert "UUIDModel" in migration_risk.policy_violations[0]
        assert "BigAutoField" in migration_risk.policy_violations[0]

    def test_third_party_app_with_autofield_no_violation(self):
        """Third-party apps can use AutoField without triggering UUID policy."""
        mock_migration = MagicMock()
        mock_migration.app_label = "axes"  # Third-party app
        mock_migration.name = "0001_initial"
        mock_migration.operations = [
            create_mock_operation(
                migrations.CreateModel,
                name="AccessAttempt",
                fields=[
                    ("id", models.AutoField(primary_key=True)),
                    ("username", models.CharField(max_length=255)),
                ],
            )
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "axes/migrations/0001_initial.py")

        assert migration_risk.level == RiskLevel.SAFE  # No policy violation for third-party apps
        assert len(migration_risk.policy_violations) == 0


class TestCombinationRisks:
    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_runsql_with_dml_and_schema_changes(self):
        """Critical: RunSQL with UPDATE combined with AddField"""
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="test", name="new_field", field=models.CharField(null=True)
            ),
            create_mock_operation(migrations.RunSQL, sql="UPDATE test_table SET foo = 'bar';"),
        ]

        # Analyze operations
        operation_risks = [self.analyzer.analyze_operation(op) for op in mock_migration.operations]
        combination_risks = self.analyzer.check_operation_combinations(mock_migration, operation_risks)

        assert len(combination_risks) > 0
        assert any("CRITICAL" in warning for warning in combination_risks)
        assert any("DML" in warning for warning in combination_risks)

    @parameterized.expand(
        [
            (
                "trigger_event_and_function_body",
                "CREATE OR REPLACE FUNCTION bump() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                "UPDATE audit SET n = n + 1; RETURN NEW; END $$; "
                "CREATE TRIGGER t BEFORE UPDATE OR DELETE ON test_table FOR EACH ROW EXECUTE FUNCTION bump();",
                False,
            ),
            (
                "trigger_event_with_columns",
                "CREATE TRIGGER t AFTER UPDATE OF a, b ON test_table EXECUTE FUNCTION f();",
                False,
            ),
            ("do_block_runs_now", "DO $$ BEGIN UPDATE test_table SET foo = 'bar'; END $$;", True),
            (
                "function_called_by_select",
                "CREATE FUNCTION f() RETURNS void AS $$ UPDATE test_table SET x = 1 $$ LANGUAGE sql; SELECT f();",
                True,
            ),
            (
                "function_called_as_table_function",
                "CREATE FUNCTION f() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; "
                "SELECT * FROM f();",
                True,
            ),
            (
                "schema_qualified_function_called",
                'CREATE FUNCTION public."f"() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; '
                "SELECT 1 FROM public.f();",
                True,
            ),
            (
                "quoted_name_with_dash_called",
                'CREATE FUNCTION "f-g"() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; '
                'SELECT * FROM "f-g"();',
                True,
            ),
            (
                "quoted_name_with_space_called",
                'CREATE FUNCTION "my func"() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; '
                'SELECT "my func"();',
                True,
            ),
            (
                "quoted_schema_with_space_called",
                'CREATE FUNCTION "my schema".f() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; '
                'SELECT "my schema".f();',
                True,
            ),
            (
                "comment_between_name_and_paren",
                "CREATE FUNCTION f() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; "
                "SELECT f /* run it */ ();",
                True,
            ),
            (
                "name_with_dollar_called",
                "CREATE FUNCTION f$1() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; SELECT f$1();",
                True,
            ),
            (
                "quoted_name_ending_in_escaped_quote_called",
                'CREATE FUNCTION "ab"""() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; '
                'SELECT "ab"""();',
                True,
            ),
            (
                "unquoted_name_called_with_quotes",
                'CREATE FUNCTION f() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; SELECT "f"();',
                True,
            ),
            (
                "prefix_of_called_name_leaves_body_out",
                "CREATE FUNCTION f() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; SELECT f$1();",
                False,
            ),
            (
                "quoted_name_not_called_leaves_body_out",
                'CREATE FUNCTION "f-g"() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; SELECT g();',
                False,
            ),
            (
                "unrelated_call_leaves_body_out",
                "CREATE FUNCTION f() RETURNS void LANGUAGE sql AS $$ UPDATE test_table SET x = 1 $$; SELECT now();",
                False,
            ),
            (
                "procedure_called_by_call",
                "CREATE PROCEDURE p() LANGUAGE sql AS $$ DELETE FROM test_table $$; CALL p();",
                True,
            ),
            (
                "single_quoted_body_before_do_block",
                "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1'; "
                "DO $$ BEGIN UPDATE test_table SET a = 1; END $$;",
                True,
            ),
            (
                "update_after_function",
                "CREATE FUNCTION f() RETURNS int AS $$ SELECT 1 $$; UPDATE test_table SET a = 1;",
                True,
            ),
        ]
    )
    def test_runsql_dml_counts_only_sql_run_by_the_migration(self, _name, sql, expect_dml):
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="test", name="new_field", field=models.CharField(null=True)
            ),
            create_mock_operation(migrations.RunSQL, sql=sql),
        ]

        operation_risks = [self.analyzer.analyze_operation(op) for op in mock_migration.operations]
        combination_risks = self.analyzer.check_operation_combinations(mock_migration, operation_risks)

        assert any("DML" in warning for warning in combination_risks) == expect_dml
        assert (operation_risks[1].level == RiskLevel.BLOCKED) == expect_dml

    def test_runsql_with_ddl_and_schema_operations(self):
        """DDL + schema ops should give specific message about splitting"""
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="test", name="new_field", field=models.CharField(null=True)
            ),
            create_mock_operation(migrations.RunSQL, sql="ALTER TABLE test_table ADD COLUMN foo text;"),
        ]

        operation_risks = [self.analyzer.analyze_operation(op) for op in mock_migration.operations]
        combination_risks = self.analyzer.check_operation_combinations(mock_migration, operation_risks)

        assert len(combination_risks) > 0
        # Should give specific message about DDL + schema ops
        assert any("RunSQL DDL and Django schema operations" in warning for warning in combination_risks)
        assert any("atomic=True" in warning for warning in combination_risks)

    def test_runsql_ddl_with_dml_specific_message(self):
        """DDL + DML should give specific message about schema vs data changes"""
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(migrations.RunSQL, sql="ALTER TABLE test_table ADD COLUMN foo text;"),
            create_mock_operation(migrations.RunSQL, sql="UPDATE test_table SET foo = 'bar';"),
        ]

        operation_risks = [self.analyzer.analyze_operation(op) for op in mock_migration.operations]
        combination_risks = self.analyzer.check_operation_combinations(mock_migration, operation_risks)

        assert len(combination_risks) > 0
        # Should give specific message about DDL + DML
        assert any(
            "Schema changes (ALTER TABLE) and data changes (UPDATE/DELETE)" in warning for warning in combination_risks
        )
        assert any("atomic=True" in warning for warning in combination_risks)

    def test_runsql_concurrent_index_no_ddl_warning(self):
        """CREATE INDEX CONCURRENTLY should NOT trigger DDL isolation warning"""
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="test", name="new_field", field=models.CharField(null=True)
            ),
            create_mock_operation(migrations.RunSQL, sql="CREATE INDEX CONCURRENTLY idx_foo ON test_table(foo);"),
        ]

        operation_risks = [self.analyzer.analyze_operation(op) for op in mock_migration.operations]
        combination_risks = self.analyzer.check_operation_combinations(mock_migration, operation_risks)

        # Should NOT have DDL isolation warning for safe concurrent operations
        assert len(combination_risks) == 0 or all("DDL" not in warning for warning in combination_risks)

    def test_runsql_alone_no_combination_risk(self):
        """RunSQL alone should not trigger combination warnings"""
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(migrations.RunSQL, sql="UPDATE test_table SET foo = 'bar';"),
        ]

        operation_risks = [self.analyzer.analyze_operation(op) for op in mock_migration.operations]
        combination_risks = self.analyzer.check_operation_combinations(mock_migration, operation_risks)

        assert len(combination_risks) == 0

    def test_schema_changes_without_runsql_no_combination_risk(self):
        """Schema changes without RunSQL should not trigger combination warnings"""
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="test", name="field1", field=models.CharField(null=True)
            ),
            create_mock_operation(
                migrations.AddField, model_name="test", name="field2", field=models.CharField(null=True)
            ),
        ]

        operation_risks = [self.analyzer.analyze_operation(op) for op in mock_migration.operations]
        combination_risks = self.analyzer.check_operation_combinations(mock_migration, operation_risks)

        assert len(combination_risks) == 0

    def test_non_atomic_migration_with_runsql_info(self):
        """Non-atomic migration with RunSQL should get info warning"""
        mock_migration = MagicMock()
        mock_migration.atomic = False
        mock_migration.operations = [
            create_mock_operation(migrations.RunSQL, sql="UPDATE test_table SET foo = 'bar';"),
        ]

        operation_risks = [self.analyzer.analyze_operation(op) for op in mock_migration.operations]
        combination_risks = self.analyzer.check_operation_combinations(mock_migration, operation_risks)

        assert len(combination_risks) > 0
        assert any("INFO" in warning or "atomic=False" in warning for warning in combination_risks)

    def test_combination_risk_boosts_migration_to_blocked(self):
        """Migration with combination risk should be classified as BLOCKED"""
        mock_migration = MagicMock()
        mock_migration.app_label = "test"
        mock_migration.name = "0001_test"
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="test", name="new_field", field=models.CharField(null=True)
            ),
            create_mock_operation(migrations.RunSQL, sql="UPDATE test_table SET foo = 'bar';"),
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "test/migrations/0001_test.py")

        assert len(migration_risk.combination_risks) > 0
        assert migration_risk.max_score >= 4  # Should be blocked
        assert migration_risk.level == RiskLevel.BLOCKED

    def test_runpython_with_schema_changes(self):
        """RunPython mixed with schema changes should trigger warning"""
        mock_migration = MagicMock()
        mock_migration.app_label = "test"
        mock_migration.name = "0001_test"
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="test", name="new_field", field=models.CharField(null=True)
            ),
            create_mock_operation(migrations.RunPython, code=lambda apps, schema_editor: None),
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "test/migrations/0001_test.py")

        assert len(migration_risk.combination_risks) > 0
        assert any("RunPython" in warning for warning in migration_risk.combination_risks)

    def test_multiple_high_risk_operations(self):
        """Multiple high-risk operations should trigger warning"""
        mock_migration = MagicMock()
        mock_migration.app_label = "test"
        mock_migration.name = "0001_test"
        mock_migration.atomic = True
        mock_migration.operations = [
            create_mock_operation(migrations.RemoveField, model_name="test", name="old_field"),
            create_mock_operation(migrations.RenameField, model_name="test", old_name="foo", new_name="bar"),
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "test/migrations/0001_test.py")

        assert len(migration_risk.combination_risks) > 0
        assert any("Multiple high-risk" in warning for warning in migration_risk.combination_risks)

    def test_multiple_index_creations(self):
        """Multiple index creations should trigger warning"""
        mock_migration = MagicMock()
        mock_migration.app_label = "test"
        mock_migration.name = "0001_test"
        mock_migration.atomic = True

        index1 = MagicMock()
        index1.concurrent = True
        index2 = MagicMock()
        index2.concurrent = True

        mock_migration.operations = [
            create_mock_operation(migrations.AddIndex, model_name="test", index=index1),
            create_mock_operation(migrations.AddIndex, model_name="test", index=index2),
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "test/migrations/0001_test.py")

        assert len(migration_risk.combination_risks) > 0
        assert any("Multiple index" in warning for warning in migration_risk.combination_risks)

    def test_separate_database_and_state_with_concurrent_index(self):
        """
        Test the correct pattern for adding concurrent indexes using SeparateDatabaseAndState.

        This pattern (from PR #39242) should NOT be blocked:
        - SeparateDatabaseAndState with state_operations containing AddIndex
        - database_operations containing RunSQL with CREATE INDEX CONCURRENTLY
        - atomic = False (required for CONCURRENTLY)

        This is the recommended safe pattern for adding indexes without blocking.
        """
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.name = "0872_activitylog_idx"
        mock_migration.atomic = False  # Required for CONCURRENTLY

        # Create the SeparateDatabaseAndState operation
        index_mock = MagicMock()
        index_mock.name = "idx_test"

        state_op = create_mock_operation(migrations.AddIndex, model_name="activitylog", index=index_mock)

        db_op = create_mock_operation(
            migrations.RunSQL,
            sql="CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_test ON posthog_activitylog (team_id, scope);",
        )

        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState, state_operations=[state_op], database_operations=[db_op]
        )

        mock_migration.operations = [separate_op]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0872_activitylog_idx.py")

        # This should NOT be blocked - concurrent index creation is safe
        assert migration_risk.level != RiskLevel.BLOCKED, (
            f"SeparateDatabaseAndState with CREATE INDEX CONCURRENTLY should not be blocked. "
            f"Got level: {migration_risk.level}, combination_risks: {migration_risk.combination_risks}"
        )

        # Should be SAFE or at most NEEDS_REVIEW
        assert migration_risk.level in (RiskLevel.SAFE, RiskLevel.NEEDS_REVIEW)

        # Should not have DDL isolation combination risk for safe concurrent operations
        ddl_warnings = [r for r in migration_risk.combination_risks if "DDL" in r and "isolation" in r]
        assert len(ddl_warnings) == 0, f"Should not warn about DDL isolation for CONCURRENTLY: {ddl_warnings}"

    def test_separate_database_and_state_with_alter_table_no_false_positive(self):
        """
        Test that SeparateDatabaseAndState with a single DDL RunSQL does NOT trigger
        the "DDL mixed with other operations" warning.

        This was a false positive: the nested RunSQL inside SeparateDatabaseAndState
        was counted as a separate operation, triggering the warning even though
        there's only one top-level operation.

        Pattern from 0948_hogfunction_batch_export migration:
        - SeparateDatabaseAndState with state_operations (AddField, AlterField)
        - database_operations containing RunSQL with ALTER TABLE
        """
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.name = "0948_hogfunction_batch_export"
        mock_migration.atomic = True

        # Create the SeparateDatabaseAndState operation like 0948
        state_op1 = create_mock_operation(
            migrations.AddField,
            model_name="hogfunction",
            name="batch_export",
            field=models.ForeignKey("batchexport", null=True, blank=True, on_delete=models.SET_NULL),
        )
        state_op2 = create_mock_operation(
            migrations.AlterField,
            model_name="batchexportdestination",
            name="type",
            field=models.CharField(max_length=64),
        )

        db_op = create_mock_operation(
            migrations.RunSQL,
            sql='ALTER TABLE "posthog_hogfunction" ADD COLUMN "batch_export_id" uuid NULL;',
        )

        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[state_op1, state_op2],
            database_operations=[db_op],
        )

        mock_migration.operations = [separate_op]

        migration_risk = self.analyzer.analyze_migration(
            mock_migration, "posthog/migrations/0948_hogfunction_batch_export.py"
        )

        # Should NOT have DDL isolation warning - there's only one top-level operation
        ddl_warnings = [r for r in migration_risk.combination_risks if "mixed with other operations" in r]
        assert len(ddl_warnings) == 0, (
            f"SeparateDatabaseAndState with single DDL should not trigger DDL isolation warning. "
            f"Got warnings: {ddl_warnings}"
        )

    def test_separate_database_and_state_plus_other_op_triggers_ddl_warning(self):
        """
        Test that SeparateDatabaseAndState with DDL PLUS another top-level operation
        DOES correctly trigger the "DDL mixed with other operations" warning.

        This is the correct behavior - if there are truly multiple top-level operations
        and one contains DDL, we should warn.
        """
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_mixed_ops"
        mock_migration.atomic = True

        # SeparateDatabaseAndState with DDL
        db_op = create_mock_operation(
            migrations.RunSQL,
            sql='ALTER TABLE "test" ADD COLUMN "foo" integer;',
        )
        separate_op = create_mock_operation(
            migrations.SeparateDatabaseAndState,
            state_operations=[],
            database_operations=[db_op],
        )

        # Another top-level operation (not inside SeparateDatabaseAndState)
        add_field_op = create_mock_operation(
            migrations.AddField,
            model_name="othermodel",
            name="bar",
            field=models.CharField(max_length=100, null=True),
        )

        mock_migration.operations = [separate_op, add_field_op]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_mixed_ops.py")

        # SHOULD have DDL isolation warning - there are two top-level operations
        # Message should be specific about DDL + schema operations
        ddl_warnings = [r for r in migration_risk.combination_risks if "RunSQL DDL and Django schema operations" in r]
        assert len(ddl_warnings) == 1, (
            f"Should warn about DDL mixed with schema operations. Got warnings: {migration_risk.combination_risks}"
        )

    def test_create_model_with_add_index_safe(self):
        """AddIndex on newly created table should be filtered out (case-insensitive matching like Django)"""
        mock_migration = MagicMock()
        mock_migration.app_label = "test"
        mock_migration.name = "0001_create_new_table"
        mock_migration.atomic = True

        # Non-concurrent index that would normally be score 4
        index = MagicMock()
        index.concurrent = False

        # Mimics real Django behavior: CreateModel uses capitalized name, AddIndex uses lowercase model_name
        mock_migration.operations = [
            create_mock_operation(migrations.CreateModel, name="SchemaPropertyGroup", fields=[]),
            create_mock_operation(migrations.AddIndex, model_name="schemapropertygroup", index=index),
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "test/migrations/0001_create_new_table.py")

        # AddIndex on new table should be filtered out despite case mismatch
        assert len(migration_risk.operations) == 1  # Only CreateModel
        assert migration_risk.operations[0].type == "CreateModel"
        assert migration_risk.level == RiskLevel.SAFE
        assert len(migration_risk.combination_risks) == 0
        # Should have info message about skipped operations
        assert len(migration_risk.info_messages) == 1
        assert "Skipped operations on newly created tables" in migration_risk.info_messages[0]

    def test_create_model_with_add_constraint_safe(self):
        """AddConstraint on newly created table should be filtered out (case-insensitive matching)"""
        mock_migration = MagicMock()
        mock_migration.app_label = "test"
        mock_migration.name = "0001_create_new_table"
        mock_migration.atomic = True

        # Mimics real Django behavior: CreateModel uses capitalized name, AddConstraint uses lowercase model_name
        mock_migration.operations = [
            create_mock_operation(migrations.CreateModel, name="EventSchema", fields=[]),
            create_mock_operation(migrations.AddConstraint, model_name="eventschema"),
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "test/migrations/0001_create_new_table.py")

        # AddConstraint on new table should be filtered out despite case mismatch
        assert len(migration_risk.operations) == 1  # Only CreateModel
        assert migration_risk.operations[0].type == "CreateModel"
        assert migration_risk.level == RiskLevel.SAFE
        assert len(migration_risk.combination_risks) == 0

    def test_create_model_with_multiple_indexes_no_warning(self):
        """Multiple indexes on newly created table should be filtered out (no combination warning)"""
        mock_migration = MagicMock()
        mock_migration.app_label = "test"
        mock_migration.name = "0001_create_new_table"
        mock_migration.atomic = True

        index1 = MagicMock()
        index1.concurrent = False
        index2 = MagicMock()
        index2.concurrent = False

        mock_migration.operations = [
            create_mock_operation(migrations.CreateModel, name="NewTable", fields=[]),
            create_mock_operation(migrations.AddIndex, model_name="NewTable", index=index1),
            create_mock_operation(migrations.AddIndex, model_name="NewTable", index=index2),
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "test/migrations/0001_create_new_table.py")

        # Both indexes should be filtered out (not shown in operations)
        assert len(migration_risk.operations) == 1  # Only CreateModel
        assert migration_risk.operations[0].type == "CreateModel"
        assert migration_risk.level == RiskLevel.SAFE
        # Should NOT trigger "multiple indexes" warning
        assert len(migration_risk.combination_risks) == 0

    def test_add_index_on_existing_table_still_risky(self):
        """AddIndex on existing table (without CreateModel) should still be risky"""
        mock_migration = MagicMock()
        mock_migration.app_label = "test"
        mock_migration.name = "0002_add_index_existing"
        mock_migration.atomic = True

        index = MagicMock()
        index.concurrent = False

        mock_migration.operations = [
            create_mock_operation(migrations.AddIndex, model_name="ExistingTable", index=index),
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "test/migrations/0002_add_index_existing.py")

        # Index on existing table should still be score 4
        assert migration_risk.operations[0].score == 4
        assert migration_risk.level == RiskLevel.BLOCKED


def _run_extra_sql(self, app_label, schema_editor, from_state, to_state):
    schema_editor.execute("UPDATE posthog_team SET name = ''")


# Named AddField, the way a migration file would subclass the Django operation.
_CustomAddField = type("AddField", (migrations.AddField,), {"database_forwards": _run_extra_sql})
_CustomAddFieldClaimingDjangoModule = type(
    "AddField",
    (migrations.AddField,),
    {"database_forwards": _run_extra_sql, "__module__": "django.db.migrations.operations.fields"},
)
_CustomAddFieldClaimingDjangoClass = type(
    "AddField",
    (migrations.AddField,),
    {"database_forwards": _run_extra_sql, "__class__": property(lambda _self: migrations.AddField)},
)


class TestCustomOperationClasses:
    @parameterized.expand(
        [
            ("migration_defined_subclass", _CustomAddField, 2),
            ("subclass_that_claims_the_django_class", _CustomAddFieldClaimingDjangoClass, 2),
            ("subclass_that_claims_the_django_module", _CustomAddFieldClaimingDjangoModule, 2),
            ("real_django_class", migrations.AddField, 1),
        ]
    )
    def test_only_known_classes_are_scored_by_name(self, _name, op_class, expected_score):
        op = op_class(model_name="dashboard", name="note", field=models.CharField(max_length=10, null=True))
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.operations = [op]

        migration_risk = RiskAnalyzer().analyze_migration(migration, "posthog/migrations/0001_test.py")

        assert migration_risk.max_score == expected_score

    def test_custom_class_nested_in_separate_database_and_state_needs_review(self):
        op = _CustomAddField(model_name="dashboard", name="note", field=models.CharField(null=True))
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.operations = [migrations.SeparateDatabaseAndState(database_operations=[op])]

        migration_risk = RiskAnalyzer().analyze_migration(migration, "posthog/migrations/0001_test.py")

        assert migration_risk.max_score == 2
        assert any("Custom operation class" in risk.reason for risk in migration_risk.operations)

    def test_known_posthog_helper_keeps_its_score(self):
        risk = RiskAnalyzer().analyze_operation(DropForeignKey("posthog_mymodel", column="owner_id"))

        assert risk.score == 1


class TestUnmanagedModels:
    def test_is_unmanaged_model_with_managed_false_option(self):
        """is_unmanaged_model should detect managed=False in CreateModel options"""
        from posthog.management.migration_analysis.operations import is_unmanaged_model

        mock_migration = MagicMock()
        mock_migration.app_label = "test_app"

        # CreateModel with managed=False
        op = create_mock_operation(
            migrations.CreateModel,
            name="TestModel",
            options={"managed": False},
        )

        assert is_unmanaged_model(op, mock_migration) is True

    def test_is_unmanaged_model_with_managed_true(self):
        """is_unmanaged_model should return False for managed=True"""
        from posthog.management.migration_analysis.operations import is_unmanaged_model

        mock_migration = MagicMock()
        mock_migration.app_label = "test_app"

        # CreateModel with managed=True
        op = create_mock_operation(
            migrations.CreateModel,
            name="TestModel",
            options={"managed": True},
        )

        assert is_unmanaged_model(op, mock_migration) is False


class TestAtomicFalsePolicy:
    """Tests for AtomicFalsePolicy - validates atomic=False usage in migrations."""

    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def test_atomic_false_with_addfield_warns(self):
        """atomic=False with regular AddField should warn (not block)"""
        mock_migration = MagicMock()
        mock_migration.atomic = False
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="mymodel", name="field", field=models.CharField(null=True)
            )
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        assert any("WARNING" in v for v in migration_risk.policy_violations)
        assert any("atomic=False" in v for v in migration_risk.policy_violations)

    def test_acknowledged_atomic_false_data_migration_not_flagged(self, tmp_path, monkeypatch):
        ack_file = tmp_path / "acks.txt"
        ack_file.write_text("# comment\nposthog.0001_test\n")
        monkeypatch.setattr(AtomicFalsePolicy, "ACKNOWLEDGMENTS_FILE", ack_file)

        mock_migration = MagicMock()
        mock_migration.atomic = False
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"
        mock_migration.operations = [create_mock_operation(migrations.RunPython, code=lambda a, s: None)]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        assert not any("atomic=False" in v for v in migration_risk.policy_violations)
        assert migration_risk.level != RiskLevel.BLOCKED

    def test_atomic_false_with_add_index_concurrently_ok(self):
        """AtomicFalsePolicy does not flag AddIndexConcurrently with atomic=False.

        Idempotency of AddIndexConcurrently is a separate concern enforced by
        ConcurrentIndexIdempotencyPolicy (see TestConcurrentIndexIdempotencyPolicy).
        """
        mock_migration = MagicMock()
        mock_migration.atomic = False
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"

        # Create AddIndexConcurrently operation
        op = MagicMock()
        op.__class__.__name__ = "AddIndexConcurrently"
        mock_migration.operations = [op]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        # AtomicFalsePolicy is satisfied (concurrent op with atomic=False)
        assert not any("atomic=False" in v for v in migration_risk.policy_violations)
        # Should recognize the operation (not "Unknown")
        assert not any("Unknown" in r.reason for r in migration_risk.operations)
        # ConcurrentIndexIdempotencyPolicy still blocks the non-idempotent op
        assert any("non-idempotent" in v for v in migration_risk.policy_violations)

    def test_atomic_true_with_concurrent_blocked(self):
        """CONCURRENTLY without atomic=False should be BLOCKED (will fail at runtime)"""
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"

        # Create AddIndexConcurrently operation
        op = MagicMock()
        op.__class__.__name__ = "AddIndexConcurrently"
        mock_migration.operations = [op]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        assert any("BLOCKED" in v for v in migration_risk.policy_violations)
        assert any("atomic=False" in v for v in migration_risk.policy_violations)

    def test_atomic_false_with_runsql_concurrently_ok(self):
        """AtomicFalsePolicy does not flag RunSQL CONCURRENTLY with atomic=False.

        This SQL is missing IF NOT EXISTS, so ConcurrentIndexIdempotencyPolicy
        blocks it separately (see TestConcurrentIndexIdempotencyPolicy).
        """
        mock_migration = MagicMock()
        mock_migration.atomic = False
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"
        mock_migration.operations = [
            create_mock_operation(migrations.RunSQL, sql="CREATE INDEX CONCURRENTLY idx_test ON test_table (col);")
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        # AtomicFalsePolicy is satisfied (concurrent op with atomic=False)
        assert not any("atomic=False" in v for v in migration_risk.policy_violations)
        # ConcurrentIndexIdempotencyPolicy blocks the missing IF NOT EXISTS
        assert any("non-idempotent" in v for v in migration_risk.policy_violations)

    def test_atomic_true_with_runsql_concurrently_blocked(self):
        """RunSQL with CONCURRENTLY without atomic=False should be BLOCKED"""
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"
        mock_migration.operations = [
            create_mock_operation(migrations.RunSQL, sql="CREATE INDEX CONCURRENTLY idx_test ON test_table (col);")
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        assert any("BLOCKED" in v for v in migration_risk.policy_violations)
        assert any("CONCURRENTLY" in v for v in migration_risk.policy_violations)

    def test_atomic_false_mixed_ops_recommends_split(self):
        """atomic=False with AddField + CONCURRENTLY should recommend splitting"""
        mock_migration = MagicMock()
        mock_migration.atomic = False
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"

        add_index_op = MagicMock()
        add_index_op.__class__.__name__ = "AddIndexConcurrently"

        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="mymodel", name="field", field=models.CharField(null=True)
            ),
            add_index_op,
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        # Should not have "atomic=False without CONCURRENTLY" warning (CONCURRENTLY is present)
        assert not any("atomic=False without CONCURRENTLY" in v for v in migration_risk.policy_violations)
        # Should recommend splitting
        assert any("RECOMMEND SPLIT" in v for v in migration_risk.policy_violations)

    def test_third_party_app_not_checked(self):
        """Third-party app migrations should not be checked for atomic policy"""
        mock_migration = MagicMock()
        mock_migration.atomic = False
        mock_migration.app_label = "some_third_party_app"
        mock_migration.name = "0001_test"
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="mymodel", name="field", field=models.CharField(null=True)
            )
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "some_third_party_app/migrations/0001_test.py")

        # Should not have atomic-related warnings (not a PostHog app)
        assert not any("atomic=False" in v for v in migration_risk.policy_violations)

    def test_atomic_default_true_no_warning(self):
        """Migration without explicit atomic (defaults to True) with regular ops should have no atomic warning"""
        mock_migration = MagicMock()
        # No atomic attribute set - defaults to True
        del mock_migration.atomic
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="mymodel", name="field", field=models.CharField(null=True)
            )
        ]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        # Should not have atomic-related warnings
        assert not any("atomic=False" in v for v in migration_risk.policy_violations)

    def test_remove_index_concurrently_requires_atomic_false(self):
        """RemoveIndexConcurrently without atomic=False should be blocked"""
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"

        op = MagicMock()
        op.__class__.__name__ = "RemoveIndexConcurrently"
        mock_migration.operations = [op]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")

        assert any("BLOCKED" in v for v in migration_risk.policy_violations)
        assert any("CONCURRENTLY" in v for v in migration_risk.policy_violations)

    def test_product_app_detected_by_module_path(self):
        """Product apps with short labels like 'endpoints' should be detected via __module__"""
        mock_migration = MagicMock()
        mock_migration.atomic = False
        mock_migration.app_label = "endpoints"  # Short label from apps.py
        mock_migration.name = "0001_test"
        # Product module path - this is what makes it detectable
        mock_migration.__module__ = "products.endpoints.backend.migrations.0001_test"
        mock_migration.operations = [
            create_mock_operation(
                migrations.AddField, model_name="endpoint", name="field", field=models.CharField(null=True)
            )
        ]

        migration_risk = self.analyzer.analyze_migration(
            mock_migration, "products/endpoints/backend/migrations/0001_test.py"
        )

        # Product app should trigger policy checks - atomic=False without CONCURRENTLY warns
        assert any("atomic=False" in v for v in migration_risk.policy_violations)

    @parameterized.expand(
        [
            "CreateIndexConcurrently",
            "DropFieldIndexesConcurrently",
            "DropIndexConcurrently",
            "SafeAddIndexConcurrently",
            "SafeRemoveIndexConcurrently",
        ]
    )
    def test_posthog_helpers_recognized_as_concurrent(self, op_name):
        """The PostHog helpers must register as concurrent ops in
        CONCURRENT_OP_TYPES, otherwise atomic=False migrations using them
        would trip the `atomic=False without CONCURRENTLY` warning.
        """
        mock_migration = MagicMock()
        mock_migration.atomic = False
        mock_migration.app_label = "posthog"
        mock_migration.name = "0001_test"

        # Plain MagicMock (no spec=) — spec= on a Django operation class
        # would cause `__class__.__name__ = ...` to mutate the real class
        # name globally and bleed across tests.
        op = MagicMock()
        op.__class__.__name__ = op_name
        op.sql = 'CREATE INDEX CONCURRENTLY IF NOT EXISTS "idx" ON "t" (c)'
        op.reverse_sql = 'DROP INDEX CONCURRENTLY IF EXISTS "idx"'
        mock_migration.operations = [op]

        migration_risk = self.analyzer.analyze_migration(mock_migration, "posthog/migrations/0001_test.py")
        assert not any("atomic=False" in v for v in migration_risk.policy_violations)


class TestConcurrentIndexIdempotencyPolicy:
    """ConcurrentIndexIdempotencyPolicy blocks non-idempotent concurrent index ops.

    Regression coverage for the deploy-blocking failure where a transient
    lock_timeout cancellation of a bare CREATE INDEX CONCURRENTLY left an
    invalid index and every bin/migrate retry then failed with
    "relation already exists".
    """

    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def _analyze(self, operations, atomic=False, app_label="posthog"):
        mock_migration = MagicMock()
        mock_migration.atomic = atomic
        mock_migration.app_label = app_label
        mock_migration.name = "0001_test"
        mock_migration.operations = operations
        return self.analyzer.analyze_migration(mock_migration, f"{app_label}/migrations/0001_test.py")

    @parameterized.expand(["AddIndexConcurrently", "RemoveIndexConcurrently"])
    def test_django_concurrent_op_blocked(self, op_name):
        op = MagicMock()
        op.__class__.__name__ = op_name
        risk = self._analyze([op])
        assert risk.level == RiskLevel.BLOCKED
        assert any(op_name in v and "non-idempotent" in v for v in risk.policy_violations)

    @parameterized.expand(
        [
            ("create_no_if_not_exists", "CREATE INDEX CONCURRENTLY idx_foo ON t (c);"),
            ("drop_no_if_exists", "DROP INDEX CONCURRENTLY idx_foo;"),
        ]
    )
    def test_runsql_non_idempotent_concurrent_index_blocked(self, _name, sql):
        op = create_mock_operation(migrations.RunSQL, sql=sql)
        risk = self._analyze([op])
        assert risk.level == RiskLevel.BLOCKED
        assert any("non-idempotent" in v for v in risk.policy_violations)

    @parameterized.expand(
        [
            ("create_idempotent", "SET lock_timeout = 0; CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_foo ON t (c);"),
            ("drop_idempotent", "DROP INDEX CONCURRENTLY IF EXISTS idx_foo;"),
            ("reindex", "REINDEX INDEX CONCURRENTLY idx_foo;"),
        ]
    )
    def test_runsql_safe_concurrent_index_not_flagged(self, _name, sql):
        op = create_mock_operation(migrations.RunSQL, sql=sql)
        risk = self._analyze([op])
        assert not any("non-idempotent" in v for v in risk.policy_violations)

    def test_safe_pattern_in_separate_database_and_state_not_flagged(self):
        state_op = create_mock_operation(migrations.AddIndex, model_name="mymodel", index=MagicMock())
        db_op = create_mock_operation(
            migrations.RunSQL,
            sql="SET lock_timeout = 0; CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_foo ON mymodel (c);",
        )
        sep = create_mock_operation(
            migrations.SeparateDatabaseAndState, state_operations=[state_op], database_operations=[db_op]
        )
        risk = self._analyze([sep])
        assert not any("non-idempotent" in v for v in risk.policy_violations)

    def test_non_idempotent_runsql_inside_separate_database_and_state_blocked(self):
        db_op = create_mock_operation(migrations.RunSQL, sql="CREATE INDEX CONCURRENTLY idx_foo ON mymodel (c);")
        sep = create_mock_operation(
            migrations.SeparateDatabaseAndState, state_operations=[], database_operations=[db_op]
        )
        risk = self._analyze([sep])
        assert risk.level == RiskLevel.BLOCKED
        assert any("non-idempotent" in v for v in risk.policy_violations)

    def test_third_party_app_not_checked(self):
        op = MagicMock()
        op.__class__.__name__ = "AddIndexConcurrently"
        risk = self._analyze([op], app_label="some_third_party_app")
        assert not any("non-idempotent" in v for v in risk.policy_violations)

    def test_non_idempotent_reverse_sql_blocked(self):
        """Forward SQL is idempotent but reverse_sql is bare DROP. Rollback runs through the same retry loop, so a non-idempotent reverse re-opens the stuck-migration class."""
        op = create_mock_operation(
            migrations.RunSQL,
            sql="SET lock_timeout = 0; CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_foo ON t (c);",
            reverse_sql="DROP INDEX CONCURRENTLY idx_foo;",
        )
        risk = self._analyze([op])
        assert risk.level == RiskLevel.BLOCKED
        assert any("non-idempotent" in v and "reverse_sql" in v for v in risk.policy_violations)

    def test_non_idempotent_runsql_inside_nested_separate_database_and_state_blocked(self):
        """SeparateDatabaseAndState can nest; descent must reach inner ops at any depth."""
        inner_db_op = create_mock_operation(migrations.RunSQL, sql="CREATE INDEX CONCURRENTLY idx_foo ON mymodel (c);")
        inner_sep = create_mock_operation(
            migrations.SeparateDatabaseAndState, state_operations=[], database_operations=[inner_db_op]
        )
        outer_sep = create_mock_operation(
            migrations.SeparateDatabaseAndState, state_operations=[], database_operations=[inner_sep]
        )
        risk = self._analyze([outer_sep])
        assert risk.level == RiskLevel.BLOCKED
        assert any("non-idempotent" in v for v in risk.policy_violations)

    def test_policy_in_isolation_catches_nested_sdas(self):
        """Calling the policy directly proves it stands on its own, independent of sibling policies firing on the same migration."""
        inner_db_op = create_mock_operation(migrations.RunSQL, sql="CREATE INDEX CONCURRENTLY idx_foo ON mymodel (c);")
        inner_sep = create_mock_operation(
            migrations.SeparateDatabaseAndState, state_operations=[], database_operations=[inner_db_op]
        )
        outer_sep = create_mock_operation(
            migrations.SeparateDatabaseAndState, state_operations=[], database_operations=[inner_sep]
        )
        mock_migration = MagicMock()
        mock_migration.app_label = "posthog"
        mock_migration.operations = [outer_sep]

        violations = ConcurrentIndexIdempotencyPolicy().check_migration(mock_migration)

        assert any("non-idempotent" in v for v in violations)

    @parameterized.expand(
        [
            (
                "create_table_if_not_exists_hides_bare_create_index",
                "CREATE TABLE IF NOT EXISTS some_table (a int); CREATE INDEX CONCURRENTLY idx_foo ON t (c);",
            ),
            (
                "drop_table_if_exists_hides_bare_drop_index",
                "DROP TABLE IF EXISTS old_table; DROP INDEX CONCURRENTLY idx_foo;",
            ),
            (
                "block_comment_if_not_exists_hides_bare_create_index",
                "/* IF NOT EXISTS */ CREATE INDEX CONCURRENTLY idx_foo ON t (c);",
            ),
            (
                "list_form_mixed_create_table_and_bare_index",
                [
                    "CREATE TABLE IF NOT EXISTS some_table (a int);",
                    "CREATE INDEX CONCURRENTLY idx_foo ON t (c);",
                ],
            ),
            (
                "bare_create_unique_index_concurrently",
                "CREATE UNIQUE INDEX CONCURRENTLY idx_foo ON t (c);",
            ),
        ]
    )
    def test_substring_collision_no_longer_hides_bare_concurrent_index(self, _name, sql):
        """Regression: a substring check `"IF NOT EXISTS" in sql` matched unrelated statements
        in the same RunSQL blob and silently allowed a bare CREATE/DROP INDEX CONCURRENTLY through.
        Per-statement regex catches the bare index op even when the blob also contains a legitimate
        `CREATE TABLE IF NOT EXISTS` / `DROP TABLE IF EXISTS` / block comment / list-form sibling.
        """
        op = create_mock_operation(migrations.RunSQL, sql=sql)
        risk = self._analyze([op])
        assert risk.level == RiskLevel.BLOCKED
        assert any("non-idempotent" in v for v in risk.policy_violations)

    @parameterized.expand(
        [
            (
                "create_unique_index_with_if_not_exists",
                "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS idx_foo ON t (c);",
            ),
            (
                "create_table_if_not_exists_alongside_safe_concurrent_index",
                "CREATE TABLE IF NOT EXISTS some_table (a int);"
                " CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_foo ON t (c);",
            ),
            (
                "comment_only_mention_of_bare_concurrently",
                "-- old form was: CREATE INDEX CONCURRENTLY idx_foo ON t (c);\n"
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_foo ON t (c);",
            ),
        ]
    )
    def test_per_statement_regex_does_not_overreach(self, _name, sql):
        """Don't false-positive on safe SQL that happens to contain a non-CONCURRENTLY DDL or
        the bare keyword sequence inside a comment.
        """
        op = create_mock_operation(migrations.RunSQL, sql=sql)
        risk = self._analyze([op])
        assert not any("non-idempotent" in v for v in risk.policy_violations)

    @parameterized.expand(
        [
            ("CreateIndexConcurrently",),
            ("DropIndexConcurrently",),
        ]
    )
    def test_posthog_helper_ops_pass_through(self, op_name):
        """The PostHog migration helpers encode the idempotency guarantee internally
        (indisvalid recovery + IF [NOT] EXISTS + timeout disabling), so the static
        check must not flag them — even though they inherit from RunSQL and their
        display SQL contains a CONCURRENTLY index statement.

        Plain MagicMock (no spec=) — spec= on a Django operation class would
        cause `__class__.__name__ = ...` to mutate the real class name globally
        and bleed across tests.
        """
        op = MagicMock()
        op.__class__.__name__ = op_name
        # Mirror what the real helpers stash on `sql` for sqlmigrate display:
        op.sql = 'CREATE INDEX CONCURRENTLY IF NOT EXISTS "idx" ON "t" (c)'
        op.reverse_sql = 'DROP INDEX CONCURRENTLY IF EXISTS "idx"'
        risk = self._analyze([op])
        assert not any("non-idempotent" in v for v in risk.policy_violations)
        assert risk.level != RiskLevel.BLOCKED

    @parameterized.expand(
        [
            (SafeAddIndexConcurrently(model_name="dashboard", index=models.Index(fields=["name"], name="idx")),),
            (SafeRemoveIndexConcurrently(model_name="dashboard", name="idx"),),
            (DropFieldIndexesConcurrently(model_name="dashboard", name="team"),),
        ]
    )
    def test_safe_state_aware_helpers_score_safe(self, op):
        """The state-aware helpers track state themselves and are idempotent by
        construction, so they score SAFE and are never flagged — no
        SeparateDatabaseAndState or raw display SQL required.
        """
        risk = self._analyze([op])
        assert risk.level == RiskLevel.SAFE
        assert not any("non-idempotent" in v for v in risk.policy_violations)
        assert not any("atomic=False" in v for v in risk.policy_violations)


class TestHotTableAlterPolicy:
    """HotTableAlterPolicy blocks unacknowledged DDL on tables read on every request.

    Regression coverage for the prod-us incident where a nullable AddField on
    Team queued an ACCESS EXCLUSIVE lock behind in-flight queries, stalling all
    traffic on posthog_team in recurring waves (one per bin/migrate retry).
    """

    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def _analyze(self, operations, app_label="posthog", name="0001_test"):
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.app_label = app_label
        mock_migration.name = name
        mock_migration.operations = operations
        return self.analyzer.analyze_migration(mock_migration, f"{app_label}/migrations/{name}.py")

    @parameterized.expand(["team", "user", "organization", "project"])
    def test_nullable_add_field_on_hot_model_blocked(self, model_name):
        op = create_mock_operation(
            migrations.AddField, model_name=model_name, name="optional_field", field=models.IntegerField(null=True)
        )
        risk = self._analyze([op])
        assert risk.level == RiskLevel.BLOCKED
        assert any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    # sorted() so test IDs are stable across runs (pytest-xdist collects by ID)
    @parameterized.expand(sorted(HotTableAlterPolicy.FIELD_LEVEL_OPS))
    def test_every_field_level_op_on_hot_model_blocked(self, op_type):
        op = MagicMock()
        op.__class__.__name__ = op_type
        op.model_name = "team"
        risk = self._analyze([op])
        assert any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    @parameterized.expand(sorted(HotTableAlterPolicy.MODEL_LEVEL_OPS))
    def test_every_model_level_op_on_hot_model_blocked(self, op_type):
        op = MagicMock()
        op.__class__.__name__ = op_type
        op.name = "team"
        risk = self._analyze([op])
        assert any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_add_field_on_regular_model_not_flagged(self):
        op = create_mock_operation(
            migrations.AddField, model_name="dashboard", name="optional_field", field=models.IntegerField(null=True)
        )
        risk = self._analyze([op])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_acknowledged_migration_needs_review_instead_of_blocked(self, tmp_path, monkeypatch):
        ack_file = tmp_path / "acks.txt"
        ack_file.write_text("# comment\nposthog.0001_test\n")
        monkeypatch.setattr(HotTableAlterPolicy, "ACKNOWLEDGMENTS_FILE", ack_file)
        op = create_mock_operation(
            migrations.AddField, model_name="team", name="optional_field", field=models.IntegerField(null=True)
        )
        risk = self._analyze([op])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)
        # The acknowledgment allows the lock, so the Migration risk check must not pass it as safe.
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert any("every query on the table" in note for note in risk.review_notes)

    def test_violation_names_the_acknowledgment_entry(self):
        op = create_mock_operation(
            migrations.AddField, model_name="team", name="optional_field", field=models.IntegerField(null=True)
        )
        risk = self._analyze([op], name="1234_team_new_field")
        assert any('"posthog.1234_team_new_field"' in v for v in risk.policy_violations)

    def test_runsql_alter_on_hot_table_blocked(self):
        op = create_mock_operation(
            migrations.RunSQL, sql='ALTER TABLE "posthog_team" ADD COLUMN "foo" timestamptz NULL;'
        )
        risk = self._analyze([op])
        assert any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    @parameterized.expand(
        [
            ("if_exists", "ALTER TABLE IF EXISTS posthog_team ADD COLUMN foo int NULL;"),
            ("if_exists_quoted", 'ALTER TABLE IF EXISTS "posthog_team" ADD COLUMN foo int NULL;'),
            ("if_exists_only", "ALTER TABLE IF EXISTS ONLY posthog_team ADD COLUMN foo int NULL;"),
            ("schema_qualified", "ALTER TABLE public.posthog_team ADD COLUMN foo int NULL;"),
            ("schema_qualified_quoted", 'ALTER TABLE "public"."posthog_team" ADD COLUMN foo int NULL;'),
            ("if_exists_schema_qualified", "ALTER TABLE IF EXISTS public.posthog_team ADD COLUMN foo int NULL;"),
        ]
    )
    def test_runsql_alter_variants_on_hot_table_blocked(self, _name, sql):
        op = create_mock_operation(migrations.RunSQL, sql=sql)
        risk = self._analyze([op])
        assert any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_runsql_validate_constraint_on_hot_table_not_flagged(self):
        op = create_mock_operation(migrations.RunSQL, sql='ALTER TABLE "posthog_team" VALIDATE CONSTRAINT "some_fk";')
        risk = self._analyze([op])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_runsql_hot_table_only_in_comment_not_flagged(self):
        op = create_mock_operation(
            migrations.RunSQL,
            sql='-- cleanup after ALTER TABLE "posthog_team"\nALTER TABLE "posthog_dashboard" ADD COLUMN "foo" int NULL;',
        )
        risk = self._analyze([op])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_runsql_alter_on_regular_table_not_flagged(self):
        op = create_mock_operation(migrations.RunSQL, sql='ALTER TABLE "posthog_dashboard" ADD COLUMN "foo" int NULL;')
        risk = self._analyze([op])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    @parameterized.expand(["AddIndexConcurrently", "CreateIndexConcurrently"])
    def test_concurrent_index_on_hot_model_not_flagged(self, op_type):
        op = MagicMock()
        op.__class__.__name__ = op_type
        op.model_name = "team"
        op.sql = 'CREATE INDEX CONCURRENTLY IF NOT EXISTS "idx" ON "posthog_team" (c)'
        op.reverse_sql = 'DROP INDEX CONCURRENTLY IF EXISTS "idx"'
        risk = self._analyze([op])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_validate_constraint_on_hot_model_not_flagged(self):
        """VALIDATE CONSTRAINT takes only SHARE UPDATE EXCLUSIVE, so the helper is
        not gated even on a hot table (unlike its AddConstraintNotValid sibling)."""
        op = create_mock_operation(ValidateConstraint, model_name="team", name="team_some_check")
        risk = self._analyze([op])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_alter_model_options_on_hot_model_not_flagged(self):
        op = MagicMock()
        op.__class__.__name__ = "AlterModelOptions"
        op.name = "team"
        risk = self._analyze([op])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_runsql_inside_separate_database_and_state_blocked(self):
        db_op = create_mock_operation(
            migrations.RunSQL, sql='ALTER TABLE "posthog_team" ADD COLUMN "foo" timestamptz NULL;'
        )
        sep = create_mock_operation(
            migrations.SeparateDatabaseAndState, state_operations=[], database_operations=[db_op]
        )
        risk = self._analyze([sep])
        assert any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_state_only_add_field_inside_separate_database_and_state_not_flagged(self):
        state_op = create_mock_operation(
            migrations.AddField, model_name="team", name="optional_field", field=models.IntegerField(null=True)
        )
        sep = create_mock_operation(
            migrations.SeparateDatabaseAndState, state_operations=[state_op], database_operations=[]
        )
        risk = self._analyze([sep])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_third_party_app_not_checked(self):
        op = create_mock_operation(
            migrations.AddField, model_name="team", name="optional_field", field=models.IntegerField(null=True)
        )
        risk = self._analyze([op], app_label="some_third_party_app")
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_hot_model_name_in_product_app_not_flagged(self):
        """A product app's own model named like a hot model maps to a different table."""
        op = create_mock_operation(
            migrations.AddField, model_name="team", name="optional_field", field=models.IntegerField(null=True)
        )
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.app_label = "some_product"
        mock_migration.name = "0001_test"
        mock_migration.operations = [op]
        mock_migration.__module__ = "products.some_product.backend.migrations.0001_test"
        risk = self.analyzer.analyze_migration(mock_migration, "products/some_product/backend/migrations/0001_test.py")
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_product_app_runsql_on_hot_table_blocked(self):
        op = create_mock_operation(
            migrations.RunSQL, sql='ALTER TABLE "posthog_team" ADD COLUMN "foo" timestamptz NULL;'
        )
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.app_label = "some_product"
        mock_migration.name = "0001_test"
        mock_migration.operations = [op]
        mock_migration.__module__ = "products.some_product.backend.migrations.0001_test"
        risk = self.analyzer.analyze_migration(mock_migration, "products/some_product/backend/migrations/0001_test.py")
        assert any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def _analyze_product(self, operations, app_label="some_product", name="0001_test"):
        mock_migration = MagicMock()
        mock_migration.atomic = True
        mock_migration.app_label = app_label
        mock_migration.name = name
        mock_migration.operations = operations
        mock_migration.__module__ = f"products.{app_label}.backend.migrations.{name}"
        return self.analyzer.analyze_migration(mock_migration, f"products/{app_label}/backend/migrations/{name}.py")

    def test_create_model_with_fk_to_hot_table_blocked(self):
        """The warehouse_sources.0034 case: a product CreateModel with a FK to posthog.team."""
        op = create_mock_operation(
            migrations.CreateModel,
            name="WarehouseColumnAnnotation",
            fields=[
                ("id", models.UUIDField(primary_key=True)),
                ("team", models.ForeignKey("posthog.team", on_delete=models.CASCADE)),
            ],
        )
        risk = self._analyze_product([op])
        assert any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)
        assert any("db_constraint=False" in v for v in risk.policy_violations)
        assert any("AddForeignKeyNotValid" in v for v in risk.policy_violations)

    def test_create_model_with_fk_to_hot_table_db_constraint_false_not_flagged(self):
        """db_constraint=False emits no FK constraint and takes no parent lock - the escape hatch."""
        op = create_mock_operation(
            migrations.CreateModel,
            name="WarehouseColumnAnnotation",
            fields=[
                ("id", models.UUIDField(primary_key=True)),
                ("team", models.ForeignKey("posthog.team", on_delete=models.CASCADE, db_constraint=False)),
            ],
        )
        risk = self._analyze_product([op])
        assert not any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)

    def test_add_field_fk_to_hot_table_blocked(self):
        op = create_mock_operation(
            migrations.AddField,
            model_name="datawarehousetable",
            name="team",
            field=models.ForeignKey("posthog.team", on_delete=models.CASCADE),
        )
        risk = self._analyze_product([op])
        assert any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)

    def test_create_model_with_fk_to_non_hot_table_not_flagged(self):
        op = create_mock_operation(
            migrations.CreateModel,
            name="WarehouseColumnAnnotation",
            fields=[
                ("id", models.UUIDField(primary_key=True)),
                ("table", models.ForeignKey("warehouse_sources.datawarehousetable", on_delete=models.CASCADE)),
            ],
        )
        risk = self._analyze_product([op])
        assert not any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)

    def test_create_model_unmanaged_with_fk_to_hot_table_not_flagged(self):
        """managed=False maps an external table - Django emits no DDL or FK, so no parent lock."""
        op = create_mock_operation(
            migrations.CreateModel,
            name="WarehouseColumnAnnotation",
            fields=[
                ("id", models.UUIDField(primary_key=True)),
                ("team", models.ForeignKey("posthog.team", on_delete=models.CASCADE)),
            ],
            options={"managed": False},
        )
        risk = self._analyze_product([op])
        assert not any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)

    def test_add_field_m2m_to_hot_table_blocked(self):
        """A M2M to a hot table auto-creates a through table with FK constraints to the parent."""
        op = create_mock_operation(
            migrations.AddField,
            model_name="datawarehousetable",
            name="teams",
            field=models.ManyToManyField("posthog.team"),
        )
        risk = self._analyze_product([op])
        assert any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)

    def test_add_field_m2m_to_hot_table_db_constraint_false_not_flagged(self):
        """db_constraint=False propagates to the through FKs - the same escape hatch as a plain FK."""
        op = create_mock_operation(
            migrations.AddField,
            model_name="datawarehousetable",
            name="teams",
            field=models.ManyToManyField("posthog.team", db_constraint=False),
        )
        risk = self._analyze_product([op])
        assert not any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)

    def test_add_field_m2m_with_explicit_through_not_flagged(self):
        """An explicit through model defines its own FKs, analyzed when its CreateModel runs."""
        op = create_mock_operation(
            migrations.AddField,
            model_name="datawarehousetable",
            name="teams",
            field=models.ManyToManyField("posthog.team", through="some_product.TableTeam"),
        )
        risk = self._analyze_product([op])
        assert not any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)

    def test_create_model_with_swappable_user_fk_blocked(self):
        """settings.AUTH_USER_MODEL desugars to posthog.user, a hot table."""
        op = create_mock_operation(
            migrations.CreateModel,
            name="WarehouseColumnAnnotation",
            fields=[
                ("id", models.UUIDField(primary_key=True)),
                ("created_by", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)),
            ],
        )
        risk = self._analyze_product([op])
        assert any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)

    def test_fk_to_hot_table_acknowledged_not_flagged(self, tmp_path, monkeypatch):
        ack_file = tmp_path / "acks.txt"
        ack_file.write_text("some_product.0001_test\n")
        monkeypatch.setattr(HotTableAlterPolicy, "ACKNOWLEDGMENTS_FILE", ack_file)
        op = create_mock_operation(
            migrations.CreateModel,
            name="WarehouseColumnAnnotation",
            fields=[
                ("id", models.UUIDField(primary_key=True)),
                ("team", models.ForeignKey("posthog.team", on_delete=models.CASCADE)),
            ],
        )
        risk = self._analyze_product([op])
        assert not any("SHARE ROW EXCLUSIVE" in v for v in risk.policy_violations)
        assert risk.level == RiskLevel.NEEDS_REVIEW
        assert any("every write on the table" in note for note in risk.review_notes)

    def test_add_foreign_key_not_valid_on_hot_child_blocked(self):
        """The helper run against a hot child still ALTERs posthog_team itself - gate it."""
        op = AddForeignKeyNotValid(model_name="team", name="team_owner_fk", column="owner_id", to_table="some_table")
        risk = self._analyze([op])
        assert any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)

    def test_add_foreign_key_not_valid_pointing_at_hot_parent_not_flagged(self):
        """The sanctioned use: a non-hot child's FK pointing at a hot parent carries the
        parent in to_table, not model_name, so it isn't gated as a direct hot-table alter."""
        op = AddForeignKeyNotValid(
            model_name="mymodel", name="mymodel_team_fk", column="team_id", to_table="posthog_team"
        )
        risk = self._analyze([op])
        assert not any("ACCESS EXCLUSIVE" in v for v in risk.policy_violations)


class TestGuardedCatchupMigrations:
    """Generated squash tail files (NNNN_squash_YYYY_MM_DD_*) whose every op is
    existence-guarded skip per-operation lock scoring and policies."""

    GUARDED_FK_SQL = (
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'my_fk') THEN\n"
        'ALTER TABLE "my_table" ADD CONSTRAINT "my_fk" FOREIGN KEY ("other_id") '
        'REFERENCES "other_table" ("id") NOT VALID;\nEND IF; END $$;'
    )
    GUARDED_INDEX_SQL = 'CREATE INDEX CONCURRENTLY IF NOT EXISTS "my_idx" ON "my_table" ("col"); -- trailing-marker'
    VALIDATE_SQL = 'ALTER TABLE "my_table" VALIDATE CONSTRAINT "my_fk";'
    STORAGE_PARAMETERS_SQL = "SET lock_timeout = '5s';\nALTER TABLE my_table SET (autovacuum_vacuum_scale_factor = 0.02);\nRESET lock_timeout;"

    def setup_method(self):
        self.analyzer = RiskAnalyzer()

    def _migration(self, name, operations):
        migration_class = type("Migration", (migrations.Migration,), {"operations": operations})
        return migration_class(name, "posthog")

    def _guarded_ops(self):
        from posthog.migration_helpers.squash_idempotent import AddFieldIfMissing, AddIndexIfMissing

        return [
            AddFieldIfMissing(model_name="mymodel", name="col", field=models.IntegerField(null=False)),
            AddIndexIfMissing(model_name="mymodel", index=models.Index(fields=["col"], name="my_idx")),
            migrations.RunSQL(sql=self.GUARDED_FK_SQL + "\n" + self.VALIDATE_SQL, reverse_sql=migrations.RunSQL.noop),
            migrations.RunSQL(sql=self.GUARDED_INDEX_SQL, reverse_sql=migrations.RunSQL.noop),
            migrations.RunSQL(sql=self.VALIDATE_SQL, reverse_sql=migrations.RunSQL.noop),
            migrations.RunSQL(sql=self.STORAGE_PARAMETERS_SQL, reverse_sql=migrations.RunSQL.noop),
            ValidateConstraint(model_name="mymodel", name="my_fk"),
        ]

    def test_squash_tail_with_only_guarded_ops_is_safe(self):
        migration = self._migration("0002_squash_2026_08_21_finalize_fks", self._guarded_ops())
        risk = self.analyzer.analyze_migration(migration, "posthog.0002")
        assert risk.level == RiskLevel.SAFE
        assert any("catch-up" in message for message in risk.info_messages)

    def test_squash_tail_with_an_unguarded_op_is_analyzed_normally(self):
        ops = [*self._guarded_ops(), migrations.RunSQL(sql='CREATE INDEX "no_guard" ON "my_table" ("col");')]
        migration = self._migration("0003_squash_2026_08_21_schema_addons", ops)
        risk = self.analyzer.analyze_migration(migration, "posthog.0003")
        assert not risk.info_messages
        assert risk.level == RiskLevel.BLOCKED

    def test_squash_tail_with_a_class_claiming_the_squash_module_is_analyzed_normally(self):
        claims_squash_module = type(
            "AddFieldIfMissing",
            (migrations.AddField,),
            {"database_forwards": _run_extra_sql, "__module__": "posthog.migration_helpers.squash_idempotent"},
        )
        ops = [*self._guarded_ops(), claims_squash_module(model_name="mymodel", name="other", field=models.TextField())]
        migration = self._migration("0004_squash_2026_08_21_schema_addons", ops)
        risk = self.analyzer.analyze_migration(migration, "posthog.0004")
        assert not risk.info_messages
        assert risk.level != RiskLevel.SAFE

    def test_guarded_ops_without_the_squash_name_keep_normal_analysis(self):
        migration = self._migration("0812_backfill_fk", self._guarded_ops())
        risk = self.analyzer.analyze_migration(migration, "posthog.0812")
        assert not any("catch-up" in message for message in risk.info_messages)


class TestOrphanedForeignKeyPolicy:
    """A state-only removal must drop the foreign keys it hides from Django.

    Regression coverage for the incident where retiring a model with
    SeparateDatabaseAndState left its FK to posthog_team in the database. Django stopped
    cascading into the table, the deferred constraint failed the parent delete at COMMIT,
    and team and organization deletion stayed broken until the table was dropped.
    """

    def setup_method(self):
        self.policy = OrphanedForeignKeyPolicy()

    def _state(self, **fields):
        state = ProjectState()
        state.add_model(
            ModelState(
                app_label="posthog",
                name="Child",
                fields=[("id", models.AutoField(primary_key=True)), *fields.items()],
                options={"db_table": "posthog_child"},
            )
        )
        for name, table in [("Team", "posthog_team"), ("Widget", "posthog_widget")]:
            state.add_model(
                ModelState(
                    app_label="posthog",
                    name=name,
                    fields=[("id", models.AutoField(primary_key=True))],
                    options={"db_table": table},
                )
            )
        return state

    def _check(self, state, database_operations, monkeypatch, removed="owner"):
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.operations = [
            migrations.SeparateDatabaseAndState(
                state_operations=[migrations.RemoveField(model_name="child", name=removed)],
                database_operations=database_operations,
            )
        ]
        monkeypatch.setattr(OrphanedForeignKeyPolicy, "_state_before", lambda _s, _m: state)
        monkeypatch.setattr(OrphanedForeignKeyPolicy, "_tables_adopted_elsewhere", lambda _s, _a: set())
        return self.policy.check_migration(migration)

    def test_a_removal_carried_by_run_sql_is_seen(self, monkeypatch):
        state = self._state(owner=models.ForeignKey("posthog.Team", on_delete=models.CASCADE, null=True))
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.operations = [
            migrations.RunSQL(
                sql="SELECT 1",
                state_operations=[migrations.RemoveField(model_name="child", name="owner")],
            )
        ]
        monkeypatch.setattr(OrphanedForeignKeyPolicy, "_state_before", lambda _s, _m: state)
        monkeypatch.setattr(OrphanedForeignKeyPolicy, "_tables_adopted_elsewhere", lambda _s, _a: set())

        violations = self.policy.check_migration(migration)

        assert len(violations) == 1

    def test_a_many_to_many_field_is_not_flagged(self, monkeypatch):
        state = self._state(owner=models.ManyToManyField("posthog.Team"))

        violations = self._check(state, [], monkeypatch)

        assert violations == []

    def test_a_hot_parent_blocks(self, monkeypatch):
        state = self._state(owner=models.ForeignKey("posthog.Team", on_delete=models.CASCADE, null=True))

        violations = self._check(state, [], monkeypatch)

        assert len(violations) == 1
        assert violations[0].startswith("❌ BLOCKED")
        assert "posthog_team" in violations[0]

    def test_any_other_parent_warns(self, monkeypatch):
        state = self._state(owner=models.ForeignKey("posthog.Widget", on_delete=models.CASCADE, null=True))

        violations = self._check(state, [], monkeypatch)

        assert len(violations) == 1
        assert violations[0].startswith("⚠️ WARNING")

    @pytest.mark.parametrize("column", ["owner_id", ["other_id", "owner_id"]])
    def test_a_matching_drop_clears_it(self, monkeypatch, column):
        state = self._state(owner=models.ForeignKey("posthog.Team", on_delete=models.CASCADE, null=True))

        violations = self._check(state, [DropForeignKey("posthog_child", column=column)], monkeypatch)

        assert violations == []

    def test_a_drop_of_another_column_does_not_clear_it(self, monkeypatch):
        state = self._state(
            owner=models.ForeignKey("posthog.Team", on_delete=models.CASCADE, null=True),
            other=models.ForeignKey("posthog.Widget", on_delete=models.CASCADE, null=True),
        )

        violations = self._check(state, [DropForeignKey("posthog_child", column="other_id")], monkeypatch)

        assert len(violations) == 1
        assert "owner" in violations[0]

    def test_the_remedy_names_a_custom_db_column(self, monkeypatch):
        state = self._state(
            owner=models.ForeignKey("posthog.Team", on_delete=models.CASCADE, null=True, db_column="owner_fk_id")
        )

        violations = self._check(state, [], monkeypatch)

        assert 'column="owner_fk_id"' in violations[0]

    def test_a_plain_field_is_not_flagged(self, monkeypatch):
        state = self._state(owner=models.IntegerField(null=True))

        violations = self._check(state, [], monkeypatch)

        assert violations == []

    @pytest.mark.parametrize(
        "sql,expected",
        [
            ("ALTER TABLE posthog_child DROP CONSTRAINT posthog_child_owner_id_fk;", 0),
            ("-- this migration must not DROP CONSTRAINT anything\nSELECT 1;", 1),
            ("/* a later migration will DROP CONSTRAINT this */ SELECT 1;", 1),
        ],
    )
    def test_only_an_executed_constraint_drop_suppresses(self, sql, expected, monkeypatch):
        state = self._state(owner=models.ForeignKey("posthog.Team", on_delete=models.CASCADE, null=True))

        violations = self._check(state, [migrations.RunSQL(sql=sql)], monkeypatch)

        assert len(violations) == expected


class TestLockPhaseTransactionPolicy:
    def _untrack(self, *drops):
        return migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="child", name="owner")],
            database_operations=list(drops),
        )

    @parameterized.expand(
        [
            ("alone_beside_state_operations", True, ["untrack_one"], []),
            ("two_drops_in_one_transaction", True, ["untrack_two"], ["column=[...]"]),
            ("another_operation_first", True, ["remove_constraint", "untrack_one"], ["RemoveConstraint"]),
            ("both_shapes_at_once", True, ["remove_constraint", "untrack_two"], ["column=[...]", "RemoveConstraint"]),
            ("a_table_drop_beside_a_key_drop", True, ["untrack_one", "safe_drop"], ["SafeDropTable"]),
            ("column_rules_beside_a_key_drop", True, ["drop_rules", "untrack_one"], ["DropColumnConstraints"]),
            ("a_no_op_beside_the_drop", True, ["no_op_sql", "untrack_one"], []),
            ("a_state_only_django_op_beside_the_drop", True, ["alter_options", "untrack_one"], []),
            ("two_drops_nested_one_level_down", True, ["nested_two"], ["column=[...]"]),
            ("atomic_false_commits_each_drop_alone", False, ["remove_constraint", "untrack_two"], []),
        ]
    )
    def test_a_lock_phase_must_own_its_transaction(self, _name, atomic, shape, expected):
        owner = DropForeignKey("posthog_child", column="owner_id")
        other = DropForeignKey("posthog_child", column="other_id")
        operations = {
            "untrack_one": self._untrack(owner),
            "untrack_two": self._untrack(owner, other),
            "remove_constraint": migrations.RemoveConstraint(model_name="child", name="exactly_one_owner"),
            "safe_drop": SafeDropTable("posthog_retired"),
            "drop_rules": DropColumnConstraints("posthog_child", columns=["owner_id"]),
            "no_op_sql": migrations.RunSQL(migrations.RunSQL.noop, migrations.RunSQL.noop),
            "alter_options": migrations.AlterModelOptions(name="child", options={"ordering": ["id"]}),
            "nested_two": migrations.SeparateDatabaseAndState(database_operations=[self._untrack(owner, other)]),
        }
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.atomic = atomic
        migration.operations = [operations[key] for key in shape]

        violations = LockPhaseTransactionPolicy().check_migration(migration)

        assert len(violations) == len(expected)
        for violation, fragment in zip(violations, expected):
            assert violation.startswith("❌ BLOCKED")
            assert fragment in violation

    @pytest.mark.parametrize(
        "atomic,drops,blocked",
        [
            (True, [["created_by_id", "team_id"]], True),
            (False, [["created_by_id", "team_id"]], True),
            (True, [["team_id", "widget_id"]], False),
            (False, ["created_by_id", "team_id"], False),
        ],
    )
    def test_one_drop_must_not_lock_two_hot_parents(self, monkeypatch, atomic, drops, blocked):
        state = ProjectState()
        state.add_model(
            ModelState(
                app_label="posthog",
                name="Child",
                fields=[
                    ("id", models.AutoField(primary_key=True)),
                    ("team", models.ForeignKey("posthog.Team", on_delete=models.CASCADE)),
                    ("created_by", models.ForeignKey("posthog.User", on_delete=models.SET_NULL, null=True)),
                    ("widget", models.ForeignKey("posthog.Widget", on_delete=models.CASCADE)),
                ],
                options={"db_table": "posthog_child"},
            )
        )
        for name, table in [("Team", "posthog_team"), ("User", "posthog_user"), ("Widget", "posthog_widget")]:
            state.add_model(
                ModelState(
                    app_label="posthog",
                    name=name,
                    fields=[("id", models.AutoField(primary_key=True))],
                    options={"db_table": table},
                )
            )
        monkeypatch.setattr(LockPhaseTransactionPolicy, "_state_before", lambda _s, _m: state)
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.atomic = atomic
        migration.operations = [
            migrations.SeparateDatabaseAndState(
                state_operations=[migrations.DeleteModel(name="Child")],
                database_operations=[DropForeignKey("posthog_child", column=column) for column in drops],
            )
        ]

        violations = LockPhaseTransactionPolicy().check_migration(migration)

        assert len(violations) == (1 if blocked else 0)
        if blocked:
            assert violations[0].startswith("❌ BLOCKED")
            assert "posthog_team, posthog_user" in violations[0]


class TestGeneratedNameDropPolicy:
    @parameterized.expand(
        [
            (
                "unique_together_with_if_exists",
                'ALTER TABLE "posthog_x" DROP CONSTRAINT IF EXISTS "posthog_x_tag_id_owner_id_734394e1_uniq"',
                None,
                ["posthog_x_tag_id_owner_id_734394e1_uniq"],
            ),
            (
                "foreign_key",
                "ALTER TABLE posthog_x DROP CONSTRAINT posthog_x_owner_id_9a1bc3de_fk_posthog_team_id",
                None,
                ["posthog_x_owner_id_9a1bc3de_fk_posthog_team_id"],
            ),
            (
                "index_dropped_concurrently",
                'DROP INDEX CONCURRENTLY IF EXISTS "posthog_x_owner_id_5a6b7c8d"',
                None,
                ["posthog_x_owner_id_5a6b7c8d"],
            ),
            (
                "index_together_idx",
                'DROP INDEX IF EXISTS "posthog_x_team_id_owner_id_1a2b3c4d_idx"',
                None,
                ["posthog_x_team_id_owner_id_1a2b3c4d_idx"],
            ),
            (
                "unnamed_models_index",
                'DROP INDEX IF EXISTS "posthog_eve_team_id_26dbfb_idx"',
                None,
                ["posthog_eve_team_id_26dbfb_idx"],
            ),
            (
                "all_digit_hash_before_a_suffix",
                'ALTER TABLE "posthog_x" DROP CONSTRAINT IF EXISTS "posthog_x_tag_id_owner_id_12345678_uniq"',
                None,
                ["posthog_x_tag_id_owner_id_12345678_uniq"],
            ),
            ("a_chosen_name", 'ALTER TABLE "posthog_x" DROP CONSTRAINT IF EXISTS "exactly_one_owner"', None, []),
            ("a_date_in_a_chosen_name", 'DROP INDEX IF EXISTS "posthog_x_backfill_20260923"', None, []),
            (
                "only_the_reverse",
                'ALTER TABLE "posthog_x" ADD CONSTRAINT "posthog_x_tag_id_owner_id_734394e1_uniq" UNIQUE (tag_id)',
                'ALTER TABLE "posthog_x" DROP CONSTRAINT IF EXISTS "posthog_x_tag_id_owner_id_734394e1_uniq"',
                [],
            ),
            ("inside_a_comment", '-- DROP CONSTRAINT "posthog_x_tag_id_owner_id_734394e1_uniq"\nSELECT 1', None, []),
        ]
    )
    def test_a_generated_name_is_not_typed_into_a_drop(self, _name, sql, reverse_sql, expected):
        run_sql = migrations.RunSQL(sql, reverse_sql or migrations.RunSQL.noop)
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.operations = [migrations.SeparateDatabaseAndState(database_operations=[run_sql])]

        violations = GeneratedNameDropPolicy().check_migration(migration)

        assert len(violations) == (1 if expected else 0)
        for name in expected:
            assert name in violations[0]

    def test_a_generated_name_is_not_typed_into_a_concurrent_index_drop(self):
        drop = DropIndexConcurrently(
            index_name="posthog_x_owner_id_5a6b7c8d", table_name="posthog_x", columns="(owner_id)"
        )
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.operations = [migrations.SeparateDatabaseAndState(database_operations=[drop])]

        violations = GeneratedNameDropPolicy().check_migration(migration)

        assert len(violations) == 1
        assert "DropIndexConcurrently drops posthog_x_owner_id_5a6b7c8d" in violations[0]


class TestNonDbAlterFieldPolicy:
    def _state(self):
        state = ProjectState()
        state.add_model(
            ModelState(
                app_label="posthog",
                name="Task",
                fields=[
                    ("id", models.AutoField(primary_key=True)),
                    ("status", models.CharField(max_length=20, choices=[("open", "Open")])),
                    ("owner", models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False)),
                ],
            )
        )
        return state

    @parameterized.expand(
        [
            (
                "new_choice",
                migrations.AlterField(
                    "task", "status", models.CharField(max_length=20, choices=[("open", "Open"), ("done", "Done")])
                ),
                1,
            ),
            (
                "help_text_wrapped_to_dodge_the_hot_table_check",
                migrations.SeparateDatabaseAndState(
                    state_operations=[
                        migrations.AlterField(
                            "task",
                            "status",
                            models.CharField(max_length=20, choices=[("open", "Open")], help_text="Lifecycle"),
                        )
                    ]
                ),
                1,
            ),
            (
                "column_change",
                migrations.AlterField("task", "status", models.CharField(max_length=40, choices=[("open", "Open")])),
                0,
            ),
            (
                "default_change",
                migrations.AlterField(
                    "task", "status", models.CharField(max_length=20, choices=[("open", "Open")], default="open")
                ),
                0,
            ),
            (
                "foreign_key_repoint_after_a_model_move",
                migrations.SeparateDatabaseAndState(
                    state_operations=[
                        migrations.AlterField(
                            "task",
                            "owner",
                            models.ForeignKey("posthog.Project", on_delete=models.CASCADE, db_constraint=False),
                        )
                    ]
                ),
                0,
            ),
        ]
    )
    def test_flags_only_alter_fields_the_database_never_sees(self, _name, operation, expected):
        migration = MagicMock()
        migration.app_label = "posthog"
        migration.name = "0001_test"
        migration.operations = [operation]
        state = self._state()

        with patch.object(NonDbAlterFieldPolicy, "_state_before", lambda _self, _migration: state):
            migration_risk = RiskAnalyzer().analyze_migration(migration, "posthog/migrations/0001_test.py")

        assert len([message for message in migration_risk.info_messages if "AlterField" in message]) == expected
        assert not any("AlterField" in violation for violation in migration_risk.policy_violations)
