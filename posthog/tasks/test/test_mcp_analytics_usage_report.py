from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
import time_machine
from posthog.test.base import APIBaseTest, ClickhouseDestroyTablesMixin, ClickhouseTestMixin, flush_persons_and_events
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.management.commands.send_mcp_analytics_usage_report import usage_report_dispatch_lock_key
from posthog.models import Organization, Team
from posthog.models.event.util import create_event
from posthog.ph_client import PH_US_API_KEY
from posthog.tasks.mcp_analytics_usage_report import (
    MCP_ANALYTICS_USAGE_EVENT,
    MCP_ANALYTICS_USAGE_FAILURE_EVENT,
    _get_all_mcp_analytics_reports,
    capture_mcp_analytics_report,
    send_mcp_analytics_usage_reports,
)
from posthog.utils import get_previous_day

MODULE = "posthog.tasks.mcp_analytics_usage_report"
JAN_9_NOON = datetime(2022, 1, 9, 12, 0, 0, tzinfo=UTC)


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestMCPAnalyticsUsageReport(APIBaseTest, ClickhouseTestMixin, ClickhouseDestroyTablesMixin):
    def _event(
        self, team: Team, event: str, distinct_id: str, properties: dict[str, Any], timestamp: datetime = JAN_9_NOON
    ) -> None:
        create_event(
            event_uuid=uuid4(),
            team=team,
            event=event,
            distinct_id=distinct_id,
            properties=properties,
            timestamp=timestamp,
        )

    def test_reports_roll_team_counts_and_breakdowns_up_to_the_organization(self) -> None:
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        org_2 = Organization.objects.create(name="Org 2")
        team_c = Team.objects.create(organization=org_2, name="Team C")
        org_without_mcp = Organization.objects.create(name="No MCP")
        team_without_mcp = Team.objects.create(organization=org_without_mcp, name="No MCP")

        node_lib = {"$lib": "posthog-node-mcp", "$lib_version": "1.2.0"}
        self._event(
            self.team,
            "$mcp_tool_call",
            "user-1",
            {
                "$mcp_tool_name": "search",
                "$mcp_intent": "find the docs page",
                "$mcp_intent_source": "context_parameter",
                "$session_id": "s1",
                "$mcp_conversation_id": "c1",
                "$mcp_client_name": "claude-code",
                "$mcp_parameters": {"q": "docs"},
                "$mcp_server_name": "docs",
                "$mcp_protocol_version": "2025-06-18",
                **node_lib,
            },
        )
        # Session fallback: distinct_id is the session ID, so this caller is anonymous.
        self._event(
            self.team,
            "$mcp_tool_call",
            "s2",
            {
                "$mcp_tool_name": "fetch",
                "$mcp_intent": "read a page",
                "$mcp_intent_source": "inferred",
                "$session_id": "s2",
                "$mcp_client_name": "cursor",
                "$mcp_is_error": True,
                "$mcp_error_type": "timeout",
                "$mcp_server_name": "docs",
                "$lib": "posthog-python-mcp",
                "$lib_version": "0.3.0",
            },
        )
        # MCP session fallback: distinct_id is the SDK's session ID, so this caller is anonymous too.
        self._event(
            self.team,
            "$mcp_tool_call",
            "m1",
            {"$mcp_tool_name": "search", "$mcp_session_id": "m1", "$mcp_server_name": "docs"},
        )
        # Exec mode: the inner tool is "search", so the team still has two distinct tools, not three.
        self._event(
            self.team,
            "$mcp_tool_call",
            "anonymous",
            {
                "$mcp_tool_name": "exec",
                "$mcp_exec_tool_call_name": "search",
                "$mcp_is_error": True,
                "$mcp_server_name": "docs",
            },
        )
        for event in ("$mcp_tools_list", "$mcp_missing_capability", "$mcp_initialize"):
            self._event(self.team, event, "user-1", {"$mcp_server_name": "docs"})
        self._event(
            team_b,
            "$mcp_tool_call",
            "user-1",
            {
                "$mcp_tool_name": "search",
                "$session_id": "s3",
                "$mcp_client_name": "claude-code",
                "$mcp_server_name": "docs",
                **node_lib,
            },
        )
        self._event(team_c, "$mcp_tool_call", "user-9", {"$mcp_tool_name": "deploy", "$mcp_server_name": "ops"})
        self._event(team_without_mcp, "$pageview", "user-1", {})
        flush_persons_and_events()

        reports = _get_all_mcp_analytics_reports(period=get_previous_day())

        period = {"period_start": "2022-01-09T00:00:00+00:00", "period_end": "2022-01-09T23:59:59.999999+00:00"}
        org_1_report = {
            "organization_id": str(self.organization.id),
            "organization_name": self.organization.name,
            **period,
            "teams": [self.team.id, team_b.id],
            "mcp_tool_call_count": 5,
            "mcp_tool_call_with_intent_count": 2,
            "mcp_tool_call_intent_from_context_count": 1,
            "mcp_tool_call_intent_inferred_count": 1,
            "mcp_tool_call_with_session_count": 3,
            "mcp_tool_call_identified_count": 2,
            "mcp_tool_call_with_conversation_count": 1,
            "mcp_tool_call_with_client_count": 3,
            "mcp_tool_call_with_parameters_count": 1,
            "mcp_tool_call_error_count": 2,
            "mcp_tool_call_with_error_type_count": 1,
            "mcp_missing_capability_count": 1,
            "mcp_tools_list_count": 1,
            "mcp_initialize_count": 1,
            "mcp_distinct_tools_called": 3,
            "mcp_distinct_servers": 2,
            "mcp_distinct_users": 5,
            "mcp_distinct_sessions": 3,
            "mcp_client_breakdown": {"claude-code": 2, "cursor": 1},
            "mcp_server_breakdown": {"docs": 5},
            "mcp_protocol_version_breakdown": {"2025-06-18": 1},
            "mcp_lib_breakdown": {"posthog-node-mcp": 2, "posthog-python-mcp": 1},
            "mcp_lib_version_breakdown": {"posthog-node-mcp@1.2.0": 2, "posthog-python-mcp@0.3.0": 1},
        }
        org_2_report = {
            **{key: 0 if isinstance(value, int) else {} for key, value in org_1_report.items()},
            "organization_id": str(org_2.id),
            "organization_name": "Org 2",
            **period,
            "teams": [team_c.id],
            "mcp_tool_call_count": 1,
            "mcp_tool_call_identified_count": 1,
            "mcp_distinct_tools_called": 1,
            "mcp_distinct_servers": 1,
            "mcp_distinct_users": 1,
            "mcp_server_breakdown": {"ops": 1},
        }
        assert reports == {str(self.organization.id): org_1_report, str(org_2.id): org_2_report}

    @patch(f"{MODULE}.BREAKDOWN_TOP_N", 1)
    def test_breakdowns_keep_only_the_top_values_per_team(self) -> None:
        for server in ("docs", "docs", "ops"):
            self._event(self.team, "$mcp_tool_call", "user-1", {"$mcp_server_name": server})
        flush_persons_and_events()

        reports = _get_all_mcp_analytics_reports(period=get_previous_day())

        assert reports[str(self.organization.id)]["mcp_server_breakdown"] == {"docs": 2}

    @parameterized.expand(
        [
            ("covering_the_same_period", "2022-01-05T00:00:00+00:00", 0),
            ("covering_a_different_period", "2021-12-20T00:00:00+00:00", 1),
        ]
    )
    @patch(f"{MODULE}.capture_mcp_analytics_report")
    @patch("posthoganalytics.feature_enabled", return_value=False)
    def test_skips_organizations_already_reported_for_the_period(
        self,
        _name: str,
        existing_period_start: str,
        expected_emissions: int,
        mock_feature_enabled: MagicMock,
        mock_capture_report: MagicMock,
    ) -> None:
        self.team.api_token = PH_US_API_KEY
        self.team.save()
        self._event(self.team, "$mcp_tool_call", "user-1", {}, timestamp=datetime(2022, 1, 5, 12, tzinfo=UTC))
        self._event(
            self.team,
            MCP_ANALYTICS_USAGE_EVENT,
            "internal",
            {"organization_id": str(self.organization.id), "period_start": existing_period_start},
            timestamp=datetime(2022, 1, 6, 4, 45, tzinfo=UTC),
        )
        flush_persons_and_events()

        send_mcp_analytics_usage_reports(at="2022-01-06")

        assert mock_capture_report.delay.call_count == expected_emissions


