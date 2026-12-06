import gzip
import json
import base64
import itertools
import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseDestroyTablesMixin,
    ClickhouseTestMixin,
    QueryMatchingTest,
    _create_event,
    _create_person,
    also_test_with_materialized_columns,
    flush_persons_and_events,
    materialized,
    run_clickhouse_statement_in_parallel,
    snapshot_clickhouse_queries,
)
from unittest.mock import MagicMock, Mock, patch

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils.timezone import now

import httpx
import structlog
from dateutil.relativedelta import relativedelta
from dateutil.tz import tzutc
from parameterized import parameterized

from posthog.schema import EventsQuery

from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.logs.logs32 import TABLE_NAME as LOGS_LOCAL_TABLE
from posthog.clickhouse.logs.logs_pattern_buckets import TABLE_NAME as LOGS_PATTERN_BUCKETS_TABLE
from posthog.clickhouse.query_tagging import tag_queries
from posthog.cloud_utils import TEST_clear_instance_license_cache
from posthog.hogql_queries.events_query_runner import EventsQueryRunner
from posthog.models import Organization, Project, Team
from posthog.models.app_metrics2.sql import TRUNCATE_APP_METRICS2_TABLE_SQL
from posthog.models.event.util import create_event
from posthog.models.group.util import create_group
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.usage_ingestion.billing_usage_records import SHARDED_BILLING_USAGE_RECORDS_TABLE
from posthog.tasks.usage_report import (
    AI_GATEWAY_USAGE_KEYS,
    AI_PREPAID_CREDITS_FLAG,
    MCP_ANALYTICS_EVENT_METRICS,
    MCP_TOOL_CALL_QUALITY_METRICS,
    USAGE_REPORT_QUEUE_MAX_DEPTH,
    InstanceMetadata,
    OrgReport,
    UsageReportCounters,
    _add_team_report_to_org_reports,
    _execute_calendar_aligned_split_query,
    _execute_split_query,
    _get_all_org_reports,
    _get_all_usage_data_as_team_rows,
    _get_full_org_usage_report,
    _get_full_org_usage_report_as_dict,
    _get_mcp_analytics_event_metric_counts,
    _get_team_report,
    _get_teams_for_usage_reports,
    _get_teams_with_ai_credits_for_products,
    _UsageRecordRow,
    _wait_for_usage_reports_queue,
    add_ai_gateway_usage,
    capture_event,
    capture_report,
    get_all_event_metrics_in_period,
    get_instance_metadata,
    get_self_driving_credits_used_in_period_for_orgs,
    get_teams_with_ai_credits_used_in_period,
    get_teams_with_billable_event_count_in_period,
    get_teams_with_event_count_with_groups_in_period,
    get_teams_with_logs_distinct_patterns_in_period,
    get_teams_with_logs_retention_byte_days_in_period,
    get_teams_with_mcp_event_count_in_period,
    get_teams_with_posthog_code_credits_used_in_period,
    get_teams_with_query_metric,
    get_teams_with_sdk_logs_records_in_period,
    has_non_zero_usage,
    iter_billable_teams,
    iter_reports_with_usage_counter_metadata,
    send_all_org_usage_reports,
    serialize_full_org_report,
)
from posthog.temporal.usage_report.queries import QUERY_INDEX
from posthog.test.fixtures import create_app_metric2
from posthog.test.test_utils import create_group_type_mapping_without_created_at
from posthog.usage_counters import UsageCounter, UsageCounterQuery, UsageCounterService, usage_counter_window
from posthog.utils import get_previous_day

from products.ai_observability.backend.facade.limits import get_ai_event_limits
from products.batch_exports.backend.facade import testing as batch_exports_testing
from products.batch_exports.backend.facade.enums import (
    BatchExportDestinationType,
    BatchExportModel,
    BatchExportRunStatus,
)
from products.business_knowledge.backend.models import KnowledgeUsageKey, KnowledgeUsageRecord
from products.cdp.backend.models.plugin import Plugin, PluginConfig
from products.dashboards.backend.models.dashboard import Dashboard
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.replay_vision.backend.facade import testing as replay_vision_testing
from products.session_replay.backend.facade.testing import produce_replay_summary
from products.signals.backend.facade.billing import TeamSignalsCredits
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseTable,
    ExternalDataJob,
    ExternalDataSchema,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType
from products.workflows.backend.facade.contracts import TRANSACTIONAL_EMAIL_ACTION_ID

from ee.api.test.base import LicensedTestMixin
from ee.clickhouse.materialized_columns.columns import materialize
from ee.models.license import License

ErrorTrackingIssue = apps.get_model("error_tracking", "ErrorTrackingIssue")

logger = structlog.get_logger(__name__)


def test_usage_report_parent_task_acks_early_while_capture_task_acks_late() -> None:
    assert send_all_org_usage_reports.acks_late is False
    assert send_all_org_usage_reports.reject_on_worker_lost is False

    assert capture_report.acks_late is True
    assert capture_report.reject_on_worker_lost is True


class _FakeBrokerClient:
    def __init__(self, *depths: int) -> None:
        self.depths = list(depths)
        self.keys_read: list[str] = []

    def llen(self, key: str) -> int:
        self.keys_read.append(key)
        return self.depths.pop(0) if len(self.depths) > 1 else self.depths[0]


@patch("posthog.tasks.usage_report.time.sleep")
def test_wait_for_usage_reports_queue_waits_until_the_queue_drains(_mock_sleep: MagicMock) -> None:
    broker = _FakeBrokerClient(
        USAGE_REPORT_QUEUE_MAX_DEPTH + 500, USAGE_REPORT_QUEUE_MAX_DEPTH + 1, USAGE_REPORT_QUEUE_MAX_DEPTH
    )

    with patch("posthog.tasks.usage_report.get_celery_broker_client", return_value=broker):
        assert _wait_for_usage_reports_queue(max_wait_seconds=600) is True

    assert broker.keys_read == ["usage_reports"] * 3


def test_wait_for_usage_reports_queue_gives_up_when_the_queue_does_not_drain() -> None:
    broker = _FakeBrokerClient(USAGE_REPORT_QUEUE_MAX_DEPTH + 1)

    with patch("posthog.tasks.usage_report.get_celery_broker_client", return_value=broker):
        assert _wait_for_usage_reports_queue(max_wait_seconds=0) is False


@patch("posthog.tasks.usage_report.get_celery_broker_client")
def test_wait_for_usage_reports_queue_gives_up_when_the_depth_cannot_be_read(mock_broker_client: MagicMock) -> None:
    mock_broker_client.return_value.llen.side_effect = ConnectionError("broker unavailable")

    assert _wait_for_usage_reports_queue(max_wait_seconds=600) is False


def _setup_replay_data(team_id: int, include_mobile_replay: bool, include_zero_duration: bool = False) -> None:
    # recordings in period  - 5 sessions
    for i in range(1, 6):
        session_id = str(i)
        timestamp = now() - relativedelta(hours=12)
        produce_replay_summary(
            team_id=team_id,
            session_id=session_id,
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp + timedelta(seconds=1),
            size=10,
        )

    if include_mobile_replay:
        timestamp = now() - relativedelta(hours=12)
        produce_replay_summary(
            team_id=team_id,
            session_id="a-single-mobile-recording",
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp + timedelta(seconds=1),
            snapshot_source="mobile",
            size=6,
        )

    if include_zero_duration:
        produce_replay_summary(
            team_id=team_id,
            session_id="zero-duration",
            distinct_id=str(uuid4()),
            first_timestamp=now() - relativedelta(hours=12),
            last_timestamp=now() - relativedelta(hours=12),
        )

    # recordings out of period  - 11 sessions
    for i in range(1, 11):
        id1 = str(i + 10)
        timestamp1 = now() - relativedelta(hours=48)
        produce_replay_summary(
            team_id=team_id,
            session_id=id1,
            distinct_id=str(uuid4()),
            first_timestamp=timestamp1,
            last_timestamp=timestamp1 + timedelta(seconds=1),
            size=10,
        )
        # we maybe also include a single mobile recording out of period
        if i == 1 and include_mobile_replay:
            produce_replay_summary(
                team_id=team_id,
                session_id=f"{id1}-mobile",
                distinct_id=str(uuid4()),
                first_timestamp=timestamp1,
                last_timestamp=timestamp1 + timedelta(seconds=1),
                snapshot_source="mobile",
                size=6,
            )

    # ensure there is a recording that starts before the period and ends during the period
    # report is going to be for "yesterday" relative to the test so...
    start_of_day = datetime.combine(now().date(), datetime.min.time()) - relativedelta(days=1)
    session_that_will_not_match = "session-that-will-not-match-because-it-starts-before-the-period"
    timestamp2 = start_of_day - relativedelta(hours=1)
    produce_replay_summary(
        team_id=team_id,
        session_id=session_that_will_not_match,
        distinct_id=str(uuid4()),
        first_timestamp=timestamp2,
        last_timestamp=timestamp2 + timedelta(seconds=1),
        size=10,
    )
    produce_replay_summary(
        team_id=team_id,
        session_id=session_that_will_not_match,
        distinct_id=str(uuid4()),
        first_timestamp=start_of_day,
        last_timestamp=start_of_day + timedelta(seconds=1),
        size=10,
    )
    timestamp3 = start_of_day + relativedelta(hours=1)
    produce_replay_summary(
        team_id=team_id,
        session_id=session_that_will_not_match,
        distinct_id=str(uuid4()),
        first_timestamp=timestamp3,
        last_timestamp=timestamp3 + timedelta(seconds=1),
        size=10,
    )


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestUsageReport(APIBaseTest, ClickhouseTestMixin, ClickhouseDestroyTablesMixin, QueryMatchingTest):
    clickhouse_reset_materialized_event_properties = ("$exception_values",)

    def setUp(self) -> None:
        super().setUp()

        # make sure we don't collapse duplicate rows
        sync_execute("SYSTEM STOP MERGES")
        # Server-global and not scoped to this database, so it outlives the process and would
        # leave every later test on this ClickHouse unable to merge.
        self.addCleanup(sync_execute, "SYSTEM START MERGES")

        self.expected_properties: dict = {}

    def _create_sample_usage_data(self, include_mobile_replay: bool) -> None:
        """
        For this test, we create a lot of data around the current date 2022-01-01
        so that we can test the report overall
        """
        self.org_internal = Organization.objects.create(name="Internal metrics org", for_internal_metrics=True)
        self.org_1 = self.organization
        self.org_2 = Organization.objects.create(name="Org 2")
        self.org_internal_team_0 = Team.objects.create(organization=self.org_internal, name="Team 0 org internal")
        self.org_1_team_1 = self.team  # self.organization already has a team
        self.org_1_team_2 = Team.objects.create(organization=self.org_1, name="Team 2 org 1")
        self.org_2_team_3 = Team.objects.create(organization=self.org_2, name="Team 3 org 2")

        with self.settings(USE_TZ=False):
            # Events for internal org
            distinct_id = str(uuid4())
            _create_person(distinct_ids=[distinct_id], team=self.org_internal_team_0)

            for _ in range(0, 10):
                _create_event(
                    distinct_id=distinct_id,
                    event="$event1",
                    properties={"$lib": "web", "$is_identified": True},
                    timestamp=now() - relativedelta(hours=12),
                    team=self.org_internal_team_0,
                )

            # Events for org 1 team 1
            distinct_id = str(uuid4())
            _create_person(distinct_ids=[distinct_id], team=self.org_1_team_1)

            _create_event(
                distinct_id=distinct_id,
                event="survey sent",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )

            Dashboard.objects.create(team=self.org_1_team_1, name="Dash one", created_by=self.user)

            dashboard = Dashboard.objects.create(
                team=self.org_1_team_1,
                name="Dash public",
                created_by=self.user,
            )
            SharingConfiguration.objects.create(
                team=self.org_1_team_1,
                dashboard=dashboard,
                access_token="testtoken",
                enabled=True,
            )

            FeatureFlag.objects.create(
                team=self.org_1_team_1,
                name="Disabled",
                key="disabled-flag",
                created_by=self.user,
                active=False,
            )

            FeatureFlag.objects.create(
                team=self.org_1_team_1,
                name="Enabled",
                key="enabled-flag",
                created_by=self.user,
                active=True,
            )

            FeatureFlag.objects.create(
                team=self.org_1_team_1,
                name="Soft-deleted",
                key="deleted-flag",
                created_by=self.user,
                active=True,
                deleted=True,
            )

            for name, enabled in [("Enabled scanner", True), ("Disabled scanner", False)]:
                replay_vision_testing.create_scanner(
                    team=self.org_1_team_1,
                    name=name,
                    scanner_config={},
                    enabled=enabled,
                    estimated_monthly_observations=100,
                )

            ErrorTrackingIssue.objects.create(team=self.org_1_team_1)

            # Different amounts per meter and team, so a swapped or misattributed counter fails the expectations.
            for team, usage_key, quantity in [
                (self.org_1_team_1, KnowledgeUsageKey.CHUNKS, 120),
                (self.org_1_team_1, KnowledgeUsageKey.QUERIES, 7),
                (self.org_1_team_2, KnowledgeUsageKey.CHUNKS, 30),
                (self.org_2_team_3, KnowledgeUsageKey.QUERIES, 4),
            ]:
                row = KnowledgeUsageRecord.objects.unscoped().create(
                    team_id=team.id, usage_key=usage_key, quantity=quantity, surface="text"
                )
                KnowledgeUsageRecord.objects.unscoped().filter(id=row.id).update(
                    created_at=now() - relativedelta(hours=12)
                )

            uuids = [uuid4() for _ in range(0, 10)]
            for uuid in uuids:
                create_event(
                    event_uuid=uuid,
                    distinct_id=distinct_id,
                    event="$event1",
                    properties={"$lib": "web", "$is_identified": True},
                    timestamp=now() - relativedelta(hours=12),
                    team=self.org_1_team_1,
                )

            # create duplicate events
            for uuid in uuids:
                _create_event(
                    event_uuid=uuid,
                    distinct_id=distinct_id,
                    event="$event1",
                    properties={"$lib": "web", "$is_identified": True},
                    timestamp=now() - relativedelta(hours=12),
                    team=self.org_1_team_1,
                )

            _create_event(
                distinct_id=distinct_id,
                event="$feature_flag_called",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )

            # Conversations widget events are excluded from billing.
            _create_event(
                distinct_id=distinct_id,
                event="$conversations_loaded",
                properties={"$lib": "web"},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )
            _create_event(
                distinct_id=distinct_id,
                event="$conversations_widget_loaded",
                properties={"$lib": "web"},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )

            # Events before the period
            for _ in range(0, 10):
                _create_event(
                    distinct_id=distinct_id,
                    event="$out-of-range",
                    properties={"$lib": "$mobile"},
                    timestamp=now() - relativedelta(hours=48),
                    team=self.org_1_team_1,
                )

            # Events after the period
            for _ in range(0, 10):
                _create_event(
                    distinct_id=distinct_id,
                    event="$out-of-range",
                    properties={"$lib": "$mobile"},
                    timestamp=now() + relativedelta(hours=48),
                    team=self.org_1_team_1,
                )

            # Some groups
            create_group_type_mapping_without_created_at(
                team=self.org_1_team_1,
                project_id=self.org_1_team_1.project_id,
                group_type="organization",
                group_type_index=0,
            )
            create_group_type_mapping_without_created_at(
                team=self.org_1_team_1,
                project_id=self.org_1_team_1.project_id,
                group_type="company",
                group_type_index=1,
            )
            create_group(
                team_id=self.org_1_team_1.pk,
                group_type_index=0,
                group_key="org:5",
                properties={"industry": "finance"},
            )
            create_group(
                team_id=self.org_1_team_1.pk,
                group_type_index=0,
                group_key="org:6",
                properties={"industry": "technology"},
            )

            _create_event(
                event="event",
                lib="web",
                distinct_id=distinct_id,
                team=self.team,
                timestamp=now() - relativedelta(hours=12),
                properties={"$group_0": "org:5", "$is_identified": True},
            )
            _create_event(
                event="event",
                lib="web",
                distinct_id=distinct_id,
                team=self.team,
                timestamp=now() - relativedelta(hours=12),
                properties={"$group_0": "org:6", "$is_identified": True},
            )

            # For LLM integrations
            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="helicone_request_response",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )

            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="keywords_ai_api_logging",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )

            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="langfuse generation",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )

            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="traceloop span",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )

            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="$ai_generation",
                properties={
                    "$ai_trace_id": "some_id",
                    "$ai_input_tokens": 100,
                    "$ai_output_tokens": 100,
                    "$ai_input_cost_usd": 0.01,
                    "$ai_output_cost_usd": 0.01,
                    "$ai_total_cost_usd": 0.02,
                },
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )

            # Add events for each SDK
            sdks = [
                "web",
                "js",
                "posthog-node",
                "posthog-node-mcp",
                "posthog-python-mcp",
                "posthog-edge",
                "posthog-convex",
                "posthog-android",
                "posthog-kmp",
                "posthog-flutter",
                "posthog-ios",
                "posthog-go",
                "posthog-java",
                "posthog-server",
                "posthog-react-native",
                "posthog-ruby",
                "posthog-rails",
                "posthog-python",
                "posthog-php",
                "posthog-dotnet",
                "posthog-aspnetcore",
                "posthog-elixir",
                "posthog-unity",
                "posthog-roblox",
            ]

            for sdk in sdks:
                create_event(
                    event_uuid=uuid4(),
                    distinct_id=distinct_id,
                    event="$pageview",
                    properties={"$lib": sdk, "$is_identified": True},
                    timestamp=now() - relativedelta(hours=12),
                    team=self.org_1_team_1,
                )

            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="$ai_generation",
                properties={"$lib": "posthog-node", "$ai_lib": "posthog-openclaw", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )
            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="$ai_generation",
                properties={"$lib": "posthog-node", "$ai_lib": "posthog-opencode", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )
            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="$ai_span",
                properties={"$lib": "posthog-node", "$ai_lib": "@posthog/pi", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )
            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="$ai_generation",
                properties={"$lib": "posthog-node", "$ai_lib": "posthog-ai", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )
            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="$ai_generation",
                properties={"$lib": "posthog-python", "$ai_lib": "posthog-ai", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )
            create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="$ai_generation",
                properties={"$lib": "posthog-dotnet", "$ai_lib": "posthog-ai", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
            )

            # Events for org 1 team 2
            distinct_id = str(uuid4())
            _create_person(distinct_ids=[distinct_id], team=self.org_1_team_2)

            for _ in range(0, 10):
                _create_event(
                    distinct_id=distinct_id,
                    event="$event1",
                    properties={"$lib": "web", "$is_identified": True},
                    timestamp=now() - relativedelta(hours=12),
                    team=self.org_1_team_2,
                )

            _create_event(
                distinct_id=distinct_id,
                event="$eventAnonymousPersonfull",
                properties={"$lib": "web", "$is_identified": False},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_2,
                person_mode="full",
            )

            _setup_replay_data(
                team_id=self.org_1_team_2.id,
                include_mobile_replay=include_mobile_replay,
            )

            _create_event(
                distinct_id=distinct_id,
                event="$feature_flag_called",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_2,
            )

            # Events for org 2 team 3
            distinct_id = str(uuid4())
            _create_person(distinct_ids=[distinct_id], team=self.org_2_team_3)

            for _ in range(0, 10):
                _create_event(
                    distinct_id=distinct_id,
                    event="$event1",
                    properties={"$lib": "web", "$is_identified": True},
                    timestamp=now() - relativedelta(hours=12),
                    team=self.org_2_team_3,
                )
            _create_event(
                distinct_id=distinct_id,
                event="$feature_flag_called",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_2_team_3,
            )
            _create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="$propertyless_event",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
                person_mode="propertyless",
            )
            _create_event(
                event_uuid=uuid4(),
                distinct_id=distinct_id,
                event="$propertyless_event",
                properties={"$lib": "web", "$is_identified": True},
                timestamp=now() - relativedelta(hours=12),
                team=self.org_1_team_1,
                person_mode="force_upgrade",
            )

            flush_persons_and_events()

    def _select_report_by_org_id(self, org_id: str, reports: list[dict]) -> dict:
        return next(report for report in reports if report["organization_id"] == org_id)

    def _create_plugin(self, name: str, enabled: bool) -> None:
        plugin = Plugin.objects.create(organization_id=self.team.organization.pk, name=name)
        PluginConfig.objects.create(plugin=plugin, enabled=enabled, order=1)

    def _test_usage_report(self) -> list[dict]:
        with self.settings(SITE_URL="http://test.posthog.com"):
            self._create_sample_usage_data(include_mobile_replay=True)
            self._create_plugin("Installed but not enabled", False)
            self._create_plugin("Installed and enabled", True)

            period = get_previous_day()
            all_reports = _get_all_org_reports(period=period)
            report = _get_full_org_usage_report_as_dict(
                _get_full_org_usage_report(
                    all_reports[str(self.organization.id)],
                    get_instance_metadata(period),
                )
            )

            assert report["table_sizes"]
            assert report["table_sizes"]["posthog_event"] < 10**7  # <10MB
            assert report["table_sizes"]["posthog_sessionrecordingevent"] < 10**7  # <10MB

            assert len(all_reports) == 2

            expectations = [
                {
                    "deployment_infrastructure": "tests",
                    "realm": "hosted-clickhouse",
                    "period": {
                        "start_inclusive": "2022-01-09T00:00:00+00:00",
                        "end_inclusive": "2022-01-09T23:59:59.999999+00:00",
                    },
                    "site_url": "http://test.posthog.com",
                    "product": "open source",
                    "helm": {},
                    "clickhouse_version": report["clickhouse_version"],
                    "users_who_logged_in": [],
                    "users_who_logged_in_count": 0,
                    "users_who_signed_up": [],
                    "users_who_signed_up_count": 0,
                    "table_sizes": report["table_sizes"],
                    "plugins_installed": {
                        "Installed and enabled": 1,
                        "Installed but not enabled": 1,
                    },
                    "plugins_enabled": {"Installed and enabled": 1},
                    "instance_tag": "none",
                    "event_count_in_period": 50,
                    "enhanced_persons_event_count_in_period": 49,
                    "event_count_with_groups_in_period": 2,
                    "event_count_from_keywords_ai_in_period": 1,
                    "event_count_from_traceloop_in_period": 1,
                    "event_count_from_langfuse_in_period": 1,
                    "event_count_from_helicone_in_period": 1,
                    "web_events_count_in_period": 37,
                    "web_lite_events_count_in_period": 1,
                    "node_events_count_in_period": 2,
                    "node_mcp_events_count_in_period": 0,
                    "python_mcp_events_count_in_period": 0,
                    "rust_mcp_events_count_in_period": 0,
                    "go_mcp_events_count_in_period": 0,
                    "ruby_mcp_events_count_in_period": 0,
                    "godot_events_count_in_period": 0,
                    "unreal_events_count_in_period": 0,
                    "web_mcp_events_count_in_period": 0,
                    "mcp_tool_call_events_count_in_period": 0,
                    "mcp_missing_capability_events_count_in_period": 0,
                    "mcp_initialize_events_count_in_period": 0,
                    "mcp_tools_list_events_count_in_period": 0,
                    "mcp_resource_read_events_count_in_period": 0,
                    "mcp_resources_list_events_count_in_period": 0,
                    "mcp_prompt_get_events_count_in_period": 0,
                    "mcp_prompts_list_events_count_in_period": 0,
                    "mcp_tool_calls_with_intent_count_in_period": 0,
                    "mcp_tool_calls_with_session_count_in_period": 0,
                    "mcp_identified_tool_calls_count_in_period": 0,
                    "mcp_tool_calls_with_conversation_count_in_period": 0,
                    "mcp_tool_calls_with_client_count_in_period": 0,
                    "mcp_tool_calls_with_parameters_count_in_period": 0,
                    "mcp_errored_tool_calls_count_in_period": 0,
                    "mcp_distinct_tools_count_in_period": 0,
                    "mcp_distinct_servers_count_in_period": 0,
                    "mcp_distinct_tool_callers_count_in_period": 0,
                    "mcp_distinct_sessions_count_in_period": 0,
                    "openclaw_events_count_in_period": 1,
                    "opencode_events_count_in_period": 1,
                    "posthog_pi_events_count_in_period": 1,
                    "posthog_ai_events_count_in_period": 1,
                    "posthog_python_ai_events_count_in_period": 1,
                    "posthog_dotnet_ai_events_count_in_period": 1,
                    "edge_events_count_in_period": 1,
                    "convex_events_count_in_period": 1,
                    "android_events_count_in_period": 1,
                    "kmp_events_count_in_period": 1,
                    "flutter_events_count_in_period": 1,
                    "ios_events_count_in_period": 1,
                    "go_events_count_in_period": 1,
                    "java_events_count_in_period": 2,
                    "react_native_events_count_in_period": 1,
                    "ruby_events_count_in_period": 2,
                    "python_events_count_in_period": 2,
                    "php_events_count_in_period": 1,
                    "laravel_events_count_in_period": 0,
                    "dotnet_events_count_in_period": 2,
                    "elixir_events_count_in_period": 1,
                    "unity_events_count_in_period": 1,
                    "roblox_events_count_in_period": 1,
                    "rust_events_count_in_period": 0,
                    "rust_ffi_events_count_in_period": 0,
                    "electron_events_count_in_period": 0,
                    "recording_bytes_in_period": 50,
                    "recording_count_in_period": 5,
                    "mobile_recording_bytes_in_period": 6,
                    "mobile_recording_count_in_period": 1,
                    "mobile_billable_recording_count_in_period": 0,
                    "heatmap_events_count_in_period": 0,
                    "replay_vision_credits_used_in_period": 0,
                    "replay_vision_observation_count_in_period": 0,
                    "replay_vision_scanner_count": 2,
                    "replay_vision_scanner_active_count": 1,
                    "replay_vision_scanner_projected_credits": 1100,
                    "replay_vision_backfill_committed_credits": 0,
                    "group_types_total": 2,
                    "dashboard_count": 2,
                    "dashboard_template_count": 0,
                    "dashboard_shared_count": 1,
                    "dashboard_tagged_count": 0,
                    "ff_count": 2,
                    "ff_active_count": 1,
                    "issues_created_total": 1,
                    "symbol_sets_count": 0,
                    "resolved_symbol_sets_count": 0,
                    "decide_requests_count_in_period": 0,
                    "local_evaluation_requests_count_in_period": 0,
                    "local_evaluation_not_modified_requests_count_in_period": 0,
                    "billable_feature_flag_requests_count_in_period": 0,
                    "survey_count": 0,
                    "survey_responses_count_in_period": 1,
                    "query_app_bytes_read": 0,
                    "query_app_rows_read": 0,
                    "query_app_duration_ms": 0,
                    "query_api_bytes_read": 0,
                    "query_api_rows_read": 0,
                    "query_api_duration_ms": 0,
                    "event_explorer_app_bytes_read": 0,
                    "event_explorer_app_rows_read": 0,
                    "event_explorer_app_duration_ms": 0,
                    "event_explorer_api_bytes_read": 0,
                    "event_explorer_api_rows_read": 0,
                    "event_explorer_api_duration_ms": 0,
                    "rows_synced_in_period": 0,
                    "exceptions_captured_in_period": 0,
                    "ai_event_count_in_period": 7,
                    "mcp_event_count_in_period": 0,
                    "business_knowledge_chunks_in_period": 150,
                    "business_knowledge_queries_in_period": 7,
                    "hog_function_calls_in_period": 0,
                    "hog_function_fetch_calls_in_period": 0,
                    "cdp_billable_invocations_in_period": 0,
                    "rows_exported_in_period": 0,
                    "date": "2022-01-09",
                    "organization_id": str(self.organization.id),
                    "organization_name": "Test",
                    "organization_created_at": "2022-01-10T00:01:00+00:00",
                    "organization_user_count": 1,
                    "team_count": 2,
                    "teams": {
                        str(self.org_1_team_1.id): {
                            "event_count_in_period": 39,
                            "enhanced_persons_event_count_in_period": 38,
                            "event_count_with_groups_in_period": 2,
                            "event_count_from_keywords_ai_in_period": 1,
                            "event_count_from_traceloop_in_period": 1,
                            "event_count_from_langfuse_in_period": 1,
                            "event_count_from_helicone_in_period": 1,
                            "web_events_count_in_period": 25,
                            "web_lite_events_count_in_period": 1,
                            "node_events_count_in_period": 2,
                            "node_mcp_events_count_in_period": 0,
                            "python_mcp_events_count_in_period": 0,
                            "rust_mcp_events_count_in_period": 0,
                            "go_mcp_events_count_in_period": 0,
                            "ruby_mcp_events_count_in_period": 0,
                            "godot_events_count_in_period": 0,
                            "unreal_events_count_in_period": 0,
                            "web_mcp_events_count_in_period": 0,
                            "mcp_tool_call_events_count_in_period": 0,
                            "mcp_missing_capability_events_count_in_period": 0,
                            "mcp_initialize_events_count_in_period": 0,
                            "mcp_tools_list_events_count_in_period": 0,
                            "mcp_resource_read_events_count_in_period": 0,
                            "mcp_resources_list_events_count_in_period": 0,
                            "mcp_prompt_get_events_count_in_period": 0,
                            "mcp_prompts_list_events_count_in_period": 0,
                            "mcp_tool_calls_with_intent_count_in_period": 0,
                            "mcp_tool_calls_with_session_count_in_period": 0,
                            "mcp_identified_tool_calls_count_in_period": 0,
                            "mcp_tool_calls_with_conversation_count_in_period": 0,
                            "mcp_tool_calls_with_client_count_in_period": 0,
                            "mcp_tool_calls_with_parameters_count_in_period": 0,
                            "mcp_errored_tool_calls_count_in_period": 0,
                            "mcp_distinct_tools_count_in_period": 0,
                            "mcp_distinct_servers_count_in_period": 0,
                            "mcp_distinct_tool_callers_count_in_period": 0,
                            "mcp_distinct_sessions_count_in_period": 0,
                            "openclaw_events_count_in_period": 1,
                            "opencode_events_count_in_period": 1,
                            "posthog_pi_events_count_in_period": 1,
                            "posthog_ai_events_count_in_period": 1,
                            "posthog_python_ai_events_count_in_period": 1,
                            "posthog_dotnet_ai_events_count_in_period": 1,
                            "edge_events_count_in_period": 1,
                            "convex_events_count_in_period": 1,
                            "android_events_count_in_period": 1,
                            "kmp_events_count_in_period": 1,
                            "flutter_events_count_in_period": 1,
                            "ios_events_count_in_period": 1,
                            "go_events_count_in_period": 1,
                            "java_events_count_in_period": 2,
                            "react_native_events_count_in_period": 1,
                            "ruby_events_count_in_period": 2,
                            "python_events_count_in_period": 2,
                            "php_events_count_in_period": 1,
                            "laravel_events_count_in_period": 0,
                            "dotnet_events_count_in_period": 2,
                            "elixir_events_count_in_period": 1,
                            "unity_events_count_in_period": 1,
                            "roblox_events_count_in_period": 1,
                            "rust_events_count_in_period": 0,
                            "rust_ffi_events_count_in_period": 0,
                            "electron_events_count_in_period": 0,
                            "recording_bytes_in_period": 0,
                            "recording_count_in_period": 0,
                            "mobile_recording_bytes_in_period": 0,
                            "mobile_recording_count_in_period": 0,
                            "mobile_billable_recording_count_in_period": 0,
                            "heatmap_events_count_in_period": 0,
                            "replay_vision_credits_used_in_period": 0,
                            "replay_vision_observation_count_in_period": 0,
                            "replay_vision_scanner_count": 2,
                            "replay_vision_scanner_active_count": 1,
                            "replay_vision_scanner_projected_credits": 1100,
                            "replay_vision_backfill_committed_credits": 0,
                            "group_types_total": 2,
                            "dashboard_count": 2,
                            "dashboard_template_count": 0,
                            "dashboard_shared_count": 1,
                            "dashboard_tagged_count": 0,
                            "ff_count": 2,
                            "ff_active_count": 1,
                            "issues_created_total": 1,
                            "symbol_sets_count": 0,
                            "resolved_symbol_sets_count": 0,
                            "decide_requests_count_in_period": 0,
                            "local_evaluation_requests_count_in_period": 0,
                            "local_evaluation_not_modified_requests_count_in_period": 0,
                            "billable_feature_flag_requests_count_in_period": 0,
                            "survey_count": 0,
                            "survey_responses_count_in_period": 1,
                            "query_app_bytes_read": 0,
                            "query_app_rows_read": 0,
                            "query_app_duration_ms": 0,
                            "query_api_bytes_read": 0,
                            "query_api_rows_read": 0,
                            "query_api_duration_ms": 0,
                            "event_explorer_app_bytes_read": 0,
                            "event_explorer_app_rows_read": 0,
                            "event_explorer_app_duration_ms": 0,
                            "event_explorer_api_bytes_read": 0,
                            "event_explorer_api_rows_read": 0,
                            "event_explorer_api_duration_ms": 0,
                            "rows_synced_in_period": 0,
                            "exceptions_captured_in_period": 0,
                            "hog_function_calls_in_period": 0,
                            "hog_function_fetch_calls_in_period": 0,
                            "cdp_billable_invocations_in_period": 0,
                            "rows_exported_in_period": 0,
                            "ai_event_count_in_period": 7,
                            "mcp_event_count_in_period": 0,
                            "business_knowledge_chunks_in_period": 120,
                            "business_knowledge_queries_in_period": 7,
                        },
                        str(self.org_1_team_2.id): {
                            "event_count_in_period": 11,
                            "enhanced_persons_event_count_in_period": 11,
                            "event_count_with_groups_in_period": 0,
                            "event_count_from_keywords_ai_in_period": 0,
                            "event_count_from_traceloop_in_period": 0,
                            "event_count_from_langfuse_in_period": 0,
                            "event_count_from_helicone_in_period": 0,
                            "web_events_count_in_period": 12,
                            "web_lite_events_count_in_period": 0,
                            "node_events_count_in_period": 0,
                            "node_mcp_events_count_in_period": 0,
                            "python_mcp_events_count_in_period": 0,
                            "rust_mcp_events_count_in_period": 0,
                            "go_mcp_events_count_in_period": 0,
                            "ruby_mcp_events_count_in_period": 0,
                            "godot_events_count_in_period": 0,
                            "unreal_events_count_in_period": 0,
                            "web_mcp_events_count_in_period": 0,
                            "mcp_tool_call_events_count_in_period": 0,
                            "mcp_missing_capability_events_count_in_period": 0,
                            "mcp_initialize_events_count_in_period": 0,
                            "mcp_tools_list_events_count_in_period": 0,
                            "mcp_resource_read_events_count_in_period": 0,
                            "mcp_resources_list_events_count_in_period": 0,
                            "mcp_prompt_get_events_count_in_period": 0,
                            "mcp_prompts_list_events_count_in_period": 0,
                            "mcp_tool_calls_with_intent_count_in_period": 0,
                            "mcp_tool_calls_with_session_count_in_period": 0,
                            "mcp_identified_tool_calls_count_in_period": 0,
                            "mcp_tool_calls_with_conversation_count_in_period": 0,
                            "mcp_tool_calls_with_client_count_in_period": 0,
                            "mcp_tool_calls_with_parameters_count_in_period": 0,
                            "mcp_errored_tool_calls_count_in_period": 0,
                            "mcp_distinct_tools_count_in_period": 0,
                            "mcp_distinct_servers_count_in_period": 0,
                            "mcp_distinct_tool_callers_count_in_period": 0,
                            "mcp_distinct_sessions_count_in_period": 0,
                            "openclaw_events_count_in_period": 0,
                            "opencode_events_count_in_period": 0,
                            "posthog_pi_events_count_in_period": 0,
                            "posthog_ai_events_count_in_period": 0,
                            "posthog_python_ai_events_count_in_period": 0,
                            "posthog_dotnet_ai_events_count_in_period": 0,
                            "edge_events_count_in_period": 0,
                            "convex_events_count_in_period": 0,
                            "android_events_count_in_period": 0,
                            "kmp_events_count_in_period": 0,
                            "flutter_events_count_in_period": 0,
                            "ios_events_count_in_period": 0,
                            "go_events_count_in_period": 0,
                            "java_events_count_in_period": 0,
                            "react_native_events_count_in_period": 0,
                            "ruby_events_count_in_period": 0,
                            "python_events_count_in_period": 0,
                            "php_events_count_in_period": 0,
                            "laravel_events_count_in_period": 0,
                            "dotnet_events_count_in_period": 0,
                            "elixir_events_count_in_period": 0,
                            "unity_events_count_in_period": 0,
                            "roblox_events_count_in_period": 0,
                            "rust_events_count_in_period": 0,
                            "rust_ffi_events_count_in_period": 0,
                            "electron_events_count_in_period": 0,
                            "recording_bytes_in_period": 50,
                            "recording_count_in_period": 5,
                            "mobile_recording_bytes_in_period": 6,
                            "mobile_recording_count_in_period": 1,
                            "mobile_billable_recording_count_in_period": 0,
                            "heatmap_events_count_in_period": 0,
                            "replay_vision_credits_used_in_period": 0,
                            "replay_vision_observation_count_in_period": 0,
                            "replay_vision_scanner_count": 0,
                            "replay_vision_scanner_active_count": 0,
                            "replay_vision_scanner_projected_credits": 0,
                            "replay_vision_backfill_committed_credits": 0,
                            "group_types_total": 0,
                            "dashboard_count": 0,
                            "dashboard_template_count": 0,
                            "dashboard_shared_count": 0,
                            "dashboard_tagged_count": 0,
                            "ff_count": 0,
                            "ff_active_count": 0,
                            "issues_created_total": 0,
                            "symbol_sets_count": 0,
                            "resolved_symbol_sets_count": 0,
                            "decide_requests_count_in_period": 0,
                            "local_evaluation_requests_count_in_period": 0,
                            "local_evaluation_not_modified_requests_count_in_period": 0,
                            "billable_feature_flag_requests_count_in_period": 0,
                            "survey_count": 0,
                            "survey_responses_count_in_period": 0,
                            "query_app_bytes_read": 0,
                            "query_app_rows_read": 0,
                            "query_app_duration_ms": 0,
                            "query_api_bytes_read": 0,
                            "query_api_rows_read": 0,
                            "query_api_duration_ms": 0,
                            "event_explorer_app_bytes_read": 0,
                            "event_explorer_app_rows_read": 0,
                            "event_explorer_app_duration_ms": 0,
                            "event_explorer_api_bytes_read": 0,
                            "event_explorer_api_rows_read": 0,
                            "event_explorer_api_duration_ms": 0,
                            "rows_synced_in_period": 0,
                            "exceptions_captured_in_period": 0,
                            "hog_function_calls_in_period": 0,
                            "hog_function_fetch_calls_in_period": 0,
                            "cdp_billable_invocations_in_period": 0,
                            "rows_exported_in_period": 0,
                            "ai_event_count_in_period": 0,
                            "mcp_event_count_in_period": 0,
                            "business_knowledge_chunks_in_period": 30,
                            "business_knowledge_queries_in_period": 0,
                        },
                    },
                },
                {
                    "deployment_infrastructure": "tests",
                    "realm": "hosted-clickhouse",
                    "period": {
                        "start_inclusive": "2022-01-09T00:00:00+00:00",
                        "end_inclusive": "2022-01-09T23:59:59.999999+00:00",
                    },
                    "site_url": "http://test.posthog.com",
                    "product": "open source",
                    "helm": {},
                    "clickhouse_version": report["clickhouse_version"],
                    "users_who_logged_in": [],
                    "users_who_logged_in_count": 0,
                    "users_who_signed_up": [],
                    "users_who_signed_up_count": 0,
                    "table_sizes": report["table_sizes"],
                    "plugins_installed": {
                        "Installed and enabled": 1,
                        "Installed but not enabled": 1,
                    },
                    "plugins_enabled": {"Installed and enabled": 1},
                    "instance_tag": "none",
                    "event_count_in_period": 10,
                    "enhanced_persons_event_count_in_period": 10,
                    "event_count_with_groups_in_period": 0,
                    "event_count_from_keywords_ai_in_period": 0,
                    "event_count_from_traceloop_in_period": 0,
                    "event_count_from_langfuse_in_period": 0,
                    "event_count_from_helicone_in_period": 0,
                    "web_events_count_in_period": 11,
                    "web_lite_events_count_in_period": 0,
                    "node_events_count_in_period": 0,
                    "node_mcp_events_count_in_period": 0,
                    "python_mcp_events_count_in_period": 0,
                    "rust_mcp_events_count_in_period": 0,
                    "go_mcp_events_count_in_period": 0,
                    "ruby_mcp_events_count_in_period": 0,
                    "godot_events_count_in_period": 0,
                    "unreal_events_count_in_period": 0,
                    "web_mcp_events_count_in_period": 0,
                    "mcp_tool_call_events_count_in_period": 0,
                    "mcp_missing_capability_events_count_in_period": 0,
                    "mcp_initialize_events_count_in_period": 0,
                    "mcp_tools_list_events_count_in_period": 0,
                    "mcp_resource_read_events_count_in_period": 0,
                    "mcp_resources_list_events_count_in_period": 0,
                    "mcp_prompt_get_events_count_in_period": 0,
                    "mcp_prompts_list_events_count_in_period": 0,
                    "mcp_tool_calls_with_intent_count_in_period": 0,
                    "mcp_tool_calls_with_session_count_in_period": 0,
                    "mcp_identified_tool_calls_count_in_period": 0,
                    "mcp_tool_calls_with_conversation_count_in_period": 0,
                    "mcp_tool_calls_with_client_count_in_period": 0,
                    "mcp_tool_calls_with_parameters_count_in_period": 0,
                    "mcp_errored_tool_calls_count_in_period": 0,
                    "mcp_distinct_tools_count_in_period": 0,
                    "mcp_distinct_servers_count_in_period": 0,
                    "mcp_distinct_tool_callers_count_in_period": 0,
                    "mcp_distinct_sessions_count_in_period": 0,
                    "openclaw_events_count_in_period": 0,
                    "opencode_events_count_in_period": 0,
                    "posthog_pi_events_count_in_period": 0,
                    "posthog_ai_events_count_in_period": 0,
                    "posthog_python_ai_events_count_in_period": 0,
                    "posthog_dotnet_ai_events_count_in_period": 0,
                    "edge_events_count_in_period": 0,
                    "convex_events_count_in_period": 0,
                    "android_events_count_in_period": 0,
                    "kmp_events_count_in_period": 0,
                    "flutter_events_count_in_period": 0,
                    "ios_events_count_in_period": 0,
                    "go_events_count_in_period": 0,
                    "java_events_count_in_period": 0,
                    "react_native_events_count_in_period": 0,
                    "ruby_events_count_in_period": 0,
                    "python_events_count_in_period": 0,
                    "php_events_count_in_period": 0,
                    "laravel_events_count_in_period": 0,
                    "dotnet_events_count_in_period": 0,
                    "elixir_events_count_in_period": 0,
                    "unity_events_count_in_period": 0,
                    "roblox_events_count_in_period": 0,
                    "rust_events_count_in_period": 0,
                    "rust_ffi_events_count_in_period": 0,
                    "electron_events_count_in_period": 0,
                    "recording_bytes_in_period": 0,
                    "recording_count_in_period": 0,
                    "mobile_recording_bytes_in_period": 0,
                    "mobile_recording_count_in_period": 0,
                    "mobile_billable_recording_count_in_period": 0,
                    "heatmap_events_count_in_period": 0,
                    "replay_vision_credits_used_in_period": 0,
                    "replay_vision_observation_count_in_period": 0,
                    "replay_vision_scanner_count": 0,
                    "replay_vision_scanner_active_count": 0,
                    "replay_vision_scanner_projected_credits": 0,
                    "replay_vision_backfill_committed_credits": 0,
                    "group_types_total": 0,
                    "dashboard_count": 0,
                    "dashboard_template_count": 0,
                    "dashboard_shared_count": 0,
                    "dashboard_tagged_count": 0,
                    "ff_count": 0,
                    "ff_active_count": 0,
                    "issues_created_total": 0,
                    "symbol_sets_count": 0,
                    "resolved_symbol_sets_count": 0,
                    "decide_requests_count_in_period": 0,
                    "local_evaluation_requests_count_in_period": 0,
                    "local_evaluation_not_modified_requests_count_in_period": 0,
                    "billable_feature_flag_requests_count_in_period": 0,
                    "survey_count": 0,
                    "survey_responses_count_in_period": 0,
                    "query_app_bytes_read": 0,
                    "query_app_rows_read": 0,
                    "query_app_duration_ms": 0,
                    "query_api_bytes_read": 0,
                    "query_api_rows_read": 0,
                    "query_api_duration_ms": 0,
                    "event_explorer_app_bytes_read": 0,
                    "event_explorer_app_rows_read": 0,
                    "event_explorer_app_duration_ms": 0,
                    "event_explorer_api_bytes_read": 0,
                    "event_explorer_api_rows_read": 0,
                    "event_explorer_api_duration_ms": 0,
                    "rows_synced_in_period": 0,
                    "exceptions_captured_in_period": 0,
                    "hog_function_calls_in_period": 0,
                    "hog_function_fetch_calls_in_period": 0,
                    "cdp_billable_invocations_in_period": 0,
                    "rows_exported_in_period": 0,
                    "ai_event_count_in_period": 0,
                    "mcp_event_count_in_period": 0,
                    "business_knowledge_chunks_in_period": 0,
                    "business_knowledge_queries_in_period": 4,
                    "date": "2022-01-09",
                    "organization_id": str(self.org_2.id),
                    "organization_name": "Org 2",
                    "organization_created_at": "2022-01-10T00:01:00+00:00",
                    "organization_user_count": 0,
                    "team_count": 1,
                    "teams": {
                        str(self.org_2_team_3.id): {
                            "event_count_in_period": 10,
                            "enhanced_persons_event_count_in_period": 10,
                            "event_count_with_groups_in_period": 0,
                            "event_count_from_keywords_ai_in_period": 0,
                            "event_count_from_traceloop_in_period": 0,
                            "event_count_from_langfuse_in_period": 0,
                            "event_count_from_helicone_in_period": 0,
                            "web_events_count_in_period": 11,
                            "web_lite_events_count_in_period": 0,
                            "node_events_count_in_period": 0,
                            "node_mcp_events_count_in_period": 0,
                            "python_mcp_events_count_in_period": 0,
                            "rust_mcp_events_count_in_period": 0,
                            "go_mcp_events_count_in_period": 0,
                            "ruby_mcp_events_count_in_period": 0,
                            "godot_events_count_in_period": 0,
                            "unreal_events_count_in_period": 0,
                            "web_mcp_events_count_in_period": 0,
                            "mcp_tool_call_events_count_in_period": 0,
                            "mcp_missing_capability_events_count_in_period": 0,
                            "mcp_initialize_events_count_in_period": 0,
                            "mcp_tools_list_events_count_in_period": 0,
                            "mcp_resource_read_events_count_in_period": 0,
                            "mcp_resources_list_events_count_in_period": 0,
                            "mcp_prompt_get_events_count_in_period": 0,
                            "mcp_prompts_list_events_count_in_period": 0,
                            "mcp_tool_calls_with_intent_count_in_period": 0,
                            "mcp_tool_calls_with_session_count_in_period": 0,
                            "mcp_identified_tool_calls_count_in_period": 0,
                            "mcp_tool_calls_with_conversation_count_in_period": 0,
                            "mcp_tool_calls_with_client_count_in_period": 0,
                            "mcp_tool_calls_with_parameters_count_in_period": 0,
                            "mcp_errored_tool_calls_count_in_period": 0,
                            "mcp_distinct_tools_count_in_period": 0,
                            "mcp_distinct_servers_count_in_period": 0,
                            "mcp_distinct_tool_callers_count_in_period": 0,
                            "mcp_distinct_sessions_count_in_period": 0,
                            "openclaw_events_count_in_period": 0,
                            "opencode_events_count_in_period": 0,
                            "posthog_pi_events_count_in_period": 0,
                            "posthog_ai_events_count_in_period": 0,
                            "posthog_python_ai_events_count_in_period": 0,
                            "posthog_dotnet_ai_events_count_in_period": 0,
                            "edge_events_count_in_period": 0,
                            "convex_events_count_in_period": 0,
                            "android_events_count_in_period": 0,
                            "kmp_events_count_in_period": 0,
                            "flutter_events_count_in_period": 0,
                            "ios_events_count_in_period": 0,
                            "go_events_count_in_period": 0,
                            "java_events_count_in_period": 0,
                            "react_native_events_count_in_period": 0,
                            "ruby_events_count_in_period": 0,
                            "python_events_count_in_period": 0,
                            "php_events_count_in_period": 0,
                            "laravel_events_count_in_period": 0,
                            "dotnet_events_count_in_period": 0,
                            "elixir_events_count_in_period": 0,
                            "unity_events_count_in_period": 0,
                            "roblox_events_count_in_period": 0,
                            "rust_events_count_in_period": 0,
                            "rust_ffi_events_count_in_period": 0,
                            "electron_events_count_in_period": 0,
                            "recording_bytes_in_period": 0,
                            "recording_count_in_period": 0,
                            "mobile_recording_bytes_in_period": 0,
                            "mobile_recording_count_in_period": 0,
                            "mobile_billable_recording_count_in_period": 0,
                            "heatmap_events_count_in_period": 0,
                            "replay_vision_credits_used_in_period": 0,
                            "replay_vision_observation_count_in_period": 0,
                            "replay_vision_scanner_count": 0,
                            "replay_vision_scanner_active_count": 0,
                            "replay_vision_scanner_projected_credits": 0,
                            "replay_vision_backfill_committed_credits": 0,
                            "group_types_total": 0,
                            "dashboard_count": 0,
                            "dashboard_template_count": 0,
                            "dashboard_shared_count": 0,
                            "dashboard_tagged_count": 0,
                            "ff_count": 0,
                            "ff_active_count": 0,
                            "issues_created_total": 0,
                            "symbol_sets_count": 0,
                            "resolved_symbol_sets_count": 0,
                            "decide_requests_count_in_period": 0,
                            "local_evaluation_requests_count_in_period": 0,
                            "local_evaluation_not_modified_requests_count_in_period": 0,
                            "billable_feature_flag_requests_count_in_period": 0,
                            "survey_count": 0,
                            "survey_responses_count_in_period": 0,
                            "query_app_bytes_read": 0,
                            "query_app_rows_read": 0,
                            "query_app_duration_ms": 0,
                            "query_api_bytes_read": 0,
                            "query_api_rows_read": 0,
                            "query_api_duration_ms": 0,
                            "event_explorer_app_bytes_read": 0,
                            "event_explorer_app_rows_read": 0,
                            "event_explorer_app_duration_ms": 0,
                            "event_explorer_api_bytes_read": 0,
                            "event_explorer_api_rows_read": 0,
                            "event_explorer_api_duration_ms": 0,
                            "rows_synced_in_period": 0,
                            "active_external_data_schemas_in_period": 0,
                            "active_batch_exports_in_period": 0,
                            "exceptions_captured_in_period": 0,
                            "hog_function_calls_in_period": 0,
                            "hog_function_fetch_calls_in_period": 0,
                            "cdp_billable_invocations_in_period": 0,
                            "rows_exported_in_period": 0,
                            "ai_event_count_in_period": 0,
                            "mcp_event_count_in_period": 0,
                            "business_knowledge_chunks_in_period": 0,
                            "business_knowledge_queries_in_period": 4,
                        }
                    },
                },
            ]

            for item in expectations:
                item.update(**self.expected_properties)

            # tricky: list could be in different order
            assert len(all_reports) == 2
            full_reports = []
            for expectation in expectations:
                report = _get_full_org_usage_report_as_dict(
                    _get_full_org_usage_report(
                        all_reports[expectation["organization_id"]],
                        get_instance_metadata(period),
                    )
                )
                assert report == expectation
                full_reports.append(report)

            return full_reports

    @time_machine.travel("2022-01-10T00:01:00Z", tick=False)
    @patch("os.environ", {"DEPLOYMENT": "tests"})
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_unlicensed_usage_report(self, mock_get_sqs_producer: MagicMock, mock_client: MagicMock) -> None:
        self.expected_properties = {}
        mockresponse = Mock()
        mock_get_sqs_producer.return_value = MagicMock()
        mockresponse.status_code = 200
        mockresponse.json = lambda: {}
        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog

        with self.settings(SITE_URL="http://test.posthog.com", EE_AVAILABLE=False):
            send_all_org_usage_reports()

        # Check calls to other services
        mock_get_sqs_producer.assert_not_called()

        # calls = [
        #     call(
        #         get_machine_id(),
        #         "organization usage report",
        #         {**all_reports[0], "scope": "machine"},
        #         groups={"instance": ANY},
        #         timestamp=None,
        #     ),
        #     call(
        #         get_machine_id(),
        #         "organization usage report",
        #         {**all_reports[1], "scope": "machine"},
        #         groups={"instance": ANY},
        #         timestamp=None,
        #     ),
        # ]

        # assert mock_posthog.capture.call_count == 2
        # mock_posthog.capture.assert_has_calls(calls, any_order=True)


