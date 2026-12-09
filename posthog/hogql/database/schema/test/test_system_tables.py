import re
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin, NonAtomicBaseTest, _create_event

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.schema import HogQLQuery

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database, _compute_system_table_access_decision, system_table_denials
from posthog.hogql.database.models import FieldTraverser, IntegerDatabaseField, Table
from posthog.hogql.database.schema.system import SystemTables
from posthog.hogql.errors import QueryError
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.resolver import resolve_types

from posthog.auth import ProjectSecretAPIKeyUser
from posthog.constants import AvailableFeature
from posthog.hogql_queries.access_controlled_resources import queried_access_controlled_resources
from posthog.models import (
    DataDeletionRequest,
    Group,
    GroupTypeMapping,
    GroupUsageMetric,
    Organization,
    OrganizationMembership,
    Tag,
    Team,
    User,
)
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.data_deletion_request import ExecutionMode, RequestStatus, RequestType
from posthog.models.project import Project
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.models.scoping import team_scope
from posthog.models.team.team_revenue_analytics_config import TeamRevenueAnalyticsConfig
from posthog.persons_db import persons_db_connection
from posthog.persons_seed import insert_seed_group, insert_seed_group_type_mapping

from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.models.role import Role
from products.actions.backend.facade.testing import create_action
from products.aeo.backend.facade.testing import create_brand, create_citation_check
from products.ai_observability.backend.models.datasets import Dataset, DatasetItem, DatasetItemVersion, DatasetRevision
from products.ai_observability.backend.models.evaluation_directories import EvaluationDirectory
from products.ai_observability.backend.models.evaluations import Evaluation
from products.ai_observability.backend.models.review_queues import ReviewQueue, ReviewQueueItem
from products.ai_observability.backend.models.score_definitions import ScoreDefinition
from products.ai_observability.backend.models.trace_reviews import TraceReview, TraceReviewScore
from products.alerts.backend.models.alert import AlertConfiguration
from products.alerts.backend.models.investigation import InsightAlertInvestigation
from products.alerts_platform.backend.facade import testing as alerts_platform_testing
from products.annotations.backend.facade import testing as annotations_testing
from products.autoresearch.backend.facade import testing as autoresearch_testing
from products.batch_exports.backend.facade import testing as batch_exports_testing
from products.batch_exports.backend.facade.enums import (
    BatchExportBackfillStatus,
    BatchExportDestinationType,
    BatchExportRunStatus,
)
from products.business_knowledge.backend.models import KnowledgeChunk, KnowledgeDocument, KnowledgeSource
from products.business_knowledge.backend.models.constants import SourceStatus, SourceType
from products.canvas.backend.facade import testing as canvas_testing
from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
from products.cohorts.backend.models.cohort import Cohort
from products.conversations.backend.models import EmailThread, EmailThreadAccountLink, Ticket, TicketAssignment
from products.customer_analytics.backend.facade.testing import (
    create_account,
    create_account_channel_summary,
    create_account_relationship,
    create_account_relationship_definition,
    create_custom_property_definition,
    create_custom_property_value,
    create_customer_task,
    create_feature_request,
    create_feature_request_account_link,
    create_feature_request_evidence,
    create_feature_request_history,
    create_feature_request_product_area,
    create_feature_request_product_area_link,
    create_meeting,
)
from products.dashboards.backend.facade import api as dashboards_api
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery
from products.early_access_features.backend.models import EarlyAccessFeature
from products.endpoints.backend.facade.models import Endpoint, EndpointVersion
from products.error_tracking.backend.facade.testing import (
    create_assignment_rule,
    create_bypass_rule,
    create_issue,
    create_issue_assignment,
    create_issue_fingerprint,
    create_release,
    create_severity_rule,
    create_suppression_rule,
    create_symbol_set,
)
from products.event_definitions.backend.models import (
    EventDefinition,
    EventDefinitionMetadata,
    PropertyDefinition,
    PropertyDefinitionMetadata,
)
from products.experiments.backend.facade.testing import (
    clear_experiment_status,
    create_experiment,
    create_saved_metric,
    link_saved_metric,
    update_experiment,
)
from products.exports.backend.models.exported_asset import ExportedAsset
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.logs.backend.models import LogsAlertConfiguration, LogsView
from products.messaging.backend.facade.testing import (
    create_message_category_for_test,
    create_recipient_preference_for_test,
)
from products.notebooks.backend.models import Notebook, ResourceNotebook
from products.product_analytics.backend.facade.models import Insight, InsightVariable
from products.replay_vision.backend.facade import testing as replay_vision_testing
from products.signals.backend.models import (
    SignalReport,
    SignalReportAction,
    SignalReportArtefact,
    SignalReportAssignment,
    SignalReportCheck,
    SignalReportPullRequest,
    SignalReportTask,
    SignalScoutConfig,
    SignalScoutEmission,
    SignalScoutRun,
    SignalScratchpad,
    SignalSpend,
)
from products.slack_app.backend.models import SlackThreadTaskMapping
from products.surveys.backend.models import Survey, SurveyResponseArchive
from products.tasks.backend.facade import testing as tasks_testing
from products.tasks.backend.models import Channel, SandboxEnvironment, Task, TaskRun
from products.warehouse_sources.backend.facade.api import effective_source_status
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseTable as DataWarehouseTableModel,
    ExternalDataJob,
    ExternalDataSchema,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.types import DIRECT_ENGINE_BY_SOURCE_TYPE
from products.workflows.backend.facade.testing import create_workflow_for_test

# Only directly-queryable tables are team-scoped via a WHERE clause. Namespace nodes such as
# `information_schema` carry no `table` of their own (just child catalog tables computed per-query),
# so they have no team_id filter and can't be `SELECT *`-ed directly — skip them here.
# `integrations` is read through the integrations SDK and inlined as constant rows, so it prints no
# team_id guard. test_system_integrations.py covers its team scoping.
SDK_BACKED_SYSTEM_TABLE_NAMES = frozenset({"integrations"})
ALL_SYSTEM_TABLE_NAMES = sorted(
    name
    for name, node in SystemTables().children.items()
    if node.table is not None and name not in SDK_BACKED_SYSTEM_TABLE_NAMES
)

# {table_name: "sql_alias.column_name"} for team_id filter assertion
TEAM_ID_FILTER_PATTERNS: dict[str, str | tuple[str, ...]] = {
    # A union over the rows its own stack evaluates and the alerts the platform holds; each read is guarded
    "alerts": (
        "system___insight_alert_rows.team_id",
        "c.team_id",
        "system___platform_insight_alert_instances.team_id",
        "system___platform_insight_alerts.team_id",
    ),
    "alert_investigations": ("inv.team_id", "c.team_id", "n.team_id"),
    "logs_alerts": (
        "system___logs_alert_rows.team_id",
        "c.team_id",
        "system___platform_logs_alert_instances.team_id",
        "system___platform_logs_alerts.team_id",
    ),
    # Checks read from ClickHouse, kept to the alerts in the guarded platform table and joined to it for the public id
    "alert_checks": (
        "platform_alert_events.team_id",
        "system___platform_insight_alerts.team_id",
        "c.team_id",
    ),
    "_platform_insight_alert_events": (
        "platform_alert_events.team_id",
        "system___platform_insight_alerts.team_id",
    ),
    # Scores read from the project's events, kept to the live insights of the guarded insights table
    "anomaly_scores": ("events.team_id", "system__insights.team_id"),
    "ingestion_warnings": "ingestion_warnings.team_id",  # ClickHouse-native table, no system__ prefix
    # Usage rows read from ClickHouse's app_metrics2, which carries the guard
    "event_definition_usage": "app_metrics2.team_id",
    "property_definition_usage": "app_metrics2.team_id",
    "teams": "system__teams.id",  # team_id is aliased to id column
    # Junction tables without team_id; isolation is enforced via an account_id IN system.accounts predicate
    "_account_resource_notebooks": "system__accounts.team_id",
    "_account_tagged_items": "system__accounts.team_id",
    # The custom property tables declare their real team_id column, so the standard direct
    # guard applies (and is pushed into the federated read).
    # Runs have no team_id column; isolation is enforced via a predicate scoping through the
    # run's parent (scheduled or on-demand batch export)
    "batch_export_runs": "system__batch_exports.team_id",
    # Saved metric links have no team_id column; isolation flows through system.experiments
    "experiment_to_saved_metrics": "system__experiments.team_id",
    # Same shape, scoped through system.support_tickets instead
    "_ticket_tagged_items": "system__support_tickets.team_id",
    # The row's own team_id is the project's main environment; isolation flows through system.replay_scanners
    "_replay_scanner_sweep_states": "system__replay_scanners.team_id",
    "_event_definition_tagged_items": "system___event_definition_tagged_items.team_id",
    "_property_definition_tagged_items": "system___property_definition_tagged_items.team_id",
    "_ticket_assignments": "system__support_tickets.team_id",
    # Roles scope one level deeper, through the assignments that reference them
    "_ticket_assignee_roles": "system__support_tickets.team_id",
}


class TestSystemTablesTeamScoping(BaseTest):
    """Verify every system table's generated SQL includes a team_id WHERE clause."""

    @parameterized.expand(ALL_SYSTEM_TABLE_NAMES)
    def test_system_table_filters_on_team_id_without_selecting_it(self, table_name):
        if table_name == "data_deletion_requests":
            self.organization_membership.level = OrganizationMembership.Level.ADMIN
            self.organization_membership.save()

        db = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )
        sql = f"SELECT * FROM system.{table_name}"
        query, prepared = prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

        patterns = TEAM_ID_FILTER_PATTERNS.get(table_name, f"system__{table_name}.team_id")
        for pattern in (patterns,) if isinstance(patterns, str) else patterns:
            assert f"equals({pattern}, {self.team.pk})" in query

        assert isinstance(prepared, ast.SelectQuery) and prepared.type is not None
        assert prepared.type.columns
        assert "team_id" not in prepared.type.columns

    def test_all_system_tables_have_isolation_tests(self):
        """Fails when a new system table is added without a corresponding isolation test."""
        all_tables = set(SystemTables().children.keys())
        tested_tables = {name for name, _ in SYSTEM_TABLE_FACTORIES}
        excluded_tables = {
            # ingestion_warnings is a ClickHouse-native table (not backed by PostgreSQL),
            # so it can't be tested with Django model factories.
            "ingestion_warnings",
            # Hidden junction tables that exist only to back the system.accounts lazy joins;
            # isolation is covered by TestSystemAccountsLazyJoins.
            "_account_resource_notebooks",
            "_account_tagged_items",
            "_account_custom_property_values",
            "_account_custom_property_values_history",
            # Hidden junction backing system.support_tickets.tags; covered by TestSystemTicketTagsLazyJoin.
            "_ticket_tagged_items",
            # Hidden tables backing the definition tables' tags and metadata; covered by TestSystemDefinitionTables.
            "_event_definition_tagged_items",
            "_property_definition_tagged_items",
            "_event_definition_metadata",
            "_property_definition_metadata",
            # Hidden table backing system.support_tickets.assignee; covered by TestSystemTicketAssignmentLazyJoin.
            "_ticket_assignments",
            # Hidden table backing the assignee role_name resolution; covered by TestSystemTicketAssignmentLazyJoin.
            "_ticket_assignee_roles",
            # Hidden table backing the sweep columns of system.replay_scanners; covered by
            # TestSystemTablesReplayScannersSweepState.
            "_replay_scanner_sweep_states",
            # information_schema is a namespace of virtual catalog tables (tables/columns/
            # relationships/data_types) computed per-query from the caller's own Database object,
            # so it has no team_id column to isolate; behaviour is covered by TestInformationSchema.
            "information_schema",
            # Hidden tables backing system.alerts and system.logs_alerts; covered by TestSystemAlertTablesReadPlatform.
            "_insight_alert_rows",
            "_platform_insight_alerts",
            "_platform_insight_alert_instances",
            "_insight_alert_investigation_rows",
            "_alert_investigation_notebooks",
            "_logs_alert_rows",
            "_platform_logs_alerts",
            "_platform_logs_alert_instances",
            # ClickHouse-backed check history of the platform's insight alerts; covered by TestSystemAlertTablesReadPlatform.
            "alert_checks",
            "_platform_insight_alert_events",
            # ClickHouse-backed anomaly scores of insights; covered by TestSystemAnomalyScoresTable.
            "anomaly_scores",
            # ClickHouse-backed usage rows of the definitions; covered by test_definition_usage.py.
            "event_definition_usage",
            "property_definition_usage",
        }

        untested = all_tables - tested_tables - excluded_tables
        assert not untested, (
            f"System tables missing isolation tests: {sorted(untested)}. "
            f"Add a factory to SYSTEM_TABLE_FACTORIES in test_system_tables.py "
            f"or add to excluded_tables with a reason."
        )

    def test_error_tracking_symbol_sets_does_not_expose_storage_internals(self):
        table = SystemTables().children["error_tracking_symbol_sets"].get()
        assert isinstance(table, Table)

        assert "storage_ptr" not in table.fields
        assert "content_hash" not in table.fields

    @parameterized.expand(
        [
            ("scout_configs", "rubrics"),
            ("scout_configs", "status_changed_by_id"),
            ("scout_configs", "created_by_id"),
            ("scout_configs", "enabled_by_id"),
            ("inbox_reports", "metrics"),
            ("inbox_report_checks", "config"),
            ("inbox_report_artefacts", "content"),
            ("inbox_report_actions", "metadata"),
            ("activity_logs", "credential_id"),
            ("activity_logs", "impersonated_by_id"),
            ("task_runs", "state"),
        ]
    )
    def test_viewer_restricted_fields_are_not_queryable(self, table_name, field_name):
        table = SystemTables().children[table_name].get()
        assert isinstance(table, Table)
        assert field_name not in table.fields

        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=Database.create_for(team=self.team, user=self.user),
        )
        with self.assertRaises(QueryError):
            prepare_and_print_ast(
                parse_select(f"SELECT {field_name} FROM system.{table_name}"), context, dialect="clickhouse"
            )

    def test_data_deletion_requests_exposes_only_customer_safe_fields(self):
        table = SystemTables().children["data_deletion_requests"].get()
        assert isinstance(table, Table)

        assert {name for name, field in table.fields.items() if not field.hidden} == {
            "id",
            "status",
            "query",
            "variables",
            "selected_count",
            "created_by_id",
            "created_by_staff",
            "created_at",
            "updated_at",
            "approved_at",
            "selection_calculated_at",
        }


def _create_batch_export(team: Team, label: str) -> uuid.UUID:
    return batch_exports_testing.create_batch_export(
        team.pk, name=f"export_{label}", destination_type=BatchExportDestinationType.AWS_S3, destination_config={}
    )


def _create_data_deletion_request(team: Team, label: str) -> DataDeletionRequest:
    return DataDeletionRequest.objects.create(
        team_id=team.pk,
        request_type=RequestType.HOGQL_EVENT_REMOVAL,
        execution_mode=ExecutionMode.DEFERRED,
        hogql_query=f"SELECT uuid FROM events WHERE event = '{label}'",
        status=RequestStatus.PENDING,
    )


def _create_batch_export_backfill(team: Team, label: str) -> uuid.UUID:
    batch_export_id = batch_exports_testing.create_batch_export(
        team.pk,
        name=f"export_for_backfill_{label}",
        destination_type=BatchExportDestinationType.AWS_S3,
        destination_config={},
    )
    return batch_exports_testing.create_backfill(
        batch_export_id, team_id=team.pk, status=BatchExportBackfillStatus.RUNNING
    )


def _create_batch_export_run(team: Team, label: str) -> uuid.UUID:
    batch_export_id = batch_exports_testing.create_batch_export(
        team.pk,
        name=f"export_for_run_{label}",
        destination_type=BatchExportDestinationType.AWS_S3,
        destination_config={},
    )
    return batch_exports_testing.create_batch_export_run(
        batch_export_id=batch_export_id, status=BatchExportRunStatus.RUNNING, data_interval_end=timezone.now()
    )


def _create_batch_export_on_demand(team: Team, label: str) -> uuid.UUID:
    return batch_exports_testing.create_batch_export_on_demand(
        team.pk, destination_type=BatchExportDestinationType.AWS_S3, destination_config={}
    )


def _create_batch_export_run_on_demand(team: Team, label: str) -> uuid.UUID:
    return batch_exports_testing.create_batch_export_run(
        on_demand_id=_create_batch_export_on_demand(team, label),
        status=BatchExportRunStatus.RUNNING,
        data_interval_end=timezone.now(),
    )


def _create_alert(team: Team, label: str) -> AlertConfiguration:
    insight = Insight.objects.create(team=team, name=f"insight_for_alert_{label}")
    return AlertConfiguration.objects.create(team=team, insight=insight, name=f"alert_{label}")


def _create_native_insight_alert(team: Team, label: str) -> uuid.UUID:
    insight = Insight.objects.create(team=team, name=f"insight_for_native_alert_{label}")
    with team_scope(team.pk):
        return alerts_platform_testing.create_configuration(
            team_id=team.pk,
            name=f"native_alert_{label}",
            source_kind="insight",
            source_config={"insight_id": insight.id},
            check_interval_minutes=60,
            owner="platform",
        ).id


def _create_alert_investigation(team: Team, label: str) -> InsightAlertInvestigation:
    return InsightAlertInvestigation.objects.for_team(team.pk).create(
        team=team,
        configuration_id=_create_native_insight_alert(team, label),
        evaluation_key=f"slot:{label}",
        kind=InsightAlertInvestigation.Kind.AGENT,
        status="pending",
    )


