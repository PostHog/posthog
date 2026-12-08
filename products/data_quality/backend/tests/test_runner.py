from datetime import UTC, datetime
from uuid import uuid4

from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.printer import prepare_ast_for_printing

from posthog.clickhouse.query_tagging import Feature, Product, QueryTags, get_query_tags
from posthog.errors import CHQueryErrorUnknownIdentifier
from posthog.models.team import Team
from posthog.models.user import User

from products.data_catalog.backend.facade.api import upsert_metric
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_quality.backend.facade.enums import (
    CheckRunStatus,
    CheckSeverity,
    CheckType,
    SubjectStatus,
    SubjectType,
    SuiteRunTrigger,
)
from products.data_quality.backend.logic.runner import SUBJECT_NAME_TAKEN, run_check
from products.data_quality.backend.logic.staged_audit import StagedSubjectOverride
from products.data_quality.backend.models import DataQualityCheck, DataQualityCheckRun, DataQualitySuiteRun
from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

RUNNER_QUERY = "products.data_quality.backend.logic.runner.execute_hogql_query"
STAGED_FOLDER = "query_2000000000000"
SAVED_QUERY_SQL = "products.data_modeling.backend.logic.saved_query_reads.get_saved_query_sql"
CREATE_NOTIFICATION = "products.data_quality.backend.logic.notifications.create_notification"
CLICKHOUSE_EXECUTE = "posthog.hogql.query.sync_execute"
REFRESH_VIEW_COLUMNS = "products.data_modeling.backend.facade.api.refresh_view_columns"


class _Response:
    def __init__(self, columns: list[str], row: list) -> None:
        self.columns = columns
        self.results = [row]