@time_machine.travel("2022-01-09T00:01:00Z", tick=False)
class TestReplayUsageReport(APIBaseTest, ClickhouseTestMixin, ClickhouseDestroyTablesMixin):
    clickhouse_reset_materialized_event_properties = ("$exception_values",)

    @also_test_with_materialized_columns(event_properties=["$lib", "$exception_values"], verify_no_jsonextract=False)
    def test_usage_report_replay(self) -> None:
        _setup_replay_data(self.team.pk, include_mobile_replay=False)

        # `$snapshot_source` reaches ClickHouse unvalidated, so anything that is not mobile has to
        # land on the web meter. An equality on 'web' here would bill this session under neither.
        timestamp = now() - relativedelta(hours=12)
        produce_replay_summary(
            team_id=self.team.pk,
            session_id="unrecognized-snapshot-source",
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp + timedelta(seconds=1),
            snapshot_source="not-a-real-source",
            size=10,
        )

        period = get_previous_day()

        all_reports = _get_all_usage_data_as_team_rows(period.start, period.end)
        report = _get_team_report(all_reports, self.team)

        assert report.recording_count_in_period == 6
        assert report.mobile_recording_count_in_period == 0
        assert report.zero_duration_recording_count_in_period == 0

        org_reports: dict[str, OrgReport] = {}
        _add_team_report_to_org_reports(org_reports, self.team, report, period.start)

        assert org_reports[str(self.organization.id)].recording_count_in_period == 6
        assert org_reports[str(self.organization.id)].mobile_recording_count_in_period == 0
        assert org_reports[str(self.organization.id)].mobile_billable_recording_count_in_period == 0

    @also_test_with_materialized_columns(event_properties=["$lib", "$exception_values"], verify_no_jsonextract=False)
    def test_usage_report_replay_with_zero_duration(self) -> None:
        _setup_replay_data(self.team.pk, include_mobile_replay=False, include_zero_duration=True)

        period = get_previous_day()

        all_reports = _get_all_usage_data_as_team_rows(period.start, period.end)
        report = _get_team_report(all_reports, self.team)

        assert report.recording_count_in_period == 6
        assert report.mobile_recording_count_in_period == 0
        assert report.zero_duration_recording_count_in_period == 1

        org_reports: dict[str, OrgReport] = {}
        _add_team_report_to_org_reports(org_reports, self.team, report, period.start)

        assert org_reports[str(self.organization.id)].recording_count_in_period == 6
        assert org_reports[str(self.organization.id)].mobile_recording_count_in_period == 0
        assert org_reports[str(self.organization.id)].mobile_billable_recording_count_in_period == 0
        assert org_reports[str(self.organization.id)].zero_duration_recording_count_in_period == 1

    @also_test_with_materialized_columns(event_properties=["$lib", "$exception_values"], verify_no_jsonextract=False)
    def test_usage_report_replay_with_mobile(self) -> None:
        _setup_replay_data(self.team.pk, include_mobile_replay=True)

        period = get_previous_day()

        all_reports = _get_all_usage_data_as_team_rows(period.start, period.end)
        report = _get_team_report(all_reports, self.team)

        # but we do split them out of the daily usage since that field is used
        assert report.recording_count_in_period == 5
        assert report.mobile_recording_count_in_period == 1
        # Reports no library at all, and still bills: the client decides what to send here.
        assert report.mobile_billable_recording_count_in_period == 1
        org_reports: dict[str, OrgReport] = {}
        _add_team_report_to_org_reports(org_reports, self.team, report, period.start)

        assert org_reports[str(self.organization.id)].recording_count_in_period == 5
        assert org_reports[str(self.organization.id)].mobile_recording_count_in_period == 1
        assert org_reports[str(self.organization.id)].mobile_billable_recording_count_in_period == 1

    @also_test_with_materialized_columns(event_properties=["$lib", "$exception_values"], verify_no_jsonextract=False)
    def test_usage_report_replay_with_billable_mobile(self) -> None:
        _setup_replay_data(self.team.pk, include_mobile_replay=True)

        # Create additional mobile replay data with proper libraries
        timestamp = now() - relativedelta(hours=12)
        produce_replay_summary(
            team_id=self.team.pk,
            session_id="billable-mobile-ios",
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp,
            snapshot_source="mobile",
            snapshot_library="posthog-ios",
        )
        produce_replay_summary(
            team_id=self.team.pk,
            session_id="billable-mobile-android",
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp,
            snapshot_source="mobile",
            snapshot_library="posthog-android",
        )
        # This will be ignored
        produce_replay_summary(
            team_id=self.team.pk,
            session_id="billable-mobile-unknown-library",
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp,
            snapshot_source="mobile",
            snapshot_library="unknown-library",
        )

        period = get_previous_day()

        all_reports = _get_all_usage_data_as_team_rows(period.start, period.end)
        report = _get_team_report(all_reports, self.team)

        assert report.recording_count_in_period == 5  # web recordings
        assert report.mobile_recording_count_in_period == 4
        # All four bill, the one naming a library we do not ship included: `$lib` is whatever the
        # caller sent, so letting it decide leaves a session no meter charges for.
        assert report.mobile_billable_recording_count_in_period == 4

        org_reports: dict[str, OrgReport] = {}
        _add_team_report_to_org_reports(org_reports, self.team, report, period.start)

        assert org_reports[str(self.organization.id)].recording_count_in_period == 5
        assert org_reports[str(self.organization.id)].mobile_recording_count_in_period == 4
        assert org_reports[str(self.organization.id)].mobile_billable_recording_count_in_period == 4

    @also_test_with_materialized_columns(event_properties=["$lib", "$exception_values"], verify_no_jsonextract=False)
    def test_usage_report_replay_bills_every_recording_exactly_once(self) -> None:
        # `$snapshot_source` and `$lib` arrive from the client and are never validated, so the two
        # billed meters have to partition every recording between them. A combination that matched
        # neither would be a recording anyone could ask for and not be charged for.
        crafted = [
            ("plain-web", "web", "web"),
            ("mobile-shipped-sdk", "mobile", "posthog-ios"),
            ("mobile-unshipped-sdk", "mobile", "posthog-unity"),
            ("mobile-invented-sdk", "mobile", "not-a-real-sdk"),
            ("invented-source", "not-a-real-source", "web"),
        ]
        timestamp = now() - relativedelta(hours=12)
        for session_id, snapshot_source, snapshot_library in crafted:
            produce_replay_summary(
                team_id=self.team.pk,
                session_id=session_id,
                distinct_id=str(uuid4()),
                first_timestamp=timestamp,
                last_timestamp=timestamp + timedelta(seconds=1),
                snapshot_source=snapshot_source,
                snapshot_library=snapshot_library,
                size=10,
            )

        period = get_previous_day()
        report = _get_team_report(_get_all_usage_data_as_team_rows(period.start, period.end), self.team)

        billed = report.recording_count_in_period + report.mobile_billable_recording_count_in_period
        assert billed == len(crafted)

    @also_test_with_materialized_columns(event_properties=["$lib", "$exception_values"], verify_no_jsonextract=False)
    def test_usage_report_replay_excludes_deleted_recordings(self) -> None:
        timestamp = now() - relativedelta(hours=12)

        # 2 normal web recordings
        for i in range(1, 3):
            produce_replay_summary(
                team_id=self.team.pk,
                session_id=f"web-{i}",
                distinct_id=str(uuid4()),
                first_timestamp=timestamp,
                last_timestamp=timestamp + timedelta(seconds=1),
                size=10,
            )

        # 1 deleted web recording — should be excluded
        produce_replay_summary(
            team_id=self.team.pk,
            session_id="web-deleted",
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp + timedelta(seconds=1),
            size=10,
            is_deleted=True,
        )

        # 1 normal mobile recording
        produce_replay_summary(
            team_id=self.team.pk,
            session_id="mobile-normal",
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp + timedelta(seconds=1),
            snapshot_source="mobile",
            snapshot_library="posthog-ios",
            size=6,
        )

        # 1 deleted mobile recording — should be excluded
        produce_replay_summary(
            team_id=self.team.pk,
            session_id="mobile-deleted",
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp + timedelta(seconds=1),
            snapshot_source="mobile",
            snapshot_library="posthog-android",
            size=6,
            is_deleted=True,
        )

        # 1 deleted zero-duration recording — should be excluded
        produce_replay_summary(
            team_id=self.team.pk,
            session_id="zero-duration-deleted",
            distinct_id=str(uuid4()),
            first_timestamp=timestamp,
            last_timestamp=timestamp,
            is_deleted=True,
        )

        period = get_previous_day()

        all_reports = _get_all_usage_data_as_team_rows(period.start, period.end)
        report = _get_team_report(all_reports, self.team)

        assert report.recording_count_in_period == 2
        assert report.mobile_recording_count_in_period == 1
        assert report.mobile_billable_recording_count_in_period == 1
        assert report.zero_duration_recording_count_in_period == 0
        assert report.recording_bytes_in_period == 20  # 2 web * 10 bytes each


class TestHeatmapUsageReport(APIBaseTest, ClickhouseTestMixin, ClickhouseDestroyTablesMixin):
    def _create_heatmap(self, team_id: int, timestamp: datetime, count: int = 1, session_id: str | None = None) -> None:
        session_ids = [session_id] * count if session_id else [f"sess_{i}" for i in range(count)]
        rows = ", ".join(
            f"('{heatmap_session_id}', {team_id}, 'user_1', '{timestamp.strftime('%Y-%m-%d %H:%M:%S')}', "
            f"10, 20, 16, 100, 200, false, 'https://example.com', 'click')"
            for heatmap_session_id in session_ids
        )
        sync_execute(
            "INSERT INTO sharded_heatmaps "
            "(session_id, team_id, distinct_id, timestamp, x, y, scale_factor, "
            "viewport_width, viewport_height, pointer_target_fixed, current_url, type) VALUES " + rows
        )

    def test_heatmap_events_counted_per_team_within_period(self) -> None:
        period = get_previous_day()

        # 3 in-period interactions for our team, 1 the day before (out of period),
        # and 2 for another team — only the 3 in-period ones should be counted for our team.
        self._create_heatmap(
            self.team.pk,
            period.start + relativedelta(hours=1),
            count=3,
            session_id="shared_session",
        )
        self._create_heatmap(self.team.pk, period.start - relativedelta(hours=1), count=1)
        self._create_heatmap(self.team.pk + 1, period.start + relativedelta(hours=1), count=2)

        all_reports = _get_all_usage_data_as_team_rows(period.start, period.end)
        report = _get_team_report(all_reports, self.team)

        assert report.heatmap_events_count_in_period == 3

        org_reports: dict[str, OrgReport] = {}
        _add_team_report_to_org_reports(org_reports, self.team, report, period.start)
        assert org_reports[str(self.organization.id)].heatmap_events_count_in_period == 3


class TestHogQLUsageReport(APIBaseTest, ClickhouseTestMixin, ClickhouseDestroyTablesMixin):
    # @also_test_with_materialized_columns(event_properties=["$lib", "$exception_values"], verify_no_jsonextract=False)
    @pytest.mark.skip(reason="Skipping due to flakiness")
    def test_usage_report_hogql_queries(self) -> None:
        for _ in range(0, 100):
            _create_event(
                distinct_id="hello",
                event="$event1",
                properties={"$lib": "web"},
                timestamp=now() - relativedelta(hours=12),
                team=self.team,
            )
        flush_persons_and_events()
        sync_execute("SYSTEM FLUSH LOGS")
        sync_execute("TRUNCATE TABLE system.query_log")

        execute_hogql_query(
            query="select * from events limit 400",
            team=self.team,
            query_type="HogQLQuery",
        )
        EventsQueryRunner(query=EventsQuery(select=["event"], limit=50), team=self.team).calculate()
        sync_execute("SYSTEM FLUSH LOGS")

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_usage_data_as_team_rows(period.start, period.end)

        report = _get_team_report(all_reports, self.team)

        # Assertions depend on query log entries being available, which can be flaky in CI
        with self.retry_assertion():
            # We selected 400 rows, but still read 200 rows to return the query
            assert report.query_app_rows_read == 200
            assert report.query_app_bytes_read > 0
            # We selected 50 rows, but still read 100 rows to return the query
            assert report.event_explorer_app_rows_read == 100
            assert report.event_explorer_app_bytes_read > 0

            # Nothing was read via the API
            assert report.query_api_rows_read == 0
            assert report.event_explorer_api_rows_read == 0

    # @also_test_with_materialized_columns(event_properties=["$lib", "$exception_values"], verify_no_jsonextract=False)
    @pytest.mark.skip(reason="Skipping due to flakiness")
    def test_usage_report_api_queries(self) -> None:
        for _ in range(0, 100):
            _create_event(
                distinct_id="hello",
                event="$event1",
                properties={"$lib": "web"},
                timestamp=now() - relativedelta(hours=12),
                team=self.team,
            )
        flush_persons_and_events()
        sync_execute("SYSTEM FLUSH LOGS")
        sync_execute("TRUNCATE TABLE system.query_log")
        tag_queries(kind="request", id="1", access_method="personal_api_key", chargeable=1)

        execute_hogql_query(
            query="select * from events limit 400",
            team=self.team,
            query_type="HogQLQuery",
        )
        EventsQueryRunner(query=EventsQuery(select=["event"], limit=50), team=self.team).calculate()
        sync_execute("SYSTEM FLUSH LOGS")

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_usage_data_as_team_rows(period.start, period.end)

        report = _get_team_report(all_reports, self.team)

        # Assertions depend on query log entries being available, which can be flaky in CI
        with self.retry_assertion():
            # No queries were read via the app
            assert report.query_app_rows_read == 0
            assert report.query_app_bytes_read == 0
            assert report.event_explorer_app_rows_read == 0
            assert report.event_explorer_app_bytes_read == 0

            # Queries were read via the API
            assert report.query_api_rows_read == 200
            assert report.event_explorer_api_rows_read == 100
            assert report.api_queries_query_count == 2
            assert report.api_queries_bytes_read > 16000  # locally it's about 16753


