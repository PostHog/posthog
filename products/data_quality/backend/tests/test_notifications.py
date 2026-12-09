from contextlib import nullcontext
from datetime import timedelta
from uuid import uuid4

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.hogql.database.database import Database

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, User

from products.access_control.backend.models.access_control import AccessControl
from products.authorization.backend.facade import api as authorization
from products.data_catalog.backend.facade.models import Metric
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_quality.backend.facade.enums import (
    CheckRunStatus,
    CheckSeverity,
    CheckType,
    SubjectType,
    SuiteRunTrigger,
)
from products.data_quality.backend.logic.notifications import (
    _blocking_reads,
    _BlockingReads,
    _WarehouseSubjectResolver,
    notify_check_started_failing,
    notify_materialization_blocked,
)
from products.data_quality.backend.logic.posthog_tables import by_name
from products.data_quality.backend.logic.runner import run_check
from products.data_quality.backend.logic.subject_access import pin_referenced_subjects, referenced_subject_names
from products.data_quality.backend.models import DataQualityCheck, DataQualityCheckRun, DataQualitySuiteRun
from products.data_quality.backend.temporal.activities.notify_failing_checks import _notify_failing_checks
from products.data_quality.backend.temporal.contracts import NotifyFailingChecksInputs
from products.notifications.backend.facade.enums import TargetType
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource

RUNNER_QUERY = "products.data_quality.backend.logic.runner.execute_hogql_query"
CREATE_NOTIFICATION = "products.data_quality.backend.logic.notifications.create_notification"


class _Response:
    def __init__(self, failure_count: int) -> None:
        self.columns = ["failure_count", "observed_value"]
        self.results = [[failure_count, failure_count]]