def _create_native_logs_alert(team: Team, label: str) -> uuid.UUID:
    with team_scope(team.pk):
        return alerts_platform_testing.create_configuration(
            team_id=team.pk,
            name=f"native_logs_alert_{label}",
            source_kind="logs",
            source_config={"filters": {}, "condition": {"threshold_count": 5}},
            check_interval_minutes=5,
            owner="platform",
        ).id


def _create_activity_log(team: Team, label: str) -> ActivityLog:
    return ActivityLog.objects.create(team_id=team.pk, activity="updated", scope="FeatureFlag", item_id=label)


def _create_account(team: Team, label: str):
    return create_account(team_id=team.pk, name=f"account_{label}", external_id=f"ext_{label}")


def _create_custom_property_definition(team: Team, label: str):
    return create_custom_property_definition(team_id=team.pk, name=f"def_{label}")


def _create_customer_task(team: Team, label: str):
    return create_customer_task(team_id=team.pk, name=f"customer_task_{label}")


def _create_account_relationship(team: Team, label: str):
    account = create_account(team_id=team.pk, name=f"account_{label}")
    definition = create_account_relationship_definition(team_id=team.pk, name=f"rel_{label}")
    return create_account_relationship(team_id=team.pk, account=account, definition=definition)


def _create_account_relationship_definition(team: Team, label: str):
    return create_account_relationship_definition(team_id=team.pk, name=f"rel_def_{label}")


def _create_feature_request(team: Team, label: str):
    account = create_account(team_id=team.pk, name=f"feature_request_account_{label}")
    feature_request = create_feature_request(team_id=team.pk, title=f"feature_request_{label}")
    create_feature_request_account_link(team_id=team.pk, feature_request=feature_request, account=account)
    return feature_request


def _create_feature_request_product_area(team: Team, label: str):
    return create_feature_request_product_area(team_id=team.pk, name=f"product_area_{label}")


def _create_feature_request_account_link(team: Team, label: str):
    account = create_account(team_id=team.pk, name=f"linked_account_{label}")
    feature_request = create_feature_request(team_id=team.pk, title=f"linked_request_{label}")
    return create_feature_request_account_link(team_id=team.pk, feature_request=feature_request, account=account)


def _create_feature_request_evidence(team: Team, label: str):
    account_link = _create_feature_request_account_link(team, label)
    return create_feature_request_evidence(team_id=team.pk, account_link=account_link, summary=f"evidence_{label}")


def _create_feature_request_product_area_link(team: Team, label: str):
    feature_request = _create_feature_request(team, label)
    product_area = _create_feature_request_product_area(team, label)
    return create_feature_request_product_area_link(
        team_id=team.pk, feature_request=feature_request, product_area=product_area
    )


def _create_feature_request_history(team: Team, label: str):
    feature_request = _create_feature_request(team, label)
    return create_feature_request_history(team_id=team.pk, feature_request=feature_request, changed_at=timezone.now())


def _create_action(team: Team, label: str) -> int:
    return create_action(team=team, name=f"action_{label}").id


def _create_cohort(team: Team, label: str) -> Cohort:
    return Cohort.objects.create(team=team, name=f"cohort_{label}")


def _create_annotation(team: Team, label: str) -> SimpleNamespace:
    return SimpleNamespace(pk=annotations_testing.create_annotation(team_id=team.pk, content=f"annotation_{label}"))


def _create_autoresearch_pipeline(team: Team, label: str) -> SimpleNamespace:
    # autoresearch is sealed: the row is planted through its facade, so only the id comes back.
    return SimpleNamespace(pk=autoresearch_testing.create_pipeline(team_id=team.pk, name=f"pipeline_{label}"))


def _create_autoresearch_training_run(team: Team, label: str) -> SimpleNamespace:
    pipeline = _create_autoresearch_pipeline(team, label)
    return SimpleNamespace(pk=autoresearch_testing.create_training_run(pipeline_id=pipeline.pk))


def _create_autoresearch_iteration(team: Team, label: str) -> SimpleNamespace:
    training_run = _create_autoresearch_training_run(team, label)
    return SimpleNamespace(pk=autoresearch_testing.create_iteration(training_run_id=training_run.pk))


def _create_autoresearch_model(team: Team, label: str) -> SimpleNamespace:
    pipeline = _create_autoresearch_pipeline(team, label)
    return SimpleNamespace(pk=autoresearch_testing.create_model(pipeline_id=pipeline.pk))


def _create_cohort_calculation_history(team: Team, label: str) -> CohortCalculationHistory:
    cohort = Cohort.objects.create(team=team, name=f"cohort_for_calc_{label}")
    return CohortCalculationHistory.objects.create(team=team, cohort=cohort, filters={})


def _create_dashboard(team: Team, label: str) -> Dashboard:
    return Dashboard.objects.create(team=team, name=f"dashboard_{label}")


def _create_dashboard_v2_board(team: Team, label: str) -> str:
    user = User.objects.create(email=f"board_{label}@example.com")
    spec: dict[str, Any] = {
        "version": 2,
        "title": f"board_{label}",
        "tabs": [{"id": "main", "title": "Main", "tiles": []}],
    }
    with team_scope(team.pk):
        return str(dashboards_api.create_board(team.pk, user.pk, spec, can_access=lambda *_: True).id)


def _create_dashboard_tile(team: Team, label: str) -> DashboardTile:
    dashboard = Dashboard.objects.create(team=team, name=f"dashboard_for_tile_{label}")
    insight = Insight.objects.create(team=team, short_id=f"tile_{label}"[:12], name=f"insight_{label}")
    return DashboardTile.objects.create(dashboard=dashboard, insight=insight)


def _create_dataset(team: Team, label: str) -> Dataset:
    return Dataset.objects.for_team(team.id, canonical=True).create(team=team, name=f"dataset_{label}")


def _create_dataset_revision(team: Team, label: str) -> DatasetRevision:
    dataset = _create_dataset(team, f"for_revision_{label}")
    return DatasetRevision.objects.for_team(team.id, canonical=True).create(team=team, dataset=dataset, revision=1)


def _create_dataset_item(team: Team, label: str) -> DatasetItem:
    dataset = _create_dataset(team, f"for_item_{label}")
    return DatasetItem.objects.for_team(team.id, canonical=True).create(
        team=team, dataset=dataset, client_item_id=f"item_{label}"
    )


def _create_dataset_item_version(team: Team, label: str) -> DatasetItemVersion:
    dataset = _create_dataset(team, f"for_version_{label}")
    revision = DatasetRevision.objects.for_team(team.id, canonical=True).create(team=team, dataset=dataset, revision=1)
    item = DatasetItem.objects.for_team(team.id, canonical=True).create(
        team=team, dataset=dataset, client_item_id=f"versioned_item_{label}"
    )
    return DatasetItemVersion.objects.for_team(team.id, canonical=True).create(
        team=team,
        dataset=dataset,
        dataset_item=item,
        dataset_revision=revision,
        version=1,
        input={"label": label},
    )


def _create_data_modeling_job(team: Team, label: str) -> DataModelingJob:
    saved_query = DataWarehouseSavedQuery.objects.create(
        team=team, name=f"query_{label}", query={"kind": "HogQLQuery", "query": "SELECT 1"}
    )
    return DataModelingJob.objects.create(team=team, saved_query=saved_query)


def _create_data_warehouse_saved_query(team: Team, label: str) -> DataWarehouseSavedQuery:
    return DataWarehouseSavedQuery.objects.create(
        team=team, name=f"view_{label}", query={"kind": "HogQLQuery", "query": "SELECT 1"}
    )


def _create_data_warehouse_source(team: Team, label: str) -> ExternalDataSource:
    return ExternalDataSource.objects.create(
        team=team,
        source_id=f"source_{label}",
        connection_id=f"conn_{label}",
        status="Running",
        source_type="Stripe",
    )


def _create_data_warehouse_table(team: Team, label: str) -> DataWarehouseTableModel:
    return DataWarehouseTableModel.raw_objects.create(
        team=team, name=f"table_{label}", format="CSV", url_pattern="s3://bucket/path", columns={}
    )


def _create_source_sync_job(team: Team, label: str) -> ExternalDataJob:
    source = ExternalDataSource.objects.create(
        team=team,
        source_id=f"source_for_job_{label}",
        connection_id=f"conn_for_job_{label}",
        status="Running",
        source_type="Stripe",
    )
    return ExternalDataJob.objects.create(
        team=team,
        pipeline=source,
        status="Completed",
        rows_synced=100,
    )


def _create_source_schema(team: Team, label: str) -> ExternalDataSchema:
    source = ExternalDataSource.objects.create(
        team=team,
        source_id=f"source_for_schema_{label}",
        connection_id=f"conn_for_schema_{label}",
        status="Running",
        source_type="Stripe",
    )
    return ExternalDataSchema.objects.create(
        team=team,
        source=source,
        name=f"schema_{label}",
        should_sync=True,
        status="Completed",
    )


def _create_early_access_feature(team: Team, label: str) -> EarlyAccessFeature:
    flag = FeatureFlag.objects.create(team=team, key=f"eaf_flag_{label}")
    return EarlyAccessFeature.objects.create(team=team, name=f"eaf_{label}", stage="draft", feature_flag=flag)


def _get_or_create_user_for_team(team: Team, label: str):
    from posthog.models.user import User

    user = User.objects.filter(organization_membership__organization=team.organization).first()
    if not user:
        user = User.objects.create(email=f"test_{label}@posthog.com")
    return user


def _create_endpoint(team: Team, label: str) -> Endpoint:
    user = _get_or_create_user_for_team(team, label)
    return Endpoint.objects.create(team=team, name=f"ep_{label}", created_by=user)


def _create_endpoint_version(team: Team, label: str) -> EndpointVersion:
    user = _get_or_create_user_for_team(team, label)
    endpoint = Endpoint.objects.create(team=team, name=f"ep_for_ver_{label}", created_by=user)
    return EndpointVersion.objects.create(
        endpoint=endpoint,
        team=team,
        version=1,
        query={"kind": "HogQLQuery", "query": "SELECT 1"},
        created_by=user,
    )


def _create_error_tracking_issue(team: Team, label: str) -> uuid.UUID:
    return create_issue(team_id=team.pk, name=f"issue_{label}")


def _create_error_tracking_issue_assignment(team: Team, label: str) -> uuid.UUID:
    issue_id = create_issue(team_id=team.pk, name=f"assigned_issue_{label}")
    return create_issue_assignment(team_id=team.pk, issue_id=issue_id)


def _create_error_tracking_issue_fingerprint(team: Team, label: str) -> uuid.UUID:
    issue_id = create_issue(team_id=team.pk, name=f"fp_issue_{label}")
    return create_issue_fingerprint(team_id=team.pk, issue_id=issue_id, fingerprint=f"fp_{label}")


def _create_error_tracking_assignment_rule(team: Team, label: str) -> uuid.UUID:
    return create_assignment_rule(team_id=team.pk)


def _create_error_tracking_bypass_rule(team: Team, label: str) -> uuid.UUID:
    return create_bypass_rule(team_id=team.pk)


def _create_error_tracking_severity_rule(team: Team, label: str) -> uuid.UUID:
    return create_severity_rule(team_id=team.pk)


def _create_error_tracking_suppression_rule(team: Team, label: str) -> uuid.UUID:
    return create_suppression_rule(team_id=team.pk)


def _create_error_tracking_release(team: Team, label: str) -> uuid.UUID:
    return create_release(team_id=team.pk, hash_id=f"hash_{label}", version=f"v_{label}", project=f"proj_{label}")


def _create_error_tracking_symbol_set(team: Team, label: str) -> uuid.UUID:
    return create_symbol_set(team_id=team.pk, ref=f"symbol_set_{label}", storage_ptr=f"symbolsets/{label}")


def _create_hog_flow(team: Team, label: str) -> str:
    return create_workflow_for_test(team_id=team.id, name=f"flow_{label}").id


def _create_message_category(team: Team, label: str) -> uuid.UUID:
    return create_message_category_for_test(team_id=team.pk, key=f"category_{label}", name=f"Category {label}")


def _create_message_recipient_preference(team: Team, label: str) -> uuid.UUID:
    return create_recipient_preference_for_test(
        team_id=team.pk, identifier=f"{label}@example.com", preferences={"$all": "OPTED_OUT"}
    )


def _create_hog_function(team: Team, label: str) -> HogFunction:
    return HogFunction.objects.create(
        team=team,
        name=f"function_{label}",
        type="destination",
        hog="return true",
        enabled=True,
    )


def _create_experiment(team: Team, label: str) -> int:
    flag = FeatureFlag.objects.create(team=team, key=f"flag_for_exp_{label}")
    return create_experiment(team_id=team.id, name=f"experiment_{label}", feature_flag_id=flag.id)


def _create_experiment_saved_metric(team: Team, label: str) -> int:
    return create_saved_metric(team_id=team.id, name=f"saved_metric_{label}", query={"kind": "ExperimentMetric"})


def _create_experiment_to_saved_metric(team: Team, label: str) -> int:
    return link_saved_metric(
        experiment_id=_create_experiment(team, label), saved_metric_id=_create_experiment_saved_metric(team, label)
    )


def _create_export(team: Team, label: str) -> ExportedAsset:
    return ExportedAsset.objects.create(team=team, export_format="text/csv")


def _create_feature_flag(team: Team, label: str) -> FeatureFlag:
    return FeatureFlag.objects.create(team=team, key=f"flag_{label}")


def _create_group(team: Team, label: str) -> Group:
    # Seed straight into the persons DB (off-Django psycopg) — the federated system table reads
    # it back from there. The personhog fake stays active for the HogQL Database build, so this
    # bypasses it deliberately via the low-level insert.
    with persons_db_connection(writer=True, autocommit=True) as conn:
        group_id = insert_seed_group(
            conn, team_id=team.id, group_key=f"group_{label}", group_type_index=0, group_properties={}, version=0
        )
    group = Group(team_id=team.id, group_key=f"group_{label}", group_type_index=0, group_properties={})
    group.id = group_id
    return group


def _create_group_type_mapping(team: Team, label: str) -> GroupTypeMapping:
    with persons_db_connection(writer=True, autocommit=True) as conn:
        mapping_id = insert_seed_group_type_mapping(
            conn, project_id=team.project_id, team_id=team.id, group_type=f"type_{label}", group_type_index=0
        )
    mapping = GroupTypeMapping(
        project_id=team.project_id, team_id=team.id, group_type=f"type_{label}", group_type_index=0
    )
    mapping.id = mapping_id
    return mapping


def _create_integration(team: Team, label: str):
    from posthog.models.integration import Integration

    return Integration.objects.create(team=team, kind="slack", errors="")


def _create_integration_repository_cache_entry(team: Team, label: str):
    from posthog.models.integration import Integration
    from posthog.models.integration_repository_cache import IntegrationRepositoryCacheEntry

    integration = Integration.objects.create(team=team, kind="github", errors="")
    return IntegrationRepositoryCacheEntry.objects.create(
        integration=integration,
        team=team,
        full_name=f"owner/repo_{label}",
        default_branch="main",
        default_branch_sha=f"sha_{label}",
    )


def _create_logs_view(team: Team, label: str) -> LogsView:
    return LogsView.objects.create(team=team, name=f"logs_view_{label}")


def _create_logs_alert(team: Team, label: str) -> LogsAlertConfiguration:
    return LogsAlertConfiguration.objects.create(
        team=team,
        name=f"logs_alert_{label}",
        threshold_count=10,
    )


def _create_replay_scanner(team: Team, label: str) -> uuid.UUID:
    return replay_vision_testing.create_scanner(team=team, name=f"replay_scanner_{label}")


def _create_evaluation_directory(team: Team, label: str) -> EvaluationDirectory:
    user = _get_or_create_user_for_team(team, label)
    return EvaluationDirectory.objects.for_team(team.id).create(
        team=team,
        name=f"evaluation_directory_{label}",
        created_by=user,
    )


def _create_evaluation(team: Team, label: str) -> Evaluation:
    user = _get_or_create_user_for_team(team, label)
    return Evaluation.objects.create(
        team=team,
        name=f"evaluation_{label}",
        evaluation_type="hog",
        evaluation_config={"source": "return true"},
        output_type="boolean",
        created_by=user,
    )


def _create_review_queue(team: Team, label: str) -> ReviewQueue:
    user = _get_or_create_user_for_team(team, label)
    return ReviewQueue.objects.create(team=team, name=f"review_queue_{label}", created_by=user)


def _create_review_queue_item(team: Team, label: str) -> ReviewQueueItem:
    user = _get_or_create_user_for_team(team, label)
    queue = ReviewQueue.objects.create(team=team, name=f"review_queue_for_item_{label}", created_by=user)
    return ReviewQueueItem.objects.create(team=team, queue=queue, trace_id=f"trace_{label}", created_by=user)


def _create_trace_review(team: Team, label: str) -> TraceReview:
    user = _get_or_create_user_for_team(team, label)
    return TraceReview.objects.create(
        team=team,
        trace_id=f"trace_review_{label}",
        created_by=user,
        reviewed_by=user,
    )


def _create_score_definition(team: Team, label: str) -> ScoreDefinition:
    user = _get_or_create_user_for_team(team, label)
    definition = ScoreDefinition.objects.create(
        team=team,
        name=f"score_definition_{label}",
        description="",
        kind=ScoreDefinition.Kind.BOOLEAN,
        created_by=user,
    )
    definition.create_new_version(
        config={"true_label": "Yes", "false_label": "No"},
        created_by=user,
    )
    return definition