class TestQueryUsageReportSQL:
    @patch("posthog.tasks.usage_report.sync_execute")
    def test_execute_split_query_splits_correctly(self, mock_sync_execute: MagicMock) -> None:
        team_id = 1
        begin = datetime(2023, 1, 1)
        end = datetime(2023, 1, 2)
        mock_sync_execute.side_effect = [[(team_id, 5)], [(team_id, 5)]]

        query_template = """
            SELECT team_id, count(1) as count
            FROM events
            WHERE timestamp BETWEEN %(begin)s AND %(end)s
            GROUP BY team_id
        """

        result = _execute_split_query(
            begin=begin,
            end=end,
            query_template=query_template,
            params={},
            num_splits=2,
        )

        assert mock_sync_execute.call_count == 2
        first_call_args = mock_sync_execute.call_args_list[0][0]
        first_call_kwargs = mock_sync_execute.call_args_list[0].kwargs
        assert first_call_args[1]["begin"] == begin
        assert first_call_kwargs["ch_user"] == ClickHouseUser.BILLING
        mid_point = begin + (end - begin) / 2
        assert first_call_args[1]["end"] == mid_point

        second_call_args = mock_sync_execute.call_args_list[1][0]
        second_call_kwargs = mock_sync_execute.call_args_list[1].kwargs
        assert second_call_args[1]["begin"] == mid_point
        assert second_call_kwargs["ch_user"] == ClickHouseUser.BILLING
        assert second_call_args[1]["end"] == end
        assert result == [(team_id, 10)]

    @patch("posthog.tasks.usage_report.sync_execute")
    def test_execute_split_query_with_custom_combiner(self, mock_sync_execute: MagicMock) -> None:
        team_id = 1
        begin = datetime(2023, 1, 1)
        end = datetime(2023, 1, 2)
        mock_sync_execute.side_effect = [
            [(team_id, "web_events", 3)],
            [(team_id, "web_events", 2), (team_id, "mobile_events", 1)],
        ]

        def custom_combiner(results_list: list) -> dict[str, list[tuple[int, int]]]:
            metrics: dict[str, dict[int, int]] = {
                "web_events": {},
                "mobile_events": {},
            }

            for results in results_list:
                for result_team_id, metric, count in results:
                    if result_team_id in metrics[metric]:
                        metrics[metric][result_team_id] += count
                    else:
                        metrics[metric][result_team_id] = count

            return {metric: list(team_counts.items()) for metric, team_counts in metrics.items()}

        query_template = """
            SELECT team_id, 'web_events' as metric, count(1) as count
            FROM events
            WHERE timestamp BETWEEN %(begin)s AND %(end)s
            GROUP BY team_id, metric
        """

        result = _execute_split_query(
            begin=begin,
            end=end,
            query_template=query_template,
            params={},
            num_splits=2,
            combine_results_func=custom_combiner,
        )

        assert result["web_events"] == [(team_id, 5)]
        assert result["mobile_events"] == [(team_id, 1)]

    @patch("posthog.tasks.usage_report.sync_execute", return_value=[(1, 100)])
    def test_get_teams_with_query_metric_uses_event_time_pruning_window(self, mock_sync_execute: MagicMock) -> None:
        begin = datetime(2026, 6, 15, tzinfo=tzutc())
        end = begin + timedelta(days=1)

        result = get_teams_with_query_metric(
            begin=begin,
            end=end,
            query_types=["EventsQuery"],
            access_method="personal_api_key",
            metric="read_bytes",
        )

        assert result == [(1, 100)]
        query = mock_sync_execute.call_args.args[0]
        params = mock_sync_execute.call_args.args[1]
        assert "AND event_time >= %(begin)s AND event_time < %(event_time_end)s" in query
        assert "AND query_start_time >= %(begin)s AND query_start_time < %(end)s" in query
        assert params["begin"] == begin
        assert params["end"] == end
        assert params["event_time_end"] == end + timedelta(hours=6)

    @patch("posthog.tasks.usage_report.use_new_events_schema", return_value=False)
    @patch("posthog.tasks.usage_report._execute_split_query")
    @patch("posthog.tasks.usage_report.sync_execute")
    @patch("posthog.tasks.usage_report.get_property_string_expr")
    def test_get_all_event_metrics_splits_ai_breakdown_out_of_main_scan(
        self,
        mock_get_property_string_expr: MagicMock,
        mock_sync_execute: MagicMock,
        mock_execute_split_query: MagicMock,
        _mock_use_new_events_schema: MagicMock,
    ) -> None:
        mock_get_property_string_expr.side_effect = itertools.chain(
            [("lib_expr", True), ("ai_lib_expr", True), ("interface_expr", True), ("mcp_lib_expr", True)],
            itertools.repeat(("mcp_property_expr", True)),
        )
        # 1st _execute_split_query call is the main per-$lib scan; 2nd is the AI sub-SDK rows
        # (team_id, $lib, $ai_lib, count) used to remove sub-SDK events from each parent metric.
        mock_execute_split_query.side_effect = [
            {
                "web_events": [(1, 5)],
                "node_events": [(1, 10)],
                "python_events": [(1, 7)],
                "node_mcp_events": [(1, 9)],
                "python_mcp_events": [(1, 6)],
                "kmp_events": [(1, 8)],
                "ruby_events": [(1, 2)],
                "dotnet_events": [(1, 5)],
                "openclaw_events": [],
                "opencode_events": [],
                "posthog_pi_events": [],
                "posthog_ai_events": [],
                "posthog_python_ai_events": [],
                "posthog_dotnet_ai_events": [],
            },
            [
                (1, "posthog-node", "posthog-ai", 2),
                (1, "posthog-node", "posthog-openclaw", 3),
                (1, "posthog-node", "posthog-opencode", 1),
                (1, "posthog-python", "posthog-ai", 4),
                (1, "posthog-dotnet", "posthog-ai", 1),
                (1, "posthog-aspnetcore", "posthog-ai", 2),
            ],
        ]
        mock_sync_execute.return_value = [(1, 4, 6, 7, 0, 0, 0, 0, 0, 2, 3, *(0,) * len(MCP_TOOL_CALL_QUALITY_METRICS))]
        begin = datetime(2026, 6, 15, tzinfo=tzutc())
        end = begin + timedelta(days=1)

        result = get_all_event_metrics_in_period(begin, end)

        # Main scan classifies by $lib only and never references $ai_lib, so it never reads properties.
        main_query = mock_execute_split_query.call_args_list[0].kwargs["query_template"]
        assert "PREWHERE timestamp >= %(begin)s AND timestamp < %(end)s" in main_query
        assert "event LIKE 'helicone%%'" in main_query
        assert "event LIKE 'traceloop%%'" in main_query
        assert "OR lib_expr IN (" in main_query
        assert "event = '$mcp_tool_call'" not in main_query
        assert "'posthog-node'" in main_query
        assert "'posthog-node-mcp'" in main_query
        assert "'posthog-python-mcp'" in main_query
        assert "'posthog-kmp'" in main_query
        assert "'posthog-rails'" in main_query
        assert "'posthog-aspnetcore'" in main_query
        assert "'posthog-rs'" in main_query
        assert "lib_expr = 'posthog-laravel', 'laravel_events'" in main_query
        assert "lib_expr = 'posthog-rs-ffi', 'rust_ffi_events'" in main_query
        assert "lib_expr = 'posthog-electron', 'electron_events'" in main_query
        assert (
            "startsWith(event, '$mcp_') AND lib_expr IN ('posthog-node', 'posthog-node-mcp'), 'node_mcp_events'"
            in main_query
        )
        assert (
            "startsWith(event, '$mcp_') AND lib_expr IN ('posthog-ruby', 'posthog-rails', 'posthog-ruby-mcp'), 'ruby_mcp_events'"
            in main_query
        )
        assert "lib_expr = 'posthog-node-mcp', 'node_events'" in main_query
        assert "lib_expr = 'posthog-rs-mcp', 'rust_events'" in main_query
        assert "lib_expr = 'posthog-godot', 'godot_events'" in main_query
        assert "lib_expr = 'posthog-unreal', 'unreal_events'" in main_query
        assert "ai_lib_expr" not in main_query
        assert "HAVING metric != 'other'" not in main_query
        assert mock_execute_split_query.call_args_list[0].kwargs["num_splits"] == 12

        # AI sub-SDK scan reads both library identities only for the $ai_* subset.
        ai_query = mock_execute_split_query.call_args_list[1].kwargs["query_template"]
        assert "startsWith(event, '$ai_')" in ai_query
        assert "lib_expr AS sdk_lib" in ai_query
        assert (
            "lib_expr IN ('posthog-node', 'posthog-node-mcp', 'posthog-python-mcp', 'posthog-python', 'posthog-dotnet', 'posthog-aspnetcore')"
            in ai_query
        )
        assert "ai_lib_expr IN (" in ai_query
        assert "GROUP BY team_id, sdk_lib, ai_lib" in ai_query
        assert "'posthog-ai'" in ai_query
        assert "'posthog-opencode'" in ai_query

        dedup_expression = "tuple(toDate(timestamp), event, cityHash64(distinct_id), cityHash64(uuid))"

        mcp_query = mock_sync_execute.call_args.args[0]
        assert dedup_expression in mcp_query
        assert "GROUP BY team_id" in mcp_query
        assert "FROM events" in mcp_query
        assert "interface_expr" in mcp_query
        assert "interface_expr" not in main_query
        assert mock_sync_execute.call_count == 1
        assert result["mcp_tool_call_events"] == [(1, 4)]
        assert result["web_mcp_events"] == [(1, 2)]

        # Subtract AI sub-SDK counts so each event belongs to one SDK metric.
        assert result["posthog_ai_events"] == [(1, 2)]
        assert result["posthog_python_ai_events"] == [(1, 4)]
        assert result["posthog_dotnet_ai_events"] == [(1, 3)]
        assert result["openclaw_events"] == [(1, 3)]
        assert result["opencode_events"] == [(1, 1)]
        assert result["node_events"] == [(1, 4)]
        assert result["python_events"] == [(1, 3)]
        assert result["node_mcp_events"] == [(1, 9)]
        assert result["python_mcp_events"] == [(1, 6)]
        assert result["kmp_events"] == [(1, 8)]
        assert result["ruby_events"] == [(1, 2)]
        assert result["dotnet_events"] == [(1, 2)]
        assert result["web_events"] == [(1, 2)]
        assert "web_mcp_raw_event_rows" not in result

        # New MCP Analytics metrics are merged straight into the returned dict.
        assert result["mcp_missing_capability_events"] == [(1, 6)]
        assert result["mcp_initialize_events"] == [(1, 7)]

    @patch("posthog.tasks.usage_report.get_property_string_expr", return_value=("lib_expr", {}))
    @patch("posthog.tasks.usage_report.use_new_events_schema", return_value=False)
    @patch("posthog.tasks.usage_report.sync_execute")
    def test_get_all_event_metrics_combines_sdk_counts(
        self, mock_sync_execute: MagicMock, _mock_schema: MagicMock, _mock_property: MagicMock
    ) -> None:
        sdk_metrics = [
            "rust_mcp_events",
            "go_mcp_events",
            "ruby_mcp_events",
            "godot_events",
            "unreal_events",
            "laravel_events",
            "rust_ffi_events",
            "electron_events",
        ]
        main_results = iter(
            [
                [(1, metric, 2 + index) for index, metric in enumerate(sdk_metrics)],
                [(1, metric, 3) for metric in sdk_metrics] + [(2, "godot_events", 7)],
            ]
        )

        def execute(query: str, *_args: object, **_kwargs: object) -> list[tuple[int, str, int]]:
            return next(main_results, []) if "multiIf(" in query else []

        mock_sync_execute.side_effect = execute
        begin = datetime(2026, 6, 15, tzinfo=tzutc())

        result = get_all_event_metrics_in_period(begin, begin + timedelta(days=1))

        for index, metric in enumerate(sdk_metrics):
            expected = {1: 5 + index, 2: 7} if metric == "godot_events" else {1: 5 + index}
            assert dict(result[metric]) == expected
        for metric in ["rust_events", "go_events", "ruby_events", "unity_events"]:
            assert result[metric] == []

        all_data: dict[str, dict[int, int]] = {}
        for spec in QUERY_INDEX.values():
            keys = spec.multi_keys_mapping.values() if spec.output == "multi" else [spec.name]
            all_data.update({key: {} for key in keys})
        for metric, key in QUERY_INDEX["all_event_metrics"].multi_keys_mapping.items():
            all_data[key] = dict(result[metric])
        for team_id in [1, 2]:
            report = _get_team_report(all_data, MagicMock(id=team_id))
            for metric in sdk_metrics:
                assert getattr(report, f"{metric}_count_in_period") == dict(result[metric]).get(team_id, 0)

    @patch("posthog.tasks.usage_report.events_read_table", return_value="events")
    @patch("posthog.tasks.usage_report.get_property_string_expr", return_value=("property_expr", {}))
    @patch("posthog.tasks.usage_report.use_new_events_schema", return_value=False)
    @patch("posthog.tasks.usage_report.sync_execute")
    def test_get_teams_with_ai_event_count_skips_sponsorship_query_without_verified_relays(
        self,
        mock_sync_execute: MagicMock,
        _mock_use_new_events_schema: MagicMock,
        _mock_get_property_string_expr: MagicMock,
        _mock_events_read_table: MagicMock,
    ) -> None:
        from posthog.tasks.usage_report import get_teams_with_ai_event_count_in_period

        begin = datetime(2026, 6, 15, tzinfo=tzutc())
        end = begin + timedelta(days=1)
        mock_sync_execute.return_value = [(1, 150, 0), (2, 20, 0)]

        result = get_teams_with_ai_event_count_in_period(begin, end)

        assert result == [(1, 150), (2, 20)]
        mock_sync_execute.assert_called_once()
        base_query = mock_sync_execute.call_args.args[0]
        assert "if(verified, property_expr, '') IN ('true', '1') AS relay" in base_query
        assert "max(relay) AS has_verified_relay" in base_query

    @patch("posthog.tasks.usage_report.events_read_table", return_value="events")
    @patch("posthog.tasks.usage_report.get_property_string_expr", return_value=("property_expr", {}))
    @patch("posthog.tasks.usage_report.use_new_events_schema", return_value=False)
    @patch("posthog.tasks.usage_report.sync_execute")
    def test_get_teams_with_ai_event_count_subtracts_bounded_gateway_sponsorship(
        self,
        mock_sync_execute: MagicMock,
        _mock_use_new_events_schema: MagicMock,
        _mock_get_property_string_expr: MagicMock,
        _mock_events_read_table: MagicMock,
    ) -> None:
        from posthog.tasks.usage_report import (
            GATEWAY_SPONSORED_EVALUATIONS_PER_TRACE,
            GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE,
            GATEWAY_SPONSORSHIP_BACKDATE,
            GATEWAY_SPONSORSHIP_LOOKAROUND,
            get_teams_with_ai_event_count_in_period,
        )

        begin = datetime(2026, 6, 15, tzinfo=tzutc())
        end = begin + timedelta(days=1)
        mock_sync_execute.side_effect = [[(1, 150, 1), (2, 20, 0)], [(1, 100)]]

        result = get_teams_with_ai_event_count_in_period(begin, end)

        assert result == [(1, 50), (2, 20)]
        assert mock_sync_execute.call_count == 2
        base_query = mock_sync_execute.call_args_list[0].args[0]
        sponsor_query = mock_sync_execute.call_args_list[1].args[0]
        sponsor_params = mock_sync_execute.call_args_list[1].args[1]
        assert "max(relay) AS has_verified_relay" in base_query
        assert "argMin(raw_trace_id, (raw_generation_timestamp, raw_trace_id)) AS trace_id" in sponsor_query
        assert "GROUP BY team_id, trace_id" in sponsor_query
        assert "PARTITION BY team_id, trace_id, allowance_kind" in sponsor_query
        assert "ARRAY JOIN [0, 1] AS allowance_kind" in sponsor_query
        assert "if(event = '$ai_evaluation', 1, 0) AS allowance_kind" in sponsor_query
        assert "sponsor_timestamp - toIntervalSecond(%(backdate_seconds)s)" in sponsor_query
        assert (
            "if(\n                                allowance_kind = 0,\n                                sponsor_timestamp"
            not in sponsor_query
        )
        assert sponsor_query.count("AND property_expr IN ('true', '1')") >= 3
        assert "AND property_expr NOT IN ('true', '1')" in sponsor_query
        assert "sum(balance_delta) OVER" in sponsor_query
        assert "min(cumulative_balance) OVER" in sponsor_query
        assert "cumulative_balance >= least(ifNull(previous_minimum, 0), 0)" in sponsor_query
        assert "UNION ALL" in sponsor_query
        assert sponsor_query.count("team_id IN %(relayed_team_ids)s") == 2
        assert sponsor_params["trace_allowance"] == GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE
        assert sponsor_params["evaluation_allowance"] == GATEWAY_SPONSORED_EVALUATIONS_PER_TRACE
        assert sponsor_params["backdate_seconds"] == int(GATEWAY_SPONSORSHIP_BACKDATE.total_seconds())
        assert sponsor_params["relayed_team_ids"] == [1]
        assert sponsor_params["sponsor_begin"] == begin - GATEWAY_SPONSORSHIP_LOOKAROUND
        assert sponsor_params["relay_begin"] == begin - GATEWAY_SPONSORSHIP_LOOKAROUND - GATEWAY_SPONSORSHIP_BACKDATE
        assert sponsor_params["sponsor_end"] == end + GATEWAY_SPONSORSHIP_LOOKAROUND


class _ThreeOrgUsageReportTest(ClickhouseDestroyTablesMixin, TestCase, ClickhouseTestMixin):
    clickhouse_reset_materialized_event_properties = ("$exception_values",)

    def setUp(self) -> None:
        Team.objects.all().delete()
        return super().setUp()

    def _setup_teams(self) -> None:
        self.analytics_org = Organization.objects.create(name="PostHog")
        self.org_1 = Organization.objects.create(name="Org 1")
        self.org_2 = Organization.objects.create(name="Org 2")

        self.analytics_team = Team.objects.create(pk=2, organization=self.analytics_org, name="Analytics")

        self.org_1_team_1 = Team.objects.create(pk=3, organization=self.org_1, name="Team 1 org 1")
        self.org_1_team_2 = Team.objects.create(pk=4, organization=self.org_1, name="Team 2 org 1")
        self.org_2_team_3 = Team.objects.create(pk=5, organization=self.org_2, name="Team 3 org 2")


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestFeatureFlagsUsageReport(_ThreeOrgUsageReportTest):
    @snapshot_clickhouse_queries
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_usage_report_decide_requests(self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock) -> None:
        self._setup_teams()
        for i in range(10):
            _create_event(
                distinct_id="3",
                event="decide usage",
                properties={"count": 10, "token": "correct"},
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )

        for i in range(5):
            _create_event(
                distinct_id="4",
                event="decide usage",
                properties={"count": 1, "token": "correct"},
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )
            _create_event(
                distinct_id="4",
                event="decide usage",
                properties={"count": 100, "token": "wrong"},
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )

        for i in range(7):
            _create_event(
                distinct_id="5",
                event="decide usage",
                properties={"count": 100},
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )

        # some out of range events
        _create_event(
            distinct_id="3",
            event="decide usage",
            properties={"count": 20000, "token": "correct"},
            timestamp=now() - relativedelta(days=20),
            team=self.analytics_team,
        )
        flush_persons_and_events()

        with self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="correct"):
            period = get_previous_day(at=now() + relativedelta(days=1))
            all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )
        assert org_1_report["organization_name"] == "Org 1"
        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["decide_requests_count_in_period"] == 11
        assert org_1_report["billable_feature_flag_requests_count_in_period"] == 11
        assert org_1_report["teams"]["3"]["decide_requests_count_in_period"] == 10
        assert org_1_report["teams"]["3"]["billable_feature_flag_requests_count_in_period"] == 10
        assert org_1_report["teams"]["4"]["decide_requests_count_in_period"] == 1
        assert org_1_report["teams"]["4"]["billable_feature_flag_requests_count_in_period"] == 1

        # because of wrong token, Org 2 has no decide counts.
        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["decide_requests_count_in_period"] == 0
        assert org_2_report["billable_feature_flag_requests_count_in_period"] == 0
        assert org_2_report["teams"]["5"]["decide_requests_count_in_period"] == 0
        assert org_2_report["teams"]["5"]["billable_feature_flag_requests_count_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_usage_report_local_evaluation_requests(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()
        for i in range(10):
            _create_event(
                distinct_id="3",
                event="local evaluation usage",
                properties={"count": 10, "token": "correct"},
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )

        _create_event(
            distinct_id="3",
            event="local evaluation not modified usage",
            properties={"count": 5, "token": "correct"},
            timestamp=now(),
            team=self.analytics_team,
        )

        for i in range(5):
            _create_event(
                distinct_id="4",
                event="local evaluation usage",
                properties={"count": 1, "token": "correct"},
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )
            _create_event(
                distinct_id="4",
                event="local evaluation usage",
                properties={"count": 100, "token": "wrong"},
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )

        for i in range(7):
            _create_event(
                distinct_id="5",
                event="local evaluation usage",
                properties={"count": 100},
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )

        # some out of range events
        _create_event(
            distinct_id="3",
            event="local evaluation usage",
            properties={"count": 20000, "token": "correct"},
            timestamp=now() - relativedelta(days=20),
            team=self.analytics_team,
        )
        flush_persons_and_events()

        with self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="correct"):
            period = get_previous_day(at=now() + relativedelta(days=1))
            all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )
        assert org_1_report["organization_name"] == "Org 1"
        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["local_evaluation_requests_count_in_period"] == 11
        assert org_1_report["local_evaluation_not_modified_requests_count_in_period"] == 5
        assert org_1_report["decide_requests_count_in_period"] == 0
        assert org_1_report["billable_feature_flag_requests_count_in_period"] == 115
        assert org_1_report["teams"]["3"]["local_evaluation_requests_count_in_period"] == 10
        assert org_1_report["teams"]["3"]["local_evaluation_not_modified_requests_count_in_period"] == 5
        assert org_1_report["teams"]["4"]["local_evaluation_requests_count_in_period"] == 1
        assert org_1_report["teams"]["3"]["billable_feature_flag_requests_count_in_period"] == 105
        assert org_1_report["teams"]["4"]["billable_feature_flag_requests_count_in_period"] == 10

        # because of wrong token, Org 2 has no decide counts.
        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["local_evaluation_requests_count_in_period"] == 0
        assert org_1_report["decide_requests_count_in_period"] == 0
        assert org_2_report["billable_feature_flag_requests_count_in_period"] == 0
        assert org_2_report["teams"]["5"]["local_evaluation_requests_count_in_period"] == 0
        assert org_2_report["teams"]["5"]["billable_feature_flag_requests_count_in_period"] == 0

        with self.settings(DECIDE_BILLING_ANALYTICS_TOKEN="correct"):
            for counter, expected in (
                (UsageCounter.FEATURE_FLAG_REQUESTS, {}),
                (UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_REQUESTS, {3: 10, 4: 1}),
            ):
                query = cast(UsageCounterQuery, QUERY_INDEX[counter].fn)
                assert {int(team_id): count for team_id, count in query(period.start, period.end)} == expected

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_active_hog_destinations_and_transformations_per_team(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction, HogFunctionType

        self._setup_teams()

        # Team 1: 2 active destinations, 1 active transformation
        HogFunction.objects.create(
            team=self.org_1_team_1,
            type=HogFunctionType.DESTINATION,
            enabled=True,
            deleted=False,
            name="Dest 1",
        )
        HogFunction.objects.create(
            team=self.org_1_team_1,
            type=HogFunctionType.DESTINATION,
            enabled=True,
            deleted=False,
            name="Dest 2",
        )
        HogFunction.objects.create(
            team=self.org_1_team_1,
            type=HogFunctionType.TRANSFORMATION,
            enabled=True,
            deleted=False,
            name="Trans 1",
        )
        # Team 2: 1 active destination, 2 active transformations
        HogFunction.objects.create(
            team=self.org_1_team_2,
            type=HogFunctionType.DESTINATION,
            enabled=True,
            deleted=False,
            name="Dest 3",
        )
        HogFunction.objects.create(
            team=self.org_1_team_2,
            type=HogFunctionType.TRANSFORMATION,
            enabled=True,
            deleted=False,
            name="Trans 2",
        )
        HogFunction.objects.create(
            team=self.org_1_team_2,
            type=HogFunctionType.TRANSFORMATION,
            enabled=True,
            deleted=False,
            name="Trans 3",
        )
        # Add some inactive/deleted ones (should not be counted)
        HogFunction.objects.create(
            team=self.org_1_team_1,
            type=HogFunctionType.DESTINATION,
            enabled=False,
            deleted=False,
            name="Inactive Dest",
        )
        HogFunction.objects.create(
            team=self.org_1_team_2,
            type=HogFunctionType.TRANSFORMATION,
            enabled=True,
            deleted=True,
            name="Deleted Trans",
        )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)
        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["teams"][str(self.org_1_team_1.id)]["active_hog_destinations_in_period"] == 2
        assert org_1_report["teams"][str(self.org_1_team_1.id)]["active_hog_transformations_in_period"] == 1
        assert org_1_report["teams"][str(self.org_1_team_2.id)]["active_hog_destinations_in_period"] == 1
        assert org_1_report["teams"][str(self.org_1_team_2.id)]["active_hog_transformations_in_period"] == 2


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestSurveysUsageReport(_ThreeOrgUsageReportTest):
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_usage_report_survey_responses(self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock) -> None:
        self._setup_teams()
        for i in range(10):
            _create_event(
                distinct_id="3",
                event="survey sent",
                properties={
                    "$survey_id": "seeeep-o12-as124",
                    "$survey_response": "correct",
                },
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )

        for i in range(5):
            _create_event(
                distinct_id="4",
                event="survey sent",
                properties={
                    "$survey_id": "see22eep-o12-as124",
                    "$survey_response": "correct",
                },
                timestamp=now() - relativedelta(hours=i),
                team=self.org_1_team_1,
            )
            _create_event(
                distinct_id="4",
                event="survey sent",
                properties={"count": 100, "token": "wrong"},
                timestamp=now() - relativedelta(hours=i),
                team=self.org_1_team_2,
            )

        for i in range(7):
            _create_event(
                distinct_id="5",
                event="survey sent",
                properties={"count": 100},
                timestamp=now() - relativedelta(hours=i),
                team=self.org_2_team_3,
            )

        # some out of range events
        _create_event(
            distinct_id="3",
            event="survey sent",
            properties={"count": 20000, "token": "correct"},
            timestamp=now() - relativedelta(days=20),
            team=self.analytics_team,
        )
        flush_persons_and_events()

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )
        assert org_1_report["organization_name"] == "Org 1"
        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["survey_responses_count_in_period"] == 2
        assert org_1_report["teams"]["3"]["survey_responses_count_in_period"] == 1
        assert org_1_report["teams"]["4"]["survey_responses_count_in_period"] == 1

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["decide_requests_count_in_period"] == 0
        assert org_2_report["survey_responses_count_in_period"] == 1
        assert org_2_report["teams"]["5"]["survey_responses_count_in_period"] == 1

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_survey_events_are_not_double_charged(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()
        for i in range(5):
            _create_event(
                distinct_id="4",
                event="survey sent",
                properties={
                    "$survey_id": "see22eep-o12-as124",
                    "$survey_response": "correct",
                },
                timestamp=now() - relativedelta(hours=i),
                team=self.org_1_team_1,
            )
            _create_event(
                distinct_id="4",
                event="survey shown",
                timestamp=now() - relativedelta(hours=i),
                team=self.org_1_team_1,
            )
            _create_event(
                distinct_id="4",
                event="survey dismissed",
                timestamp=now() - relativedelta(hours=i),
                team=self.org_1_team_1,
            )
        flush_persons_and_events()
        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)
        report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )
        assert report["organization_name"] == "Org 1"
        assert report["event_count_in_period"] == 0


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestCaptureReportGroupProperties(ClickhouseDestroyTablesMixin, TestCase, ClickhouseTestMixin):
    def setUp(self) -> None:
        Team.objects.all().delete()
        return super().setUp()

    # `sends_logs_or_traces` targets the metrics experiment, so a quiet day must not unset it.
    @parameterized.expand(
        [
            ("no_logs_or_traces", {}, {}),
            ("sends_logs", {"logs_records_in_period": 12}, {"sends_logs_or_traces": True}),
            ("sends_traces", {"apm_tracing_spans_in_period": 40}, {"sends_logs_or_traces": True}),
        ]
    )
    @patch("posthog.tasks.usage_report.get_ph_client")
    def test_capture_report_sets_org_group_properties(
        self, _name: str, telemetry: dict, expected_telemetry_properties: dict, mock_client: MagicMock
    ) -> None:
        from posthog.tasks.usage_report import capture_report

        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog

        org = Organization.objects.create(name="Test Org")

        full_report_dict = {
            "organization_user_count": 5,
            "team_count": 2,
            "dashboard_count": 3,
            "ff_count": 1,
            "survey_count": 2,
            "logs_records_in_period": 0,
            "apm_tracing_spans_in_period": 0,
            **telemetry,
        }

        capture_report(
            organization_id=str(org.id),
            full_report_dict=full_report_dict,
        )

        mock_posthog.group_identify.assert_called_once_with(
            group_type="organization",
            group_key=str(org.id),
            properties={
                "member_count": 5,
                "project_count": 2,
                "dashboard_count": 3,
                "ff_count": 1,
                "survey_count": 2,
                **expected_telemetry_properties,
            },
        )


class TestTrimOversizeUsageReportPayload(SimpleTestCase):
    @parameterized.expand(
        [
            ("under_limit", 2, False),
            ("over_limit", 600, True),
        ]
    )
    def test_trims_teams_only_when_over_limit(self, _name: str, team_count: int, expect_trimmed: bool) -> None:
        from posthog.tasks.usage_report import MAX_USAGE_REPORT_PAYLOAD_BYTES, _trim_oversize_usage_report_payload

        # `team_count` drives the serialized size across the threshold; the org-level totals stay realistic.
        per_team_counters = {f"counter_{i}": 12345 for i in range(80)}
        teams = {str(team_id): per_team_counters for team_id in range(team_count)}
        report = {
            "team_count": team_count,
            "event_count_in_period": 7_777,
            "organization_name": "Big Customer",
            "teams": teams,
        }
        assert (len(json.dumps(report, default=str)) > MAX_USAGE_REPORT_PAYLOAD_BYTES) is expect_trimmed

        result = _trim_oversize_usage_report_payload(report)

        if not expect_trimmed:
            assert result is report
            return

        assert result is not report  # Original kept intact for the SQS path.
        assert report["teams"] == teams
        assert result["teams"] == {}
        assert result["teams_omitted_due_to_size"] is True
        assert result["team_count"] == team_count
        assert result["event_count_in_period"] == 7_777
        assert result["organization_name"] == "Big Customer"
        assert len(json.dumps(result, default=str)) <= MAX_USAGE_REPORT_PAYLOAD_BYTES