class TestDataQualityNotifications(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="orders", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        self.suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger=SuiteRunTrigger.MANUAL, created_by=self.user
        )

    def _check(self, **kwargs) -> DataQualityCheck:
        defaults = {
            "team": self.team,
            "subject_type": SubjectType.VIEW,
            "saved_query_id": self.view.id,
            "subject_name": "orders",
            "check_type": CheckType.NOT_NULL,
            "column_name": "customer_id",
            "fingerprint": uuid4().hex,
            "created_by": self.user,
            "definition_author": self.user,
        }
        return DataQualityCheck.objects.for_team(self.team.id).create(**{**defaults, **kwargs})

    def _run_and_notify(self, check: DataQualityCheck) -> None:
        run_check(check, self.suite_run, self.team)
        _notify_failing_checks(NotifyFailingChecksInputs(team_id=self.team.id, suite_run_id=str(self.suite_run.id)))

    def _resolver_for(self, check: DataQualityCheck) -> _WarehouseSubjectResolver:
        return _WarehouseSubjectResolver(
            self.team,
            check.subject_type,
            str(check.subject_uuid),
            referenced_names=referenced_subject_names(self.team.id, check.check_type, check.config),
        )

    @parameterized.expand(
        [
            ("metric_source",),
            ("additional_table",),
            ("catalog",),
            ("changed_source",),
            ("unknown_source",),
            ("nested_cte_source",),
        ]
    )
    def test_metric_notification_filters_recipients_and_links_to_tests(self, denied_resource: str) -> None:
        additional = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="customers", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        metric = Metric.objects.for_team(self.team.id).create(
            team=self.team,
            name="signups",
            definition={"kind": "HogQLQuery", "query": "SELECT * FROM orders"},
            referenced_table_names=["orders"],
        )
        check = self._check(
            subject_type=SubjectType.METRIC,
            saved_query_id=None,
            metric_id=metric.id,
            subject_name="old_name",
            column_name="",
            check_type=CheckType.CUSTOM_SQL,
            config={
                "query": "SELECT * FROM {metric}"
                if denied_resource == "unknown_source"
                else "SELECT * FROM {metric} JOIN customers ON 1 = 1"
            },
        )
        if denied_resource == "nested_cte_source":
            metric.definition = {
                "kind": "HogQLQuery",
                "query": "SELECT * FROM orders UNION ALL "
                "SELECT * FROM (WITH orders AS (SELECT 123 AS total) SELECT * FROM orders)",
            }
            metric.save(update_fields=["definition"])
            check.config = {"query": "SELECT * FROM {metric}"}
            DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(config=check.config)
        blocked = User.objects.create_and_join(self.organization, "blocked-metric@example.com", "password")
        if denied_resource == "unknown_source":
            OrganizationMembership.objects.filter(organization=self.organization, user=self.user).update(
                level=OrganizationMembership.Level.ADMIN
            )
        if denied_resource == "catalog":
            self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
            self.organization.save(update_fields=["available_product_features"])
            AccessControl.objects.create(
                team=self.team,
                resource="data_catalog",
                organization_member=OrganizationMembership.objects.get(organization=self.organization, user=blocked),
                access_level="none",
            )
            cache.clear()
        else:
            self._deny_view_for_member(additional if denied_resource == "additional_table" else self.view, blocked)
        with patch(CREATE_NOTIFICATION) as notifications:
            if denied_resource in ("changed_source", "unknown_source", "nested_cte_source"):
                check.definition_author = self.user
                DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(definition_author=self.user)
                self.suite_run.trigger = SuiteRunTrigger.SCHEDULED
                self.suite_run.save(update_fields=["trigger"])

                def change_metric(*args: object, **kwargs: object) -> _Response:
                    metric.definition = {"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
                    metric.referenced_table_names = []
                    metric.save(update_fields=["definition", "referenced_table_names"])
                    return _Response(3)

                pinning = (
                    patch("products.data_quality.backend.logic.runner.pin_referenced_subjects", return_value=None)
                    if denied_resource == "unknown_source"
                    else nullcontext()
                )
                with patch(RUNNER_QUERY, side_effect=change_metric), pinning:
                    outcome = run_check(check, self.suite_run, self.team)
                assert outcome.status == CheckRunStatus.FAILED
                _notify_failing_checks(
                    NotifyFailingChecksInputs(team_id=self.team.id, suite_run_id=str(self.suite_run.id))
                )
            else:
                notify_check_started_failing(check, 3)
        assert notifications.call_count == 1
        notification = notifications.call_args.args[0]
        assert notification.resource_type == "data_catalog"
        assert notification.resource_id == str(metric.id)
        assert notification.source_url == f"/project/{self.team.id}/data-catalog/metrics/signups?tab=data-quality"
        assert notification.title == "Data quality check failed on signups"
        with CaptureQueriesContext(connection) as queries:
            recipients = notification.resolver.resolve(TargetType.TEAM, str(self.team.id), self.team.id)
        metric_reads = [
            query for query in queries.captured_queries if f'FROM "{Metric._meta.db_table}"' in query["sql"]
        ]
        assert len(metric_reads) <= 1
        assert not [query for query in queries.captured_queries if f'"{User._meta.db_table}"."id" = ' in query["sql"]]
        assert self.user.id in recipients
        assert blocked.id not in recipients
        with authorization.authorization_session():
            notification.resolver.resolve(TargetType.TEAM, str(self.team.id), self.team.id)
            with CaptureQueriesContext(connection) as repeat:
                notification.resolver.resolve(TargetType.TEAM, str(self.team.id), self.team.id)
        rule_reads = [
            query["sql"]
            for query in repeat.captured_queries
            if f'FROM "{AccessControl._meta.db_table}"' in query["sql"] and "resource\" = 'project'" not in query["sql"]
        ]
        assert not rule_reads

    @parameterized.expand([("metric",), ("view",)])
    def test_a_subject_deleted_before_the_notice_sends_nothing(self, subject_type: str) -> None:
        if subject_type == "metric":
            metric = Metric.objects.for_team(self.team.id).create(
                team=self.team, name="signups", definition={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
            )
            check = self._check(
                subject_type=SubjectType.METRIC,
                saved_query_id=None,
                metric_id=metric.id,
                subject_name="signups",
                column_name="",
                check_type=CheckType.CUSTOM_SQL,
                config={"query": "SELECT * FROM {metric}"},
            )
            metric.deleted = True
            metric.save(update_fields=["deleted"])
        else:
            check = self._check()
            self.view.deleted = True
            self.view.save(update_fields=["deleted"])

        with patch(CREATE_NOTIFICATION) as notifications:
            notify_check_started_failing(check, 3)

        notifications.assert_not_called()

    @parameterized.expand(
        [
            ("first_failure", "", None, CheckSeverity.ERROR, 3, 1),
            ("still_failing", CheckRunStatus.FAILED, "before_the_suite", CheckSeverity.ERROR, 3, 0),
            ("recovered_then_failed_again", CheckRunStatus.PASSED, None, CheckSeverity.ERROR, 3, 1),
            ("warn_severity_failure", "", None, CheckSeverity.WARN, 3, 0),
            ("passing", "", None, CheckSeverity.ERROR, 0, 0),
            ("recovery", CheckRunStatus.FAILED, "before_the_suite", CheckSeverity.ERROR, 0, 0),
        ]
    )
    def test_only_a_pass_to_fail_edge_on_an_error_check_notifies(
        self,
        _name,
        previous_status: str,
        streak_start: str | None,
        severity: CheckSeverity,
        failure_count: int,
        expected_calls: int,
    ) -> None:
        check = self._check(
            last_status=previous_status,
            severity=severity,
            failing_since=self.suite_run.created_at - timedelta(minutes=5) if streak_start else None,
        )

        with patch(CREATE_NOTIFICATION) as create_notification:
            with patch(RUNNER_QUERY, return_value=_Response(failure_count)):
                self._run_and_notify(check)

        assert create_notification.call_count == expected_calls

    def test_the_notification_names_the_subject_and_the_failing_row_count(self) -> None:
        check = self._check()

        with patch(CREATE_NOTIFICATION) as create_notification:
            with patch(RUNNER_QUERY, return_value=_Response(4)):
                self._run_and_notify(check)

        payload = create_notification.call_args.args[0]
        assert payload.title == "Data quality check failed on orders"
        assert "4 failing rows" in payload.body
        # The notification points at the warehouse subject object, not the check row.
        assert payload.resource_id == str(check.subject_uuid)

    def test_recipients_are_filtered_to_members_who_can_see_warehouse_objects(self) -> None:
        # The body names a table and column, so it must not reach members denied warehouse access.
        check = self._check()

        with patch(CREATE_NOTIFICATION) as create_notification:
            with patch(RUNNER_QUERY, return_value=_Response(4)):
                self._run_and_notify(check)

        assert create_notification.call_args.args[0].resource_type == "warehouse_objects"

    @parameterized.expand([("view_subject", SubjectType.VIEW), ("metric_subject", SubjectType.METRIC)])
    def test_members_without_query_access_do_not_get_the_failing_row_count(self, _name, subject_type: str) -> None:
        # The body's failing-row count is a count oracle over warehouse rows the run-history API gates
        # behind query access, so a member with warehouse access but no query access must be dropped.
        self._enable_access_controls()
        denied = User.objects.create_and_join(self.organization, "no-query@test.com", "password")
        self._deny_resource("query", denied)
        check = self._check(**self._metric_subject() if subject_type == SubjectType.METRIC else {})

        resolved = self._resolver_for(check).resolve(TargetType.TEAM, str(self.team.id), self.team.id)

        assert self.user.id in resolved
        assert denied.id not in resolved

    def test_members_denied_the_subject_object_do_not_get_the_notification(self) -> None:
        # A member with general warehouse and query access but an explicit denial on THIS view must
        # not receive its name, column, or failing-row count -- the built-in resource-level filter
        # only asks whether they can see warehouse objects at all.
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save()
        allowed = User.objects.create_and_join(self.organization, "allowed@test.com", "password")
        blocked = User.objects.create_and_join(self.organization, "blocked@test.com", "password")
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(self.view.id),
            organization_member=OrganizationMembership.objects.get(organization=self.organization, user=blocked),
            access_level="none",
        )
        check = self._check()

        resolved = self._resolver_for(check).resolve(TargetType.TEAM, str(self.team.id), self.team.id)

        assert allowed.id in resolved
        assert blocked.id not in resolved

    @parameterized.expand([("table",), ("source",)])
    def test_table_notifications_preserve_object_and_source_grants(self, granted_resource: str) -> None:
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        allowed = self._create_user("allowed@example.com")
        blocked = self._create_user("blocked@example.com")
        source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name="orders_table",
            format="Parquet",
            url_pattern="s3://bucket/orders",
            external_data_source=source,
            created_by=self.user,
        )
        AccessControl.objects.create(team=self.team, resource="warehouse_objects", access_level="none")
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source" if granted_resource == "source" else "warehouse_table",
            resource_id=str(source.id if granted_resource == "source" else table.id),
            organization_member=OrganizationMembership.objects.get(organization=self.organization, user=allowed),
            access_level="viewer",
        )
        check = self._check(
            subject_type=SubjectType.TABLE, saved_query_id=None, table_id=table.id, subject_name=table.name
        )
        resolved = self._resolver_for(check).resolve(TargetType.TEAM, str(self.team.id), self.team.id)

        assert allowed.id in resolved
        assert self.user.id in resolved
        assert blocked.id not in resolved

    def _enable_access_controls(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        flag = patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda name, *a, **k: name == "hogql-warehouse-access-control",
        )
        flag.start()
        self.addCleanup(flag.stop)
        cache.clear()

    def _deny_view_for_member(self, view, member: User) -> None:
        # Deny one member object-level access to a view the way the HogQL database sees it, so
        # denied_subject_names() picks it up -- the same setup the REST run-history tests use.
        self._enable_access_controls()
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(view.id),
            organization_member=OrganizationMembership.objects.get(organization=self.organization, user=member),
            access_level="none",
        )

    @parameterized.expand(
        [
            ("custom_sql", CheckType.CUSTOM_SQL, "", {"query": "SELECT 1 FROM orders"}, True),
            ("relationships", CheckType.RELATIONSHIPS, "customer_id", None, True),
            ("custom_sql_without_enforcement", CheckType.CUSTOM_SQL, "", {"query": "SELECT 1 FROM orders"}, False),
            ("relationships_without_enforcement", CheckType.RELATIONSHIPS, "customer_id", None, False),
        ]
    )
    def test_members_denied_a_referenced_subject_do_not_get_the_notification(
        self, _name, check_type, column_name, config, enforce_warehouse_access: bool
    ) -> None:
        # A relationships check reads a target subject and a custom_sql check reads arbitrary tables,
        # so the failing-row count is a count oracle over those too. A member allowed the declared
        # subject ("customers") but denied a referenced one ("orders") must be dropped, matching the
        # run-history endpoint -- while an admin, who is denied nothing, still receives it.
        customers = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="customers", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        if config is None:
            config = {"to_subject_type": SubjectType.VIEW, "to_subject_uuid": str(self.view.id), "to_column": "id"}
        blocked = User.objects.create_and_join(self.organization, "blocked-ref@test.com", "password")
        self._deny_view_for_member(self.view, blocked)
        check = self._check(
            saved_query_id=customers.id,
            subject_name="customers",
            check_type=check_type,
            column_name=column_name,
            config=config,
        )

        with patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda name, *args, **kwargs: (
                enforce_warehouse_access and name == "hogql-warehouse-access-control"
            ),
        ):
            resolved = self._resolver_for(check).resolve(TargetType.TEAM, str(self.team.id), self.team.id)

        assert self.user.id in resolved
        assert blocked.id not in resolved

    def _deny_resource(self, resource: str, member: User, resource_id: str | None = None) -> None:
        AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            organization_member=OrganizationMembership.objects.get(organization=self.organization, user=member),
            access_level="none",
        )
        cache.clear()

    def _metric_subject(self) -> dict:
        metric = Metric.objects.for_team(self.team.id).create(
            team=self.team, name="signups", definition={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        return {
            "subject_type": SubjectType.METRIC,
            "saved_query_id": None,
            "metric_id": metric.id,
            "subject_name": "signups",
            "check_type": CheckType.ROW_COUNT,
            "column_name": "",
            "config": {"min": 1},
        }

    def _check_reading(self, denied_kind: str, blocked: User) -> DataQualityCheck:
        customers = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="customers", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        if denied_kind == "stripe_table":
            source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
            charges = DataWarehouseTable.objects.create(
                team=self.team,
                name="stripe_charges",
                format=DataWarehouseTable.TableFormat.Parquet,
                url_pattern="s3://bucket/charges",
                external_data_source=source,
            )
            self._deny_resource("warehouse_table", blocked, str(charges.id))
            reads = "stripe.charges"
        elif denied_kind == "backing_table":
            matview = DataWarehouseSavedQuery.objects.create(
                team=self.team, name="daily_orders", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
            )
            backing_table = DataWarehouseTable.objects.create(
                team=self.team,
                name=matview.name,
                format=DataWarehouseTable.TableFormat.Parquet,
                url_pattern=f"s3://bucket/{matview.folder_path}/{matview.normalized_name}",
            )
            matview.table = backing_table
            matview.is_materialized = True
            matview.save(update_fields=["table", "is_materialized"])
            self._deny_resource("warehouse_view", blocked, str(matview.id))
            reads = backing_table.name
        elif denied_kind == "direct_table_shadowing_a_view":
            DataWarehouseTable.objects.create(
                team=self.team,
                name=self.view.name,
                format=DataWarehouseTable.TableFormat.Parquet,
                url_pattern="s3://bucket/orders",
                external_data_source=ExternalDataSource.objects.create(
                    team=self.team, source_type="Postgres", access_method=ExternalDataSource.AccessMethod.DIRECT
                ),
            )
            self._deny_resource("warehouse_view", blocked, str(self.view.id))
            reads = self.view.name
        else:
            if denied_kind == "warehouse_table_shadowing_a_system_table":
                DataWarehouseTable.objects.create(
                    team=self.team,
                    name="system_annotations",
                    format=DataWarehouseTable.TableFormat.Parquet,
                    url_pattern="s3://bucket/system_annotations",
                )
            self._deny_resource("annotation", blocked)
            reads = "system.annotations"
        return self._check(
            saved_query_id=customers.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            column_name="",
            config={"query": f"SELECT 1 FROM {reads}"},
        )

    def test_a_reference_that_does_not_parse_withholds_the_notification(self) -> None:
        # referenced_subjects is an unrestricted JSON column, so a run can pin an entry that is not a
        # uuid. That must drop the recipient, never abort the notice for everyone.
        self._enable_access_controls()
        member = User.objects.create_and_join(self.organization, "unparseable-ref@test.com", "password")
        check = self._custom_sql_check_reading_orders()
        resolver = _WarehouseSubjectResolver(
            self.team,
            check.subject_type,
            str(check.subject_uuid),
            executed_references=[{"subject_type": str(SubjectType.VIEW), "subject_uuid": "not-a-uuid"}],
        )

        resolved = resolver.resolve(TargetType.TEAM, str(self.team.id), self.team.id)

        assert member.id not in resolved
        assert self.user.id not in resolved

    def _custom_sql_check_reading_orders(self) -> DataQualityCheck:
        customers = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="customers", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        return self._check(
            saved_query_id=customers.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            column_name="",
            config={"query": "SELECT 1 FROM orders"},
        )

    def test_the_gate_costs_what_the_check_reads_not_what_the_team_owns(self) -> None:
        allowed = User.objects.create_and_join(self.organization, "allowed-cost@test.com", "password")
        denied = User.objects.create_and_join(self.organization, "denied-cost@test.com", "password")
        self._deny_view_for_member(self.view, denied)
        check = self._custom_sql_check_reading_orders()

        with patch.object(Database, "create_for", side_effect=Database.create_for) as build:
            with CaptureQueriesContext(connection) as small_team:
                resolved = self._resolver_for(check).resolve(TargetType.TEAM, str(self.team.id), self.team.id)

        build.assert_not_called()
        assert {allowed.id, self.user.id} <= set(resolved)
        assert denied.id not in resolved

        for index in range(20):
            DataWarehouseSavedQuery.objects.create(
                team=self.team, name=f"unrelated_view_{index}", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
            )
            DataWarehouseTable.objects.create(
                team=self.team,
                name=f"unrelated_table_{index}",
                format="Parquet",
                url_pattern=f"s3://bucket/unrelated_{index}",
            )
        cache.clear()

        with CaptureQueriesContext(connection) as large_team:
            self._resolver_for(check).resolve(TargetType.TEAM, str(self.team.id), self.team.id)

        assert len(large_team.captured_queries) == len(small_team.captured_queries)

    @parameterized.expand(
        [
            ("dotted_source_table", "stripe_table"),
            ("materialized_view_backing_table", "backing_table"),
            ("denied_system_table", "system_table"),
            ("warehouse_table_shadowing_a_system_table", "warehouse_table_shadowing_a_system_table"),
            ("direct_table_shadowing_a_view", "direct_table_shadowing_a_view"),
        ]
    )
    def test_a_reference_the_member_cannot_read_withholds_the_notification(self, _name, denied_kind: str) -> None:
        self._enable_access_controls()
        blocked = User.objects.create_and_join(self.organization, f"blocked-{denied_kind}@test.com", "password")
        check = self._check_reading(denied_kind, blocked)

        resolved = self._resolver_for(check).resolve(TargetType.TEAM, str(self.team.id), self.team.id)

        assert self.user.id in resolved
        assert blocked.id not in resolved

    @parameterized.expand([("own_subject",), ("relationships_target",)])
    def test_members_denied_posthog_tables_do_not_get_a_notification_that_reads_one(self, shape: str) -> None:
        events = by_name("events")
        assert events is not None
        self._enable_access_controls()
        allowed = User.objects.create_and_join(self.organization, "allowed-ph@test.com", "password")
        blocked = User.objects.create_and_join(self.organization, "blocked-ph@test.com", "password")
        self._deny_resource("warehouse_objects", blocked)
        if shape == "own_subject":
            check = self._check(
                subject_type=SubjectType.POSTHOG_TABLE,
                saved_query_id=None,
                posthog_table="events",
                subject_name="events",
                column_name="distinct_id",
            )
        else:
            check = self._check(
                check_type=CheckType.RELATIONSHIPS,
                column_name="customer_id",
                config={
                    "to_subject_type": SubjectType.POSTHOG_TABLE,
                    "to_subject_uuid": str(events.id),
                    "to_column": "distinct_id",
                },
            )
        resolver = _WarehouseSubjectResolver(
            self.team,
            check.subject_type,
            str(check.subject_uuid),
            referenced_names=referenced_subject_names(self.team.id, check.check_type, check.config),
            executed_references=pin_referenced_subjects(self.team.id, check.check_type, check.config) or (),
        )

        resolved = resolver.resolve(TargetType.TEAM, str(self.team.id), self.team.id)

        assert self.user.id in resolved
        assert allowed.id in resolved
        assert blocked.id not in resolved

    def test_a_relationship_target_keeps_its_name_for_notification_filtering(self) -> None:
        check = self._check(
            check_type=CheckType.RELATIONSHIPS,
            column_name="customer_id",
            config={
                "to_subject_type": SubjectType.VIEW,
                "to_subject_uuid": str(self.view.id),
                "to_column": "id",
            },
        )

        assert referenced_subject_names(self.team.id, check.check_type, check.config) == ["orders"]

    @parameterized.expand(
        [
            ("untouched", {}),
            ("re_pointed_to_its_subject_only_after_the_run", {"check_type": CheckType.NOT_NULL, "config": {}}),
        ]
    )
    def test_members_denied_a_referenced_subject_do_not_get_the_blocked_materialization_count(
        self, _name, edit_after_the_run: dict
    ) -> None:
        # The blocked-materialization body counts the checks that failed, and one of them reads a
        # second view, so the count is an oracle over that view too. A member allowed the view being
        # materialized but denied the referenced one must be dropped.
        customers, job_id, check = self._blocking_relationships_check()
        blocked = User.objects.create_and_join(self.organization, "blocked-blocked@test.com", "password")
        self._deny_view_for_member(self.view, blocked)
        if edit_after_the_run:
            DataQualityCheck.objects.for_team(self.team.id).filter(pk=check.pk).update(**edit_after_the_run)

        with patch(CREATE_NOTIFICATION) as create_notification:
            notify_materialization_blocked(self.team.id, str(customers.id), "customers", 1, job_id)

        resolver = create_notification.call_args.args[0].resolver
        resolved = resolver.resolve(TargetType.TEAM, str(self.team.id), self.team.id)
        assert self.user.id in resolved
        assert blocked.id not in resolved

    def _blocking_relationships_check(
        self, run_status: CheckRunStatus = CheckRunStatus.FAILED, run_severity: CheckSeverity = CheckSeverity.ERROR
    ) -> tuple[DataWarehouseSavedQuery, str, DataQualityCheck]:
        # A materialization of "customers" blocked by a relationships check reading "orders", with the
        # suite run and check run the block left behind -- the state the notification reads.
        customers = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="customers", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        check = self._check(
            saved_query_id=customers.id,
            subject_name="customers",
            check_type=CheckType.RELATIONSHIPS,
            column_name="",
            config={"to_subject_type": SubjectType.VIEW, "to_subject_uuid": str(self.view.id), "to_column": "id"},
            severity=CheckSeverity.ERROR,
            last_status=CheckRunStatus.FAILED,
        )
        job_id = self._record_blocking_run(check, [self._orders_reference()], run_status, run_severity)
        return customers, job_id, check

    def _record_blocking_run(
        self,
        check: DataQualityCheck,
        referenced_subjects: list[dict[str, str]],
        run_status: CheckRunStatus = CheckRunStatus.FAILED,
        run_severity: CheckSeverity = CheckSeverity.ERROR,
        job_id: str | None = None,
    ) -> str:
        assert check.saved_query_id is not None
        job_id = job_id or str(uuid4())
        suite_run, _ = DataQualitySuiteRun.objects.for_team(self.team.id).get_or_create(
            team=self.team, data_modeling_job_id=job_id, defaults={"trigger": SuiteRunTrigger.MATERIALIZATION}
        )
        DataQualityCheckRun.objects.for_team(self.team.id).create(
            team=self.team,
            quality_check=check,
            suite_run=suite_run,
            subject_type=SubjectType.VIEW,
            subject_uuid=check.saved_query_id,
            subject_name=check.subject_name,
            check_type=check.check_type,
            check_fingerprint=check.fingerprint,
            check_config=check.config,
            check_severity=run_severity,
            status=run_status,
            failed_row_count=2,
            referenced_subjects=referenced_subjects,
        )
        total = "checks_failed" if run_status == CheckRunStatus.FAILED else "checks_errored"
        DataQualitySuiteRun.objects.for_team(self.team.id).filter(id=suite_run.id).update(**{total: F(total) + 1})
        return job_id

    def _orders_reference(self) -> dict[str, str]:
        return {"subject_type": SubjectType.VIEW, "subject_uuid": str(self.view.id)}

    @parameterized.expand(
        [
            ("untouched", {}),
            ("disabled_after_the_suite", {"enabled": False}),
            ("downgraded_after_the_suite", {"severity": CheckSeverity.WARN}),
            ("recovered_after_the_suite", {"last_status": CheckRunStatus.PASSED}),
            ("soft_deleted_after_the_suite", {"deleted": True}),
        ]
    )
    def test_editing_a_check_after_its_suite_cannot_drop_it_from_the_recipient_filter(self, _name, edit: dict) -> None:
        # The write path authorizes the declared subject only, so a member denied a referenced table
        # can still edit a check that reads it. Were the filter selected from enabled/severity/
        # last_status/deleted, that member could edit their own denial out of it between the suite
        # finishing and this notice being written, and still receive a count their check fed.
        customers, job_id, check = self._blocking_relationships_check()
        if edit:
            DataQualityCheck.objects.for_team(self.team.id).filter(pk=check.pk).update(**edit)

        assert _blocking_reads(self.team.id, job_id) == _BlockingReads(
            references=[self._orders_reference()], names=["orders"]
        )

    @parameterized.expand(
        [
            ("errored_at_error_severity", CheckRunStatus.ERRORED, CheckSeverity.ERROR, True),
            ("errored_at_warning_severity", CheckRunStatus.ERRORED, CheckSeverity.WARN, False),
            ("failed_at_warning_severity", CheckRunStatus.FAILED, CheckSeverity.WARN, False),
        ]
    )
    def test_only_runs_that_could_block_gate_the_recipients(
        self, _name, run_status: CheckRunStatus, run_severity: CheckSeverity, gates: bool
    ) -> None:
        _customers, job_id, _check = self._blocking_relationships_check(run_status, run_severity)
        self._record_blocking_run(self._check(), referenced_subjects=[], job_id=job_id)

        expected = (
            _BlockingReads(references=[self._orders_reference()], names=["orders"])
            if gates
            else _BlockingReads(references=[], names=[])
        )
        assert _blocking_reads(self.team.id, job_id) == expected

    def test_a_failure_from_another_job_does_not_gate_this_blocks_recipients(self) -> None:
        # The counterpart: binding to the blocking suite must also stay narrow. A check that failed
        # under some earlier job never fed this count, so its referenced subjects must not
        # permanently drop members denied them from every later notice for the view.
        self._blocking_relationships_check()
        later_job_id = self._record_blocking_run(self._check(), referenced_subjects=[])

        assert _blocking_reads(self.team.id, later_job_id) == _BlockingReads(references=[], names=[])

    @parameterized.expand(
        [
            ("no_suite_left", None),
            ("run_predating_pinned_references", "referenced_subjects"),
            ("run_predating_config_snapshots", "check_config"),
            ("blocking_run_removed_while_a_non_blocking_error_remains", "blocking_run"),
        ]
    )
    def test_a_block_whose_reads_were_not_recorded_treats_them_as_unknown(self, _name, unrecorded: str | None) -> None:
        _customers, job_id, check = self._blocking_relationships_check()
        if unrecorded is None:
            job_id = str(uuid4())
        elif unrecorded == "blocking_run":
            self._record_blocking_run(
                self._check(), referenced_subjects=[], run_status=CheckRunStatus.ERRORED, job_id=job_id
            )
            DataQualityCheckRun.objects.for_team(self.team.id).filter(quality_check=check).delete()
        else:
            DataQualityCheckRun.objects.for_team(self.team.id).update(**{unrecorded: None})

        assert _blocking_reads(self.team.id, job_id) is None

    def test_a_member_denied_a_system_table_a_blocking_check_read_does_not_get_the_notice(self) -> None:
        self._enable_access_controls()
        blocked = User.objects.create_and_join(self.organization, "blocked-system-block@test.com", "password")
        check = self._check_reading("system_table", blocked)
        job_id = self._record_blocking_run(check, referenced_subjects=[])

        with patch(CREATE_NOTIFICATION) as create_notification:
            notify_materialization_blocked(self.team.id, str(check.saved_query_id), "customers", 1, job_id)

        resolver = create_notification.call_args.args[0].resolver
        resolved = resolver.resolve(TargetType.TEAM, str(self.team.id), self.team.id)
        assert self.user.id in resolved
        assert blocked.id not in resolved

    def test_a_blocked_run_carries_a_dedupe_key_stable_per_job(self) -> None:
        # The block activity runs twice when a slow attempt hits its start-to-close timeout; both
        # attempts share the job id, so the notice carries a key stable across retries -- the unique
        # constraint behind it collapses the retry to one notice -- while a genuinely new block
        # (a different job) gets a new key and notifies again.
        job_id = str(uuid4())
        with patch(CREATE_NOTIFICATION) as create_notification:
            notify_materialization_blocked(self.team.id, str(self.view.id), "orders", 1, job_id)
            notify_materialization_blocked(self.team.id, str(self.view.id), "orders", 1, job_id)
            notify_materialization_blocked(self.team.id, str(self.view.id), "orders", 1, str(uuid4()))

        keys = [call.args[0].idempotency_key for call in create_notification.call_args_list]
        assert keys[0] is not None
        assert keys[0] == keys[1]
        assert keys[0] != keys[2]

    def test_a_notification_failure_does_not_fail_the_run(self) -> None:
        check = self._check()

        with patch(CREATE_NOTIFICATION, side_effect=RuntimeError("notifications down")):
            with patch(RUNNER_QUERY, return_value=_Response(4)):
                outcome = run_check(check, self.suite_run, self.team)

        assert outcome.status == CheckRunStatus.FAILED