def _create_trace_review_score(team: Team, label: str) -> TraceReviewScore:
    user = _get_or_create_user_for_team(team, label)
    review = TraceReview.objects.create(
        team=team,
        trace_id=f"trace_review_for_score_{label}",
        created_by=user,
        reviewed_by=user,
    )
    definition = ScoreDefinition.objects.create(
        team=team,
        name=f"score_definition_{label}",
        description="",
        kind=ScoreDefinition.Kind.BOOLEAN,
        created_by=user,
    )
    version = definition.create_new_version(
        config={"true_label": "Yes", "false_label": "No"},
        created_by=user,
    )

    return TraceReviewScore.objects.create(
        team=team,
        review=review,
        definition=definition,
        definition_version=version.id,
        definition_version_number=version.version,
        definition_config=version.config,
        boolean_value=True,
        created_by=user,
    )


def _create_insight(team: Team, label: str) -> Insight:
    return Insight.objects.create(team=team, name=f"insight_{label}")


def _create_insight_variable(team: Team, label: str) -> InsightVariable:
    return InsightVariable.objects.create(team=team, name=f"var_{label}", type="String")


def _create_notebook(team: Team, label: str) -> Notebook:
    return Notebook.objects.create(team=team, title=f"notebook_{label}")


def _create_session_recording(team: Team, label: str):
    from products.session_replay.backend.facade.testing import create_recording_row

    return create_recording_row(team_id=team.id, session_id=f"session_{label}")


def _create_session_recording_playlist(team: Team, label: str):
    from products.session_replay.backend.facade.contracts import PlaylistType
    from products.session_replay.backend.facade.testing import create_playlist_row

    return create_playlist_row(team_id=team.id, name=f"playlist_{label}", type=PlaylistType.COLLECTION).id


def _create_support_ticket(team: Team, label: str) -> Ticket:
    return Ticket.objects.create_with_number(
        team=team,
        channel_source="widget",
        widget_session_id=f"session_{label}",
        distinct_id=f"user_{label}",
        status="new",
        organization_id=f"organization_{label}",
    )


def _create_account_meeting(team: Team, label: str):
    account = create_account(team_id=team.pk, name=f"account_{label}")
    return create_meeting(team_id=team.pk, account=account, ical_uid=f"meeting_{label}", start_time=timezone.now())


def _create_account_channel_summary(team: Team, label: str):
    account = create_account(team_id=team.pk, name=f"account_{label}")
    return create_account_channel_summary(
        team_id=team.pk,
        account=account,
        slack_channel_id=f"channel_{label}",
        cadence="daily",
        period_start=timezone.now(),
        period_end=timezone.now(),
        content=f"summary_{label}",
    )


def _create_account_email_thread(team: Team, label: str) -> EmailThread:
    account = create_account(team_id=team.pk, name=f"account_{label}")
    thread = EmailThread.objects.for_team(team.id).create(
        team=team,
        canonical_thread_key=f"thread_{label}",
        subject=f"subject_{label}",
    )
    EmailThreadAccountLink.objects.for_team(team.id).create(
        team=team,
        thread=thread,
        account_id=str(account.id),
        match_source="known_email",
    )
    return thread


def _create_account_email_thread_link(team: Team, label: str) -> EmailThreadAccountLink:
    account = create_account(team_id=team.pk, name=f"account_{label}")
    thread = EmailThread.objects.for_team(team.id).create(
        team=team,
        canonical_thread_key=f"thread_{label}",
        subject=f"subject_{label}",
    )
    return EmailThreadAccountLink.objects.for_team(team.id).create(
        team=team,
        thread=thread,
        account_id=str(account.id),
        match_source="known_email",
    )


def _create_survey(team: Team, label: str) -> Survey:
    return Survey.objects.create(team=team, name=f"survey_{label}", type="popover")


def _create_survey_response_archive(team: Team, label: str) -> SurveyResponseArchive:
    return SurveyResponseArchive.objects.create(
        team=team,
        survey=_create_survey(team, f"archived_{label}"),
        response_uuid=uuid.uuid4(),
    )


def _create_public_task_channel(team: Team, label: str) -> Channel:
    with team_scope(team.pk):
        return Channel.objects.create(team=team, name=f"channel_{label}")


def _create_task(team: Team, label: str) -> Task:
    return Task.objects.create(
        team=team,
        channel=_create_public_task_channel(team, f"task_{label}"),
        title=f"task_{label}",
        description="x",
        origin_product=Task.OriginProduct.USER_CREATED,
    )


def _create_canvas(team: Team, label: str) -> uuid.UUID:
    with team_scope(team.pk):
        channel = _create_public_task_channel(team, f"canvas_{label}")
    return canvas_testing.create_canvas(team_id=team.pk, channel_id=channel.id, name=f"canvas_{label}")


def _create_task_run(team: Team, label: str) -> TaskRun:
    task = Task.objects.create(
        team=team,
        channel=_create_public_task_channel(team, f"run_{label}"),
        title=f"task_for_run_{label}",
        description="x",
        origin_product=Task.OriginProduct.USER_CREATED,
    )
    return TaskRun.objects.create(task=task, team=team, status=TaskRun.Status.QUEUED)


def _create_slack_thread_mapping(
    team: Team, label: str, task: Task | None = None, conversation_type: str | None = "public_channel"
) -> SlackThreadTaskMapping:
    if task is None:
        task = Task.objects.create(
            team=team, title=f"slack_{label}", description="x", origin_product=Task.OriginProduct.SLACK
        )
    run = TaskRun.objects.create(task=task, team=team, status=TaskRun.Status.COMPLETED)
    return SlackThreadTaskMapping.objects.create(
        team=team,
        integration=_create_integration(team, label),
        slack_workspace_id="T00000000",
        channel=f"C_{label}",
        thread_ts=f"{uuid.uuid4().int % 10**10}.000100",
        task=task,
        task_run=run,
        mentioning_slack_user_id="U00000000",
        conversation_type=conversation_type,
    )


def _create_public_slack_task(team: Team, label: str) -> Task:
    return _create_slack_thread_mapping(team, label).task


def _create_file_system(team: Team, label: str):
    from posthog.models.file_system.file_system import FileSystem

    return FileSystem.objects.create(
        team=team,
        path=f"Channels/{label}",
        type="task",
        ref=label,
        surface="desktop",
    )


def _create_sandbox_environment(team: Team, label: str) -> SandboxEnvironment:
    # private=False so the row is queryable via HogQL — the privacy predicate
    # excludes private environments. Privacy filtering itself is covered by
    # TestSystemTablesSandboxEnvironmentPrivacy.
    return SandboxEnvironment.objects.create(team=team, name=f"env_{label}", private=False)


def _create_event_definition(team: Team, label: str) -> EventDefinition:
    return EventDefinition.objects.create(team=team, project_id=team.project_id, name=f"event_{label}")


def _create_property_definition(team: Team, label: str) -> PropertyDefinition:
    return PropertyDefinition.objects.create(team=team, project_id=team.project_id, name=f"property_{label}")


def _create_tag(team: Team, label: str) -> Tag:
    return Tag.objects.create(team=team, name=f"tag_{label}")


def _create_revenue_analytics_config(team: Team, label: str) -> TeamRevenueAnalyticsConfig:
    return team.revenue_analytics_config


def _create_team(team: Team, label: str) -> Team:
    return team


def _create_inbox_report(team: Team, label: str) -> SignalReport:
    return SignalReport.objects.create(team=team, status=SignalReport.Status.READY, title=f"report_{label}")


def _create_inbox_report_check(team: Team, label: str) -> SignalReportCheck:
    return SignalReportCheck.objects.for_team(team.pk).create(
        team=team,
        report=_create_inbox_report(team, label),
        title=f"check_{label}",
        kind=SignalReportCheck.Kind.AGENT,
        next_run_at=timezone.now(),
        expires_at=timezone.now(),
    )


def _create_inbox_report_artefact(team: Team, label: str) -> SignalReportArtefact:
    return SignalReportArtefact.objects.create(
        team=team, report=_create_inbox_report(team, label), type="note", content=json.dumps({"note": label})
    )


def _create_inbox_report_action(team: Team, label: str) -> SignalReportAction:
    return SignalReportAction.objects.for_team(team.pk).create(
        team=team,
        report=_create_inbox_report(team, label),
        user=User.objects.create(email=f"{team.pk}-{label}@example.com"),
        type="view",
        last_at=timezone.now(),
    )


def _create_inbox_report_assignment(team: Team, label: str) -> SignalReportAssignment:
    return SignalReportAssignment.objects.for_team(team.pk).create(team=team, report=_create_inbox_report(team, label))


def _create_inbox_report_task(team: Team, label: str) -> SignalReportTask:
    return SignalReportTask.objects.create(
        team=team,
        report=_create_inbox_report(team, label),
        task=_create_task(team, label),
        relationship="implementation",
    )


def _create_inbox_report_pull_request(team: Team, label: str) -> SignalReportPullRequest:
    pull_request = SignalReportPullRequest.objects.for_team(team.pk).create(
        team=team, repository=f"example/{label}", number=1, url=f"https://example.com/{label}/pull/1"
    )
    artefact = _create_inbox_report_artefact(team, label)
    artefact.pull_request = pull_request
    artefact.save(update_fields=["pull_request"])
    return pull_request


def _create_scout_config(team: Team, label: str) -> SignalScoutConfig:
    return SignalScoutConfig.objects.for_team(team.pk).create(team=team, skill_name=f"scout-{label}")


def _create_scout_run(team: Team, label: str) -> SignalScoutRun:
    return SignalScoutRun.objects.for_team(team.pk).create(
        team=team,
        task_run=_create_task_run(team, label),
        scout_config=_create_scout_config(team, label),
        skill_name=f"scout-{label}",
        skill_version=1,
        summary=label,
    )


def _create_scout_run_emission(team: Team, label: str) -> SignalScoutEmission:
    run = _create_scout_run(team, label)
    return SignalScoutEmission.objects.for_team(team.pk).create(
        team=team, scout_run=run, finding_id=label, description=label, source_id=f"run:{run.pk}:finding:{label}"
    )


def _create_scout_scratchpad(team: Team, label: str) -> SignalScratchpad:
    return SignalScratchpad.objects.for_team(team.pk).create(team=team, key=f"memory:{label}", content=label)


def _create_signal_spend(team: Team, label: str) -> SignalSpend:
    return SignalSpend.objects.for_team(team.pk).create(
        team=team, kind=SignalSpend.Kind.AD_HOC, signal_id=uuid.uuid4(), spend="1.2345", finalized_at=timezone.now()
    )


def _create_task_artifact(team: Team, label: str) -> uuid.UUID:
    run = _create_task_run(team, label)
    return tasks_testing.create_task_artifact(
        team_id=team.pk,
        task_id=run.task_id,
        task_run_id=run.pk,
        name=label,
    )


def _create_usage_metric(team: Team, label: str) -> GroupUsageMetric:
    return GroupUsageMetric.objects.create(
        team=team,
        group_type_index=0,
        name=f"metric_{label}",
        filters={"events": []},
    )


def _create_business_knowledge_source(team: Team, label: str):
    with team_scope(team.pk):
        return KnowledgeSource.objects.create(
            team=team, name=f"bk_source_{label}", source_type=SourceType.TEXT, status=SourceStatus.READY
        )


def _create_business_knowledge_document(team: Team, label: str):
    with team_scope(team.pk):
        source = KnowledgeSource.objects.create(
            team=team, name=f"bk_source_for_doc_{label}", source_type=SourceType.TEXT, status=SourceStatus.READY
        )
        return KnowledgeDocument.objects.create(
            team=team, source=source, stable_id=f"stable_{label}", content=f"content_{label}"
        )


def _create_business_knowledge_chunk(team: Team, label: str):
    with team_scope(team.pk):
        source = KnowledgeSource.objects.create(
            team=team, name=f"bk_source_for_chunk_{label}", source_type=SourceType.TEXT, status=SourceStatus.READY
        )
        doc = KnowledgeDocument.objects.create(
            team=team, source=source, stable_id=f"stable_chunk_{label}", content=f"content_{label}"
        )
        return KnowledgeChunk.objects.create(
            id=uuid.uuid4(),
            team=team,
            source=source,
            document=doc,
            ordinal=0,
            content=f"chunk_content_{label}",
            char_count=len(f"chunk_content_{label}"),
        )


SYSTEM_TABLE_FACTORIES = [
    ("account_relationship_definitions", _create_account_relationship_definition),
    ("aeo_brands", create_brand),
    ("aeo_citation_checks", create_citation_check),
    ("account_relationships", _create_account_relationship),
    ("accounts", _create_account),
    ("activity_logs", _create_activity_log),
    ("actions", _create_action),
    ("alerts", _create_alert),
    ("alerts", _create_native_insight_alert),
    ("alert_investigations", _create_alert_investigation),
    ("annotations", _create_annotation),
    ("autoresearch_iterations", _create_autoresearch_iteration),
    ("autoresearch_models", _create_autoresearch_model),
    ("autoresearch_pipelines", _create_autoresearch_pipeline),
    ("autoresearch_training_runs", _create_autoresearch_training_run),
    ("batch_export_backfills", _create_batch_export_backfill),
    ("batch_export_on_demands", _create_batch_export_on_demand),
    ("batch_export_runs", _create_batch_export_run),
    # A run parented by an on-demand export exercises the other branch of the runs table's scoping predicate
    ("batch_export_runs", _create_batch_export_run_on_demand),
    ("batch_exports", _create_batch_export),
    ("business_knowledge_chunks", _create_business_knowledge_chunk),
    ("business_knowledge_documents", _create_business_knowledge_document),
    ("business_knowledge_sources", _create_business_knowledge_source),
    ("canvases", _create_canvas),
    ("cohorts", _create_cohort),
    ("cohort_calculation_history", _create_cohort_calculation_history),
    ("custom_property_definitions", _create_custom_property_definition),
    ("customer_tasks", _create_customer_task),
    ("_account_meetings", _create_account_meeting),
    ("_account_channel_summaries", _create_account_channel_summary),
    ("_account_email_threads", _create_account_email_thread),
    ("_account_email_thread_links", _create_account_email_thread_link),
    ("dashboards", _create_dashboard),
    ("dashboard_tiles", _create_dashboard_tile),
    ("dataset_item_versions", _create_dataset_item_version),
    ("dataset_items", _create_dataset_item),
    ("dataset_revisions", _create_dataset_revision),
    ("datasets", _create_dataset),
    ("data_deletion_requests", _create_data_deletion_request),
    ("data_modeling_jobs", _create_data_modeling_job),
    ("data_modeling_views", _create_data_warehouse_saved_query),
    ("data_warehouse_sources", _create_data_warehouse_source),
    ("data_warehouse_tables", _create_data_warehouse_table),
    ("early_access_features", _create_early_access_feature),
    ("data_modeling_endpoint_versions", _create_endpoint_version),
    ("data_modeling_endpoints", _create_endpoint),
    ("error_tracking_assignment_rules", _create_error_tracking_assignment_rule),
    ("error_tracking_bypass_rules", _create_error_tracking_bypass_rule),
    ("error_tracking_issue_assignments", _create_error_tracking_issue_assignment),
    ("error_tracking_issue_fingerprints", _create_error_tracking_issue_fingerprint),
    ("source_sync_jobs", _create_source_sync_job),
    ("error_tracking_issues", _create_error_tracking_issue),
    ("error_tracking_releases", _create_error_tracking_release),
    ("error_tracking_severity_rules", _create_error_tracking_severity_rule),
    ("error_tracking_symbol_sets", _create_error_tracking_symbol_set),
    ("error_tracking_suppression_rules", _create_error_tracking_suppression_rule),
    ("evaluation_directories", _create_evaluation_directory),
    ("event_definitions", _create_event_definition),
    ("evaluations", _create_evaluation),
    ("experiments", _create_experiment),
    ("experiment_saved_metrics", _create_experiment_saved_metric),
    ("experiment_to_saved_metrics", _create_experiment_to_saved_metric),
    ("exports", _create_export),
    ("feature_flags", _create_feature_flag),
    ("feature_request_account_links", _create_feature_request_account_link),
    ("feature_request_evidence", _create_feature_request_evidence),
    ("feature_request_history", _create_feature_request_history),
    ("feature_request_product_area_links", _create_feature_request_product_area_link),
    ("feature_request_product_areas", _create_feature_request_product_area),
    ("feature_requests", _create_feature_request),
    ("file_system", _create_file_system),
    ("groups", _create_group),
    ("group_type_mappings", _create_group_type_mapping),
    ("hog_flows", _create_hog_flow),
    ("hog_functions", _create_hog_function),
    ("insights", _create_insight),
    ("insight_variables", _create_insight_variable),
    ("integrations", _create_integration),
    ("inbox_report_actions", _create_inbox_report_action),
    ("inbox_report_artefacts", _create_inbox_report_artefact),
    ("inbox_report_assignments", _create_inbox_report_assignment),
    ("inbox_report_checks", _create_inbox_report_check),
    ("inbox_report_pull_requests", _create_inbox_report_pull_request),
    ("inbox_report_tasks", _create_inbox_report_task),
    ("inbox_reports", _create_inbox_report),
    ("integration_repository_cache", _create_integration_repository_cache_entry),
    ("logs_alerts", _create_logs_alert),
    ("logs_alerts", _create_native_logs_alert),
    ("property_definitions", _create_property_definition),
    ("replay_scanners", _create_replay_scanner),
    ("revenue_analytics_config", _create_revenue_analytics_config),
    ("logs_views", _create_logs_view),
    ("message_categories", _create_message_category),
    ("message_recipient_preferences", _create_message_recipient_preference),
    ("notebooks", _create_notebook),
    ("review_queue_items", _create_review_queue_item),
    ("review_queues", _create_review_queue),
    ("sandbox_environments", _create_sandbox_environment),
    ("score_definitions", _create_score_definition),
    ("scout_configs", _create_scout_config),
    ("scout_run_emissions", _create_scout_run_emission),
    ("scout_runs", _create_scout_run),
    ("scout_scratchpad", _create_scout_scratchpad),
    ("signal_spend", _create_signal_spend),
    ("_signal_spend_scout_runs", _create_scout_run),
    ("session_recording_playlists", _create_session_recording_playlist),
    ("session_recordings", _create_session_recording),
    ("source_schemas", _create_source_schema),
    ("support_tickets", _create_support_ticket),
    ("survey_response_archives", _create_survey_response_archive),
    ("surveys", _create_survey),
    ("_task_public_channels", _create_public_task_channel),
    ("_dashboard_v2_boards", _create_dashboard_v2_board),
    ("_task_public_slack_tasks", _create_public_slack_task),
    ("tags", _create_tag),
    ("task_artifacts", _create_task_artifact),
    ("task_runs", _create_task_run),
    ("tasks", _create_task),
    ("teams", _create_team),
    ("trace_review_scores", _create_trace_review_score),
    ("trace_reviews", _create_trace_review),
    ("usage_metrics", _create_usage_metric),
]