class TestHasNonZeroUsage(SimpleTestCase):
    def _zeroed_counters(self) -> UsageReportCounters:
        zero_values: dict[str, Any] = {}
        for field in dataclasses.fields(UsageReportCounters):
            zero_values[field.name] = 0.0 if field.type is float else 0
        return UsageReportCounters(**zero_values)

    @parameterized.expand(
        [
            ("empty", None),
            ("events", "event_count_in_period"),
            ("mcp_events", "mcp_event_count_in_period"),
            ("local_evaluation_not_modified", "local_evaluation_not_modified_requests_count_in_period"),
            ("business_knowledge_chunks", "business_knowledge_chunks_in_period"),
            ("business_knowledge_queries", "business_knowledge_queries_in_period"),
            ("logs_bytes", "logs_bytes_in_period"),
            ("logs_retention_mb_days", "logs_retention_mb_days_in_period"),
            ("signals_credits", "signals_credits_used_in_period"),
            ("posthog_code_credits", "posthog_code_credits_used_in_period"),
        ]
    )
    def test_has_non_zero_usage(self, _name: str, non_zero_field: str | None) -> None:
        report = self._zeroed_counters()
        if non_zero_field is None:
            assert has_non_zero_usage(report) is False
            return

        setattr(report, non_zero_field, 1)
        assert has_non_zero_usage(report) is True


ORG_FLAGGED = "0190b3a1-1111-7000-8000-000000000001"
ORG_UNFLAGGED = "0190b3a1-2222-7000-8000-000000000002"
ORG_WITHOUT_ROWS = "0190b3a1-3333-7000-8000-000000000003"
AI_GATEWAY_DAY = get_previous_day(at=datetime(2026, 11, 5, 3, 45, tzinfo=UTC))


def _gateway_row(
    org_id: str,
    product: str,
    *,
    interval_start: str = "2026-11-04T00:00:00Z",
    credit_paid: int = 0,
    overage: int = 0,
    free: int = 0,
) -> dict[str, Any]:
    return {
        "org_id": org_id,
        "product": product,
        "interval_start": interval_start,
        "credit_paid_micros": credit_paid,
        "overage_micros": overage,
        "free_micros": free,
    }


def _gateway_response(
    rows: list[dict[str, Any]], *, final_through: str = "2026-11-05T00:05:00Z", status: int = 200
) -> httpx.Response:
    body = {"interval": "day", "final_through": final_through, "usage": rows, "next_cursor": None}
    return httpx.Response(status, json=body, request=httpx.Request("GET", "http://gw"))


def _ai_prepaid_credits_for(*organization_ids: str) -> Any:
    def feature_enabled(flag: str, distinct_id: str, **_kwargs: Any) -> bool:
        return flag == AI_PREPAID_CREDITS_FLAG and distinct_id in organization_ids

    return feature_enabled