@time_machine.travel("2022-01-10T00:01:00Z", tick=False)
class TestMCPAnalyticsUsageReportTaskWiring(SimpleTestCase):
    @parameterized.expand(
        [("kill_switch", True, False, False), ("dry_run", False, True, False), ("capture_opt_out", False, False, True)]
    )
    @patch(f"{MODULE}.internal_reporting_team_id", return_value=None)
    @patch(f"{MODULE}.capture_mcp_analytics_report")
    @patch(f"{MODULE}._get_all_mcp_analytics_reports", return_value={"org": {"organization_id": "org"}})
    @patch("posthoganalytics.feature_enabled")
    def test_sends_nothing(
        self,
        _name: str,
        disabled: bool,
        dry_run: bool,
        opt_out: bool,
        mock_feature_enabled: MagicMock,
        _mock_get_reports: MagicMock,
        mock_capture_report: MagicMock,
        _mock_internal_team_id: MagicMock,
    ) -> None:
        mock_feature_enabled.side_effect = lambda key, _distinct_id: (
            disabled and key == "mcp-analytics-disable-usage-reports"
        )

        with override_settings(OPT_OUT_CAPTURE=opt_out):
            send_mcp_analytics_usage_reports(dry_run=dry_run)

        mock_capture_report.delay.assert_not_called()

    @patch(f"{MODULE}.internal_reporting_team_id", return_value=None)
    @patch(f"{MODULE}.capture_mcp_analytics_report")
    @patch(f"{MODULE}._get_all_mcp_analytics_reports")
    @patch("posthoganalytics.feature_enabled", return_value=False)
    def test_rerun_queues_only_organizations_not_yet_queued(
        self,
        _mock_feature_enabled: MagicMock,
        mock_get_reports: MagicMock,
        mock_capture_report: MagicMock,
        _mock_internal_team_id: MagicMock,
    ) -> None:
        org_a, org_b = str(uuid4()), str(uuid4())
        mock_get_reports.side_effect = lambda period: {org_a: {}, org_b: {}}
        mock_capture_report.delay.side_effect = [None, Exception("broker down"), None]

        with pytest.raises(RuntimeError, match="1 organizations"):
            send_mcp_analytics_usage_reports(at="2022-01-06")
        send_mcp_analytics_usage_reports(at="2022-01-06")

        queued = [call.kwargs["organization_id"] for call in mock_capture_report.delay.call_args_list]
        assert queued == [org_a, org_b, org_b]

    @parameterized.expand(
        [
            ("send_raises", Exception("capture down"), "capture down"),
            ("send_retries_exhausted", None, "MCP analytics usage report was not delivered"),
        ]
    )
    @patch(f"{MODULE}.capture_event")
    @patch(f"{MODULE}.get_ph_client")
    def test_capture_failure_sends_the_failure_event(
        self,
        _name: str,
        send_result: Exception | None,
        error: str,
        _mock_get_ph_client: MagicMock,
        mock_capture_event: MagicMock,
    ) -> None:
        mock_capture_event.side_effect = [send_result, "failure-event-uuid"]

        with pytest.raises(Exception, match=error):
            capture_mcp_analytics_report.run(organization_id="org", report_dict={}, at_date=None)

        failure_call = mock_capture_event.call_args_list[1].kwargs
        assert failure_call["name"] == MCP_ANALYTICS_USAGE_FAILURE_EVENT
        assert failure_call["properties"] == {"error": error}

    @patch("posthog.management.commands.send_mcp_analytics_usage_report.send_mcp_analytics_usage_reports")
    def test_command_claims_each_date_once(self, mock_task: MagicMock) -> None:
        cache.delete(usage_report_dispatch_lock_key("2022-01-06"))

        call_command("send_mcp_analytics_usage_report", "--async", "--dry-run", "--date=2022-01-06")
        call_command("send_mcp_analytics_usage_report", "--async", "--date=2022-01-06")
        with pytest.raises(CommandError, match="already dispatched"):
            call_command("send_mcp_analytics_usage_report", "--async", "--date=2022-1-6")

        assert mock_task.delay.call_count == 2
        cache.delete(usage_report_dispatch_lock_key("2022-01-06"))