class TestSystemTablesTeamIsolation(NonAtomicBaseTest):
    """Create entities in two teams and query via ClickHouse's postgresql() function
    to verify each team only sees its own data.

    Group/group_type_mapping rows are seeded straight into the persons DB via psycopg (what the
    federated system table reads), while the personhog fake stays active so the HogQL Database
    build's group-type lookup resolves. setUp truncates those persons tables because the psycopg
    writes commit outside Django's per-test transaction."""

    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self):
        super().setUp()
        # The group factories commit to the persons DB outside Django's transaction, so clear them
        # here for per-test isolation (this class isn't persons_db_direct, so the autouse truncate
        # fixture doesn't run).
        with persons_db_connection(writer=True, autocommit=True) as conn, conn.cursor() as cursor:
            cursor.execute("TRUNCATE TABLE posthog_group, posthog_grouptypemapping RESTART IDENTITY CASCADE")
        other_org = Organization.objects.create(name="other_org")
        other_project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=other_org)
        self.other_team = Team.objects.create(id=other_project.id, project=other_project, organization=other_org)

    def _authorize_data_deletion_requests(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save(update_fields=["level"])

    @parameterized.expand(SYSTEM_TABLE_FACTORIES)
    def test_system_table_returns_only_own_team_data(self, table_name, factory):
        if table_name == "data_deletion_requests":
            self._authorize_data_deletion_requests()

        obj_team1 = factory(self.team, "team1")
        obj_team2 = factory(self.other_team, "team2")

        response = execute_hogql_query(f"SELECT id FROM system.{table_name}", team=self.team, user=self.user)
        ids = {str(row[0]) for row in response.results}

        # A factory returns either a model instance or a bare id (error_tracking's testing door returns ids).
        assert str(getattr(obj_team1, "pk", obj_team1)) in ids
        assert str(getattr(obj_team2, "pk", obj_team2)) not in ids

    def test_error_tracking_issue_severity(self):
        create_issue(team_id=self.team.pk, name="high_severity_issue", severity="high")

        response = execute_hogql_query(
            "SELECT severity FROM system.error_tracking_issues WHERE severity IS NOT NULL",
            team=self.team,
            user=self.user,
        )

        assert response.results == [("high",)]

    @parameterized.expand(
        [
            ("no_schemas", []),
            ("never_ran", [(None, True)]),
            ("all_completed", [("Completed", True)]),
            ("one_failed", [("Completed", True), ("Failed", True)]),
            ("failed_but_disabled", [("Completed", True), ("Failed", False)]),
            ("running_but_disabled", [("Completed", True), ("Running", False)]),
            ("billing_limit", [("Completed", True), ("BillingLimitReached", True)]),
            ("all_disabled", [("Completed", False)]),
            ("failed_but_deleted", [("Completed", True), ("Failed", True, True)]),
        ]
    )
    def test_data_warehouse_sources_status_matches_the_source_api(self, _name, schema_states):
        source = ExternalDataSource.objects.create(
            team=self.team, source_id="status", connection_id="status", status="Running", source_type="Stripe"
        )
        schemas = [
            ExternalDataSchema.objects.create(
                team=self.team,
                source=source,
                name=f"schema_{index}",
                should_sync=state[1],
                status=state[0],
                deleted=state[2] if len(state) > 2 else False,
            )
            for index, state in enumerate(schema_states)
        ]
        # A second source keeps its own rollup: the join must not mix schemas across sources.
        other = ExternalDataSource.objects.create(
            team=self.team, source_id="other", connection_id="other", status="Running", source_type="Stripe"
        )
        ExternalDataSchema.objects.create(team=self.team, source=other, name="other", should_sync=True, status="Failed")
        live = [schema for schema in schemas if not schema.deleted]

        response = execute_hogql_query(
            "SELECT id, status FROM system.data_warehouse_sources", team=self.team, user=self.user
        )

        assert {str(source_id): status for source_id, status in response.results} == {
            str(source.id): effective_source_status(
                [schema for schema in live if schema.should_sync], has_schemas=bool(live), fallback=source.status
            ),
            str(other.id): "Failed",
        }

    @parameterized.expand(
        [
            ("never_ran", None, None, None),
            # Rows whose last run predates the column only have the sync stamp.
            ("synced_only", datetime(2026, 11, 1, tzinfo=UTC), None, datetime(2026, 11, 1, tzinfo=UTC)),
            ("checked_only", None, datetime(2026, 11, 5, tzinfo=UTC), datetime(2026, 11, 5, tzinfo=UTC)),
            (
                "checked_after_sync",
                datetime(2026, 11, 1, tzinfo=UTC),
                datetime(2026, 11, 5, tzinfo=UTC),
                datetime(2026, 11, 5, tzinfo=UTC),
            ),
        ]
    )
    def test_source_schemas_last_checked_at(self, _name, last_synced_at, last_checked_at, expected):
        schema = _create_source_schema(self.team, "checked")
        ExternalDataSchema.objects.filter(pk=schema.pk).update(
            last_synced_at=last_synced_at, last_checked_at=last_checked_at
        )

        response = execute_hogql_query(
            "SELECT last_checked_at FROM system.source_schemas", team=self.team, user=self.user
        )

        assert [row[0] for row in response.results] == [expected]

    def test_data_deletion_requests_excludes_non_query_backed_requests(self):
        self._authorize_data_deletion_requests()

        visible = _create_data_deletion_request(self.team, "visible")
        DataDeletionRequest.objects.create(
            team_id=self.team.pk,
            request_type=RequestType.EVENT_REMOVAL,
            execution_mode=ExecutionMode.DEFERRED,
            events=["hidden"],
            start_time=timezone.now(),
            end_time=timezone.now(),
            status=RequestStatus.PENDING,
        )
        DataDeletionRequest.objects.create(
            team_id=self.team.pk,
            request_type=RequestType.HOGQL_EVENT_REMOVAL,
            execution_mode=ExecutionMode.DEFERRED,
            hogql_query="",
            status=RequestStatus.PENDING,
        )

        response = execute_hogql_query("SELECT id FROM system.data_deletion_requests", team=self.team, user=self.user)
        ids = {str(row[0]) for row in response.results}

        assert ids == {str(visible.pk)}


class TestSystemAlertTablesAccess(BaseTest):
    @parameterized.expand(
        [
            ("alerts", "alert:read", {"alert", "insight"}),
            ("alert_checks", "alert:read", {"alert", "insight"}),
            ("alert_investigations", "alert:read", {"alert", "insight"}),
            ("_platform_insight_alert_events", "alert:read", {"alert", "insight"}),
            ("logs_alerts", "logs:read", {"logs"}),
        ]
    )
    def test_alert_tables_keep_their_scope_gate(self, table_name: str, scope: str, resources_read: set[str]) -> None:
        psak = ProjectSecretAPIKey.objects.create(
            team=self.team, label=table_name, secure_value="sha256$" + "f" * 64, scopes=["insight:read"]
        )
        sql = f"SELECT count() FROM system.{table_name}"
        denied_context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=Database.create_for(team=self.team, user=ProjectSecretAPIKeyUser(psak)),
        )
        with self.assertRaises(QueryError):
            prepare_and_print_ast(parse_select(sql), denied_context, dialect="clickhouse")

        psak.scopes = [scope]
        psak.save()
        _, denied = _compute_system_table_access_decision(self.team, ProjectSecretAPIKeyUser(psak))
        assert "insights" in denied
        database = Database.create_for(team=self.team, user=ProjectSecretAPIKeyUser(psak))
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=database)
        prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

        # The cache key partitions on these, so a reader with narrower grants is never served a wider reader's rows.
        assert resources_read <= (queried_access_controlled_resources(HogQLQuery(query=sql), self.team) or set())


class TestSystemAlertTablesReadPlatform(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def _platform_alert(self, **fields) -> uuid.UUID:
        with team_scope(self.team.pk):
            return alerts_platform_testing.create_configuration(team_id=self.team.pk, **fields).id

    def _copy(self, legacy_id: uuid.UUID, **fields) -> uuid.UUID:
        return self._platform_alert(legacy_configuration_id=legacy_id, **fields)

    def _rows(self, sql: str) -> dict[str, tuple]:
        response = execute_hogql_query(sql, team=self.team, user=self.user)
        ids = [str(row[0]) for row in response.results]
        assert len(ids) == len(set(ids)), f"an alert shows more than once: {ids}"
        return {str(row[0]): tuple(row[1:]) for row in response.results}

    def test_alerts_shows_each_insight_alert_once_with_platform_settings_and_state(self):
        insight = Insight.objects.create(team=self.team, name="watched")
        own = AlertConfiguration.objects.create(
            team=self.team,
            insight=insight,
            name="row alert",
            calculation_interval="daily",
            detector_config={"type": "zscore"},
            investigation_agent_enabled=True,
        )
        moved = AlertConfiguration.objects.create(
            team=self.team, insight=insight, name="stale row name", calculation_interval="daily", owner="platform"
        )
        source = {
            "source_kind": "insight",
            "source_config": {"insight_id": insight.id, "config": {"series_index": 0}},
        }
        copy = self._copy(moved.id, name="copy name", check_interval_minutes=60, owner="platform", **source)
        first_group_fired_at = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
        with team_scope(self.team.pk):
            alerts_platform_testing.start_firing(
                copy, team_id=self.team.pk, at=datetime(2026, 11, 3, 9, 0, tzinfo=UTC), grouping_key="b"
            )
            alerts_platform_testing.start_firing(copy, team_id=self.team.pk, at=first_group_fired_at, grouping_key="a")
        self._copy(own.id, name="shadow copy", check_interval_minutes=60, owner="source", **source)
        native = self._platform_alert(
            name="native alert",
            check_interval_minutes=10080,
            owner="platform",
            snooze_until=timezone.now() + timedelta(days=1),
            check_status="errored",
            consecutive_failures=3,
            source_kind="insight",
            source_config={
                "insight_id": insight.id,
                "config": {"series_index": 0},
                "condition": {"detector": {"type": "llm"}},
                "investigation_agent_enabled": True,
            },
        )

        hidden = Insight.objects.create(team=self.team, name="denied")
        AlertConfiguration.objects.create(team=self.team, insight=hidden, name="row on a denied insight")
        self._platform_alert(
            name="native on a denied insight",
            check_interval_minutes=60,
            owner="platform",
            source_kind="insight",
            source_config={"insight_id": hidden.id},
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        AccessControl.objects.create(
            team=self.team,
            resource="insight",
            resource_id=str(hidden.id),
            access_level="none",
            organization_member=self.organization_membership,
        )

        rows = self._rows(
            "SELECT id, name, insight_id, state, calculation_interval, config.series_index, firing_started_at, "
            "check_status, consecutive_failures, detector_type, investigation_agent_enabled FROM system.alerts"
        )

        assert rows == {
            str(own.id): ("row alert", insight.id, "Not firing", "daily", None, None, None, None, "zscore", True),
            str(moved.id): (
                "copy name",
                insight.id,
                "Firing",
                "hourly",
                "0",
                first_group_fired_at,
                "ok",
                0,
                "threshold",
                False,
            ),
            str(native): ("native alert", insight.id, "Snoozed", "weekly", "0", None, "errored", 3, "llm", True),
        }

    def test_alerts_read_instances_only_for_runtime_columns_and_only_their_source(self):
        insight = Insight.objects.create(team=self.team, name="watched")
        insight_alert = self._platform_alert(
            name="insight alert",
            owner="platform",
            source_kind="insight",
            source_config={"insight_id": insight.id},
            check_interval_minutes=60,
        )
        self._platform_alert(
            name="logs alert",
            owner="platform",
            source_kind="logs",
            source_config={"filters": {}, "condition": {"threshold_count": 1}},
            check_interval_minutes=5,
        )

        def printed(sql: str) -> tuple[str, list]:
            database = Database.create_for(team=self.team, user=self.user)
            context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=database)
            query, _ = prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")
            return query, [value for value in context.values.values() if isinstance(value, tuple)]

        metadata_query, _ = printed(
            "SELECT id, name, check_status, consecutive_failures, detector_type, investigation_agent_enabled "
            "FROM system.alerts"
        )
        firing_query, _ = printed("SELECT id, firing_started_at FROM system.alerts")
        _, pushed_down = printed("SELECT id, state FROM system.alerts")

        assert "system___platform_insight_alert_instances" not in metadata_query
        assert "system___platform_insight_alert_instances" in firing_query
        assert pushed_down == [(str(insight_alert),)]

    def test_alert_investigations_join_to_alerts_and_hide_those_of_denied_insights(self):
        insight = Insight.objects.create(team=self.team, name="watched")
        hidden = Insight.objects.create(team=self.team, name="denied")
        moved = AlertConfiguration.objects.create(
            team=self.team, insight=insight, name="moved alert", calculation_interval="daily", owner="platform"
        )
        source = {"owner": "platform", "source_kind": "insight", "check_interval_minutes": 60}
        copy = self._copy(moved.id, name="moved alert", source_config={"insight_id": insight.id}, **source)
        native = self._platform_alert(name="native alert", source_config={"insight_id": insight.id}, **source)
        denied = self._platform_alert(name="denied alert", source_config={"insight_id": hidden.id}, **source)
        notebook = Notebook.objects.create(team=self.team, title="investigation")

        def investigation(configuration_id: uuid.UUID, evaluation_key: str, **fields) -> str:
            return str(
                InsightAlertInvestigation.objects.for_team(self.team.pk)
                .create(
                    team=self.team,
                    configuration_id=configuration_id,
                    evaluation_key=evaluation_key,
                    kind=InsightAlertInvestigation.Kind.AGENT,
                    **fields,
                )
                .id
            )

        on_moved = investigation(
            copy, "slot:1", status="done", verdict="false_positive", summary="seasonal dip", notebook=notebook
        )
        on_native = investigation(native, "slot:2", status="pending")
        investigation(denied, "slot:3", status="done", verdict="true_positive", summary="denied insight's data")

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        AccessControl.objects.create(
            team=self.team,
            resource="insight",
            resource_id=str(hidden.id),
            access_level="none",
            organization_member=self.organization_membership,
        )

        rows = self._rows(
            """
            SELECT inv.id, a.name, inv.evaluation_key, inv.status, inv.verdict, inv.summary, inv.notebook_short_id
            FROM system.alert_investigations AS inv
            LEFT JOIN system.alerts AS a ON a.id = inv.alert_id
            """
        )

        assert rows == {
            on_moved: ("moved alert", "slot:1", "done", "false_positive", "seasonal dip", notebook.short_id),
            on_native: ("native alert", "slot:2", "pending", None, None, None),
        }

    def test_logs_alerts_shows_each_logs_alert_once_with_platform_settings_and_state(self):
        own = LogsAlertConfiguration.objects.create(team=self.team, name="row alert", threshold_count=10)
        moved = LogsAlertConfiguration.objects.create(
            team=self.team, name="stale row name", threshold_count=10, owner="platform"
        )
        source = {
            "source_kind": "logs",
            "source_config": {"filters": {"severityLevels": ["error"]}, "condition": {"threshold_count": 7}},
            "check_interval_minutes": 5,
        }
        copy = self._copy(moved.id, name="copy name", owner="platform", **source)
        with team_scope(self.team.pk):
            alerts_platform_testing.set_check_status(copy, "errored")
        self._copy(own.id, name="shadow copy", owner="source", **source)
        native = self._platform_alert(name="native alert", owner="platform", **source)

        rows = self._rows("SELECT id, name, threshold_count, state, enabled FROM system.logs_alerts")

        assert rows == {
            str(own.id): ("row alert", 10, "not_firing", 1),
            str(moved.id): ("copy name", 7, "errored", 1),
            str(native): ("native alert", 7, "not_firing", 1),
        }

    def test_alert_checks_shows_the_checks_of_readable_platform_insight_alerts_under_their_public_id(self):
        insight = Insight.objects.create(team=self.team, name="watched")
        source = {"source_kind": "insight", "source_config": {"insight_id": insight.id}}
        moved = AlertConfiguration.objects.create(team=self.team, insight=insight, name="moved", owner="platform")
        copy = self._copy(moved.id, check_interval_minutes=60, owner="platform", **source)
        native = self._platform_alert(check_interval_minutes=60, owner="platform", **source)
        own = AlertConfiguration.objects.create(team=self.team, insight=insight, name="own")
        shadow = self._copy(own.id, check_interval_minutes=60, owner="source", **source)
        logs = self._platform_alert(
            check_interval_minutes=5, owner="platform", source_kind="logs", source_config={"filters": {}}
        )
        hidden = Insight.objects.create(team=self.team, name="denied")
        denied = self._platform_alert(
            check_interval_minutes=60, owner="platform", source_kind="insight", source_config={"insight_id": hidden.id}
        )

        now = timezone.now()
        for fired, hours_ago in ((copy, 2), (shadow, 1), (logs, 1), (denied, 1)):
            alerts_platform_testing.record_check(
                fired,
                team_id=self.team.pk,
                at=now - timedelta(hours=hours_ago),
                previous_state="not_firing",
                state="firing",
                value=120.0,
            )
        alerts_platform_testing.record_check(
            native,
            team_id=self.team.pk,
            at=now - timedelta(hours=1),
            previous_state="firing",
            state="errored",
            error_message="query failed",
        )

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        AccessControl.objects.create(
            team=self.team,
            resource="insight",
            resource_id=str(hidden.id),
            access_level="none",
            organization_member=self.organization_membership,
        )

        checks = execute_hogql_query(
            """
            SELECT a.id, c.previous_state, c.state, c.value, c.error_message
            FROM system.alert_checks AS c
            INNER JOIN system.alerts AS a ON a.id = c.alert_id
            ORDER BY c.checked_at
            """,
            team=self.team,
            user=self.user,
        ).results
        recent = execute_hogql_query(
            "SELECT alert_id FROM system.alert_checks WHERE now() - INTERVAL 90 MINUTE < checked_at",
            team=self.team,
            user=self.user,
        ).results
        raw = execute_hogql_query(
            "SELECT DISTINCT toString(configuration_id) FROM system._platform_insight_alert_events",
            team=self.team,
            user=self.user,
        ).results

        assert checks == [
            (str(moved.id), "not_firing", "firing", 120.0, ""),
            (str(native), "firing", "errored", None, "query failed"),
        ]
        assert recent == [(str(native),)]
        assert {row[0] for row in raw} == {str(copy), str(native)}

    @parameterized.expand(
        [
            (
                "a range bound",
                "SELECT count() FROM system.alert_checks WHERE checked_at > now() - INTERVAL 1 DAY",
                True,
            ),
            (
                "a reversed bound beside another filter",
                "SELECT count() FROM system.alert_checks WHERE state = 'firing' AND now() - INTERVAL 1 DAY < checked_at",
                True,
            ),
            (
                "an aliased bound beside a join to the alerts",
                "SELECT count() FROM system.alert_checks AS c INNER JOIN system.alerts AS a ON a.id = c.alert_id"
                " WHERE c.checked_at >= now() - INTERVAL 1 DAY AND c.state = 'firing'",
                True,
            ),
            (
                "a bound inside an OR",
                "SELECT count() FROM system.alert_checks WHERE checked_at > now() - INTERVAL 1 DAY OR state = 'firing'",
                False,
            ),
            (
                "a bound on one side of a self-join",
                "SELECT count() FROM system.alert_checks AS a INNER JOIN system.alert_checks AS b ON a.alert_id = b.alert_id"
                " WHERE a.checked_at > now() - INTERVAL 1 DAY",
                False,
            ),
        ]
    )
    def test_alert_checks_bounds_the_history_read_only_by_a_bound_every_row_must_meet(
        self, _name: str, sql: str, bounded: bool
    ):
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=Database.create_for(team=self.team, user=self.user),
        )
        printed, _ = prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

        history_reads = [read.split("LIMIT 1", 1)[0] for read in printed.split("FROM platform_alert_events WHERE")[1:]]
        assert history_reads
        assert all(("platform_alert_events.occurred_at" in read) is bounded for read in history_reads)


