from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import CompilationTimeLimitExceededError
from posthog.hogql.printer import prepare_ast_for_printing

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user import User

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.authorization.backend.facade.contracts import Subject
from products.data_catalog.backend.facade.api import upsert_metric
from products.data_catalog.backend.facade.models import Metric
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_quality.backend.facade.enums import SubjectType
from products.data_quality.backend.logic.checks import upsert_check
from products.data_quality.backend.logic.exceptions import SubjectAccessUnverifiable
from products.data_quality.backend.logic.permissions import restrict_subject_types, writable_subjects
from products.data_quality.backend.logic.posthog_tables import by_name
from products.data_quality.backend.logic.runner import CheckOutcome, run_check
from products.data_quality.backend.logic.subject_access import (
    DeferredDatabase,
    DenialContext,
    definition_reads_unreadable_subject,
    denial_context,
    hidden_check_ids,
    pin_referenced_subjects,
    readable_subjects,
    referenced_subject_names,
    subject_metadata,
    without_denied_runs,
)
from products.data_quality.backend.logic.subjects import resolve_subject
from products.data_quality.backend.models import DataQualityCheck, DataQualityCheckRun, DataQualitySuiteRun
from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource

_COLUMN_READS_BEYOND_SUBJECT = [
    ("join", "table", "revenue.amount"),
    ("join_behind_a_table_qualifier", "table", "orders.revenue.amount"),
    ("saved_expression", "table", "revenue_amount"),
    ("view_source", "view", "amount"),
]