class TestCheckRunner(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="orders", query={"kind": "HogQLQuery", "query": "SELECT 1 AS customer_id"}
        )
        self.suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=SuiteRunTrigger.MANUAL, created_by=self.user
        )

    def _materialize_view(self) -> None:
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="_key", access_secret="_secret")
        self.view.table = DataWarehouseTable.objects.create(
            name="orders",
            team=self.team,
            columns={"customer_id": "String"},
            credential=credential,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern="http://localhost:19000/bucket/team_1_model_x/modeling/orders",
            queryable_folder="query_1000000000000",
        )
        self.view.is_materialized = True
        self.view.save()

    def _check(self, **kwargs) -> DataQualityCheck:
        defaults = {
            "team": self.team,
            "subject_type": SubjectType.VIEW,
            "saved_query_id": self.view.id,
            "subject_name": "orders",
            "check_type": CheckType.NOT_NULL,
            "column_name": "customer_id",
            "fingerprint": uuid4().hex,
        }
        return DataQualityCheck.objects.for_team(self.team.id).create(**{**defaults, **kwargs})

    def _metric_check(self, **overrides: object) -> DataQualityCheck:
        metric = upsert_metric(
            team=self.team,
            user=self.user,
            name="revenue",
            description="Revenue",
            definition={"kind": "HogQLQuery", "query": "SELECT 1 AS value"},
        )
        return self._check(
            subject_type=SubjectType.METRIC,
            saved_query_id=None,
            metric_id=metric.id,
            check_type=CheckType.CUSTOM_SQL,
            column_name="",
            config={"query": "SELECT * FROM {metric} WHERE value < 1"},
            **overrides,
        )

    @parameterized.expand(
        [
            ("passed", 0, None, CheckRunStatus.PASSED),
            ("failed", 3, None, CheckRunStatus.FAILED),
            ("errored", 0, RuntimeError("Execution failed"), CheckRunStatus.ERRORED),
        ]
    )
    def test_metric_sql_uses_the_common_result_path(
        self, _name: str, count: int, error: Exception | None, expected: CheckRunStatus
    ) -> None:
        check = self._metric_check()
        self.suite_run.created_by = self.user
        with patch(
            RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [count, count]), side_effect=error
        ):
            outcome = run_check(check, self.suite_run, self.team)
        assert outcome.status == expected
        assert outcome.failed_row_count == (None if error else count)
        assert DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check).status == expected

    @parameterized.expand(
        [
            ("manual", SuiteRunTrigger.MANUAL, True, True, False),
            ("manual_missing_initiator", SuiteRunTrigger.MANUAL, False, True, True),
            ("scheduled_creator", SuiteRunTrigger.SCHEDULED, False, True, False),
            ("scheduled_missing_author", SuiteRunTrigger.SCHEDULED, False, False, True),
        ]
    )
    def test_metric_run_requires_the_correct_principal(
        self, _name: str, trigger: SuiteRunTrigger, initiator: bool, author: bool, errors: bool
    ) -> None:
        check = self._metric_check(created_by=self.user if author else None)
        self.suite_run.trigger = trigger
        self.suite_run.created_by = self.user if initiator else None
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])) as query:
            outcome = run_check(check, self.suite_run, self.team)
        assert outcome.status == (CheckRunStatus.ERRORED if errors else CheckRunStatus.PASSED)
        if errors:
            query.assert_not_called()
        else:
            assert query.call_args.kwargs["user"] == self.user
            assert query.call_args.kwargs["bypass_warehouse_access_control"] is False

    def test_metric_definition_drift_reaches_the_next_execution(self) -> None:
        check = self._metric_check()
        self.suite_run.created_by = self.user

        def execute_with_resolution(
            *, query: ast.SelectQuery, team: Team, user: User, bypass_warehouse_access_control: bool, **kwargs: object
        ) -> _Response:
            prepare_ast_for_printing(
                query,
                HogQLContext(
                    team_id=team.id,
                    user=user,
                    enable_select_queries=True,
                    bypass_warehouse_access_control=bypass_warehouse_access_control,
                ),
                "clickhouse",
            )
            return _Response(["failure_count", "observed_value"], [0, 0])

        with patch(RUNNER_QUERY, side_effect=execute_with_resolution):
            assert run_check(check, self.suite_run, self.team).status == CheckRunStatus.PASSED
            upsert_metric(
                team=self.team,
                user=self.user,
                name="revenue",
                description="Revenue",
                definition={"kind": "HogQLQuery", "query": "SELECT 1 AS replacement"},
                overwrite=True,
            )
            outcome = run_check(check, self.suite_run, self.team)
        assert outcome.status == CheckRunStatus.ERRORED
        assert "value" in outcome.error

    @parameterized.expand(
        [
            ("no_failing_rows", 0, CheckRunStatus.PASSED),
            ("failing_rows", 7, CheckRunStatus.FAILED),
        ]
    )
    def test_zero_failing_rows_passes(self, _name, failure_count: int, expected: CheckRunStatus) -> None:
        check = self._check()
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [failure_count, 7])):
            outcome = run_check(check, self.suite_run, self.team)

        assert outcome.status == expected
        assert outcome.failed_row_count == failure_count

    @parameterized.expand(
        [
            ("within_bounds", {"min": 1, "max": 100}, 50, CheckRunStatus.PASSED),
            ("below_min", {"min": 10}, 5, CheckRunStatus.FAILED),
            ("above_max", {"max": 10}, 5000, CheckRunStatus.FAILED),
            ("on_the_boundary", {"min": 5, "max": 5}, 5, CheckRunStatus.PASSED),
        ]
    )
    def test_row_count_compares_the_observed_count_to_bounds(
        self, _name, config: dict, observed: int, expected: CheckRunStatus
    ) -> None:
        check = self._check(check_type=CheckType.ROW_COUNT, column_name="", config=config)
        with patch(RUNNER_QUERY, return_value=_Response(["observed_value"], [observed])):
            outcome = run_check(check, self.suite_run, self.team)

        assert outcome.status == expected
        assert outcome.failed_row_count is None
        assert outcome.observed_value == observed

    def test_a_broken_check_is_recorded_as_errored_rather_than_raised(self) -> None:
        check = self._check(check_type=CheckType.CUSTOM_SQL, column_name="", config={"query": "not a query at all"})

        outcome = run_check(check, self.suite_run, self.team)

        assert outcome.status == CheckRunStatus.ERRORED
        run = DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check)
        assert run.status == CheckRunStatus.ERRORED
        assert run.error

    def test_a_gone_subject_is_skipped_and_marks_the_check_orphaned(self) -> None:
        check = self._check()
        self.view.soft_delete()

        outcome = run_check(check, self.suite_run, self.team)

        check.refresh_from_db()
        assert outcome.status == CheckRunStatus.SKIPPED
        assert check.subject_status == SubjectStatus.ORPHANED

    def test_a_hard_deleted_subject_is_skipped_without_a_history_row(self) -> None:
        check = self._check(saved_query_id=None)

        outcome = run_check(check, self.suite_run, self.team)

        check.refresh_from_db()
        assert outcome.status == CheckRunStatus.SKIPPED
        assert check.subject_status == SubjectStatus.ORPHANED
        assert not DataQualityCheckRun.objects.for_team(self.team.id).filter(quality_check=check).exists()

    def test_a_renamed_subject_heals_the_denormalized_name(self) -> None:
        check = self._check()
        self.view.name = "orders_v2"
        self.view.save()

        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])):
            run_check(check, self.suite_run, self.team)

        check.refresh_from_db()
        assert check.subject_name == "orders_v2"

    def test_observed_value_is_recorded_on_a_pass(self) -> None:
        check = self._check(check_type=CheckType.FRESHNESS, column_name="created_at", config={"max_age_minutes": 60})
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 42.0])):
            run_check(check, self.suite_run, self.team)

        run = DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check)
        assert run.status == CheckRunStatus.PASSED
        assert run.observed_value == 42.0

    def test_the_check_query_is_tagged_with_this_product_and_the_check_it_came_from(self) -> None:
        check = self._check()
        captured: list[QueryTags] = []

        def capture(*args, **kwargs) -> _Response:
            captured.append(get_query_tags())
            return _Response(["failure_count", "observed_value"], [0, 0])

        with patch(RUNNER_QUERY, side_effect=capture):
            run_check(check, self.suite_run, self.team)

        tags = captured[0]
        assert (tags.product, tags.feature) == (Product.DATA_QUALITY, Feature.DATA_QUALITY_CHECK)
        assert tags.data_quality_check_id == str(check.id)
        assert tags.data_quality_check_type == CheckType.NOT_NULL
        assert tags.data_quality_subject_type == SubjectType.VIEW
        assert tags.data_quality_subject_id == str(self.view.id)

    @parameterized.expand(
        [
            ("published", False, "SELECT * FROM orders WHERE isNull(customer_id)"),
            (
                "staged",
                True,
                "WITH orders AS (SELECT 1 AS customer_id) SELECT * FROM orders WHERE isNull(customer_id)",
            ),
        ]
    )
    def test_the_stored_query_selects_failing_rows(self, _name: str, audit_staged: bool, expected: str) -> None:
        self._materialize_view()
        check = self._check()
        staged = (
            StagedSubjectOverride(saved_query_id=str(self.view.id), queryable_folder=STAGED_FOLDER)
            if audit_staged
            else None
        )
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [3, 3])) as query:
            run_check(check, self.suite_run, self.team, staged=staged)

        run = DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check)
        assert (run.compiled_query, run.audited_staged_refresh) == (expected, audit_staged)
        assert query.call_args.kwargs["user"] == self.user

    def test_a_staged_run_still_audits_when_its_replay_query_cannot_be_built(self) -> None:
        self._materialize_view()
        check = self._check()
        staged = StagedSubjectOverride(saved_query_id=str(self.view.id), queryable_folder=STAGED_FOLDER)
        with (
            patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [3, 3])),
            patch(SAVED_QUERY_SQL, side_effect=RuntimeError("database unavailable")),
        ):
            outcome = run_check(check, self.suite_run, self.team, staged=staged)

        assert (outcome.status, outcome.failed_row_count, outcome.compiled_query) == (CheckRunStatus.FAILED, 3, "")

    @parameterized.expand(
        [
            # A manual run executes as its initiator so HogQL enforces that user's warehouse access:
            # a custom_sql check can't reach an object its author was denied.
            ("manual_with_user", SuiteRunTrigger.MANUAL, True, False),
            # No actor to authorize against, so the bypass stays -- otherwise every warehouse check errors.
            ("manual_without_user", SuiteRunTrigger.MANUAL, False, True),
            ("materialization_ignores_creator", SuiteRunTrigger.MATERIALIZATION, True, True),
        ]
    )
    def test_warehouse_access_control_is_enforced_only_for_user_initiated_runs(
        self, _name, trigger: SuiteRunTrigger, with_user: bool, expected_bypass: bool
    ) -> None:
        self._materialize_view()
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=trigger, created_by=self.user if with_user else None
        )
        check = self._check()
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])) as query:
            run_check(check, suite_run, self.team)

        assert query.call_args.kwargs["bypass_warehouse_access_control"] is expected_bypass
        assert query.call_args.kwargs["user"] == (None if expected_bypass else self.user)

    def _referencing_check(self, check_type: CheckType, created_by, **overrides) -> DataQualityCheck:
        # Both types read beyond their declared subject: custom_sql over arbitrary SQL, relationships
        # over a target subject. The relationships target must resolve so the check compiles.
        if check_type == CheckType.RELATIONSHIPS:
            target = DataWarehouseSavedQuery.objects.create(
                team=self.team, name="customers", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
            )
            config = {"to_subject_type": SubjectType.VIEW, "to_subject_uuid": str(target.id), "to_column": "id"}
            return self._check(
                check_type=check_type, column_name="customer_id", config=config, created_by=created_by, **overrides
            )
        return self._check(
            check_type=check_type, column_name="", config={"query": "select 1"}, created_by=created_by, **overrides
        )

    @parameterized.expand([("custom_sql", CheckType.CUSTOM_SQL), ("relationships", CheckType.RELATIONSHIPS)])
    def test_an_automated_referencing_check_runs_as_its_author(self, _name, check_type: CheckType) -> None:
        # An automated run has no initiator, but a check that reads beyond its declared subject isn't
        # constrained to it, so it executes as the check's author to enforce that user's warehouse ACL
        # rather than bypassing it -- otherwise a check outlives its author's access to what it reads.
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=SuiteRunTrigger.MATERIALIZATION
        )
        check = self._referencing_check(check_type, created_by=self.user)
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])) as query:
            run_check(check, suite_run, self.team)

        assert query.call_args.kwargs["bypass_warehouse_access_control"] is False
        assert query.call_args.kwargs["user"] == self.user

    def test_an_automated_posthog_table_check_runs_as_its_author(self) -> None:
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=SuiteRunTrigger.SCHEDULED
        )
        check = self._check(
            subject_type=SubjectType.POSTHOG_TABLE,
            saved_query_id=None,
            posthog_table="events",
            subject_name="events",
            column_name="properties.$browser",
            created_by=self.user,
        )
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])) as query:
            run_check(check, suite_run, self.team)

        assert query.call_args.kwargs["bypass_warehouse_access_control"] is False
        assert query.call_args.kwargs["user"] == self.user

    @parameterized.expand(
        [
            ("stored_table_column", SubjectType.TABLE, CheckType.NOT_NULL, "customer_id", False),
            ("unknown_table_column", SubjectType.TABLE, CheckType.NOT_NULL, "customer", True),
            ("dotted_table_column", SubjectType.TABLE, CheckType.NOT_NULL, "customer.email", True),
            ("star_column", SubjectType.TABLE, CheckType.NOT_NULL, "*", True),
            ("row_count_ignores_its_column", SubjectType.TABLE, CheckType.ROW_COUNT, "customer.email", False),
            ("non_materialized_view", SubjectType.VIEW, CheckType.NOT_NULL, "customer_id", True),
        ]
    )
    def test_an_automated_check_runs_as_its_author_unless_it_reads_only_its_subject(
        self, _name: str, subject_type: SubjectType, check_type: CheckType, column_name: str, runs_as_author: bool
    ) -> None:
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=SuiteRunTrigger.SCHEDULED
        )
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name="customers_raw",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://bucket/customers_raw",
            columns={"customer_id": "String"},
        )
        subject = (
            {"saved_query_id": self.view.id}
            if subject_type == SubjectType.VIEW
            else {"saved_query_id": None, "table": table, "subject_name": table.name}
        )
        check = self._check(
            subject_type=subject_type,
            check_type=check_type,
            column_name=column_name,
            config={"min": 0} if check_type == CheckType.ROW_COUNT else {},
            created_by=self.user,
            **subject,
        )

        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])) as query:
            run_check(check, suite_run, self.team)

        assert query.call_args.kwargs["bypass_warehouse_access_control"] is not runs_as_author
        assert query.call_args.kwargs["user"] == (self.user if runs_as_author else None)

    def _sync_a_table_named(self, name: str) -> None:
        DataWarehouseTable.objects.create(
            team=self.team,
            name=name,
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern=f"s3://bucket/synced_{name}",
            columns={"customer_id": "String", "id": "String"},
        )

    @parameterized.expand([("subject", "orders"), ("relationships_target", "customers")])
    def test_a_check_whose_subject_or_target_name_is_taken_errors_without_running(
        self, _name: str, taken_name: str
    ) -> None:
        self._materialize_view()
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=SuiteRunTrigger.SCHEDULED
        )
        check = self._referencing_check(CheckType.RELATIONSHIPS, created_by=self.user)
        self._sync_a_table_named(taken_name)

        with patch(RUNNER_QUERY) as query:
            outcome = run_check(check, suite_run, self.team)

        assert (outcome.status, outcome.error) == (CheckRunStatus.ERRORED, SUBJECT_NAME_TAKEN)
        query.assert_not_called()

    def test_a_check_whose_name_moves_to_a_new_table_during_a_column_refresh_errors(self) -> None:
        self._materialize_view()
        check = self._check()
        clickhouse_calls: list[str] = []
        refresh_tags: list[QueryTags] = []

        def table_synced_while_the_query_runs(sql: str, *_args, **_kwargs):
            clickhouse_calls.append(sql)
            if len(clickhouse_calls) == 1:
                self._sync_a_table_named("orders")
                raise CHQueryErrorUnknownIdentifier("Unknown identifier", code=47)
            return [(3, 3)], [("failure_count", "UInt64"), ("observed_value", "Float64")]

        def refresh_under_the_check_tags(*_args, **_kwargs):
            refresh_tags.append(get_query_tags().model_copy())
            return {self.view.id}

        with (
            patch(CLICKHOUSE_EXECUTE, side_effect=table_synced_while_the_query_runs),
            patch(REFRESH_VIEW_COLUMNS, side_effect=refresh_under_the_check_tags),
        ):
            outcome = run_check(check, self.suite_run, self.team)

        assert (outcome.status, outcome.error) == (CheckRunStatus.ERRORED, SUBJECT_NAME_TAKEN)
        assert len(clickhouse_calls) == 1
        assert [(tags.data_quality_check_id, tags.data_quality_subject_id) for tags in refresh_tags] == [
            (str(check.id), str(self.view.id))
        ]

    @parameterized.expand([("custom_sql", CheckType.CUSTOM_SQL), ("relationships", CheckType.RELATIONSHIPS)])
    def test_a_manual_referencing_check_without_an_initiator_never_reaches_the_warehouse(
        self, _name, check_type: CheckType
    ) -> None:
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=SuiteRunTrigger.MANUAL
        )
        check = self._referencing_check(check_type, created_by=self.user)

        with patch(RUNNER_QUERY) as query:
            outcome = run_check(check, suite_run, self.team)

        assert outcome.status == CheckRunStatus.ERRORED
        query.assert_not_called()

    @parameterized.expand([("view",), ("metric",)])
    def test_an_edited_referencing_check_runs_as_whoever_last_changed_it(self, subject_type: str) -> None:
        # The creator may never have seen what the check reads now, and may have lost access to it;
        # the editor is the one whose warehouse ACL was checked against the current definition.
        editor = User.objects.create_and_join(self.organization, "editor@posthog.com", None)
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=SuiteRunTrigger.MATERIALIZATION
        )
        check = (
            self._metric_check(created_by=self.user, definition_author=editor)
            if subject_type == "metric"
            else self._referencing_check(CheckType.CUSTOM_SQL, created_by=self.user, definition_author=editor)
        )

        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])) as query:
            run_check(check, suite_run, self.team)

        assert query.call_args.kwargs["user"] == editor

    @parameterized.expand(
        [
            ("passing_run_stamps_it", CheckRunStatus.PASSED, [0, 0], True),
            ("failing_run_leaves_the_earlier_success", CheckRunStatus.FAILED, [3, 3], False),
        ]
    )
    def test_the_last_success_is_denormalized_onto_the_check(self, _name, expected_status, row, advances) -> None:
        # "Failing since when" can be older than any page of run history, so it cannot be derived
        # from the runs a caller fetches.
        earlier = datetime(2020, 1, 1, tzinfo=UTC)
        check = self._check(last_succeeded_at=earlier)

        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], row)):
            outcome = run_check(check, self.suite_run, self.team)

        assert outcome.status == expected_status
        check.refresh_from_db()
        last_succeeded_at = check.last_succeeded_at
        assert last_succeeded_at is not None
        assert (last_succeeded_at > earlier) is advances

    def test_a_failing_run_cannot_erase_a_success_recorded_beside_it(self) -> None:
        # Batches load their checks up front, so a failing run holds whatever last_succeeded_at said
        # then. Writing the column back would undo a pass another batch committed in between.
        check = self._check(last_succeeded_at=None)
        stale = DataQualityCheck.objects.for_team(self.team.id).get(id=check.id)
        succeeded_at = datetime(2026, 1, 1, tzinfo=UTC)
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(last_succeeded_at=succeeded_at)

        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [3, 3])):
            run_check(stale, self.suite_run, self.team)

        stale.refresh_from_db()
        assert stale.last_succeeded_at == succeeded_at

    def test_the_failing_streak_starts_at_the_first_failure_and_a_pass_ends_it(self) -> None:
        check = self._check()
        failing = _Response(["failure_count", "observed_value"], [3, 3])

        with patch(RUNNER_QUERY, return_value=failing):
            run_check(check, self.suite_run, self.team)
        check.refresh_from_db()
        started_at = check.failing_since
        assert started_at is not None

        with patch(RUNNER_QUERY, return_value=failing):
            run_check(check, self.suite_run, self.team)
        check.refresh_from_db()
        assert check.failing_since == started_at

        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])):
            run_check(check, self.suite_run, self.team)
        check.refresh_from_db()
        assert check.failing_since is None

    def test_a_skipped_run_ends_the_failing_streak(self) -> None:
        # A skip means the subject is gone, so the check is no longer failing. Leaving failing_since
        # set would make the next failure measure its age from the pre-skip failure rather than from
        # when it started failing again.
        check = self._check()
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [3, 3])):
            run_check(check, self.suite_run, self.team)
        check.refresh_from_db()
        assert check.failing_since is not None

        self.view.soft_delete()
        outcome = run_check(check, self.suite_run, self.team)

        assert outcome.status == CheckRunStatus.SKIPPED
        check.refresh_from_db()
        assert check.failing_since is None

    def test_an_errored_run_starts_the_failing_streak_too(self) -> None:
        check = self._check(check_type=CheckType.CUSTOM_SQL, column_name="", config={"query": "not a query at all"})

        outcome = run_check(check, self.suite_run, self.team)

        assert outcome.status == CheckRunStatus.ERRORED
        check.refresh_from_db()
        assert check.failing_since is not None

    def test_a_run_snapshots_the_definition_it_executed(self) -> None:
        # History has to keep reading as what actually ran, even after the definition is edited.
        check = self._check(
            check_type=CheckType.ROW_COUNT, column_name="", config={"min": 1}, severity=CheckSeverity.WARN
        )
        with patch(RUNNER_QUERY, return_value=_Response(["observed_value"], [7])):
            run_check(check, self.suite_run, self.team)

        run = DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check)
        assert run.check_config == {"min": 1}
        assert run.check_severity == CheckSeverity.WARN
        # An empty list, never null: a type that cannot reach past its own subject has to read as
        # "read nothing" rather than as history nobody can judge.
        assert run.referenced_subjects == []

    @parameterized.expand([("custom_sql", CheckType.CUSTOM_SQL), ("relationships", CheckType.RELATIONSHIPS)])
    def test_a_run_pins_the_subjects_it_read_beyond_its_own(self, _name, check_type: CheckType) -> None:
        # Recording the name would stop naming what the run read the moment the object is deleted and
        # somebody takes the name back, which is how history over a denied subject gets handed over.
        target = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="customers", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        backing_table = DataWarehouseTable.objects.create(
            team=self.team,
            name=target.name,
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern=f"s3://bucket/{target.folder_path}/{target.normalized_name}",
        )
        target.table = backing_table
        target.is_materialized = True
        target.save(update_fields=["table", "is_materialized"])
        is_custom_sql = check_type == CheckType.CUSTOM_SQL
        check = self._check(
            check_type=check_type,
            column_name="" if is_custom_sql else "customer_id",
            config=(
                {"query": "SELECT 1 FROM customers"}
                if is_custom_sql
                else {"to_subject_type": SubjectType.VIEW, "to_subject_uuid": str(target.id), "to_column": "id"}
            ),
        )
        with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [0, 0])):
            run_check(check, self.suite_run, self.team)

        run = DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check)
        assert run.referenced_subjects == [{"subject_type": SubjectType.VIEW, "subject_uuid": str(target.id)}]
        # The gate asks whether each entry is contained in the caller's readable set, and an entry
        # missing a key is contained in more than it should be. Exactly these two keys, both strings.
        entry = run.referenced_subjects[0]
        assert set(entry) == {"subject_type", "subject_uuid"}
        assert all(isinstance(value, str) for value in entry.values())

    @parameterized.expand([("custom_sql", CheckType.CUSTOM_SQL), ("relationships", CheckType.RELATIONSHIPS)])
    def test_an_automated_referencing_check_without_an_author_errors_without_running(
        self, _name, check_type: CheckType
    ) -> None:
        # No initiator and no author means nobody to authorize the referenced subject against, so the
        # run is errored rather than executed with the warehouse ACL bypassed.
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=SuiteRunTrigger.MATERIALIZATION
        )
        check = self._referencing_check(check_type, created_by=None)
        with patch(RUNNER_QUERY) as query:
            outcome = run_check(check, suite_run, self.team)

        query.assert_not_called()
        assert outcome.status == CheckRunStatus.ERRORED

    def test_a_failing_run_records_the_outcome_without_notifying(self) -> None:
        check = self._check(last_status=CheckRunStatus.PASSED, severity=CheckSeverity.ERROR)

        with patch(CREATE_NOTIFICATION) as create_notification:
            with patch(RUNNER_QUERY, return_value=_Response(["failure_count", "observed_value"], [3, 3])):
                outcome = run_check(check, self.suite_run, self.team)

        create_notification.assert_not_called()
        assert outcome.status == CheckRunStatus.FAILED
        check.refresh_from_db()
        assert check.last_status == CheckRunStatus.FAILED