class TestSystemAnomalyScoresTable(ClickhouseTestMixin, NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def _score(
        self,
        insight_id: int,
        bucket_start: datetime,
        *,
        event: str = "$anomaly_score",
        source: str = "insight",
        interval: str = "day",
        detector_version: str = "v1",
        scored_at: datetime | None = None,
        score: float | None = 0.5,
        flag: int | None = 0,
    ) -> None:
        _create_event(
            team=self.team,
            event=event,
            distinct_id="$posthog_anomaly_scorer",
            timestamp=bucket_start,
            properties={
                "$anomaly_source": source,
                "$anomaly_insight_id": insight_id,
                "$anomaly_series_key": "series",
                "$anomaly_interval": interval,
                "$anomaly_bucket_start": bucket_start.isoformat(),
                "$anomaly_value": 10.0,
                "$anomaly_score": score,
                "$anomaly_flag": flag,
                "$anomaly_detector_version": detector_version,
                "$anomaly_scored_at": (scored_at or bucket_start + timedelta(hours=1)).isoformat(),
            },
        )

    def test_anomaly_scores_keep_the_newest_score_of_each_bucket_of_live_readable_insights(self):
        watched = Insight.objects.create(team=self.team, name="watched")
        hidden = Insight.objects.create(team=self.team, name="denied")
        deleted = Insight.objects.create(team=self.team, name="deleted", deleted=True)
        day = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        warm_up = day - timedelta(days=1)

        self._score(watched.id, warm_up, score=None, flag=None)
        self._score(watched.id, day, detector_version="v1", scored_at=day + timedelta(hours=1), score=1.0, flag=0)
        self._score(watched.id, day, detector_version="v2", scored_at=day + timedelta(hours=2), score=4.0, flag=1)
        self._score(watched.id, day, event="$anomaly_score_shadow", scored_at=day + timedelta(hours=3))
        self._score(watched.id, day, source="metric", scored_at=day + timedelta(hours=3))
        self._score(watched.id, day, interval="second", scored_at=day + timedelta(hours=3))
        past_lookback = day - timedelta(days=400)
        self._score(watched.id, past_lookback)
        for insight_id in (hidden.id, deleted.id, hidden.id + deleted.id + watched.id):
            self._score(insight_id, day)

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        AccessControl.objects.create(
            team=self.team,
            resource="insight",
            resource_id=str(hidden.id),
            access_level="none",
            organization_member=self.organization_membership,
        )

        columns = "SELECT insight_id, bucket_start, score, flag, detector_version FROM system.anomaly_scores"
        rows = execute_hogql_query(f"{columns} ORDER BY bucket_start", team=self.team, user=self.user).results
        bounded_sql = f"{columns} WHERE bucket_start >= toDateTime('{day.strftime('%Y-%m-%d %H:%M:%S')}')"
        bounded = execute_hogql_query(bounded_sql, team=self.team, user=self.user).results
        older = execute_hogql_query(
            f"{columns} WHERE bucket_start < toDateTime('{warm_up.strftime('%Y-%m-%d %H:%M:%S')}')"
            f" AND bucket_start > toDateTime('{(past_lookback - timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')}')",
            team=self.team,
            user=self.user,
        ).results
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=Database.create_for(team=self.team, user=self.user),
        )
        printed, _ = prepare_and_print_ast(parse_select(bounded_sql), context, dialect="clickhouse")

        assert rows == [
            (watched.id, warm_up, None, None, "v1"),
            (watched.id, day, 4.0, 1, "v2"),
        ]
        assert bounded == [(watched.id, day, 4.0, 1, "v2")]
        assert older == [(watched.id, past_lookback, 0.5, 0, "v1")]
        assert "greaterOrEquals(events.timestamp, toDateTime64(minus(" in printed


class TestDataWarehouseSourcesLiveQueryability(BaseTest):
    """`is_live_queryable` is how an agent finds the sources it can pass as a query's connection id."""

    def test_covers_every_source_type_with_a_direct_engine(self):
        # An engine added to the registry without reaching this column would hide those connections from
        # discovery, leaving their tables reachable only by a connection id the caller already knew.
        db = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)

        query, _ = prepare_and_print_ast(
            parse_select("SELECT is_live_queryable FROM system.data_warehouse_sources"), context, dialect="clickhouse"
        )

        # The literals are parameterized, so the source types land in the query's values, not its text.
        values = set(context.values.values())
        assert {str(source_type) for source_type in DIRECT_ENGINE_BY_SOURCE_TYPE}.issubset(values)
        assert "direct" in values
        assert "system__data_warehouse_sources.direct_query_enabled" in query


class TestSystemTablesSandboxEnvironmentPrivacy(BaseTest):
    """Verify the sandbox_environments system table excludes private and internal environments,
    mirroring the REST API's per-creator visibility filter and internal-use exclusion."""

    def test_generated_sql_includes_private_predicate(self):
        db = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)
        query, _ = prepare_and_print_ast(
            parse_select("SELECT id FROM system.sandbox_environments"), context, dialect="clickhouse"
        )
        assert "system__sandbox_environments.private" in query
        assert "system__sandbox_environments.internal" in query
        assert f"equals(system__sandbox_environments.team_id, {self.team.pk})" in query


class TestSystemTablesSandboxEnvironmentPrivacyIsolation(NonAtomicBaseTest):
    """End-to-end check that private and internal sandbox environments are never returned via HogQL,
    even within the creator's own team."""

    CLASS_DATA_LEVEL_SETUP = False

    def test_private_environments_excluded(self):
        public_env = SandboxEnvironment.objects.create(team=self.team, name="public_env", private=False)
        private_env = SandboxEnvironment.objects.create(team=self.team, name="private_env", private=True)

        response = execute_hogql_query("SELECT id FROM system.sandbox_environments", team=self.team, user=self.user)
        ids = {str(row[0]) for row in response.results}

        assert str(public_env.pk) in ids
        assert str(private_env.pk) not in ids

    def test_internal_environments_excluded(self):
        regular_env = SandboxEnvironment.objects.create(
            team=self.team, name="regular_env", private=False, internal=False
        )
        internal_env = SandboxEnvironment.objects.create(
            team=self.team, name="internal_env", private=False, internal=True
        )

        response = execute_hogql_query("SELECT id FROM system.sandbox_environments", team=self.team, user=self.user)
        ids = {str(row[0]) for row in response.results}

        assert str(regular_env.pk) in ids
        assert str(internal_env.pk) not in ids


class TestSystemTablesCanvasDeletedExclusion(BaseTest):
    """Verify the canvases system table excludes soft-deleted canvases,
    mirroring the REST API's default filter."""

    def test_generated_sql_includes_deleted_predicate(self):
        db = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)
        query, _ = prepare_and_print_ast(parse_select("SELECT id FROM system.canvases"), context, dialect="clickhouse")
        assert "system__canvases.deleted" in query
        assert "system___task_public_channels" in query
        assert f"equals(system__canvases.team_id, {self.team.pk})" in query


class TestSystemTablesJoinOnHiddenBackedFields(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def test_joined_tables_filtered_on_deleted_are_not_ambiguous(self):
        tile = _create_dashboard_tile(self.team, "join")

        response = execute_hogql_query(
            "SELECT i.id, d.id FROM system.insights i "
            "JOIN system.dashboard_tiles dt ON dt.insight_id = i.id "
            "JOIN system.dashboards d ON d.id = dt.dashboard_id "
            "WHERE i.deleted = 0 AND dt.deleted = 0 AND d.deleted = 0",
            team=self.team,
            user=self.user,
        )

        assert [(str(row[0]), str(row[1])) for row in response.results] == [
            (str(tile.insight_id), str(tile.dashboard_id))
        ]


class TestSystemTablesCanvasDeletedExclusionIsolation(NonAtomicBaseTest):
    """End-to-end check that soft-deleted canvases are never returned via HogQL."""

    CLASS_DATA_LEVEL_SETUP = False

    def test_deleted_canvases_excluded(self):
        with team_scope(self.team.pk):
            channel = Channel.objects.create(team=self.team, name="canvas-exclusion-channel")
        live_canvas_id = canvas_testing.create_canvas(team_id=self.team.pk, channel_id=channel.id, name="live")
        deleted_canvas_id = canvas_testing.create_canvas(
            team_id=self.team.pk, channel_id=channel.id, name="deleted", deleted=True
        )

        response = execute_hogql_query("SELECT id FROM system.canvases", team=self.team, user=self.user)
        ids = {str(row[0]) for row in response.results}

        assert str(live_canvas_id) in ids
        assert str(deleted_canvas_id) not in ids


class TestSystemTablesReplayScannersInlineExclusion(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def test_inline_scanners_excluded(self):
        configured = _create_replay_scanner(self.team, "configured")
        inline = replay_vision_testing.create_scanner(team=self.team, name="inline", inline_key="inline-key")

        response = execute_hogql_query("SELECT id FROM system.replay_scanners", team=self.team, user=self.user)
        ids = {str(row[0]) for row in response.results}

        assert str(configured) in ids
        assert str(inline) not in ids


class TestSystemTablesReplayScannersSweepState(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self):
        super().setUp()
        self.child_team = Team.objects.create(
            organization=self.organization, project=self.team.project, parent_team=self.team
        )
        other_org = Organization.objects.create(name="other_org")
        other_project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=other_org)
        self.other_team = Team.objects.create(id=other_project.id, project=other_project, organization=other_org)

    def _scanner_with_sweep_state(
        self, team: Team, label: str, estimate: int, swept_at: datetime, created_by_id: int | None = None
    ) -> uuid.UUID:
        # Written past the scanner row, so a column read from the scanner table would not return these values.
        return replay_vision_testing.create_scanner(
            team=team,
            name=f"replay_scanner_{label}",
            created_by_id=created_by_id,
            estimated_monthly_observations=estimate,
            last_swept_at=swept_at,
        )

    @parameterized.expand(
        [
            (
                "named",
                "SELECT id, estimated_monthly_observations, last_swept_at FROM system.replay_scanners",
                (0, 1, 2),
            ),
            ("star", "SELECT * FROM system.replay_scanners", (0, 12, 13)),
        ]
    )
    def test_sweep_columns_read_the_sweep_state_row_of_the_queried_team(self, _name, query, positions):
        main = self._scanner_with_sweep_state(self.team, "main", 11, datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))
        child = self._scanner_with_sweep_state(self.child_team, "child", 22, datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC))
        self._scanner_with_sweep_state(self.other_team, "other", 33, datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC))
        assert replay_vision_testing.sweep_state_stored_under_team(child, team_id=self.team.pk)

        def rows(team: Team) -> list[tuple]:
            response = execute_hogql_query(query, team=team, user=self.user)
            return [tuple(row[position] for position in positions) for row in response.results]

        assert rows(self.team) == [(main, 11, datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))]
        assert rows(self.child_team) == [(child, 22, datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC))]

    @parameterized.expand([("denied", False), ("denied_but_created_by_the_user", True)])
    def test_a_denied_scanner_shows_its_sweep_columns_only_to_its_creator(self, _name, created_by_user):
        # The sweep-state table checks access through its scanner, so its answer must match the scanner table's.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        swept_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        scanner = self._scanner_with_sweep_state(
            self.team, "denied", 11, swept_at, created_by_id=self.user.pk if created_by_user else None
        )
        AccessControl.objects.create(
            team=self.team, resource="replay_scanner", resource_id=str(scanner), access_level="none"
        )

        joined = execute_hogql_query(
            "SELECT id, estimated_monthly_observations, last_swept_at FROM system.replay_scanners",
            team=self.team,
            user=self.user,
        )
        direct = execute_hogql_query(
            "SELECT scanner_id, estimated_monthly_observations FROM system._replay_scanner_sweep_states",
            team=self.team,
            user=self.user,
        )

        assert joined.results == ([(scanner, 11, swept_at)] if created_by_user else [])
        assert direct.results == ([(scanner, 11)] if created_by_user else [])

    @parameterized.expand([("main_environment", False), ("child_environment", True)])
    def test_the_sweep_state_read_is_bounded_to_the_project_in_postgres(self, _name, from_child):
        # The scanner predicate runs in ClickHouse, so an unbounded read would fetch every project's rows first.
        team = self.child_team if from_child else self.team

        response = execute_hogql_query("SELECT last_swept_at FROM system.replay_scanners", team=team, user=self.user)

        assert response.clickhouse is not None
        read = re.search(
            r"WHERE team_id = (\d+)\) AS system___replay_scanner_sweep_states",
            response.clickhouse,
        )
        assert read is not None, response.clickhouse
        assert int(read.group(1)) == self.team.pk

    def test_sweep_state_table_returns_only_the_queried_team_rows(self):
        main = self._scanner_with_sweep_state(self.team, "main", 11, datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))
        self._scanner_with_sweep_state(self.child_team, "child", 22, datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC))
        self._scanner_with_sweep_state(self.other_team, "other", 33, datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC))

        response = execute_hogql_query(
            "SELECT scanner_id, estimated_monthly_observations FROM system._replay_scanner_sweep_states",
            team=self.team,
            user=self.user,
        )

        assert response.results == [(main, 11)]