class TestMetricSubjectAccess(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.metric_table = DataWarehouseTable.objects.create(
            team=self.team,
            name="revenue_rows",
            format="Parquet",
            url_pattern="s3://bucket/revenue",
            columns={"amount": {"clickhouse": "Int64", "hogql": "integer"}},
        )
        self.extra_view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="thresholds", query={"kind": "HogQLQuery", "query": "SELECT 1 AS minimum"}
        )
        self.metric = upsert_metric(
            team=self.team,
            user=self.user,
            name="revenue",
            description="Revenue",
            definition={"kind": "HogQLQuery", "query": "SELECT amount FROM revenue_rows"},
        )
        self.subject = resolve_subject(self.team.id, "metric", self.metric.id)
        self.config = {"query": "SELECT * FROM {metric} WHERE amount < (SELECT minimum FROM thresholds)"}

    @parameterized.expand(
        [("metric_table", {"revenue_rows"}, True), ("extra_table", {"thresholds"}, True), ("allowed", set(), False)]
    )
    def test_composed_references_control_access(self, _name: str, denied: set[str], expected: bool) -> None:
        context = DenialContext(
            readable=readable_subjects(self.team.id, denied),
            denied=denied,
            database=DeferredDatabase.built(Database.create_for(team=self.team, user=self.user)),
            metadata=subject_metadata(self.team.id),
        )
        assert (
            definition_reads_unreadable_subject(self.team.id, "custom_sql", self.config, context, subject=self.subject)
            is expected
        )

    @parameterized.expand(
        [
            ("disabled_viewer", False, "viewer"),
            ("disabled_editor", False, "editor"),
            ("enabled_viewer", True, "viewer"),
            ("enabled_editor", True, "editor"),
        ]
    )
    def test_context_preserves_specific_grants_and_denies_ungranted_dependencies(
        self, _name: str, enforce_warehouse_access: bool, access_level: str
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        member = self._create_user("member@example.com")
        membership = member.organization_memberships.get(organization=self.organization)
        source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
        self.metric_table.external_data_source = source
        self.metric_table.save(update_fields=["external_data_source"])
        granted_table = DataWarehouseTable.objects.create(
            team=self.team,
            name="granted_rows",
            format="Parquet",
            url_pattern="s3://bucket/granted",
            columns={"amount": {"clickhouse": "Int64", "hogql": "integer"}},
        )
        ungranted_table = DataWarehouseTable.objects.create(
            team=self.team,
            name="ungranted_rows",
            format="Parquet",
            url_pattern="s3://bucket/ungranted",
            columns={"amount": {"clickhouse": "Int64", "hogql": "integer"}},
        )
        ungranted_view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="ungranted_view", query={"kind": "HogQLQuery", "query": "SELECT 1 AS amount"}
        )
        for name in ["ungranted_rows", "ungranted_view"]:
            Metric.objects.for_team(self.team.id).create(
                team=self.team,
                name=f"metric_{name}",
                definition={"kind": "HogQLQuery", "query": f"SELECT 1 AS amount FROM {name}"},
                referenced_table_names=[name],
            )
        AccessControl.objects.create(team=self.team, resource="warehouse_objects", access_level="none")
        for resource, identifier in [
            ("warehouse_table", granted_table.id),
            ("warehouse_view", self.extra_view.id),
            ("external_data_source", source.id),
        ]:
            AccessControl.objects.create(
                team=self.team,
                resource=resource,
                resource_id=str(identifier),
                organization_member=membership,
                access_level=access_level,
            )
        cache.clear()
        access = UserAccessControl(member, team=self.team)
        with patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda name, *args, **kwargs: (
                enforce_warehouse_access and name == "hogql-warehouse-access-control"
            ),
        ):
            database = Database.create_for(team=self.team, user=member, user_access_control=access)
            context = denial_context(self.team, Subject(user_id=member.id), database)

        assert context.readable.table_ids == frozenset({self.metric_table.id, granted_table.id})
        assert context.readable.view_ids == frozenset({self.extra_view.id})
        assert context.readable.metric_ids == frozenset({self.metric.id})
        assert {ungranted_table.name, ungranted_view.name} <= context.denied
        assert not definition_reads_unreadable_subject(
            self.team.id, "custom_sql", self.config, context, subject=self.subject
        )
        for name in [ungranted_table.name, ungranted_view.name]:
            assert definition_reads_unreadable_subject(
                self.team.id,
                "custom_sql",
                {"query": f"SELECT * FROM {{metric}} WHERE amount < (SELECT 1 FROM {name})"},
                context,
                subject=self.subject,
            )
        writable = writable_subjects(context, self.team, Subject(user_id=member.id), allowed=frozenset(SubjectType))
        assert writable.table_ids == (context.readable.table_ids if access_level == "editor" else frozenset())
        assert writable.view_ids == (context.readable.view_ids if access_level == "editor" else frozenset())

    def test_pins_both_saved_metric_and_check_references(self) -> None:
        assert set(referenced_subject_names(self.team.id, "custom_sql", self.config, subject=self.subject)) == {
            "revenue_rows",
            "thresholds",
        }
        pinned = pin_referenced_subjects(self.team.id, "custom_sql", self.config, subject=self.subject)
        assert pinned is not None
        assert {(ref["subject_type"], ref["subject_uuid"]) for ref in pinned} == {
            ("table", str(self.metric_table.id)),
            ("view", str(self.extra_view.id)),
        }

    def test_a_warehouse_table_named_after_a_system_table_is_not_pinned(self) -> None:
        shadow = DataWarehouseTable.objects.create(
            team=self.team,
            name="system_annotations",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://bucket/system_annotations",
        )

        pinned = pin_referenced_subjects(
            self.team.id,
            "custom_sql",
            {"query": "SELECT * FROM {metric} WHERE amount < (SELECT 1 FROM system.annotations)"},
            subject=self.subject,
        )

        assert pinned is not None
        assert ("table", str(shadow.id)) not in {(ref["subject_type"], ref["subject_uuid"]) for ref in pinned}

    def test_a_direct_connection_table_does_not_shadow_the_view_of_the_same_name(self) -> None:
        DataWarehouseTable.objects.create(
            team=self.team,
            name=self.extra_view.name,
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://bucket/thresholds",
            external_data_source=ExternalDataSource.objects.create(
                team=self.team, source_type="Postgres", access_method=ExternalDataSource.AccessMethod.DIRECT
            ),
        )

        pinned = pin_referenced_subjects(self.team.id, "custom_sql", self.config, subject=self.subject)

        assert pinned is not None
        assert ("view", str(self.extra_view.id)) in {(ref["subject_type"], ref["subject_uuid"]) for ref in pinned}

    @parameterized.expand([("allowed", set(), True), ("denied", {"revenue_rows"}, False)])
    def test_readable_metric_identity_controls_history(self, _name: str, denied: set[str], expected: bool) -> None:
        check, suite = self._check_and_suite()
        run = DataQualityCheckRun.objects.for_team(self.team.id).create(
            team=self.team,
            quality_check=check,
            suite_run=suite,
            subject_type="metric",
            subject_uuid=self.metric.id,
            subject_name=self.metric.name,
            check_type="custom_sql",
            check_fingerprint=check.fingerprint,
            referenced_subjects=[],
            status="passed",
        )
        readable = readable_subjects(self.team.id, denied)
        assert readable.contains("metric", self.metric.id) is expected
        context = DenialContext(
            readable=readable,
            denied=denied,
            database=DeferredDatabase.built(Database.create_for(team=self.team, user=self.user)),
            metadata=subject_metadata(self.team.id),
        )
        assert (
            without_denied_runs(DataQualityCheckRun.objects.for_team(self.team.id), context).filter(id=run.id).exists()
            is expected
        )

    def test_repeated_metric_checks_resolve_in_a_bounded_number_of_queries(self) -> None:
        check, _ = self._check_and_suite()
        context = DenialContext(
            readable=readable_subjects(self.team.id, set()),
            denied=set(),
            database=DeferredDatabase.built(Database.create_for(team=self.team, user=self.user)),
            metadata=subject_metadata(self.team.id),
        )
        with self.assertNumQueries(4):
            assert hidden_check_ids(self.team.id, [check] * 20, context) == set()
        context = replace(context, denied=context.denied | {"thresholds"})
        with self.assertNumQueries(2):
            assert hidden_check_ids(self.team.id, [check] * 20, context) == {check.id}

    def test_a_database_build_that_fails_is_reported_as_unverifiable_access(self) -> None:
        def explode() -> Database:
            raise RuntimeError("a saved query will not parse")

        with self.assertRaises(SubjectAccessUnverifiable):
            DeferredDatabase.lazy(explode).get()

    def test_the_deferred_database_is_built_once_and_only_when_a_verdict_needs_it(self) -> None:
        builds = 0

        def build() -> Database:
            nonlocal builds
            builds += 1
            return Database.create_for(team=self.team, user=self.user)

        deferred = DeferredDatabase.lazy(build)
        assert builds == 0
        assert deferred.get() is deferred.get()
        assert builds == 1

    def test_reading_the_subject_snapshot_costs_the_same_however_many_source_tables_exist(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
        with CaptureQueriesContext(connection) as one_table:
            subject_metadata(self.team.id)
        for index in range(5):
            DataWarehouseTable.objects.create(
                team=self.team,
                name=f"stripe_charges_{index}",
                format=DataWarehouseTable.TableFormat.Parquet,
                url_pattern=f"s3://bucket/charges_{index}",
                external_data_source=source,
            )

        with CaptureQueriesContext(connection) as six_tables:
            metadata = subject_metadata(self.team.id)

        assert len(six_tables.captured_queries) == len(one_table.captured_queries)
        assert "stripe.charges_0" in metadata.table_keys.values()

    @parameterized.expand([("row_name", "stripe_charges"), ("queryable_key", "stripe.charges")])
    def test_scoping_tables_away_denies_every_name_a_query_can_write(self, _name: str, written_as: str) -> None:
        # A caller whose scopes reach views but not tables must not read a check that selects from a
        # source table, whichever of the table's two names the query writes.
        DataWarehouseTable.objects.create(
            team=self.team,
            name="stripe_charges",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://bucket/stripe_charges",
            external_data_source=ExternalDataSource.objects.create(team=self.team, source_type="Stripe"),
        )
        context = DenialContext(
            readable=readable_subjects(self.team.id, set()),
            denied=set(),
            database=DeferredDatabase.built(Database.create_for(team=self.team, user=self.user)),
            metadata=subject_metadata(self.team.id),
        )

        restricted = restrict_subject_types(context, [SubjectType.VIEW, SubjectType.METRIC])

        assert restricted.matcher.matches([written_as]) is True

    @parameterized.expand([("allowed", True), ("restricted_away", False)])
    def test_a_posthog_table_is_readable_unless_its_kind_is_restricted_away(self, _name: str, allowed: bool) -> None:
        events = by_name("events")
        assert events is not None
        context = DenialContext(
            readable=readable_subjects(self.team.id, set()),
            denied=set(),
            database=DeferredDatabase.built(Database.create_for(team=self.team, user=self.user)),
            metadata=subject_metadata(self.team.id),
        )
        kinds = list(SubjectType) if allowed else [SubjectType.VIEW, SubjectType.METRIC]

        restricted = restrict_subject_types(context, kinds)

        assert restricted.readable.contains(SubjectType.POSTHOG_TABLE, events.id) is allowed
        assert bool(restricted.readable.posthog_table_ids) is allowed

    @parameterized.expand(
        [
            ("metric_query_without_placeholder", "metric", "SELECT 1"),
            (
                "table_query_alias_shadows_its_column",
                "table",
                "SELECT max(amount) AS amount FROM revenue_rows HAVING max(amount) > 0",
            ),
        ]
    )
    def test_unusable_config_fails_closed_without_reporting_an_exception(
        self, _name: str, subject_type: str, query: str
    ) -> None:
        subject = (
            self.subject if subject_type == "metric" else resolve_subject(self.team.id, "table", self.metric_table.id)
        )
        context = DenialContext(
            readable=readable_subjects(self.team.id, set()),
            denied=set(),
            database=DeferredDatabase.built(Database.create_for(team=self.team, user=self.user)),
            metadata=subject_metadata(self.team.id),
        )
        config = {"query": query}

        with patch("products.data_quality.backend.logic.subject_access.capture_exception") as capture:
            pinned = pin_referenced_subjects(self.team.id, "custom_sql", config, subject=subject)
            reads_unreadable = definition_reads_unreadable_subject(
                self.team.id, "custom_sql", config, context, subject=subject
            )

        assert pinned is None
        assert reads_unreadable is True
        capture.assert_not_called()

    def _check_and_suite(self) -> tuple[DataQualityCheck, DataQualitySuiteRun]:
        check, _ = upsert_check(
            team=self.team,
            user=self.user,
            subject_type="metric",
            subject_uuid=str(self.metric.id),
            check_type="custom_sql",
            column_name="",
            config=self.config,
        )
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", created_by=self.user
        )
        return check, suite

    def _column_check_beyond_subject(self, subject_type: str, column_name: str) -> DataQualityCheck:
        orders = DataWarehouseTable.objects.create(
            team=self.team,
            name="orders",
            format="Parquet",
            url_pattern="s3://bucket/orders",
            columns={
                "amount": {"clickhouse": "Int64", "hogql": "integer"},
                "orders": {"clickhouse": "String", "hogql": "StringDatabaseField"},
            },
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="orders",
            source_table_key="amount",
            joining_table_name="revenue_rows",
            joining_table_key="amount",
            field_name="revenue",
        )
        DataWarehouseExpression.objects.for_team(self.team.id).create(
            team=self.team, table_name="orders", field_name="revenue_amount", expression="revenue.amount"
        )
        revenue_view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="revenue_view",
            query={"kind": "HogQLQuery", "query": "SELECT amount FROM revenue_rows"},
            columns={"amount": {"clickhouse": "Int64", "hogql": "IntegerDatabaseField"}},
        )
        check, _ = upsert_check(
            team=self.team,
            user=self.user,
            subject_type=subject_type,
            subject_uuid=str(orders.id if subject_type == "table" else revenue_view.id),
            check_type="not_null",
            column_name=column_name,
            config={},
        )
        return check

    def _deny(self, resource: str, resource_id: object, membership: OrganizationMembership | None = None) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=str(resource_id),
            organization_member=membership or self.organization_membership,
            access_level="none",
        )
        cache.clear()

    def _run_resolving_access(self, check: DataQualityCheck, suite: DataQualitySuiteRun) -> CheckOutcome:
        def execute_with_resolution(
            *, query: ast.SelectQuery, team: Team, user: User, bypass_warehouse_access_control: bool, **kwargs: object
        ) -> SimpleNamespace:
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
            return SimpleNamespace(results=[[0, 0]], columns=["failure_count", "observed_value"])

        with (
            patch(
                "posthog.hogql.database.database.feature_enabled_or_false",
                side_effect=lambda name, *args, **kwargs: name == "hogql-warehouse-access-control",
            ),
            patch(
                "products.data_quality.backend.logic.runner.execute_hogql_query", side_effect=execute_with_resolution
            ),
        ):
            return run_check(check, suite, self.team)

    @parameterized.expand([("metric_table",), ("extra_view",)])
    def test_runtime_denies_each_composed_warehouse_reference(self, denied_subject: str) -> None:
        check, suite = self._check_and_suite()
        subject = self.metric_table if denied_subject == "metric_table" else self.extra_view
        self._deny("warehouse_table" if denied_subject == "metric_table" else "warehouse_view", subject.id)

        outcome = self._run_resolving_access(check, suite)

        assert outcome.status == "errored"
        assert subject.name in outcome.error

    @parameterized.expand(_COLUMN_READS_BEYOND_SUBJECT)
    def test_an_automated_column_check_cannot_read_a_denied_table_beyond_its_subject(
        self, _name: str, subject_type: str, column_name: str
    ) -> None:
        check = self._column_check_beyond_subject(subject_type, column_name)
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(team=self.team, trigger="scheduled")
        self._deny("warehouse_table", self.metric_table.id)

        outcome = self._run_resolving_access(check, suite)

        assert outcome.status == "errored"
        assert "revenue_rows" in outcome.error

    @parameterized.expand(_COLUMN_READS_BEYOND_SUBJECT)
    def test_a_column_check_run_is_withheld_from_a_member_denied_a_table_it_read_beyond_its_subject(
        self, _name: str, subject_type: str, column_name: str
    ) -> None:
        check = self._column_check_beyond_subject(subject_type, column_name)
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(team=self.team, trigger="scheduled")
        denied_member = self._create_user("denied@example.com")
        self._deny("warehouse_table", self.metric_table.id, denied_member.organization_memberships.get())

        with (
            patch(
                "posthog.hogql.database.database.feature_enabled_or_false",
                side_effect=lambda name, *args, **kwargs: name == "hogql-warehouse-access-control",
            ),
            patch(
                "posthog.hogql.query.sync_execute",
                return_value=([(3, 3.0)], [("failure_count", "UInt64"), ("observed_value", "Float64")]),
            ),
        ):
            outcome = run_check(check, suite, self.team)
            assert outcome.status == "failed"

            for member, readable in [(self.user, True), (denied_member, False)]:
                self.client.force_login(member)
                checks = self.client.get(f"/api/projects/{self.team.id}/data_quality_checks/").json()["results"]
                runs = self.client.get(f"/api/projects/{self.team.id}/data_quality_checks/{check.id}/runs/").json()

                assert (str(check.id) in {listed["id"] for listed in checks}) is readable
                assert [run["failed_row_count"] for run in runs] == ([3] if readable else [])

    @parameterized.expand([("last_pass", (0, 0.0)), ("failing_streak", (3, 3.0))])
    def test_a_check_stays_hidden_while_its_status_dates_come_from_a_withheld_run(
        self, _name: str, first_result: tuple[int, float]
    ) -> None:
        check = self._column_check_beyond_subject("table", "revenue.amount")
        denied_member = self._create_user("denied@example.com")
        self._deny("warehouse_table", self.metric_table.id, denied_member.organization_memberships.get())
        columns = [("failure_count", "UInt64"), ("observed_value", "Float64")]

        with (
            patch(
                "posthog.hogql.database.database.feature_enabled_or_false",
                side_effect=lambda name, *args, **kwargs: name == "hogql-warehouse-access-control",
            ),
            patch("posthog.hogql.query.sync_execute", side_effect=[([first_result], columns), ([(3, 3.0)], columns)]),
        ):
            run_check(check, self._scheduled_suite(), self.team)
            DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(column_name="amount")
            check.refresh_from_db()
            run_check(check, self._scheduled_suite(), self.team)

            self.client.force_login(denied_member)
            checks = self.client.get(f"/api/projects/{self.team.id}/data_quality_checks/").json()["results"]

        assert str(check.id) not in {listed["id"] for listed in checks}

    def test_an_errored_run_whose_query_does_not_resolve_records_unknown_references(self) -> None:
        check = self._column_check_beyond_subject("table", "revenue.amount")
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(column_name="revenue.missing")
        check.refresh_from_db()

        outcome = run_check(check, self._scheduled_suite(), self.team)

        assert outcome.status == "errored"
        assert DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check).referenced_subjects is None

    def test_a_run_that_ran_out_of_compilation_time_records_unknown_references(self) -> None:
        check = self._column_check_beyond_subject("table", "revenue.amount")

        with patch(
            "products.data_quality.backend.logic.runner.execute_hogql_query",
            side_effect=CompilationTimeLimitExceededError("Query compilation took too long."),
        ):
            outcome = run_check(check, self._scheduled_suite(), self.team)

        assert outcome.status == "errored"
        assert DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check).referenced_subjects is None

    def test_a_run_whose_executor_recorded_no_read_of_its_own_subject_records_unknown_references(self) -> None:
        check = self._column_check_beyond_subject("view", "amount")

        with patch(
            "products.data_quality.backend.logic.runner.execute_hogql_query",
            return_value=SimpleNamespace(results=[[0, 0]], columns=["failure_count", "observed_value"]),
        ):
            outcome = run_check(check, self._scheduled_suite(), self.team)

        assert outcome.status == "passed"
        assert DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check).referenced_subjects is None

    def _scheduled_suite(self) -> DataQualitySuiteRun:
        return DataQualitySuiteRun.objects.for_team(self.team.id).create(team=self.team, trigger="scheduled")

    @parameterized.expand(
        [
            ("success", False, False),
            ("engine_error", True, False),
            ("discovery_failure", False, True),
        ]
    )
    def test_run_pins_the_definition_executed_during_a_metric_edit(
        self, _name: str, engine_fails: bool, discovery_fails: bool
    ) -> None:
        check, suite = self._check_and_suite()

        def execute_with_edit(**kwargs: object) -> SimpleNamespace:
            upsert_metric(
                team=self.team,
                user=self.user,
                name="revenue",
                description="Revenue",
                definition={"kind": "HogQLQuery", "query": "SELECT 1 AS amount"},
                overwrite=True,
            )
            if engine_fails:
                raise RuntimeError("Query execution failed")
            return SimpleNamespace(results=[[0, 0]], columns=["failure_count", "observed_value"])

        discovery = (
            patch(
                "products.data_quality.backend.logic.runner.pin_referenced_subjects",
                side_effect=[None, [{"subject_type": "view", "subject_uuid": str(self.extra_view.id)}]],
            )
            if discovery_fails
            else nullcontext()
        )
        with (
            discovery,
            patch("products.data_quality.backend.logic.runner.execute_hogql_query", side_effect=execute_with_edit),
        ):
            outcome = run_check(check, suite, self.team)
        assert outcome.status == ("errored" if engine_fails else "passed")
        run = DataQualityCheckRun.objects.for_team(self.team.id).get(quality_check=check)
        if discovery_fails or engine_fails:
            assert run.referenced_subjects is None
            return
        assert run.referenced_subjects is not None
        assert {ref["subject_uuid"] for ref in run.referenced_subjects} == {
            str(self.metric_table.id),
            str(self.extra_view.id),
        }
        assert "revenue_rows" in run.compiled_query