@override_settings(AI_GATEWAY_INTERNAL_URL="http://gw", AI_GATEWAY_INTERNAL_TOKEN="tok")
class TestAIGatewayUsage(SimpleTestCase):
    def _org_report(self, organization_id: str, **counters: int) -> OrgReport:
        zeroed: dict[str, Any] = {field.name: 0 for field in dataclasses.fields(UsageReportCounters)}
        return OrgReport(
            date="2026-11-04",
            organization_id=organization_id,
            organization_name="org",
            organization_created_at="2024-01-01T00:00:00+00:00",
            organization_user_count=1,
            team_count=1,
            teams={},
            **{**zeroed, **counters},
        )

    def _serialized(self, reports: dict[str, OrgReport]) -> dict[str, dict[str, Any]]:
        metadata = InstanceMetadata(
            deployment_infrastructure="test",
            realm="cloud",
            period={
                "start_inclusive": AI_GATEWAY_DAY.start.isoformat(),
                "end_inclusive": AI_GATEWAY_DAY.end.isoformat(),
            },
            site_url="https://us.posthog.com",
            product="cloud",
            helm=None,
            clickhouse_version=None,
            users_who_logged_in=None,
            users_who_logged_in_count=None,
            users_who_signed_up=None,
            users_who_signed_up_count=None,
            table_sizes=None,
            plugins_installed=None,
            plugins_enabled=None,
            instance_tag="test",
        )
        return {org_id: serialize_full_org_report(report, metadata) for org_id, report in reports.items()}

    def test_flagged_organization_gets_all_nine_keys_and_unknown_products_are_skipped(self) -> None:
        reports = {org_id: self._org_report(org_id) for org_id in (ORG_FLAGGED, ORG_UNFLAGGED, ORG_WITHOUT_ROWS)}
        rows = [
            _gateway_row(ORG_FLAGGED, "posthog_ai", credit_paid=12_000_000, overage=250),
            _gateway_row(ORG_FLAGGED, "posthog_code", credit_paid=999, overage=999, free=999),
            _gateway_row(ORG_FLAGGED, "replay_vision", free=40_000),
            _gateway_row(ORG_UNFLAGGED, "posthog_ai", credit_paid=5),
        ]

        with (
            patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_gateway_response(rows)),
            patch(
                "posthog.tasks.usage_report.posthoganalytics.feature_enabled",
                side_effect=_ai_prepaid_credits_for(ORG_FLAGGED),
            ) as mock_flag,
        ):
            add_ai_gateway_usage(reports, AI_GATEWAY_DAY)

        serialized = self._serialized(reports)
        assert {key: serialized[ORG_FLAGGED][key] for key in AI_GATEWAY_USAGE_KEYS} == {
            "posthog_ai_credit_paid_micros_in_period": 12_000_000,
            "posthog_ai_overage_micros_in_period": 250,
            "posthog_ai_free_micros_in_period": 0,
            "inbox_usage_credit_paid_micros_in_period": 0,
            "inbox_usage_overage_micros_in_period": 0,
            "inbox_usage_free_micros_in_period": 0,
            "replay_vision_credit_paid_micros_in_period": 0,
            "replay_vision_overage_micros_in_period": 0,
            "replay_vision_free_micros_in_period": 40_000,
        }
        for org_id in (ORG_UNFLAGGED, ORG_WITHOUT_ROWS):
            assert not set(AI_GATEWAY_USAGE_KEYS) & serialized[org_id].keys()
        assert {call.args[1] for call in mock_flag.call_args_list} == {ORG_FLAGGED, ORG_UNFLAGGED}

    @parameterized.expand(
        [
            ("flag_off", _gateway_response([_gateway_row(ORG_FLAGGED, "posthog_ai", free=1)]), frozenset(), False),
            (
                "day_not_final",
                _gateway_response(
                    [_gateway_row(ORG_FLAGGED, "posthog_ai", free=1)], final_through="2026-11-04T23:59:00Z"
                ),
                frozenset({ORG_FLAGGED}),
                False,
            ),
            ("route_not_found", _gateway_response([], status=404), frozenset({ORG_FLAGGED}), False),
            ("gateway_not_configured", None, frozenset({ORG_FLAGGED}), False),
            ("gateway_error", _gateway_response([], status=500), frozenset({ORG_FLAGGED}), True),
            ("timeout", httpx.ReadTimeout("timed out"), frozenset({ORG_FLAGGED}), True),
        ]
    )
    def test_report_goes_out_unchanged_without_the_keys(
        self,
        _name: str,
        gateway_answer: httpx.Response | Exception | None,
        flagged: frozenset[str],
        expect_error_event: bool,
    ) -> None:
        reports = {ORG_FLAGGED: self._org_report(ORG_FLAGGED, event_count_in_period=3)}
        before = self._serialized(reports)

        with (
            self.settings(AI_GATEWAY_INTERNAL_URL="" if gateway_answer is None else "http://gw"),
            patch("posthog.llm.gateway_internal_client.httpx.get", side_effect=[gateway_answer]) as mock_get,
            patch(
                "posthog.tasks.usage_report.posthoganalytics.feature_enabled",
                side_effect=_ai_prepaid_credits_for(*flagged),
            ),
            patch("posthog.tasks.usage_report.capture_exception") as mock_capture_exception,
        ):
            add_ai_gateway_usage(reports, AI_GATEWAY_DAY)

        assert self._serialized(reports) == before
        assert mock_get.called is (gateway_answer is not None)
        assert mock_capture_exception.called is expect_error_event

    def test_gateway_usage_alone_counts_as_usage(self) -> None:
        reports = {ORG_FLAGGED: self._org_report(ORG_FLAGGED)}
        assert has_non_zero_usage(reports[ORG_FLAGGED]) is False

        with (
            patch(
                "posthog.llm.gateway_internal_client.httpx.get",
                return_value=_gateway_response([_gateway_row(ORG_FLAGGED, "inbox_usage", free=1)]),
            ),
            patch(
                "posthog.tasks.usage_report.posthoganalytics.feature_enabled",
                side_effect=_ai_prepaid_credits_for(ORG_FLAGGED),
            ),
        ):
            add_ai_gateway_usage(reports, AI_GATEWAY_DAY)

        assert has_non_zero_usage(reports[ORG_FLAGGED]) is True


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestCaptureReportTrimsOversizePayload(TestCase):
    @patch("posthog.tasks.usage_report.get_ph_client")
    def test_capture_report_drops_teams_when_payload_too_large(self, mock_client: MagicMock) -> None:
        from posthog.tasks.usage_report import MAX_USAGE_REPORT_PAYLOAD_BYTES, capture_report

        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog

        org = Organization.objects.create(name="Big Customer")

        per_team_counters = {f"counter_{i}": 12345 for i in range(80)}
        teams = {str(team_id): per_team_counters for team_id in range(600)}
        full_report_dict = {
            "team_count": len(teams),
            "event_count_in_period": 7_777,
            "organization_user_count": 1,
            "dashboard_count": 0,
            "ff_count": 0,
            "survey_count": 0,
            "teams": teams,
        }
        assert len(json.dumps(full_report_dict, default=str)) > MAX_USAGE_REPORT_PAYLOAD_BYTES

        capture_report(organization_id=str(org.id), full_report_dict=full_report_dict)

        capture_calls = [
            call
            for call in mock_posthog.capture.call_args_list
            if call.kwargs.get("event") == "organization usage report"
        ]
        assert len(capture_calls) == 1
        captured_properties = capture_calls[0].kwargs["properties"]
        assert captured_properties["teams"] == {}
        assert captured_properties["teams_omitted_due_to_size"] is True
        assert captured_properties["team_count"] == len(teams)
        assert captured_properties["event_count_in_period"] == 7_777
        assert len(json.dumps(captured_properties, default=str)) <= MAX_USAGE_REPORT_PAYLOAD_BYTES


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestExternalDataSyncUsageReport(_ThreeOrgUsageReportTest):
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_external_data_rows_synced_free_period_response(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        with time_machine.travel("2025-11-01T00:00:00Z", tick=False):
            self._setup_teams()

            source = ExternalDataSource.objects.create(
                team_id=3,
                source_id="source_id",
                connection_id="connection_id",
                status=ExternalDataSource.Status.COMPLETED,
                source_type=ExternalDataSourceType.STRIPE,
            )

            for _ in range(5):
                ExternalDataJob.objects.create(
                    team_id=3,
                    finished_at=now(),
                    rows_synced=10,
                    status=ExternalDataJob.Status.COMPLETED,
                    pipeline=source,
                    pipeline_version=ExternalDataJob.PipelineVersion.V1,
                )

            for _ in range(5):
                ExternalDataJob.objects.create(
                    team_id=4,
                    finished_at=now(),
                    rows_synced=10,
                    status=ExternalDataJob.Status.COMPLETED,
                    pipeline=source,
                    pipeline_version=ExternalDataJob.PipelineVersion.V1,
                )

            period = get_previous_day(at=now() + relativedelta(days=1))
            all_reports = _get_all_org_reports(period=period)

            assert len(all_reports) == 3

            org_1_report = _get_full_org_usage_report_as_dict(
                _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
            )

            org_2_report = _get_full_org_usage_report_as_dict(
                _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
            )

            assert org_1_report["organization_name"] == "Org 1"
            assert org_1_report["rows_synced_in_period"] == 0
            assert org_1_report["free_historical_rows_synced_in_period"] == 100

            assert org_1_report["teams"]["3"]["rows_synced_in_period"] == 0
            assert org_1_report["teams"]["3"]["free_historical_rows_synced_in_period"] == 50
            assert org_1_report["teams"]["4"]["rows_synced_in_period"] == 0
            assert org_1_report["teams"]["4"]["free_historical_rows_synced_in_period"] == 50

            assert org_2_report["organization_name"] == "Org 2"
            assert org_2_report["rows_synced_in_period"] == 0
            assert org_2_report["free_historical_rows_synced_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_external_data_rows_synced_after_free_period_response(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        with time_machine.travel("2025-10-30T00:00:00Z", tick=False):
            source_4 = ExternalDataSource.objects.create(
                team_id=4,
                source_id="source_id_2",
                connection_id="connection_id_2",
                status=ExternalDataSource.Status.COMPLETED,
                source_type=ExternalDataSourceType.STRIPE,
            )

        with time_machine.travel("2025-11-07T01:00:00Z", tick=False):
            source_3 = ExternalDataSource.objects.create(
                team_id=3,
                source_id="source_id",
                connection_id="connection_id",
                status=ExternalDataSource.Status.COMPLETED,
                source_type=ExternalDataSourceType.STRIPE,
            )

            for _ in range(5):
                ExternalDataJob.objects.create(
                    team_id=3,
                    finished_at=now(),
                    rows_synced=10,
                    status=ExternalDataJob.Status.COMPLETED,
                    pipeline=source_3,
                    pipeline_version=ExternalDataJob.PipelineVersion.V1,
                )

            for _ in range(5):
                ExternalDataJob.objects.create(
                    team_id=4,
                    finished_at=now(),
                    rows_synced=10,
                    status=ExternalDataJob.Status.COMPLETED,
                    pipeline=source_4,
                    pipeline_version=ExternalDataJob.PipelineVersion.V1,
                )

            period = get_previous_day(at=now() + relativedelta(days=1))
            all_reports = _get_all_org_reports(period=period)

            assert len(all_reports) == 3

            org_1_report = _get_full_org_usage_report_as_dict(
                _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
            )

            org_2_report = _get_full_org_usage_report_as_dict(
                _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
            )

            assert org_1_report["organization_name"] == "Org 1"
            assert org_1_report["rows_synced_in_period"] == 50
            assert org_1_report["free_historical_rows_synced_in_period"] == 50

            # Team 3 has a new pipeline (< 7 days old), gets free historical rows
            assert org_1_report["teams"]["3"]["rows_synced_in_period"] == 0
            assert org_1_report["teams"]["3"]["free_historical_rows_synced_in_period"] == 50

            # Team 4 is past free period
            assert org_1_report["teams"]["4"]["rows_synced_in_period"] == 50
            assert org_1_report["teams"]["4"]["free_historical_rows_synced_in_period"] == 0

            assert org_2_report["organization_name"] == "Org 2"
            assert org_2_report["rows_synced_in_period"] == 0
            assert org_2_report["free_historical_rows_synced_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_external_data_rows_synced_before_free_period_response(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        with time_machine.travel("2025-10-28T23:59:00Z", tick=False):
            self._setup_teams()

            source = ExternalDataSource.objects.create(
                team_id=3,
                source_id="source_id",
                connection_id="connection_id",
                status=ExternalDataSource.Status.COMPLETED,
                source_type=ExternalDataSourceType.STRIPE,
            )

            for _ in range(5):
                ExternalDataJob.objects.create(
                    team_id=3,
                    finished_at=now(),
                    rows_synced=10,
                    status=ExternalDataJob.Status.COMPLETED,
                    pipeline=source,
                    pipeline_version=ExternalDataJob.PipelineVersion.V1,
                )

            for _ in range(5):
                ExternalDataJob.objects.create(
                    team_id=4,
                    finished_at=now(),
                    rows_synced=10,
                    status=ExternalDataJob.Status.COMPLETED,
                    pipeline=source,
                    pipeline_version=ExternalDataJob.PipelineVersion.V1,
                )

            period = get_previous_day(at=now() + relativedelta(days=1))
            all_reports = _get_all_org_reports(period=period)

            assert len(all_reports) == 3

            org_1_report = _get_full_org_usage_report_as_dict(
                _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
            )

            org_2_report = _get_full_org_usage_report_as_dict(
                _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
            )

            assert org_1_report["organization_name"] == "Org 1"
            assert org_1_report["rows_synced_in_period"] == 100
            assert org_1_report["free_historical_rows_synced_in_period"] == 100

            assert org_1_report["teams"]["3"]["rows_synced_in_period"] == 50
            assert org_1_report["teams"]["3"]["free_historical_rows_synced_in_period"] == 50
            assert org_1_report["teams"]["4"]["rows_synced_in_period"] == 50
            assert org_1_report["teams"]["4"]["free_historical_rows_synced_in_period"] == 50

            assert org_2_report["organization_name"] == "Org 2"
            assert org_2_report["rows_synced_in_period"] == 0
            assert org_2_report["free_historical_rows_synced_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_external_data_rows_synced_response(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        source = ExternalDataSource.objects.create(
            team_id=3,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )

        for _ in range(5):
            ExternalDataJob.objects.create(
                team_id=3,
                finished_at=now(),
                rows_synced=10,
                status=ExternalDataJob.Status.COMPLETED,
                pipeline=source,
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

        for _ in range(5):
            ExternalDataJob.objects.create(
                team_id=4,
                finished_at=now(),
                rows_synced=10,
                status=ExternalDataJob.Status.COMPLETED,
                pipeline=source,
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["rows_synced_in_period"] == 100

        assert org_1_report["teams"]["3"]["rows_synced_in_period"] == 50
        assert org_1_report["teams"]["4"]["rows_synced_in_period"] == 50

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["rows_synced_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_external_data_free_historical_rows_synced_response(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        # Free historical rows
        free_source = ExternalDataSource.objects.create(
            team_id=3,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )

        for _ in range(5):
            ExternalDataJob.objects.create(
                team_id=3,
                finished_at=now(),
                rows_synced=10,
                status=ExternalDataJob.Status.COMPLETED,
                pipeline=free_source,
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

        # Non-free-historical rows
        non_free_source = ExternalDataSource.objects.create(
            team_id=3,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )
        non_free_source.created_at = now() - timedelta(days=21)
        non_free_source.save()

        for _ in range(5):
            ExternalDataJob.objects.create(
                team_id=3,
                finished_at=now(),
                rows_synced=10,
                status=ExternalDataJob.Status.COMPLETED,
                pipeline=non_free_source,
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["rows_synced_in_period"] == 100

        assert org_1_report["teams"]["3"]["rows_synced_in_period"] == 100
        assert org_1_report["teams"]["3"]["free_historical_rows_synced_in_period"] == 50

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["rows_synced_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_active_external_data_schemas_in_period(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        # created at doesn't matter. just what's running or completed at run time
        self._setup_teams()

        source = ExternalDataSource.objects.create(
            team_id=3,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )

        for _ in range(5):
            ExternalDataSchema.objects.create(
                team_id=3,
                status=ExternalDataSchema.Status.RUNNING,
                source=source,
            )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["active_external_data_schemas_in_period"] == 5

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["active_external_data_schemas_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_active_batch_exports_in_period(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        # created at doesn't matter. just what's running or completed at run time
        self._setup_teams()

        for team_id in (3, self.analytics_team.id):
            batch_exports_testing.create_batch_export(
                team_id,
                name="A batch export",
                destination_type=BatchExportDestinationType.AWS_S3,
                destination_config={"bucket_name": "my_production_s3_bucket"},
            )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["active_batch_exports_in_period"] == 1

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["active_batch_exports_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_batch_export_rows_exported_in_period(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        batch_export_id = batch_exports_testing.create_batch_export(
            3,
            name="Test export",
            destination_type=BatchExportDestinationType.AWS_S3,
            destination_config={"bucket_name": "test_bucket"},
            model=BatchExportModel.EVENTS,
        )
        on_demand_id = batch_exports_testing.create_batch_export_on_demand(
            3,
            destination_type=BatchExportDestinationType.FILE_DOWNLOAD,
            destination_config={"format": "Parquet"},
            model=BatchExportModel.EVENTS,
        )

        for parent_id, parent_on_demand_id in ((batch_export_id, None), (None, on_demand_id)):
            for i in range(3):
                batch_exports_testing.create_batch_export_run(
                    batch_export_id=parent_id,
                    on_demand_id=parent_on_demand_id,
                    data_interval_end=now() - timedelta(hours=i),
                    data_interval_start=now() - timedelta(hours=i + 1),
                    finished_at=now(),
                    status=BatchExportRunStatus.COMPLETED,
                    records_completed=100 * (i + 1),  # 100, 200, 300
                )

        # The HogQL model is free while it is in closed beta, so its rows are not counted.
        hogql_batch_export_id = batch_exports_testing.create_batch_export(
            3,
            name="Test HogQL export",
            destination_type=BatchExportDestinationType.AWS_S3,
            destination_config={"bucket_name": "test_bucket"},
            model=BatchExportModel.HOGQL,
        )
        hogql_on_demand_id = batch_exports_testing.create_batch_export_on_demand(
            3,
            destination_type=BatchExportDestinationType.FILE_DOWNLOAD,
            destination_config={"format": "Parquet"},
            model=BatchExportModel.HOGQL,
        )

        for parent_id, parent_on_demand_id in ((hogql_batch_export_id, None), (None, hogql_on_demand_id)):
            batch_exports_testing.create_batch_export_run(
                batch_export_id=parent_id,
                on_demand_id=parent_on_demand_id,
                data_interval_end=now(),
                data_interval_start=now() - timedelta(hours=1),
                finished_at=now(),
                status=BatchExportRunStatus.COMPLETED,
                records_completed=5000,
            )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["rows_exported_in_period"] == 1200
        assert org_1_report["teams"]["3"]["rows_exported_in_period"] == 1200

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_batch_export_rows_exported_in_period_excludes_workflows(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        batch_export_id = batch_exports_testing.create_batch_export(
            3,
            name="Test export",
            destination_type=BatchExportDestinationType.WORKFLOWS,
            destination_config={},
            model=BatchExportModel.EVENTS,
        )
        on_demand_id = batch_exports_testing.create_batch_export_on_demand(
            3,
            destination_type=BatchExportDestinationType.WORKFLOWS,
            destination_config={},
            model=BatchExportModel.EVENTS,
        )

        for parent_id, parent_on_demand_id in ((batch_export_id, None), (None, on_demand_id)):
            for i in range(3):
                batch_exports_testing.create_batch_export_run(
                    batch_export_id=parent_id,
                    on_demand_id=parent_on_demand_id,
                    data_interval_end=now() - timedelta(hours=i),
                    data_interval_start=now() - timedelta(hours=i + 1),
                    finished_at=now(),
                    status=BatchExportRunStatus.COMPLETED,
                    records_completed=100 * (i + 1),  # 100, 200, 300
                )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["rows_exported_in_period"] == 0
        assert org_1_report["teams"]["3"]["rows_exported_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_external_data_rows_synced_failed_jobs(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        source = ExternalDataSource.objects.create(
            team=self.analytics_team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )

        for _ in range(5):
            ExternalDataJob.objects.create(
                team_id=3,
                finished_at=now(),
                rows_synced=10,
                status=ExternalDataJob.Status.COMPLETED,
                pipeline=source,
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

        for _ in range(5):
            ExternalDataJob.objects.create(
                team_id=4,
                finished_at=now(),
                rows_synced=10,
                status=ExternalDataJob.Status.FAILED,
                pipeline=source,
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["rows_synced_in_period"] == 50

        assert org_1_report["teams"]["3"]["rows_synced_in_period"] == 50
        assert org_1_report["teams"]["4"]["rows_synced_in_period"] == 0

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["rows_synced_in_period"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_external_data_rows_synced_response_with_v2_jobs(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        source = ExternalDataSource.objects.create(
            team=self.analytics_team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )

        for _ in range(5):
            ExternalDataJob.objects.create(
                team_id=3,
                finished_at=now(),
                rows_synced=10,
                status=ExternalDataJob.Status.COMPLETED,
                pipeline=source,
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

        for _ in range(5):
            ExternalDataJob.objects.create(
                team_id=4,
                finished_at=now(),
                rows_synced=10,
                status=ExternalDataJob.Status.COMPLETED,
                pipeline=source,
                pipeline_version=ExternalDataJob.PipelineVersion.V2,
                billable=False,
            )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["rows_synced_in_period"] == 50

        assert org_1_report["teams"]["3"]["rows_synced_in_period"] == 50
        assert org_1_report["teams"]["4"]["rows_synced_in_period"] == 0  # V2 pipelines

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["rows_synced_in_period"] == 0


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestDWHStorageUsageReport(_ThreeOrgUsageReportTest):
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_data_in_s3_response(self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock) -> None:
        self._setup_teams()

        source = ExternalDataSource.objects.create(team_id=3, source_type="Stripe")

        for _ in range(5):
            DataWarehouseTable.objects.create(
                team_id=3,
                size_in_s3_mib=1,
                external_data_source_id=source.id,
            )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["dwh_tables_storage_in_s3_in_mib"] == 5.0

        assert org_1_report["teams"]["3"]["dwh_tables_storage_in_s3_in_mib"] == 5.0
        assert org_1_report["teams"]["3"]["dwh_total_storage_in_s3_in_mib"] == 5.0
        assert org_1_report["teams"]["3"]["dwh_mat_views_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_tables_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_total_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_mat_views_storage_in_s3_in_mib"] == 0

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["dwh_tables_storage_in_s3_in_mib"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_data_in_s3_response_with_deleted_tables(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        source = ExternalDataSource.objects.create(team_id=3, source_type="Stripe")

        for _ in range(5):
            DataWarehouseTable.objects.create(
                team_id=3,
                size_in_s3_mib=1,
                external_data_source_id=source.id,
            )

        DataWarehouseTable.objects.create(team_id=3, size_in_s3_mib=10, deleted=True)
        DataWarehouseTable.objects.create(team_id=3, size_in_s3_mib=None)

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["dwh_tables_storage_in_s3_in_mib"] == 5.0

        assert org_1_report["teams"]["3"]["dwh_tables_storage_in_s3_in_mib"] == 5.0
        assert org_1_report["teams"]["3"]["dwh_total_storage_in_s3_in_mib"] == 5.0
        assert org_1_report["teams"]["3"]["dwh_mat_views_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_tables_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_total_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_mat_views_storage_in_s3_in_mib"] == 0

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["dwh_tables_storage_in_s3_in_mib"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_data_in_s3_response_with_no_source_tables(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        for _ in range(5):
            DataWarehouseTable.objects.create(
                team_id=3,
                size_in_s3_mib=1,
                external_data_source_id=None,
            )

        DataWarehouseTable.objects.create(team_id=3, size_in_s3_mib=10, deleted=True)
        DataWarehouseTable.objects.create(team_id=3, size_in_s3_mib=None)

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["dwh_tables_storage_in_s3_in_mib"] == 0

        assert org_1_report["teams"]["3"]["dwh_tables_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["3"]["dwh_total_storage_in_s3_in_mib"] == 5.0
        assert org_1_report["teams"]["3"]["dwh_mat_views_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_tables_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_total_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_mat_views_storage_in_s3_in_mib"] == 0

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["dwh_tables_storage_in_s3_in_mib"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_data_in_s3_response_with_mat_views(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        for i in range(5):
            table = DataWarehouseTable.objects.create(
                team_id=3,
                size_in_s3_mib=1,
            )
            DataWarehouseSavedQuery.objects.create(
                team_id=3,
                name=f"{i}_view",
                table=table,
                deleted=False,
                status=DataWarehouseSavedQuery.Status.COMPLETED,
            )

        # A view materialized on the current backend leaves status and last_run_at unwritten.
        for i in range(3):
            table = DataWarehouseTable.objects.create(
                team_id=3,
                size_in_s3_mib=1,
            )
            DataWarehouseSavedQuery.objects.create(
                team_id=3,
                name=f"{i}_unstamped_view",
                table=table,
                deleted=False,
                status=None,
                last_run_at=None,
            )

        # A soft-deleted view whose backing table has not been cleaned up yet must not count.
        DataWarehouseSavedQuery.objects.create(
            team_id=3,
            name="half_deleted_view",
            table=DataWarehouseTable.objects.create(team_id=3, size_in_s3_mib=1),
            deleted=True,
        )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["dwh_mat_views_storage_in_s3_in_mib"] == 8.0

        assert org_1_report["teams"]["3"]["dwh_mat_views_storage_in_s3_in_mib"] == 8.0
        assert org_1_report["teams"]["3"]["dwh_total_storage_in_s3_in_mib"] == 9.0
        assert org_1_report["teams"]["4"]["dwh_mat_views_storage_in_s3_in_mib"] == 0
        assert org_1_report["teams"]["4"]["dwh_total_storage_in_s3_in_mib"] == 0

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["dwh_mat_views_storage_in_s3_in_mib"] == 0


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestHogFunctionUsageReports(ClickhouseDestroyTablesMixin, TestCase, ClickhouseTestMixin):
    clickhouse_reset_materialized_event_properties = ("$exception_values",)

    def setUp(self) -> None:
        Team.objects.all().delete()
        super().setUp()
        run_clickhouse_statement_in_parallel(
            [TRUNCATE_APP_METRICS2_TABLE_SQL, f"TRUNCATE TABLE IF EXISTS {SHARDED_BILLING_USAGE_RECORDS_TABLE}"]
        )

    def _setup_teams(self) -> None:
        self.org_1 = Organization.objects.create(name="Org 1")
        self.org_1_team_1 = Team.objects.create(pk=3, organization=self.org_1, name="Team 1 org 1")
        self.org_1_team_2 = Team.objects.create(pk=4, organization=self.org_1, name="Team 2 org 1")

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_hog_function_usage_metrics(self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock) -> None:
        self._setup_teams()

        create_app_metric2(
            team_id=self.org_1_team_1.id,
            app_source="hog_function",
            metric_name="succeeded",
            count=2,
        )
        create_app_metric2(
            team_id=self.org_1_team_2.id,
            app_source="hog_function",
            metric_name="failed",
            count=3,
        )
        create_app_metric2(
            team_id=self.org_1_team_1.id,
            app_source="hog_function",
            metric_name="fetch",
            count=1,
        )
        create_app_metric2(
            team_id=self.org_1_team_2.id,
            app_source="hog_function",
            metric_name="fetch",
            count=2,
        )
        create_app_metric2(
            team_id=self.org_1_team_1.id,
            app_source="hog_function",
            metric_name="billable_invocation",
            count=5,
        )
        create_app_metric2(
            team_id=self.org_1_team_2.id,
            app_source="hog_function",
            metric_name="billable_invocation",
            count=3,
        )

        period = get_previous_day(at=now() + relativedelta(days=1))
        window = usage_counter_window(period.start)
        last_second = window.end - timedelta(milliseconds=500)
        all_reports = _get_all_org_reports(period=period)

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["hog_function_calls_in_period"] == 5
        assert org_1_report["hog_function_fetch_calls_in_period"] == 3
        assert org_1_report["cdp_billable_invocations_in_period"] == 8
        assert org_1_report["teams"]["3"]["hog_function_calls_in_period"] == 2
        assert org_1_report["teams"]["3"]["hog_function_fetch_calls_in_period"] == 1
        assert org_1_report["teams"]["3"]["cdp_billable_invocations_in_period"] == 5
        assert org_1_report["teams"]["4"]["hog_function_calls_in_period"] == 3
        assert org_1_report["teams"]["4"]["hog_function_fetch_calls_in_period"] == 2
        assert org_1_report["teams"]["4"]["cdp_billable_invocations_in_period"] == 3

        query = cast(UsageCounterQuery, QUERY_INDEX[UsageCounter.CDP_INVOCATIONS].fn)
        assert dict(query(period.start, period.end)) == {3: 5, 4: 3}

        base_record = {
            "schema_version": 1,
            "record_id": "invocation-a",
            "producer_id": "producer-a",
            "team_id": 3,
            "organization_id": self.org_1.id,
            "usage_key": "cdp_billable_invocations",
            "unit": "invocations",
            "quantity": 2,
            "timestamp": period.start + timedelta(hours=1),
            "inserted_at": period.start + timedelta(hours=1),
        }
        corrected = {**base_record, "quantity": 5, "inserted_at": period.start + timedelta(hours=2)}
        records = [
            base_record,
            corrected,
            corrected,
            {**base_record, "producer_id": "producer-b"},
            {**base_record, "team_id": 4, "record_id": "invocation-b", "quantity": 3},
            {**base_record, "usage_key": "workflow_emails_sent", "quantity": 90},
            {**base_record, "timestamp": period.start - timedelta(days=1), "quantity": 100},
            {**base_record, "record_id": "last-second", "timestamp": last_second, "quantity": 40},
            {**base_record, "record_id": "next-day", "timestamp": window.end, "quantity": 500},
        ]
        sync_execute(
            """
            INSERT INTO sharded_billing_usage_records
            (schema_version, record_id, producer_id, team_id, organization_id, usage_key, unit, quantity, timestamp, inserted_at)
            VALUES
            """,
            records,
        )
        with self.settings(USAGE_COUNTER_REALTIME_MODES="cdp-invocations:both"):
            plan = UsageCounterService().resolve_plan(window, complete=True)
        counter_report = UsageCounterService().fetch_report(window, plan=plan)
        assert counter_report.counter_comparisons is not None
        assert counter_report.counter_comparisons["cdp_billable_invocations_in_period"].realtime_by_team == {
            3: {str(self.org_1.id): 47},
            4: {str(self.org_1.id): 3},
        }
        list(
            iter_reports_with_usage_counter_metadata(
                all_reports.values(), counter_report, caller="usage_reports_v2", date=period.start.date().isoformat()
            )
        )
        with_shadow = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )
        assert with_shadow["cdp_billable_invocations_in_period"] == 8
        assert with_shadow["counter_comparisons"] == {
            "cdp_billable_invocations_in_period": {"legacy": 8, "realtime": 50}
        }

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_workflow_usage_metrics(self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock) -> None:
        self._setup_teams()

        # Create workflow metrics for org 1 team 1
        create_app_metric2(
            team_id=self.org_1_team_1.id,
            app_source="hog_flow",
            metric_name="billable_invocation",
            metric_kind="email",
            count=10,
        )
        create_app_metric2(
            team_id=self.org_1_team_1.id,
            app_source="hog_flow",
            metric_name="billable_invocation",
            metric_kind="push",
            count=5,
        )
        create_app_metric2(
            team_id=self.org_1_team_1.id,
            app_source="hog_flow",
            metric_name="billable_invocation",
            metric_kind="sms",
            count=3,
        )
        create_app_metric2(
            team_id=self.org_1_team_1.id,
            app_source="hog_flow",
            metric_name="billable_invocation",
            metric_kind="fetch",
            count=8,
        )

        # Create workflow metrics for org 1 team 2
        create_app_metric2(
            team_id=self.org_1_team_2.id,
            app_source="hog_flow",
            instance_id=TRANSACTIONAL_EMAIL_ACTION_ID,
            metric_name="billable_invocation",
            metric_kind="email",
            count=9,
        )
        create_app_metric2(
            team_id=self.org_1_team_2.id,
            app_source="hog_flow",
            metric_name="billable_invocation",
            metric_kind="email",
            count=6,
        )
        create_app_metric2(
            team_id=self.org_1_team_2.id,
            app_source="hog_flow",
            metric_name="billable_invocation",
            metric_kind="push",
            count=7,
        )
        create_app_metric2(
            team_id=self.org_1_team_2.id,
            app_source="hog_flow",
            metric_name="billable_invocation",
            metric_kind="sms",
            count=2,
        )
        create_app_metric2(
            team_id=self.org_1_team_2.id,
            app_source="hog_flow",
            metric_name="billable_invocation",
            metric_kind="fetch",
            count=12,
        )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"

        # Test org-level workflow metrics (sum of both teams).
        # Push bills as a destination for now, so it counts toward workflow_billable_invocations
        # while still reporting separately under workflow_push_sent.
        assert org_1_report["workflow_emails_sent_in_period"] == 25  # 10 + 15
        assert org_1_report["workflow_transactional_emails_sent_in_period"] == 9
        assert org_1_report["workflow_push_sent_in_period"] == 12  # 5 + 7
        assert org_1_report["workflow_sms_sent_in_period"] == 5  # 3 + 2
        assert org_1_report["workflow_billable_invocations_in_period"] == 32  # fetch 8 + 12, push 5 + 7

        # Test team 1 workflow metrics
        assert org_1_report["teams"]["3"]["workflow_emails_sent_in_period"] == 10
        assert org_1_report["teams"]["3"]["workflow_transactional_emails_sent_in_period"] == 0
        assert org_1_report["teams"]["3"]["workflow_push_sent_in_period"] == 5
        assert org_1_report["teams"]["3"]["workflow_sms_sent_in_period"] == 3
        assert org_1_report["teams"]["3"]["workflow_billable_invocations_in_period"] == 13  # fetch 8, push 5

        # Test team 2 workflow metrics
        assert org_1_report["teams"]["4"]["workflow_emails_sent_in_period"] == 15
        assert org_1_report["teams"]["4"]["workflow_transactional_emails_sent_in_period"] == 9
        assert org_1_report["teams"]["4"]["workflow_push_sent_in_period"] == 7
        assert org_1_report["teams"]["4"]["workflow_sms_sent_in_period"] == 2
        assert org_1_report["teams"]["4"]["workflow_billable_invocations_in_period"] == 19  # fetch 12, push 7

        for counter, expected in (
            (UsageCounter.WORKFLOW_EMAILS, {3: 10, 4: 15}),
            (UsageCounter.WORKFLOW_PUSH, {3: 5, 4: 7}),
            (UsageCounter.WORKFLOW_SMS, {3: 3, 4: 2}),
            (UsageCounter.WORKFLOW_INVOCATIONS, {3: 13, 4: 19}),
        ):
            query = cast(UsageCounterQuery, QUERY_INDEX[counter].fn)
            assert dict(query(period.start, period.end)) == expected

    @parameterized.expand(
        [
            # 1.5 GB at a non-tier 45 days = 67.5 GB-days, so logs_retention_mb_days_in_period = 67_500
            # (67_500_000_000 byte-days // 1_000_000).
            (
                "arbitrary_retention_days",
                {
                    "bytes_ingested": 1_500_000_000,
                    "retention_byte_days": 67_500_000_000,
                    "records_ingested": 1000,
                },
                {
                    "logs_bytes_in_period": 1_500_000_000,
                    "logs_records_in_period": 1000,
                    "logs_mb_in_period": 1500,
                    "logs_and_traces_mb_in_period": 1500,
                    "logs_retention_mb_days_in_period": 67_500,
                },
            ),
            # Sub-MB-day total floors to 0: 500 KB retained 1 day is 500_000 byte-days, under 1 MB-day.
            (
                "sub_mb_day_floors_to_zero",
                {
                    "bytes_ingested": 500_000,
                    "retention_byte_days": 500_000,
                    "records_ingested": 5,
                },
                {
                    "logs_bytes_in_period": 500_000,
                    "logs_records_in_period": 5,
                    "logs_mb_in_period": 0,
                    "logs_and_traces_mb_in_period": 0,
                    "logs_retention_mb_days_in_period": 0,
                },
            ),
            # Per-tier and byte-days in parallel: 2 GB at 30 days + 1 GB at 14 days. Each tier reports
            # its own MB; byte-days = 2_000*30 + 1_000*14 = 74_000 MB-days.
            (
                "per_tier_and_byte_days_in_parallel",
                {
                    "bytes_ingested": 3_000_000_000,
                    "bytes_ingested_retention_30d": 2_000_000_000,
                    "bytes_ingested_retention_14d": 1_000_000_000,
                    "retention_byte_days": 74_000_000_000,
                    "records_ingested": 1500,
                },
                {
                    "logs_bytes_in_period": 3_000_000_000,
                    "logs_records_in_period": 1500,
                    "logs_mb_in_period": 3000,
                    "logs_and_traces_mb_in_period": 3000,
                    "logs_retention_14d_mb_in_period": 1000,
                    "logs_retention_30d_mb_in_period": 2000,
                    "logs_retention_90d_mb_in_period": 0,
                    "logs_retention_mb_days_in_period": 74_000,
                },
            ),
        ]
    )
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_logs_usage_metrics(
        self,
        _name: str,
        metrics: dict[str, int],
        expected: dict[str, int],
        billing_task_mock: MagicMock,
        posthog_capture_mock: MagicMock,
    ) -> None:
        self._setup_teams()

        for metric_name, count in metrics.items():
            create_app_metric2(
                team_id=self.org_1_team_1.id,
                app_source="logs",
                metric_name=metric_name,
                count=count,
            )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"

        # Only org_1_team_1 has logs, so the org-level rollup equals that single team's values.
        team_1_report = org_1_report["teams"][str(self.org_1_team_1.id)]
        for field, value in expected.items():
            assert org_1_report[field] == value, field
            assert team_1_report[field] == value, field

    def _logs_records_json(
        self, team_id: int, sdk_name: str | None, count: int, timestamp: datetime | None = None
    ) -> str:
        resource_attributes = {"telemetry.sdk.name": sdk_name} if sdk_name is not None else {}
        lines = ""
        for _ in range(count):
            lines += (
                json.dumps(
                    {
                        "uuid": str(uuid4()),
                        "team_id": team_id,
                        "timestamp": (timestamp or now()).strftime("%Y-%m-%d %H:%M:%S.%f"),
                        "observed_timestamp": now().strftime("%Y-%m-%d %H:%M:%S.%f"),
                        "body": "test log line",
                        "severity_text": "info",
                        "severity_number": 9,
                        "service_name": "test-service",
                        "resource_attributes": resource_attributes,
                    }
                )
                + "\n"
            )
        return lines

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_logs_per_sdk_usage_metrics(self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock) -> None:
        self._setup_teams()
        # A team only shows per-SDK counts if it also has an app_metrics2 logs row: the per-SDK query
        # is pre-filtered to those team_ids to stay under the Logs cluster scan-bytes limit.
        org_1_team_3 = Team.objects.create(pk=5, organization=self.org_1, name="Team 3 org 1")

        # Truncate the actual local shard the schema defines (not a hardcoded name) so the test
        # stays clean across re-runs even if the shard is renamed in a future logs migration.
        sync_execute(f"TRUNCATE TABLE IF EXISTS {LOGS_LOCAL_TABLE}")

        for team in (self.org_1_team_1, self.org_1_team_2):
            create_app_metric2(
                team_id=team.id,
                app_source="logs",
                metric_name="records_ingested",
                count=1,
            )

        lines = ""
        lines += self._logs_records_json(self.org_1_team_1.id, "web", 3)
        lines += self._logs_records_json(self.org_1_team_1.id, "posthog-ios", 2)
        lines += self._logs_records_json(self.org_1_team_1.id, "posthog-android", 1)
        lines += self._logs_records_json(self.org_1_team_1.id, "posthog-ruby", 7)
        lines += self._logs_records_json(self.org_1_team_2.id, "posthog-react-native", 4)
        lines += self._logs_records_json(self.org_1_team_2.id, "posthog-node", 5)
        lines += self._logs_records_json(self.org_1_team_2.id, None, 6)
        # Team 3 has log records but no app_metrics2 row, so the pre-filter excludes it entirely.
        lines += self._logs_records_json(org_1_team_3.id, "posthog-ios", 9)
        sync_execute(f"INSERT INTO logs_distributed FORMAT JSONEachRow\n{lines}")

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        # Expected per-SDK counts by scope. posthog-node (server SDK) and the infra log with no
        # telemetry.sdk.name are not counted; flutter ships no logs yet; team 5 has log records but
        # no app_metrics2 row, so the pre-filter drops it entirely.
        expected_counts: dict[str, tuple[dict, dict[str, int]]] = {
            "org": (org_1_report, {"web": 3, "ios": 2, "react_native": 4, "android": 1, "flutter": 0, "ruby": 7}),
            "team 3": (org_1_report["teams"]["3"], {"web": 3, "ios": 2, "android": 1, "react_native": 0, "ruby": 7}),
            "team 4": (org_1_report["teams"]["4"], {"react_native": 4, "ios": 0, "web": 0, "ruby": 0}),
            "team 5": (org_1_report["teams"]["5"], {"ios": 0}),
        }
        for scope, (counters, per_sdk) in expected_counts.items():
            for sdk, expected in per_sdk.items():
                field = f"{sdk}_logs_records_in_period"
                assert counters[field] == expected, f"{scope}: {field} should be {expected}, got {counters[field]}"

    @parameterized.expand([("aligned", 0, 0), ("partial_buckets", 3, 7)])
    def test_sdk_logs_counts_respect_period_and_team(self, _name: str, minute: int, second: int) -> None:
        self._setup_teams()
        sync_execute(f"TRUNCATE TABLE IF EXISTS {LOGS_LOCAL_TABLE}")
        begin = now().replace(hour=12, minute=minute, second=second, microsecond=0)
        end = begin + timedelta(minutes=10)
        team_id = self.org_1_team_1.id
        other_team_id = self.org_1_team_2.id

        lines = self._logs_records_json(team_id, "web", 5, begin - timedelta(seconds=1))
        lines += self._logs_records_json(team_id, "web", 3, begin)
        lines += self._logs_records_json(team_id, "web", 4, end - timedelta(seconds=1))
        lines += self._logs_records_json(team_id, "posthog-ios", 2, end - timedelta(seconds=1))
        lines += self._logs_records_json(team_id, "posthog-ios", 6, end)
        lines += self._logs_records_json(team_id, "posthog-node", 8, begin)
        lines += self._logs_records_json(team_id, None, 10, begin)
        lines += self._logs_records_json(other_team_id, "web", 9, begin)
        sync_execute(f"INSERT INTO logs_distributed FORMAT JSONEachRow\n{lines}")
        sync_execute(
            f"INSERT INTO logs_distributed FORMAT JSONEachRow\n{self._logs_records_json(team_id, 'web', 1, begin)}"
        )

        expected = {
            "web": [(team_id, 8)],
            "ios": [(team_id, 2)],
            "react_native": [],
            "android": [],
            "flutter": [],
            "ruby": [],
        }
        assert get_teams_with_sdk_logs_records_in_period(begin, end, [team_id]) == expected
        assert get_teams_with_sdk_logs_records_in_period(begin, end, []) == {sdk: [] for sdk in expected}

    def test_logs_distinct_patterns_count_latest_version_across_period(self) -> None:
        self._setup_teams()
        sync_execute(f"TRUNCATE TABLE IF EXISTS {LOGS_PATTERN_BUCKETS_TABLE}")
        begin = datetime(2026, 10, 16, tzinfo=UTC)
        end = begin + timedelta(days=1)
        team_id = self.org_1_team_1.id
        other_team_id = self.org_1_team_2.id

        def row(
            team: int, bucket: datetime, version: int, pattern: str, service: str = "api", severity: str = "info"
        ) -> str:
            return json.dumps(
                {
                    "team_id": team,
                    "time_bucket": bucket.strftime("%Y-%m-%d %H:%M:%S"),
                    "service_name": service,
                    "namespace": "",
                    "environment": "",
                    "severity_text": severity,
                    "pattern_version": version,
                    "pattern": pattern,
                    "retention_days": 30,
                    "log_count": 1,
                }
            )

        rows = [
            row(team_id, begin, 5, "old a"),
            row(team_id, begin, 5, "old b"),
            row(team_id, begin, 5, "old c"),
            row(team_id, begin + timedelta(hours=12), 6, "a"),
            row(team_id, begin + timedelta(hours=13), 6, "a", service="worker", severity="error"),
            row(team_id, end - timedelta(minutes=5), 6, "b"),
            row(team_id, begin - timedelta(minutes=5), 6, "before"),
            row(team_id, end, 6, "after"),
            row(other_team_id, begin, 5, "x"),
        ]
        sync_execute(f"INSERT INTO {LOGS_PATTERN_BUCKETS_TABLE} FORMAT JSONEachRow\n" + "\n".join(rows))

        assert dict(get_teams_with_logs_distinct_patterns_in_period(begin, end)) == {team_id: 2, other_team_id: 1}

    @parameterized.expand([("ingest_day", 0, 1_000), ("second_month", 30, 2_000)])
    def test_logs_retention_byte_days_bill_each_month_on_its_own_day(
        self, _name: str, period_offset_days: int, expected_count: int
    ) -> None:
        team_id = 1
        ingest_day = now().replace(hour=0, minute=0, second=0, microsecond=0)
        # The consumer dates each later month of retention in the future, so only the row dated
        # in the report period may bill there.
        for offset_days, count in ((0, 1_000), (30, 2_000)):
            create_app_metric2(
                team_id=team_id,
                app_source="logs",
                timestamp=ingest_day + timedelta(days=offset_days),
                app_source_id="",
                instance_id="",
                metric_kind="usage",
                metric_name="retention_byte_days",
                count=count,
            )

        begin = ingest_day + timedelta(days=period_offset_days)
        assert get_teams_with_logs_retention_byte_days_in_period(begin, begin + timedelta(days=1)) == [
            (team_id, expected_count)
        ]

    @parameterized.expand(
        [
            # Per-signal MB is floored to whole decimal MB, and the billable combined metric is
            # floored once off the summed bytes: 77_000_000 + 2_500_000 -> 79 MB.
            (
                "with_usage",
                {"bytes_ingested": 2_500_000, "records_ingested": 40},
                77_000_000,
                {
                    "apm_tracing_bytes_in_period": 2_500_000,
                    "apm_tracing_spans_in_period": 40,
                    "apm_tracing_mb_in_period": 2,
                    "logs_mb_in_period": 77,
                    "logs_and_traces_mb_in_period": 79,
                },
            ),
            # Flooring once off the summed bytes, rather than adding the floored per-signal figures,
            # keeps the remainders both signals drop: 77_600_000 + 999_999 -> 78 MB, not 77 + 0.
            (
                "sub_mb_remainders_add_up",
                {"bytes_ingested": 999_999, "records_ingested": 5},
                77_600_000,
                {
                    "apm_tracing_bytes_in_period": 999_999,
                    "apm_tracing_spans_in_period": 5,
                    "apm_tracing_mb_in_period": 0,
                    "logs_mb_in_period": 77,
                    "logs_and_traces_mb_in_period": 78,
                },
            ),
        ]
    )
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_apm_tracing_usage_metrics(
        self,
        _name: str,
        metrics: dict[str, int],
        logs_bytes: int,
        expected: dict[str, int],
        billing_task_mock: MagicMock,
        posthog_capture_mock: MagicMock,
    ) -> None:
        self._setup_teams()

        for metric_name, count in metrics.items():
            create_app_metric2(
                team_id=self.org_1_team_1.id,
                app_source="traces",
                metric_name=metric_name,
                count=count,
            )
        # Same metric names under the logs app_source must not leak into the tracing counters.
        create_app_metric2(
            team_id=self.org_1_team_1.id,
            app_source="logs",
            metric_name="bytes_ingested",
            count=logs_bytes,
        )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        # Only org_1_team_1 has logs or traces usage, so the org-level rollup equals that team's values.
        team_1_report = org_1_report["teams"][str(self.org_1_team_1.id)]
        for field, value in expected.items():
            assert org_1_report[field] == value, field
            assert team_1_report[field] == value, field

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_metrics_usage_metrics(
        self,
        billing_task_mock: MagicMock,
        posthog_capture_mock: MagicMock,
    ) -> None:
        self._setup_teams()

        for metric_name, count in {"bytes_ingested": 3_500_000, "records_ingested": 120}.items():
            create_app_metric2(
                team_id=self.org_1_team_1.id,
                app_source="metrics",
                metric_name=metric_name,
                count=count,
            )
        # Same metric names under the logs app_source must not leak into the metrics counters.
        create_app_metric2(
            team_id=self.org_1_team_1.id,
            app_source="logs",
            metric_name="records_ingested",
            count=999,
        )

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        expected = {
            "metrics_records_in_period": 120,
            "metrics_mb_in_period": 3,
        }
        # Only org_1_team_1 has metrics usage, so the org-level rollup equals that team's values.
        team_1_report = org_1_report["teams"][str(self.org_1_team_1.id)]
        for field, value in expected.items():
            assert org_1_report[field] == value, field
            assert team_1_report[field] == value, field


@time_machine.travel("2022-01-10T10:00:00Z", tick=False)
class TestErrorTrackingUsageReport(_ThreeOrgUsageReportTest):
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_posthog_exceptions_captured_response(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        for i in range(10):
            _create_event(
                distinct_id="3",
                event="$exception",
                timestamp=now() - relativedelta(hours=i),
                team=self.analytics_team,
            )

        for i in range(5):
            _create_event(
                distinct_id="4",
                event="$exception",
                timestamp=now() - relativedelta(hours=i),
                team=self.org_1_team_1,
            )
            _create_event(
                distinct_id="4",
                event="$exception",
                timestamp=now() - relativedelta(hours=i),
                team=self.org_1_team_2,
            )

        for i in range(7):
            _create_event(
                distinct_id="5",
                event="$exception",
                timestamp=now() - relativedelta(hours=i),
                team=self.org_2_team_3,
            )

        # some out of range events
        _create_event(
            distinct_id="3",
            event="$exception",
            timestamp=now() - relativedelta(days=20),
            team=self.analytics_team,
        )

        flush_persons_and_events()

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        assert len(all_reports) == 3

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["exceptions_captured_in_period"] == 10
        assert org_1_report["teams"][str(self.org_1_team_1.pk)]["exceptions_captured_in_period"] == 5
        assert org_1_report["teams"][str(self.org_1_team_2.pk)]["exceptions_captured_in_period"] == 5

        org_2_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_2.id)], get_instance_metadata(period))
        )

        assert org_2_report["organization_name"] == "Org 2"
        assert org_2_report["exceptions_captured_in_period"] == 7
        assert org_2_report["teams"][str(self.org_2_team_3.pk)]["exceptions_captured_in_period"] == 7


class TestAICreditsRegionHandling(SimpleTestCase):
    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_on_dev_region_returns_empty(self, mock_region: MagicMock) -> None:
        mock_region.return_value = "DEV"

        period = get_previous_day(at=now() + relativedelta(days=1))

        assert get_teams_with_ai_credits_used_in_period(period.start, period.end) == []
        assert get_teams_with_posthog_code_credits_used_in_period(period.start, period.end) == []

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_on_unexpected_region_raises(self, mock_region: MagicMock) -> None:
        mock_region.return_value = "APAC"
        period_end = now()
        period_start = period_end - timedelta(days=1)

        with self.assertRaisesRegex(ImproperlyConfigured, "APAC"):
            _get_teams_with_ai_credits_for_products(
                period_start,
                period_end,
                ai_products=[],
                usage_report_tag="test",
            )


@time_machine.travel("2022-01-10T10:00:00Z", tick=False)
class TestAIEventsUsageReport(ClickhouseDestroyTablesMixin, TestCase, ClickhouseTestMixin):
    clickhouse_reset_materialized_event_properties = ("$exception_values", "region")

    def setUp(self) -> None:
        Team.objects.all().delete()
        return super().setUp()

    def _setup_teams(self) -> None:
        self.org_1 = Organization.objects.create(name="Org 1")
        self.org_1_team_1 = Team.objects.create(pk=3, organization=self.org_1, name="Team 1 org 1")

    def _setup_instance_group_mapping(self, team: Team, group_type_index: int = 1) -> None:
        create_group_type_mapping_without_created_at(
            team=team,
            project_id=team.project_id,
            group_type="instance",
            group_type_index=group_type_index,
        )

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("posthog.tasks.usage_report.send_report_to_billing_service")
    def test_llm_observability_usage_metrics(
        self, billing_task_mock: MagicMock, posthog_capture_mock: MagicMock
    ) -> None:
        self._setup_teams()

        # Create AI Generation events in period
        for i in range(5):
            _create_event(
                distinct_id="test_id",
                event="$ai_generation",
                properties={
                    "$ai_trace_id": "some_id",
                    "$ai_model": "gpt-4o",
                    "$ai_provider": "openai",
                    "$ai_input_tokens": 100,
                    "$ai_output_tokens": 100,
                    "$ai_input_cost_usd": 0.01,
                    "$ai_output_cost_usd": 0.01,
                    "$ai_total_cost_usd": 0.02,
                    "$ai_event_bytes": get_ai_event_limits().included_bytes_per_event + 750_000,
                },
                timestamp=now() - relativedelta(hours=i),
                team=self.org_1_team_1,
            )

        # Create AI Span And Trace events in period
        _create_event(
            distinct_id="test_id",
            event="$ai_span",
            properties={
                "$ai_trace_id": "some_id",
                "$ai_span_id": "some_id",
            },
            timestamp=now() - relativedelta(hours=1),
            team=self.org_1_team_1,
        )

        _create_event(
            distinct_id="test_id",
            event="$ai_trace",
            properties={
                "$ai_trace_id": "some_id",
            },
            timestamp=now() - relativedelta(hours=1),
            team=self.org_1_team_1,
        )

        # Create some out of period events that shouldn't be counted
        _create_event(
            distinct_id="test_id",
            event="$ai_generation",
            properties={
                "$ai_trace_id": "some_id",
                "$ai_model": "gpt-4o",
                "$ai_provider": "openai",
                "$ai_input_tokens": 100,
                "$ai_output_tokens": 100,
                "$ai_input_cost_usd": 0.01,
                "$ai_output_cost_usd": 0.01,
                "$ai_total_cost_usd": 0.02,
                "$group_1": "https://us.posthog.com",
                "$ai_event_bytes": 9_000_000,
            },
            timestamp=now() - relativedelta(days=2),
            team=self.org_1_team_1,
        )

        # Create some non-AI events that shouldn't be counted
        _create_event(
            distinct_id="test_id",
            event="$pageview",
            timestamp=now() - relativedelta(hours=1),
            team=self.org_1_team_1,
        )

        flush_persons_and_events()

        period = get_previous_day(at=now() + relativedelta(days=1))
        all_reports = _get_all_org_reports(period=period)

        org_1_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.org_1.id)], get_instance_metadata(period))
        )

        assert org_1_report["organization_name"] == "Org 1"
        assert org_1_report["ai_event_count_in_period"] == 7
        assert org_1_report["teams"]["3"]["ai_event_count_in_period"] == 7
        assert org_1_report["ai_overage_bytes_in_period"] == 3_750_000
        assert org_1_report["ai_overage_mb_in_period"] == 3
        assert org_1_report["teams"]["3"]["ai_overage_mb_in_period"] == 3

    @patch("retry.api.time.sleep")
    @patch("posthog.tasks.usage_report.capture_exception")
    @patch("posthog.tasks.usage_report.sync_execute")
    def test_failing_query_reports_no_overage_instead_of_failing_the_run(
        self, mock_execute: MagicMock, mock_capture: MagicMock, _mock_sleep: MagicMock
    ) -> None:
        from posthog.tasks.usage_report import QUERY_RETRIES, get_teams_with_ai_overage_bytes_in_period

        error = RuntimeError("clickhouse unavailable")
        mock_execute.side_effect = error

        result = get_teams_with_ai_overage_bytes_in_period(
            datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC)
        )

        assert result == []
        assert mock_execute.call_count == QUERY_RETRIES
        mock_capture.assert_called_once_with(error)

    @parameterized.expand([("posthog_ai",), ("workflows",)])
    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_with_billable_tools(self, ai_product: str, mock_region: MagicMock) -> None:
        """Test that generations with non-search tools are billed correctly."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        # Create analytics team (team_id=2 for billing)
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create a trace with non-search tools
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_billable",
                "$ai_output_state": {
                    "messages": [
                        {
                            "tool_calls": [
                                {"name": "search"},
                                {"name": "query_executor"},
                            ]
                        }
                    ]
                },
                "$group_1": "https://us.posthog.com",
            },
        )

        # Create billable generation for this trace
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_billable",
                "$ai_total_cost_usd": 1.0,
                "$ai_billable": True,
                "ai_product": ai_product,
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: 1.0 USD * 100 * 1.2 = 120 credits
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], self.org_1_team_1.id)
        self.assertEqual(result[0][1], 120)

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_with_only_search_tools(self, mock_region: MagicMock) -> None:
        """Test that generations with only search tools with kind='docs' are NOT billed."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        # Create analytics team (team_id=2 for billing)
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create a trace with only search tools with kind='docs'
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_free",
                "$ai_output_state": {
                    "messages": [
                        {
                            "tool_calls": [
                                {"name": "search", "args": {"kind": "docs"}},
                                {"name": "search", "args": {"kind": "docs"}},
                            ]
                        }
                    ]
                },
                "$group_1": "https://us.posthog.com",
            },
        )

        # Create generation for this trace (should NOT be billed)
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_free",
                "$ai_total_cost_usd": 2.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: No charges for search-only traces with kind='docs'
        self.assertEqual(len(result), 0)

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_with_only_summarize_sessions_tools(self, mock_region: MagicMock) -> None:
        """Test that generations with only summarize_sessions tools are NOT billed."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create a trace with only summarize_sessions tools
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_summarize",
                "$ai_output_state": {
                    "messages": [
                        {
                            "tool_calls": [
                                {
                                    "name": "summarize_sessions",
                                    "args": {"session_ids": ["abc123"]},
                                },
                            ]
                        }
                    ]
                },
                "$group_1": "https://us.posthog.com",
            },
        )

        # Create generation for this trace (should NOT be billed)
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_summarize",
                "$ai_total_cost_usd": 2.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: No charges for summarize_sessions-only traces
        self.assertEqual(len(result), 0)

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_with_mixed_excluded_tools(self, mock_region: MagicMock) -> None:
        """Test that traces with only excluded tools (summarize_sessions + docs-search) are NOT billed."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create a trace with both excluded tools
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_mixed_excluded",
                "$ai_output_state": {
                    "messages": [
                        {
                            "tool_calls": [
                                {
                                    "name": "summarize_sessions",
                                    "args": {"session_ids": ["abc123"]},
                                },
                                {"name": "search", "args": {"kind": "docs"}},
                            ]
                        }
                    ]
                },
                "$group_1": "https://us.posthog.com",
            },
        )

        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_mixed_excluded",
                "$ai_total_cost_usd": 2.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: No charges when all tools are in the excluded list
        self.assertEqual(len(result), 0)

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_with_summarize_sessions_and_billable_tool(self, mock_region: MagicMock) -> None:
        """Test that traces with summarize_sessions + a billable tool ARE billed."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create a trace with summarize_sessions + a billable tool
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_mixed_billable",
                "$ai_output_state": {
                    "messages": [
                        {
                            "tool_calls": [
                                {
                                    "name": "summarize_sessions",
                                    "args": {"session_ids": ["abc123"]},
                                },
                                {
                                    "name": "create_trends_insight",
                                    "args": {"query": "pageviews"},
                                },
                            ]
                        }
                    ]
                },
                "$group_1": "https://us.posthog.com",
            },
        )

        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_mixed_billable",
                "$ai_total_cost_usd": 1.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: 1.0 USD * 100 * 1.2 = 120 credits
        # Trace with any non-excluded tool should be billable
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], self.org_1_team_1.id)
        self.assertEqual(result[0][1], 120)

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_with_search_non_docs_kind(self, mock_region: MagicMock) -> None:
        """Test that generations with only search tools but kind != 'docs' ARE billed."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        # Create analytics team (team_id=2 for billing)
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create a trace with only search tools but kind='web' (not 'docs')
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_billable_search",
                "$ai_output_state": {
                    "messages": [
                        {
                            "tool_calls": [
                                {"name": "search", "args": {"kind": "web"}},
                                {"name": "search", "args": {"kind": "web"}},
                            ]
                        }
                    ]
                },
                "$group_1": "https://us.posthog.com",
            },
        )

        # Create billable generation for this trace (should be billed)
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_billable_search",
                "$ai_total_cost_usd": 0.5,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: 0.5 USD * 100 * 1.2 = 60 credits
        # Search with kind='web' should be billable
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], self.org_1_team_1.id)
        self.assertEqual(result[0][1], 60)

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_multi_turn_only_current_turn_matters(self, mock_region: MagicMock) -> None:
        """Test that only the current turn's tool calls are analyzed for billing.

        A conversation with multiple turns where previous turns had billable tools
        but the current turn only has docs-search should NOT be billed.
        """
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        # Create analytics team (team_id=2 for billing)
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create a trace with multiple turns - previous turns have billable tools,
        # but current turn only has docs-search
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_multi_turn",
                "$ai_output_state": {
                    "messages": [
                        # First turn - user asks a question
                        {"type": "human", "content": "Generate a query for me"},
                        # First turn - AI response with billable tool
                        {
                            "type": "ai",
                            "tool_calls": [
                                {"name": "generate_hogql_query", "args": {}},
                            ],
                        },
                        # Second turn - user asks another question (CURRENT TURN STARTS HERE)
                        {"type": "human", "content": "How do I setup session replay?"},
                        # Second turn - AI response with only docs-search (NOT billable)
                        {
                            "type": "ai",
                            "tool_calls": [
                                {"name": "search", "args": {"kind": "docs"}},
                            ],
                        },
                    ]
                },
                "$group_1": "https://us.posthog.com",
            },
        )

        # Create generation for this trace
        # Even though previous turns had billable tools, current turn only has docs-search
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_multi_turn",
                "$ai_total_cost_usd": 1.5,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: No charges because current turn only has docs-search
        # Previous turn's billable tools should be ignored
        self.assertEqual(len(result), 0)

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_filters_non_billable(self, mock_region: MagicMock) -> None:
        """Test that non-billable generations and invalid costs are filtered out."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        # Create analytics team (team_id=2 for billing)
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create a trace with billable tools
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_billable",
                "$ai_output_state": {"messages": [{"tool_calls": [{"name": "query_executor"}]}]},
                "$group_1": "https://us.posthog.com",
            },
        )

        # Billable generation (should count)
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_billable",
                "$ai_total_cost_usd": 0.5,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        # Non-billable generation (should NOT count)
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_2",
            timestamp=period.start + relativedelta(hours=2),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_billable",
                "$ai_total_cost_usd": 1.0,
                "$ai_billable": False,
                "$group_1": "https://us.posthog.com",
            },
        )

        # Zero cost (should NOT count)
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_3",
            timestamp=period.start + relativedelta(hours=3),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_billable",
                "$ai_total_cost_usd": 0.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        # Negative cost (should NOT count)
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_4",
            timestamp=period.start + relativedelta(hours=4),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_billable",
                "$ai_total_cost_usd": -1.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: Only the first generation: 0.5 USD * 100 * 1.2 = 60 credits
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], self.org_1_team_1.id)
        self.assertEqual(result[0][1], 60)

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_with_no_tool_calls(self, mock_region: MagicMock) -> None:
        """Test that generations with no tool calls ARE billed."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        # Create analytics team (team_id=2 for billing)
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create a trace with no tool calls (empty messages or no tool_calls field)
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_no_tools",
                "$ai_output_state": {
                    "messages": [
                        {
                            # No tool_calls field at all
                        }
                    ]
                },
                "$group_1": "https://us.posthog.com",
            },
        )

        # Create billable generation for this trace (should be billed now)
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_no_tools",
                "$ai_total_cost_usd": 0.5,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: 0.5 USD * 100 * 1.2 = 60 credits
        # Traces with no tool calls should now be billed
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], self.org_1_team_1.id)
        self.assertEqual(result[0][1], 60)

    @patch("posthog.tasks.usage_report.sync_execute")
    @patch("posthog.tasks.usage_report.get_ai_billing_instance_group_type_index", return_value=None)
    @patch("posthog.tasks.usage_report.get_instance_region", return_value="EU")
    def test_ai_credits_returns_no_rows_when_instance_group_missing(
        self,
        mock_region: MagicMock,
        mock_instance_group_type_index: MagicMock,
        mock_sync_execute: MagicMock,
    ) -> None:
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        period = get_previous_day(at=now() + relativedelta(days=1))

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        self.assertEqual(result, [])
        mock_region.assert_called_once()
        mock_instance_group_type_index.assert_called_once_with(1)
        mock_sync_execute.assert_not_called()

    @patch("posthog.tasks.usage_report.get_ai_billing_instance_group_type_index", return_value=1)
    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_uses_correct_team_for_us_region(
        self, mock_region: MagicMock, mock_instance_group_type_index: MagicMock
    ) -> None:
        """Test that US region uses team_id=2 and filters only US events.

        In US deployment, team_id=2 contains BOTH US and EU traces, so region filtering is critical.
        """
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        # Mock US region
        mock_region.return_value = "US"

        self._setup_teams()
        # Create analytics team for US (team_id=2)
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team_us = Team.objects.create(pk=2, organization=analytics_org, name="Analytics US")

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create US trace with billable tools (should be counted)
        _create_event(
            event="$ai_trace",
            team=analytics_team_us,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_us",
                "$ai_output_state": {"messages": [{"tool_calls": [{"name": "query_executor"}]}]},
                "$group_1": "https://us.posthog.com",
            },
        )

        # Create EU trace in same team (should NOT be counted - wrong region)
        _create_event(
            event="$ai_trace",
            team=analytics_team_us,
            distinct_id="user_2",
            timestamp=period.start + relativedelta(hours=2),
            properties={
                "$ai_trace_id": "trace_eu_in_us",
                "$ai_output_state": {"messages": [{"tool_calls": [{"name": "query_executor"}]}]},
                "$group_1": "https://eu.posthog.com",
            },
        )

        # Create billable generation for US trace (should count)
        _create_event(
            event="$ai_generation",
            team=analytics_team_us,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_us",
                "$ai_total_cost_usd": 1.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        # Create billable generation for EU trace (should NOT count - wrong region)
        _create_event(
            event="$ai_generation",
            team=analytics_team_us,
            distinct_id="user_2",
            timestamp=period.start + relativedelta(hours=2, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_eu_in_us",
                "$ai_total_cost_usd": 5.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://eu.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: Only US trace should count: 1.0 USD * 100 * 1.2 = 120 credits
        # EU trace should be filtered out despite being in team_id=2
        mock_instance_group_type_index.assert_called_once_with(2)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], self.org_1_team_1.id)
        self.assertEqual(result[0][1], 120)

    @patch("posthog.tasks.usage_report.get_ai_billing_instance_group_type_index", return_value=2)
    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_uses_correct_team_for_eu_region(
        self, mock_region: MagicMock, mock_instance_group_type_index: MagicMock
    ) -> None:
        """Test that EU region uses team_id=1 and filters only EU events using the configured instance group.

        In EU deployment, team_id=1 should only contain EU traces.
        """
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        # Mock EU region
        mock_region.return_value = "EU"

        self._setup_teams()
        # Create analytics team for EU (team_id=1)
        analytics_org = Organization.objects.create(name="PostHog Analytics EU")
        analytics_team_eu = Team.objects.create(pk=1, organization=analytics_org, name="Analytics EU")

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Create EU trace with billable tools (should be counted)
        _create_event(
            event="$ai_trace",
            team=analytics_team_eu,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_eu",
                "$ai_output_state": {"messages": [{"tool_calls": [{"name": "query_executor"}]}]},
                "$group_1": "not-the-instance-group",
                "$group_2": "https://eu.posthog.com",
            },
        )

        # Create US trace in EU team (should NOT be counted - wrong region, shouldn't happen in prod)
        _create_event(
            event="$ai_trace",
            team=analytics_team_eu,
            distinct_id="user_2",
            timestamp=period.start + relativedelta(hours=2),
            properties={
                "$ai_trace_id": "trace_us_in_eu",
                "$ai_output_state": {"messages": [{"tool_calls": [{"name": "query_executor"}]}]},
                "$group_1": "not-the-instance-group",
                "$group_2": "https://us.posthog.com",
            },
        )

        # Create billable generation for EU trace (should count)
        _create_event(
            event="$ai_generation",
            team=analytics_team_eu,
            distinct_id="user_1",
            timestamp=period.start + relativedelta(hours=1, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_eu",
                "$ai_total_cost_usd": 2.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "not-the-instance-group",
                "$group_2": "https://eu.posthog.com",
            },
        )

        # Create billable generation for US trace (should NOT count - wrong region)
        _create_event(
            event="$ai_generation",
            team=analytics_team_eu,
            distinct_id="user_2",
            timestamp=period.start + relativedelta(hours=2, minutes=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_us_in_eu",
                "$ai_total_cost_usd": 3.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "not-the-instance-group",
                "$group_2": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # Expected: Only EU trace should count: 2.0 USD * 100 * 1.2 = 240 credits
        mock_instance_group_type_index.assert_called_once_with(1)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], self.org_1_team_1.id)
        self.assertEqual(result[0][1], 240)

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_signals_ai_product_excluded_from_ai_credits(self, mock_region: MagicMock) -> None:
        """Generations tagged ai_product='signals' must not count toward PostHog AI credits."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Billable generation tagged as signals — should be excluded
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_signals",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_signals",
                "$ai_total_cost_usd": 5.0,
                "$ai_billable": True,
                "ai_product": "signals",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        self.assertEqual(result, [])

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_excludes_events_without_ai_product(self, mock_region: MagicMock) -> None:
        """Generations missing the ai_product property are NOT billed — billing whitelists ai_product."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Matching billable trace — isolates that exclusion is due to the missing ai_product,
        # not a missing trace.
        _create_event(
            event="$ai_trace",
            team=analytics_team,
            distinct_id="user_legacy",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_legacy",
                "$ai_output_state": {"messages": [{"tool_calls": [{"name": "query_executor"}]}]},
                "$group_1": "https://us.posthog.com",
            },
        )

        # Untagged generation (no ai_product) — excluded by the ai_product whitelist.
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_legacy",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_legacy",
                "$ai_total_cost_usd": 1.0,
                "$group_1": "https://us.posthog.com",
                "$ai_billable": True,
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        self.assertEqual(result, [])

    def test_signals_credits_bills_reports_with_implementation_pr(self) -> None:
        """Signals credits are a flat charge per report whose implementation shipped a PR (Postgres path)."""
        from django.apps import apps

        from posthog.tasks.usage_report import (
            get_teams_with_signals_credits_used_in_period,
            get_teams_with_signals_spend_credits_used_in_period,
        )

        from products.signals.backend.artefact_schemas import TASK_RUN_TYPE_IMPLEMENTATION
        from products.signals.backend.models import SignalReport, SignalReportTask, SignalSpend

        # `products.tasks` is isolated; reach its models via the app registry, not a cross-boundary import.
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")

        self._setup_teams()

        period = get_previous_day(at=now() + relativedelta(days=1))

        team = self.org_1_team_1

        # A report whose implementation task opened a PR within the period — billed flat ($15 = 1500).
        report = SignalReport.objects.create(
            team=team, status=SignalReport.Status.READY, signal_count=1, total_weight=1.0
        )
        task = Task.objects.create(
            team=team, title="impl", description="d", origin_product=Task.OriginProduct.SIGNAL_REPORT
        )
        SignalReportTask.objects.create(team=team, report=report, task=task, relationship=TASK_RUN_TYPE_IMPLEMENTATION)
        TaskRun.objects.create(
            team=team,
            task=task,
            output={"pr_url": "https://github.com/x/y/pull/1"},
            created_at=period.start + relativedelta(hours=1),
        )

        # A report with no implementation PR contributes nothing.
        SignalReport.objects.create(team=team, status=SignalReport.Status.READY, signal_count=1, total_weight=1.0)

        result = get_teams_with_signals_credits_used_in_period(period.start, period.end)

        self.assertEqual(result, [(team.id, 1500)])

        SignalSpend.objects.for_team(team.id).create(
            team=team,
            kind=SignalSpend.Kind.AD_HOC,
            signal_id=uuid4(),
            finalized_at=period.start,
            spend=15,
            usage_billing=True,
        )
        SignalReport.objects.filter(id=report.id).update(created_at=period.start - relativedelta(days=1))
        # Changing the plan does not reclassify existing work.
        organization = team.organization
        organization.usage = {"signals_spend_credits": {"billing_start_date": period.start.date().isoformat()}}
        organization.save(update_fields=["usage"])
        self.assertEqual(get_teams_with_signals_credits_used_in_period(period.start, period.end), [(team.id, 1500)])
        self.assertEqual(get_teams_with_signals_spend_credits_used_in_period(period.start, period.end), [(team.id, 15)])

    def test_self_driving_credits_for_orgs_sum_each_orgs_teams(self) -> None:
        org_a = Organization.objects.create(name="Org A")
        org_b = Organization.objects.create(name="Org B")
        team_a1 = Team.objects.create(organization=org_a)
        team_a2 = Team.objects.create(organization=org_a)
        team_b = Team.objects.create(organization=org_b)
        period = get_previous_day(at=now() + relativedelta(days=1))
        org_ids = [str(org_a.id), str(org_b.id)]

        with patch(
            "posthog.tasks.usage_report.signals_billing_credits_by_team",
            return_value=[
                TeamSignalsCredits(team_id=team_a1.id, credits=1500),
                TeamSignalsCredits(team_id=team_a2.id, credits=1500),
                TeamSignalsCredits(team_id=team_b.id, credits=1500),
            ],
        ) as signals_credits:
            totals = get_self_driving_credits_used_in_period_for_orgs(org_ids, period.start, period.end)

        assert totals == {str(org_a.id): 3000, str(org_b.id): 1500}
        assert signals_credits.call_args.kwargs["organization_ids"] == org_ids

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_ai_credits_counts_billable_generation_with_no_trace(self, mock_region: MagicMock) -> None:
        """A billable generation with no matching $ai_trace bills via the empty-trace fallback.

        The predicate is uniform across products: bill when the trace is billable OR there is no
        trace. So a billable posthog_ai generation whose $ai_trace was not captured still bills.
        """
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Billable posthog_ai generation with NO matching $ai_trace event.
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_orphan",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_orphan",
                "$ai_total_cost_usd": 3.0,
                "$ai_billable": True,
                "ai_product": "posthog_ai",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # 3.0 USD * 100 * 1.2 = 360
        self.assertEqual(result, [(self.org_1_team_1.id, 360)])

    @parameterized.expand(
        [
            ("slack_app",),
            ("product_analytics",),
            ("surveys",),
            ("subscriptions",),
            ("replay_vision",),
            ("error_tracking_issue_summaries",),
        ]
    )
    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_traceless_whitelisted_product_bills_as_ai_credits(self, ai_product: str, mock_region: MagicMock) -> None:
        """A traceless whitelisted product (e.g. slack_app, product_analytics) bills via the empty-trace fallback."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # These products emit no $ai_trace — billed via the empty-trace fallback, not a paired trace.
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id=f"user_{ai_product}",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": f"trace_{ai_product}",
                "$ai_total_cost_usd": 1.0,
                "$ai_billable": True,
                "ai_product": ai_product,
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        # 1.0 USD * 100 * 1.2 = 120
        self.assertEqual(result, [(self.org_1_team_1.id, 120)])

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_posthog_code_ai_product_excluded_from_ai_credits(self, mock_region: MagicMock) -> None:
        """Generations tagged ai_product='posthog_code' must not count toward PostHog AI credits."""
        from posthog.tasks.usage_report import get_teams_with_ai_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # Billable generation tagged as posthog_code — should be excluded from PostHog AI credits.
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_posthog_code",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_posthog_code",
                "$ai_total_cost_usd": 5.0,
                "$ai_billable": True,
                "ai_product": "posthog_code",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_ai_credits_used_in_period(period.start, period.end)

        self.assertEqual(result, [])

    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_posthog_code_credits_only_counts_posthog_code_events(self, mock_region: MagicMock) -> None:
        """The posthog_code query only counts generations tagged ai_product='posthog_code'."""
        from posthog.tasks.usage_report import get_teams_with_posthog_code_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        # PostHog Desktop event — should appear only in posthog_code credits
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_posthog_code",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_posthog_code",
                "$ai_total_cost_usd": 2.0,
                "$ai_billable": True,
                "ai_product": "posthog_code",
                "$group_1": "https://us.posthog.com",
            },
        )

        # Event tagged with a different ai_product — must never leak into posthog_code credits.
        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_signals",
            timestamp=period.start + relativedelta(hours=2),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_signals",
                "$ai_total_cost_usd": 1.0,
                "$ai_billable": True,
                "ai_product": "signals",
                "$group_1": "https://us.posthog.com",
            },
        )

        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_task_analysis",
            timestamp=period.start + relativedelta(hours=3),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_task_analysis",
                "$ai_total_cost_usd": 5.0,
                "$ai_billable": True,
                "ai_product": "posthog_code",
                "task_origin_product": "task_analysis",
                "$group_1": "https://us.posthog.com",
            },
        )

        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_account_audit",
            timestamp=period.start + relativedelta(hours=4),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_account_audit",
                "$ai_total_cost_usd": 5.0,
                "$ai_billable": True,
                "ai_product": "posthog_code",
                "task_origin_product": "account_audit",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        posthog_code_result = get_teams_with_posthog_code_credits_used_in_period(period.start, period.end)

        # posthog_code bills at cost (no markup): 2.0 USD * 100 * 1.0 = 200 — only the
        self.assertEqual(posthog_code_result, [(self.org_1_team_1.id, 200)])

    @parameterized.expand(
        [
            ("billable", True, 400),
            ("non_billable", False, None),
        ]
    )
    @patch("posthog.tasks.usage_report.get_instance_region")
    def test_posthog_code_credits_billable_fallback(
        self, _name: str, billable: bool, expected_credits: int | None, mock_region: MagicMock
    ) -> None:
        """A traceless posthog_code generation bills via the empty-trace fallback only when billable.

        PostHog Desktop never emits a matching $ai_trace event, so the LEFT JOIN never matches and the
        empty-trace fallback is what makes posthog_code billable at all — but only for $ai_billable=true.
        """
        from posthog.tasks.usage_report import get_teams_with_posthog_code_credits_used_in_period

        mock_region.return_value = "US"
        self._setup_teams()
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        analytics_team = Team.objects.create(pk=2, organization=analytics_org, name="Analytics")
        self._setup_instance_group_mapping(analytics_team)

        period = get_previous_day(at=now() + relativedelta(days=1))

        _create_event(
            event="$ai_generation",
            team=analytics_team,
            distinct_id="user_posthog_code",
            timestamp=period.start + relativedelta(hours=1),
            properties={
                "team_id": self.org_1_team_1.id,
                "$ai_trace_id": "trace_posthog_code",
                "$ai_total_cost_usd": 4.0,  # 4.0 USD * 100 * 1.0 (no markup) = 400 credits
                "$ai_billable": billable,
                "ai_product": "posthog_code",
                "$group_1": "https://us.posthog.com",
            },
        )

        flush_persons_and_events()

        result = get_teams_with_posthog_code_credits_used_in_period(period.start, period.end)

        expected = [(self.org_1_team_1.id, expected_credits)] if expected_credits is not None else []
        self.assertEqual(result, expected)


class TestTaskSandboxUsageReport(APIBaseTest):
    PERIOD_START = datetime(2026, 1, 2, tzinfo=UTC)
    PERIOD_END = datetime(2026, 1, 3, tzinfo=UTC)

    def _session(self, **overrides: Any) -> None:
        # String-based model access (like ErrorTrackingIssue above): the tasks product
        # only exposes its facade to static imports from the posthog module.
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        SandboxSession = apps.get_model("tasks", "SandboxSession")

        task = Task.objects.create(team=self.team, title="t", description="", origin_product="user_created")
        run = TaskRun.objects.create(task=task, team=self.team)
        defaults: dict = {
            "team": self.team,
            "task_run": run,
            "sandbox_id": f"sb-{SandboxSession.objects.unscoped().count()}",
            "cpu_cores": 4.0,
            "memory_gb": 16.0,
            "ttl_seconds": 6 * 60 * 60,
            "created_at": datetime(2026, 1, 2, 1, tzinfo=UTC),
            "user_attributed_at": datetime(2026, 1, 2, 1, tzinfo=UTC),
            "ended_at": datetime(2026, 1, 2, 2, tzinfo=UTC),
        }
        defaults.update(overrides)
        defaults.setdefault("ttl_expires_at", defaults["created_at"] + timedelta(seconds=defaults["ttl_seconds"]))
        SandboxSession.objects.unscoped().create(**defaults)

    def test_counts_attributed_in_period_usage_only(self) -> None:
        from posthog.tasks.usage_report import get_teams_with_task_sandbox_usage_in_period

        self._session()
        self._session(user_attributed_at=None, ended_at=None)
        self._session(
            created_at=datetime(2026, 1, 1, 20, tzinfo=UTC),
            user_attributed_at=datetime(2026, 1, 1, 22, tzinfo=UTC),
            ended_at=datetime(2026, 1, 2, 6, tzinfo=UTC),
            ttl_seconds=24 * 60 * 60,
        )

        usage = get_teams_with_task_sandbox_usage_in_period(self.PERIOD_START, self.PERIOD_END)

        # 1h fully in period + the in-period 6h slice of the boundary-spanning session.
        self.assertEqual(usage.seconds, [(self.team.id, 7 * 3600)])
        self.assertEqual(usage.cpu_core_seconds, [(self.team.id, 7 * 3600 * 4)])
        self.assertEqual(usage.memory_gib_seconds, [(self.team.id, 7 * 3600 * 16)])

    def test_has_non_zero_usage_counts_task_sandbox_seconds(self) -> None:
        import dataclasses

        from posthog.tasks.usage_report import UsageReportCounters, has_non_zero_usage

        zero = {field.name: 0 for field in dataclasses.fields(UsageReportCounters)}

        self.assertFalse(has_non_zero_usage(UsageReportCounters(**zero)))
        self.assertTrue(has_non_zero_usage(UsageReportCounters(**{**zero, "task_sandbox_seconds_in_period": 5})))


class TestPostHogCodeComputeUsageReport(SimpleTestCase):
    def test_component_contract_uses_integer_historical_metric_types(self) -> None:
        from posthog.tasks.usage_report import UsageReportCounters

        component_metrics = {
            "posthog_code_token_credits_used_in_period",
            "sandbox_compute_credits_used_in_period",
            "sandbox_compute_cpu_millicore_seconds_in_period",
            "sandbox_compute_memory_mib_seconds_in_period",
        }

        assert all(UsageReportCounters.__annotations__[metric] is int for metric in component_metrics)
        assert "sandbox_compute_cpu_core_seconds_in_period" not in UsageReportCounters.__annotations__
        assert "sandbox_compute_memory_gib_seconds_in_period" not in UsageReportCounters.__annotations__

    def test_combined_credits_reconcile_with_components(self) -> None:
        from posthog.tasks.usage_report import combine_posthog_code_credits

        assert combine_posthog_code_credits(123, 45) == 168

    def test_ai_compute_credits_add_to_ai_credits_and_not_to_posthog_code(self) -> None:
        from collections import defaultdict

        from posthog.tasks.usage_report import _get_team_report

        team = Team(id=7)
        all_data: dict[str, dict[int, int]] = defaultdict(dict)
        all_data["teams_with_ai_credits_used_in_period"] = {team.id: 120}
        all_data["teams_with_ai_compute_credits_used_in_period"] = {team.id: 45}
        all_data["teams_with_posthog_code_credits_used_in_period"] = {team.id: 10}
        all_data["teams_with_sandbox_compute_credits_used_in_period"] = {team.id: 3}

        report = _get_team_report(all_data, team)

        assert report.ai_credits_used_in_period == 165
        assert report.ai_compute_credits_used_in_period == 45
        assert report.posthog_code_credits_used_in_period == 13
        assert report.sandbox_compute_credits_used_in_period == 3

    def test_ai_credits_are_unchanged_without_an_ai_compute_key(self) -> None:
        from collections import defaultdict

        from posthog.tasks.usage_report import _get_team_report

        team = Team(id=7)
        all_data: dict[str, dict[int, int]] = defaultdict(dict)
        all_data["teams_with_ai_credits_used_in_period"] = {team.id: 120}

        report = _get_team_report(all_data, team)

        assert report.ai_credits_used_in_period == 120
        assert report.ai_compute_credits_used_in_period == 0

    @patch("posthog.tasks.usage_report.capture_exception")
    @patch("posthog.tasks.usage_report.get_billable_sandbox_compute_usage_by_team")
    def test_invalid_compute_configuration_is_observed_without_breaking_report(
        self, mock_compute: MagicMock, mock_capture: MagicMock
    ) -> None:
        from posthog.tasks.usage_report import get_teams_with_billable_sandbox_compute_usage_in_period

        from products.tasks.backend.facade.billing import ComputeRateCardConfigurationError, SandboxComputeUsageByTeam

        error = ComputeRateCardConfigurationError("invalid")
        mock_compute.side_effect = error

        result = get_teams_with_billable_sandbox_compute_usage_in_period(
            datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC)
        )

        assert result == SandboxComputeUsageByTeam([], [], [])
        mock_capture.assert_called_once_with(error)

    @patch("retry.api.time.sleep")
    @patch("posthog.tasks.usage_report.capture_exception")
    @patch("posthog.tasks.usage_report.get_billable_sandbox_compute_usage_by_team")
    def test_transient_compute_failure_propagates_after_retries(
        self, mock_compute: MagicMock, mock_capture: MagicMock, _mock_sleep: MagicMock
    ) -> None:
        from posthog.tasks.usage_report import QUERY_RETRIES, get_teams_with_billable_sandbox_compute_usage_in_period

        mock_compute.side_effect = RuntimeError("transient database failure")

        with self.assertRaises(RuntimeError):
            get_teams_with_billable_sandbox_compute_usage_in_period(
                datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC)
            )

        assert mock_compute.call_count == QUERY_RETRIES
        mock_capture.assert_not_called()


class TestSendUsage(LicensedTestMixin, ClickhouseDestroyTablesMixin, APIBaseTest):
    clickhouse_reset_materialized_event_properties = ("$exception_values",)

    def setUp(self) -> None:
        super().setUp()

        self.team2 = Team.objects.create(organization=self.organization)

        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-08T14:01:01Z",
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-09T12:01:01Z",
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-09T13:01:01Z",
        )
        _create_event(
            event="$$internal_metrics_shouldnt_be_billed",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-09T13:01:01Z",
        )
        _create_event(
            event="$exception",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-09T13:01:01Z",
            properties={"$exception_issue_id": "should_not_be_counted"},
        )
        _create_event(
            event="$pageview",
            team=self.team2,
            distinct_id=1,
            timestamp="2021-10-09T14:01:01Z",
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-10T14:01:01Z",
        )
        flush_persons_and_events()
        TEST_clear_instance_license_cache()

    def _assert_queued_report(self, mock_producer: MagicMock, expected_report: dict[str, Any]) -> None:
        # Assert on the decoded payload rather than the compressed bytes: `teams` is keyed by
        # team id in whatever order Postgres hands the rows back, so two runs of an identical
        # report serialize to different JSON — and therefore different gzip — bytes.
        mock_producer.send_message.assert_called_once()
        kwargs = mock_producer.send_message.call_args.kwargs
        assert kwargs["message_attributes"] == {
            "content_encoding": "gzip",
            "content_type": "application/json",
        }
        assert json.loads(gzip.decompress(base64.b64decode(kwargs["message_body"]))) == {
            "organization_id": str(self.organization.id),
            "usage_report": expected_report,
        }

    def _usage_report_response(self) -> Any:
        # A roughly correct billing response
        return {
            "customer": {
                "billing_period": {
                    "current_period_start": "2021-10-01T00:00:00Z",
                    "current_period_end": "2021-10-31T00:00:00Z",
                },
                "usage_summary": {
                    "events": {"usage": 10000, "limit": None},
                    "recordings": {
                        "usage": 1000,
                        "limit": None,
                    },
                    "rows_synced": {
                        "usage": 1000,
                        "limit": None,
                    },
                    "feature_flag_requests": {
                        "usage": 1000,
                        "limit": None,
                    },
                    "api_queries_read_bytes": {
                        "usage": 1024,
                        "limit": None,
                    },
                },
            }
        }

    @time_machine.travel("2021-10-10T23:01:00Z", tick=False)
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_send_usage(self, mock_get_sqs_producer: MagicMock, mock_client: MagicMock) -> None:
        mockresponse = Mock()
        mockresponse.status_code = 200
        mockresponse.json = lambda: self._usage_report_response()
        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog

        mock_producer = MagicMock()
        mock_get_sqs_producer.return_value = mock_producer

        period = get_previous_day()
        all_reports = _get_all_org_reports(period=period)

        full_report_as_dict = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(all_reports[str(self.organization.id)], get_instance_metadata(period))
        )

        send_all_org_usage_reports(dry_run=False)
        license = License.objects.first()
        assert license

        self._assert_queued_report(mock_producer, full_report_as_dict)

        # mock_posthog.capture.assert_any_call(
        #     get_machine_id(),
        #     "organization usage report",
        #     {**full_report_as_dict, "scope": "machine"},
        #     groups={"instance": ANY},
        #     timestamp=None,
        # )

    @parameterized.expand([("both",), ("realtime",)])
    @time_machine.travel("2021-10-10T23:01:00Z", tick=False)
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_send_usage_ignores_usage_counter_modes(
        self, mode: str, mock_get_sqs_producer: MagicMock, mock_client: MagicMock
    ) -> None:
        mock_producer = MagicMock()
        mock_get_sqs_producer.return_value = mock_producer
        usage_records = MagicMock(
            return_value=[
                _UsageRecordRow(
                    team_id=self.team.id,
                    organization_id=str(self.organization.id),
                    usage_key="workflow_emails_sent",
                    unit="invocations",
                    quantity=16,
                )
            ]
        )

        with (
            self.settings(USAGE_COUNTER_REALTIME_MODES=f"workflow-emails:{mode}"),
            patch(
                "posthog.tasks.usage_report.get_teams_with_workflow_emails_sent_in_period",
                return_value=[(self.team.id, 24)],
            ),
            patch("posthog.tasks.usage_report._query_usage_records", usage_records),
        ):
            send_all_org_usage_reports(dry_run=False)

        mock_producer.send_message.assert_called_once()
        message = json.loads(
            gzip.decompress(base64.b64decode(mock_producer.send_message.call_args.kwargs["message_body"]))
        )
        report = message["usage_report"]
        assert report["workflow_emails_sent_in_period"] == 24
        assert "usage_sources" not in report
        assert "counter_comparisons" not in report
        usage_records.assert_not_called()

    @parameterized.expand([("gateway_rows", True), ("route_not_found", False)])
    @time_machine.travel("2021-10-10T23:01:00Z", tick=False)
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_send_usage_adds_ai_gateway_usage_for_a_flagged_organization(
        self, _name: str, route_exists: bool, mock_get_sqs_producer: MagicMock, mock_client: MagicMock
    ) -> None:
        mock_producer = MagicMock()
        mock_get_sqs_producer.return_value = mock_producer
        organization_id = str(self.organization.id)
        period = get_previous_day()
        expected_report = _get_full_org_usage_report_as_dict(
            _get_full_org_usage_report(
                _get_all_org_reports(period=period)[organization_id], get_instance_metadata(period)
            )
        )
        if route_exists:
            row = _gateway_row(
                organization_id, "inbox_usage", interval_start="2021-10-09T00:00:00Z", credit_paid=1_500_000
            )
            gateway_answer = _gateway_response([row], final_through="2021-10-10T00:30:00Z")
            expected_report.update(dict.fromkeys(AI_GATEWAY_USAGE_KEYS, 0))
            expected_report["inbox_usage_credit_paid_micros_in_period"] = 1_500_000
        else:
            gateway_answer = _gateway_response([], status=404)

        with (
            self.settings(AI_GATEWAY_INTERNAL_URL="http://gw", AI_GATEWAY_INTERNAL_TOKEN="tok"),
            patch("posthog.llm.gateway_internal_client.httpx.get", return_value=gateway_answer),
            patch(
                "posthog.tasks.usage_report.posthoganalytics.feature_enabled",
                side_effect=_ai_prepaid_credits_for(organization_id),
            ),
        ):
            send_all_org_usage_reports(dry_run=False)

        self._assert_queued_report(mock_producer, expected_report)

    @time_machine.travel("2021-10-10T23:01:00Z", tick=False)
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_send_usage_cloud(self, mock_get_sqs_producer: MagicMock, mock_client: MagicMock) -> None:
        with self.is_cloud(True):
            mockresponse = Mock()
            mockresponse.status_code = 200
            mockresponse.json = lambda: self._usage_report_response()
            mock_posthog = MagicMock()
            mock_client.return_value = mock_posthog

            mock_producer = MagicMock()
            mock_get_sqs_producer.return_value = mock_producer

            period = get_previous_day()
            all_reports = _get_all_org_reports(period=period)

            full_report_as_dict = _get_full_org_usage_report_as_dict(
                _get_full_org_usage_report(
                    all_reports[str(self.organization.id)],
                    get_instance_metadata(period),
                )
            )
            send_all_org_usage_reports(dry_run=False)
            license = License.objects.first()
            assert license

            self._assert_queued_report(mock_producer, full_report_as_dict)

            # mock_posthog.capture.assert_any_call(
            #     self.user.distinct_id,
            #     "organization usage report",
            #     {**full_report_as_dict, "scope": "user"},
            #     groups={
            #         "instance": "http://localhost:8010",
            #         "organization": str(self.organization.id),
            #     },
            #     timestamp=None,
            # )

    # @freeze_time("2021-10-10T23:01:00Z")
    # @patch("posthog.tasks.usage_report.sync_execute", side_effect=Exception())
    # @patch("posthog.tasks.usage_report.get_ph_client")
    # @patch("ee.sqs.SQSProducer.get_sqs_producer")
    # def test_send_usage_cloud_exception(
    #     self,
    #     mock_get_sqs_producer: MagicMock,
    #     mock_client: MagicMock,
    #     mock_sync_execute: MagicMock,
    #     mock_capture_exception: MagicMock,
    # ) -> None:
    #     with pytest.raises(Exception):
    #         with self.is_cloud(True):
    #             mockresponse = Mock()
    #             mock_get_sqs_producer.return_value = MagicMock()
    #             mockresponse.status_code = 200
    #             mockresponse.json = lambda: self._usage_report_response()
    #             mock_posthog = MagicMock()
    #             mock_client.return_value = mock_posthog
    #             send_all_org_usage_reports(dry_run=False)
    #     assert mock_capture_exception.call_count == 1

    @patch("posthog.tasks.usage_report.get_ph_client")
    def test_capture_event_called_with_string_timestamp(self, mock_client: MagicMock) -> None:
        organization = Organization.objects.create()
        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog
        capture_event(
            pha_client=mock_client,
            name="test event",
            organization_id=organization.id,
            properties={"prop1": "val1"},
            timestamp="2021-10-10T23:01:00.00Z",
        )
        assert mock_client.capture.call_args[1]["timestamp"] == datetime(2021, 10, 10, 23, 1, tzinfo=tzutc())
        assert mock_client.capture.call_args.kwargs["properties"]["$update_person_last_seen_at"] is False

    @patch("posthog.tasks.report_utils.is_cloud", return_value=True)
    def test_capture_event_skips_group_identify_without_group_properties(self, mock_is_cloud: MagicMock) -> None:
        organization = Organization.objects.create()
        mock_client = MagicMock()

        capture_event(
            pha_client=mock_client,
            name="test event",
            organization_id=str(organization.id),
            properties={"prop1": "val1", "$update_person_last_seen_at": True},
        )

        mock_client.group_identify.assert_not_called()
        assert mock_client.capture.call_args.kwargs["properties"]["$update_person_last_seen_at"] is False

    @parameterized.expand([("queue_drains", True), ("queue_stuck", False)])
    @time_machine.travel("2021-10-10T23:01:00Z", tick=False)
    @patch("posthog.tasks.usage_report.USAGE_REPORT_QUEUE_CHECK_INTERVAL", 1)
    @patch("posthog.tasks.usage_report._wait_for_usage_reports_queue")
    @patch("posthog.tasks.usage_report.capture_report")
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_send_usage_waits_for_the_queue_until_it_stops_draining(
        self,
        _name: str,
        queue_drains: bool,
        mock_get_sqs_producer: MagicMock,
        mock_client: MagicMock,
        mock_capture_report: MagicMock,
        mock_wait: MagicMock,
    ) -> None:
        mock_wait.return_value = queue_drains
        for _ in range(2):
            Team.objects.create(organization=Organization.objects.create())

        send_all_org_usage_reports(dry_run=False)

        published = mock_capture_report.delay.call_count
        assert published >= 3
        assert mock_wait.call_count == (published if queue_drains else 1)

    @time_machine.travel("2021-10-10T23:01:00Z", tick=False)
    @patch("posthog.tasks.usage_report.USAGE_REPORT_QUEUE_CHECK_INTERVAL", 1)
    @patch("posthog.tasks.usage_report.USAGE_REPORT_QUEUE_MAX_TOTAL_WAIT_SECONDS", 0)
    @patch("posthog.tasks.usage_report.time.sleep", side_effect=AssertionError("waited past the total wait budget"))
    @patch("posthog.tasks.usage_report.capture_report")
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_send_usage_stops_pacing_once_the_total_wait_budget_is_spent(
        self,
        mock_get_sqs_producer: MagicMock,
        mock_client: MagicMock,
        mock_capture_report: MagicMock,
        _mock_sleep: MagicMock,
    ) -> None:
        broker = _FakeBrokerClient(USAGE_REPORT_QUEUE_MAX_DEPTH + 1)
        for _ in range(2):
            Team.objects.create(organization=Organization.objects.create())

        with patch("posthog.tasks.usage_report.get_celery_broker_client", return_value=broker):
            send_all_org_usage_reports(dry_run=False)

        assert broker.keys_read == ["usage_reports"]


class TestSendNoUsage(LicensedTestMixin, ClickhouseDestroyTablesMixin, APIBaseTest):
    clickhouse_reset_materialized_event_properties = ("$exception_values",)

    @time_machine.travel("2021-10-10T23:01:00Z", tick=False)
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("requests.post")
    def test_usage_not_sent_if_zero(self, mock_post: MagicMock, mock_client: MagicMock) -> None:
        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog

        send_all_org_usage_reports(dry_run=False)

        mock_post.assert_not_called()


class TestSendUsageNoLicense(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        materialize("events", "$exception_values")

    @time_machine.travel("2021-10-10T23:01:00Z", tick=False)
    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("requests.post")
    def test_no_license(self, mock_post: MagicMock, mock_client: MagicMock) -> None:
        TEST_clear_instance_license_cache()
        # Same test, we just don't include the LicensedTestMixin so no license
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-08T14:01:01Z",
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-09T12:01:01Z",
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-09T13:01:01Z",
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-09T14:01:01Z",
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-10T14:01:01Z",
        )

        flush_persons_and_events()

        send_all_org_usage_reports()

        mock_post.assert_not_called()


class TestBillableTeams(TestCase):
    @parameterized.expand(
        [
            (batch_size, organization_ids, buffer_teams)
            for batch_size, organization_ids in [(1, None), (2, None), (10, []), (2, [str(UUID(int=3))])]
            for buffer_teams in (False, True)
        ]
    )
    def test_get_teams_for_usage_reports(
        self, batch_size: int, organization_ids: list[str] | None, buffer_teams: bool
    ) -> None:
        org_last = Organization.objects.create(id=UUID(int=3), name="Last")
        org_first = Organization.objects.create(id=UUID(int=1), name="First")
        org_demo = Organization.objects.create(id=UUID(int=2), name="Demo only")
        org_internal = Organization.objects.create(id=UUID(int=4), name="Internal", for_internal_metrics=True)
        first_team = Team.objects.create(organization=org_first, name="First project")
        last_team = Team.objects.create(organization=org_last, name="Last project")
        second_team = Team.objects.create(organization=org_first, name="Second project")
        Team.objects.create(organization=org_demo, is_demo=True)
        Team.objects.create(organization=org_first, is_demo=True)
        Team.objects.create(organization=org_internal)

        org_count = 1 if organization_ids else 3
        expected_queries = 2 * ((org_count + batch_size - 1) // batch_size) + int(org_count % batch_size == 0)
        with (
            patch("posthog.tasks.usage_report.BILLING_ORGANIZATION_BATCH_SIZE", batch_size),
            self.assertNumQueries(expected_queries),
        ):
            teams = list(
                iter_billable_teams(
                    team_fields=("id", "name"),
                    organization_fields=("id", "name", "created_at"),
                    organization_ids=organization_ids,
                    buffer_teams=True,
                )
                if buffer_teams
                else _get_teams_for_usage_reports(organization_ids=organization_ids)
            )

        expected_teams = [last_team] if organization_ids else [first_team, second_team, last_team]
        assert [team.id for team in teams] == [team.id for team in expected_teams]
        with self.assertNumQueries(0):
            for team, expected in zip(teams, expected_teams):
                assert team.name == expected.name
                assert team.organization.id == expected.organization.id
                assert team.organization.name == expected.organization.name
                assert team.organization.created_at == expected.organization.created_at
            if not organization_ids:
                assert teams[0].organization is teams[1].organization

        with self.assertNumQueries(1):
            assert teams[0].organization.for_internal_metrics is False

    def test_buffered_teams_survive_closed_server_cursors(self) -> None:
        org = Organization.objects.create()
        first_team = Team.objects.create(organization=org)
        second_team = Team.objects.create(organization=org)

        with patch.dict(connection.settings_dict, DISABLE_SERVER_SIDE_CURSORS=False):
            teams = iter_billable_teams(team_fields=("id",), organization_fields=("id",), buffer_teams=True)
            first = next(teams)
            with connection.cursor() as cursor:
                cursor.execute("CLOSE ALL")
            rest = list(teams)

        assert [team.id for team in [first, *rest]] == [first_team.id, second_team.id]

    def test_team_moved_to_a_later_organization_during_the_scan_is_reported_once(self) -> None:
        org_first = Organization.objects.create(id=UUID(int=1), name="First")
        org_last = Organization.objects.create(id=UUID(int=2), name="Last")
        moved_team = Team.objects.create(organization=org_first, name="Moved project")

        with patch("posthog.tasks.usage_report.BILLING_ORGANIZATION_BATCH_SIZE", 1):
            teams = _get_teams_for_usage_reports()
            first = next(teams)
            Team.objects.filter(id=moved_team.id).update(organization=org_last)
            rest = list(teams)

        assert [team.id for team in [first, *rest]] == [moved_team.id]
        assert first.organization.id == org_first.id


@time_machine.travel("2021-10-10T23:01:00Z", tick=False)
class TestOrganizationFiltering(LicensedTestMixin, ClickhouseDestroyTablesMixin, APIBaseTest):
    """Test organization_ids filtering for send_all_org_usage_reports"""

    clickhouse_reset_materialized_event_properties = ("$exception_values",)

    def setUp(self) -> None:
        super().setUp()

        # Create additional organizations with teams
        self.org2 = Organization.objects.create(name="Org 2")
        self.team2 = Team.objects.create(organization=self.org2)

        self.org3 = Organization.objects.create(name="Org 3")
        self.team3 = Team.objects.create(organization=self.org3)

        # Create events for all orgs
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id=1,
            timestamp="2021-10-09T12:01:01Z",
        )
        _create_event(
            event="$pageview",
            team=self.team2,
            distinct_id=1,
            timestamp="2021-10-09T14:01:01Z",
        )
        _create_event(
            event="$pageview",
            team=self.team3,
            distinct_id=1,
            timestamp="2021-10-09T16:01:01Z",
        )
        flush_persons_and_events()
        TEST_clear_instance_license_cache()

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_filter_to_single_organization(self, mock_get_sqs_producer: MagicMock, mock_client: MagicMock) -> None:
        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog
        mock_producer = MagicMock()
        mock_get_sqs_producer.return_value = mock_producer

        send_all_org_usage_reports(dry_run=False, organization_ids=[str(self.organization.id)])

        # Should only send one message (for org1)
        assert mock_producer.send_message.call_count == 1

        # Verify the sent org ID
        call_args = mock_producer.send_message.call_args
        message_body = call_args.kwargs["message_body"]
        decompressed = gzip.decompress(base64.b64decode(message_body))
        data = json.loads(decompressed)

        assert data["organization_id"] == str(self.organization.id)
        assert data["usage_report"]["organization_id"] == str(self.organization.id)

        capture_calls = [
            call for call in mock_posthog.capture.call_args_list if call[1].get("event") == "usage reports complete"
        ]
        assert len(capture_calls) == 1
        properties = capture_calls[0][1]["properties"]
        assert properties["filtered"] is True
        assert properties["requested_org_count"] == 1
        assert properties["total_orgs"] == 1
        assert properties.get("requested_missing_org_count") is None

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_filter_to_multiple_organizations(self, mock_get_sqs_producer: MagicMock, mock_client: MagicMock) -> None:
        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog
        mock_producer = MagicMock()
        mock_get_sqs_producer.return_value = mock_producer

        org_ids = [str(self.organization.id), str(self.org2.id)]
        send_all_org_usage_reports(dry_run=False, organization_ids=org_ids)

        # Should send two messages
        assert mock_producer.send_message.call_count == 2

        # Verify both org IDs were sent
        sent_org_ids = []
        for call in mock_producer.send_message.call_args_list:
            message_body = call.kwargs["message_body"]
            decompressed = gzip.decompress(base64.b64decode(message_body))
            data = json.loads(decompressed)
            sent_org_ids.append(data["organization_id"])

        assert set(sent_org_ids) == set(org_ids)

        capture_calls = [
            call for call in mock_posthog.capture.call_args_list if call[1].get("event") == "usage reports complete"
        ]
        properties = capture_calls[0][1]["properties"]
        assert properties["filtered"] is True
        assert properties["requested_org_count"] == 2
        assert properties["total_orgs"] == 2
        assert properties.get("requested_missing_org_count") is None

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_filter_with_missing_organization(self, mock_get_sqs_producer: MagicMock, mock_client: MagicMock) -> None:
        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog
        mock_producer = MagicMock()
        mock_get_sqs_producer.return_value = mock_producer

        fake_org_id = str(uuid4())

        send_all_org_usage_reports(dry_run=False, organization_ids=[fake_org_id])

        # Should not send any messages
        mock_producer.send_message.assert_not_called()

        capture_calls = [
            call for call in mock_posthog.capture.call_args_list if call[1].get("event") == "usage reports complete"
        ]
        assert len(capture_calls) == 1
        properties = capture_calls[0][1]["properties"]
        assert properties["filtered"] is True
        assert properties["requested_org_count"] == 1
        assert properties["requested_missing_org_count"] == 1
        assert properties["total_orgs"] == 0

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_filter_with_mix_of_found_and_missing(
        self, mock_get_sqs_producer: MagicMock, mock_client: MagicMock
    ) -> None:
        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog
        mock_producer = MagicMock()
        mock_get_sqs_producer.return_value = mock_producer

        fake_org_id1 = str(uuid4())
        fake_org_id2 = str(uuid4())
        org_ids = [
            str(self.organization.id),
            fake_org_id1,
            str(self.org2.id),
            fake_org_id2,
        ]

        send_all_org_usage_reports(dry_run=False, organization_ids=org_ids)

        # Should send two messages (for the 2 existing orgs)
        assert mock_producer.send_message.call_count == 2

        # Verify correct org IDs were sent
        sent_org_ids = []
        for call in mock_producer.send_message.call_args_list:
            message_body = call.kwargs["message_body"]
            decompressed = gzip.decompress(base64.b64decode(message_body))
            data = json.loads(decompressed)
            sent_org_ids.append(data["organization_id"])

        assert set(sent_org_ids) == {str(self.organization.id), str(self.org2.id)}

        capture_calls = [
            call for call in mock_posthog.capture.call_args_list if call[1].get("event") == "usage reports complete"
        ]
        properties = capture_calls[0][1]["properties"]
        assert properties["filtered"] is True
        assert properties["requested_org_count"] == 4
        assert properties["requested_missing_org_count"] == 2
        assert properties["total_orgs"] == 2

    @patch("posthog.tasks.usage_report.get_ph_client")
    @patch("ee.sqs.SQSProducer.get_sqs_producer")
    def test_no_filter_processes_all_organizations(
        self, mock_get_sqs_producer: MagicMock, mock_client: MagicMock
    ) -> None:
        mock_posthog = MagicMock()
        mock_client.return_value = mock_posthog
        mock_producer = MagicMock()
        mock_get_sqs_producer.return_value = mock_producer

        send_all_org_usage_reports(dry_run=False)

        # Should send three messages (one for each org)
        assert mock_producer.send_message.call_count == 3

        # Verify telemetry shows unfiltered
        capture_calls = [
            call for call in mock_posthog.capture.call_args_list if call[1].get("event") == "usage reports complete"
        ]
        properties = capture_calls[0][1]["properties"]
        assert properties["filtered"] is False
        assert properties.get("requested_org_count") is None
        assert properties.get("requested_missing_org_count") is None
        assert properties["total_orgs"] == 3


class TestCalendarAlignedQuerySplitting(SimpleTestCase):
    @patch("posthog.tasks.usage_report.sync_execute")
    def test_uses_midnight_boundaries(self, mock_sync_execute: MagicMock) -> None:
        mock_sync_execute.side_effect = [[(1, 1)], [(1, 2)], [(1, 3)]]
        begin = datetime(2023, 1, 1, 12, 0)
        end = datetime(2023, 1, 3, 12, 0)

        result = _execute_calendar_aligned_split_query(
            begin=begin,
            end=end,
            query_template="SELECT team_id, count() FROM events",
            params={},
            num_splits=12,
        )

        self.assertEqual(result, [(1, 6)])
        self.assertEqual(
            [call.args[1] for call in mock_sync_execute.call_args_list],
            [
                {"begin": begin, "end": datetime(2023, 1, 2)},
                {"begin": datetime(2023, 1, 2), "end": datetime(2023, 1, 3)},
                {"begin": datetime(2023, 1, 3), "end": end},
            ],
        )

    # The materialized-column lookup reads an instance setting from Postgres, which this class forbids.
    @patch("posthog.models.property.util.get_materialized_column_for_property", return_value=None)
    @patch("posthog.tasks.usage_report.sync_execute")
    def test_mcp_analytics_counts_sum_per_metric_across_splits_and_teams(
        self, mock_sync_execute: MagicMock, _mock_materialized_column: MagicMock
    ) -> None:
        # A period spanning 3 days splits 3 ways, so a team's count for one event arrives in
        # pieces that must be added, not overwritten, and kept separate per team and per event.
        quality = (0,) * len(MCP_TOOL_CALL_QUALITY_METRICS)
        mock_sync_execute.side_effect = [
            [(1, 0, 0, 2, 0, 0, 0, 0, 0, 1, 2, *quality), (2, 0, 0, 5, 0, 0, 0, 0, 0, 0, 0, *quality)],
            [(1, 0, 0, 3, 7, 0, 0, 0, 0, 2, 2, *quality)],
            [
                (1, 0, 0, 4, 0, 0, 0, 0, 0, 0, 0, *quality),
                (4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, *quality),
                (3, 0, 0, 0, 0, 0, 0, 0, 0, 4, 5, *quality),
            ],
        ]

        result = _get_mcp_analytics_event_metric_counts(
            begin=datetime(2023, 1, 1, 12, 0), end=datetime(2023, 1, 3, 12, 0)
        )

        self.assertEqual(sorted(result["mcp_initialize_events"]), [(1, 9), (2, 5)])
        self.assertEqual(result["mcp_tools_list_events"], [(1, 7)])
        # Every metric key is present even when no row mentioned it, so `_get_all_usage_data`
        # never KeyErrors on a quiet event.
        self.assertEqual(result["mcp_prompts_list_events"], [])
        self.assertEqual(sorted(result["web_mcp_events"]), [(1, 3), (3, 4)])
        self.assertEqual(sorted(result["web_mcp_raw_event_rows"]), [(1, 4), (3, 5)])
        self.assertEqual(
            set(result),
            {
                *MCP_ANALYTICS_EVENT_METRICS.values(),
                "web_mcp_events",
                "web_mcp_raw_event_rows",
                *MCP_TOOL_CALL_QUALITY_METRICS,
            },
        )


class TestQuerySplitting(ClickhouseDestroyTablesMixin, ClickhouseTestMixin, TestCase):
    clickhouse_reset_materialized_event_properties = ("$exception_values",)

    def setUp(self) -> None:
        super().setUp()

        # Clear existing Django data
        Team.objects.all().delete()
        Project.objects.all().delete()
        Organization.objects.all().delete()

        # Create analytics team for AI credits tests (team 2 for US region). The explicit
        # pk doesn't advance the id sequence, so bump it past the max to keep the auto-pk
        # team below from being handed id 2 and colliding.
        analytics_org = Organization.objects.create(name="PostHog Analytics")
        self.analytics_team = Team.objects.create(id=2, organization=analytics_org, name="Analytics")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT setval(pg_get_serial_sequence('posthog_team', 'id'), (SELECT MAX(id) FROM posthog_team))"
            )

        # Create a fresh team for testing
        self.team = Team.objects.create(organization=Organization.objects.create(name="test"))

        # Create test events across a time period
        self.begin = datetime(2023, 1, 1, 0, 0)
        self.end = datetime(2023, 1, 2, 0, 0)

        # Create 10 events in the time period
        for i in range(10):
            _create_event(
                event="test_event",
                team=self.team,
                distinct_id=f"user_{i}",
                timestamp=self.begin + relativedelta(hours=i),
                properties={},
                person_mode="propertyless",
            )

        # Create some events with person_mode for enhanced persons test
        for i in range(5):
            _create_event(
                event="enhanced_event",
                team=self.team,
                distinct_id=f"enhanced_user_{i}",
                timestamp=self.begin + relativedelta(hours=i),
                properties={"$lib": "web"},
                person_mode="full",
            )

        # Create survey sent and feature flag called events
        for i in range(3):
            _create_event(
                event="survey sent",
                team=self.team,
                distinct_id=f"survey_user_{i}",
                timestamp=self.begin + relativedelta(hours=i),
                properties={"survey_id": f"survey_{i}"},
                person_mode="full",
            )

        for i in range(3):
            _create_event(
                event="$feature_flag_called",
                team=self.team,
                distinct_id=f"ff_user_{i}",
                timestamp=self.begin + relativedelta(hours=i),
                properties={"$feature_flag": f"flag_{i}"},
                person_mode="full",
            )

        for i in range(3):
            _create_event(
                event="$experiment_exposure",
                team=self.team,
                distinct_id=f"exposure_user_{i}",
                timestamp=self.begin + relativedelta(hours=i),
                properties={"$feature_flag": f"flag_{i}"},
                person_mode="full",
            )

        # Create various types of AI events that should NOT be counted in billable events
        # $ai_generation events
        for i in range(3):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=f"ai_gen_user_{i}",
                timestamp=self.begin + relativedelta(hours=i),
                properties={
                    "$ai_model": "gpt-4",
                    "$ai_provider": "openai",
                    "$ai_input_tokens": 100,
                    "$ai_output_tokens": 50,
                },
                person_mode="full",
            )

        # $ai_span events
        for i in range(2):
            _create_event(
                event="$ai_span",
                team=self.team,
                distinct_id=f"ai_span_user_{i}",
                timestamp=self.begin + relativedelta(hours=i),
                properties={
                    "$ai_trace_id": f"trace_{i}",
                    "$ai_span_id": f"span_{i}",
                },
                person_mode="full",
            )

        # $ai_trace events
        _create_event(
            event="$ai_trace",
            team=self.team,
            distinct_id="ai_trace_user",
            timestamp=self.begin + relativedelta(hours=1),
            properties={
                "$ai_trace_id": "trace_1",
            },
            person_mode="full",
        )

        # $ai_embedding events
        for i in range(2):
            _create_event(
                event="$ai_embedding",
                team=self.team,
                distinct_id=f"ai_embed_user_{i}",
                timestamp=self.begin + relativedelta(hours=i),
                properties={
                    "$ai_model": "text-embedding-ada-002",
                    "$ai_provider": "openai",
                    "$ai_input_tokens": 50,
                },
                person_mode="full",
            )

        # $ai_feedback events
        _create_event(
            event="$ai_feedback",
            team=self.team,
            distinct_id="ai_feedback_user",
            timestamp=self.begin + relativedelta(hours=2),
            properties={
                "$ai_trace_id": "trace_1",
                "rating": 5,
            },
            person_mode="full",
        )

        # $ai_metric events
        _create_event(
            event="$ai_metric",
            team=self.team,
            distinct_id="ai_metric_user",
            timestamp=self.begin + relativedelta(hours=3),
            properties={
                "$ai_trace_id": "trace_1",
                "latency_ms": 250,
            },
            person_mode="full",
        )

        flush_persons_and_events()

    def test_get_teams_with_billable_event_count_in_period(self) -> None:
        """Test that get_teams_with_billable_event_count_in_period returns correct results after splitting and excludes AI events."""
        from posthog.tasks.usage_report import get_teams_with_billable_event_count_in_period

        # Run the function with our test data
        result = get_teams_with_billable_event_count_in_period(self.begin, self.end)

        # We should get 15 events for our team (10 test_event + 5 enhanced_event)
        # NOT counting: 3 survey sent, 3 $feature_flag_called, 3 $experiment_exposure, 10 AI events
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], self.team.id)
        self.assertEqual(result[0][1], 15)

        # Test with count_distinct=True
        result_distinct = get_teams_with_billable_event_count_in_period(self.begin, self.end, count_distinct=True)
        self.assertEqual(len(result_distinct), 1)
        self.assertEqual(result_distinct[0][0], self.team.id)
        # Should still be 15 since we created 15 distinct billable events (excluding AI events)
        self.assertEqual(result_distinct[0][1], 15)

    @parameterized.expand(
        [
            ("posthog-node-mcp", "node_mcp_events", "node_events"),
            ("posthog-python-mcp", "python_mcp_events", "python_events"),
            ("posthog-rs-mcp", "rust_mcp_events", "rust_events"),
            ("posthog-go-mcp", "go_mcp_events", "go_events"),
            ("posthog-ruby-mcp", "ruby_mcp_events", "ruby_events"),
        ]
    )
    def test_mcp_tool_calls_are_deduplicated_and_remain_billable_events(
        self, sdk_type: str, metric_name: str, parent_metric: str
    ) -> None:
        reporting_end = self.end + relativedelta(days=1)
        billable_result_before = get_teams_with_billable_event_count_in_period(
            self.begin, reporting_end, count_distinct=True
        )
        baseline_count = billable_result_before[0][1]

        tool_call_event_uuid = _create_event(
            event="$mcp_tool_call",
            team=self.team,
            distinct_id="mcp_user",
            timestamp=self.begin + relativedelta(hours=1),
            properties={"$lib": sdk_type},
        )
        _create_event(
            event="$mcp_tool_call",
            team=self.team,
            distinct_id="mcp_user",
            event_uuid=tool_call_event_uuid,
            timestamp=self.begin + relativedelta(hours=1),
            properties={"$lib": sdk_type},
        )
        _create_event(
            event="$mcp_tool_call",
            team=self.team,
            distinct_id="mcp_user",
            event_uuid=tool_call_event_uuid,
            timestamp=self.end + relativedelta(hours=1),
            properties={"$lib": sdk_type},
        )
        _create_event(
            event="$mcp_initialize",
            team=self.team,
            distinct_id="mcp_initialize_user",
            timestamp=self.begin + relativedelta(hours=3),
            properties={"$lib": sdk_type},
        )

        flush_persons_and_events()

        billable_result_after = get_teams_with_billable_event_count_in_period(
            self.begin, reporting_end, count_distinct=True
        )
        event_metrics = get_all_event_metrics_in_period(self.begin, reporting_end)

        self.assertEqual(billable_result_after, [(self.team.id, baseline_count + 3)])
        self.assertEqual(
            get_teams_with_mcp_event_count_in_period(self.begin, reporting_end),
            [(self.team.id, 3)],
        )
        self.assertEqual(dict(event_metrics[metric_name]).get(self.team.id), 3)
        self.assertEqual(dict(event_metrics["mcp_tool_call_events"]).get(self.team.id), 2)
        self.assertIsNone(dict(event_metrics[parent_metric]).get(self.team.id))

    @parameterized.expand([(False,), (True,)])
    def test_web_mcp_events_are_filtered_deduplicated_and_reported_per_team(self, materialize_interface: bool) -> None:
        if materialize_interface:
            self.enterContext(materialized("events", "$mcp_interface"))
            self.enterContext(materialized("events", "$lib"))
        sync_execute("SYSTEM STOP MERGES")
        self.addCleanup(sync_execute, "SYSTEM START MERGES")

        duplicate_web_events: list[tuple[str, str]] = []
        for lib, event in [
            ("web", "$mcp_tool_call"),
            ("web", "$mcp_tools_list"),
            ("js", "$mcp_tool_call"),
            ("custom-browser", "$mcp_tool_call"),
        ]:
            event_uuid = _create_event(
                event=event,
                team=self.team,
                distinct_id="webmcp_user",
                timestamp=self.begin + relativedelta(hours=1),
                properties={"$lib": lib, "$mcp_interface": "webmcp"},
            )
            if lib == "web":
                duplicate_web_events.append((event, event_uuid))
        # One insert collapses rows that share a sorting key, so the copies go in a second insert.
        flush_persons_and_events()
        for event, event_uuid in duplicate_web_events:
            _create_event(
                event=event,
                team=self.team,
                distinct_id="webmcp_user",
                event_uuid=event_uuid,
                timestamp=self.begin + relativedelta(hours=5),
                properties={"$lib": "web", "$mcp_interface": "webmcp"},
            )

        for event, interface, hours in [
            ("$pageview", "webmcp", 2),
            ("$exception", "webmcp", 2),
            ("$mcp_tool_call", "mcp", 2),
            ("$mcp_tool_call", None, 2),
            ("$mcp_tool_call", "webmcp", -1),
            ("$mcp_tool_call", "webmcp", 24),
        ]:
            _create_event(
                event=event,
                team=self.team,
                distinct_id="other_event_user",
                timestamp=self.begin + relativedelta(hours=hours),
                properties={"$lib": "web", "$mcp_interface": interface},
            )
        _create_event(
            event="$mcp_tool_call",
            team=self.analytics_team,
            distinct_id="other_team_webmcp_user",
            timestamp=self.begin,
            properties={"$lib": "web", "$mcp_interface": "webmcp"},
        )
        flush_persons_and_events()

        metrics = get_all_event_metrics_in_period(self.begin, self.end)
        assert dict(metrics["web_mcp_events"]) == {self.team.id: 2, self.analytics_team.id: 1}
        # 5 web events from setUp plus 4 in-period web events that are not WebMCP.
        assert dict(metrics["web_events"]) == {self.team.id: 9, self.analytics_team.id: 0}
        assert dict(metrics["web_lite_events"]) == {self.team.id: 1}
        assert dict(metrics["mcp_tool_call_events"]) == {self.team.id: 5, self.analytics_team.id: 1}
        assert dict(metrics["mcp_tools_list_events"]) == {self.team.id: 1}

        all_data: dict[str, dict[int, int]] = {
            destination: {}
            for spec in QUERY_INDEX.values()
            for destination in (spec.multi_keys_mapping.values() if spec.output == "multi" else [spec.name])
        }
        for metric, destination in QUERY_INDEX["all_event_metrics"].multi_keys_mapping.items():
            all_data[destination] = dict(metrics[metric])
        for team, expected_count in [(self.team, 2), (self.analytics_team, 1)]:
            report = dataclasses.asdict(_get_team_report(all_data, team))
            assert report["web_mcp_events_count_in_period"] == expected_count

    def test_mcp_metric_rows_are_bounded_for_unknown_event_names(self) -> None:
        event_uuid = uuid4()
        event_names = ["$mcp_tool_call", *(f"$mcp_custom_{index}" for index in range(32))]
        for event in event_names:
            _create_event(
                event=event,
                team=self.team,
                distinct_id="webmcp_cardinality_user",
                event_uuid=event_uuid,
                timestamp=self.begin + relativedelta(hours=1),
                properties={"$lib": "web", "$mcp_interface": "webmcp"},
            )
        flush_persons_and_events()

        with patch("posthog.tasks.usage_report.sync_execute", wraps=sync_execute) as execute:
            metrics = _get_mcp_analytics_event_metric_counts(self.begin, self.end)

        assert dict(metrics["web_mcp_events"]) == {self.team.id: len(event_names)}
        assert dict(metrics["mcp_tool_call_events"]) == {self.team.id: 1}
        for query in execute.call_args_list:
            rows = sync_execute(*query.args, **query.kwargs)
            assert len(rows) <= len(MCP_ANALYTICS_EVENT_METRICS) + 1

    def test_mcp_event_count_deduplicates_copies_hours_apart_on_the_same_day(self) -> None:
        # make sure we don't collapse duplicate rows
        sync_execute("SYSTEM STOP MERGES")
        self.addCleanup(sync_execute, "SYSTEM START MERGES")

        tool_call_event_uuid = create_event(
            event_uuid=uuid4(),
            event="$mcp_tool_call",
            team=self.team,
            distinct_id="mcp_user",
            timestamp=self.begin + relativedelta(hours=1),
        )
        _create_event(
            event="$mcp_tool_call",
            team=self.team,
            distinct_id="mcp_user",
            event_uuid=tool_call_event_uuid,
            timestamp=self.begin + relativedelta(hours=5),
        )
        flush_persons_and_events()

        self.assertEqual(
            get_teams_with_mcp_event_count_in_period(self.begin, self.end),
            [(self.team.id, 1)],
        )

    @parameterized.expand(
        [
            ("posthog-godot", "godot_events", "unity_events"),
            ("posthog-unreal", "unreal_events", "unity_events"),
            ("posthog-laravel", "laravel_events", "php_events"),
            ("posthog-rs-ffi", "rust_ffi_events", "rust_events"),
            ("posthog-electron", "electron_events", "node_events"),
        ]
    )
    def test_sdk_events_have_separate_metrics(self, sdk_type: str, metric_name: str, parent_metric: str) -> None:
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="sdk_user",
            timestamp=self.begin + relativedelta(hours=1),
            properties={"$lib": sdk_type},
        )
        flush_persons_and_events()

        event_metrics = get_all_event_metrics_in_period(self.begin, self.end)

        self.assertEqual(dict(event_metrics[metric_name]).get(self.team.id), 1)
        self.assertIsNone(dict(event_metrics[parent_metric]).get(self.team.id))

    @parameterized.expand(
        [
            (
                "node",
                "posthog-node",
                "posthog-node-mcp",
                "node_mcp_events",
                "node_events",
                ["$exception", "feedback_submitted"],
            ),
            ("python", "posthog-python", "posthog-python-mcp", "python_mcp_events", "python_events", ["$exception"]),
            ("rust", "posthog-rs", "posthog-rs-mcp", "rust_mcp_events", "rust_events", []),
            ("go", "posthog-go", "posthog-go-mcp", "go_mcp_events", "go_events", []),
            ("ruby", "posthog-ruby", "posthog-ruby-mcp", "ruby_mcp_events", "ruby_events", []),
            ("rails", "posthog-rails", "posthog-ruby-mcp", "ruby_mcp_events", "ruby_events", []),
        ]
    )
    def test_mcp_usage_counts_only_mcp_events_under_either_label(
        self,
        _name: str,
        base_lib: str,
        mcp_lib: str,
        mcp_metric: str,
        base_metric: str,
        non_mcp_events_under_mcp_lib: list[str],
    ) -> None:
        events = [
            ("$mcp_tool_call", base_lib),
            ("$mcp_tool_call", mcp_lib),
            ("$pageview", base_lib),
            ("$pageview", mcp_lib),
            *((event, mcp_lib) for event in non_mcp_events_under_mcp_lib),
        ]
        for event, lib in events:
            _create_event(
                event=event,
                team=self.team,
                distinct_id="mcp_server_user",
                timestamp=self.begin + relativedelta(hours=1),
                properties={"$lib": lib},
            )
        flush_persons_and_events()

        event_metrics = get_all_event_metrics_in_period(self.begin, self.end)

        self.assertEqual(dict(event_metrics[mcp_metric]).get(self.team.id), 2)
        self.assertEqual(dict(event_metrics[base_metric]).get(self.team.id), 2 + len(non_mcp_events_under_mcp_lib))

    @parameterized.expand(
        [
            ("$mcp_missing_capability", "mcp_missing_capability_events"),
            ("$mcp_initialize", "mcp_initialize_events"),
            ("$mcp_tools_list", "mcp_tools_list_events"),
            ("$mcp_resource_read", "mcp_resource_read_events"),
            ("$mcp_resources_list", "mcp_resources_list_events"),
            ("$mcp_prompt_get", "mcp_prompt_get_events"),
            ("$mcp_prompts_list", "mcp_prompts_list_events"),
        ]
    )
    def test_mcp_analytics_events_are_counted_per_team(self, event_name: str, metric_name: str) -> None:
        _create_event(
            event=event_name,
            team=self.team,
            distinct_id="mcp_analytics_user",
            timestamp=self.begin + relativedelta(hours=1),
            properties={"$lib": "posthog-node-mcp"},
        )
        flush_persons_and_events()

        event_metrics = get_all_event_metrics_in_period(self.begin, self.end)

        self.assertEqual(dict(event_metrics[metric_name]).get(self.team.id), 1)
        # `$mcp_tool_call` stays untouched by every other MCP Analytics event.
        self.assertIsNone(dict(event_metrics["mcp_tool_call_events"]).get(self.team.id))

    def test_mcp_tool_call_quality_counts(self) -> None:
        calls = [
            (
                "user-1",
                {
                    "$mcp_tool_name": "search",
                    "$mcp_intent": "find the docs page",
                    "$session_id": "s1",
                    "$mcp_conversation_id": "c1",
                    "$mcp_client_name": "claude-code",
                    "$mcp_parameters": {"q": "docs"},
                    "$mcp_server_name": "docs",
                },
            ),
            # distinct_id falls back to $session_id, then $mcp_session_id, then 'anonymous': none is identified.
            (
                "s2",
                {
                    "$mcp_tool_name": "fetch",
                    "$mcp_intent": "read a page",
                    "$session_id": "s2",
                    "$mcp_client_name": "cursor",
                    "$mcp_is_error": True,
                    "$mcp_server_name": "docs",
                },
            ),
            ("m1", {"$mcp_tool_name": "search", "$mcp_session_id": "m1", "$mcp_server_name": "ops"}),
            (
                "anonymous",
                {
                    "$mcp_tool_name": "exec",
                    "$mcp_exec_tool_call_name": "search",
                    "$mcp_is_error": True,
                    "$mcp_server_name": "docs",
                },
            ),
        ]
        for distinct_id, properties in calls:
            _create_event(
                event="$mcp_tool_call",
                team=self.team,
                distinct_id=distinct_id,
                timestamp=self.begin + relativedelta(hours=1),
                properties=properties,
            )
        _create_event(
            event="$mcp_tools_list",
            team=self.team,
            distinct_id="user-2",
            timestamp=self.begin + relativedelta(hours=1),
            properties={"$session_id": "s9", "$mcp_intent": "list tools", "$mcp_server_name": "billing"},
        )
        flush_persons_and_events()

        counts = _get_mcp_analytics_event_metric_counts(self.begin, self.end)

        assert {metric: dict(counts[metric]).get(self.team.id, 0) for metric in MCP_TOOL_CALL_QUALITY_METRICS} == {
            "mcp_tool_calls_with_intent": 2,
            "mcp_tool_calls_with_session": 2,
            "mcp_identified_tool_calls": 1,
            "mcp_tool_calls_with_conversation": 1,
            "mcp_tool_calls_with_client": 2,
            "mcp_tool_calls_with_parameters": 1,
            "mcp_errored_tool_calls": 2,
            "mcp_distinct_tools": 2,
            "mcp_distinct_servers": 2,
            "mcp_distinct_tool_callers": 4,
            "mcp_distinct_sessions": 2,
        }

    def test_get_teams_with_billable_enhanced_persons_event_count_in_period(
        self,
    ) -> None:
        """Test that get_teams_with_billable_enhanced_persons_event_count_in_period returns correct results after splitting."""
        from posthog.tasks.usage_report import get_teams_with_billable_enhanced_persons_event_count_in_period

        # Run the function with our test data
        result = get_teams_with_billable_enhanced_persons_event_count_in_period(self.begin, self.end)

        # We should get 5 enhanced events for our team
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], self.team.id)
        self.assertEqual(result[0][1], 5)

    def test_get_teams_with_event_count_with_groups_in_period_excludes_non_billable_events(self) -> None:
        # make sure we don't collapse duplicate rows
        sync_execute("SYSTEM STOP MERGES")
        self.addCleanup(sync_execute, "SYSTEM START MERGES")

        grouped_event_uuid = create_event(
            event_uuid=uuid4(),
            event="grouped_event",
            team=self.team,
            distinct_id="grouped_user",
            timestamp=self.begin + relativedelta(hours=1),
            properties={"$group_0": "org:1"},
        )
        for event in ["grouped_event", "$feature_flag_called", "$exception", "$ai_generation"]:
            _create_event(
                event_uuid=grouped_event_uuid if event == "grouped_event" else None,
                event=event,
                team=self.team,
                distinct_id="grouped_user",
                timestamp=self.begin + relativedelta(hours=1),
                properties={"$group_0": "org:1"},
                person_mode="full",
            )
        flush_persons_and_events()

        self.assertEqual(get_teams_with_event_count_with_groups_in_period(self.begin, self.end), [(self.team.id, 2)])
        self.assertEqual(
            get_teams_with_event_count_with_groups_in_period(self.begin, self.end, count_distinct=True),
            [(self.team.id, 1)],
        )

    def test_get_all_event_metrics_counts_ai_sub_sdks(self) -> None:
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="node_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-node"},
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="python_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-python"},
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="python_ai_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-python", "$ai_lib": "posthog-ai"},
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="dotnet_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-dotnet"},
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="dotnet_ai_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-dotnet", "$ai_lib": "posthog-ai"},
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="aspnetcore_ai_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-aspnetcore", "$ai_lib": "posthog-ai"},
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="openclaw_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-node", "$ai_lib": "posthog-openclaw"},
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="opencode_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-node", "$ai_lib": "posthog-opencode"},
        )
        _create_event(
            event="$ai_span",
            team=self.team,
            distinct_id="pi_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-node", "$ai_lib": "@posthog/pi"},
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="posthog_ai_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-node", "$ai_lib": "posthog-ai"},
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="mcp_relabeled_node_ai_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-node-mcp", "$ai_lib": "posthog-ai"},
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="mcp_relabeled_python_ai_user",
            timestamp=self.begin + relativedelta(hours=12),
            properties={"$lib": "posthog-python-mcp", "$ai_lib": "posthog-ai"},
        )
        flush_persons_and_events()

        result = get_all_event_metrics_in_period(self.begin, self.end)

        self.assertEqual(dict(result["node_events"]).get(self.team.id), 1)
        self.assertEqual(dict(result["openclaw_events"]).get(self.team.id), 1)
        self.assertEqual(dict(result["opencode_events"]).get(self.team.id), 1)
        self.assertEqual(dict(result["posthog_pi_events"]).get(self.team.id), 1)
        self.assertEqual(dict(result["posthog_ai_events"]).get(self.team.id), 2)
        self.assertEqual(dict(result["node_mcp_events"]).get(self.team.id, 0), 0)
        self.assertEqual(dict(result["python_events"]).get(self.team.id), 1)
        self.assertEqual(dict(result["posthog_python_ai_events"]).get(self.team.id), 2)
        self.assertEqual(dict(result["dotnet_events"]).get(self.team.id), 1)
        self.assertEqual(dict(result["posthog_dotnet_ai_events"]).get(self.team.id), 2)

    @patch("posthog.tasks.usage_report._execute_split_query")
    def test_split_query_with_different_num_splits(self, mock_execute_split_query: MagicMock) -> None:
        """Test that functions call _execute_split_query with the correct number of splits."""
        mock_execute_split_query.side_effect = [
            [(self.team.id, 10)],
            {"node_events": [(self.team.id, 10)]},
            [],
        ]

        from posthog.tasks.usage_report import (
            get_all_event_metrics_in_period,
            get_teams_with_billable_event_count_in_period,
        )

        # Call the functions
        get_teams_with_billable_event_count_in_period(self.begin, self.end)
        get_all_event_metrics_in_period(self.begin, self.end)

        # Verify the calls
        self.assertEqual(mock_execute_split_query.call_count, 3)

        # First call (get_teams_with_billable_event_count_in_period) should use 12 splits
        first_call_kwargs = mock_execute_split_query.call_args_list[0][1]
        self.assertEqual(first_call_kwargs["num_splits"], 12)

        # Second call (get_all_event_metrics_in_period main SDK scan) should use 12 splits
        second_call_kwargs = mock_execute_split_query.call_args_list[1][1]
        self.assertEqual(second_call_kwargs["num_splits"], 12)

        # Third call (get_all_event_metrics_in_period AI sub-SDK scan) should use 12 splits
        third_call_kwargs = mock_execute_split_query.call_args_list[2][1]
        self.assertEqual(third_call_kwargs["num_splits"], 12)

    def test_ai_events_not_double_counted(self) -> None:
        """Test that AI events are excluded from billable event counts and counted separately."""
        from posthog.tasks.usage_report import (
            get_teams_with_ai_event_count_in_period,
            get_teams_with_billable_event_count_in_period,
        )

        # First, get the baseline billable count with existing events
        billable_result_before = get_teams_with_billable_event_count_in_period(self.begin, self.end)
        baseline_count = billable_result_before[0][1] if billable_result_before else 0

        # Create additional AI events that should NOT increase billable count
        for i in range(5):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=f"new_ai_user_{i}",
                timestamp=self.begin + relativedelta(hours=i + 10),
                properties={"$ai_model": "claude-3", "$ai_provider": "anthropic"},
            )

        flush_persons_and_events()

        # Get counts after adding more AI events
        billable_result_after = get_teams_with_billable_event_count_in_period(self.begin, self.end)
        ai_result = get_teams_with_ai_event_count_in_period(self.begin, self.end)

        # Billable count should NOT have increased
        self.assertEqual(billable_result_after[0][1], baseline_count)

        # AI count should include original 10 + 5 new = 15
        self.assertEqual(ai_result[0][1], 15)

        # An `$ai_*` name outside the hard-coded enum is still an AI event on both meters.
        for i in range(2):
            _create_event(
                event="$ai_custom_step",
                team=self.team,
                distinct_id=f"custom_ai_user_{i}",
                timestamp=self.begin + relativedelta(hours=i + 10),
            )
        flush_persons_and_events()

        self.assertEqual(get_teams_with_billable_event_count_in_period(self.begin, self.end)[0][1], baseline_count)
        self.assertEqual(get_teams_with_ai_event_count_in_period(self.begin, self.end)[0][1], 17)

        _create_event(
            event="$conversations_loaded",
            team=self.team,
            distinct_id="conversations_user",
            timestamp=self.begin + relativedelta(hours=12),
        )
        flush_persons_and_events()

        billable_result_with_conversations = get_teams_with_billable_event_count_in_period(self.begin, self.end)
        ai_result_with_conversations = get_teams_with_ai_event_count_in_period(self.begin, self.end)

        self.assertEqual(billable_result_with_conversations[0][1], baseline_count)
        self.assertEqual(ai_result_with_conversations[0][1], 17)

        # Now add a regular event and verify it DOES increase billable count
        _create_event(
            event="regular_event",
            team=self.team,
            distinct_id="regular_user",
            timestamp=self.begin + relativedelta(hours=12),
        )
        flush_persons_and_events()

        billable_result_final = get_teams_with_billable_event_count_in_period(self.begin, self.end)
        self.assertEqual(billable_result_final[0][1], baseline_count + 1)

    def test_gateway_verified_ai_events_excluded_from_ai_count(self) -> None:
        """Gateway-originated events carry the ingestion-verified $ai_gateway_verified
        marker and are billed via the gateway wallet, so they must not be counted in
        the AIO llm_events meter (double-billing)."""
        from posthog.tasks.usage_report import get_teams_with_ai_event_count_in_period

        def ai_count() -> int:
            result = get_teams_with_ai_event_count_in_period(self.begin, self.end)
            return result[0][1] if result else 0

        baseline_count = ai_count()

        # Normal AI events: counted.
        for i in range(3):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=f"sdk_ai_user_{i}",
                timestamp=self.begin + relativedelta(hours=i + 1),
                properties={"$ai_model": "claude-3"},
            )
        flush_persons_and_events()
        self.assertEqual(ai_count(), baseline_count + 3, "normal AI events should be counted")

        # Gateway-verified events with distinct (signature-bound) request_ids:
        # each earns one exemption, so the count must not move.
        for i in range(2):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=f"gateway_ai_user_{i}",
                timestamp=self.begin + relativedelta(hours=i + 1),
                properties={
                    "$ai_model": "claude-3",
                    "$ai_gateway_verified": True,
                    "$ai_gateway_request_id": f"gw-req-{i}",
                },
            )
        flush_persons_and_events()
        self.assertEqual(ai_count(), baseline_count + 3, "gateway-verified events should be excluded")

        # Client-forged $ai_gateway without the ingestion-verified marker: still
        # counted, since the filter keys only on $ai_gateway_verified (which a
        # client can't set — ingestion strips $ai_gateway* and stamps it).
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="forged_gateway_user",
            timestamp=self.begin + relativedelta(hours=1),
            properties={"$ai_model": "claude-3", "$ai_gateway": True},
        )
        flush_persons_and_events()
        self.assertEqual(ai_count(), baseline_count + 4, "forged $ai_gateway (no verified marker) should be counted")

        # Replay: three verified events sharing one request_id (a captured signature
        # replayed) earn only a single exemption — the other two stay billable.
        for i in range(3):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=f"replay_user_{i}",
                timestamp=self.begin + relativedelta(hours=i + 1),
                properties={
                    "$ai_model": "claude-3",
                    "$ai_gateway_verified": True,
                    "$ai_gateway_request_id": "replayed-req",
                },
            )
        flush_persons_and_events()
        self.assertEqual(
            ai_count(),
            baseline_count + 6,
            "a replayed request_id earns one exemption; the other two replays stay billable",
        )

        # Verified but no request_id: can't be deduped, so they stay billable
        # rather than collapsing the empty-string bucket into one exemption.
        for i in range(2):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=f"no_req_id_user_{i}",
                timestamp=self.begin + relativedelta(hours=i + 1),
                properties={"$ai_model": "claude-3", "$ai_gateway_verified": True},
            )
        flush_persons_and_events()
        self.assertEqual(
            ai_count(),
            baseline_count + 8,
            "verified events with no request_id are not blanket-deduped; both stay counted",
        )

    def test_ai_overage_bytes_sum_each_ai_event_above_the_included_bytes(self) -> None:
        from posthog.tasks.usage_report import get_teams_with_ai_overage_bytes_in_period

        limits = get_ai_event_limits()
        included = limits.included_bytes_per_event
        int64_max = 2**63 - 1
        other_team = Team.objects.create(organization=self.team.organization)
        in_period = self.begin + relativedelta(hours=1)
        events = [
            (self.team, "$ai_generation", {"$ai_event_bytes": included - 1}, in_period),
            (self.team, "$ai_generation", {"$ai_event_bytes": included}, in_period),
            (self.team, "$ai_generation", {"$ai_event_bytes": included + 1}, in_period),
            (self.team, "$ai_span", {"$ai_event_bytes": included + 2_500_000}, in_period),
            (self.team, "$ai_trace", {}, in_period),
            (self.team, "$ai_generation", {"$ai_event_bytes": int64_max}, in_period),
            (self.team, "$ai_generation", {"$ai_event_bytes": int64_max}, in_period),
            (self.team, "$ai_generation", {"$ai_event_bytes": -int64_max - 1}, in_period),
            (
                self.team,
                "$ai_generation",
                {"$ai_event_bytes": included + 200_000, "$ai_gateway_verified": True, "$ai_gateway_request_id": "gw"},
                in_period,
            ),
            (self.team, "$pageview", {"$ai_event_bytes": included + 900_000}, in_period),
            (self.team, "$ai_generation", {"$ai_event_bytes": included + 900_000}, self.end),
            (other_team, "$ai_embedding", {"$ai_event_bytes": included + 50_000}, in_period),
            (self.analytics_team, "$ai_generation", {"$ai_event_bytes": included}, in_period),
        ]
        for index, (team, event, properties, timestamp) in enumerate(events):
            _create_event(
                event=event,
                team=team,
                distinct_id=f"overage_user_{index}",
                timestamp=timestamp,
                properties=properties,
            )
        flush_persons_and_events()

        assert dict(get_teams_with_ai_overage_bytes_in_period(self.begin, self.end)) == {
            self.team.id: 1 + 2_500_000 + 200_000 + 2 * (limits.max_event_bytes_ceiling - included),
            other_team.id: 50_000,
        }

    def test_gateway_generation_sponsors_bounded_unique_relay_events(self) -> None:
        from posthog.tasks.usage_report import (
            GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE,
            get_teams_with_ai_event_count_in_period,
        )

        def ai_count() -> int:
            return dict(get_teams_with_ai_event_count_in_period(self.begin, self.end)).get(self.team.id, 0)

        baseline_count = ai_count()
        trace_id = "sponsored-trace"
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=self.begin - relativedelta(hours=1),
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_request_id": "gateway-request",
                "$ai_trace_id": trace_id,
            },
        )
        for request_id in ("gateway-request-2", "gateway-request-2"):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id="gateway-user",
                timestamp=self.begin - relativedelta(minutes=30),
                properties={
                    "$ai_gateway_verified": True,
                    "$ai_gateway_request_id": request_id,
                    "$ai_trace_id": trace_id,
                },
            )
        for index in range(GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE + 1):
            _create_event(
                event="$ai_span",
                team=self.team,
                distinct_id="gateway-user",
                timestamp=self.begin + relativedelta(hours=1),
                properties={
                    "$ai_gateway_verified": True,
                    "$ai_gateway_relay": True,
                    "$ai_gateway_request_id": f"relay-request-{index}",
                    "$ai_trace_id": trace_id,
                    "$ai_span_id": f"span-{index}",
                },
            )
        for _ in range(2):
            _create_event(
                event="$ai_span",
                team=self.team,
                distinct_id="gateway-user",
                timestamp=self.begin + relativedelta(hours=2),
                properties={
                    "$ai_gateway_verified": True,
                    "$ai_gateway_relay": True,
                    "$ai_gateway_request_id": "relay-request-0",
                    "$ai_trace_id": trace_id,
                    "$ai_span_id": "span-0",
                },
            )
        _create_event(
            event="$ai_span",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=self.begin + relativedelta(hours=3),
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_relay": True,
                "$ai_gateway_request_id": "unsponsored-relay-request",
                "$ai_trace_id": "unsponsored-trace",
                "$ai_span_id": "unsponsored-span",
            },
        )
        flush_persons_and_events()

        self.assertEqual(
            ai_count(),
            baseline_count + 4,
            "one overage, two span replays, and one unmatched span stay billable",
        )

    def test_gateway_sponsorship_allowance_is_shared_across_adjacent_periods(self) -> None:
        from posthog.tasks.usage_report import (
            GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE,
            get_teams_with_ai_event_count_in_period,
        )

        previous_begin = self.begin - relativedelta(days=1)

        def ai_count(begin: datetime, end: datetime) -> int:
            return dict(get_teams_with_ai_event_count_in_period(begin, end)).get(self.team.id, 0)

        previous_baseline = ai_count(previous_begin, self.begin)
        current_baseline = ai_count(self.begin, self.end)
        trace_id = "cross-period-sponsored-trace"
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=self.begin - relativedelta(hours=2),
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_request_id": "cross-period-request",
                "$ai_trace_id": trace_id,
            },
        )
        for index in range(GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE):
            for timestamp in (
                self.begin - relativedelta(hours=1),
                self.begin + relativedelta(hours=1),
            ):
                _create_event(
                    event="$ai_span",
                    team=self.team,
                    distinct_id="gateway-user",
                    timestamp=timestamp,
                    properties={
                        "$ai_gateway_verified": True,
                        "$ai_gateway_relay": True,
                        "$ai_trace_id": trace_id,
                        "$ai_span_id": f"{timestamp.isoformat()}-{index}",
                    },
                )
        flush_persons_and_events()

        self.assertEqual(ai_count(previous_begin, self.begin), previous_baseline)
        self.assertEqual(
            ai_count(self.begin, self.end),
            current_baseline + GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE,
        )

    def test_gateway_request_sponsors_only_one_trace(self) -> None:
        from posthog.tasks.usage_report import get_teams_with_ai_event_count_in_period

        def ai_count() -> int:
            return dict(get_teams_with_ai_event_count_in_period(self.begin, self.end)).get(self.team.id, 0)

        baseline_count = ai_count()
        for trace_id in ("first-trace", "second-trace"):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id="gateway-user",
                timestamp=self.begin + relativedelta(hours=1),
                properties={
                    "$ai_gateway_verified": True,
                    "$ai_gateway_request_id": "replayed-request",
                    "$ai_trace_id": trace_id,
                },
            )
            _create_event(
                event="$ai_span",
                team=self.team,
                distinct_id="gateway-user",
                timestamp=self.begin + relativedelta(hours=2),
                properties={
                    "$ai_gateway_verified": True,
                    "$ai_gateway_relay": True,
                    "$ai_trace_id": trace_id,
                    "$ai_span_id": f"{trace_id}-span",
                },
            )
        flush_persons_and_events()

        self.assertEqual(ai_count(), baseline_count + 2, "one generation replay and one unmatched span stay billable")

    def test_gateway_sponsorship_is_isolated_by_team(self) -> None:
        from posthog.tasks.usage_report import get_teams_with_ai_event_count_in_period

        other_team = Team.objects.create(organization=self.team.organization, name="Other gateway team")
        baseline_counts = dict(get_teams_with_ai_event_count_in_period(self.begin, self.end))
        trace_id = "shared-across-teams"
        for team, request_id in ((self.team, "first-request"), (other_team, "second-request")):
            _create_event(
                event="$ai_generation",
                team=team,
                distinct_id="gateway-user",
                timestamp=self.begin + relativedelta(hours=1),
                properties={
                    "$ai_gateway_verified": True,
                    "$ai_gateway_request_id": request_id,
                    "$ai_trace_id": trace_id,
                },
            )
            _create_event(
                event="$ai_span",
                team=team,
                distinct_id="gateway-user",
                timestamp=self.begin + relativedelta(hours=2),
                properties={
                    "$ai_gateway_verified": True,
                    "$ai_gateway_relay": True,
                    "$ai_trace_id": trace_id,
                    "$ai_span_id": "shared-span-id",
                },
            )
        flush_persons_and_events()

        counts = dict(get_teams_with_ai_event_count_in_period(self.begin, self.end))
        self.assertEqual(counts.get(self.team.id, 0), baseline_counts.get(self.team.id, 0))
        self.assertEqual(counts.get(other_team.id, 0), baseline_counts.get(other_team.id, 0))

    def test_gateway_generation_does_not_sponsor_earlier_relay(self) -> None:
        from posthog.tasks.usage_report import get_teams_with_ai_event_count_in_period

        def ai_count() -> int:
            return dict(get_teams_with_ai_event_count_in_period(self.begin, self.end)).get(self.team.id, 0)

        baseline_count = ai_count()
        trace_id = "future-sponsored-trace"
        _create_event(
            event="$ai_span",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=self.begin + relativedelta(hours=1),
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_relay": True,
                "$ai_trace_id": trace_id,
                "$ai_span_id": "early-span",
            },
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=self.begin + relativedelta(hours=2),
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_request_id": "later-request",
                "$ai_trace_id": trace_id,
            },
        )
        flush_persons_and_events()

        self.assertEqual(ai_count(), baseline_count + 1, "the later generation cannot sponsor the earlier span")

    def test_gateway_generation_sponsors_relay_within_backdate_grace(self) -> None:
        from posthog.tasks.usage_report import GATEWAY_SPONSORSHIP_BACKDATE, get_teams_with_ai_event_count_in_period

        def ai_count() -> int:
            return dict(get_teams_with_ai_event_count_in_period(self.begin, self.end)).get(self.team.id, 0)

        baseline_count = ai_count()
        trace_id = "backdated-sponsored-trace"
        generation_timestamp = self.begin + relativedelta(hours=2)
        _create_event(
            event="$ai_span",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=generation_timestamp - GATEWAY_SPONSORSHIP_BACKDATE,
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_relay": True,
                "$ai_trace_id": trace_id,
                "$ai_span_id": "provider-parent-span",
            },
        )
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=generation_timestamp,
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_request_id": "completed-request",
                "$ai_trace_id": trace_id,
            },
        )
        flush_persons_and_events()

        self.assertEqual(ai_count(), baseline_count, "provider-latency backdating keeps the parent span free")

    def test_gateway_sponsorship_counts_grace_relay_before_lookaround(self) -> None:
        from posthog.tasks.usage_report import (
            GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE,
            GATEWAY_SPONSORSHIP_BACKDATE,
            GATEWAY_SPONSORSHIP_LOOKAROUND,
            get_teams_with_ai_event_count_in_period,
        )

        def ai_count() -> int:
            return dict(get_teams_with_ai_event_count_in_period(self.begin, self.end)).get(self.team.id, 0)

        baseline_count = ai_count()
        trace_id = "lookaround-boundary-trace"
        sponsor_begin = self.begin - GATEWAY_SPONSORSHIP_LOOKAROUND
        generation_timestamp = sponsor_begin + relativedelta(minutes=1)
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=generation_timestamp,
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_request_id": "lookaround-boundary-request",
                "$ai_trace_id": trace_id,
            },
        )
        _create_event(
            event="$ai_span",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=generation_timestamp - GATEWAY_SPONSORSHIP_BACKDATE,
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_relay": True,
                "$ai_trace_id": trace_id,
                "$ai_span_id": "grace-window-span",
            },
        )
        for index in range(GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE):
            _create_event(
                event="$ai_span",
                team=self.team,
                distinct_id="gateway-user",
                timestamp=self.begin + relativedelta(hours=1),
                properties={
                    "$ai_gateway_verified": True,
                    "$ai_gateway_relay": True,
                    "$ai_trace_id": trace_id,
                    "$ai_span_id": f"period-span-{index}",
                },
            )
        flush_persons_and_events()

        self.assertEqual(ai_count(), baseline_count + 1, "the grace-window span consumes one trace allowance")

    def test_gateway_sponsorship_has_independent_trace_and_evaluation_allowances(self) -> None:
        from posthog.tasks.usage_report import (
            GATEWAY_SPONSORED_EVALUATIONS_PER_TRACE,
            GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE,
            get_teams_with_ai_event_count_in_period,
        )

        def ai_count() -> int:
            return dict(get_teams_with_ai_event_count_in_period(self.begin, self.end)).get(self.team.id, 0)

        baseline_count = ai_count()
        trace_id = "independent-allowance-trace"
        _create_event(
            event="$ai_generation",
            team=self.team,
            distinct_id="gateway-user",
            timestamp=self.begin + relativedelta(hours=1),
            properties={
                "$ai_gateway_verified": True,
                "$ai_gateway_request_id": "allowance-request",
                "$ai_trace_id": trace_id,
            },
        )
        for event, limit in (
            ("$ai_span", GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE),
            ("$ai_evaluation", GATEWAY_SPONSORED_EVALUATIONS_PER_TRACE),
        ):
            for index in range(limit + 1):
                _create_event(
                    event=event,
                    team=self.team,
                    distinct_id="gateway-user",
                    timestamp=self.begin + relativedelta(hours=2),
                    properties={
                        "$ai_gateway_verified": True,
                        "$ai_gateway_relay": True,
                        "$ai_trace_id": trace_id,
                        "$ai_span_id": f"{event}-{index}",
                    },
                )
        flush_persons_and_events()

        self.assertEqual(ai_count(), baseline_count + 2, "each RFC allowance has one billable overage")

    def test_gateway_sponsorship_does_not_carry_relay_debt_forward(self) -> None:
        from posthog.tasks.usage_report import (
            GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE,
            get_teams_with_ai_event_count_in_period,
        )

        def ai_count() -> int:
            return dict(get_teams_with_ai_event_count_in_period(self.begin, self.end)).get(self.team.id, 0)

        baseline_count = ai_count()
        trace_id = "chronological-sponsored-trace"

        def create_generation(request_id: str, timestamp: datetime) -> None:
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id="gateway-user",
                timestamp=timestamp,
                properties={
                    "$ai_gateway_verified": True,
                    "$ai_gateway_request_id": request_id,
                    "$ai_trace_id": trace_id,
                },
            )

        def create_relays(prefix: str, count: int, timestamp: datetime) -> None:
            for index in range(count):
                _create_event(
                    event="$ai_span",
                    team=self.team,
                    distinct_id="gateway-user",
                    timestamp=timestamp,
                    properties={
                        "$ai_gateway_verified": True,
                        "$ai_gateway_relay": True,
                        "$ai_trace_id": trace_id,
                        "$ai_span_id": f"{prefix}-{index}",
                    },
                )

        create_relays("before-sponsor", 1, self.begin + relativedelta(minutes=30))
        create_generation("first-request", self.begin + relativedelta(hours=1))
        create_relays(
            "first-allowance",
            GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE + 1,
            self.begin + relativedelta(hours=2),
        )
        create_generation("second-request", self.begin + relativedelta(hours=3))
        create_relays(
            "second-allowance",
            GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE,
            self.begin + relativedelta(hours=4),
        )
        flush_persons_and_events()

        self.assertEqual(
            ai_count(),
            baseline_count + GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE + 2,
            "a later generation does not replenish the per-trace allowance",
        )

    def test_events_owned_by_other_products_excluded_from_billable_count(self) -> None:
        """Test that Conversations widget, prompt management, anomaly scoring and Replay Vision events are excluded from billable event counts."""
        from posthog.tasks.usage_report import get_teams_with_billable_event_count_in_period

        billable_result_before = get_teams_with_billable_event_count_in_period(self.begin, self.end)
        baseline_count = billable_result_before[0][1] if billable_result_before else 0

        for event_name in (
            "$conversations_loaded",
            "$conversations_widget_loaded",
            "$conversations_message_sent",
            "$conversations_user_identified",
            "$conversations_restore_link_requested",
            "$conversations_widget_state_changed",
            "$conversations_back_to_tickets",
            "$llm_prompt_fetched",
            "$anomaly_score",
            "$anomaly_score_shadow",
            "$recording_observed",
        ):
            _create_event(
                event=event_name,
                team=self.team,
                distinct_id="widget_user",
                timestamp=self.begin + relativedelta(hours=6),
                properties={"$lib": "web"},
            )

        flush_persons_and_events()

        billable_result_after = get_teams_with_billable_event_count_in_period(self.begin, self.end)
        self.assertEqual(billable_result_after[0][1], baseline_count)

    def test_integration_with_usage_report(self) -> None:
        """Test that the usage report generation still works with the new query splitting."""
        period = get_previous_day(at=self.end)

        # Create some events in the period
        for i in range(5):
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id=f"user_{i}",
                timestamp=period.start + relativedelta(hours=i),
                properties={},
            )

        flush_persons_and_events()

        # Get the usage data
        all_data = _get_all_usage_data_as_team_rows(period.start, period.end)

        # Verify the data
        self.assertIn("teams_with_event_count_in_period", all_data)
        self.assertEqual(len(all_data["teams_with_event_count_in_period"]), 1)
        self.assertEqual(
            next(iter(all_data["teams_with_event_count_in_period"].keys())),
            self.team.id,
        )
        self.assertEqual(all_data["teams_with_event_count_in_period"][self.team.id], 20)