class TestSystemTablesActivityLogsCanvasIdCoercion(NonAtomicBaseTest):
    """The Canvas visibility rule compares `item_id` against canvas ids, which are UUIDs."""

    CLASS_DATA_LEVEL_SETUP = False

    def test_numeric_item_id_readable_while_canvases_exist(self):
        # One canvas is enough to make the rule's id set non-empty and UUID-typed. `item_id` is a
        # String holding whatever object the row is about, and most of those ids are numeric, so
        # ClickHouse coerced every row's item_id to UUID and the whole table failed to read.
        with team_scope(self.team.pk):
            channel = Channel.objects.create(team=self.team, name="activity-log-canvas-channel")
        canvas_testing.create_canvas(team_id=self.team.pk, channel_id=channel.id, name="live")
        ActivityLog.objects.create(
            team_id=self.team.pk,
            organization_id=self.organization.id,
            activity="created",
            scope="Insight",
            item_id="11510926",
            detail={},
        )

        response = execute_hogql_query(
            "SELECT item_id FROM system.activity_logs WHERE item_id = '11510926'",
            team=self.team,
            user=self.user,
        )

        assert [row[0] for row in response.results] == ["11510926"]


class TestSystemTablesTaskInternalExclusion(BaseTest):
    """Verify the tasks system table excludes internal tasks (signals pipeline, etc.)
    mirroring the REST API's default filter."""

    def test_generated_sql_includes_internal_predicate(self):
        db = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)
        query, _ = prepare_and_print_ast(parse_select("SELECT id FROM system.tasks"), context, dialect="clickhouse")
        assert "system__tasks.internal" in query
        assert "system___task_public_channels" in query
        assert f"equals(system__tasks.team_id, {self.team.pk})" in query


class TestSystemTablesTaskInternalExclusionIsolation(NonAtomicBaseTest):
    """End-to-end check that internal tasks are never returned via HogQL."""

    CLASS_DATA_LEVEL_SETUP = False

    def test_internal_tasks_excluded(self):
        channel = _create_public_task_channel(self.team, "internal-exclusion")

        regular_task = Task.objects.create(
            team=self.team,
            channel=channel,
            title="regular",
            description="x",
            origin_product=Task.OriginProduct.USER_CREATED,
            internal=False,
        )
        internal_task = Task.objects.create(
            team=self.team,
            channel=channel,
            title="internal",
            description="x",
            origin_product=Task.OriginProduct.USER_CREATED,
            internal=True,
        )

        response = execute_hogql_query("SELECT id FROM system.tasks", team=self.team, user=self.user)
        ids = {str(row[0]) for row in response.results}

        assert str(regular_task.pk) in ids
        assert str(internal_task.pk) not in ids


class TestSystemTablesSlackTaskVisibility(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    @parameterized.expand(
        [
            ("public_channel", ["public_channel"], True),
            ("two_public_channels", ["public_channel", "public_channel"], True),
            ("no_thread", [], False),
            ("private_channel", ["private_channel"], False),
            ("direct_message", ["im"], False),
            ("group_direct_message", ["mpim"], False),
            ("unknown", ["unknown"], False),
            ("unclassified", [None], False),
            ("public_and_private", ["public_channel", "private_channel"], False),
        ]
    )
    def test_slack_task_visible_only_when_every_thread_is_public(
        self, _name: str, conversation_types: list[str | None], expected_visible: bool
    ) -> None:
        with team_scope(self.team.pk):
            personal_space = Channel.objects.create(
                team=self.team, name="personal", channel_type=Channel.ChannelType.PRIVATE
            )
        task = Task.objects.create(
            team=self.team,
            channel=personal_space,
            title="slack",
            description="x",
            origin_product=Task.OriginProduct.SLACK,
        )
        for index, conversation_type in enumerate(conversation_types):
            _create_slack_thread_mapping(self.team, f"{_name}_{index}", task=task, conversation_type=conversation_type)
        if not conversation_types:
            TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        for table, column in [("tasks", "id"), ("task_runs", "task_id")]:
            response = execute_hogql_query(f"SELECT {column} FROM system.{table}", team=self.team, user=self.user)
            assert (str(task.pk) in {str(row[0]) for row in response.results}) is expected_visible, table

    def test_private_thread_mappings_are_not_readable(self) -> None:
        public = _create_slack_thread_mapping(self.team, "public").task
        _create_slack_thread_mapping(self.team, "dm", conversation_type="im")

        response = execute_hogql_query("SELECT id FROM system._task_public_slack_tasks", team=self.team, user=self.user)

        assert [str(row[0]) for row in response.results] == [str(public.pk)]

    def test_public_thread_does_not_expose_non_slack_task(self) -> None:
        task = Task.objects.create(
            team=self.team, title="user", description="x", origin_product=Task.OriginProduct.USER_CREATED
        )
        _create_slack_thread_mapping(self.team, "user_task", task=task)

        response = execute_hogql_query("SELECT id FROM system.tasks", team=self.team, user=self.user)

        assert str(task.pk) not in {str(row[0]) for row in response.results}


class TestSystemTablesTaskSummaries(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    @parameterized.expand(
        [
            ("own_values", {"task_summary": " Asked about churn. ", "task_tags": ["churn", "retention"]}, False),
            (
                "blank_summary_falls_back",
                {"task_summary": "  ", "prior_run_summary": "Earlier answer", "prior_run_tags": ["inherited"]},
                False,
            ),
            ("explicit_empty_tags_win", {"task_tags": [], "prior_run_tags": ["inherited"]}, False),
            ("non_string_values_skipped", {"task_summary": 42, "task_tags": ["kept", 7, None]}, False),
            ("empty_state", {}, False),
            (
                "analytics_query_context",
                {"task_summary": "Private", "task_tags": ["x"], "analytics_query_context": {}},
                True,
            ),
        ]
    )
    def test_run_summary_and_tags_match_the_model(self, _name: str, state: dict, hidden: bool) -> None:
        channel = _create_public_task_channel(self.team, _name)
        task = Task.objects.create(
            team=self.team, channel=channel, title="t", description="x", origin_product=Task.OriginProduct.USER_CREATED
        )
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={**state, "sandbox_connect_token": "fake-token"},
        )

        response = execute_hogql_query(
            "SELECT r.task_summary, r.task_tags, t.task_summary, t.task_tags "
            "FROM system.task_runs AS r JOIN system.tasks AS t ON t.id = r.task_id",
            team=self.team,
            user=self.user,
        )

        expected = (None, []) if hidden else (run.task_summary, run.task_tags)
        assert [tuple(row) for row in response.results] == [(*expected, *expected)]

    def test_workflow_run_summary_is_hidden(self) -> None:
        channel = _create_public_task_channel(self.team, "workflow")
        task = Task.objects.create(
            team=self.team, channel=channel, title="t", description="x", origin_product=Task.OriginProduct.WORKFLOW
        )
        TaskRun.objects.create(
            task=task, team=self.team, state={"task_summary": "Trigger context", "task_tags": ["private"]}
        )

        response = execute_hogql_query(
            "SELECT task_summary, task_tags FROM system.task_runs", team=self.team, user=self.user
        )

        assert [tuple(row) for row in response.results] == [(None, [])]

    def test_task_shows_its_latest_run(self) -> None:
        channel = _create_public_task_channel(self.team, "latest")
        task = Task.objects.create(
            team=self.team, channel=channel, title="t", description="x", origin_product=Task.OriginProduct.USER_CREATED
        )
        no_runs = Task.objects.create(
            team=self.team, channel=channel, title="u", description="x", origin_product=Task.OriginProduct.USER_CREATED
        )
        older = TaskRun.objects.create(task=task, team=self.team, state={"task_summary": "Old", "task_tags": ["old"]})
        newer = TaskRun.objects.create(task=task, team=self.team, state={})
        TaskRun.objects.filter(pk=older.pk).update(created_at=datetime(2026, 1, 1, tzinfo=UTC))
        TaskRun.objects.filter(pk=newer.pk).update(created_at=datetime(2026, 1, 2, tzinfo=UTC))

        response = execute_hogql_query(
            "SELECT id, task_summary, task_tags FROM system.tasks", team=self.team, user=self.user
        )

        assert {str(row[0]): (row[1], row[2]) for row in response.results} == {
            str(task.pk): (None, []),
            str(no_runs.pk): (None, []),
        }

    @parameterized.expand(
        [
            ("runs", "SELECT id FROM system.task_runs"),
            ("latest_run_of_tasks", "SELECT task_summary FROM system.tasks"),
        ]
    )
    def test_team_guard_stays_next_to_the_task_runs_postgres_read(self, _name: str, query: str) -> None:
        db = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)

        printed, _ = prepare_and_print_ast(parse_select(query), context, dialect="clickhouse")

        assert f"WHERE team_id = {self.team.pk}) AS system__task_runs" in printed


class TestSystemTablesFileSystemWorkflowExclusion(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def test_workflow_files_are_not_listed(self):
        from posthog.models.file_system.constants import UNFILED_FILE_SYSTEM_TYPES
        from posthog.models.file_system.file_system import FileSystem

        FileSystem.objects.create(team=self.team, path="Reports/Weekly", type="insight", ref="weekly")
        for file_type in UNFILED_FILE_SYSTEM_TYPES:
            FileSystem.objects.create(team=self.team, path=f"Campaigns/{file_type}", type=file_type, ref=file_type)

        response = execute_hogql_query("SELECT type FROM system.file_system", team=self.team, user=self.user)

        assert {row[0] for row in response.results} == {"insight"}

    def test_team_guard_stays_next_to_the_postgres_read(self):
        db = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)

        query, _ = prepare_and_print_ast(
            parse_select("SELECT id FROM system.file_system"), context, dialect="clickhouse"
        )

        assert f"WHERE team_id = {self.team.pk}) AS system__file_system" in query


class TestSystemTablesInboxAccess(BaseTest):
    @parameterized.expand([("signal_usage:read", True), ("signal_scout:read", False)])
    def test_spend_tables_require_usage_scope(self, scope: str, expected_visible: bool) -> None:
        psak = ProjectSecretAPIKey.objects.create(
            team=self.team, label="spend-tables", secure_value="sha256$" + "e" * 64, scopes=[scope]
        )
        _, denied = _compute_system_table_access_decision(self.team, ProjectSecretAPIKeyUser(psak))
        assert ("signal_spend" not in denied) is expected_visible
        assert ("_signal_spend_scout_runs" not in denied) is expected_visible

    @parameterized.expand([("signal_scout:read", False), ("insight:read", True)])
    def test_scout_scratchpad_needs_the_scout_runs_scope(self, scope: str, expected_denied: bool) -> None:
        psak = ProjectSecretAPIKey.objects.create(
            team=self.team, label="scout-tables", secure_value="sha256$" + "e" * 64, scopes=[scope]
        )
        _, denied = _compute_system_table_access_decision(self.team, ProjectSecretAPIKeyUser(psak))
        assert ("scout_runs" in denied) is expected_denied
        assert ("scout_scratchpad" in denied) is expected_denied

    @parameterized.expand(
        [
            ("inbox_read", ["inbox:read"], True),
            ("legacy_task_read", ["task:read"], True),
            ("unrelated", ["insight:read"], False),
        ]
    )
    def test_project_secret_api_key_inbox_system_table_visibility(
        self, _name: str, scopes: list[str], expected_visible: bool
    ) -> None:
        psak = ProjectSecretAPIKey.objects.create(
            team=self.team, label="inbox-tables", secure_value="sha256$" + "e" * 64, scopes=scopes
        )

        _, denied = _compute_system_table_access_decision(self.team, ProjectSecretAPIKeyUser(psak))

        assert ("inbox_reports" not in denied) is expected_visible
        assert ("tasks" not in denied) is (scopes == ["task:read"])

    @parameterized.expand([("default_access", None, False), ("task_access_none", "none", True)])
    def test_member_reads_inbox_system_tables_like_task_tables(
        self, _name: str, task_access_level: str | None, expected_denied: bool
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        if task_access_level is not None:
            AccessControl.objects.create(team=self.team, resource="task", access_level=task_access_level)

        denied = system_table_denials(self.team, self.user)

        assert ("tasks" in denied) is expected_denied
        assert ("inbox_reports" in denied) is expected_denied


class TestSystemTablesInboxDeletedExclusionIsolation(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    @parameterized.expand(
        [
            ("inbox_report_actions", _create_inbox_report_action),
            ("inbox_report_artefacts", _create_inbox_report_artefact),
            ("inbox_report_assignments", _create_inbox_report_assignment),
            ("inbox_report_checks", _create_inbox_report_check),
            ("inbox_report_tasks", _create_inbox_report_task),
        ]
    )
    def test_deleted_reports_and_their_children_excluded(self, table_name, factory):
        live_child = factory(self.team, "live")
        deleted_child = factory(self.team, "deleted")
        SignalReport.objects.filter(id=deleted_child.report_id).update(status=SignalReport.Status.DELETED)

        reports = execute_hogql_query("SELECT id FROM system.inbox_reports", team=self.team, user=self.user)
        children = execute_hogql_query(f"SELECT id FROM system.{table_name}", team=self.team, user=self.user)

        assert {str(row[0]) for row in reports.results} == {str(live_child.report_id)}
        assert {str(row[0]) for row in children.results} == {str(live_child.pk)}

    def test_hidden_artefacts_and_their_pull_requests_excluded(self):
        visible = _create_inbox_report_pull_request(self.team, "visible")
        deleted = _create_inbox_report_pull_request(self.team, "deleted")
        ranking = _create_inbox_report_pull_request(self.team, "ranking")
        SignalReport.objects.filter(artefacts__pull_request=deleted).update(status=SignalReport.Status.DELETED)
        SignalReportArtefact.objects.filter(pull_request=ranking).update(type="ranking_score")

        artefacts = execute_hogql_query(
            "SELECT a.pull_request_id FROM system.inbox_reports r "
            "JOIN system.inbox_report_artefacts a ON a.report_id = r.id",
            team=self.team,
            user=self.user,
        )
        pull_requests = execute_hogql_query(
            "SELECT id FROM system.inbox_report_pull_requests", team=self.team, user=self.user
        )

        assert {str(row[0]) for row in artefacts.results} == {str(visible.pk)}
        assert {str(row[0]) for row in pull_requests.results} == {str(visible.pk)}


class TestSystemTablesScoutTrialExclusionIsolation(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def test_private_trial_runs_and_their_emissions_excluded(self):
        visible = _create_scout_run_emission(self.team, "visible")
        trial = _create_scout_run_emission(self.team, "trial")
        SignalScoutRun.objects.for_team(self.team.pk).filter(id=trial.scout_run_id).update(
            metadata={"scout_trial": {"version": 1}}
        )
        for emission in (visible, trial):
            run = SignalScoutRun.objects.for_team(self.team.pk).get(id=emission.scout_run_id)
            SignalSpend.objects.for_team(self.team.pk).create(
                team=self.team,
                kind=SignalSpend.Kind.SCOUT_RUN,
                scout_run=run,
                task_run_id=run.task_run_id,
                spend="12.3456",
                finalized_at=timezone.now(),
            )
            SignalScoutRun.objects.for_team(self.team.pk).filter(id=run.id).update(total_spend="12.3456")
        runs = execute_hogql_query("SELECT id FROM system.scout_runs", team=self.team, user=self.user)
        emissions = execute_hogql_query(
            "SELECT id, run_id FROM system.scout_run_emissions", team=self.team, user=self.user
        )
        spend = execute_hogql_query(
            "SELECT scout_run_id, credits FROM system.signal_spend", team=self.team, user=self.user
        )
        run_spend = execute_hogql_query(
            "SELECT id, spend_credits FROM system.scout_runs", team=self.team, user=self.user
        )

        assert {str(row[0]) for row in runs.results} == {str(visible.scout_run_id)}
        assert {(str(row[0]), str(row[1])) for row in emissions.results} == {
            (str(visible.pk), str(visible.scout_run_id))
        }
        assert [(str(row[0]), str(row[1])) for row in spend.results] == [(str(visible.scout_run_id), "12.3456")]
        assert [(str(row[0]), str(row[1])) for row in run_spend.results] == [(str(visible.scout_run_id), "12.3456")]


class TestSystemTablesScoutScratchpad(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def test_scratchpad_joins_runs_by_creator_and_keeps_expired_entries(self):
        run = _create_scout_run(self.team, "creator")
        SignalScratchpad.objects.for_team(self.team.pk).create(
            team=self.team, key="memory:live", content="live", created_by_run=run
        )
        SignalScratchpad.objects.for_team(self.team.pk).create(
            team=self.team,
            key="memory:expired",
            content="expired",
            created_by_run=run,
            expires_at=timezone.now() - timedelta(days=1),
        )
        SignalScratchpad.objects.for_team(self.team.pk).create(
            team=self.team, key="memory:pipeline", content="pipeline", created_by_identity="pipeline:report-research"
        )

        by_scout = execute_hogql_query(
            "SELECT r.skill_name, count() FROM system.scout_scratchpad s "
            "JOIN system.scout_runs r ON s.created_by_run_id = r.id GROUP BY r.skill_name",
            team=self.team,
            user=self.user,
        )
        live = execute_hogql_query(
            "SELECT key FROM system.scout_scratchpad WHERE expires_at IS NULL OR expires_at > now() ORDER BY key",
            team=self.team,
            user=self.user,
        )

        assert by_scout.results == [("scout-creator", 2)]
        assert live.results == [("memory:live",), ("memory:pipeline",)]


class TestSystemTablesTaskSpaceVisibilityIsolation(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def test_private_and_unfiled_task_resources_are_excluded(self):
        with team_scope(self.team.pk):
            public_channel = Channel.objects.create(team=self.team, name="public-space")
            private_channel = Channel.objects.create(
                team=self.team,
                name=Channel.PERSONAL_CHANNEL_NAME,
                channel_type=Channel.ChannelType.PERSONAL,
                created_by=self.user,
            )
            deleted_channel = Channel.objects.create(team=self.team, name="deleted-space", deleted=True)
        public_canvas_id = canvas_testing.create_canvas(
            team_id=self.team.pk, channel_id=public_channel.id, name="public"
        )
        canvas_testing.create_canvas(team_id=self.team.pk, channel_id=private_channel.id, name="private")
        canvas_testing.create_canvas(team_id=self.team.pk, channel_id=deleted_channel.id, name="deleted")

        public_task = Task.objects.create(
            team=self.team,
            channel=public_channel,
            created_by=self.user,
            title="public",
            description="x",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        private_task = Task.objects.create(
            team=self.team,
            channel=private_channel,
            created_by=self.user,
            title="private",
            description="x",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )
        unfiled_task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="unfiled",
            description="x",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        deleted_channel_task = Task.objects.create(
            team=self.team,
            channel=deleted_channel,
            created_by=self.user,
            title="deleted space",
            description="x",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        public_run = TaskRun.objects.create(task=public_task, team=self.team)
        TaskRun.objects.create(task=private_task, team=self.team)
        TaskRun.objects.create(task=unfiled_task, team=self.team)
        TaskRun.objects.create(task=deleted_channel_task, team=self.team)
        for task in (public_task, private_task, unfiled_task, deleted_channel_task):
            tasks_testing.create_task_artifact(
                team_id=self.team.pk,
                task_id=task.pk,
                task_run_id=TaskRun.objects.get(team=self.team, task=task).pk,
                name=task.title,
            )

        task_response = execute_hogql_query("SELECT id FROM system.tasks", team=self.team, user=self.user)
        run_response = execute_hogql_query("SELECT id FROM system.task_runs", team=self.team, user=self.user)
        canvas_response = execute_hogql_query("SELECT id FROM system.canvases", team=self.team, user=self.user)
        artifact_response = execute_hogql_query(
            "SELECT task_id FROM system.task_artifacts", team=self.team, user=self.user
        )

        assert {str(row[0]) for row in task_response.results} == {str(public_task.id)}
        assert {str(row[0]) for row in run_response.results} == {str(public_run.id)}
        assert {str(row[0]) for row in canvas_response.results} == {str(public_canvas_id)}
        assert {str(row[0]) for row in artifact_response.results} == {str(public_task.id)}


class TestSystemTablesNotebookMarkdown(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def test_markdown_column_extracts_only_markdown_notebook_source(self):
        markdown_source = "# Title\n\nSome notebook markdown."
        Notebook.objects.create(
            team=self.team,
            short_id="mdnote",
            content={
                "type": "doc",
                "content": [
                    {
                        "type": "ph-markdown-notebook",
                        "attrs": {"nodeId": "markdown-notebook-v2", "markdown": markdown_source},
                    }
                ],
            },
            text_content=markdown_source,
        )
        Notebook.objects.create(
            team=self.team,
            short_id="legacy",
            content={
                "type": "doc",
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "Legacy content"}]},
                ],
            },
            text_content="Legacy content",
        )
        Notebook.objects.create(team=self.team, short_id="empty", content=None, text_content=None)

        response = execute_hogql_query(
            "SELECT short_id, markdown FROM system.notebooks WHERE short_id IN ('mdnote', 'legacy', 'empty')",
            team=self.team,
            user=self.user,
        )
        rows = {row[0]: row[1] for row in response.results}

        assert rows == {"mdnote": markdown_source, "legacy": None, "empty": None}


class TestSystemEndpointCurrentVersion(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    @parameterized.expand([(1,), (2,), (99,), (1, True, True), (1, True, False)])
    def test_current_version_fields(self, current_version, access_denied=False, reader_is_creator=True):
        endpoint = _create_endpoint(self.team, "current")
        if access_denied:
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
            endpoint.created_by = self.user if reader_is_creator else User.objects.create(email="creator@example.com")
            endpoint.save(update_fields=["created_by"])
            AccessControl.objects.create(
                team=self.team,
                resource="endpoint",
                resource_id=str(endpoint.id),
                access_level="none",
                organization_member=self.organization_membership,
            )
        endpoint.current_version = current_version
        endpoint.save(update_fields=["current_version"])
        for version in (1, 2):
            EndpointVersion.objects.create(
                endpoint=endpoint,
                team=self.team,
                version=version,
                description=f"Version {version}",
                query={"kind": "HogQLQuery", "query": f"SELECT {version}"},
                cache_ttl_seconds=version * 60,
                columns=[{"name": "result", "type": "integer"}],
                created_by=self.user,
            )
        _create_endpoint_version(self.team, "other")

        response = execute_hogql_query(
            """
            SELECT name, current_version, description, query.query, data_freshness_seconds,
                   columns, version.version, version.description
            FROM system.data_modeling_endpoints
            WHERE name = 'ep_current'
            """,
            team=self.team,
            user=self.user,
        )

        if access_denied and not reader_is_creator:
            assert response.results == []
            return
        assert len(response.results) == 1
        row = response.results[0]
        assert row[:2] == ("ep_current", current_version)
        if current_version == 99:
            assert row[2] == ""
        else:
            assert row[2:5] == (f"Version {current_version}", f"SELECT {current_version}", current_version * 60)
            assert json.loads(row[5]) == [{"name": "result", "type": "integer"}]
            assert row[6:] == (current_version, f"Version {current_version}")


class TestSystemTicketTagsLazyJoin(NonAtomicBaseTest):
    """Verify the `support_tickets.tags` lazy join returns per-ticket tag names and stays team-isolated."""

    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self):
        super().setUp()
        other_org = Organization.objects.create(name="other_org")
        other_project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=other_org)
        self.other_team = Team.objects.create(id=other_project.id, project=other_project, organization=other_org)

    def test_organization_id_is_queryable(self):
        ticket = _create_support_ticket(self.team, "organization")

        response = execute_hogql_query(
            f"SELECT organization_id FROM system.support_tickets WHERE id = '{ticket.id}'",
            team=self.team,
            user=self.user,
        )

        assert response.results == [("organization_organization",)]

    @time_machine.travel("2026-01-15T12:00:00Z", tick=False)
    def test_deleted_ticket_is_excluded(self):
        live = _create_support_ticket(self.team, "live")
        deleted = _create_support_ticket(self.team, "deleted")
        Ticket.all_objects.filter(id=deleted.id).update(deleted_at=timezone.now())

        response = execute_hogql_query(
            "SELECT id FROM system.support_tickets",
            team=self.team,
            user=self.user,
        )

        assert [str(row[0]) for row in response.results] == [str(live.id)]

    def test_tags_lazy_join_returns_tag_names_array(self):
        ticket = _create_support_ticket(self.team, "tagged")
        ticket.tagged_items.create(tag=Tag.objects.create(name="billing", team=self.team))
        ticket.tagged_items.create(tag=Tag.objects.create(name="urgent", team=self.team))
        _create_support_ticket(self.team, "untagged")

        response = execute_hogql_query(
            "SELECT id, tags.names FROM system.support_tickets ORDER BY ticket_number",
            team=self.team,
            user=self.user,
        )
        tags_by_id = {str(row[0]): row[1] for row in response.results}

        assert sorted(tags_by_id[str(ticket.id)]) == ["billing", "urgent"]
        # The untagged ticket resolves to an empty array, not a dropped row.
        assert len(tags_by_id) == 2

    def test_not_tagged_filter(self):
        # The reporting use case: tickets that are not tagged with a given tag.
        kept = _create_support_ticket(self.team, "kept")
        excluded = _create_support_ticket(self.team, "excluded")
        excluded.tagged_items.create(tag=Tag.objects.create(name="exclude_from_reporting", team=self.team))

        response = execute_hogql_query(
            "SELECT id FROM system.support_tickets WHERE NOT has(tags.names, 'exclude_from_reporting')",
            team=self.team,
            user=self.user,
        )
        ids = {str(row[0]) for row in response.results}

        assert str(kept.id) in ids
        assert str(excluded.id) not in ids

    def test_tags_lazy_join_isolated_per_team(self):
        other_ticket = _create_support_ticket(self.other_team, "theirs")
        other_ticket.tagged_items.create(tag=Tag.objects.create(name="billing", team=self.other_team))

        response = execute_hogql_query(
            "SELECT id, tags.names FROM system.support_tickets",
            team=self.team,
            user=self.user,
        )
        assert response.results == []


class TestSystemTicketAssignmentLazyJoin(NonAtomicBaseTest):
    """Verify the `support_tickets.assignee` lazy join resolves the current user/role assignee
    and stays team-isolated."""

    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self):
        super().setUp()
        other_org = Organization.objects.create(name="other_org")
        other_project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=other_org)
        self.other_team = Team.objects.create(id=other_project.id, project=other_project, organization=other_org)

    @parameterized.expand(
        [
            ("user", "user_id", lambda self: self.user.pk),
            ("role", "role_id", lambda self: self.role.pk),
        ]
    )
    def test_assignee_lazy_join_resolves_current_assignee(self, assignee_type, id_field, get_expected_id):
        self.role = Role.objects.create(name="Support Team", organization=self.organization)
        ticket = _create_support_ticket(self.team, assignee_type)
        TicketAssignment.objects.create(ticket=ticket, **{assignee_type: getattr(self, assignee_type)})

        response = execute_hogql_query(
            f"SELECT assignee.{id_field} FROM system.support_tickets WHERE id = '{ticket.id}'",
            team=self.team,
            user=self.user,
        )

        assert str(response.results[0][0]) == str(get_expected_id(self))

    def test_unassigned_ticket_resolves_to_null(self):
        ticket = _create_support_ticket(self.team, "unassigned")

        response = execute_hogql_query(
            f"SELECT assignee.user_id, assignee.role_id FROM system.support_tickets WHERE id = '{ticket.id}'",
            team=self.team,
            user=self.user,
        )

        assert response.results == [(None, None)]

    def test_assignee_role_name_resolves_for_role_assignee(self):
        self.role = Role.objects.create(name="Team Support", organization=self.organization)
        ticket = _create_support_ticket(self.team, "role")
        TicketAssignment.objects.create(ticket=ticket, role=self.role)

        response = execute_hogql_query(
            f"SELECT assignee.role_name FROM system.support_tickets WHERE id = '{ticket.id}'",
            team=self.team,
            user=self.user,
        )

        assert response.results[0][0] == "Team Support"

    def test_assignee_role_name_null_for_user_assignee(self):
        ticket = _create_support_ticket(self.team, "user")
        TicketAssignment.objects.create(ticket=ticket, user=self.user)

        response = execute_hogql_query(
            f"SELECT assignee.role_name FROM system.support_tickets WHERE id = '{ticket.id}'",
            team=self.team,
            user=self.user,
        )

        assert response.results[0][0] is None

    def test_assignee_lazy_join_isolated_per_team(self):
        other_ticket = _create_support_ticket(self.other_team, "theirs")
        TicketAssignment.objects.create(ticket=other_ticket, user=self.user)

        response = execute_hogql_query(
            "SELECT id, assignee.user_id FROM system.support_tickets",
            team=self.team,
            user=self.user,
        )
        assert response.results == []


class TestSystemExperimentAndFlagColumns(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    @parameterized.expand([("enabled", True, 1), ("disabled", False, 0)])
    def test_feature_flag_active(self, _name, active, expected):
        FeatureFlag.objects.create(team=self.team, key="flag", active=active)

        response = execute_hogql_query("SELECT key, active FROM system.feature_flags", team=self.team, user=self.user)

        assert response.results == [("flag", expected)]

    def test_experiment_metric_config_and_status_columns(self):
        metric = {"kind": "ExperimentMetric", "metric_type": "funnel", "conversion_window": 14}
        secondary_metric = {"kind": "ExperimentMetric", "metric_type": "mean"}
        exposure_criteria = {"filterTestAccounts": True, "multiple_variant_handling": "exclude"}
        stats_config = {"method": "frequentist", "frequentist": {"alpha": 0.05}}
        flag = FeatureFlag.objects.create(team=self.team, key="exp_flag")
        experiment_id = create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            name="checkout",
            start_date=datetime(2026, 1, 1, tzinfo=UTC),
            end_date=datetime(2026, 2, 1, tzinfo=UTC),
            metrics=[metric],
            metrics_secondary=[secondary_metric],
            exposure_criteria=exposure_criteria,
        )
        update_experiment(
            team_id=self.team.id,
            experiment_id=experiment_id,
            stats_config=stats_config,
            conclusion="won",
            conclusion_comment="clear winner",
        )

        response = execute_hogql_query(
            "SELECT status, conclusion, conclusion_comment, metrics, metrics_secondary, exposure_criteria, "
            "stats_config, deleted FROM system.experiments",
            team=self.team,
            user=self.user,
        )

        assert len(response.results) == 1
        row = response.results[0]
        assert row[:3] == ("stopped", "won", "clear winner")
        assert [json.loads(value) for value in row[3:7]] == [
            [metric],
            [secondary_metric],
            exposure_criteria,
            stats_config,
        ]
        assert row[7] == 0

    @parameterized.expand([("not_deleted", False, 0), ("deleted", True, 1)])
    def test_experiment_deleted(self, _name, deleted, expected):
        flag = FeatureFlag.objects.create(team=self.team, key="exp_flag")
        create_experiment(team_id=self.team.id, feature_flag_id=flag.id, deleted=deleted)

        response = execute_hogql_query("SELECT deleted FROM system.experiments", team=self.team, user=self.user)

        assert response.results == [(expected,)]

    @parameterized.expand(
        [
            ("draft", None, None, "draft"),
            ("running", datetime(2026, 1, 1, tzinfo=UTC), None, "running"),
            ("stopped", datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC), "stopped"),
        ]
    )
    def test_experiment_status_derived_from_dates_when_null(self, _name, start_date, end_date, expected):
        flag = FeatureFlag.objects.create(team=self.team, key="exp_flag")
        experiment_id = create_experiment(
            team_id=self.team.id, feature_flag_id=flag.id, start_date=start_date, end_date=end_date
        )
        clear_experiment_status(team_id=self.team.id, experiment_id=experiment_id)

        response = execute_hogql_query("SELECT status FROM system.experiments", team=self.team, user=self.user)

        assert response.results == [(expected,)]

    @parameterized.expand([("other_creator", False, []), ("reader_is_creator", True, ["restricted"])])
    def test_saved_metric_object_access_rule_hides_row(self, _name, reader_is_creator, expected_restricted):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        creator = self.user if reader_is_creator else User.objects.create(email="creator@example.com")
        create_saved_metric(team_id=self.team.id, name="open", query={"kind": "ExperimentMetric"})
        restricted_id = create_saved_metric(
            team_id=self.team.id, name="restricted", query={"kind": "ExperimentMetric"}, created_by_id=creator.id
        )
        AccessControl.objects.create(
            team=self.team,
            resource="experiment_saved_metric",
            resource_id=str(restricted_id),
            access_level="none",
            organization_member=self.organization_membership,
        )

        response = execute_hogql_query(
            "SELECT name FROM system.experiment_saved_metrics ORDER BY name", team=self.team, user=self.user
        )

        assert [row[0] for row in response.results] == ["open", *expected_restricted]

    @parameterized.expand([("other_creator", False, 0), ("reader_is_creator", True, 1)])
    def test_saved_metric_links_follow_experiment_access(self, _name, reader_is_creator, expected_links):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        creator = self.user if reader_is_creator else User.objects.create(email="creator@example.com")
        flag = FeatureFlag.objects.create(team=self.team, key="exp_flag")
        experiment_id = create_experiment(team_id=self.team.id, feature_flag_id=flag.id, created_by_id=creator.id)
        saved_metric_id = create_saved_metric(team_id=self.team.id, name="revenue", query={"kind": "ExperimentMetric"})
        link_saved_metric(experiment_id=experiment_id, saved_metric_id=saved_metric_id)
        AccessControl.objects.create(
            team=self.team,
            resource="experiment",
            resource_id=str(experiment_id),
            access_level="none",
            organization_member=self.organization_membership,
        )

        response = execute_hogql_query(
            "SELECT count() FROM system.experiment_to_saved_metrics", team=self.team, user=self.user
        )

        assert response.results == [(expected_links,)]

    def test_saved_metrics_join_to_their_experiments(self):
        flag = FeatureFlag.objects.create(team=self.team, key="exp_flag")
        experiment_id = create_experiment(team_id=self.team.id, feature_flag_id=flag.id, name="checkout")
        unused_flag = FeatureFlag.objects.create(team=self.team, key="other_flag")
        create_experiment(team_id=self.team.id, feature_flag_id=unused_flag.id, name="unused")
        saved_metric_id = create_saved_metric(
            team_id=self.team.id, name="revenue", query={"kind": "ExperimentMetric", "metric_type": "mean"}
        )
        link_saved_metric(experiment_id=experiment_id, saved_metric_id=saved_metric_id, metadata={"type": "secondary"})

        response = execute_hogql_query(
            "SELECT e.name, m.name, m.query, l.metadata "
            "FROM system.experiment_to_saved_metrics AS l "
            "JOIN system.experiments AS e ON e.id = l.experiment_id "
            "JOIN system.experiment_saved_metrics AS m ON m.id = l.saved_metric_id",
            team=self.team,
            user=self.user,
        )

        assert len(response.results) == 1
        experiment_name, metric_name, query, metadata = response.results[0]
        assert (experiment_name, metric_name) == ("checkout", "revenue")
        assert json.loads(query) == {"kind": "ExperimentMetric", "metric_type": "mean"}
        assert json.loads(metadata) == {"type": "secondary"}


class TestSystemDefinitionTables(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self):
        super().setUp()
        other_org = Organization.objects.create(name="other_org")
        other_project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=other_org)
        self.other_team = Team.objects.create(id=other_project.id, project=other_project, organization=other_org)

    def test_event_definition_columns(self):
        EventDefinition.objects.create(
            team=self.team,
            project_id=self.team.project_id,
            name="signed_up",
            created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
            last_seen_at=datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC),
        )

        response = execute_hogql_query(
            "SELECT name, created_at, last_seen_at FROM system.event_definitions", team=self.team, user=self.user
        )

        assert response.results == [
            ("signed_up", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC))
        ]

    def test_property_definition_columns(self):
        for name, prop_type, group_type_index, property_type, is_numerical in [
            ("amount", PropertyDefinition.Type.EVENT, None, "Numeric", True),
            ("email", PropertyDefinition.Type.PERSON, None, "String", False),
            ("tier", PropertyDefinition.Type.GROUP, 1, None, False),
            ("$session_duration", PropertyDefinition.Type.SESSION, None, "Duration", True),
        ]:
            PropertyDefinition.objects.create(
                team=self.team,
                project_id=self.team.project_id,
                name=name,
                type=prop_type,
                group_type_index=group_type_index,
                property_type=property_type,
                is_numerical=is_numerical,
            )

        response = execute_hogql_query(
            "SELECT name, type, group_type_index, property_type, is_numerical FROM system.property_definitions",
            team=self.team,
            user=self.user,
        )

        assert sorted(response.results) == [
            ("$session_duration", "session", None, "Duration", 1),
            ("amount", "event", None, "Numeric", 1),
            ("email", "person", None, "String", 0),
            ("tier", "group", 1, None, 0),
        ]

    @parameterized.expand(
        [("event_definitions", _create_event_definition), ("property_definitions", _create_property_definition)]
    )
    def test_tags_lazy_join_returns_own_tag_names(self, table_name, factory):
        tagged = factory(self.team, "tagged")
        tagged.tagged_items.create(tag=Tag.objects.create(name="pii", team=self.team))
        tagged.tagged_items.create(tag=Tag.objects.create(name="billing", team=self.team))
        untagged = factory(self.team, "untagged")
        theirs = factory(self.other_team, "theirs")
        theirs.tagged_items.create(tag=Tag.objects.create(name="pii", team=self.other_team))

        response = execute_hogql_query(
            f"SELECT id, tags.names FROM system.{table_name}", team=self.team, user=self.user
        )

        assert {str(row[0]): row[1] for row in response.results} == {
            str(tagged.pk): ["billing", "pii"],
            str(untagged.pk): [],
        }

    def _add_metadata(self, definition: EventDefinition | PropertyDefinition, team: Team, **fields) -> None:
        if isinstance(definition, EventDefinition):
            EventDefinitionMetadata.objects.for_team(team.pk, canonical=True).create(
                event_definition=definition, team=team, **fields
            )
        else:
            PropertyDefinitionMetadata.objects.for_team(team.pk, canonical=True).create(
                property_definition=definition, team=team, **fields
            )

    @parameterized.expand(
        [("event_definitions", _create_event_definition), ("property_definitions", _create_property_definition)]
    )
    def test_metadata_columns_read_own_team_metadata(self, table_name, factory):
        verified_at = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
        edited = factory(self.team, "edited")
        self._add_metadata(
            edited,
            self.team,
            description="Billing plan",
            verified=True,
            verified_at=verified_at,
            verified_by=self.user,
            hidden=True,
            updated_by=self.user,
        )
        unedited = factory(self.team, "unedited")
        theirs = factory(self.other_team, "theirs")
        self._add_metadata(theirs, self.other_team, description="Their plan", verified=True)

        joined = execute_hogql_query(
            f"SELECT id, description, verified, verified_at, verified_by_id, hidden, updated_by_id FROM system.{table_name}",
            team=self.team,
            user=self.user,
        )
        star = execute_hogql_query(f"SELECT * FROM system.{table_name}", team=self.team, user=self.user)
        direct = execute_hogql_query(
            f"SELECT definition_id FROM system._{table_name[:-1]}_metadata", team=self.team, user=self.user
        )

        expected = {
            str(edited.pk): ("Billing plan", 1, verified_at, self.user.pk, 1, self.user.pk),
            str(unedited.pk): (None, 0, None, None, 0, None),
        }
        assert {str(row[0]): row[1:] for row in joined.results} == expected
        star_rows = [dict(zip(star.columns or [], row)) for row in star.results]
        assert {
            str(row["id"]): tuple(row[column] for column in (joined.columns or [])[1:]) for row in star_rows
        } == expected
        assert [str(row[0]) for row in direct.results] == [str(edited.pk)]

    def test_event_metadata_includes_the_owner(self):
        definition = _create_event_definition(self.team, "owned")
        self._add_metadata(definition, self.team, owner=self.user)

        response = execute_hogql_query("SELECT owner_id FROM system.event_definitions", team=self.team, user=self.user)

        assert response.results == [(self.user.pk,)]

    def test_property_definitions_hide_restricted_properties(self):
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        for name, prop_type, group_type_index, restricted in [
            ("plan", PropertyDefinition.Type.EVENT, None, True),
            ("plan", PropertyDefinition.Type.PERSON, None, False),
            ("tier", PropertyDefinition.Type.GROUP, 1, True),
            ("tier", PropertyDefinition.Type.GROUP, 0, False),
        ]:
            definition = PropertyDefinition.objects.create(
                team=self.team,
                project_id=self.team.project_id,
                name=name,
                type=prop_type,
                group_type_index=group_type_index,
            )
            self._add_metadata(definition, self.team, description="Restricted" if restricted else "Readable")
            if restricted:
                PropertyAccessControl.objects.create(
                    team=self.team, property_definition=definition, access_level=PropertyAccessLevel.NONE.value
                )

        response = execute_hogql_query(
            "SELECT name, type, group_type_index FROM system.property_definitions", team=self.team, user=self.user
        )
        star = execute_hogql_query("SELECT * FROM system.property_definitions", team=self.team, user=self.user)
        metadata = execute_hogql_query(
            "SELECT description FROM system._property_definition_metadata", team=self.team, user=self.user
        )

        assert sorted(response.results, key=str) == [("plan", "person", None), ("tier", "group", 0)]
        star_rows = [dict(zip(star.columns or [], row)) for row in star.results]
        assert sorted(
            ((row["name"], row["type"], row["group_type_index"], row["description"]) for row in star_rows), key=str
        ) == [("plan", "person", None, "Readable"), ("tier", "group", 0, "Readable")]
        assert metadata.results == [("Readable",), ("Readable",)]
        # The metadata query filters by the ids of the hidden definitions, not by a read of every definition
        assert "posthog_propertydefinition" not in (metadata.clickhouse or "")


class TestAsteriskTraversers(SimpleTestCase):
    @parameterized.expand([("without_opt_in", [], ["id"]), ("with_opt_in", ["label"], ["id", "label"])])
    def test_get_asterisk_returns_only_the_opted_in_traversers(self, _name, asterisk_traversers, expected):
        table = Table(
            fields={
                "id": IntegerDatabaseField(name="id"),
                "label": FieldTraverser(chain=["joined", "label"]),
                "other": FieldTraverser(chain=["joined", "other"]),
            },
            asterisk_traversers=asterisk_traversers,
        )

        assert list(table.get_asterisk()) == expected

    @parameterized.expand(
        [
            ("renamed_traverser", {"label": FieldTraverser(chain=["joined", "label_id"])}),
            ("missing_key", {}),
        ]
    )
    def test_asterisk_traversers_reject_a_key_star_cannot_name(self, _name, label_fields):
        with self.assertRaisesRegex(ValueError, "asterisk_traversers: 'label'"):
            Table(fields={"id": IntegerDatabaseField(name="id"), **label_fields}, asterisk_traversers=["label"])

    def test_column_aliased_star_leaves_out_the_traversers(self):
        context = HogQLContext(database=Database(), enable_select_queries=True)
        query = resolve_types(parse_select("SELECT * FROM system.event_definitions AS d (a, b)"), context, "clickhouse")

        assert isinstance(query.type, ast.SelectQueryType)
        assert list(query.type.columns) == ["a", "b", "created_at", "last_seen_at"]


class TestSystemAccountsLazyJoins(NonAtomicBaseTest):
    """Verify the `accounts.tags.names` and `accounts.notebooks.count` lazy joins."""

    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self):
        super().setUp()
        other_org = Organization.objects.create(name="other_org")
        other_project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=other_org)
        self.other_team = Team.objects.create(id=other_project.id, project=other_project, organization=other_org)

    def test_tags_lazy_join_returns_tag_names_array(self):
        account = create_account(team_id=self.team.pk, name="A")
        billing = Tag.objects.create(name="billing", team=self.team)
        urgent = Tag.objects.create(name="urgent", team=self.team)
        account.tagged_items.create(tag=billing)
        account.tagged_items.create(tag=urgent)
        create_account(team_id=self.team.pk, name="B")  # untagged

        response = execute_hogql_query(
            "SELECT id, accounts.tags.names FROM system.accounts AS accounts ORDER BY name",
            team=self.team,
            user=self.user,
        )
        rows_by_id = {str(row[0]): row[1] for row in response.results}

        assert sorted(rows_by_id[str(account.id)]) == ["billing", "urgent"]

    def test_tags_lazy_join_isolated_per_team(self):
        other_account = create_account(team_id=self.other_team.pk, name="Theirs")
        other_tag = Tag.objects.create(name="billing", team=self.other_team)
        other_account.tagged_items.create(tag=other_tag)

        response = execute_hogql_query(
            "SELECT id, accounts.tags.names FROM system.accounts AS accounts",
            team=self.team,
            user=self.user,
        )
        assert response.results == []

    def test_notebooks_lazy_join_returns_count(self):
        account = create_account(team_id=self.team.pk, name="A")
        for label in ("n1", "n2", "n3"):
            notebook = Notebook.objects.create(team=self.team, title=label)
            ResourceNotebook.objects.create(notebook=notebook, account=account)
        create_account(team_id=self.team.pk, name="B")  # no notebooks

        response = execute_hogql_query(
            "SELECT id, accounts.notebooks.count FROM system.accounts AS accounts ORDER BY name",
            team=self.team,
            user=self.user,
        )
        rows_by_id = {str(row[0]): row[1] for row in response.results}

        assert rows_by_id[str(account.id)] == 3

    def test_customer_context_lazy_joins_return_recent_account_records(self):
        account = create_account(team_id=self.team.pk, name="Acme", external_id="acme-org")

        create_meeting(
            team_id=self.team.pk,
            account=account,
            ical_uid="acme-meeting",
            start_time=timezone.now(),
            title="Account review",
        )
        create_account_channel_summary(
            team_id=self.team.pk,
            account=account,
            slack_channel_id="C123",
            cadence="weekly",
            period_start=timezone.now(),
            period_end=timezone.now(),
            content="Account is healthy",
        )
        request = create_feature_request(team_id=self.team.pk, title="Export reports")
        create_feature_request_account_link(team_id=self.team.pk, feature_request=request, account=account)
        ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source="widget",
            widget_session_id="acme-ticket-session",
            distinct_id="acme-customer",
            status="open",
            organization_id=account.external_id,
        )
        thread = EmailThread.objects.for_team(self.team.id).create(
            team=self.team,
            canonical_thread_key="acme-thread",
            subject="Quarterly review",
            preview="Customer update",
            message_count=2,
            last_message_at=timezone.now(),
        )
        EmailThreadAccountLink.objects.for_team(self.team.id).create(
            team=self.team,
            thread=thread,
            account_id=str(account.id),
            match_source="known_email",
        )

        response = execute_hogql_query(
            f"""
            SELECT
                meetings.count,
                meetings.recent,
                slack_summaries.count,
                slack_summaries.recent,
                feature_requests.count,
                feature_requests.recent,
                support_tickets.count,
                support_tickets.recent,
                email_threads.count,
                email_threads.recent
            FROM system.accounts
            WHERE id = '{account.id}'
            """,
            team=self.team,
            user=self.user,
        )

        row = response.results[0]
        assert row[0] == 1
        assert json.loads(row[1])[0]["title"] == "Account review"
        assert row[2] == 1
        assert json.loads(row[3])[0]["content"] == "Account is healthy"
        assert row[4] == 1
        assert json.loads(row[5])[0]["title"] == "Export reports"
        assert row[6] == 1
        assert json.loads(row[7])[0]["id"] == str(ticket.id)
        assert row[8] == 1
        assert json.loads(row[9])[0]["subject"] == "Quarterly review"

    def _custom_property_value(self, account, definition, **value_kwargs):
        return create_custom_property_value(
            team_id=self.team.pk, account=account, definition=definition, **value_kwargs
        )

    def test_custom_properties_lazy_join_returns_value_by_definition_id(self):
        account = create_account(team_id=self.team.pk, name="A")
        definition = create_custom_property_definition(team_id=self.team.pk, name="Plan")
        self._custom_property_value(account, definition, value_str="enterprise")

        response = execute_hogql_query(
            f"SELECT id, accounts.custom_properties.values.`{definition.id}` "
            "FROM system.accounts AS accounts ORDER BY name",
            team=self.team,
            user=self.user,
        )
        rows_by_id = {str(row[0]): row[1] for row in response.results}

        assert rows_by_id[str(account.id)] == "enterprise"

    def test_custom_properties_lazy_join_excludes_deleted_values(self):
        account = create_account(team_id=self.team.pk, name="A")
        definition = create_custom_property_definition(team_id=self.team.pk, name="Plan")
        self._custom_property_value(account, definition, value_str="old", is_deleted=True)
        self._custom_property_value(account, definition, value_str="current")

        response = execute_hogql_query(
            f"SELECT accounts.custom_properties.values.`{definition.id}` FROM system.accounts AS accounts",
            team=self.team,
            user=self.user,
        )
        assert response.results[0][0] == "current"

    def test_custom_properties_lazy_join_isolated_per_team(self):
        # An account exists in self.team, so the query returns a row; the assertion only passes
        # if the other team's value is filtered out rather than leaking through the join.
        account = create_account(team_id=self.team.pk, name="Ours")
        other_account = create_account(team_id=self.other_team.pk, name="Theirs")
        other_definition = create_custom_property_definition(team_id=self.other_team.pk, name="Plan")
        create_custom_property_value(
            team_id=self.other_team.pk,
            account=other_account,
            definition=other_definition,
            value_str="secret",
        )

        response = execute_hogql_query(
            f"SELECT id, accounts.custom_properties.values.`{other_definition.id}` FROM system.accounts AS accounts",
            team=self.team,
            user=self.user,
        )
        rows_by_id = {str(row[0]): row[1] for row in response.results}

        assert str(account.id) in rows_by_id
        assert rows_by_id[str(account.id)] != "secret"
        assert rows_by_id[str(account.id)] in (None, "")

    def _create_relationship_definition(self, name="CSM", **kwargs):
        return create_account_relationship_definition(team_id=self.team.pk, name=name, **kwargs)

    def _create_relationship(self, account, definition, user, **kwargs):
        return create_account_relationship(
            team_id=self.team.pk, account=account, definition=definition, user=user, **kwargs
        )

    def test_relationships_lazy_join_returns_active_user_ids_by_definition_id(self):
        account = create_account(team_id=self.team.pk, name="A")
        definition = self._create_relationship_definition()
        self._create_relationship(account, definition, self.user)
        create_account(team_id=self.team.pk, name="B")  # no relationships

        response = execute_hogql_query(
            f"SELECT id, accounts.relationships.values.`{definition.id}` "
            "FROM system.accounts AS accounts ORDER BY name",
            team=self.team,
            user=self.user,
        )
        rows_by_id = {str(row[0]): row[1] for row in response.results}

        assert rows_by_id[str(account.id)] == [self.user.id]

    def test_relationships_lazy_join_excludes_ended_rows(self):
        account = create_account(team_id=self.team.pk, name="A")
        definition = self._create_relationship_definition()
        self._create_relationship(account, definition, self.user, ended_at=timezone.now())

        response = execute_hogql_query(
            f"SELECT accounts.relationships.values.`{definition.id}` FROM system.accounts AS accounts",
            team=self.team,
            user=self.user,
        )
        assert response.results[0][0] in ([], None)

    def test_relationships_lazy_join_multi_holder_returns_all_active(self):
        account = create_account(team_id=self.team.pk, name="A")
        definition = self._create_relationship_definition(name="FDE", is_single_holder=False)
        other_user = self._create_user("fde2@posthog.com")
        self._create_relationship(account, definition, self.user)
        self._create_relationship(account, definition, other_user)

        response = execute_hogql_query(
            f"SELECT accounts.relationships.values.`{definition.id}` FROM system.accounts AS accounts",
            team=self.team,
            user=self.user,
        )
        assert sorted(response.results[0][0]) == sorted([self.user.id, other_user.id])

    def test_relationships_lazy_join_isolated_per_team(self):
        account = create_account(team_id=self.team.pk, name="Ours")
        other_account = create_account(team_id=self.other_team.pk, name="Theirs")
        other_definition = create_account_relationship_definition(team_id=self.other_team.pk, name="CSM")
        create_account_relationship(
            team_id=self.other_team.pk,
            account=other_account,
            definition=other_definition,
            user=self.user,
        )

        response = execute_hogql_query(
            f"SELECT id, accounts.relationships.values.`{other_definition.id}` FROM system.accounts AS accounts",
            team=self.team,
            user=self.user,
        )
        rows_by_id = {str(row[0]): row[1] for row in response.results}

        assert str(account.id) in rows_by_id
        assert rows_by_id[str(account.id)] in ([], None)
