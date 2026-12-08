import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.core.cache import cache
from django.db import OperationalError, connection
from django.db.models import F
from django.http import QueryDict
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import posthoganalytics
from parameterized import parameterized
from rest_framework import exceptions, status
from rest_framework.request import Request
from social_django.models import UserSocialAuth

from posthog.constants import AvailableFeature
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.errors import ClickHouseQueryTimeOut
from posthog.models import OAuthApplication, Organization, User
from posthog.models.github_integration_base import PullRequestCiStatus
from posthog.models.integration import GitHubInstallationUnavailableError, GitHubIntegration, GitHubIntegrationError
from posthog.models.team.team import Team
from posthog.models.user_integration import UserIntegration
from posthog.rate_limit import ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle
from posthog.temporal.oauth import (
    ARRAY_APP_CLIENT_ID_DEV,
    ARRAY_APP_CLIENT_ID_EU,
    ARRAY_APP_CLIENT_ID_US,
    create_oauth_access_token_for_user,
)

from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.actions.backend.facade.testing import create_action
from products.event_definitions.backend.models import EventDefinition
from products.event_definitions.backend.models.property_definition import PropertyDefinition
from products.signals.backend.artefact_schemas import (
    ActionabilityAssessment,
    ActionabilityChoice,
    ChannelAssignment,
    CheckObservation,
    Dismissal,
    NoteArtefact,
    PriorityAssessment,
    PullRequestLink,
    RankingModelResult,
    RankingScore,
    ReportLink,
    SuggestedReviewers,
)
from products.signals.backend.enums import (
    ReportLinkKind,
    ReportLinkWritePath,
    ReportPriority,
    SignalSourceProduct,
    SignalSourceType,
)
from products.signals.backend.implementation_pr import (
    ImplementationPr,
    fetch_implementation_pr_state_for_reports,
    fetch_implementation_pr_urls_for_reports,
    implementation_pr_needed_by_another_report,
)
from products.signals.backend.models import (
    ArtefactAttribution,
    SignalEmissionRecord,
    SignalReport,
    SignalReportArtefact,
    SignalReportAssignment,
    SignalReportCheck,
    SignalReportMonitoringAttempt,
    SignalReportPullRequest,
    SignalReportTask,
    SignalScoutConfig,
    SignalScoutRun,
    SignalTeamConfig,
    SignalUserAutonomyConfig,
)
from products.signals.backend.personal_ranking.candidates import priority_order
from products.signals.backend.ranking.cache import refresh_report_ranking_cache
from products.signals.backend.report_actionability_update import INBOX_ACTIONABILITY_EXPLANATION
from products.signals.backend.report_assignments import create_claim
from products.signals.backend.report_checks import CheckComparison
from products.signals.backend.report_claims import get_active_claim
from products.signals.backend.report_link_summary import link_summaries
from products.signals.backend.report_merge import MERGE_DISMISSAL_REASON
from products.signals.backend.report_monitoring_aggregation import MonitoringAggregation
from products.signals.backend.report_monitoring_attempts import check_definition_version, current_monitoring_attempt
from products.signals.backend.report_monitoring_outcomes import AGGREGATION_REASONS, ALL_CHECKS_CANCELLED_REASON
from products.signals.backend.report_relationships import relationship_summaries
from products.signals.backend.report_repository import INBOX_REPOSITORY_REASON
from products.signals.backend.scout_harness.profile.builders import _recent_reviewer_corrections
from products.signals.backend.serializers import ReportMetricListSerializer, SignalReportFilterQuerySerializer
from products.signals.backend.signal_metadata import REASSIGN_SIGNAL_ROW_CAP, ReportSignalMeta
from products.signals.backend.task_run_artefacts import (
    TASK_RUN_TYPE_IMPLEMENTATION,
    TASK_RUN_TYPE_RESEARCH,
    append_task_run_artefact,
    record_implementation_task,
    record_report_task,
)
from products.signals.backend.test.report_metric_test_fixtures import trends_metric_query
from products.signals.backend.test.test_refunds import _make_refund
from products.signals.backend.throttles import ReportMetricRefreshThrottle
from products.signals.backend.views import (
    PR_CI_STATUS_MAX_REPORTS,
    SignalReportListPagination,
    SignalReportStateRequestSerializer,
    SignalReportViewSet,
    classify_report_list_client,
    parse_pr_ci_status_report_ids,
)
from products.tasks.backend.facade.api import Channel
from products.tasks.backend.facade.repo_selection_types import RepoSelectionResult

if TYPE_CHECKING:
    from products.tasks.backend.models import Task, TaskRun


def _ci_status(ci_status: str) -> PullRequestCiStatus:
    return PullRequestCiStatus(ci_status=ci_status, has_conflict=False)


def authenticate_as_sandbox_token(test: APIBaseTest, *, scopes: list[str] | None = None) -> None:
    for client_id in (ARRAY_APP_CLIENT_ID_DEV, ARRAY_APP_CLIENT_ID_US, ARRAY_APP_CLIENT_ID_EU):
        OAuthApplication.objects.get_or_create(
            client_id=client_id,
            defaults={
                "name": "Array Test App",
                "client_type": OAuthApplication.CLIENT_PUBLIC,
                "authorization_grant_type": OAuthApplication.GRANT_AUTHORIZATION_CODE,
                "redirect_uris": "https://app.posthog.com/callback",
                "algorithm": "RS256",
            },
        )
    token = create_oauth_access_token_for_user(
        test.user,
        test.team.id,
        scopes=scopes if scopes is not None else ["task:read", "task:write"],
    )
    test.client.logout()
    test.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")


def _set_team(team: Team, **fields: object) -> None:
    for name, value in fields.items():
        setattr(team, name, value)
    team.save(update_fields=list(fields))


def _suggest_source(report: SignalReport, product: str) -> None:
    SignalReportArtefact.objects.create(
        team=report.team,
        report=report,
        type=SignalReportArtefact.ArtefactType.SOURCE_SUGGESTION,
        content=json.dumps({"product": product, "reason": "It would show what happened."}),
    )


def _seen_event(team: Team, name: str, *, days_ago: int) -> None:
    EventDefinition.objects.create(
        team=team, project_id=team.project_id, name=name, last_seen_at=timezone.now() - timedelta(days=days_ago)
    )


class TestSignalReportStateRequest(SimpleTestCase):
    @parameterized.expand([("resolved", True), ("suppressed", False), ("potential", False)])
    def test_no_action_needed_requires_resolution(self, target: str, valid: bool) -> None:
        serializer = SignalReportStateRequestSerializer(data={"state": target, "dismissal_reason": "no_action_needed"})
        assert serializer.is_valid() == valid
        if not valid:
            assert "dismissal_reason" in serializer.errors


class TestSignalReportFilterQueryTags(SimpleTestCase):
    @parameterized.expand(
        [
            ("normalizes_and_dedupes", ["Billing", "On Call", "on_call"], ["billing", "on-call"]),
            ("splits_a_comma_separated_value", ["billing,on-call"], ["billing", "on-call"]),
        ]
    )
    def test_tags_normalize_to_slugs(self, _name: str, raw: list[str], expected: list[str]) -> None:
        serializer = SignalReportFilterQuerySerializer(data=QueryDict(urlencode([("tags", t) for t in raw])))
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["tags"] == expected

    def test_tags_with_nothing_left_after_normalization_are_rejected(self) -> None:
        serializer = SignalReportFilterQuerySerializer(data=QueryDict("tags=---"))
        assert not serializer.is_valid()
        assert "tags" in serializer.errors


class TestReportListClientClassification(SimpleTestCase):
    @parameterized.expand(
        [
            ("desktop", "posthog/desktop.hog.dev; version: 0.61.84", "desktop"),
            ("web", "Mozilla/5.0 AppleWebKit/537.36 Chrome/140.0.0.0", "web"),
            ("other", "PostmanRuntime/7.45.0", "other"),
        ]
    )
    def test_classifies_user_agent(self, _name: str, user_agent: str, expected: str) -> None:
        assert classify_report_list_client(user_agent) == expected


class TestReportMetricRefreshThrottle(SimpleTestCase):
    def test_uses_one_team_bucket_for_every_auth_method(self) -> None:
        throttle = ReportMetricRefreshThrottle()
        view = SimpleNamespace(team_id=42)
        requests = [
            cast(Request, SimpleNamespace(user=SimpleNamespace(is_authenticated=True, pk=user_id)))
            for user_id in (1, 2)
        ]

        first_key, second_key = (throttle.get_cache_key(request, view) for request in requests)

        assert first_key == second_key
        assert first_key is not None and "team_42" in first_key

    def test_refresh_action_uses_the_user_aware_throttle(self) -> None:
        assert SignalReportViewSet.refresh_metrics.kwargs["throttle_classes"] == [
            ReportMetricRefreshThrottle,
            ClickHouseBurstRateThrottle,
            ClickHouseSustainedRateThrottle,
        ]


class TestReportMetricListInterval(SimpleTestCase):
    @parameterized.expand(
        [
            ("named", {"interval": "hour"}, "hour"),
            ("trends_default", {}, "day"),
            ("explicit_null", {"interval": None}, "day"),
            ("weekdays_only", {"dateRange": {"date_from": "-14d", "daysOfWeek": [1, 2, 3, 4, 5]}}, "day"),
            ("smoothed", {"trendsFilter": {"smoothingIntervals": 7}}, None),
        ]
    )
    def test_interval_is_null_when_the_buckets_are_moving_averages(
        self, _name: str, source: dict[str, Any], expected: str | None
    ) -> None:
        query = trends_metric_query(series=[{"kind": "EventsNode", "event": "$exception"}])
        query["source"].update(source)
        metric = {"metric_id": "errors", "title": "Errors", "kind": "occurrences", "query": query}

        assert ReportMetricListSerializer(metric).data["interval"] == expected


class TestSignalReportDeleteAPI(APIBaseTest):
    def _url(self, report_id: str | None = None) -> str:
        base = f"/api/projects/{self.team.id}/signals/reports/"
        if report_id:
            return f"{base}{report_id}/"
        return base

    def _create_report(self, team=None, report_status=SignalReport.Status.READY) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team,
            status=report_status,
            title="Test report",
            summary="Test summary",
            signal_count=3,
            total_weight=1.5,
        )

    # --- Delete ---

    @parameterized.expand(
        [
            ("from_ready", SignalReport.Status.READY, status.HTTP_202_ACCEPTED),
            ("from_potential", SignalReport.Status.POTENTIAL, status.HTTP_202_ACCEPTED),
            ("from_candidate", SignalReport.Status.CANDIDATE, status.HTTP_202_ACCEPTED),
            # Suppressed reports are excluded from the base queryset when no status
            # filter is supplied, so detail delete returns 404.
            ("from_suppressed", SignalReport.Status.SUPPRESSED, status.HTTP_404_NOT_FOUND),
            ("from_failed", SignalReport.Status.FAILED, status.HTTP_202_ACCEPTED),
        ]
    )
    def test_delete_report_starts_deletion_workflow(self, _name, initial_status, expected_status):
        report = self._create_report(report_status=initial_status)
        response = self.client.delete(self._url(str(report.id)))
        assert response.status_code == expected_status
        if expected_status == status.HTTP_202_ACCEPTED:
            assert response.json() == {"status": "deletion_started", "report_id": str(report.id)}
        report.refresh_from_db()
        if expected_status == status.HTTP_202_ACCEPTED:
            assert report.status == SignalReport.Status.DELETED
        else:
            assert report.status == initial_status

    def test_deleted_report_excluded_from_list(self):
        report = self._create_report()
        self.client.delete(self._url(str(report.id)))
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert all(r["id"] != str(report.id) for r in response.json()["results"])

    def test_delete_other_teams_report_forbidden(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        report = self._create_report(team=other_team)
        response = self.client.delete(self._url(str(report.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        report.refresh_from_db()
        assert report.status == SignalReport.Status.READY

    def test_delete_already_deleted_report_returns_404(self):
        report = self._create_report(report_status=SignalReport.Status.DELETED)
        response = self.client.delete(self._url(str(report.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestSignalReportListAPI(APIBaseTest):
    """GET list/retrieve: `priority` from actionability artefacts; `ordering` (comma-separated, e.g. `status,-total_weight`)."""

    def setUp(self) -> None:
        super().setUp()
        sort_cache = patch("products.signals.backend.views.organization_inbox_sort_cache_enabled", return_value=True)
        self.sort_cache_flag = sort_cache.start()
        self.addCleanup(sort_cache.stop)

    def _assert_personal_ranking_sorts_like_the_list(self, body: dict[str, Any]) -> None:
        # The personal ranking reorders `for_you` reports in Python, and its fallback must match this list.
        ids = [r["id"] for r in body["results"]]
        reports = list(SignalReport.objects.filter(team=self.team, id__in=ids))
        assert priority_order(self.team.id, reports) == ids

    def _list_url(self, **query) -> str:
        base = f"/api/projects/{self.team.id}/signals/reports/"
        if not query:
            return base
        return f"{base}?{urlencode(query)}"

    def _create_report(self, **kwargs) -> SignalReport:
        defaults = {
            "team": self.team,
            "status": SignalReport.Status.READY,
            "title": "Test report",
            "summary": "Test summary",
            "signal_count": 3,
            "total_weight": 1.5,
        }
        defaults.update(kwargs)
        return SignalReport.objects.create(**defaults)

    def _enable_feature(self, feature: AvailableFeature) -> None:
        self.organization.available_product_features = [
            {"name": feature, "key": feature},
        ]
        self.organization.save(update_fields=["available_product_features"])

    @staticmethod
    def _affected_users_metric(*, series: dict) -> dict:
        return {
            "metric_id": "affected-users",
            "title": "Affected users",
            "kind": "affected_users",
            "role": "primary",
            "value": 17,
            "value_at": "2026-08-29T12:00:00Z",
            "series": [4, 6, 7],
            "value_format": "count",
            "unit": "users",
            "query": trends_metric_query(series=[series]),
            "caption": "Unique people in the last 30 days.",
            "comparison": {"value": 11, "label": "Previous period"},
        }

    @staticmethod
    def _legacy_queryless_metric() -> dict:
        return {
            "metric_id": "conversion-impact",
            "title": "Conversion impact",
            "kind": "conversion_rate",
            "role": "supporting",
            "value": 12,
            "value_at": "2026-08-29T12:00:00Z",
            "value_format": "percentage",
            "unit": None,
            "query": None,
            "caption": "Observed during research.",
            "comparison": {"value": 15, "label": "Previous period"},
        }

    @staticmethod
    def _legacy_unsupported_series_metric(*, series: dict) -> dict:
        return {
            "metric_id": "legacy-impact",
            "title": "Legacy impact",
            "kind": "custom",
            "role": "supporting",
            "value": 12,
            "value_at": "2026-08-29T12:00:00Z",
            "value_format": "count",
            "unit": "events",
            "query": trends_metric_query(series=[series]),
            "caption": None,
            "comparison": {"value": 9, "label": "Previous period"},
        }

    def _priority_artefact(
        self,
        report: SignalReport,
        *,
        priority: str | None,
        created_at=None,
    ) -> SignalReportArtefact:
        payload = {"explanation": "x"}
        if priority is not None:
            payload["priority"] = priority
        art = SignalReportArtefact(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT,
            content=json.dumps(payload),
        )
        if created_at is not None:
            art.save()
            SignalReportArtefact.objects.filter(pk=art.pk).update(created_at=created_at)
            art.refresh_from_db()
        else:
            art.save()
        return art

    def _assign_channel(self, report: SignalReport, channel: Channel | None) -> SignalReportArtefact:
        return SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=ChannelAssignment(channel_id=channel.id if channel else None),
            attribution=ArtefactAttribution.system(),
        )

    def _actionability_artefact(
        self, report: SignalReport, *, actionability: str, already_addressed: bool = False
    ) -> SignalReportArtefact:
        payload = {
            "explanation": "x",
            "actionability": actionability,
            "already_addressed": already_addressed,
        }
        art = SignalReportArtefact(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.ACTIONABILITY_JUDGMENT,
            content=json.dumps(payload),
        )
        art.save()
        return art

    @parameterized.expand([("event", None), ("hogql", "properties.$browser = 'Chrome'")])
    def test_list_and_retrieve_include_typed_impact_metrics_without_running_them(
        self, _name: str, expression: str | None
    ) -> None:
        query = trends_metric_query(series=[{"kind": "EventsNode", "event": "$exception", "math": "dau"}])
        if expression is not None:
            query["source"]["series"][0]["properties"] = [{"type": "hogql", "key": expression}]
        metric = {
            "metric_id": "affected-users",
            "title": "Affected users",
            "kind": "affected_users",
            "role": "primary",
            "value": 17,
            "value_at": "2026-08-29T12:00:00Z",
            "series": [3, 5, 9],
            "value_format": "count",
            "unit": "users",
            "query": query,
            "caption": "Unique people in the last 30 days.",
            "comparison": None,
        }
        report = self._create_report(metrics=[metric])

        list_response = self.client.get(self._list_url())
        assert list_response.status_code == status.HTTP_200_OK
        row = next(item for item in list_response.json()["results"] if item["id"] == str(report.id))
        assert row["metrics"][0]["value"] == 17.0
        assert row["metrics"][0]["series"] == [3.0, 5.0, 9.0]
        assert "query" not in row["metrics"][0]
        assert "comparison" not in row["metrics"][0]

        retrieve_response = self.client.get(f"{self._list_url()}{report.id}/")
        assert retrieve_response.status_code == status.HTTP_200_OK
        assert retrieve_response.json()["metrics"][0]["metric_id"] == "affected-users"
        assert retrieve_response.json()["metrics"][0]["query"] == metric["query"]

    def test_list_hides_reports_an_opted_out_scout_authored_unless_asked(self) -> None:
        listed = self._create_report()
        edited_only = self._create_report()
        authored = self._create_report()
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-digest", output_destinations={"inbox": False}
        )
        task = apps.get_model("tasks", "Task").objects.create(team=self.team, title="scout", description="d")
        SignalScoutRun.objects.create(
            team=self.team,
            task_run=apps.get_model("tasks", "TaskRun").objects.create(team=self.team, task=task),
            scout_config=config,
            skill_name=config.skill_name,
            skill_version=1,
            emitted_report_ids=[str(authored.id), None],
            edited_report_ids=[str(edited_only.id)],
        )

        with CaptureQueriesContext(connection) as ctx:
            default_ids = {row["id"] for row in self.client.get(self._list_url()).json()["results"]}
        report_list_sql = [q["sql"] for q in ctx.captured_queries if 'FROM "signals_signalreport"' in q["sql"]]
        opt_in_ids = {row["id"] for row in self.client.get(self._list_url(include_unlisted="true")).json()["results"]}
        retrieve_response = self.client.get(f"{self._list_url()}{authored.id}/")

        assert report_list_sql
        # A per-report containment probe of the scout run table runs before the page limit and slows every inbox load.
        assert not any("@>" in sql for sql in report_list_sql)
        assert default_ids == {str(listed.id), str(edited_only.id)}
        assert opt_in_ids == {str(listed.id), str(edited_only.id), str(authored.id)}
        assert retrieve_response.status_code == status.HTTP_200_OK

    def test_property_restricted_member_cannot_read_metric_snapshot_or_definition(self) -> None:
        self._enable_feature(AvailableFeature.PROPERTY_ACCESS_CONTROL)
        property_definition = PropertyDefinition.objects.create(
            team=self.team,
            name="secret_plan",
            property_type="String",
            type=PropertyDefinition.Type.EVENT,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=property_definition,
            organization_member=self.organization_membership,
            access_level=PropertyAccessLevel.NONE.value,
        )
        metric = self._affected_users_metric(
            series={
                "kind": "EventsNode",
                "event": "$exception",
                "math": "dau",
                "properties": [
                    {
                        "key": "secret_plan",
                        "value": ["enterprise"],
                        "operator": "exact",
                        "type": "event",
                    }
                ],
            }
        )
        report = self._create_report(metrics=[metric])

        list_response = self.client.get(self._list_url())
        assert list_response.status_code == status.HTTP_200_OK
        list_metric = next(item for item in list_response.json()["results"] if item["id"] == str(report.id))["metrics"][
            0
        ]
        assert list_metric["value"] is None
        assert list_metric["value_at"] is None
        assert list_metric["series"] is None
        assert "query" not in list_metric
        assert "comparison" not in list_metric

        detail_response = self.client.get(f"{self._list_url()}{report.id}/")
        assert detail_response.status_code == status.HTTP_200_OK
        detail_metric = detail_response.json()["metrics"][0]
        assert detail_metric["value"] is None
        assert detail_metric["value_at"] is None
        assert detail_metric["series"] is None
        assert "comparison" not in detail_metric
        assert detail_metric["query"] is None

    @parameterized.expand([("event", None), ("hogql", "properties.secret_plan = 'enterprise'")])
    def test_viewer_property_grant_keeps_live_query_but_hides_userless_snapshot(
        self, _name: str, expression: str | None
    ) -> None:
        self._enable_feature(AvailableFeature.PROPERTY_ACCESS_CONTROL)
        property_definition = PropertyDefinition.objects.create(
            team=self.team,
            name="secret_plan",
            property_type="String",
            type=PropertyDefinition.Type.EVENT,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=property_definition,
            access_level=PropertyAccessLevel.NONE.value,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=property_definition,
            organization_member=self.organization_membership,
            access_level=PropertyAccessLevel.READ.value,
        )
        metric = self._affected_users_metric(series={"kind": "EventsNode", "event": "$exception", "math": "dau"})
        if expression is not None:
            metric["query"]["source"]["series"][0]["properties"] = [{"type": "hogql", "key": expression}]
        report = self._create_report(metrics=[metric])

        list_response = self.client.get(self._list_url())
        assert list_response.status_code == status.HTTP_200_OK
        list_metric = next(item for item in list_response.json()["results"] if item["id"] == str(report.id))["metrics"][
            0
        ]
        assert list_metric["value"] is None
        assert list_metric["value_at"] is None

        detail_response = self.client.get(f"{self._list_url()}{report.id}/")
        assert detail_response.status_code == status.HTTP_200_OK
        detail_metric = detail_response.json()["metrics"][0]
        assert detail_metric["value"] is None
        assert detail_metric["value_at"] is None
        assert "comparison" not in detail_metric
        assert detail_metric["query"] == metric["query"]

    def test_action_restricted_member_cannot_read_metric_snapshot_or_definition(self) -> None:
        self._enable_feature(AvailableFeature.ACCESS_CONTROL)
        action = create_action(team=self.team, name="Restricted action")
        AccessControl.objects.create(
            team=self.team,
            resource="action",
            resource_id=str(action.id),
            access_level="none",
        )
        metric = self._affected_users_metric(series={"kind": "ActionsNode", "id": action.id, "math": "dau"})
        report = self._create_report(metrics=[metric])

        list_response = self.client.get(self._list_url())
        assert list_response.status_code == status.HTTP_200_OK
        list_metric = next(item for item in list_response.json()["results"] if item["id"] == str(report.id))["metrics"][
            0
        ]
        assert list_metric["value"] is None
        assert list_metric["value_at"] is None

        detail_response = self.client.get(f"{self._list_url()}{report.id}/")
        assert detail_response.status_code == status.HTTP_200_OK
        detail_metric = detail_response.json()["metrics"][0]
        assert detail_metric["value"] is None
        assert detail_metric["value_at"] is None
        assert "comparison" not in detail_metric
        assert detail_metric["query"] is None

    def test_queryless_snapshot_is_redacted_when_action_provenance_cannot_be_proven(self) -> None:
        self._enable_feature(AvailableFeature.ACCESS_CONTROL)
        action = create_action(team=self.team, name="Restricted action")
        AccessControl.objects.create(
            team=self.team,
            resource="action",
            resource_id=str(action.id),
            access_level="none",
        )
        report = self._create_report(metrics=[self._legacy_queryless_metric()])

        list_response = self.client.get(self._list_url())
        assert list_response.status_code == status.HTTP_200_OK
        list_metric = next(item for item in list_response.json()["results"] if item["id"] == str(report.id))["metrics"][
            0
        ]
        assert list_metric["value"] is None
        assert list_metric["value_at"] is None

        detail_response = self.client.get(f"{self._list_url()}{report.id}/")
        assert detail_response.status_code == status.HTTP_200_OK
        detail_metric = detail_response.json()["metrics"][0]
        assert detail_metric["value"] is None
        assert detail_metric["value_at"] is None
        assert "comparison" not in detail_metric
        assert detail_metric["query"] is None

    def test_queryless_snapshot_is_redacted_for_scoped_task_token(self) -> None:
        report = self._create_report(metrics=[self._legacy_queryless_metric()])
        authenticate_as_sandbox_token(
            self,
            scopes=["task:read", "query:read", "event_definition:read", "action:read"],
        )

        detail_response = self.client.get(f"{self._list_url()}{report.id}/")

        assert detail_response.status_code == status.HTTP_200_OK
        detail_metric = detail_response.json()["metrics"][0]
        assert detail_metric["value"] is None
        assert detail_metric["value_at"] is None
        assert "comparison" not in detail_metric
        assert detail_metric["query"] is None

    def test_legacy_unsupported_series_and_snapshot_are_redacted(self) -> None:
        unsupported_series = (
            {
                "kind": "DataWarehouseNode",
                "id": "events",
                "id_field": "uuid",
                "table_name": "events",
                "timestamp_field": "timestamp",
                "distinct_id_field": "distinct_id",
                "math": "total",
            },
            {
                "kind": "GroupNode",
                "operator": "OR",
                "nodes": [{"kind": "EventsNode", "event": "$exception", "math": "total"}],
                "math": "total",
            },
        )

        for series in unsupported_series:
            with self.subTest(kind=series["kind"]):
                report = self._create_report(metrics=[self._legacy_unsupported_series_metric(series=series)])

                detail_response = self.client.get(f"{self._list_url()}{report.id}/")

                assert detail_response.status_code == status.HTTP_200_OK
                detail_metric = detail_response.json()["metrics"][0]
                assert detail_metric["value"] is None
                assert detail_metric["value_at"] is None
                assert "comparison" not in detail_metric
                assert detail_metric["query"] is None

    @parameterized.expand(
        [
            ("missing_query_scope", ["task:read", "event_definition:read"]),
            ("missing_event_scope", ["task:read", "query:read"]),
        ]
    )
    def test_task_token_cannot_read_event_metric_without_cross_resource_scopes(
        self, _name: str, scopes: list[str]
    ) -> None:
        metric = self._affected_users_metric(series={"kind": "EventsNode", "event": "$exception", "math": "dau"})
        report = self._create_report(metrics=[metric])
        authenticate_as_sandbox_token(self, scopes=scopes)

        detail_response = self.client.get(f"{self._list_url()}{report.id}/")

        assert detail_response.status_code == status.HTTP_200_OK
        detail_metric = detail_response.json()["metrics"][0]
        assert detail_metric["value"] is None
        assert detail_metric["value_at"] is None
        assert "comparison" not in detail_metric
        assert detail_metric["query"] is None

    def test_task_token_cannot_read_action_metric_without_action_scope(self) -> None:
        action = create_action(team=self.team, name="Scoped action")
        metric = self._affected_users_metric(series={"kind": "ActionsNode", "id": action.id, "math": "dau"})
        report = self._create_report(metrics=[metric])
        authenticate_as_sandbox_token(self, scopes=["task:read", "query:read"])

        detail_response = self.client.get(f"{self._list_url()}{report.id}/")

        assert detail_response.status_code == status.HTTP_200_OK
        detail_metric = detail_response.json()["metrics"][0]
        assert detail_metric["value"] is None
        assert detail_metric["value_at"] is None
        assert "comparison" not in detail_metric
        assert detail_metric["query"] is None

    def test_fully_scoped_task_token_can_read_event_metric(self) -> None:
        metric = self._affected_users_metric(series={"kind": "EventsNode", "event": "$exception", "math": "dau"})
        report = self._create_report(metrics=[metric])
        authenticate_as_sandbox_token(
            self,
            scopes=["task:read", "query:read", "event_definition:read"],
        )

        detail_response = self.client.get(f"{self._list_url()}{report.id}/")

        assert detail_response.status_code == status.HTTP_200_OK
        detail_metric = detail_response.json()["metrics"][0]
        assert detail_metric["value"] == 17.0
        assert detail_metric["value_at"] == "2026-08-29T12:00:00Z"
        assert "comparison" not in detail_metric
        assert detail_metric["query"] == metric["query"]

    def test_legacy_report_serializes_an_empty_metric_set(self) -> None:
        report = self._create_report()

        response = self.client.get(f"{self._list_url()}{report.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["metrics"] == []

    def _maybe_actionability_artefact(
        self, report: SignalReport, actionability: str | None
    ) -> SignalReportArtefact | None:
        if actionability is None:
            return None
        return self._actionability_artefact(report, actionability=actionability)

    # --- priority ---

    def test_list_includes_priority_from_priority_artefact(self):
        report = self._create_report()
        self._priority_artefact(report, priority="P2")

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        rows = response.json()["results"]
        row = next(r for r in rows if r["id"] == str(report.id))
        assert row["priority"] == "P2"

    def test_list_marks_a_report_whose_implementation_run_is_working(self):
        working = self._create_report()
        idle = self._create_report()
        task = apps.get_model("tasks", "Task").objects.create(team=self.team, title="impl", description="d")
        record_implementation_task(team_id=self.team.id, report_id=str(working.id), task_id=str(task.id))
        apps.get_model("tasks", "TaskRun").objects.create(team=self.team, task=task, status="in_progress")

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        rows = {row["id"]: row for row in response.json()["results"]}
        assert rows[str(working.id)]["implementation_in_flight"] is True
        assert rows[str(idle.id)]["implementation_in_flight"] is False

    def test_list_uses_latest_priority_artefact_by_created_at(self):
        report = self._create_report()
        now = timezone.now()
        self._priority_artefact(report, priority="P3", created_at=now - timedelta(hours=1))
        self._priority_artefact(report, priority="P1", created_at=now)

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["priority"] == "P1"

    def test_list_priority_null_without_priority_artefact(self):
        report = self._create_report()

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["priority"] is None

    @parameterized.expand(
        [
            ("invalid_json", "not-json{"),
            ("json_null", "null"),
            ("json_array", "[]"),
            ("non_string_priority", json.dumps({"priority": 2})),
            ("missing_priority_key", json.dumps({"choice": "immediately_actionable"})),
        ]
    )
    def test_list_priority_null_for_bad_artefact_content(self, _name, content):
        report = self._create_report()
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT,
            content=content,
        )

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["priority"] is None

    def test_retrieve_includes_priority(self):
        report = self._create_report()
        self._priority_artefact(report, priority="P0")

        url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/"
        response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["priority"] == "P0"

    @parameterized.expand(
        [
            ("replay_opt_in", "session_replay", lambda team: _set_team(team, session_recording_opt_in=True), False),
            (
                "exception_opt_in",
                "error_tracking",
                lambda team: _set_team(team, autocapture_exceptions_opt_in=True),
                False,
            ),
            ("recent_exception", "error_tracking", lambda team: _seen_event(team, "$exception", days_ago=1), False),
            ("stale_exception", "error_tracking", lambda team: _seen_event(team, "$exception", days_ago=60), True),
            ("recent_generation", "llm_analytics", lambda team: _seen_event(team, "$ai_generation", days_ago=1), False),
        ]
    )
    def test_source_suggestion_shows_on_the_detail_until_the_product_is_in_use(
        self, _name, product, start_using, still_suggested
    ):
        report = self._create_report()
        _suggest_source(report, product)
        url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/"
        expected = {"product": product, "reason": "It would show what happened."}

        assert self.client.get(url).json()["source_suggestion"] == expected
        start_using(self.team)
        # The freshness registry caches its answer, so drop it as its TTL would.
        cache.clear()
        assert self.client.get(url).json()["source_suggestion"] == (expected if still_suggested else None)

        row = next(r for r in self.client.get(self._list_url()).json()["results"] if r["id"] == str(report.id))
        assert row["source_suggestion"] is None

    def test_source_suggestion_hides_while_a_freshness_probe_fails(self):
        report = self._create_report()
        _suggest_source(report, "session_replay")
        _seen_event(self.team, "$exception", days_ago=1)
        cache.clear()
        url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/"

        with patch("posthog.data_freshness._probe_app_metrics", side_effect=RuntimeError("store unavailable")):
            assert self.client.get(url).json()["source_suggestion"] is None

    def test_plan_shows_on_the_detail_of_a_step_and_not_in_the_list(self):
        plan = self._create_report(title="feat(x): the plan")
        step = self._create_report(title="feat(x): a step")
        held_back_step = self._create_report(title="feat(x): a held back step", status=SignalReport.Status.SUPPRESSED)
        SignalReportArtefact.objects.create(
            team=self.team,
            report=held_back_step,
            type=SignalReportArtefact.ArtefactType.SAFETY_JUDGMENT,
            content=json.dumps({"choice": False, "explanation": "Asks to disable a safety control."}),
        )
        for step_report in (step, held_back_step):
            SignalReportArtefact.add_log(
                team_id=self.team.id,
                report_id=str(step_report.id),
                content=ReportLink(kind=ReportLinkKind.PART_OF, report_id=str(plan.id)),
                attribution=ArtefactAttribution.system(),
            )

        detail = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{step.id}/").json()
        assert detail["plan"] == {
            "id": str(plan.id),
            "title": "feat(x): the plan",
            "status": "ready",
            "steps": [
                {
                    "id": str(step.id),
                    "title": "feat(x): a step",
                    "status": "ready",
                    "depends_on": [],
                    "implementation_pr_url": None,
                    "implementation_pr_state": None,
                    "suppression_source": None,
                },
                {
                    "id": str(held_back_step.id),
                    "title": "feat(x): a held back step",
                    "status": "suppressed",
                    "depends_on": [],
                    "implementation_pr_url": None,
                    "implementation_pr_state": None,
                    "suppression_source": "safety_judge",
                },
            ],
        }
        row = next(r for r in self.client.get(self._list_url()).json()["results"] if r["id"] == str(step.id))
        assert row["plan"] is None

    def test_open_checks_show_on_the_detail_and_not_in_the_list(self):
        report = self._create_report()
        other_report = self._create_report()
        checks = {}
        for title, status_, target in [
            ("Pending check", SignalReportCheck.Status.PENDING, report),
            ("Active check", SignalReportCheck.Status.ACTIVE, report),
            ("Passed check", SignalReportCheck.Status.PASSED, report),
            ("Other report's check", SignalReportCheck.Status.ACTIVE, other_report),
        ]:
            checks[title] = SignalReportCheck.objects.for_team(self.team.id).create(
                team_id=self.team.id,
                report=target,
                title=title,
                kind=SignalReportCheck.Kind.METRIC_THRESHOLD,
                config={"metric_id": "errors", "comparison": {"operator": "lte", "value": 70}},
                soak_minutes=1440,
                status=status_,
                next_run_at=timezone.now() + timedelta(hours=6),
                expires_at=timezone.now() + timedelta(days=30),
            )

        detail = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/").json()
        assert detail["open_checks"] == [
            {
                "id": str(checks[title].id),
                "title": title,
                "kind": "metric_threshold",
                "status": status_,
            }
            for title, status_ in [("Active check", "active"), ("Pending check", "pending")]
        ]
        row = next(r for r in self.client.get(self._list_url()).json()["results"] if r["id"] == str(report.id))
        assert row["open_checks"] is None

    def _link(
        self, source: SignalReport, target: SignalReport, kind: ReportLinkKind, reason: str | None = None
    ) -> None:
        SignalReportArtefact.add_log(
            team_id=self.team.id,
            report_id=str(source.id),
            content=ReportLink(kind=kind, report_id=str(target.id), reason=reason),
            attribution=ArtefactAttribution.system(),
        )

    def test_list_renders_without_strips_when_the_link_read_fails(self) -> None:
        plan = self._create_report(title="the plan")
        layer = self._create_report(title="a layer")
        self._link(layer, plan, ReportLinkKind.PART_OF)

        with (
            patch("products.signals.backend.views.organization_inbox_card_links_enabled", return_value=True),
            patch("products.signals.backend.views.link_summaries", side_effect=RuntimeError("database unavailable")),
        ):
            response = self.client.get(self._list_url(scope="entire_project"))

        assert response.status_code == status.HTTP_200_OK
        assert {row["id"]: row["link_summary"] for row in response.json()["results"]} == {
            str(plan.id): None,
            str(layer.id): None,
        }

    @parameterized.expand([("flag_on", True), ("flag_off", False)])
    def test_list_rows_carry_the_link_their_strip_shows(self, _name: str, enabled: bool) -> None:
        plan = self._create_report(title="the plan")
        first = self._create_report(title="first layer")
        second = self._create_report(title="second layer")
        resolved = self._create_report(title="the old report", status=SignalReport.Status.RESOLVED)
        recurrence = self._create_report(title="it came back")
        unlinked = self._create_report(title="no links")
        for layer in (first, second):
            self._link(layer, plan, ReportLinkKind.PART_OF)
        self._link(second, first, ReportLinkKind.DEPENDS_ON)
        self._create_assignment(first, pr_url="https://github.com/org/repo/pull/7")
        self._link(recurrence, resolved, ReportLinkKind.RECURRENCE_OF)

        with patch("products.signals.backend.views.organization_inbox_card_links_enabled", return_value=enabled):
            response = self.client.get(self._list_url(scope="entire_project"))

        assert response.status_code == status.HTTP_200_OK
        rows = {row["id"]: row["link_summary"] for row in response.json()["results"]}
        if not enabled:
            assert set(rows.values()) == {None}
            return
        assert rows[str(unlinked.id)] is None
        assert rows[str(second.id)]["kind"] == "part_of"
        assert rows[str(second.id)]["other_links"] == []
        assert rows[str(second.id)]["plan"]["lead_step_id"] == str(first.id)
        assert [step["state"] for step in rows[str(second.id)]["plan"]["steps"]] == ["in_review", "waiting"]
        assert rows[str(plan.id)]["kind"] == "plan"
        assert rows[str(recurrence.id)]["kind"] == "recurrence_of"
        assert rows[str(recurrence.id)]["report"]["id"] == str(resolved.id)
        assert rows[str(recurrence.id)]["report"]["status"] == "resolved"

    @parameterized.expand([("link_summaries", link_summaries), ("relationship_summaries", relationship_summaries)])
    def test_page_link_reads_issue_constant_queries(self, _name: str, read_page) -> None:
        def seed(count: int) -> list[str]:
            ids = []
            for i in range(count):
                plan = self._create_report(title=f"plan {i}")
                layer = self._create_report(title=f"layer {i}")
                self._link(layer, plan, ReportLinkKind.PART_OF)
                self._link(layer, self._create_report(title=f"old {i}"), ReportLinkKind.RECURRENCE_OF)
                ids += [str(plan.id), str(layer.id)]
            return ids

        single = seed(1)
        with CaptureQueriesContext(connection) as for_one:
            read_page(team_id=self.team.id, report_ids=single, monitoring_enabled=True)

        page = single + seed(4)
        with CaptureQueriesContext(connection) as for_many:
            result = read_page(team_id=self.team.id, report_ids=page, monitoring_enabled=True)

        assert len(result) == 10
        assert len(for_many.captured_queries) == len(for_one.captured_queries)

    def test_list_and_detail_agree_on_every_visible_relationship(self) -> None:
        plan = self._create_report(title="the plan")
        old = self._create_report(title="the old report", status=SignalReport.Status.CLOSED)
        steps = []
        for position in range(1, 6):
            step = self._create_report(title=f"step {position}")
            self._link(step, plan, ReportLinkKind.PART_OF)
            steps.append(step)
            if position == 2:
                removed = self._create_report(title="a removed step")
                self._link(removed, plan, ReportLinkKind.PART_OF)
                self._link(plan, removed, ReportLinkKind.DEPENDS_ON)
                removed.status = SignalReport.Status.DELETED
                removed.save()
        self._link(steps[2], steps[1], ReportLinkKind.DEPENDS_ON)
        self._link(plan, old, ReportLinkKind.RECURRENCE_OF, reason="The same error returned after the fix.")
        self._link(plan, old, ReportLinkKind.FOLLOW_UP_OF)

        response = self.client.get(self._list_url(scope="entire_project", limit=50))

        assert response.status_code == status.HTTP_200_OK
        rows = {row["id"]: row["relationship_summary"] for row in response.json()["results"]}

        def preview(summary: dict) -> list[tuple[str, str, str, int | None]]:
            return [
                (link["kind"], link["direction"], link["report"]["title"], link["step_position"])
                for link in summary["preview"]
            ]

        plan_counts = [
            {"kind": "recurrence_of", "direction": "outgoing", "count": 1},
            {"kind": "part_of", "direction": "incoming", "count": 5},
            {"kind": "follow_up_of", "direction": "outgoing", "count": 1},
        ]
        # Five steps would fill the preview alone, so the first pass keeps one link of each kind.
        assert rows[str(plan.id)]["total"] == 7
        assert rows[str(plan.id)]["counts"] == plan_counts
        assert preview(rows[str(plan.id)]) == [
            ("recurrence_of", "outgoing", "the old report", None),
            ("part_of", "incoming", "step 1", 1),
            ("part_of", "incoming", "step 2", 2),
            ("part_of", "incoming", "step 3", 3),
            ("follow_up_of", "outgoing", "the old report", None),
        ]
        assert rows[str(plan.id)]["has_more"] is True
        # Notes stay on the detail read, so list rows carry no free-form link text.
        assert all("reason" not in link for link in rows[str(plan.id)]["preview"])
        assert preview(rows[str(steps[2].id)]) == [
            ("part_of", "outgoing", "the plan", 3),
            ("depends_on", "outgoing", "step 2", None),
        ]
        assert rows[str(steps[2].id)]["has_more"] is False

        detail_url = f"/api/projects/{self.team.id}/signals/reports/{plan.id}/"
        first = self.client.get(detail_url, {"relationships_limit": 4}).json()["relationships"]
        second = self.client.get(
            detail_url, {"relationships_limit": 4, "relationships_offset": first["next_offset"]}
        ).json()["relationships"]
        assert first["counts"] == second["counts"] == plan_counts
        assert first["total"] == 7
        assert first["relationships"][0]["reason"] == "The same error returned after the fix."
        assert [
            (link["kind"], link["report"]["title"]) for link in first["relationships"] + second["relationships"]
        ] == [
            ("recurrence_of", "the old report"),
            *(("part_of", f"step {position}") for position in range(1, 6)),
            ("follow_up_of", "the old report"),
        ]
        assert second["next_offset"] is None

        old_detail = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{old.id}/").json()
        assert [
            (link["kind"], link["direction"], link["report"]["id"])
            for link in old_detail["relationships"]["relationships"]
        ] == [
            ("recurrence_of", "incoming", str(plan.id)),
            ("follow_up_of", "incoming", str(plan.id)),
        ]

    @parameterized.expand([("unassigned", False), ("assigned", True)])
    def test_channel_id_is_the_same_in_the_list_and_the_detail(self, _name, assign):
        channel = Channel.objects.create(team=self.team, name="Reports") if assign else None
        report = self._create_report()
        if channel:
            self._assign_channel(report, channel)
        expected = str(channel.id) if channel else None

        url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/"
        response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["channel_id"] == expected

        list_response = self.client.get(self._list_url())
        assert list_response.status_code == status.HTTP_200_OK
        row = next(r for r in list_response.json()["results"] if r["id"] == str(report.id))
        assert row["channel_id"] == expected

    def test_artefact_count_is_the_same_in_the_list_and_the_detail(self):
        report = self._create_report()
        self._priority_artefact(report, priority="P1")
        self._actionability_artefact(report, actionability="immediately_actionable")
        self._ranking_score_artefact(report)

        list_response = self.client.get(self._list_url())
        assert list_response.status_code == status.HTTP_200_OK
        row = next(r for r in list_response.json()["results"] if r["id"] == str(report.id))
        assert row["artefact_count"] == 2

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["artefact_count"] == 2

    def _ranking_score_artefact(
        self,
        report: SignalReport,
        content: str | None = None,
        scores: dict[str, float] | None = None,
        heads: list[dict] | None = None,
        lifts: dict[str, float] | None = None,
        embedding_inserted_at: datetime | None = None,
        extra_metadata: dict | None = None,
    ) -> SignalReportArtefact:
        served = RankingModelResult(
            model_name="report_embeddings",
            model_version="2026-09-01",
            model_kind="xgboost",
            roles=["served"],
            feature_schema_version=1,
            status="scored",
            scores=scores or {"open": 0.5, "merged": 0.2},
            lifts=lifts or {},
            metadata={
                "heads": heads or [{"head": "open", "readable": True}, {"head": "merged", "readable": False}],
                **(extra_metadata or {}),
            },
        )
        challenger = RankingModelResult(
            model_name="report_tabular",
            model_version="2026-09-10",
            model_kind="xgboost",
            roles=["challenger"],
            feature_schema_version=1,
            status="scored",
            scores={"open": 0.9},
        )
        if content is None:
            content = RankingScore(
                scored_at=datetime(2026, 9, 20, 12, 0, tzinfo=UTC),
                embedding_inserted_at=embedding_inserted_at,
                manifest_version="manifest",
                served_key=served.key,
                results={served.key: served, challenger.key: challenger},
            ).model_dump_json()
        return SignalReportArtefact.objects.create(
            team=self.team, report=report, type=SignalReportArtefact.ArtefactType.RANKING_SCORE, content=content
        )

    _RANKING_NOT_AVAILABLE: dict[str, Any] = {
        "status": "not_available",
        "model": None,
        "scored_at": None,
        "predictions": [],
    }
    _RANKING_UNSCORED: dict[str, Any] = {"status": "unscored", "model": None, "scored_at": None, "predictions": []}

    @parameterized.expand(
        [
            (
                "staff_sees_the_public_outcomes_of_the_served_result",
                True,
                None,
                None,
                None,
                {"open": 2.5},
                {
                    "status": "scored",
                    "model": "report_embeddings@2026-09-01",
                    "scored_at": "2026-09-20T12:00:00Z",
                    "predictions": [{"outcome": "open", "probability": 0.5, "lift": 2.5, "readable": True}],
                },
            ),
            (
                "legacy_score_without_lifts_computes_them_from_the_metadata",
                True,
                None,
                None,
                [
                    {"head": "open", "readable": True, "refit_classification_threshold": 0.25},
                    {"head": "merged", "readable": False, "refit_classification_threshold": 0.0},
                ],
                None,
                {
                    "status": "scored",
                    "model": "report_embeddings@2026-09-01",
                    "scored_at": "2026-09-20T12:00:00Z",
                    "predictions": [{"outcome": "open", "probability": 0.5, "lift": 2.0, "readable": True}],
                },
            ),
            ("non_staff_without_the_flag_is_not_available", False, None, None, None, None, _RANKING_NOT_AVAILABLE),
            (
                "invalid_content_reads_as_unscored",
                True,
                '{"served_key": "missing"}',
                None,
                None,
                None,
                _RANKING_UNSCORED,
            ),
            (
                "null_readable_head_keeps_the_score_with_no_readable_head",
                True,
                None,
                None,
                [{"head": None, "readable": True}],
                None,
                {
                    "status": "scored",
                    "model": "report_embeddings@2026-09-01",
                    "scored_at": "2026-09-20T12:00:00Z",
                    "predictions": [{"outcome": "open", "probability": 0.5, "lift": None, "readable": False}],
                },
            ),
            ("only_internal_heads_read_as_unscored", True, None, {"merged": 0.2}, None, None, _RANKING_UNSCORED),
        ]
    )
    def test_ranking_field_in_the_list_and_the_detail(self, _name, is_staff, content, scores, heads, lifts, expected):
        self.user.is_staff = is_staff
        self.user.save()
        report = self._create_report()
        stale = self._ranking_score_artefact(report, scores={"open": 0.9})
        SignalReportArtefact.objects.filter(pk=stale.pk).update(created_at=timezone.now() - timedelta(days=1))
        self._ranking_score_artefact(report, content=content, scores=scores, heads=heads, lifts=lifts)
        unscored = self._create_report(title="Unscored")

        list_response = self.client.get(self._list_url())
        assert list_response.status_code == status.HTTP_200_OK
        rows = {row["id"]: row for row in list_response.json()["results"]}
        assert rows[str(report.id)]["ranking"] == expected
        assert rows[str(unscored.id)]["ranking"] == (
            self._RANKING_UNSCORED if is_staff else self._RANKING_NOT_AVAILABLE
        )

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["ranking"] == expected

    @parameterized.expand(
        [
            ("flag_on", True, status.HTTP_200_OK),
            ("flag_off", False, status.HTTP_400_BAD_REQUEST),
            ("flag_error_fails_closed", RuntimeError("flags unavailable"), status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_model_sort_flag_opens_the_ranking_to_non_staff(self, _name, flag, expected_status):
        self.user.is_staff = False
        self.user.save()
        high = self._create_report(title="High")
        low = self._create_report(title="Low")
        self._ranking_score_artefact(high, scores={"open": 0.8123}, lifts={"open": 3.2})
        self._ranking_score_artefact(low, scores={"open": 0.1234}, lifts={"open": 0.5})

        evaluate = {"side_effect": flag} if isinstance(flag, Exception) else {"return_value": flag}
        with patch("products.signals.backend.ranking.access.feature_enabled_or_false", **evaluate):
            response = self.client.get(self._list_url(status="ready", ordering="-ranking_open,status,-updated_at"))
            detail = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{high.id}/")

        assert response.status_code == expected_status
        if expected_status != status.HTTP_200_OK:
            assert response.json()["attr"] == "ordering"
            assert detail.json()["ranking"] == self._RANKING_NOT_AVAILABLE
            return
        rows = response.json()["results"]
        assert [row["id"] for row in rows] == [str(high.id), str(low.id)]
        assert detail.json()["ranking"] == rows[0]["ranking"]
        assert rows[0]["ranking"] == {
            "status": "scored",
            "model": "report_embeddings@2026-09-01",
            "scored_at": "2026-09-20T12:00:00Z",
            "predictions": [{"outcome": "open", "probability": 0.8123, "lift": 3.2, "readable": True}],
        }
        assert "manifest" not in json.dumps(rows[0]["ranking"])

    @parameterized.expand([("web", False, 0.8123, 3.2678), ("mcp", True, 0.81, 3.3)])
    def test_ranking_values_round_for_agents_only(self, _name, via_mcp, probability, lift):
        self.user.is_staff = True
        self.user.save()
        report = self._create_report()
        self._ranking_score_artefact(report, scores={"fixed": 0.8123}, lifts={"fixed": 3.2678})

        with patch("products.signals.backend.serializers.is_mcp_request", return_value=via_mcp):
            response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["ranking"]["predictions"] == [
            {"outcome": "fix", "probability": probability, "lift": lift, "readable": False}
        ]

    @parameterized.expand(
        [
            ("min_lift", {"ranking_min_lift": "fix:2"}, ["high", "stale"]),
            ("min_lift_on_two_heads", {"ranking_min_lift": "fix:1.5,open:1.5"}, ["mid", "stale"]),
            ("min_probability", {"ranking_min_probability": "fix:0.3"}, ["high", "mid", "stale"]),
            ("repeated_head_lift_keeps_the_strictest", {"ranking_min_lift": "fix:2,fix:1"}, ["high", "stale"]),
            (
                "repeated_head_probability_keeps_the_strictest",
                {"ranking_min_probability": "fix:0.5,fix:0.2"},
                ["high", "stale"],
            ),
        ]
    )
    def test_ranking_filters_keep_scored_reports_at_or_above_every_minimum(self, _name, query, expected):
        self.user.is_staff = True
        self.user.save()
        reports = {name: self._create_report(title=name) for name in ("high", "mid", "low", "stale", "unscored")}
        self._ranking_score_artefact(
            reports["high"], scores={"fixed": 0.6, "open": 0.5}, lifts={"fixed": 3.0, "open": 1.0}
        )
        self._ranking_score_artefact(
            reports["mid"], scores={"fixed": 0.3, "open": 0.9}, lifts={"fixed": 1.5, "open": 2.0}
        )
        self._ranking_score_artefact(
            reports["low"], scores={"fixed": 0.1, "open": 0.1}, lifts={"fixed": 0.5, "open": 0.5}
        )
        self._ranking_score_artefact(
            reports["stale"], scores={"fixed": 0.9, "open": 0.9}, lifts={"fixed": 4.0, "open": 4.0}
        )
        SignalReportArtefact.objects.create(
            team=self.team,
            report=reports["stale"],
            type=SignalReportArtefact.ArtefactType.TITLE_CHANGE,
            content=json.dumps({"old_title": "Old", "new_title": "stale"}),
        )

        response = self.client.get(self._list_url(status="ready", **query))

        assert response.status_code == status.HTTP_200_OK
        assert sorted(row["title"] for row in response.json()["results"]) == sorted(expected)

    @parameterized.expand(
        [
            (
                "mcp_public_ordering_and_lift",
                True,
                "",
                {"ordering": "-ranking_fix", "ranking_min_lift": "fix:2"},
                {"surface": "mcp", "ordering_outcomes": ["fix"], "min_lift": {"fix": 2.0}, "result_count": 1},
            ),
            (
                "api_alias_and_internal_head",
                False,
                "",
                {"ordering": "-ranking_fixed,ranking_pr_merged"},
                {"surface": "api", "ordering_outcomes": ["fix", "internal"], "min_lift": {}, "result_count": 2},
            ),
            ("no_ranking_parameters", False, "", {"ordering": "-updated_at"}, None),
            ("web_inbox_load", False, "Mozilla/5.0", {"ordering": "-ranking_fix"}, None),
        ]
    )
    def test_list_captures_ranking_usage(self, _name, via_mcp, user_agent, query, expected):
        self.user.is_staff = True
        self.user.save()
        high = self._create_report(title="High")
        self._create_report(title="Low")
        self._ranking_score_artefact(high, scores={"fixed": 0.6}, lifts={"fixed": 3.0})

        with (
            patch("products.signals.backend.views.is_mcp_request", return_value=via_mcp),
            patch("products.signals.backend.views.report_user_action") as report_action,
        ):
            response = self.client.get(self._list_url(status="ready", **query), headers={"user-agent": user_agent})

        assert response.status_code == status.HTTP_200_OK
        events = [call for call in report_action.call_args_list if call.args[1] == "signals_inbox_ranking_used"]
        if expected is None:
            assert events == []
            return
        assert len(events) == 1
        properties = events[0].kwargs["properties"]
        assert {key: properties[key] for key in expected} == expected
        assert properties["endpoint"] == "list"

    def test_ranking_filter_match_shows_as_scored_despite_bad_readable_metadata(self):
        self.user.is_staff = True
        self.user.save()
        report = self._create_report()
        self._ranking_score_artefact(report, scores={"fixed": 0.6}, heads=[{"head": None, "readable": True}])

        response = self.client.get(self._list_url(status="ready", ranking_min_probability="fix:0.5"))

        assert response.status_code == status.HTTP_200_OK
        rows = response.json()["results"]
        assert [row["id"] for row in rows] == [str(report.id)]
        assert rows[0]["ranking"]["status"] == "scored"

    @parameterized.expand(
        [
            ("internal_head", True, {"ranking_min_lift": "pr_merged:2"}, "ranking_min_lift"),
            ("malformed_value", True, {"ranking_min_probability": "fix:high"}, "ranking_min_probability"),
            ("missing_value", True, {"ranking_min_lift": "fix"}, "ranking_min_lift"),
            ("model_head_name", True, {"ranking_min_lift": "fixed:2"}, "ranking_min_lift"),
            ("no_access", False, {"ranking_min_lift": "fix:2"}, "ranking_min_lift"),
        ]
    )
    def test_ranking_filters_reject_bad_input_and_users_without_access(self, _name, is_staff, query, attr):
        self.user.is_staff = is_staff
        self.user.save()
        with patch("products.signals.backend.ranking.access.feature_enabled_or_false", return_value=False):
            response = self.client.get(self._list_url(**query))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == attr

    @parameterized.expand(
        [
            (
                "with_recipe",
                {"recipe": {"heads": {"fixed": {"horizon_days": 30, "cohort": "actioned"}}}},
                30,
                "actioned",
            ),
            ("without_recipe", {}, None, None),
        ]
    )
    def test_ranking_outcomes_reads_the_served_model_of_the_latest_score(self, _name, extra_metadata, horizon, cohort):
        self.user.is_staff = True
        self.user.save()
        report = self._create_report()
        self._ranking_score_artefact(
            report,
            scores={"fixed": 0.4},
            heads=[{"head": "fixed", "readable": True, "refit_classification_threshold": 0.2}],
            extra_metadata=extra_metadata,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/ranking_outcomes/")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] == "scored"
        assert body["model"] == "report_embeddings@2026-09-01"
        assert [entry["outcome"] for entry in body["outcomes"]] == ["open", "action", "fix"]
        assert body["outcomes"][2] | {"description": None} == {
            "outcome": "fix",
            "label": "Fix",
            "description": None,
            "horizon_days": horizon,
            "cohort": cohort,
            "base_rate": 0.2,
            "readable": True,
        }
        assert body["outcomes"][0]["base_rate"] is None
        assert body["outcomes"][0]["readable"] is False

    @parameterized.expand([("no_access", False, "not_available"), ("no_score_yet", True, "unscored")])
    def test_ranking_outcomes_without_a_readable_model(self, _name, is_staff, expected_status):
        self.user.is_staff = is_staff
        self.user.save()
        with (
            patch("products.signals.backend.ranking.access.feature_enabled_or_false", return_value=False),
            patch("products.signals.backend.views.report_user_action") as report_action,
        ):
            response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/ranking_outcomes/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": expected_status, "model": None, "outcomes": []}
        report_action.assert_called_once()
        assert report_action.call_args.kwargs["properties"]["ranking_status"] == expected_status

    @parameterized.expand(
        [
            ("edit_before_the_scored_vector", datetime(2026, 9, 20, 11, 0, tzinfo=UTC), 10, False),
            ("edit_after_the_vector_before_scored_at", datetime(2026, 9, 20, 11, 0, tzinfo=UTC), 11, True),
            ("edit_after_scored_at_without_a_vector_time", None, 13, True),
            ("edit_before_scored_at_without_a_vector_time", None, 11, False),
            ("naive_vector_time_reads_as_not_stale", datetime(2026, 9, 20, 11, 0), 13, False),
        ]
    )
    def test_ranking_score_is_marked_stale_after_a_newer_edit_and_still_sorts(
        self, _name, embedding_inserted_at, edit_hour, expected_stale
    ):
        self.user.is_staff = True
        self.user.save()
        edited = self._create_report(title="Edited")
        other = self._create_report(title="Other")
        self._ranking_score_artefact(edited, scores={"open": 0.9}, embedding_inserted_at=embedding_inserted_at)
        self._ranking_score_artefact(other, scores={"open": 0.1})
        older_edit = SignalReportArtefact.objects.create(
            team=self.team,
            report=edited,
            type=SignalReportArtefact.ArtefactType.SUMMARY_CHANGE,
            content=json.dumps({"old_summary": "a", "new_summary": "b"}),
        )
        latest_edit = SignalReportArtefact.objects.create(
            team=self.team,
            report=edited,
            type=SignalReportArtefact.ArtefactType.TITLE_CHANGE,
            content=json.dumps({"old_title": "Old", "new_title": "Edited"}),
        )
        SignalReportArtefact.objects.filter(pk=older_edit.pk).update(created_at=datetime(2026, 9, 20, 9, 0, tzinfo=UTC))
        SignalReportArtefact.objects.filter(pk=latest_edit.pk).update(
            created_at=datetime(2026, 9, 20, edit_hour, 30, tzinfo=UTC)
        )
        refresh_report_ranking_cache(team_id=self.team.id, report_id=edited.id)

        list_response = self.client.get(self._list_url(status="ready", ordering="-ranking_open,status,-updated_at"))
        assert list_response.status_code == status.HTTP_200_OK
        rows = list_response.json()["results"]
        by_id = {row["id"]: row for row in rows}
        assert by_id[str(edited.id)]["ranking"]["status"] == ("stale" if expected_stale else "scored")
        assert by_id[str(other.id)]["ranking"]["status"] == "scored"
        assert [row["id"] for row in rows] == [str(edited.id), str(other.id)]

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{edited.id}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["ranking"]["status"] == ("stale" if expected_stale else "scored")

    def test_patch_response_marks_the_score_stale(self):
        self.user.is_staff = True
        self.user.save()
        report = self._create_report()
        self._ranking_score_artefact(report, embedding_inserted_at=datetime(2026, 9, 20, 11, 0, tzinfo=UTC))

        response = self.client.patch(
            f"/api/projects/{self.team.id}/signals/reports/{report.id}/", data={"title": "New title"}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["ranking"]["status"] == "stale"

    @parameterized.expand([("staff", True, ["ranking_score"]), ("non_staff", False, [])])
    def test_artefact_routes_show_ranking_scores_to_staff_only(self, _name, is_staff, expected_types):
        self.user.is_staff = is_staff
        self.user.save()
        report = self._create_report()
        full_heads = [
            {"head": "open", "readable": True, "refit_classification_threshold": 0.25, "holdout": {"auc": 0.7}},
            {"head": "merged", "readable": False},
        ]
        artefact = self._ranking_score_artefact(report, heads=full_heads)
        SignalReportArtefact.objects.create(
            team=self.team, report=report, type=SignalReportArtefact.ArtefactType.NOTE, content=json.dumps({})
        )
        url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/artefacts/"

        response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        rows = response.json()["results"]
        assert [row["type"] for row in rows] == ["note", *expected_types]

        detail = self.client.get(f"{url}{artefact.id}/")
        assert detail.status_code == (status.HTTP_200_OK if is_staff else status.HTTP_404_NOT_FOUND)
        if is_staff:
            served_key = "report_embeddings@2026-09-01"
            listed = rows[1]["content"]["results"][served_key]
            assert listed["scores"] == {"open": 0.5, "merged": 0.2}
            assert listed["metadata"] == {
                "heads": [
                    {"head": "open", "readable": True, "refit_classification_threshold": 0.25},
                    {"head": "merged", "readable": False},
                ]
            }
            assert detail.json()["content"]["results"][served_key]["metadata"] == {"heads": full_heads}

    def test_filter_by_channel_id_narrows_to_that_space(self):
        channel = Channel.objects.create(team=self.team, name="Reports")
        in_space = self._create_report(title="In space")
        self._assign_channel(in_space, channel)
        self._create_report(title="Unassigned")

        response = self.client.get(self._list_url(channel_id=str(channel.id)))
        assert response.status_code == status.HTTP_200_OK
        ids = {row["id"] for row in response.json()["results"]}
        assert ids == {str(in_space.id)}

    def test_latest_channel_assignment_wins(self):
        first_channel = Channel.objects.create(team=self.team, name="First")
        second_channel = Channel.objects.create(team=self.team, name="Second")
        report = self._create_report()
        self._assign_channel(report, first_channel)
        self._assign_channel(report, second_channel)

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["channel_id"] == str(second_channel.id)

        first_response = self.client.get(self._list_url(channel_id=str(first_channel.id)))
        assert first_response.status_code == status.HTTP_200_OK
        assert all(row["id"] != str(report.id) for row in first_response.json()["results"])

    def test_soft_deleted_channel_is_returned_as_unassigned(self):
        channel = Channel.objects.create(team=self.team, name="Reports")
        report = self._create_report()
        self._assign_channel(report, channel)
        channel.deleted = True
        channel.save(update_fields=["deleted"])

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["channel_id"] is None

        list_response = self.client.get(self._list_url())
        row = next(r for r in list_response.json()["results"] if r["id"] == str(report.id))
        assert row["channel_id"] is None

    def test_filter_by_channel_id_rejects_non_uuid(self):
        response = self.client.get(self._list_url(channel_id="not-a-uuid"))
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    # --- priority filter ---

    @parameterized.expand(
        [
            ("single", "P1", {"P1"}),
            ("multiple", "P0,P2", {"P0", "P2"}),
            ("case_insensitive", "p1", {"P1"}),
        ]
    )
    def test_filter_by_priority(self, _name, query_value, expected_priorities):
        reports_by_priority = {
            "P0": self._create_report(title="P0 report"),
            "P1": self._create_report(title="P1 report"),
            "P2": self._create_report(title="P2 report"),
        }
        for priority, report in reports_by_priority.items():
            self._priority_artefact(report, priority=priority)

        response = self.client.get(self._list_url(priority=query_value))
        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert ids == {str(reports_by_priority[p].id) for p in expected_priorities}

    def test_filter_excludes_reports_without_priority(self):
        self._create_report(title="No priority")
        r_p1 = self._create_report(title="P1 report")
        self._priority_artefact(r_p1, priority="P1")

        response = self.client.get(self._list_url(priority="P1"))
        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert ids == {str(r_p1.id)}

    @parameterized.expand(
        [
            ("out_of_range", "P9"),
            ("garbage", "not-a-priority"),
            ("mixed_valid_and_invalid", "P0,P9"),
        ]
    )
    def test_filter_priority_invalid_value_returns_400(self, _name, raw):
        response = self.client.get(self._list_url(priority=raw))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["attr"] == "priority"
        assert body["code"] == "invalid_input"

    def test_filter_priority_combines_with_ordering(self):
        r_p2 = self._create_report(title="P2 report")
        r_p0 = self._create_report(title="P0 report")
        r_p1 = self._create_report(title="P1 report")
        self._priority_artefact(r_p2, priority="P2")
        self._priority_artefact(r_p0, priority="P0")
        self._priority_artefact(r_p1, priority="P1")

        response = self.client.get(self._list_url(priority="P0,P2", ordering="priority"))
        assert response.status_code == status.HTTP_200_OK
        ids = [r["id"] for r in response.json()["results"]]
        assert ids == [str(r_p0.id), str(r_p2.id)]

    # --- status filter ---

    @parameterized.expand([("resolved", "status"), ("closed", "status"), ("closed", "view")])
    def test_filter_by_completed_status(self, report_status: str, parameter: str) -> None:
        resolved = self._create_report(title="Completed attempt", status=report_status)
        self._create_report(title="Ready", status=SignalReport.Status.READY)
        self._create_report(title="Other outcome", status="closed" if report_status == "resolved" else "resolved")

        response = self.client.get(self._list_url(**{parameter: report_status}))
        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert ids == {str(resolved.id)}

        for unclaimed in ("true", "false"):
            response = self.client.get(self._list_url(unclaimed=unclaimed))
            assert response.status_code == status.HTTP_200_OK
            ids = {row["id"] for row in response.json()["results"]}
            assert (str(resolved.id) in ids) is (unclaimed == "false")

    @parameterized.expand(
        [("disabled", False), ("enabled", True), ("unavailable", RuntimeError("flag service unavailable"))]
    )
    def test_monitoring_read_fallback_matches_resolved_filters_and_counts(
        self, _name: str, flag_result: bool | Exception
    ) -> None:
        monitoring = self._create_report(status=SignalReport.Status.MONITORING, total_weight=99)
        resolved = self._create_report(status=SignalReport.Status.RESOLVED, total_weight=1)
        ready = self._create_report(status=SignalReport.Status.READY, total_weight=0)
        enabled = flag_result is True
        expected_resolved = {str(resolved.id)} if enabled else {str(monitoring.id), str(resolved.id)}
        with patch(
            "products.signals.backend.report_content_gates.feature_enabled_or_false",
            return_value=flag_result if isinstance(flag_result, bool) else False,
            side_effect=flag_result if isinstance(flag_result, Exception) else None,
        ):
            expected_monitoring = {str(monitoring.id)} if enabled else set()
            for query in [{"status": "monitoring"}, {"view": "monitoring"}, {"view": "monitoring_recent"}]:
                filtered = self.client.get(self._list_url(**query))
                assert filtered.status_code == status.HTTP_200_OK
                assert {row["id"] for row in filtered.json()["results"]} == expected_monitoring
                filtered_count = self.client.get(self._list_url(**query, count_only="true"))
                assert filtered_count.status_code == status.HTTP_200_OK
                assert filtered_count.json()["count"] == len(expected_monitoring)

            for query in [{"status": "resolved"}, {"view": "resolved"}]:
                response = self.client.get(self._list_url(**query))
                assert response.status_code == status.HTTP_200_OK
                rows = response.json()["results"]
                assert {row["id"] for row in rows} == expected_resolved
                assert all(row["status"] == "resolved" and row["work_state"] == "done" for row in rows)
                count = self.client.get(self._list_url(**query, count_only="true"))
                assert count.status_code == status.HTTP_200_OK
                assert count.json()["count"] == len(expected_resolved)

            unclaimed = self.client.get(self._list_url(unclaimed="true"))
            assert unclaimed.status_code == status.HTTP_200_OK
            assert [row["id"] for row in unclaimed.json()["results"]] == [str(ready.id)]

            ordered = self.client.get(self._list_url(ordering="status,-total_weight"))
            assert ordered.status_code == status.HTTP_200_OK
            expected_order = [str(ready.id), str(monitoring.id), str(resolved.id)]
            assert [row["id"] for row in ordered.json()["results"]] == expected_order

            detail = self.client.get(f"{self._list_url()}{monitoring.id}/")
            assert detail.status_code == status.HTTP_200_OK
            if not enabled:
                assert detail.json()["status"] == "resolved"
                assert detail.json()["work_state"] == "done"
                assert "monitoring_started_at" not in detail.json()
            evidence = self.client.get(f"{self._list_url()}{monitoring.id}/signals/")
            assert evidence.status_code == status.HTTP_200_OK
            if not enabled:
                assert evidence.json()["report"]["status"] == "resolved"
                assert evidence.json()["report"]["work_state"] == "done"

        monitoring.refresh_from_db()
        assert monitoring.status == SignalReport.Status.MONITORING

    @parameterized.expand(
        [
            ("enabled", True, True, "not_on_track"),
            ("disabled", False, True, None),
            ("unreadable_check", True, False, "readings_hidden"),
        ]
    )
    def test_list_rows_summarize_monitoring_only_when_enabled(
        self, _name: str, enabled: bool, readable: bool, state: str | None
    ) -> None:
        started_at = timezone.now() - timedelta(days=1)
        report = self._create_report(status=SignalReport.Status.MONITORING, monitoring_started_at=started_at)
        # A check without its query fails the read policy closed, like a viewer without access to its data.
        query = trends_metric_query(series=[{"kind": "EventsNode", "event": "$exception", "math": "total"}])
        check = SignalReportCheck.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            report=report,
            title="Errors stay low",
            kind=SignalReportCheck.Kind.METRIC_THRESHOLD,
            config={
                "metric_id": "errors",
                **({"query": query} if readable else {}),
                "comparison": {"operator": "lte", "value": 70},
                "monitoring": {"reference_period_minutes": 10080, "threshold_scaling": "linear"},
            },
            soak_minutes=7 * 1440,
            status=SignalReportCheck.Status.ACTIVE,
            next_run_at=timezone.now() + timedelta(hours=6),
            expires_at=timezone.now() + timedelta(days=30),
            measurement_start_at=started_at,
        )
        SignalReportMonitoringAttempt.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            report=report,
            monitoring_started_at=started_at,
            check_versions={str(check.id): check_definition_version(check)},
        )
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.CHECK_OBSERVATION,
            content=CheckObservation(
                explanation="",
                check_id=str(check.id),
                title=check.title,
                monitoring_started_at=started_at,
                measured_at=started_at + timedelta(hours=12),
                comparison=CheckComparison(operator="lte", value=5),
                observed_value=8,
                matches=False,
            ).model_dump_json(),
        )

        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=enabled):
            response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        [row] = [row for row in response.json()["results"] if row["id"] == str(report.id)]
        summary = row["monitoring_summary"]
        if state is None:
            assert summary is None
            return
        assert summary["state"] == state
        assert summary["ends_at"] == (started_at + timedelta(days=7)).isoformat().replace("+00:00", "Z")
        assert summary["lead_check"]["check_id"] == str(check.id)
        assert [reading["matches"] for reading in summary["lead_check"]["readings"]] == [False if readable else None]

    def test_monitoring_recent_lists_reports_that_left_monitoring_with_how_it_ended(self) -> None:
        now = timezone.now()
        started_at = now - timedelta(days=5)
        passed_reason = AGGREGATION_REASONS[MonitoringAggregation.PASSED]

        def ended(
            report_status: str,
            *,
            title: str,
            aggregation: str | None,
            reason: str | None = None,
            assessed: bool = False,
            days_ago: int = 1,
        ) -> tuple[SignalReport, SignalReportMonitoringAttempt]:
            report = self._create_report(
                status=report_status,
                title=title,
                monitoring_started_at=started_at,
                monitoring_ended_at=now - timedelta(days=days_ago),
            )
            attempt = SignalReportMonitoringAttempt.objects.for_team(self.team.id).create(
                team_id=self.team.id,
                report=report,
                monitoring_started_at=started_at,
                check_versions={},
                aggregation_state=aggregation,
                aggregation_reason=reason,
                assessment_requested_at=now if assessed else None,
            )
            return report, attempt

        def research_grouped_into(attempt_id: str, report: SignalReport) -> None:
            SignalEmissionRecord.objects.create(
                team_id=self.team.id,
                source_product=SignalSourceProduct.SIGNALS_CHECK,
                source_type=SignalSourceType.MONITORING_UNRESOLVED,
                source_id=attempt_id,
                emitted_at=now,
                report_id=str(report.id),
            )

        monitoring = self._create_report(status=SignalReport.Status.MONITORING, monitoring_started_at=started_at)
        passed, passed_attempt = ended(
            SignalReport.Status.RESOLVED,
            title="Checks passed",
            aggregation=MonitoringAggregation.PASSED,
            reason=passed_reason,
        )
        check = SignalReportCheck.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            report=passed,
            title="An agent confirms the fix",
            kind=SignalReportCheck.Kind.AGENT,
            config={"instructions": "Look again."},
            soak_minutes=3 * 1440,
            status=SignalReportCheck.Status.PASSED,
            next_run_at=started_at + timedelta(days=3),
            expires_at=now + timedelta(days=30),
        )
        passed_attempt.check_versions = {str(check.id): check_definition_version(check)}
        passed_attempt.save(update_fields=["check_versions"])
        assessed, _ = ended(
            SignalReport.Status.RESOLVED,
            title="Assessed",
            aggregation=MonitoringAggregation.PASSED,
            reason="Error volume dropped to zero after the deploy.",
            assessed=True,
        )
        passed_after_cancel, _ = ended(
            SignalReport.Status.RESOLVED,
            title="Passed once the inconclusive check was cancelled",
            aggregation=MonitoringAggregation.PASSED,
            reason=passed_reason,
            assessed=True,
        )
        unverified, _ = ended(
            SignalReport.Status.RESOLVED,
            title="Every check cancelled",
            aggregation=MonitoringAggregation.PASSED,
            reason=ALL_CHECKS_CANCELLED_REASON,
        )
        manual, _ = ended(
            SignalReport.Status.RESOLVED, title="Resolved by hand", aggregation=MonitoringAggregation.WAITING
        )
        closed, closed_attempt = ended(
            SignalReport.Status.CLOSED, title="Not shown to work", aggregation=MonitoringAggregation.FAILED
        )
        follow_up = self._create_report(title="Still failing after the fix")
        research_grouped_into(str(closed_attempt.id), follow_up)
        closed_into_suppressed, suppressed_attempt = ended(
            SignalReport.Status.CLOSED, title="Follow-up was dismissed", aggregation=MonitoringAggregation.FAILED
        )
        research_grouped_into(
            str(suppressed_attempt.id),
            self._create_report(status=SignalReport.Status.SUPPRESSED, title="Dismissed follow-up"),
        )
        research_grouped_into(str(uuid.uuid4()), self._create_report(title="Earlier period's follow-up"))
        ended(
            SignalReport.Status.RESOLVED, title="Ended weeks ago", aggregation=MonitoringAggregation.PASSED, days_ago=15
        )
        self._create_report(status=SignalReport.Status.RESOLVED, title="Never monitored")

        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=True):
            response = self.client.get(self._list_url(view="monitoring_recent"))

        assert response.status_code == status.HTTP_200_OK
        rows = {row["id"]: row for row in response.json()["results"]}
        expected_kinds = {
            monitoring.id: None,
            passed.id: "resolved",
            assessed.id: "resolved_by_assessment",
            passed_after_cancel.id: "resolved",
            unverified.id: "resolved_unverified",
            manual.id: "resolved_manually",
            closed.id: "closed",
            closed_into_suppressed.id: "closed",
        }
        assert set(rows) == {str(report_id) for report_id in expected_kinds}
        outcomes = {report_id: rows[str(report_id)]["monitoring_outcome"] for report_id in expected_kinds}
        assert {report_id: outcome and outcome["kind"] for report_id, outcome in outcomes.items()} == expected_kinds
        assert outcomes[closed.id]["follow_up"] == {
            "report_id": str(follow_up.id),
            "title": "Still failing after the fix",
            "status": "ready",
        }
        assert outcomes[passed.id]["follow_up"] is None
        assert outcomes[closed_into_suppressed.id]["follow_up"] is None
        assert [(c["check_id"], c["state"]) for c in rows[str(passed.id)]["monitoring_summary"]["checks"]] == [
            (str(check.id), "passed")
        ]

    def test_monitoring_reads_do_not_evaluate_missing_flags_remotely(self) -> None:
        report = self._create_report(status=SignalReport.Status.MONITORING)
        sdk = posthoganalytics.Client("phc_test_monitoring", send=False, enable_local_evaluation=False)
        sdk.feature_flags = []
        self.addCleanup(sdk.shutdown)
        with (
            patch.multiple(posthoganalytics, default_client=sdk, disabled=False),
            patch("posthoganalytics.client.flags", return_value={"featureFlags": {}}) as remote_flags,
        ):
            response = self.client.get(self._list_url(status="resolved"))
            assert response.status_code == status.HTTP_200_OK
            assert [row["id"] for row in response.json()["results"]] == [str(report.id)]
            count = self.client.get(self._list_url(status="resolved", count_only="true"))
            assert count.status_code == status.HTTP_200_OK
            assert count.json()["count"] == 1
            detail = self.client.get(f"{self._list_url()}{report.id}/")
            assert detail.status_code == status.HTTP_200_OK
            assert detail.json()["status"] == "resolved"
            evidence = self.client.get(f"{self._list_url()}{report.id}/signals/")
            assert evidence.status_code == status.HTTP_200_OK
            assert evidence.json()["report"]["status"] == "resolved"

        remote_flags.assert_not_called()

    def test_monitoring_read_fallback_takes_effect_when_the_flag_is_disabled(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        other_monitoring = self._create_report(team=other_team, status=SignalReport.Status.MONITORING)
        monitoring = self._create_report(status=SignalReport.Status.MONITORING)
        with patch(
            "products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=True
        ) as evaluate:
            enabled = self.client.get(self._list_url(status="resolved"))
            assert enabled.status_code == status.HTTP_200_OK
            assert enabled.json()["results"] == []
            evaluate.return_value = False
            disabled = self.client.get(self._list_url(status="resolved"))

        assert disabled.status_code == status.HTTP_200_OK
        assert [row["id"] for row in disabled.json()["results"]] == [str(monitoring.id)]
        assert str(other_monitoring.id) not in [row["id"] for row in disabled.json()["results"]]

    def test_monitoring_read_fallback_is_scoped_to_each_organization(self) -> None:
        other_organization = Organization.objects.create(name="Monitoring test organization")
        other_organization.members.add(self.user)
        other_team = Team.objects.create(organization=other_organization)
        monitoring = self._create_report(status=SignalReport.Status.MONITORING)
        other_monitoring = self._create_report(team=other_team, status=SignalReport.Status.MONITORING)

        def evaluate(flag: str, distinct_id: str, **kwargs: object) -> bool:
            return distinct_id == str(other_organization.id)

        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", side_effect=evaluate):
            entered = self.client.post(
                f"/api/projects/{other_team.id}/signals/reports/{other_monitoring.id}/state/",
                {"state": "monitoring"},
            )
            assert entered.status_code == status.HTTP_200_OK, entered.json()
            rejected = self.client.post(
                f"/api/projects/{self.team.id}/signals/reports/{monitoring.id}/state/",
                {"state": "monitoring"},
            )
            assert rejected.status_code == status.HTTP_409_CONFLICT
            disabled = self.client.get(self._list_url(status="resolved"))
            enabled = self.client.get(f"/api/projects/{other_team.id}/signals/reports/?status=resolved")
            enabled_detail = self.client.get(f"/api/projects/{other_team.id}/signals/reports/{other_monitoring.id}/")

        assert disabled.status_code == enabled.status_code == status.HTTP_200_OK
        assert [row["id"] for row in disabled.json()["results"]] == [str(monitoring.id)]
        assert enabled.json()["results"] == []
        assert enabled_detail.json()["status"] == "monitoring"

    @parameterized.expand(
        [
            ("monitoring_and_invalid", "monitoring,bogus_status"),
            ("garbage", "bogus_status"),
            ("mixed_valid_and_invalid", "ready,bogus_status"),
            ("deleted_not_filterable", "deleted"),
        ]
    )
    def test_filter_status_invalid_value_returns_400(self, _name, raw):
        response = self.client.get(self._list_url(status=raw))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["attr"] == "status"
        assert body["code"] == "invalid_input"

    # --- ordering ---

    def test_ready_before_candidate_even_if_candidate_has_higher_weight(self):
        """With `status` first, stage rank dominates; then `-total_weight`."""
        low_ready = self._create_report(
            title="Ready",
            summary="s",
            signal_count=1,
            total_weight=1.0,
        )
        high_candidate = self._create_report(
            status=SignalReport.Status.CANDIDATE,
            title="Candidate",
            summary="s",
            signal_count=1,
            total_weight=99.0,
        )
        response = self.client.get(
            self._list_url(
                status="ready,candidate",
                ordering="status,-total_weight",
            )
        )
        assert response.status_code == status.HTTP_200_OK
        ids = [r["id"] for r in response.json()["results"]]
        assert ids.index(str(low_ready.id)) < ids.index(str(high_candidate.id))

    def test_secondary_total_weight_within_same_status(self):
        light = self._create_report(
            title="A",
            summary="s",
            signal_count=1,
            total_weight=1.0,
        )
        heavy = self._create_report(
            title="B",
            summary="s",
            signal_count=1,
            total_weight=10.0,
        )
        response = self.client.get(
            self._list_url(
                status="ready",
                ordering="status,-total_weight",
            )
        )
        assert response.status_code == status.HTTP_200_OK
        ids = [r["id"] for r in response.json()["results"]]
        assert ids.index(str(heavy.id)) < ids.index(str(light.id))

    @parameterized.expand([("artefacts", False), ("cache", True)])
    def test_ordering_by_priority_sorts_p0_first(self, _name: str, cached: bool) -> None:
        self.sort_cache_flag.return_value = cached
        r_p3 = self._create_report(title="P3 report", summary="s", signal_count=1, total_weight=1.0)
        r_p1 = self._create_report(title="P1 report", summary="s", signal_count=1, total_weight=1.0)
        r_p0 = self._create_report(title="P0 report", summary="s", signal_count=1, total_weight=1.0)
        r_p2 = self._create_report(title="P2 report", summary="s", signal_count=1, total_weight=1.0)
        r_none = self._create_report(title="No priority", summary="s", signal_count=1, total_weight=1.0)
        r_p4 = self._create_report(title="P4 report", summary="s", signal_count=1, total_weight=1.0)
        self._priority_artefact(r_p3, priority="P3")
        self._priority_artefact(r_p1, priority="P1")
        self._priority_artefact(r_p0, priority="P0")
        self._priority_artefact(r_p2, priority="P2")
        self._priority_artefact(r_p4, priority="P4")

        SignalReportArtefact.objects.create(
            team=self.team,
            report=r_p0,
            type=SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT,
            content="legacy plain text",
        )
        if not cached:
            SignalReport.objects.filter(team=self.team).update(priority_sort_rank=5)

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self._list_url(status="ready", ordering="priority"))
        assert response.status_code == status.HTTP_200_OK
        list_sql = [
            query["sql"]
            for query in ctx.captured_queries
            if query["sql"].startswith('SELECT "signals_signalreport"."id" AS "pk"')
        ]
        assert len(list_sql) == 1
        assert ("priority_judgment" not in list_sql[0]) is cached
        assert ('"signals_signalreport"."priority_sort_rank"' in list_sql[0]) is cached
        ids = [r["id"] for r in response.json()["results"]]
        assert ids.index(str(r_p0.id)) < ids.index(str(r_p1.id))
        assert ids.index(str(r_p1.id)) < ids.index(str(r_p2.id))
        assert ids.index(str(r_p2.id)) < ids.index(str(r_p3.id))
        assert ids.index(str(r_p3.id)) < ids.index(str(r_p4.id))
        assert ids.index(str(r_p4.id)) < ids.index(str(r_none.id))

    @parameterized.expand([("artefacts", False), ("cache", True)])
    def test_priority_filter_uses_the_latest_object_judgment(self, _name: str, cached: bool) -> None:
        self.sort_cache_flag.return_value = cached
        report = self._create_report(title="Priority report")
        self._priority_artefact(report, priority="P1")
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT,
            content="legacy plain text",
        )
        if not cached:
            SignalReport.objects.filter(team=self.team).update(priority_sort_rank=5)
        response = self.client.get(self._list_url(priority="P1"))
        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [str(report.id)]

    def test_ordering_skips_unknown_clause_keeps_valid_ones(self):
        """An unrecognized clause (e.g. a stale persisted field) is skipped, not fatal:
        the valid clauses still apply instead of silently reverting to the default order."""
        r_p1 = self._create_report(title="P1 report", summary="s", signal_count=1, total_weight=1.0)
        r_p3 = self._create_report(title="P3 report", summary="s", signal_count=1, total_weight=1.0)
        self._priority_artefact(r_p1, priority="P1")
        self._priority_artefact(r_p3, priority="P3")

        response = self.client.get(self._list_url(status="ready", ordering="bogus_field,priority"))
        assert response.status_code == status.HTTP_200_OK
        ids = [r["id"] for r in response.json()["results"]]
        assert ids.index(str(r_p1.id)) < ids.index(str(r_p3.id))

    def test_ordering_by_total_weight_only_crosses_status_rank(self):
        """Without `status`, `ordering=-total_weight` is a global sort by weight."""
        low_ready = self._create_report(
            title="Ready",
            summary="s",
            signal_count=1,
            total_weight=1.0,
        )
        high_candidate = self._create_report(
            status=SignalReport.Status.CANDIDATE,
            title="Candidate",
            summary="s",
            signal_count=1,
            total_weight=99.0,
        )
        response = self.client.get(
            self._list_url(
                status="ready,candidate",
                ordering="-total_weight",
            )
        )
        assert response.status_code == status.HTTP_200_OK
        ids = [r["id"] for r in response.json()["results"]]
        assert ids.index(str(high_candidate.id)) < ids.index(str(low_ready.id))

    @parameterized.expand(
        [
            (f"{field}_{direction}", f"{prefix}{field}", head)
            for field, head in SignalReportViewSet._RANKING_ORDERING_HEADS.items()
            for direction, prefix in (("descending", "-"), ("ascending", ""))
        ]
    )
    def test_ranking_ordering_sorts_by_the_served_head_with_unscored_last(self, _name, ordering, head):
        self.user.is_staff = True
        self.user.save()
        other_head = "action" if head == "open" else "open"
        low = self._create_report(title="Low")
        high = self._create_report(title="High")
        unscored = self._create_report(title="Unscored")
        no_head = self._create_report(title="No head")
        self._ranking_score_artefact(low, scores={head: 0.1, other_head: 0.9})
        self._ranking_score_artefact(high, scores={head: 0.7, other_head: 0.1})
        self._ranking_score_artefact(no_head, scores={other_head: 0.5})
        stale = self._ranking_score_artefact(low, scores={head: 0.99})
        SignalReportArtefact.objects.filter(pk=stale.pk).update(created_at=timezone.now() - timedelta(days=1))
        refresh_report_ranking_cache(team_id=self.team.id, report_id=low.id)
        impossible_time = self._create_report(title="Impossible time")
        impossible_score = self._ranking_score_artefact(impossible_time, scores={head: 0.4})
        SignalReportArtefact.objects.filter(pk=impossible_score.pk).update(
            content=impossible_score.content.replace("2026-09-20T12:00:00Z", "2026-02-31T12:00:00Z")
        )
        SignalReportArtefact.objects.create(
            team=self.team,
            report=impossible_time,
            type=SignalReportArtefact.ArtefactType.TITLE_CHANGE,
            content=json.dumps({"old_title": "Old", "new_title": "Impossible time"}),
        )
        bad_latest = self._create_report(title="Bad latest")
        older_valid = self._ranking_score_artefact(bad_latest, scores={head: 0.99})
        SignalReportArtefact.objects.filter(pk=older_valid.pk).update(created_at=timezone.now() - timedelta(days=1))
        self._ranking_score_artefact(bad_latest, content="not json")

        response = self.client.get(self._list_url(status="ready", ordering=f"{ordering},status,-updated_at"))
        assert response.status_code == status.HTTP_200_OK
        ids = [r["id"] for r in response.json()["results"]]
        scored = [str(high.id), str(impossible_time.id), str(low.id)]
        assert ids[:3] == (scored if ordering.startswith("-") else scored[::-1])
        assert set(ids[3:]) == {str(unscored.id), str(no_head.id), str(bad_latest.id)}

    def test_recommended_sort_without_a_personal_ranking_uses_priority_order(self):
        p2 = self._create_report(title="P2")
        p0 = self._create_report(title="P0")
        no_priority = self._create_report(title="No priority")
        self._priority_artefact(p2, priority="P2")
        self._priority_artefact(p0, priority="P0")
        self._ranking_score_artefact(p2, scores={"fixed": 0.9})

        response = self.client.get(self._list_url(status="ready", sort="recommended"))

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert (body["ranker"], body["ranking_pill"], body["ranking_id"]) == ("priority", False, None)
        assert [(r["id"], r["inbox_merge_key"]) for r in body["results"]] == [
            (str(p0.id), 0),
            (str(p2.id), 2),
            (str(no_priority.id), 5),
        ]
        self._assert_personal_ranking_sorts_like_the_list(body)

    @parameterized.expand(
        [
            ("ordering", {"ordering": "-ranking_open,status"}, "ordering"),
            ("created_after", {"created_after": "last week"}, "created_after"),
            ("created_before", {"created_before": "3 days ago"}, "created_before"),
        ]
    )
    def test_list_rejects_invalid_params_with_400(self, _name, query, attr):
        self.user.is_staff = False
        self.user.save()
        response = self.client.get(self._list_url(**query))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == attr

    @parameterized.expand([("created_after", "recent"), ("created_before", "old")])
    def test_created_at_filters_split_reports_at_cutoff(self, param, expected):
        reports = {"recent": self._create_report(title="Recent"), "old": self._create_report(title="Old")}
        SignalReport.objects.filter(pk=reports["old"].pk).update(created_at=timezone.now() - timedelta(days=5))
        cutoff = (timezone.now() - timedelta(days=3)).isoformat()

        response = self.client.get(self._list_url(**{param: cutoff}, sort="newest"))
        assert response.status_code == status.HTTP_200_OK
        assert [r["id"] for r in response.json()["results"]] == [str(reports[expected].id)]

    @parameterized.expand(
        [
            ("immediately_actionable_before_not_actionable", "immediately_actionable", "not_actionable"),
            ("requires_human_input_before_not_actionable", "requires_human_input", "not_actionable"),
            ("no_judgment_before_not_actionable", None, "not_actionable"),
        ]
    )
    def test_status_ordering_splits_ready_by_actionability(
        self, _name, left_actionability: str | None, right_actionability: str
    ):
        """`ordering=status` maps to pipeline_status_rank: actionable ready before not_actionable."""
        r_left = self._create_report(title="L", summary="s", signal_count=1, total_weight=1.0)
        r_right = self._create_report(title="R", summary="s", signal_count=1, total_weight=1.0)
        self._maybe_actionability_artefact(r_left, left_actionability)
        self._actionability_artefact(r_right, actionability=right_actionability)

        response = self.client.get(self._list_url(status="ready", ordering="status"))
        assert response.status_code == status.HTTP_200_OK
        ids = [r["id"] for r in response.json()["results"]]
        assert ids.index(str(r_left.id)) < ids.index(str(r_right.id))

    @parameterized.expand(
        [
            ("ready_not_actionable", SignalReport.Status.READY, "ready", "not_actionable", False),
            (
                "ready_immediately_actionable",
                SignalReport.Status.READY,
                "ready",
                "immediately_actionable",
                True,
            ),
            (
                "ready_requires_human_input",
                SignalReport.Status.READY,
                "ready",
                "requires_human_input",
                True,
            ),
            (
                "failed_immediately_actionable",
                SignalReport.Status.FAILED,
                "failed",
                "immediately_actionable",
                False,
            ),
        ]
    )
    def test_is_suggested_reviewer_matches_actionability(
        self,
        name: str,
        report_status: str,
        status_filter: str,
        actionability: str,
        expected_suggested: bool,
    ):
        UserSocialAuth.objects.create(
            user=self.user,
            provider="github",
            uid=f"github-test-suggested-{name}",
            extra_data={"login": "suggestedgh"},
        )
        report = self._create_report(status=report_status)
        self._actionability_artefact(report, actionability=actionability)
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
            content=json.dumps([{"github_login": "suggestedgh"}]),
        )

        response = self.client.get(self._list_url(status=status_filter))
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["is_suggested_reviewer"] is expected_suggested

    def test_is_suggested_reviewer_true_when_no_actionability_judgment(self):
        UserSocialAuth.objects.create(
            user=self.user,
            provider="github",
            uid="github-test-suggested-no-judgment",
            extra_data={"login": "suggestedgh"},
        )
        report = self._create_report()
        # No actionability artefact — latest_actionability_value is NULL
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
            content=json.dumps([{"github_login": "suggestedgh"}]),
        )

        response = self.client.get(self._list_url(status="ready"))
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["is_suggested_reviewer"] is True
        assert row["suggested_reviewer_count"] == 1

    @parameterized.expand(
        [
            ("priority", "priority", True, True, "US"),
            ("recommended", "recommended", True, True, "US"),
            ("ai_off", "recommended", False, True, "US"),
            ("autostart_off", "recommended", True, False, "US"),
            ("ai_and_autostart_off", "recommended", False, False, "US"),
            ("eu", "recommended", True, True, "EU"),
        ]
    )
    def test_for_you_view_lists_only_the_open_actionable_reports_for_the_user(
        self, _name: str, sort: str, ai: bool, autostart: bool, region: str
    ) -> None:
        self.organization.is_ai_data_processing_approved = ai
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        SignalTeamConfig.objects.update_or_create(team=self.team, defaults={"autostart_enabled": autostart})
        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])

        def report_naming_me(title: str, priority: str, **fields) -> SignalReport:
            report = self._create_report(title=title, **fields)
            SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
                content=json.dumps([{"user_uuid": str(self.user.uuid)}]),
            )
            self._priority_artefact(report, priority=priority)
            return report

        waiting = report_naming_me("Waits for my input", "P2", status=SignalReport.Status.PENDING_INPUT)
        reviewing = report_naming_me("Names me as reviewer", "P1")
        report_naming_me("Not actionable", "P0", latest_actionability="not_actionable")
        report_naming_me("Already addressed", "P0", latest_already_addressed=True)
        report_naming_me("Resolved", "P0", status=SignalReport.Status.RESOLVED)
        old = report_naming_me("Old report", "P0")
        SignalReport.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=8))
        unowned = self._create_report(title="Nobody owns it", latest_actionability="immediately_actionable")
        self._priority_artefact(unowned, priority="P0")

        params = {"view": "for_you", "sort": sort, "created_after": (timezone.now() - timedelta(days=7)).isoformat()}
        with (
            self.settings(CLOUD_DEPLOYMENT=region),
            patch("products.signals.backend.ranking.access.feature_enabled_or_false", return_value=False),
        ):
            response = self.client.get(self._list_url(**params, limit=1))

            assert response.status_code == status.HTTP_200_OK
            body = response.json()
            assert [row["id"] for row in body["results"]] == [str(reviewing.id)]
            assert body["count"] == 2
            assert body["next"] is not None
            next_page = self.client.get(body["next"]).json()
            assert [row["id"] for row in next_page["results"]] == [str(waiting.id)]

            without_shown = self.client.get(self._list_url(**params, exclude=str(reviewing.id), offset=0)).json()
            assert [row["id"] for row in without_shown["results"]] == [str(waiting.id)]
            assert without_shown["count"] == 1

    def test_is_suggested_reviewer_uses_latest_reviewers_row(self):
        # suggested_reviewers is append-only: an older row listing the user must not keep them
        # flagged after a newer row drops them (latest-wins).
        UserSocialAuth.objects.create(
            user=self.user,
            provider="github",
            uid="github-test-latest-wins",
            extra_data={"login": "suggestedgh"},
        )
        report = self._create_report()
        self._actionability_artefact(report, actionability="immediately_actionable")
        old = SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
            content=json.dumps([{"github_login": "suggestedgh"}]),
        )
        SignalReportArtefact.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(hours=1))
        # Newer row no longer includes the user — the live reviewer set.
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
            content=json.dumps([{"github_login": "someoneelse"}]),
        )

        response = self.client.get(self._list_url(status="ready"))
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["is_suggested_reviewer"] is False

    def test_is_suggested_reviewer_is_the_same_in_the_list_and_the_detail(self):
        # The list resolves the reviewer set once for the team; the detail resolves it for the one
        # report it renders. A report must not read as "needs your review" in only one of them.
        UserSocialAuth.objects.create(
            user=self.user,
            provider="github",
            uid="github-test-suggested-list-detail",
            extra_data={"login": "suggestedgh"},
        )
        mine = self._create_report()
        self._actionability_artefact(mine, actionability="immediately_actionable")
        someone_elses = self._create_report()
        self._actionability_artefact(someone_elses, actionability="immediately_actionable")
        for report, login in ((mine, "suggestedgh"), (someone_elses, "someoneelse")):
            SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
                content=json.dumps([{"github_login": login}]),
            )

        list_response = self.client.get(self._list_url(status="ready"))
        assert list_response.status_code == status.HTTP_200_OK
        rows = {r["id"]: r["is_suggested_reviewer"] for r in list_response.json()["results"]}
        assert rows[str(mine.id)] is True
        assert rows[str(someone_elses.id)] is False

        for report, expected in ((mine, True), (someone_elses, False)):
            detail = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
            assert detail.status_code == status.HTTP_200_OK
            assert detail.json()["is_suggested_reviewer"] is expected

    # --- implementation_pr_url ---

    def _create_implementation_task_with_run(
        self,
        report: SignalReport,
        *,
        pr_url: str | None = None,
        output: dict | None = None,
        relationship: str = TASK_RUN_TYPE_IMPLEMENTATION,
        state: dict | None = None,
    ) -> "tuple[Task, TaskRun]":
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(
            team=self.team,
            title="Implementation task",
            description="Fix the bug",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )
        record_report_task(
            team_id=self.team.id,
            report_id=str(report.id),
            task_id=str(task.id),
            relationship=relationship,
        )
        run_output = output if output is not None else ({"pr_url": pr_url} if pr_url else None)
        run = TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.COMPLETED,
            output=run_output,
            state=state or {},
        )
        return task, run

    def _create_assignment(
        self,
        report: SignalReport,
        *,
        pr_url: str | None = None,
        pr_state: str = SignalReportAssignment.PrState.UNKNOWN,
        pr_merged: bool = False,
    ) -> SignalReportAssignment:
        parts = pr_url.rstrip("/").split("/") if pr_url else []
        with self.captureOnCommitCallbacks(execute=True):
            return SignalReportAssignment.all_teams.create(
                team=self.team,
                report=report,
                pr_url=pr_url,
                repository="/".join(parts[-4:-2]) if parts else None,
                pr_number=int(parts[-1]) if parts else None,
                pr_state=pr_state if pr_url else None,
                pr_merged=pr_merged,
            )

    def test_implementation_pr_fields_come_from_assignment(self):
        report = self._create_report()
        self._create_assignment(report, pr_url="https://github.com/org/repo/pull/42")

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["implementation_pr_url"] == "https://github.com/org/repo/pull/42"
        assert row["implementation_pr_state"] == SignalReportAssignment.PrState.UNKNOWN
        assert row["implementation_pr_merged"] is False
        assert row["work_state"] == "in_review"

    def test_retrieve_implementation_pr_fields_come_from_assignment(self):
        report = self._create_report()
        self._create_assignment(
            report,
            pr_url="https://github.com/org/repo/pull/42",
            pr_state=SignalReportAssignment.PrState.OPEN,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["implementation_pr_url"] == "https://github.com/org/repo/pull/42"
        assert response.json()["implementation_pr_state"] == SignalReportAssignment.PrState.OPEN

    @parameterized.expand([("missing",), ("empty",), ("task_only",)])
    def test_task_run_pr_is_used_as_fallback_when_assignment_has_no_pr(self, source: str):
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        report = self._create_report()
        task = Task.objects.create(
            team=self.team,
            title="Implementation task",
            description="Fix the bug",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )
        TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.COMPLETED,
            output={"pr_url": "https://github.com/org/repo/pull/7"},
        )
        record_report_task(
            team_id=self.team.id,
            report_id=str(report.id),
            task_id=str(task.id),
            relationship=TASK_RUN_TYPE_IMPLEMENTATION,
        )
        if source == "missing":
            SignalReportAssignment.objects.for_team(self.team.id).filter(report=report).delete()
        elif source == "empty":
            SignalReportAssignment.objects.for_team(self.team.id).filter(report=report).update(pr_url="")
        else:
            SignalReportAssignment.all_teams.create(
                team=self.team, report=report, actor_kind="task", actor_task_id=task.id
            )
            SignalReportTask.objects.filter(report=report).delete()
            SignalReportArtefact.objects.filter(report=report, type="task_run").delete()

        TaskRun.objects.create(
            team=self.team,
            task=task,
            state={"ai_stage": "research"},
            output={"pr_url": "https://github.com/org/repo/pull/99", "pr_merged": True},
        )

        row = next(r for r in self.client.get(self._list_url()).json()["results"] if r["id"] == str(report.id))

        assert row["implementation_pr_url"] == "https://github.com/org/repo/pull/7"
        assert row["implementation_pr_state"] == SignalReportAssignment.PrState.UNKNOWN
        assert row["work_state"] == "in_review"
        detail = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/").json()
        assert detail["implementation_pr_url"] == row["implementation_pr_url"]
        assert detail["implementation_pr_merged"] is False

        with_pr = self.client.get(self._list_url(has_implementation_pr="true"))
        assert str(report.id) in {item["id"] for item in with_pr.json()["results"]}
        unclaimed = self.client.get(self._list_url(unclaimed="true"))
        assert str(report.id) not in {item["id"] for item in unclaimed.json()["results"]}

    def test_legacy_research_task_pr_does_not_match_implementation_pr_filters(self):
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        report = self._create_report(status=SignalReport.Status.IN_PROGRESS)
        task = Task.objects.create(
            team=self.team,
            title="Research task",
            description="Investigate the report",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )
        SignalReportTask.objects.create(
            team=self.team,
            report=report,
            task=task,
            relationship=TASK_RUN_TYPE_RESEARCH,
        )
        run = TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.COMPLETED,
            output={},
            state={},
        )
        TaskRun.objects.filter(pk=run.pk).update(output={"pr_url": "https://github.com/example/repo/pull/7"})

        list_response = self.client.get(self._list_url(include_all_statuses="true"))
        list_row = next(row for row in list_response.json()["results"] if row["id"] == str(report.id))
        detail_response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")

        assert list_row["pull_requests"] == []
        assert list_row["implementation_pr_url"] is None
        assert detail_response.json()["pull_requests"] == []
        assert detail_response.json()["implementation_pr_url"] is None
        assert str(report.id) not in {
            row["id"]
            for row in self.client.get(
                self._list_url(include_all_statuses="true", has_implementation_pr="true")
            ).json()["results"]
        }
        assert str(report.id) in {
            row["id"]
            for row in self.client.get(
                self._list_url(include_all_statuses="true", has_implementation_pr="false")
            ).json()["results"]
        }
        assert str(report.id) in {
            row["id"]
            for row in self.client.get(self._list_url(include_all_statuses="true", unclaimed="true")).json()["results"]
        }
        assert str(report.id) not in {
            row["id"]
            for row in self.client.get(self._list_url(include_all_statuses="true", unclaimed="false")).json()["results"]
        }

    @parameterized.expand([("legacy", True, 42), ("migrated", False, 42)])
    def test_distinct_legacy_pr_remains_visible_alongside_task_pr(self, _name, legacy, expected_number):
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        report = self._create_report()
        task = Task.objects.create(
            team=self.team,
            title="Implementation task",
            description="Fix the bug",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )
        record_report_task(
            team_id=self.team.id,
            report_id=str(report.id),
            task_id=str(task.id),
            relationship=TASK_RUN_TYPE_IMPLEMENTATION,
        )
        TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.COMPLETED,
            output={"pr_url": "https://github.com/org/repo/pull/7"},
        )
        assignment = SignalReportAssignment.all_teams.create(team=self.team, report=report)
        assignment.pr_url = "https://github.com/org/repo/pull/42"
        assignment.repository = "org/repo"
        assignment.pr_number = 42
        assignment.pr_state = SignalReportAssignment.PrState.UNKNOWN
        assignment.save()
        if legacy:
            SignalReportArtefact.objects.filter(report=report, type="pull_request").delete()

        row = next(r for r in self.client.get(self._list_url()).json()["results"] if r["id"] == str(report.id))

        assert row["implementation_pr_url"] == f"https://github.com/org/repo/pull/{expected_number}"
        assert {pr["url"] for pr in row["pull_requests"]} == {
            "https://github.com/org/repo/pull/7",
            "https://github.com/org/repo/pull/42",
        }

    @parameterized.expand(
        [
            ("merged_pr", SignalReport.Status.READY, True),
            ("resolved_without_merge", SignalReport.Status.RESOLVED, False),
        ]
    )
    def test_implementation_pr_merged_reflects_assignment_flag(self, _name, report_status, merged):
        report = self._create_report(status=report_status)
        self._create_assignment(
            report,
            pr_url="https://github.com/org/repo/pull/7",
            pr_state=(SignalReportAssignment.PrState.MERGED if merged else SignalReportAssignment.PrState.OPEN),
            pr_merged=merged,
        )

        list_row = next(r for r in self.client.get(self._list_url()).json()["results"] if r["id"] == str(report.id))
        detail = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/").json()

        assert list_row["implementation_pr_merged"] is merged
        assert detail["implementation_pr_merged"] is merged

    def test_implementation_pr_url_null_without_assignment(self):
        report = self._create_report()

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["implementation_pr_url"] is None
        assert row["implementation_pr_state"] is None

    def test_implementation_pr_url_null_when_assignment_url_is_empty(self):
        report = self._create_report()
        self._create_assignment(report, pr_url="")

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["implementation_pr_url"] is None
        assert row["implementation_pr_state"] is None

    def test_fetches_implementation_pr_urls_for_current_report_page(self):
        report_with_pr = self._create_report(title="Report with PR")
        report_without_pr = self._create_report(title="Report without PR")
        self._create_assignment(report_with_pr, pr_url="https://github.com/org/repo/pull/42")
        self._create_assignment(report_without_pr)

        other_team = Team.objects.create(organization=self.organization, name="Other team")
        foreign_report = SignalReport.objects.create(team=other_team)
        SignalReportAssignment.all_teams.create(
            team=other_team, report=foreign_report, pr_url="https://github.com/example/private/pull/1"
        )
        result = fetch_implementation_pr_urls_for_reports(
            [str(report_with_pr.id), str(report_without_pr.id), str(foreign_report.id)], team_id=self.team.id
        )

        assert result == {str(report_with_pr.id): "https://github.com/org/repo/pull/42"}

    def test_fetch_implementation_pr_urls_issues_constant_queries(self):
        def seed(count: int) -> list[str]:
            ids = []
            for i in range(count):
                report = self._create_report(title=f"PR report {i}")
                self._create_assignment(report, pr_url=f"https://github.com/org/repo/pull/{i}")
                ids.append(str(report.id))
            return ids

        single = seed(1)
        with CaptureQueriesContext(connection) as for_one:
            fetch_implementation_pr_state_for_reports(single, team_id=self.team.id)
        baseline = len(for_one.captured_queries)

        page = single + seed(5)
        with CaptureQueriesContext(connection) as for_many:
            result = fetch_implementation_pr_state_for_reports(page, team_id=self.team.id)

        assert len(result) == 6
        assert len(for_many.captured_queries) == baseline
        assert baseline == 6

    # --- has_implementation_pr filter ---

    @parameterized.expand(
        [
            ("true_keeps_pr_reports", "true", "with_pr"),
            ("false_keeps_non_pr_reports", "false", "without_pr"),
        ]
    )
    def test_filter_has_implementation_pr(self, _name, query_value, expected):
        report_with_pr = self._create_report(title="Report with PR")
        report_without_pr = self._create_report(title="Report without PR")
        self._create_assignment(report_with_pr, pr_url="https://github.com/org/repo/pull/42")
        expected_id = str(report_with_pr.id if expected == "with_pr" else report_without_pr.id)

        response = self.client.get(self._list_url(has_implementation_pr=query_value))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert {r["id"] for r in body["results"]} == {expected_id}
        # `count` is the true total (matches what a limit=1 count query returns).
        assert body["count"] == 1

    def test_filter_has_implementation_pr_ignores_empty_pr_url(self):
        report_empty_pr = self._create_report(title="Report with empty PR url")
        self._create_assignment(report_empty_pr, pr_url="")

        with_pr = self.client.get(self._list_url(has_implementation_pr="true"))
        assert with_pr.json()["count"] == 0
        without_pr = self.client.get(self._list_url(has_implementation_pr="false"))
        assert str(report_empty_pr.id) in {r["id"] for r in without_pr.json()["results"]}

    def test_filter_has_implementation_pr_scopes_association_subqueries_to_team(self):
        report_with_pr = self._create_report(title="Report with PR")
        self._create_implementation_task_with_run(report_with_pr, pr_url="https://github.com/org/repo/pull/42")

        with CaptureQueriesContext(connection) as ctx:
            # `include_unlisted` drops the inbox-listing filter, whose lateral join would match the JOIN check below.
            response = self.client.get(
                self._list_url(has_implementation_pr="true", count_only="true", include_unlisted="true")
            )

        assert response.status_code == status.HTTP_200_OK
        # All association subqueries must stay team-scoped. Without the scope the planner can
        # invert the join and scan every team's task_run artefacts per request.
        filter_sql = [
            query["sql"]
            for query in ctx.captured_queries
            if 'FROM "signals_signalreport"' in query["sql"] and "signals_signalreporttask" in query["sql"]
        ]
        assert filter_sql
        for sql in filter_sql:
            # Django aliases the PR artefact, task-run artefact, legacy task, and assignment task tables as V0.
            assert sql.count(f'"V0"."team_id" = {self.team.id}') == 4
            # A join to the assignment or pull request table lets the planner scan every team's rows first.
            assert "JOIN" not in sql
            assert '"pull_request_id" = ANY((ARRAY(SELECT' in sql

    def test_filter_has_implementation_pr_absent_returns_all(self):
        report_with_pr = self._create_report(title="Report with PR")
        report_without_pr = self._create_report(title="Report without PR")
        self._create_assignment(report_with_pr, pr_url="https://github.com/org/repo/pull/42")

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert {str(report_with_pr.id), str(report_without_pr.id)} <= ids

    def test_filter_has_implementation_pr_count_via_limit_one(self):
        for i in range(3):
            report = self._create_report(title=f"PR report {i}")
            self._create_assignment(report, pr_url=f"https://github.com/org/repo/pull/{i}")
        self._create_report(title="No PR report")

        response = self.client.get(self._list_url(has_implementation_pr="true", limit=1))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["count"] == 3
        assert len(body["results"]) == 1

    def test_filter_has_implementation_pr_count_only_skips_report_enrichment(self):
        for i in range(3):
            report = self._create_report(title=f"PR report {i}")
            self._create_assignment(report, pr_url=f"https://github.com/org/repo/pull/{i}")
        self._create_report(title="No PR report")

        with patch("products.signals.backend.views.fetch_source_products_for_reports") as fetch_source_products:
            response = self.client.get(self._list_url(has_implementation_pr="true", count_only="true"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"count": 3, "next": None, "previous": None, "results": []}
        fetch_source_products.assert_not_called()

    def test_filter_has_implementation_pr_empty_value_is_noop(self):
        report_with_pr = self._create_report(title="Report with PR")
        report_without_pr = self._create_report(title="Report without PR")
        self._create_assignment(report_with_pr, pr_url="https://github.com/org/repo/pull/42")

        response = self.client.get(self._list_url(has_implementation_pr=""))
        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert {str(report_with_pr.id), str(report_without_pr.id)} <= ids

    @parameterized.expand([("garbage", "maybe"), ("number", "2")])
    def test_filter_has_implementation_pr_invalid_value_returns_400(self, _name, raw):
        response = self.client.get(self._list_url(has_implementation_pr=raw))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["attr"] == "has_implementation_pr"
        assert body["code"] == "invalid_input"

    # --- actionability filter ---

    def test_filter_actionability_single_value(self):
        actionable = self._create_report(title="Actionable")
        self._actionability_artefact(actionable, actionability="immediately_actionable")
        not_actionable = self._create_report(title="Not actionable")
        self._actionability_artefact(not_actionable, actionability="not_actionable")

        response = self.client.get(self._list_url(actionability="not_actionable"))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert {r["id"] for r in body["results"]} == {str(not_actionable.id)}
        assert body["count"] == 1

    def test_filter_actionability_multiple_values(self):
        immediate = self._create_report(title="Immediate")
        self._actionability_artefact(immediate, actionability="immediately_actionable")
        needs_input = self._create_report(title="Needs input")
        self._actionability_artefact(needs_input, actionability="requires_human_input")
        not_actionable = self._create_report(title="Not actionable")
        self._actionability_artefact(not_actionable, actionability="not_actionable")

        response = self.client.get(self._list_url(actionability="immediately_actionable,requires_human_input"))
        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert ids == {str(immediate.id), str(needs_input.id)}

    def test_filter_actionability_excludes_reports_without_judgment(self):
        # A report with no actionability_judgment artefact (annotation is NULL) is excluded.
        unjudged = self._create_report(title="Unjudged")
        not_actionable = self._create_report(title="Not actionable")
        self._actionability_artefact(not_actionable, actionability="not_actionable")

        response = self.client.get(self._list_url(actionability="not_actionable"))
        ids = {r["id"] for r in response.json()["results"]}
        assert str(unjudged.id) not in ids
        assert str(not_actionable.id) in ids

    def test_filter_actionability_count_via_limit_one(self):
        for i in range(3):
            report = self._create_report(title=f"NA report {i}")
            self._actionability_artefact(report, actionability="not_actionable")
        actionable = self._create_report(title="Actionable")
        self._actionability_artefact(actionable, actionability="immediately_actionable")

        response = self.client.get(self._list_url(actionability="not_actionable", limit=1))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["count"] == 3
        assert len(body["results"]) == 1

    @parameterized.expand(
        [
            # name, headroom, limit, offset, rows, runs_count_query, count, capped, has_next
            ("short_first_page", 1000, 10, 0, 3, False, 3, False, False),
            ("short_last_page", 1000, 2, 2, 1, False, 3, False, False),
            ("exact_full_page", 1000, 3, 0, 3, True, 3, False, False),
            ("full_page_under_the_cap", 1000, 2, 0, 2, True, 3, False, True),
            ("offset_past_the_end", 1000, 2, 5, 0, True, 3, False, False),
            ("full_page_over_the_cap", 1, 1, 0, 1, True, 2, True, True),
            ("deep_offset_moves_the_cap", 1, 1, 1, 1, True, 3, False, True),
        ]
    )
    def test_search_page_counts_only_up_to_a_cap(
        self,
        _name: str,
        headroom: int,
        limit: int,
        offset: int,
        rows: int,
        runs_count_query: bool,
        count: int,
        capped: bool,
        has_next: bool,
    ) -> None:
        for i in range(3):
            self._create_report(title=f"Checkout failure {i}")
        self._create_report(title="Unrelated")

        with (
            patch.object(SignalReportListPagination, "SEARCH_COUNT_HEADROOM", headroom),
            CaptureQueriesContext(connection) as ctx,
        ):
            response = self.client.get(
                self._list_url(search="checkout", ordering="-created_at", limit=limit, offset=offset)
            )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert (body["count"], body["count_is_capped"]) == (count, capped)
        newest_first = ["Checkout failure 2", "Checkout failure 1", "Checkout failure 0"]
        assert [r["title"] for r in body["results"]] == newest_first[offset : offset + rows]
        assert (body["next"] is not None) == has_next
        count_queries = [
            q["sql"]
            for q in ctx.captured_queries
            if q["sql"].startswith('SELECT COUNT(*) FROM (SELECT "signals_signalreport"."id"')
        ]
        assert bool(count_queries) == runs_count_query
        assert all(f"LIMIT {offset + limit + headroom + 1}" in sql for sql in count_queries)

    def test_search_shape_goes_on_the_list_span_without_the_term(self) -> None:
        for i in range(3):
            self._create_report(title=f"Checkout failure {i}")
        span = MagicMock()

        with patch("products.signals.backend.views.trace.get_current_span", return_value=span):
            response = self.client.get(self._list_url(search="checkout", limit=1))

        assert response.status_code == status.HTTP_200_OK
        attributes = {call.args[0]: call.args[1] for call in span.set_attribute.call_args_list}
        assert {key: value for key, value in attributes.items() if key.startswith("signals.reports.list.search.")} == {
            "signals.reports.list.search.length": 8,
            "signals.reports.list.search.trigram_indexable": True,
            "signals.reports.list.search.count_query": "bounded",
            "signals.reports.list.search.count_capped": False,
        }
        assert "checkout" not in {str(value).lower() for value in attributes.values()}

    @parameterized.expand([("plain", {}), ("search", {"search": "checkout"})])
    def test_page_sort_selects_ids_without_joining_one_to_one_rows(self, _name: str, params: dict[str, str]) -> None:
        for i in range(3):
            self._create_report(title=f"Checkout failure {i}")

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self._list_url(ordering="-created_at", limit=2, **params))

        assert response.status_code == status.HTTP_200_OK
        assert [r["title"] for r in response.json()["results"]] == ["Checkout failure 2", "Checkout failure 1"]
        sort_queries = [
            q["sql"] for q in ctx.captured_queries if q["sql"].startswith('SELECT "signals_signalreport"."id" AS "pk"')
        ]
        assert len(sort_queries) == 1
        assert "signals_signalreporttrackerissue" not in sort_queries[0]
        assert "signals_signalreportrefund" not in sort_queries[0]

    def test_filter_actionability_absent_returns_all(self):
        a = self._create_report(title="A")
        self._actionability_artefact(a, actionability="immediately_actionable")
        b = self._create_report(title="B")
        self._actionability_artefact(b, actionability="not_actionable")

        response = self.client.get(self._list_url())
        ids = {r["id"] for r in response.json()["results"]}
        assert {str(a.id), str(b.id)} <= ids

    def test_filter_already_addressed_false_excludes_reports_nobody_judged(self):
        addressed = self._create_report(title="Addressed")
        self._actionability_artefact(addressed, actionability="immediately_actionable", already_addressed=True)
        open_report = self._create_report(title="Still open")
        self._actionability_artefact(open_report, actionability="immediately_actionable", already_addressed=False)
        self._create_report(title="No judgment")

        response = self.client.get(self._list_url(already_addressed="false", scope="entire_project"))
        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [str(open_report.id)]

        response = self.client.get(self._list_url(already_addressed="true", scope="entire_project"))
        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [str(addressed.id)]

    def test_filter_actionability_invalid_value_returns_400(self):
        response = self.client.get(self._list_url(actionability="maybe_later"))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["attr"] == "actionability"
        assert body["code"] == "invalid_input"

    def test_inbox_view_returns_prioritized_actionable_reports_and_can_show_dismissed(self):
        p1 = self._create_report(title="P1 actionable")
        self._actionability_artefact(p1, actionability="immediately_actionable")
        self._priority_artefact(p1, priority="P1")
        p0 = self._create_report(title="P0 actionable")
        self._actionability_artefact(p0, actionability="immediately_actionable")
        self._priority_artefact(p0, priority="P0")
        addressed = self._create_report(title="Already addressed")
        self._actionability_artefact(addressed, actionability="immediately_actionable", already_addressed=True)
        dismissed = self._create_report(title="Dismissed", status=SignalReport.Status.SUPPRESSED)
        self._dismissal_artefact(dismissed, reason="wontfix_irrelevant")

        response = self.client.get(self._list_url(view="actionable", scope="entire_project", sort="priority"))

        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [str(p0.id), str(p1.id)]

        response = self.client.get(self._list_url(view="dismissed", scope="entire_project", sort="priority"))

        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [str(dismissed.id)]

    @parameterized.expand([("live_filters", False), ("cached_columns", True)])
    def test_needs_decision_includes_failures_and_excludes_monitoring(self, _name: str, cached: bool) -> None:
        failed = self._create_report(title="Failed research", status=SignalReport.Status.FAILED)
        actionable = self._create_report(title="Ready for a decision")
        self._actionability_artefact(actionable, actionability="immediately_actionable")
        needs_input = self._create_report(title="Needs input", status=SignalReport.Status.PENDING_INPUT)
        self._actionability_artefact(needs_input, actionability="requires_human_input")
        not_actionable = self._create_report(title="Not actionable")
        self._actionability_artefact(not_actionable, actionability="not_actionable")
        self._create_report(title="No judgment")
        self._create_report(title="Dismissed", status=SignalReport.Status.SUPPRESSED)
        self._create_report(title="Resolved", status=SignalReport.Status.RESOLVED)
        self._create_report(title="Monitoring", status=SignalReport.Status.MONITORING)
        with_pr = self._create_report(title="Has an implementation PR")
        self._actionability_artefact(with_pr, actionability="immediately_actionable")
        self._create_assignment(with_pr, pr_url="https://github.com/org/repo/pull/42")
        failed_with_pr = self._create_report(title="Failed with a PR", status=SignalReport.Status.FAILED)
        self._create_assignment(failed_with_pr, pr_url="https://github.com/org/repo/pull/43")

        with (
            patch("products.signals.backend.views.organization_inbox_cached_filters_enabled", return_value=cached),
            patch("products.signals.backend.views.organization_report_monitoring_enabled", return_value=True),
        ):
            response = self.client.get(self._list_url(view="needs_decision", scope="entire_project"))
            count_response = self.client.get(
                self._list_url(view="needs_decision", scope="entire_project", count_only="true")
            )

        assert response.status_code == status.HTTP_200_OK
        assert {row["id"] for row in response.json()["results"]} == {
            str(failed.id),
            str(actionable.id),
            str(needs_input.id),
            str(failed_with_pr.id),
        }
        response = count_response
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 4

    @parameterized.expand([("live_filters", False), ("cached_columns", True)])
    def test_section_counts_match_the_count_only_list_requests(self, _name: str, cached: bool) -> None:
        with_pr = self._create_report(title="Ready with a PR", tags=["billing"])
        self._create_assignment(with_pr, pr_url="https://github.com/org/repo/pull/42")
        self._create_report(title="Ready without a PR", tags=["billing"])
        untagged_with_pr = self._create_report(title="Ready with a PR and no tag")
        self._create_assignment(untagged_with_pr, pr_url="https://github.com/org/repo/pull/44")
        self._create_report(title="Ready without a PR or a tag")
        excluded = self._create_report(title="Excluded", tags=["billing"])
        merged = self._create_report(title="Merged", status=SignalReport.Status.RESOLVED, tags=["billing"])
        self._create_assignment(merged, pr_url="https://github.com/org/repo/pull/43")
        self._create_report(title="Needs input", status=SignalReport.Status.PENDING_INPUT, tags=["billing"])
        hidden = self._create_report(title="Hidden", tags=["billing"])
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-digest", output_destinations={"inbox": False}
        )
        task = apps.get_model("tasks", "Task").objects.create(team=self.team, title="scout", description="d")
        SignalScoutRun.objects.create(
            team=self.team,
            task_run=apps.get_model("tasks", "TaskRun").objects.create(team=self.team, task=task),
            scout_config=config,
            skill_name=config.skill_name,
            skill_version=1,
            emitted_report_ids=[str(hidden.id)],
        )

        with patch("products.signals.backend.views.organization_inbox_cached_filters_enabled", return_value=cached):
            with CaptureQueriesContext(connection) as section_count_queries:
                response = self.client.get(f"{self._list_url()}section_counts/?exclude={excluded.id}&tags=billing")
            with CaptureQueriesContext(connection) as list_count_queries:
                list_counts = {
                    name: self.client.get(
                        self._list_url(
                            status="ready",
                            has_implementation_pr=has_pr,
                            exclude=excluded.id,
                            tags="billing",
                            count_only="true",
                        )
                    ).json()["count"]
                    for name, has_pr in (("pull_requests", "true"), ("reports", "false"))
                }

        section_count_sql = "\n".join(query["sql"] for query in section_count_queries.captured_queries)
        list_count_sql = "\n".join(query["sql"] for query in list_count_queries.captured_queries)

        assert "@>" in section_count_sql
        assert "jsonb_array_elements_text" not in section_count_sql
        assert "jsonb_array_elements_text" in list_count_sql
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == list_counts == {"pull_requests": 1, "reports": 1}

    def test_section_counts_accept_a_personal_api_key_with_task_read(self) -> None:
        key_value = self.create_personal_api_key_with_scopes(["task:read"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key_value}")

        response = self.client.get(f"{self._list_url()}section_counts/")

        assert response.status_code == status.HTTP_200_OK

    @parameterized.expand([("section_counts",), ("for_you_count",)])
    def test_count_endpoints_refuse_a_private_scout_trial(self, endpoint: str) -> None:
        self._create_report()
        with patch("products.signals.backend.views.trial_store_for_request", return_value=MagicMock()):
            response = self.client.get(f"{self._list_url()}{endpoint}/")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand([("section_counts",), ("for_you_count",)])
    def test_count_endpoints_reject_a_condition_they_set(self, endpoint: str) -> None:
        response = self.client.get(f"{self._list_url()}{endpoint}/?status=ready")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "status"

    def _report_naming_me(self) -> SignalReport:
        report = self._create_report()
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
            content=json.dumps([{"user_uuid": str(self.user.uuid)}]),
        )
        return report

    def test_for_you_count_matches_the_for_you_list_total(self) -> None:
        self._report_naming_me()
        self._create_report(title="Names nobody")
        unlisted = self._report_naming_me()
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-digest", output_destinations={"inbox": False}
        )
        task = apps.get_model("tasks", "Task").objects.create(team=self.team, title="scout", description="d")
        SignalScoutRun.objects.create(
            team=self.team,
            task_run=apps.get_model("tasks", "TaskRun").objects.create(team=self.team, task=task),
            scout_config=config,
            skill_name=config.skill_name,
            skill_version=1,
            emitted_report_ids=[str(unlisted.id)],
        )

        response = self.client.get(f"{self._list_url()}for_you_count/")
        list_count = self.client.get(self._list_url(view="for_you", count_only="true")).json()["count"]

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"count": 1}
        assert list_count == 1

    @parameterized.expand([("for_you_first", "true", ["mine", "newer"]), ("project_order", "false", ["newer", "mine"])])
    def test_list_pages_for_you_reports_first_on_request(self, _name: str, for_you_first: str, expected: list) -> None:
        mine = self._report_naming_me()
        SignalReport.objects.filter(pk=mine.pk).update(created_at=timezone.now() - timedelta(days=1))
        newer = self._create_report(title="Names nobody")
        ids = {str(mine.id): "mine", str(newer.id): "newer"}

        pages = [
            self.client.get(self._list_url(sort="newest", for_you_first=for_you_first, limit=1, offset=offset))
            for offset in (0, 1)
        ]

        assert [page.status_code for page in pages] == [status.HTTP_200_OK, status.HTTP_200_OK]
        assert [ids[page.json()["results"][0]["id"]] for page in pages] == expected

    def test_for_you_count_is_cached_for_each_person(self) -> None:
        url = f"{self._list_url()}for_you_count/"
        self._report_naming_me()
        assert self.client.get(url).json() == {"count": 1}

        self._report_naming_me()
        assert self.client.get(url).json() == {"count": 1}

        self.client.force_login(User.objects.create_and_join(self.organization, "teammate@example.com", None))
        assert self.client.get(url).json() == {"count": 0}

        cache.clear()
        self.client.force_login(self.user)
        assert self.client.get(url).json() == {"count": 2}

    def test_priority_preference_uses_personal_threshold_then_project_threshold(self):
        reports_by_priority: dict[str, SignalReport] = {}
        for priority in ("P0", "P1", "P2"):
            report = self._create_report(title=f"{priority} report")
            self._priority_artefact(report, priority=priority)
            reports_by_priority[priority] = report

        team_config, _ = SignalTeamConfig.objects.get_or_create(team=self.team)
        team_config.default_autostart_priority = "P2"
        team_config.save(update_fields=["default_autostart_priority"])

        response = self.client.get(self._list_url(use_priority_preference="true", sort="priority"))
        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [
            str(reports_by_priority["P0"].id),
            str(reports_by_priority["P1"].id),
            str(reports_by_priority["P2"].id),
        ]

        SignalUserAutonomyConfig.objects.create(user=self.user, autostart_priority="P1")

        response = self.client.get(self._list_url(use_priority_preference="true", sort="priority"))
        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [
            str(reports_by_priority["P0"].id),
            str(reports_by_priority["P1"].id),
        ]

    # --- source_products ---

    def test_source_products_defaults_to_empty_list(self):
        report = self._create_report()

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["source_products"] == []

    def test_source_products_empty_on_retrieve_without_signals(self):
        report = self._create_report()

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["source_products"] == []

    def test_source_products_present_on_retrieve(self):
        report = self._create_report()

        with patch(
            "products.signals.backend.views.fetch_source_products_for_reports",
            return_value={
                str(report.id): ReportSignalMeta(
                    source_products=["zendesk", "github"], scout_name="signals-scout-error-tracking"
                )
            },
        ):
            response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["source_products"] == ["zendesk", "github"]
        # scout_name flows from the ClickHouse meta through the view's map split into the serializer.
        assert response.json()["scout_name"] == "signals-scout-error-tracking"

    @parameterized.expand(
        [
            ("default", {}, None, True, True),
            ("opted_out", {"include_source_metadata": "false"}, None, False, False),
            ("timed_out", {}, ClickHouseQueryTimeOut(), True, False),
        ]
    )
    def test_list_source_metadata(self, _name, query, fetch_error, expect_lookup, expect_available):
        report = self._create_report()

        with (
            override_settings(SIGNALS_REPORT_LIST_SOURCE_METADATA_TIMEOUT_SECONDS=2),
            patch(
                "products.signals.backend.views.fetch_source_products_for_reports",
                return_value={
                    str(report.id): ReportSignalMeta(source_products=["zendesk"], scout_name="signals-scout-support")
                },
                side_effect=fetch_error,
            ) as fetch_source_products,
        ):
            response = self.client.get(self._list_url(**query))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["source_metadata_available"] is expect_available
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        if expect_lookup:
            assert fetch_source_products.call_args.kwargs == {"max_execution_time": 2}
        else:
            fetch_source_products.assert_not_called()
        assert row["source_products"] == (["zendesk"] if expect_available else [])
        assert row["scout_name"] == ("signals-scout-support" if expect_available else None)

    def test_source_metadata_returns_one_entry_per_requested_id(self):
        known, unknown = str(uuid.uuid4()), str(uuid.uuid4())

        with patch(
            "products.signals.backend.views.fetch_source_products_for_reports",
            return_value={known: ReportSignalMeta(source_products=["zendesk"], scout_name="signals-scout-support")},
        ) as fetch_source_products:
            response = self.client.post(
                f"/api/projects/{self.team.id}/signals/reports/source_metadata/",
                {"report_ids": [unknown, known, unknown]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "reports": [
                {"id": unknown, "source_products": [], "scout_name": None},
                {"id": known, "source_products": ["zendesk"], "scout_name": "signals-scout-support"},
            ]
        }
        fetch_source_products.assert_called_once_with(self.team, [unknown, known])

    @parameterized.expand([("empty", 0), ("over_cap", 101)])
    def test_source_metadata_rejects_out_of_range_id_lists(self, _name, id_count):
        with patch("products.signals.backend.views.fetch_source_products_for_reports") as fetch_source_products:
            response = self.client.post(
                f"/api/projects/{self.team.id}/signals/reports/source_metadata/",
                {"report_ids": [str(uuid.uuid4()) for _ in range(id_count)]},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        fetch_source_products.assert_not_called()

    def test_source_products_present_on_signals_action(self):
        report = self._create_report()

        with (
            patch(
                "products.signals.backend.views.fetch_source_products_for_reports",
                return_value={str(report.id): ReportSignalMeta(source_products=["zendesk"], scout_name=None)},
            ),
            patch("products.signals.backend.views.fetch_signals_for_report_sync", return_value=[]),
        ):
            response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/signals/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["report"]["source_products"] == ["zendesk"]

    def test_source_products_resilient_to_clickhouse_failure_on_retrieve(self):
        report = self._create_report()

        with patch(
            "products.signals.backend.views.fetch_source_products_for_reports",
            side_effect=Exception("clickhouse timeout"),
        ):
            response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["source_products"] == []

    def test_list_resilient_to_source_product_fetch_failure(self):
        report = self._create_report()

        with patch(
            "products.signals.backend.views.fetch_source_products_for_reports",
            side_effect=Exception("clickhouse timeout"),
        ):
            response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["source_products"] == []

    # --- suppressed report reachability ---
    #
    # Suppressed (dismissed) reports stay out of the list by default, but the inbox's
    # Dismissed tab needs to read them by ID (detail + evidence) and reopen them. Read
    # paths (retrieve, signals, state) are reachable; mutating-by-ID paths (delete,
    # reingest) deliberately are not, so they keep returning 404.

    def test_retrieve_serves_suppressed_report(self):
        report = self._create_report(status=SignalReport.Status.SUPPRESSED)

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["id"] == str(report.id)
        assert response.json()["status"] == SignalReport.Status.SUPPRESSED

    def test_signals_action_serves_suppressed_report(self):
        report = self._create_report(status=SignalReport.Status.SUPPRESSED)

        with (
            patch(
                "products.signals.backend.views.fetch_source_products_for_reports",
                return_value={str(report.id): ReportSignalMeta(source_products=["zendesk"], scout_name=None)},
            ),
            patch("products.signals.backend.views.fetch_signals_for_report_sync", return_value=[]),
        ):
            response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/signals/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["report"]["id"] == str(report.id)

    def test_tags_filter_keeps_reports_with_any_of_the_tags(self) -> None:
        billing = self._create_report(title="Billing", tags=["billing", "api"])
        on_call = self._create_report(title="On call", tags=["on-call"])
        other = self._create_report(title="Other tag", tags=["web"])
        untagged = self._create_report(title="Untagged")

        filtered = self.client.get(self._list_url(tags="Billing,On Call"))
        counted = self.client.get(self._list_url(tags="Billing,On Call", count_only="true"))
        unfiltered = self.client.get(self._list_url())

        assert filtered.status_code == status.HTTP_200_OK
        assert {row["id"]: row["tags"] for row in filtered.json()["results"]} == {
            str(billing.id): ["billing", "api"],
            str(on_call.id): ["on-call"],
        }
        assert counted.json()["count"] == 2
        assert {row["id"] for row in unfiltered.json()["results"]} == {
            str(billing.id),
            str(on_call.id),
            str(other.id),
            str(untagged.id),
        }

    def test_list_excludes_suppressed_by_default(self):
        ready = self._create_report(status=SignalReport.Status.READY)
        suppressed = self._create_report(status=SignalReport.Status.SUPPRESSED)

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert str(ready.id) in ids
        assert str(suppressed.id) not in ids

    def test_list_includes_suppressed_when_filtered(self):
        suppressed = self._create_report(status=SignalReport.Status.SUPPRESSED)

        response = self.client.get(self._list_url(status="suppressed"))

        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert str(suppressed.id) in ids

    def test_list_include_all_statuses_returns_suppressed_but_never_deleted(self):
        ready = self._create_report(status=SignalReport.Status.READY)
        suppressed = self._create_report(status=SignalReport.Status.SUPPRESSED)
        deleted = self._create_report(status=SignalReport.Status.DELETED)

        response = self.client.get(self._list_url(include_all_statuses="true"))

        assert response.status_code == status.HTTP_200_OK
        rows = {r["id"]: r["status"] for r in response.json()["results"]}
        assert rows[str(ready.id)] == SignalReport.Status.READY
        assert rows[str(suppressed.id)] == SignalReport.Status.SUPPRESSED
        assert str(deleted.id) not in rows

    def test_list_include_all_statuses_false_keeps_default_exclusions(self):
        suppressed = self._create_report(status=SignalReport.Status.SUPPRESSED)

        response = self.client.get(self._list_url(include_all_statuses="false"))

        assert response.status_code == status.HTTP_200_OK
        assert str(suppressed.id) not in {r["id"] for r in response.json()["results"]}

    def test_list_include_all_statuses_invalid_value_returns_400(self):
        response = self.client.get(self._list_url(include_all_statuses="maybe"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_explicit_status_filter_overrides_include_all_statuses(self):
        ready = self._create_report(status=SignalReport.Status.READY)
        suppressed = self._create_report(status=SignalReport.Status.SUPPRESSED)

        response = self.client.get(self._list_url(status="ready", include_all_statuses="true"))

        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert str(ready.id) in ids
        assert str(suppressed.id) not in ids

    def test_reingest_suppressed_report_returns_404(self):
        # reingest is a mutating-by-ID action, so a suppressed report stays unreachable
        # and 404s before any workflow is started (mirrors the delete contract).
        report = self._create_report(status=SignalReport.Status.SUPPRESSED)

        response = self.client.post(f"/api/projects/{self.team.id}/signals/reports/{report.id}/reingest/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_include_all_statuses_is_ignored_on_by_id_actions(self):
        # The flag is list-only: it must not widen reachability for mutating-by-ID actions.
        report = self._create_report(status=SignalReport.Status.SUPPRESSED)

        response = self.client.post(
            f"/api/projects/{self.team.id}/signals/reports/{report.id}/reingest/?include_all_statuses=true"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    # --- legacy choice removal ---

    def test_actionability_null_for_legacy_choice_artefact(self):
        report = self._create_report()
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.ACTIONABILITY_JUDGMENT,
            content=json.dumps({"choice": "immediately_actionable", "explanation": "x"}),
        )

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["actionability"] is None

    # --- dismissal reason ---

    def _dismissal_artefact(
        self,
        report: SignalReport,
        *,
        reason: str | None,
        note: str = "",
        created_at=None,
    ) -> SignalReportArtefact:
        payload: dict = {"note": note, "user_id": None, "user_uuid": None}
        if reason is not None:
            payload["reason"] = reason
        art = SignalReportArtefact(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.DISMISSAL,
            content=json.dumps(payload),
        )
        art.save()
        if created_at is not None:
            SignalReportArtefact.objects.filter(pk=art.pk).update(created_at=created_at)
            art.refresh_from_db()
        return art

    @parameterized.expand(
        [
            # Known reason code with a note: both are surfaced verbatim.
            ("known_reason_with_note", "wontfix_intentional", "by design", "wontfix_intentional", "by design"),
            # Reason codes are client-owned, so an unrecognised code passes through;
            # an empty note collapses to null.
            ("unknown_reason_passes_through", "some_brand_new_code", "", "some_brand_new_code", None),
        ]
    )
    def test_list_surfaces_dismissal_reason_and_note(self, _name, reason, note, expected_reason, expected_note):
        report = self._create_report(status=SignalReport.Status.SUPPRESSED)
        self._dismissal_artefact(report, reason=reason, note=note)

        response = self.client.get(self._list_url(status="suppressed"))
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["dismissal_reason"] == expected_reason
        assert row["dismissal_note"] == expected_note

    def test_list_dismissal_reason_null_without_artefact(self):
        report = self._create_report(status=SignalReport.Status.SUPPRESSED)

        response = self.client.get(self._list_url(status="suppressed"))
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["dismissal_reason"] is None
        assert row["dismissal_note"] is None

    @parameterized.expand(
        [
            ("person_dismissal", "dismissal", "dismissed", "dismissed", None),
            ("dismissal_wins_over_verdict", "dismissal_and_unsafe", "dismissed", "dismissed", None),
            ("safety_judge", "unsafe", "safety_judge", "held_back", "Asks to disable a safety control."),
            ("not_actionable", "not_actionable", "not_actionable", "held_back", "Too vague to act on."),
            ("no_artefact", "none", "system", "held_back", None),
        ]
    )
    def test_suppression_source_splits_dismissed_from_held_back(
        self, _name, setup, expected_source, expected_view, expected_explanation
    ):
        report = self._create_report(status=SignalReport.Status.SUPPRESSED)
        if setup in {"dismissal", "dismissal_and_unsafe"}:
            self._dismissal_artefact(report, reason="analysis_wrong")
        if setup in {"unsafe", "dismissal_and_unsafe"}:
            SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type=SignalReportArtefact.ArtefactType.SAFETY_JUDGMENT,
                content=json.dumps({"choice": False, "explanation": "Asks to disable a safety control."}),
            )
        if setup == "not_actionable":
            SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type=SignalReportArtefact.ArtefactType.ACTIONABILITY_JUDGMENT,
                content=json.dumps(
                    {
                        "explanation": "Too vague to act on.",
                        "actionability": "not_actionable",
                        "already_addressed": False,
                    }
                ),
            )
        open_report = self._create_report(title="Open")

        listed = {
            view: [
                row["id"]
                for row in self.client.get(self._list_url(view=view, scope="entire_project")).json()["results"]
            ]
            for view in ("dismissed", "held_back")
        }
        assert listed[expected_view] == [str(report.id)]
        assert listed["dismissed" if expected_view == "held_back" else "held_back"] == []

        rows = {
            row["id"]: row for row in self.client.get(self._list_url(include_all_statuses="true")).json()["results"]
        }
        assert rows[str(report.id)]["suppression_source"] == expected_source
        assert rows[str(report.id)]["suppression_explanation"] == expected_explanation
        assert rows[str(open_report.id)]["suppression_source"] is None

    def test_list_uses_latest_dismissal_artefact_by_created_at(self):
        report = self._create_report(status=SignalReport.Status.SUPPRESSED)
        self._dismissal_artefact(report, reason="report_unclear", created_at=timezone.now() - timedelta(days=1))
        self._dismissal_artefact(report, reason="analysis_wrong")

        response = self.client.get(self._list_url(status="suppressed"))
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["dismissal_reason"] == "analysis_wrong"

    def _repo_selection_artefact(
        self,
        report: SignalReport,
        *,
        repository: str | None,
        created_at: datetime | None = None,
        research_context: dict[str, str] | None = None,
    ) -> SignalReportArtefact:
        art = SignalReportArtefact(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.REPO_SELECTION,
            content=json.dumps({"repository": repository, "reason": "pick", "research_context": research_context}),
        )
        art.save()
        if created_at is not None:
            SignalReportArtefact.objects.filter(pk=art.pk).update(created_at=created_at)
        return art

    def test_list_surfaces_latest_repo_slug(self):
        report = self._create_report()
        self._repo_selection_artefact(report, repository="acme/old", created_at=timezone.now() - timedelta(days=1))
        self._repo_selection_artefact(report, repository="acme/new")

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["repo_slug"] == "acme/new"

    def test_list_prefetches_only_latest_repo_selection(self):
        report = self._create_report()
        self._repo_selection_artefact(report, repository="acme/old", created_at=timezone.now() - timedelta(days=1))
        latest = self._repo_selection_artefact(report, repository="acme/new")

        reports = list(
            SignalReportViewSet()._prefetch_signal_report_priority_artefacts(SignalReport.objects.filter(pk=report.pk))
        )

        assert reports[0].prefetched_repo_selection_artefacts == [latest]

    @parameterized.expand([(None,), ({"mode": "data_only", "repository_status": "no_integration"},)])
    def test_list_repo_slug_null_without_selection(self, research_context: dict[str, str] | None) -> None:
        report = self._create_report()
        self._repo_selection_artefact(report, repository=None, research_context=research_context)

        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["repo_slug"] is None
        assert row["research_context"] == research_context

    @parameterized.expand(
        [
            ("Scout self-improvement: signals-scout-errors - noisy rule", True),
            ("Error rate increased", False),
        ]
    )
    def test_list_classifies_scout_self_improvement_reports(self, title: str, expected: bool):
        report = self._create_report(title=title)

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        row = next(r for r in response.json()["results"] if r["id"] == str(report.id))
        assert row["is_self_improvement_report"] is expected


class TestAssociatedTaskRunsForReports(APIBaseTest):
    """`SignalReport.associated_task_runs_for_reports` — the batched, page-wide counterpart of
    `associated_task_runs` that backs the inbox list without an N+1."""

    def _create_report(self, **kwargs) -> SignalReport:
        defaults = {
            "team": self.team,
            "status": SignalReport.Status.READY,
            "title": "Test report",
            "summary": "Test summary",
            "signal_count": 1,
            "total_weight": 1.0,
        }
        defaults.update(kwargs)
        return SignalReport.objects.create(**defaults)

    def _new_task(self) -> "Task":
        Task = apps.get_model("tasks", "Task")
        return Task.objects.create(
            team=self.team, title="t", description="d", origin_product=Task.OriginProduct.SIGNAL_REPORT
        )

    def test_empty_report_ids_returns_empty(self):
        assert SignalReport.associated_task_runs_for_reports(report_ids=[]) == {}

    def test_groups_by_report_and_omits_reports_without_runs(self):
        report_with_gate = self._create_report()
        report_with_artefact = self._create_report()
        report_without_runs = self._create_report()
        gate_task = self._new_task()
        artefact_task = self._new_task()
        record_implementation_task(team_id=self.team.id, report_id=str(report_with_gate.id), task_id=str(gate_task.id))
        append_task_run_artefact(
            team_id=self.team.id,
            report_id=str(report_with_artefact.id),
            product="signals",
            type="implementation",
            task_id=str(artefact_task.id),
        )

        result = SignalReport.associated_task_runs_for_reports(
            report_ids=[str(report_with_gate.id), str(report_with_artefact.id), str(report_without_runs.id)]
        )

        assert set(result.keys()) == {str(report_with_gate.id), str(report_with_artefact.id)}
        assert [run.task_id for run in result[str(report_with_gate.id)]] == [str(gate_task.id)]
        assert [run.task_id for run in result[str(report_with_artefact.id)]] == [str(artefact_task.id)]

    def test_matches_per_report_associated_task_runs(self):
        # Parity with the trusted per-report method across mixed association sources.
        gate_report = self._create_report()
        artefact_report = self._create_report()
        empty_report = self._create_report()
        gate_task = self._new_task()
        artefact_task = self._new_task()
        record_implementation_task(team_id=self.team.id, report_id=str(gate_report.id), task_id=str(gate_task.id))
        append_task_run_artefact(
            team_id=self.team.id,
            report_id=str(artefact_report.id),
            product="signals",
            type="implementation",
            task_id=str(artefact_task.id),
        )

        report_ids = [str(gate_report.id), str(artefact_report.id), str(empty_report.id)]
        batched = SignalReport.associated_task_runs_for_reports(
            report_ids=report_ids, product="signals", type="implementation"
        )

        for report_id in report_ids:
            per_report = SignalReport.associated_task_runs(
                report_id=report_id, product="signals", type="implementation"
            )
            assert batched.get(report_id, []) == per_report

    def test_respects_product_and_type_filters(self):
        report = self._create_report()
        impl_task = self._new_task()
        other_task = self._new_task()
        append_task_run_artefact(
            team_id=self.team.id,
            report_id=str(report.id),
            product="signals",
            type="implementation",
            task_id=str(impl_task.id),
        )
        append_task_run_artefact(
            team_id=self.team.id,
            report_id=str(report.id),
            product="signals",
            type="investigation",
            task_id=str(other_task.id),
        )

        result = SignalReport.associated_task_runs_for_reports(
            report_ids=[str(report.id)], product="signals", type="implementation"
        )

        assert [run.task_id for run in result[str(report.id)]] == [str(impl_task.id)]

    def test_scopes_by_team_id(self):
        report = self._create_report()
        task = self._new_task()
        record_implementation_task(team_id=self.team.id, report_id=str(report.id), task_id=str(task.id))

        other_team = Team.objects.create(organization=self.organization, name="Other team")
        assert SignalReport.associated_task_runs_for_reports(report_ids=[str(report.id)], team_id=other_team.id) == {}
        assert str(report.id) in SignalReport.associated_task_runs_for_reports(
            report_ids=[str(report.id)], team_id=self.team.id
        )


class TestSignalReportSuppressionAPI(APIBaseTest):
    @parameterized.expand(
        [
            (f"{bulk}_{case}", bulk, case)
            for bulk in (False, True)
            for case in ("none", "terminal", "expired", "agent", "metric", "mixed", "child_agent")
        ]
    )
    def test_manual_completion_uses_attempt_service(self, _name: str, bulk: bool, case: str) -> None:
        team = (
            Team.objects.create(organization=self.organization, parent_team=self.team, name="Verification environment")
            if case == "child_agent"
            else self.team
        )
        report = SignalReport.objects.create(team=team, status=SignalReport.Status.READY, title="Verify the fix")
        check = None
        if case != "none":
            check = SignalReportCheck.objects.for_team(team.id).create(
                team_id=team.id,
                report=report,
                title="Outcome remains healthy",
                kind=SignalReportCheck.Kind.METRIC_THRESHOLD if case == "metric" else SignalReportCheck.Kind.AGENT,
                config={},
                soak_minutes=0 if case == "agent" else None,
                status=SignalReportCheck.Status.PASSED if case == "terminal" else SignalReportCheck.Status.ACTIVE,
                next_run_at=timezone.now(),
                expires_at=timezone.now() + timedelta(days=-1 if case == "expired" else 30),
                last_outcome="pass",
                measurement_start_at=timezone.now() - timedelta(days=3),
            )
        applicable_ids = {str(check.id)} if check is not None else set()
        if case == "mixed":
            metric = SignalReportCheck.objects.for_team(team.id).create(
                team_id=team.id,
                report=report,
                title="Measure the fix",
                next_run_at=timezone.now(),
                kind=SignalReportCheck.Kind.METRIC_THRESHOLD,
                config={},
                soak_minutes=None,
                status=SignalReportCheck.Status.PENDING,
                expires_at=timezone.now() + timedelta(days=30),
            )
            applicable_ids.add(str(metric.id))
        url = (
            f"/api/projects/{team.id}/signals/reports/bulk-state/"
            if bulk
            else f"/api/projects/{team.id}/signals/reports/{report.id}/state/"
        )
        body = {"state": "monitoring", **({"ids": [str(report.id)]} if bulk else {})}
        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=True):
            response = self.client.post(url, body, format="json")
            assert response.status_code == status.HTTP_200_OK, response.json()
            report.refresh_from_db()
            expected_status = (
                SignalReport.Status.MONITORING
                if case in {"agent", "metric", "mixed", "child_agent"}
                else SignalReport.Status.RESOLVED
            )
            result = response.json()["results"][0] if bulk else response.json()
            assert result["status"] == expected_status
            if bulk:
                assert result["outcome"] == "transitioned"
            attempt = current_monitoring_attempt(report)
            if case in {"agent", "metric", "mixed", "child_agent"}:
                assert report.status == SignalReport.Status.MONITORING
                assert attempt is not None and check is not None
                assert set(attempt.check_versions) == applicable_ids
                assert attempt.team_id == team.id
                check.refresh_from_db()
                assert check.last_outcome is None
                assert check.measurement_start_at is None
                assert self.client.post(url, body, format="json").status_code == status.HTTP_200_OK
                repeated_attempt = current_monitoring_attempt(report)
                assert repeated_attempt is not None and repeated_attempt.id == attempt.id
                for target in ("suppressed", "potential"):
                    assert (
                        self.client.post(url, {**body, "state": target}, format="json").status_code
                        == status.HTTP_200_OK
                    )
                report.refresh_from_db()
                restored_attempt = current_monitoring_attempt(report)
                assert restored_attempt is not None and restored_attempt.id == attempt.id
                assert report.monitoring_started_at == attempt.monitoring_started_at
                reopened = self.client.post(url, {**body, "state": "ready"}, format="json")
                assert reopened.status_code == status.HTTP_200_OK
                assert (reopened.json()["results"][0] if bulk else reopened.json())["status"] == "ready"
                report.refresh_from_db()
                assert report.status == SignalReport.Status.READY
                assert current_monitoring_attempt(report) is None
                assert self.client.post(url, body, format="json").status_code == status.HTTP_200_OK
                report.refresh_from_db()
                reopened_attempt = current_monitoring_attempt(report)
                assert reopened_attempt is not None and reopened_attempt.id != attempt.id
            else:
                assert report.status == SignalReport.Status.RESOLVED
                assert attempt is None
                assert report.monitoring_started_at is None
                if case == "expired":
                    assert check is not None
                    check.refresh_from_db()
                    assert check.status == SignalReportCheck.Status.EXPIRED

    @parameterized.expand(
        [
            (bulk, reason, 0)
            for bulk in (False, True)
            for reason in (None, "verified_manually", "no_action_needed", "already_fixed", "other")
        ]
        + [(bulk, "verified_manually", note_length) for bulk in (False, True) for note_length in (4000, 4001)]
    )
    def test_manual_monitoring_preserves_period_and_records_completion(
        self, bulk: bool, reason: str | None, note_length: int
    ) -> None:
        report = self._create_report()
        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=True):
            report.save(
                update_fields=report.transition_to(SignalReport.Status.MONITORING, monitoring_started_at=timezone.now())
            )
            original_start = report.monitoring_started_at
            for target in ("monitoring", "suppressed", "potential"):
                response = self.client.post(self._state_url(str(report.id)), {"state": target})
                assert response.status_code == status.HTTP_200_OK, response.json()
            report.refresh_from_db()
            assert report.status == SignalReport.Status.MONITORING
            assert report.monitoring_started_at == original_start
            checks = [
                SignalReportCheck.objects.for_team(self.team.id).create(
                    team_id=self.team.id,
                    report=report,
                    title="Check the synthetic fix",
                    kind=kind,
                    status=check_status,
                    config={},
                    expires_at=timezone.now() + timedelta(days=30),
                    next_run_at=timezone.now() + timedelta(hours=6),
                )
                for kind, check_status in [
                    (SignalReportCheck.Kind.AGENT, SignalReportCheck.Status.PENDING),
                    (SignalReportCheck.Kind.METRIC_THRESHOLD, SignalReportCheck.Status.ACTIVE),
                    (SignalReportCheck.Kind.AGENT, SignalReportCheck.Status.PASSED),
                ]
            ]
            url = (
                f"/api/projects/{self.team.id}/signals/reports/bulk-state/" if bulk else self._state_url(str(report.id))
            )
            body = {
                "state": "resolved",
                **({"ids": [str(report.id)]} if bulk else {}),
                **({"dismissal_reason": reason} if reason else {}),
                **({"dismissal_note": "x" * note_length} if note_length else {}),
            }
            finished = self.client.post(url, body, format="json")
            if note_length > 4000:
                assert finished.status_code == status.HTTP_400_BAD_REQUEST, finished.json()
                report.refresh_from_db()
                assert report.status == SignalReport.Status.MONITORING
                for check in checks:
                    check.refresh_from_db()
                assert [check.status for check in checks] == [
                    SignalReportCheck.Status.PENDING,
                    SignalReportCheck.Status.ACTIVE,
                    SignalReportCheck.Status.PASSED,
                ]
                assert not SignalReportArtefact.objects.filter(
                    report=report, type__in=["note", "check_cancelled"]
                ).exists()
                assert SignalReportArtefact.objects.filter(report=report, type="dismissal").count() == 1
                return
            assert finished.status_code == status.HTTP_200_OK, finished.json()
            report.refresh_from_db()
            assert report.status == SignalReport.Status.RESOLVED
            assert report.monitoring_started_at == original_start
            feedback = SignalReportArtefact.objects.filter(report=report, type="dismissal").latest("created_at")
            content = json.loads(feedback.content)
            assert content["state"] == "resolved"
            assert content["reason"] == reason
            assert content["note"] == ("x" * note_length if note_length else None)
            for check in checks:
                check.refresh_from_db()
            assert [check.status for check in checks] == [
                SignalReportCheck.Status.CANCELLED,
                SignalReportCheck.Status.CANCELLED,
                SignalReportCheck.Status.PASSED,
            ]
            cancellations = SignalReportArtefact.objects.filter(report=report, type="check_cancelled")
            assert cancellations.count() == 2
            assert set(cancellations.values_list("created_by_id", flat=True)) == {self.user.id}
            assert content["user_id"] == self.user.id
            assert feedback.created_by_id == self.user.id
            annotation = SignalReportArtefact.objects.get(report=report, type="note")
            assert annotation.created_by_id == self.user.id
            assert (
                json.loads(annotation.content)["note"]
                == "Monitoring stopped manually. Automatic verification and an evidence amendment were not performed."
            )
            assert self.client.post(url, body, format="json").status_code == status.HTTP_200_OK
            assert SignalReportArtefact.objects.filter(report=report, type="dismissal").count() == (3 if reason else 2)
            assert cancellations.count() == 2
            assert SignalReportArtefact.objects.filter(report=report, type="note").count() == 1

    @parameterized.expand([("disabled", False), ("unavailable", RuntimeError("flag service unavailable"))])
    def test_monitoring_entry_fails_closed_and_existing_rows_use_resolved_actions(
        self, _name: str, flag_result: bool | Exception
    ) -> None:
        report = self._create_report()
        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=True):
            report.save(
                update_fields=report.transition_to(SignalReport.Status.MONITORING, monitoring_started_at=timezone.now())
            )
        report.refresh_from_db()
        original_start = report.monitoring_started_at
        with patch(
            "products.signals.backend.report_content_gates.feature_enabled_or_false",
            return_value=False,
            side_effect=flag_result if isinstance(flag_result, Exception) else None,
        ):
            rejected = self.client.post(self._state_url(str(report.id)), {"state": "monitoring"})
            assert rejected.status_code == status.HTTP_409_CONFLICT
            verification = self.client.post(
                self._state_url(str(report.id)), {"state": "resolved", "dismissal_reason": "verified_manually"}
            )
            assert verification.status_code == status.HTTP_409_CONFLICT
            repeated = self.client.post(self._state_url(str(report.id)), {"state": "resolved"})
            assert repeated.status_code == status.HTTP_200_OK
            assert repeated.json()["status"] == "resolved"
            assert repeated.json()["work_state"] == "done"
            assert "monitoring_started_at" not in repeated.json()
            for target, expected in [
                ("suppressed", "suppressed"),
                ("potential", "resolved"),
                ("potential", "potential"),
            ]:
                response = self.client.post(self._state_url(str(report.id)), {"state": target})
                assert response.status_code == status.HTTP_200_OK, response.json()
                assert response.json()["status"] == expected
            report.refresh_from_db()
            assert report.monitoring_started_at is None
        assert original_start is not None

    def test_manual_verification_skips_reports_without_a_monitoring_period_in_bulk(self) -> None:
        monitoring = self._create_report()
        ready = self._create_report()
        unrelated_check = SignalReportCheck.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            report=ready,
            title="Keep another report's check",
            kind=SignalReportCheck.Kind.AGENT,
            status=SignalReportCheck.Status.PENDING,
            config={},
            expires_at=timezone.now() + timedelta(days=30),
            next_run_at=timezone.now() + timedelta(hours=6),
        )
        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=True):
            monitoring.save(
                update_fields=monitoring.transition_to(
                    SignalReport.Status.MONITORING, monitoring_started_at=timezone.now()
                )
            )
            response = self.client.post(
                f"/api/projects/{self.team.id}/signals/reports/bulk-state/",
                {
                    "ids": [str(monitoring.id), str(ready.id)],
                    "state": "resolved",
                    "dismissal_reason": "verified_manually",
                },
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert {row["id"]: row["outcome"] for row in response.json()["results"]} == {
            str(monitoring.id): "transitioned",
            str(ready.id): "skipped",
        }
        ready.refresh_from_db()
        unrelated_check.refresh_from_db()
        assert ready.status == SignalReport.Status.READY
        assert unrelated_check.status == SignalReportCheck.Status.PENDING
        assert not SignalReportArtefact.objects.filter(report=ready, type="dismissal").exists()

    def _state_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/state/"

    @parameterized.expand(
        [
            ("inbox_read", ["inbox:read"], status.HTTP_200_OK, status.HTTP_403_FORBIDDEN, False, set()),
            ("inbox_write", ["inbox:write"], status.HTTP_200_OK, status.HTTP_200_OK, False, set()),
            ("inbox_and_task", ["inbox:write", "task:write"], status.HTTP_200_OK, status.HTTP_200_OK, True, set()),
            (
                "legacy_task_write",
                ["task:write"],
                status.HTTP_200_OK,
                status.HTTP_200_OK,
                True,
                {"inbox:read", "inbox:write"},
            ),
            ("legacy_task_read", ["task:read"], status.HTTP_200_OK, status.HTTP_403_FORBIDDEN, False, {"inbox:read"}),
            ("unrelated", ["insight:read"], status.HTTP_403_FORBIDDEN, status.HTTP_403_FORBIDDEN, False, set()),
        ]
    )
    def test_report_endpoints_require_inbox_scopes(
        self,
        _name: str,
        scopes: list[str],
        list_status: int,
        state_status: int,
        can_edit: bool,
        fallback_scopes: set[str],
    ) -> None:
        cache.clear()
        report = self._create_report()
        api_key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        with patch("posthog.permissions.posthoganalytics.capture") as capture:
            listed = self.client.get(f"/api/projects/{self.team.id}/signals/reports/")
            edited = self.client.patch(
                f"/api/projects/{self.team.id}/signals/reports/{report.id}/", {"title": "Edited"}, format="json"
            )
            changed = self.client.post(self._state_url(str(report.id)), {"state": "suppressed"})
            for_me = self.client.get(f"/api/projects/{self.team.id}/signals/reports/for_me/")
            bulk_claimed = self.client.post(
                f"/api/projects/{self.team.id}/signals/reports/bulk_claim/", {"ids": [str(report.id)]}, format="json"
            )

        assert listed.status_code == list_status
        assert changed.status_code == state_status
        assert bulk_claimed.status_code == state_status, bulk_claimed.content
        # The ranking flag is off here, so a request that passes the scope check gets a 404.
        assert for_me.status_code == (status.HTTP_404_NOT_FOUND if list_status == status.HTTP_200_OK else list_status)
        assert edited.status_code == (status.HTTP_200_OK if can_edit else status.HTTP_403_FORBIDDEN), edited.content
        if state_status == status.HTTP_403_FORBIDDEN:
            assert "inbox:write" in changed.json()["detail"]
        assert {
            call.kwargs["properties"]["required_scope"]
            for call in capture.call_args_list
            if call.kwargs["event"] == "api scope fallback used"
        } == fallback_scopes

    @parameterized.expand([("wrong_assignee", True), ("analysis_wrong", False)])
    def test_a_wrong_assignee_dismissal_also_removes_the_caller_with_a_reason(self, reason: str, removed: bool) -> None:
        report = self._create_report()
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
            content=json.dumps([{"user_uuid": str(self.user.uuid)}, {"github_login": "teammate"}]),
        )

        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps(
                {"state": "suppressed", "dismissal_reason": reason, "dismissal_note": "The payments team owns this."}
            ),
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_200_OK
        latest = SignalReportArtefact.latest_content(
            team_id=self.team.id, report_id=str(report.id), model=SuggestedReviewers
        )
        assert latest is not None
        assert (str(self.user.uuid) in {entry.user_uuid for entry in latest.root}) == (not removed)
        # Research reads the reviewer corrections, never the dismissal note, so the verdict has to land there.
        corrections = _recent_reviewer_corrections(self.team)["corrections"]
        assert [(row["removal_reason"], row["removal_reason_reviewers"]) for row in corrections] == (
            [("wrong_area", [str(self.user.uuid)])] if removed else []
        )

    def test_a_bulk_wrong_assignee_dismissal_removes_the_caller_without_per_report_notes(self) -> None:
        named = self._create_report()
        unnamed = self._create_report()
        for report, reviewers in (
            (named, [{"user_uuid": str(self.user.uuid)}, {"github_login": "teammate"}]),
            (unnamed, [{"github_login": "teammate"}]),
        ):
            SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
                content=json.dumps(reviewers),
            )

        with patch("products.signals.backend.views.forward_reviewer_correction_note") as forward:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"/api/projects/{self.team.id}/signals/reports/bulk-state/",
                    data=json.dumps(
                        {
                            "ids": [str(named.id), str(unnamed.id)],
                            "state": "suppressed",
                            "dismissal_reason": "wrong_assignee",
                        }
                    ),
                    content_type="application/json",
                )

        assert response.status_code == status.HTTP_200_OK
        # Research gets one correction per report that named the caller. Scouts get the batch's one dismissal
        # note, so a bulk request must not add a correction note per report on top of it.
        assert [row["report_id"] for row in _recent_reviewer_corrections(self.team)["corrections"]] == [str(named.id)]
        forward.assert_not_called()

    def test_a_failed_wrong_assignee_removal_does_not_fail_the_committed_dismissal(self) -> None:
        report = self._create_report()
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
            content=json.dumps([{"user_uuid": str(self.user.uuid)}]),
        )

        with patch(
            "products.signals.backend.views.remove_suggested_reviewer", side_effect=OperationalError("lock timeout")
        ):
            response = self.client.post(
                self._state_url(str(report.id)),
                data=json.dumps({"state": "suppressed", "dismissal_reason": "wrong_assignee"}),
                content_type="application/json",
            )

        assert response.status_code == status.HTTP_200_OK
        report.refresh_from_db()
        assert report.status == SignalReport.Status.SUPPRESSED

    @parameterized.expand([("already_fixed",), ("fixed_outside_posthog",), ("pr_merged",)])
    def test_fixed_reason_cannot_snooze_a_report(self, reason):
        report = self._create_report()
        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "potential", "dismissal_reason": reason}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        report.refresh_from_db()
        assert report.status == SignalReport.Status.READY

    def _create_report(self, report_status=SignalReport.Status.READY) -> SignalReport:
        return SignalReport.objects.create(
            team=self.team,
            status=report_status,
            title="Test report",
            summary="Test summary",
        )

    @parameterized.expand(
        [
            (
                "suppress_without_feedback_records_empty_dismissal",
                {"state": "suppressed"},
                SignalReport.Status.SUPPRESSED,
                None,
                None,
            ),
            (
                "suppress_with_reason_and_note",
                {
                    "state": "suppressed",
                    "dismissal_reason": "wontfix_intentional",
                    "dismissal_note": "this is intentional behavior, see RFC-123",
                },
                SignalReport.Status.SUPPRESSED,
                "wontfix_intentional",
                "this is intentional behavior, see RFC-123",
            ),
            (
                "suppress_with_only_note",
                {"state": "suppressed", "dismissal_note": "free-form note"},
                SignalReport.Status.SUPPRESSED,
                None,
                "free-form note",
            ),
            (
                "suppress_with_other_reason",
                {"state": "suppressed", "dismissal_reason": "other", "dismissal_note": "edge case"},
                SignalReport.Status.SUPPRESSED,
                "other",
                "edge case",
            ),
            (
                "suppress_with_wrong_assignee",
                {"state": "suppressed", "dismissal_reason": "wrong_assignee"},
                SignalReport.Status.SUPPRESSED,
                "wrong_assignee",
                None,
            ),
            (
                "snooze_with_reason_and_note",
                {
                    "state": "potential",
                    "dismissal_reason": "wontfix_irrelevant",
                    "dismissal_note": "snoozing for now",
                },
                SignalReport.Status.POTENTIAL,
                "wontfix_irrelevant",
                "snoozing for now",
            ),
            # wrong_repo without a correction, on a report with no repo_selection artefact:
            # the selected-repository denormalization degrades to null instead of failing.
            (
                "suppress_with_wrong_repo_no_correction",
                {"state": "suppressed", "dismissal_reason": "wrong_repo", "dismissal_note": "not this codebase"},
                SignalReport.Status.SUPPRESSED,
                "wrong_repo",
                "not this codebase",
            ),
            (
                "resolve_with_reason_and_note",
                {
                    "state": "resolved",
                    "dismissal_reason": "already_fixed",
                    "dismissal_note": "shipped a fix by hand",
                },
                SignalReport.Status.RESOLVED,
                "already_fixed",
                "shipped a fix by hand",
            ),
            (
                "resolve_no_action_needed",
                {"state": "resolved", "dismissal_reason": "no_action_needed", "dismissal_note": "Reviewed the finding"},
                SignalReport.Status.RESOLVED,
                "no_action_needed",
                "Reviewed the finding",
            ),
        ]
    )
    def test_state_transition_with_dismissal(self, _name, body, expected_final_status, expected_reason, expected_note):
        report = self._create_report()
        response = self.client.post(
            self._state_url(str(report.id)), data=json.dumps(body), content_type="application/json"
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        report.refresh_from_db()
        assert report.status == expected_final_status

        # The response serializes the report after the dismissal artefact is written, so it must
        # reflect the just-saved reason/note — not a stale prefetch evaluated before the write.
        assert response.json()["dismissal_reason"] == expected_reason
        assert response.json()["dismissal_note"] == expected_note

        artefacts = list(
            SignalReportArtefact.objects.filter(report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL)
        )
        assert len(artefacts) == 1
        content = json.loads(artefacts[0].content)
        assert content["state"] == body["state"]
        assert content["reason"] == expected_reason
        assert content["note"] == expected_note
        assert content["user_id"] == self.user.id
        assert content["user_uuid"] == str(self.user.uuid)

    @parameterized.expand(
        [
            ("resolve_with_reason", {"state": "resolved", "dismissal_reason": "already_fixed"}, "already_fixed"),
            (
                "resolve_fixed_outside_posthog",
                {"state": "resolved", "dismissal_reason": "fixed_outside_posthog"},
                "fixed_outside_posthog",
            ),
            ("resolve_pr_merged", {"state": "resolved", "dismissal_reason": "pr_merged"}, "pr_merged"),
            (
                "resolve_no_action_needed",
                {"state": "resolved", "dismissal_reason": "no_action_needed"},
                "no_action_needed",
            ),
            # A resolve carrying no feedback must not pick a reason up from anywhere.
            ("resolve_without_reason", {"state": "resolved"}, None),
        ]
    )
    def test_resolve_feedback_reaches_the_status_change_label(self, _name, body, expected_reason):
        # The state API writes the dismissal artefact, but the label stream is produced by a separate
        # post_save receiver — feedback that never reaches the label is invisible to inbox ranking.
        report = self._create_report()
        with patch("products.signals.backend.receivers.posthoganalytics.capture") as mock_capture:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    self._state_url(str(report.id)), data=json.dumps(body), content_type="application/json"
                )
        assert response.status_code == status.HTTP_200_OK, response.json()

        label = next(
            call.kwargs
            for call in mock_capture.call_args_list
            if call.kwargs["event"] == "signal_report_status_changed"
        )
        assert label["properties"]["status"] == SignalReport.Status.RESOLVED
        assert label["properties"]["dismissal_reason"] == expected_reason

    def test_resolve_via_state_api_closes_the_open_implementation_pr(self):
        # The inbox PR is superseded by a fix that landed elsewhere, so the receiver must close it
        # with the resolve-specific comment rather than leave it open.
        report = self._create_report()
        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    self._state_url(str(report.id)),
                    data=json.dumps({"state": "resolved", "dismissal_reason": "fixed_outside_posthog"}),
                    content_type="application/json",
                )
        assert response.status_code == status.HTTP_200_OK, response.json()
        # The caller rides along so the comment on the PR can name who resolved the report.
        mock_task.delay.assert_called_once_with(
            report_id=str(report.id), team_id=self.team.id, reason="resolved", actor_user_id=self.user.id
        )

    def test_state_transition_response_includes_source_products(self):
        report = self._create_report()

        with patch(
            "products.signals.backend.views.fetch_source_products_for_reports",
            return_value={str(report.id): ReportSignalMeta(source_products=["zendesk"], scout_name=None)},
        ):
            response = self.client.post(
                self._state_url(str(report.id)),
                data=json.dumps({"state": "suppressed"}),
                content_type="application/json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["source_products"] == ["zendesk"]

    def test_state_transition_resilient_to_clickhouse_failure(self):
        # A ClickHouse hiccup during best-effort enrichment must not 500 an already-committed
        # state change — the transition is persisted and the response degrades to empty.
        report = self._create_report()

        with patch(
            "products.signals.backend.views.fetch_source_products_for_reports",
            side_effect=Exception("clickhouse timeout"),
        ):
            response = self.client.post(
                self._state_url(str(report.id)),
                data=json.dumps({"state": "suppressed"}),
                content_type="application/json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["source_products"] == []
        report.refresh_from_db()
        assert report.status == SignalReport.Status.SUPPRESSED

    @parameterized.expand(
        [
            (
                "oversized_dismissal_note",
                {"state": "suppressed", "dismissal_reason": "other", "dismissal_note": "x" * 4001},
            ),
            # Reason codes are now constrained to the canonical inbox set, so invented codes are rejected.
            (
                "non_canonical_dismissal_reason",
                {"state": "suppressed", "dismissal_reason": "some_brand_new_code"},
            ),
            (
                "corrected_repository_without_wrong_repo_reason",
                {"state": "suppressed", "dismissal_reason": "other", "corrected_repository": "acme/checkout"},
            ),
            (
                "malformed_corrected_repository",
                {"state": "suppressed", "dismissal_reason": "wrong_repo", "corrected_repository": "not-a-repo"},
            ),
        ]
    )
    def test_state_transition_rejects_invalid_dismissal(self, _name, body):
        report = self._create_report()
        response = self.client.post(
            self._state_url(str(report.id)), data=json.dumps(body), content_type="application/json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalReportArtefact.objects.filter(
            report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL
        ).exists()

    @parameterized.expand(
        [
            # A connected correction becomes the report's newest repo_selection artefact, so the
            # next research run targets it. Without a usable correction (unconnected, or none
            # named) the selection is cleared instead: research reuses the newest selection
            # whenever it names a repository, so leaving the rejected pick in place would send a
            # restored report straight back to the repository the reviewer just rejected.
            ("connected_repo_appends_corrected_selection", "Acme/Checkout", True, "acme/checkout"),
            ("unconnected_repo_clears_selection", "Acme/Checkout", False, None),
            ("no_correction_clears_selection", None, False, None),
        ]
    )
    def test_wrong_repo_dismissal_rewrites_selection(self, _name, corrected, corrected_connected, expected_repository):
        report = self._create_report()
        SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=RepoSelectionResult(repository="acme/website", reason="initial pick"),
            attribution=ArtefactAttribution.system(),
        )
        connected = ["acme/website", "acme/checkout"] if corrected_connected else ["acme/website"]
        payload = {
            "state": "suppressed",
            "dismissal_reason": "wrong_repo",
            "dismissal_note": "belongs in checkout",
        }
        if corrected is not None:
            # Mixed case on purpose: the API normalizes to the lowercase form used
            # by candidate lists and the connected-repos check.
            payload["corrected_repository"] = corrected
        with patch(
            "products.tasks.backend.facade.repo_selection.list_team_connected_repositories",
            return_value=connected,
        ):
            response = self.client.post(
                self._state_url(str(report.id)),
                data=json.dumps(payload),
                content_type="application/json",
            )
        assert response.status_code == status.HTTP_200_OK, response.json()

        dismissal = SignalReportArtefact.objects.get(report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL)
        content = json.loads(dismissal.content)
        assert content["reason"] == "wrong_repo"
        assert content["selected_repository"] == "acme/website"
        assert content["corrected_repository"] == ("acme/checkout" if corrected else None)

        selections = list(
            SignalReportArtefact.objects.filter(
                report=report, type=SignalReportArtefact.ArtefactType.REPO_SELECTION
            ).order_by("created_at")
        )
        assert len(selections) == 2
        latest = json.loads(selections[-1].content)
        assert latest["repository"] == expected_repository
        assert selections[-1].created_by_id == self.user.id
        # Neither a correction nor a clear signals PR intent, so autostart must stay off.
        assert latest["autostart_eligible"] is False

    def test_wrong_repo_dismissal_survives_an_oversized_persisted_selection(self):
        # A repo_selection artefact is writable through the generic artefacts API, whose only check
        # is the (length-unconstrained) RepoSelectionResult schema, while Dismissal caps this field.
        # An over-long persisted repository must degrade to unknown, not fail the whole dismissal —
        # a 500 here rolls the transition back, so every retry would fail and block the dismissal.
        report = self._create_report()
        oversized = "acme/" + "z" * 600
        SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=RepoSelectionResult(repository=oversized, reason="oversized junk"),
            attribution=ArtefactAttribution.system(),
        )

        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "suppressed", "dismissal_reason": "wrong_repo"}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        report.refresh_from_db()
        assert report.status == SignalReport.Status.SUPPRESSED

        dismissal = SignalReportArtefact.objects.get(report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL)
        assert json.loads(dismissal.content)["selected_repository"] is None

        # The rejected pick is still cleared, so a restore re-selects instead of reusing the junk.
        selections = list(
            SignalReportArtefact.objects.filter(
                report=report, type=SignalReportArtefact.ArtefactType.REPO_SELECTION
            ).order_by("created_at")
        )
        assert json.loads(selections[-1].content)["repository"] is None

    def test_repeat_wrong_repo_dismissal_does_not_record_the_correction_as_the_rejected_repo(self):
        # The first dismissal makes the correction the report's newest selection, so the repeat reads
        # it back as the "selected" repository. Recorded as-is, the pair says the reviewer rejected the
        # repository they named, which tells scouts to avoid the correction and renders a
        # self-contradictory lesson into the selection prompt.
        report = self._create_report()
        SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=RepoSelectionResult(repository="acme/website", reason="initial pick"),
            attribution=ArtefactAttribution.system(),
        )
        payload = json.dumps(
            {
                "state": "suppressed",
                "dismissal_reason": "wrong_repo",
                "corrected_repository": "acme/checkout",
            }
        )

        with patch(
            "products.tasks.backend.facade.repo_selection.list_team_connected_repositories",
            return_value=["acme/website", "acme/checkout"],
        ):
            for _ in range(2):
                response = self.client.post(
                    self._state_url(str(report.id)), data=payload, content_type="application/json"
                )
                assert response.status_code == status.HTTP_200_OK, response.json()

        dismissals = list(
            SignalReportArtefact.objects.filter(
                report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL
            ).order_by("created_at")
        )
        assert len(dismissals) == 2
        first = json.loads(dismissals[0].content)
        assert (first["selected_repository"], first["corrected_repository"]) == ("acme/website", "acme/checkout")
        repeat = json.loads(dismissals[1].content)
        assert (repeat["selected_repository"], repeat["corrected_repository"]) == (None, "acme/checkout")

    def test_rejects_unknown_state(self):
        report = self._create_report()
        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "candidate"}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("ready", SignalReport.Status.READY),
            ("pending_input", SignalReport.Status.PENDING_INPUT),
            ("failed", SignalReport.Status.FAILED),
        ]
    )
    def test_snooze_for_delays_repromotion(self, _name, initial_status):
        report = SignalReport.objects.create(
            team=self.team, status=initial_status, title="t", summary="s", signal_count=5
        )
        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "potential", "snooze_for": 10}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        report.refresh_from_db()
        assert report.status == SignalReport.Status.POTENTIAL
        assert report.signals_at_run == 15

    @parameterized.expand(
        [
            ("snooze", {"snooze_for": 1}, status.HTTP_409_CONFLICT),
            (
                "dismissal",
                {"snooze_for": 1, "dismissal_reason": "already_fixed", "dismissal_note": "Fixed"},
                status.HTTP_400_BAD_REQUEST,
            ),
            ("feedback", {"dismissal_reason": "already_fixed"}, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_pause_does_not_restore_an_archived_report(self, _name, pause_input, expected_status):
        report = self._create_report()
        response = self.client.post(
            self._state_url(str(report.id)), data=json.dumps({"state": "suppressed"}), content_type="application/json"
        )
        assert response.status_code == status.HTTP_200_OK

        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "potential", **pause_input}),
            content_type="application/json",
        )

        assert response.status_code == expected_status
        report.refresh_from_db()
        assert report.status == SignalReport.Status.SUPPRESSED
        assert report.status_before_suppression == SignalReport.Status.READY
        dismissal = report.artefacts.get(type=SignalReportArtefact.ArtefactType.DISMISSAL)
        assert json.loads(dismissal.content)["reason"] is None
        assert json.loads(dismissal.content)["note"] is None

    @parameterized.expand([("zero", 0), ("negative", -1), ("too_large", 100_001)])
    def test_snooze_for_out_of_bounds_rejected(self, _name, snooze_for):
        report = self._create_report()
        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "potential", "snooze_for": snooze_for}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        report.refresh_from_db()
        assert report.status == SignalReport.Status.READY

    def test_internal_transition_kwargs_are_not_injectable(self):
        # Callers must not be able to reach internal transition_to kwargs through the body.
        report = SignalReport.objects.create(
            team=self.team, status=SignalReport.Status.READY, title="t", summary="s", signal_count=5, total_weight=9.0
        )
        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps(
                {
                    "state": "potential",
                    "reset_weight": True,
                    "error": "injected",
                    "signals_at_run_increment": 999,
                    "monitoring_started_at": "2000-01-01T00:00:00Z",
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        report.refresh_from_db()
        assert report.status == SignalReport.Status.POTENTIAL
        # None of the injected kwargs took effect.
        assert report.total_weight == 9.0
        assert report.error is None
        assert report.signals_at_run == 0
        assert report.monitoring_started_at is None

    def test_can_reopen_suppressed_report(self):
        report = self._create_report(report_status=SignalReport.Status.SUPPRESSED)
        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "potential"}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        report.refresh_from_db()
        assert report.status == SignalReport.Status.POTENTIAL

    @parameterized.expand(
        [
            # A detail view that lags the server (the PR was closed on GitHub first) re-sends the
            # verdict the report already holds; the feedback on that click must not be lost.
            ("dismiss", "suppressed", SignalReport.Status.SUPPRESSED, SignalReport.Status.READY),
            ("resolve", "resolved", SignalReport.Status.RESOLVED, None),
        ]
    )
    def test_repeating_a_verdict_the_report_already_holds_records_the_feedback(
        self, _name, target, current_status, prior_status
    ):
        report = self._create_report(report_status=current_status)
        if prior_status is not None:
            report.status_before_suppression = prior_status
            report.save(update_fields=["status_before_suppression"])

        with (
            patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_close_pr,
            patch("products.signals.backend.receivers.posthoganalytics.capture") as mock_capture,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                self._state_url(str(report.id)),
                data=json.dumps(
                    {"state": target, "dismissal_reason": "report_unclear", "dismissal_note": "still can't see it"}
                ),
                content_type="application/json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["dismissal_reason"] == "report_unclear"
        assert response.json()["dismissal_note"] == "still can't see it"

        report.refresh_from_db()
        assert report.status == current_status
        assert report.status_before_suppression == prior_status

        dismissal = SignalReportArtefact.objects.get(report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL)
        content = json.loads(dismissal.content)
        assert content["reason"] == "report_unclear"
        assert content["note"] == "still can't see it"
        assert content["user_id"] == self.user.id
        mock_close_pr.delay.assert_not_called()

        status_events = [
            call.kwargs["properties"]
            for call in mock_capture.call_args_list
            if call.kwargs.get("event") == "signal_report_status_changed"
        ]
        assert len(status_events) == 1
        assert status_events[0]["report_id"] == str(report.id)
        assert status_events[0]["previous_status"] == current_status
        assert status_events[0]["status"] == current_status
        assert status_events[0]["dismissal_reason"] == "report_unclear"
        assert status_events[0]["reason_added"] is True

    def test_repeating_a_verdict_without_feedback_is_a_no_op_success(self):
        report = self._create_report(report_status=SignalReport.Status.SUPPRESSED)
        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "suppressed"}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        report.refresh_from_db()
        assert report.status == SignalReport.Status.SUPPRESSED
        assert not SignalReportArtefact.objects.filter(
            report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL
        ).exists()

    def test_suppression_without_feedback_replaces_the_previous_fixed_reason(self):
        from products.signals.backend.recurrence import fixed_dismissal_at

        report = self._create_report(report_status=SignalReport.Status.READY)
        for payload in (
            {"state": "suppressed", "dismissal_reason": "already_fixed"},
            {"state": "potential"},
            {"state": "suppressed"},
        ):
            response = self.client.post(
                self._state_url(str(report.id)), data=json.dumps(payload), content_type="application/json"
            )
            assert response.status_code == status.HTTP_200_OK, response.json()

        report.refresh_from_db()
        assert report.status == SignalReport.Status.SUPPRESSED
        assert fixed_dismissal_at(report) is None
        assert response.json()["dismissal_reason"] is None

    def test_restoring_a_report_already_in_the_inbox_is_still_refused(self):
        report = self._create_report(report_status=SignalReport.Status.POTENTIAL)
        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "potential"}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_409_CONFLICT, response.json()

    @parameterized.expand(
        [
            # initial status, status before suppression, expected HTTP code, expected status after.
            # Resolve is allowed only from a researched status, or from an archive that holds a
            # researched report; every other status keeps returning 409 (the model state machine is
            # not loosened).
            ("ready", SignalReport.Status.READY, None, status.HTTP_200_OK, SignalReport.Status.RESOLVED),
            (
                "pending_input",
                SignalReport.Status.PENDING_INPUT,
                None,
                status.HTTP_200_OK,
                SignalReport.Status.RESOLVED,
            ),
            # A run that died in processing still describes real work, so whoever fixed it records a
            # resolve instead of a dismissal (which used to make the report a recurrence sink).
            ("failed", SignalReport.Status.FAILED, None, status.HTTP_200_OK, SignalReport.Status.RESOLVED),
            (
                "suppressed_from_ready",
                SignalReport.Status.SUPPRESSED,
                SignalReport.Status.READY,
                status.HTTP_200_OK,
                SignalReport.Status.RESOLVED,
            ),
            # Archived before it was ever researched: resolving would land it in RESOLVED with no
            # title or summary, so the archive can't launder an unresearched report to resolved.
            (
                "suppressed_from_candidate",
                SignalReport.Status.SUPPRESSED,
                SignalReport.Status.CANDIDATE,
                status.HTTP_409_CONFLICT,
                SignalReport.Status.SUPPRESSED,
            ),
            (
                "suppressed_without_prior_status",
                SignalReport.Status.SUPPRESSED,
                None,
                status.HTTP_409_CONFLICT,
                SignalReport.Status.SUPPRESSED,
            ),
            # A failed report resolves directly, so the archive grants it nothing new — and the
            # archive is the only place a report dismissed as fixed can be reached from.
            (
                "suppressed_from_failed",
                SignalReport.Status.SUPPRESSED,
                SignalReport.Status.FAILED,
                status.HTTP_200_OK,
                SignalReport.Status.RESOLVED,
            ),
            (
                "suppressed_from_pending_input",
                SignalReport.Status.SUPPRESSED,
                SignalReport.Status.PENDING_INPUT,
                status.HTTP_200_OK,
                SignalReport.Status.RESOLVED,
            ),
            ("candidate", SignalReport.Status.CANDIDATE, None, status.HTTP_409_CONFLICT, SignalReport.Status.CANDIDATE),
            (
                "in_progress",
                SignalReport.Status.IN_PROGRESS,
                None,
                status.HTTP_409_CONFLICT,
                SignalReport.Status.IN_PROGRESS,
            ),
            ("potential", SignalReport.Status.POTENTIAL, None, status.HTTP_409_CONFLICT, SignalReport.Status.POTENTIAL),
        ]
    )
    def test_resolve_state_transition_by_status(
        self, _name, initial_status, prior_status, expected_code, expected_status
    ):
        report = self._create_report(report_status=initial_status)
        if prior_status is not None:
            report.status_before_suppression = prior_status
            report.save(update_fields=["status_before_suppression"])
        response = self.client.post(
            self._state_url(str(report.id)),
            data=json.dumps({"state": "resolved"}),
            content_type="application/json",
        )
        assert response.status_code == expected_code, response.json()
        report.refresh_from_db()
        assert report.status == expected_status

    @parameterized.expand(
        [
            ("closed", SignalReport.Status.CLOSED, False, status.HTTP_200_OK, SignalReport.Status.READY),
            ("refunded_closed", SignalReport.Status.CLOSED, True, status.HTTP_409_CONFLICT, SignalReport.Status.CLOSED),
            ("resolved", SignalReport.Status.RESOLVED, False, status.HTTP_409_CONFLICT, SignalReport.Status.RESOLVED),
            (
                "monitoring_with_rollout_disabled",
                SignalReport.Status.MONITORING,
                False,
                status.HTTP_409_CONFLICT,
                SignalReport.Status.MONITORING,
            ),
        ]
    )
    def test_reopen_state_transition_by_status(self, _name, initial_status, refunded, expected_code, expected_status):
        report = self._create_report(report_status=initial_status)
        if refunded:
            _make_refund(report)
        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=False):
            response = self.client.post(self._state_url(str(report.id)), {"state": "ready"}, format="json")
        assert response.status_code == expected_code, response.json()
        report.refresh_from_db()
        assert report.status == expected_status

    @parameterized.expand(
        [
            # prior status before archiving, expected status after restore
            ("ready", SignalReport.Status.READY, SignalReport.Status.READY),
            ("pending_input", SignalReport.Status.PENDING_INPUT, SignalReport.Status.PENDING_INPUT),
            ("resolved", SignalReport.Status.RESOLVED, SignalReport.Status.RESOLVED),
            ("closed", SignalReport.Status.CLOSED, SignalReport.Status.CLOSED),
            ("failed", SignalReport.Status.FAILED, SignalReport.Status.FAILED),
            # In-flight / pre-research states have no live workflow, so restore re-enters the pipeline.
            ("potential", SignalReport.Status.POTENTIAL, SignalReport.Status.POTENTIAL),
            ("candidate", SignalReport.Status.CANDIDATE, SignalReport.Status.POTENTIAL),
            ("in_progress", SignalReport.Status.IN_PROGRESS, SignalReport.Status.POTENTIAL),
        ]
    )
    def test_restore_returns_report_to_pre_suppression_status(self, _name, prior_status, expected_restored_status):
        report = SignalReport.objects.create(team=self.team, status=prior_status, title="t", summary="s")

        suppress = self.client.post(
            self._state_url(str(report.id)), data=json.dumps({"state": "suppressed"}), content_type="application/json"
        )
        assert suppress.status_code == status.HTTP_200_OK, suppress.json()
        report.refresh_from_db()
        assert report.status == SignalReport.Status.SUPPRESSED
        assert report.status_before_suppression == prior_status

        restore = self.client.post(
            self._state_url(str(report.id)), data=json.dumps({"state": "potential"}), content_type="application/json"
        )
        assert restore.status_code == status.HTTP_200_OK, restore.json()
        report.refresh_from_db()
        assert report.status == expected_restored_status
        assert report.status_before_suppression is None

    def test_restore_preserves_title_and_summary(self):
        report = SignalReport.objects.create(
            team=self.team, status=SignalReport.Status.READY, title="Original title", summary="Original summary"
        )
        self.client.post(
            self._state_url(str(report.id)), data=json.dumps({"state": "suppressed"}), content_type="application/json"
        )
        self.client.post(
            self._state_url(str(report.id)), data=json.dumps({"state": "potential"}), content_type="application/json"
        )
        report.refresh_from_db()
        assert report.status == SignalReport.Status.READY
        assert report.title == "Original title"
        assert report.summary == "Original summary"


class TestSignalReportMergeAPI(APIBaseTest):
    def _merge_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/merge/"

    def _state_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/state/"

    def _report(self, *, team=None, report_status=SignalReport.Status.READY, **kwargs) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team,
            status=report_status,
            title=kwargs.pop("title", "A report"),
            summary=kwargs.pop("summary", "A summary"),
            **kwargs,
        )

    def _merge(self, survivor: SignalReport, *sources: SignalReport, reason: str | None = None):
        body: dict = {"source_report_ids": [str(source.id) for source in sources]}
        if reason is not None:
            body["reason"] = reason
        with self.captureOnCommitCallbacks(execute=False):
            return self.client.post(
                self._merge_url(str(survivor.id)), data=json.dumps(body), content_type="application/json"
            )

    def test_merge_moves_the_work_log_and_archives_the_source(self):
        survivor = self._report(signal_count=3, total_weight=1.5, corroboration_count=1, tags=["billing"])
        source = self._report(
            signal_count=2, total_weight=0.5, title="The twin", corroboration_count=4, tags=["api", "billing"]
        )
        SignalReportArtefact.add_log(
            team_id=self.team.id,
            report_id=str(source.id),
            content=NoteArtefact(note="research found the root cause"),
            attribution=ArtefactAttribution.system(),
        )
        SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(source.id),
            content=PriorityAssessment(priority=ReportPriority.P0, explanation="the source thought it urgent"),
            attribution=ArtefactAttribution.system(),
        )

        response = self._merge(survivor, source, reason="same support ticket")
        assert response.status_code == status.HTTP_200_OK, response.json()

        payload = response.json()
        assert payload["sources"] == [
            {"id": str(source.id), "artefacts_moved": 1, "signals_moved": 2, "released_claim": False}
        ]
        # The response renders the survivor as it stands after the merge, counters included.
        assert (payload["report"]["id"], payload["report"]["signal_count"]) == (str(survivor.id), 5)
        assert payload["report"]["tags"] == ["billing", "api"]

        survivor.refresh_from_db()
        source.refresh_from_db()
        assert survivor.signal_count == 5
        assert survivor.total_weight == pytest.approx(2.0)
        # Corroborations past the per-report note cap have no artefact rows, only this counter.
        assert survivor.corroboration_count == 5
        # The source keeps its counters as the record of what it collected.
        assert (source.signal_count, source.status) == (2, SignalReport.Status.SUPPRESSED)

        moved = SignalReportArtefact.objects.filter(report_id=survivor.id, type="note").values_list(
            "content", flat=True
        )
        assert any("root cause" in content for content in moved)
        # A status artefact is latest-wins, so moving it would override the survivor's own verdict.
        assert SignalReportArtefact.objects.filter(report_id=survivor.id, type="priority_judgment").count() == 0
        assert SignalReportArtefact.objects.filter(report_id=source.id, type="priority_judgment").count() == 1

        link = SignalReportArtefact.objects.get(report_id=source.id, type="report_link")
        parsed = ReportLink.model_validate_json(link.content)
        assert (parsed.kind, parsed.report_id, parsed.reason) == (
            ReportLinkKind.DUPLICATE_OF,
            str(survivor.id),
            "same support ticket",
        )
        dismissal = SignalReportArtefact.objects.get(report_id=source.id, type="dismissal")
        feedback = Dismissal.model_validate_json(dismissal.content)
        assert feedback.reason == MERGE_DISMISSAL_REASON
        assert feedback.state == "suppressed"

    def test_merge_moves_the_pull_request_so_the_dismissal_leaves_it_open(self):
        survivor = self._report()
        source = self._report()
        pr = SignalReportPullRequest.objects.create(
            team=self.team,
            repository="posthog/posthog",
            number=4242,
            url="https://github.com/PostHog/posthog/pull/4242",
        )
        artefact = SignalReportArtefact.add_log(
            team_id=self.team.id,
            report_id=str(source.id),
            content=PullRequestLink(url=pr.url),
            attribution=ArtefactAttribution.system(),
        )
        SignalReportArtefact.objects.filter(id=artefact.id).update(pull_request=pr)

        assert self._merge(survivor, source).status_code == status.HTTP_200_OK

        assert SignalReportArtefact.objects.get(id=artefact.id).report_id == survivor.id
        assert implementation_pr_needed_by_another_report(team_id=self.team.id, report_id=str(source.id), pr_url=pr.url)

    @parameterized.expand([("another_actor", False), ("the_caller", True)])
    def test_merge_releases_the_sources_claim_whoever_holds_it(self, _name, caller_owns):
        # Claim history stays on the source, so a claim left active there would make the survivor
        # look unclaimed while the work is still owned, and another actor could take it.
        survivor = self._report()
        source = self._report()
        if caller_owns:
            owner = self.user
        else:
            owner = User.objects.create_and_join(self.organization, "someone-else@posthog.com", None)
        create_claim(source, ArtefactAttribution.from_user(owner.id))

        response = self._merge(survivor, source)
        assert response.status_code == status.HTTP_200_OK, response.json()

        assert response.json()["sources"][0]["released_claim"] is True
        assert get_active_claim(team_id=self.team.id, report_id=str(source.id)) is None
        assert get_active_claim(team_id=self.team.id, report_id=str(survivor.id)) is None

    @parameterized.expand(
        [
            # A resolved report is terminal for new signals, so the sources' signals would land
            # somewhere the pipeline never looks again while the sources archive for good. A
            # suppressed one is not visible to this action at all.
            ("resolved", SignalReport.Status.RESOLVED, status.HTTP_409_CONFLICT),
            ("monitoring_disabled", SignalReport.Status.MONITORING, status.HTTP_409_CONFLICT),
            ("suppressed", SignalReport.Status.SUPPRESSED, status.HTTP_404_NOT_FOUND),
        ]
    )
    def test_merge_refuses_a_survivor_that_is_not_live(self, _name, survivor_status, expected_code):
        survivor = self._report(report_status=survivor_status, signal_count=3)
        source = self._report(signal_count=2)

        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=False):
            response = self._merge(survivor, source)
        assert response.status_code == expected_code
        if survivor_status == SignalReport.Status.MONITORING:
            assert "is resolved" in response.json()["error"]

        source.refresh_from_db()
        survivor.refresh_from_db()
        assert source.status == SignalReport.Status.READY
        assert survivor.signal_count == 3

    @parameterized.expand(
        [
            ("self_merge", "self", "cannot be merged into itself"),
            ("resolved_source", SignalReport.Status.RESOLVED, "cannot be merged"),
            ("monitoring_disabled_source", SignalReport.Status.MONITORING, "is resolved"),
            ("suppressed_source", SignalReport.Status.SUPPRESSED, "cannot be merged"),
            # A research run is writing to an in-progress report, and `SUPPRESSED -> READY` is
            # legal, so the run would resurrect it after the merge moved its work away.
            ("in_progress_source", SignalReport.Status.IN_PROGRESS, "cannot be merged"),
            ("oversized_source", "oversized", "too large to merge"),
            ("other_team_source", "other_team", "was not found"),
        ]
    )
    def test_merge_refuses_a_source_it_cannot_fold_in(self, _name, source_spec, expected_error):
        survivor = self._report(signal_count=3)
        if source_spec == "self":
            source = survivor
        elif source_spec == "other_team":
            other_team = Team.objects.create(organization=self.organization, name="Other")
            source = self._report(team=other_team)
        elif source_spec == "oversized":
            source = self._report(signal_count=REASSIGN_SIGNAL_ROW_CAP + 1)
        else:
            source = self._report(report_status=source_spec)

        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=False):
            response = self._merge(survivor, source)

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        assert expected_error in response.json()["error"]
        survivor.refresh_from_db()
        assert survivor.signal_count == 3

    def test_one_bad_source_leaves_the_whole_merge_unapplied(self):
        survivor = self._report(signal_count=1)
        good = self._report(signal_count=2)
        bad = self._report(signal_count=4, report_status=SignalReport.Status.RESOLVED)

        assert self._merge(survivor, good, bad).status_code == status.HTTP_409_CONFLICT

        survivor.refresh_from_db()
        good.refresh_from_db()
        assert survivor.signal_count == 1
        assert good.status == SignalReport.Status.READY

    @parameterized.expand(
        [
            (f"{target}_{bulk}_{dismiss_again}", target, bulk, dismiss_again)
            for target in ["potential", "resolved", "monitoring"]
            for bulk in [False, True]
            for dismiss_again in [False, True]
        ]
    )
    def test_a_merged_report_cannot_be_restored(self, _name: str, target: str, bulk: bool, dismiss_again: bool) -> None:
        survivor = self._report()
        source = self._report()
        assert self._merge(survivor, source).status_code == status.HTTP_200_OK
        if dismiss_again:
            # A merge is structural, not a verdict: the signals and work log are on the survivor
            # either way, so a newer dismissal must not make the source restorable.
            assert (
                self.client.post(
                    self._state_url(str(source.id)),
                    data=json.dumps({"state": "suppressed", "dismissal_reason": "wontfix_irrelevant"}),
                    content_type="application/json",
                ).status_code
                == status.HTTP_200_OK
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/signals/reports/bulk-state/" if bulk else self._state_url(str(source.id)),
            data=json.dumps({"state": target, **({"ids": [str(source.id)]} if bulk else {})}),
            content_type="application/json",
        )

        assert response.status_code == (status.HTTP_200_OK if bulk else status.HTTP_409_CONFLICT), response.json()
        if bulk:
            assert response.json()["skipped_count"] == 1
        source.refresh_from_db()
        assert source.status == SignalReport.Status.SUPPRESSED

    @parameterized.expand(
        [
            ("person", None, None),
            ("scout_task", "signals-scout-error-tracking", "signals-scout-error-tracking"),
            ("non_scout_task", "", None),
        ]
    )
    def test_merge_attributes_a_scout_merge_to_its_skill(self, _name, scout_skill, expected_author):
        survivor = self._report()
        source = self._report()
        headers: dict[str, str] = {}
        task_id: str | None = None
        if scout_skill is not None:
            Task = apps.get_model("tasks", "Task")
            TaskRun = apps.get_model("tasks", "TaskRun")
            task = Task.objects.create(team=self.team, title="task", description="desc")
            task_id = str(task.id)
            headers["X-PostHog-Task-Id"] = task_id
            if scout_skill:
                SignalScoutRun.objects.create(
                    team=self.team,
                    task_run=TaskRun.objects.create(task=task, team=self.team),
                    skill_name=scout_skill,
                    skill_version=1,
                )

        with (
            patch("products.signals.backend.views.report_user_action") as report_action,
            self.captureOnCommitCallbacks(execute=False),
        ):
            response = self.client.post(
                self._merge_url(str(survivor.id)),
                data=json.dumps({"source_report_ids": [str(source.id)]}),
                content_type="application/json",
                headers=headers,
            )
        assert response.status_code == status.HTTP_200_OK, response.json()

        note = SignalReportArtefact.objects.get(report_id=survivor.id, type="note")
        assert NoteArtefact.model_validate_json(note.content).author == expected_author
        properties = report_action.call_args.kwargs["properties"]
        assert (properties["task_id"], properties["scout_skill_name"]) == (task_id, expected_author)

    def test_merge_schedules_the_signal_move_once_committed(self):
        survivor = self._report()
        source = self._report()

        with patch("products.signals.backend.tasks.move_merged_report_signals.delay") as move:
            with self.captureOnCommitCallbacks(execute=True):
                assert (
                    self.client.post(
                        self._merge_url(str(survivor.id)),
                        data=json.dumps({"source_report_ids": [str(source.id)]}),
                        content_type="application/json",
                    ).status_code
                    == status.HTTP_200_OK
                )

        move.assert_called_once_with(
            team_id=self.team.id, survivor_report_id=str(survivor.id), source_report_ids=[str(source.id)]
        )

    def test_merge_labels_the_duplicate_link_event_with_the_merge_write_path(self):
        survivor = self._report()
        source = self._report()

        with (
            patch("products.signals.backend.tasks.move_merged_report_signals.delay"),
            patch("products.signals.backend.typed_report_links.capture_report_linked") as capture,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                assert (
                    self.client.post(
                        self._merge_url(str(survivor.id)),
                        data=json.dumps({"source_report_ids": [str(source.id)]}),
                        content_type="application/json",
                    ).status_code
                    == status.HTTP_200_OK
                )

        capture.assert_called_once()
        kwargs = capture.call_args.kwargs
        assert (kwargs["edge"].source_id, kwargs["edge"].kind, kwargs["edge"].target_id) == (
            str(source.id),
            ReportLinkKind.DUPLICATE_OF,
            str(survivor.id),
        )
        assert kwargs["write_path"] == ReportLinkWritePath.MERGE


class TestSignalReportPlanEditAPI(APIBaseTest):
    def _url(self, plan: SignalReport, suffix: str = "") -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{plan.id}/plan_steps/{suffix}"

    def _report(self, title: str, report_status: str = SignalReport.Status.READY) -> SignalReport:
        return SignalReport.objects.create(team=self.team, status=report_status, title=title, summary="s")

    def _step_ids(self, payload: dict[str, Any]) -> list[str]:
        return [step["id"] for step in (payload["plan"] or {"steps": []})["steps"]]

    def test_an_agent_edits_a_plan_and_the_list_filter_follows_it(self) -> None:
        plan = self._report("plan")
        first = self._report("first")
        archived = self._report("archived", report_status=SignalReport.Status.SUPPRESSED)
        last = self._report("last")

        for step in (first, archived, last):
            added = self.client.post(self._url(plan), {"report_id": str(step.id)}, format="json")
            assert added.status_code == status.HTTP_200_OK, added.json()
        assert self._step_ids(added.json()) == [str(first.id), str(archived.id), str(last.id)]

        changed = self.client.put(
            self._url(plan, f"{last.id}/depends_on/"), {"depends_on": [str(first.id)]}, format="json"
        )
        assert changed.status_code == status.HTTP_200_OK, changed.json()
        assert changed.json()["plan"]["steps"][2]["depends_on"] == [str(first.id)]

        listed = self.client.get(f"/api/projects/{self.team.id}/signals/reports/?plan={plan.id}")
        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert [row["id"] for row in listed.json()["results"]] == [str(first.id), str(archived.id), str(last.id)]

        removed = self.client.delete(self._url(plan, f"{first.id}/"))
        assert removed.status_code == status.HTTP_200_OK, removed.json()
        assert self._step_ids(removed.json()) == [str(archived.id), str(last.id)]
        retrieved = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{last.id}/")
        assert retrieved.json()["plan"]["steps"][1]["depends_on"] == []
        first.refresh_from_db()
        assert first.status == SignalReport.Status.READY

    @parameterized.expand(
        [
            ("the_plan_itself", "self", status.HTTP_400_BAD_REQUEST, "cannot be its own step"),
            ("already_a_step", "member", status.HTTP_409_CONFLICT, "already a step of this plan"),
        ]
    )
    def test_a_rejected_edit_names_the_reason(self, _name: str, step_key: str, expected: int, message: str) -> None:
        plan, member = self._report("plan"), self._report("member")
        assert self.client.post(self._url(plan), {"report_id": str(member.id)}, format="json").status_code == 200

        response = self.client.post(
            self._url(plan), {"report_id": str(plan.id if step_key == "self" else member.id)}, format="json"
        )

        assert response.status_code == expected
        assert message in response.json()["error"]

    def test_an_inbox_read_key_cannot_edit_a_plan(self) -> None:
        plan, step = self._report("plan"), self._report("step")
        api_key = self.create_personal_api_key_with_scopes(["inbox:read"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        response = self.client.post(self._url(plan), {"report_id": str(step.id)}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not SignalReportArtefact.objects.filter(report=step, type="report_link").exists()


class TestReportTagOptionsAPI(APIBaseTest):
    def test_returns_this_teams_tags_most_used_first(self) -> None:
        SignalReport.objects.create(team=self.team, tags=["billing", "on-call"])
        SignalReport.objects.create(team=self.team, tags=["on-call"])
        other_team = Team.objects.create(organization=self.organization)
        SignalReport.objects.create(team=other_team, tags=["other-team-tag"])

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/tag_options/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"tags": ["on-call", "billing"]}


class TestAvailableReviewersAPI(APIBaseTest):
    """GET signals/reports/available_reviewers/: returns a capped, searchable org-member list."""

    def _url(self, **query) -> str:
        base = f"/api/projects/{self.team.id}/signals/reports/available_reviewers/"
        if not query:
            return base
        return f"{base}?{urlencode(query)}"

    @patch("products.signals.backend.views.AVAILABLE_REVIEWERS_LIMIT", 2)
    def test_caps_unfiltered_members(self):
        for first_name in ("Alice", "Bob", "Carol"):
            User.objects.create_and_join(
                self.organization,
                f"{first_name.lower()}@example.com",
                None,
                first_name=first_name,
                last_name="Tester",
            )

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK
        emails = [reviewer["email"] for reviewer in response.json().values()]
        assert len(emails) == 2
        assert "alice@example.com" in emails
        assert "carol@example.com" not in emails

    @patch("products.signals.backend.views.AVAILABLE_REVIEWERS_LIMIT", 2)
    def test_search_query_filters_before_applying_the_cap(self):
        for first_name, last_name in (("Alice", "Zephyr"), ("Bob", "Yellow"), ("Carol", "Xavier")):
            User.objects.create_and_join(
                self.organization,
                f"{first_name.lower()}@example.com",
                None,
                first_name=first_name,
                last_name=last_name,
            )

        response = self.client.get(self._url(query="Carol Xavier"))

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert len(body) == 1
        assert next(iter(body.values()))["email"] == "carol@example.com"

    @patch("products.signals.backend.views.search_org_member_users_by_uuid")
    def test_empty_org_returns_empty(self, mock_map):
        mock_map.return_value = {}
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {}

    @patch("products.signals.backend.views.search_org_member_users_by_uuid")
    def test_missing_team_map_returns_empty(self, mock_map):
        mock_map.return_value = None
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {}


class TestSignalReportBulkStateAPI(APIBaseTest):
    @parameterized.expand(
        [("enabled", True), ("disabled", False), ("unavailable", RuntimeError("flag service unavailable"))]
    )
    def test_bulk_monitoring_respects_the_gate_and_individual_transition_guards(
        self, _name: str, flag_result: bool | Exception
    ) -> None:
        ready = self._create_report()
        researching = self._create_report(report_status=SignalReport.Status.IN_PROGRESS)
        with patch(
            "products.signals.backend.report_content_gates.feature_enabled_or_false",
            return_value=flag_result if isinstance(flag_result, bool) else False,
            side_effect=flag_result if isinstance(flag_result, Exception) else None,
        ):
            single = self.client.post(
                f"/api/projects/{self.team.id}/signals/reports/{ready.id}/state/", {"state": "monitoring"}
            )
            assert single.status_code == (status.HTTP_200_OK if flag_result is True else status.HTTP_409_CONFLICT), (
                single.json()
            )
            response = self.client.post(
                self._bulk_url(), {"ids": [str(ready.id), str(researching.id)], "state": "monitoring"}, format="json"
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["outcome"] for row in response.json()["results"]] == [
            "transitioned" if flag_result is True else "skipped",
            "skipped",
        ]
        ready.refresh_from_db()
        researching.refresh_from_db()
        assert ready.status == (SignalReport.Status.RESOLVED if flag_result is True else SignalReport.Status.READY)
        assert researching.status == SignalReport.Status.IN_PROGRESS

    def _bulk_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/bulk-state/"

    def _create_report(self, team=None, report_status=SignalReport.Status.READY) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team,
            status=report_status,
            title="Test report",
            summary="Test summary",
        )

    def _post(self, body: dict):
        return self.client.post(self._bulk_url(), data=json.dumps(body), content_type="application/json")

    def test_bulk_suppress_transitions_all_reports(self):
        reports = [self._create_report() for _ in range(3)]
        ids = [str(r.id) for r in reports]

        response = self._post({"ids": ids, "state": "suppressed", "dismissal_reason": "wontfix_intentional"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["transitioned_count"] == 3
        assert body["skipped_count"] == 0
        assert body["failed_count"] == 0
        assert body["not_found_count"] == 0
        # Results are in request order, each carrying the post-transition status.
        assert [row["id"] for row in body["results"]] == ids
        assert all(row["outcome"] == "transitioned" for row in body["results"])
        assert all(row["status"] == SignalReport.Status.SUPPRESSED for row in body["results"])

        for report in reports:
            report.refresh_from_db()
            assert report.status == SignalReport.Status.SUPPRESSED
            artefacts = SignalReportArtefact.objects.filter(
                report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL
            )
            assert artefacts.count() == 1
            assert json.loads(artefacts.get().content)["reason"] == "wontfix_intentional"

    def test_bulk_skips_disallowed_transitions_but_processes_the_rest(self):
        ready = self._create_report(report_status=SignalReport.Status.READY)
        # POTENTIAL -> POTENTIAL is not an allowed transition, so it comes back as `skipped`.
        already_potential = self._create_report(report_status=SignalReport.Status.POTENTIAL)

        response = self._post({"ids": [str(ready.id), str(already_potential.id)], "state": "potential"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["transitioned_count"] == 1
        assert body["skipped_count"] == 1
        outcomes = {row["id"]: row["outcome"] for row in body["results"]}
        assert outcomes[str(ready.id)] == "transitioned"
        assert outcomes[str(already_potential.id)] == "skipped"

        ready.refresh_from_db()
        assert ready.status == SignalReport.Status.POTENTIAL

    def test_bulk_reports_not_found_for_unknown_and_other_team_ids(self):
        mine = self._create_report()
        other_team = Team.objects.create(organization=self.organization, name="other")
        other_teams_report = self._create_report(team=other_team)
        missing_id = "00000000-0000-0000-0000-000000000000"

        response = self._post({"ids": [str(mine.id), str(other_teams_report.id), missing_id], "state": "suppressed"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["transitioned_count"] == 1
        assert body["not_found_count"] == 2
        outcomes = {row["id"]: row["outcome"] for row in body["results"]}
        assert outcomes[str(mine.id)] == "transitioned"
        # Another team's report is invisible (IDOR boundary) — reported as not_found, never touched.
        assert outcomes[str(other_teams_report.id)] == "not_found"
        assert outcomes[missing_id] == "not_found"

        other_teams_report.refresh_from_db()
        assert other_teams_report.status == SignalReport.Status.READY

    @parameterized.expand(
        [
            ("user", None, True),
            ("task_called_by_its_creator", "caller", True),
            ("task_of_another_creator", "other", False),
        ]
    )
    def test_bulk_status_labels_resolve_the_actor_once_per_request(self, _name, task_creator, names_caller):
        headers: dict[str, str] = {}
        if task_creator:
            creators = {
                "caller": self.user,
                "other": User.objects.create_and_join(self.organization, "other@example.com", None),
            }
            Task = apps.get_model("tasks", "Task")
            task = Task.objects.create(
                team=self.team, title="task", description="desc", created_by=creators[task_creator]
            )
            headers["X-PostHog-Task-Id"] = str(task.id)

        def suppress(count: int) -> tuple[list[dict], list[dict]]:
            ids = [str(self._create_report().id) for _ in range(count)]
            with patch("products.signals.backend.receivers.posthoganalytics.capture") as mock_capture:
                with CaptureQueriesContext(connection) as ctx, self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(
                        self._bulk_url(),
                        data=json.dumps({"ids": ids, "state": "suppressed"}),
                        content_type="application/json",
                        headers=headers,
                    )
            assert response.status_code == status.HTTP_200_OK, response.json()
            labels = [
                call.kwargs["properties"]
                for call in mock_capture.call_args_list
                if call.kwargs["event"] == "signal_report_status_changed"
            ]
            actor_lookups = [
                query
                for query in ctx.captured_queries
                if 'FROM "posthog_user"' in query["sql"] or 'FROM "posthog_task"' in query["sql"]
            ]
            return labels, actor_lookups

        _, lookups_for_one = suppress(1)
        labels, lookups_for_three = suppress(3)

        assert len(labels) == 3
        for label in labels:
            assert label["actor_kind"] == ("task" if task_creator else "user")
            assert label["actor_user_uuid"] == (str(self.user.uuid) if names_caller else None)
            assert label["actor_distinct_id"] == (self.user.distinct_id if names_caller else None)
        assert len(lookups_for_three) == len(lookups_for_one)

    def test_bulk_deduplicates_ids_preserving_order(self):
        first = self._create_report()
        second = self._create_report()
        ids = [str(first.id), str(second.id), str(first.id)]

        response = self._post({"ids": ids, "state": "suppressed"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert [row["id"] for row in body["results"]] == [str(first.id), str(second.id)]
        assert body["transitioned_count"] == 2

    def test_bulk_restore_reaches_suppressed_reports(self):
        report = self._create_report(report_status=SignalReport.Status.SUPPRESSED)
        report.status_before_suppression = SignalReport.Status.READY
        report.save(update_fields=["status_before_suppression"])

        response = self._post({"ids": [str(report.id)], "state": "potential"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["transitioned_count"] == 1
        report.refresh_from_db()
        assert report.status == SignalReport.Status.READY

    def test_bulk_resolve_mixed_statuses(self):
        ready = self._create_report(report_status=SignalReport.Status.READY)
        pending = self._create_report(report_status=SignalReport.Status.PENDING_INPUT)
        # candidate can't resolve, so it comes back skipped while the rest still go through.
        candidate = self._create_report(report_status=SignalReport.Status.CANDIDATE)

        response = self._post({"ids": [str(ready.id), str(pending.id), str(candidate.id)], "state": "resolved"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["transitioned_count"] == 2
        assert body["skipped_count"] == 1
        outcomes = {row["id"]: row["outcome"] for row in body["results"]}
        assert outcomes[str(ready.id)] == "transitioned"
        assert outcomes[str(pending.id)] == "transitioned"
        assert outcomes[str(candidate.id)] == "skipped"

        ready.refresh_from_db()
        candidate.refresh_from_db()
        assert ready.status == SignalReport.Status.RESOLVED
        assert candidate.status == SignalReport.Status.CANDIDATE

    @parameterized.expand(
        [
            ("empty_ids", {"ids": [], "state": "suppressed"}),
            ("missing_ids", {"state": "suppressed"}),
            ("too_many_ids", {"ids": [f"00000000-0000-0000-0000-{i:012d}" for i in range(101)], "state": "suppressed"}),
            (
                "invalid_reason",
                {"ids": ["00000000-0000-0000-0000-000000000001"], "state": "suppressed", "dismissal_reason": "made_up"},
            ),
            ("invalid_state", {"ids": ["00000000-0000-0000-0000-000000000001"], "state": "candidate"}),
            ("non_uuid_id", {"ids": ["not-a-uuid"], "state": "suppressed"}),
        ]
    )
    def test_bulk_rejects_invalid_requests(self, _name, body):
        response = self._post(body)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()


class TestSignalReportTaskAssociationViaArtefacts(APIBaseTest):
    def _artefacts_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/artefacts/"

    def _create_report(self, team=None) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team,
            status=SignalReport.Status.READY,
            title="Report",
            summary="Summary",
            signal_count=1,
            total_weight=1.0,
        )

    def _create_task(self, team=None) -> "Task":
        Task = apps.get_model("tasks", "Task")
        return Task.objects.create(
            team=team or self.team,
            title="task",
            description="desc",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )

    def _associate(self, report: SignalReport, content: dict, **extra):
        return self.client.post(
            self._artefacts_url(str(report.id)),
            data=json.dumps({"artefact_type": "task_run", "content": content}),
            content_type="application/json",
            **extra,
        )

    def test_task_association_is_created_by_claim_and_retries_are_idempotent(self):
        report = self._create_report()
        task = self._create_task()
        url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/claim/"
        responses = [
            self.client.post(url, {}, format="json", headers={"X-PostHog-Task-Id": str(task.id)}) for _ in range(2)
        ]
        assert all(response.status_code == 200 for response in responses)
        assert responses[0].json()["assignee"]["claim_id"] == responses[1].json()["assignee"]["claim_id"]
        artefact = SignalReportArtefact.objects.get(report=report, type="task_run")
        assert artefact.task_id == task.id
        assert str(artefact.claim_id) == responses[0].json()["assignee"]["claim_id"]
        assert json.loads(artefact.content)["product"] == "tasks"

    def test_task_association_cannot_be_written_directly(self):
        report = self._create_report()
        task = self._create_task()
        response = self._associate(report, {"task_id": str(task.id)})
        assert response.status_code == 400
        assert "read-only" in response.json()["error"]
        assert not SignalReportArtefact.objects.filter(report=report).exists()

    def test_associate_with_invalid_product_returns_400(self):
        report = self._create_report()
        task = self._create_task()

        response = self._associate(report, {"task_id": str(task.id), "product": "Not Valid!"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalReportArtefact.objects.filter(
            report=report, type=SignalReportArtefact.ArtefactType.TASK_RUN
        ).exists()

    def test_associate_without_task_returns_400(self):
        report = self._create_report()
        response = self._associate(report, {})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_associate_foreign_team_task_returns_400(self):
        report = self._create_report()
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        foreign_task = self._create_task(team=other_team)

        response = self._associate(report, {"task_id": str(foreign_task.id)})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalReportArtefact.objects.filter(report=report).exists()

    def test_associate_on_deleted_report_returns_404(self):
        report = self._create_report()
        report.status = SignalReport.Status.DELETED
        report.save(update_fields=["status"])
        task = self._create_task()

        response = self._associate(report, {"task_id": str(task.id)})
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            ("all_associations", "implementation", "", {"claimed", "linked"}),
            ("pr_targets_drop_claim_beside_other_report", "implementation", "&pr_targets=true", {"linked"}),
            ("pr_targets_keep_sole_claim", None, "&pr_targets=true", {"claimed"}),
            ("pr_targets_keep_claim_with_attached_pr", "attached_pr", "&pr_targets=true", {"linked"}),
        ]
    )
    def test_reports_list_filters_by_task_id(self, _name, link, extra_params, expected):
        reports = {"claimed": self._create_report(), "linked": self._create_report()}
        self._create_report()
        task = self._create_task()
        claimed_reports = ["claimed", "linked"] if link == "attached_pr" else ["claimed"]
        for name in claimed_reports:
            append_task_run_artefact(
                team_id=self.team.id,
                report_id=str(reports[name].id),
                product="tasks",
                type="agent_run",
                task_id=str(task.id),
            )
        if link == "implementation":
            append_task_run_artefact(
                team_id=self.team.id,
                report_id=str(reports["linked"].id),
                product="signals",
                type=TASK_RUN_TYPE_IMPLEMENTATION,
                task_id=str(task.id),
            )
        elif link == "attached_pr":
            SignalReportArtefact.add_log(
                team_id=self.team.id,
                report_id=str(reports["linked"].id),
                content=PullRequestLink(url="https://github.com/example/repo/pull/1"),
                attribution=ArtefactAttribution.from_task(str(task.id)),
            )

        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/?task_id={task.id}{extra_params}")
        assert response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in response.json()["results"]}
        assert ids == {str(reports[name].id) for name in expected}

    @parameterized.expand([("malformed_task_id", "task_id=not-a-uuid"), ("pr_targets_without_task", "pr_targets=true")])
    def test_reports_list_rejects_bad_task_filter(self, _name, query):
        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/?{query}")
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestSignalReportLegacyTaskArtefactList(APIBaseTest):
    """The artefact list surfaces legacy `SignalReportTask` rows as synthetic `task_run` artefacts so
    research / implementation associations show up before the backfill has converted the gate rows."""

    def _artefacts_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/artefacts/"

    def _create_report(self, team=None) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team,
            status=SignalReport.Status.READY,
            title="Report",
            summary="Summary",
            signal_count=1,
            total_weight=1.0,
        )

    def _create_task(self, team=None) -> "Task":
        Task = apps.get_model("tasks", "Task")
        return Task.objects.create(
            team=team or self.team,
            title="task",
            description="desc",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )

    def _task_runs(self, report_id: str) -> list[dict]:
        response = self.client.get(self._artefacts_url(report_id))
        assert response.status_code == status.HTTP_200_OK, response.json()
        return [a for a in response.json()["results"] if a["type"] == "task_run"]

    @parameterized.expand(
        [
            ("research", "signals", "research"),
            ("implementation", "signals", "implementation"),
            ("repo_selection", "signals", "repo_selection"),
            (None, "tasks", "agent_run"),
            ("link-only", "tasks", "agent_run"),
        ]
    )
    def test_legacy_task_surfaces_as_synthetic_task_run(self, relationship, expected_product, expected_type):
        report = self._create_report()
        task = self._create_task()
        report_task = SignalReportTask.objects.create(
            team=self.team, report=report, task=task, relationship=relationship
        )

        task_runs = self._task_runs(str(report.id))
        assert len(task_runs) == 1
        artefact = task_runs[0]
        assert artefact["id"] == str(report_task.id)
        assert artefact["actor_kind"] == "task"
        assert artefact["actor_agent"] is None
        assert str(artefact["task_id"]) == str(task.id)
        assert artefact["content"]["task_id"] == str(task.id)
        assert artefact["content"]["product"] == expected_product
        assert artefact["content"]["type"] == expected_type

    def test_pre_attribution_rows_are_reported_as_system(self):
        # The old FK columns cannot prove which actor initiated a write: legacy system paths could
        # persist either column as context. Keep the documented null-kind fallback deterministic.
        report = self._create_report()
        task = self._create_task()
        legacy_rows = [
            SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type=SignalReportArtefact.ArtefactType.NOTE,
                content=json.dumps({"note": "task note"}),
                task=task,
            ),
            SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type=SignalReportArtefact.ArtefactType.NOTE,
                content=json.dumps({"note": "user note"}),
                created_by=self.user,
            ),
            SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type=SignalReportArtefact.ArtefactType.NOTE,
                content=json.dumps({"note": "system note"}),
            ),
        ]

        response = self.client.get(self._artefacts_url(str(report.id)))
        assert response.status_code == status.HTTP_200_OK, response.json()
        actor_kind_by_id = {a["id"]: a["actor_kind"] for a in response.json()["results"]}

        for row in legacy_rows:
            assert row.actor_kind is None
            assert actor_kind_by_id[str(row.id)] == "system"

    def test_real_task_run_artefact_wins_over_legacy_row(self):
        report = self._create_report()
        task = self._create_task()
        # Both the gate row and the real artefact exist for the same task: only the real one shows.
        SignalReportTask.objects.create(team=self.team, report=report, task=task, relationship="implementation")
        append_task_run_artefact(
            team_id=self.team.id,
            report_id=str(report.id),
            product="signals",
            type="implementation",
            task_id=str(task.id),
        )

        task_runs = self._task_runs(str(report.id))
        assert len(task_runs) == 1
        # The persisted artefact id is a real row, not the gate row's id.
        assert SignalReportArtefact.objects.filter(id=task_runs[0]["id"]).exists()

    def test_legacy_rows_are_not_persisted(self):
        report = self._create_report()
        task = self._create_task()
        SignalReportTask.objects.create(team=self.team, report=report, task=task, relationship="research")

        self._task_runs(str(report.id))
        # Listing must not write the synthetic artefacts — the backfill owns that.
        assert not SignalReportArtefact.objects.filter(report=report).exists()

    @parameterized.expand(
        [
            ("unfiltered", {}, 4, ["newer", "note", "middle", "older"]),
            ("task_runs_only", {"type": "task_run"}, 3, ["newer", "middle", "older"]),
            ("note_only", {"type": "note"}, 1, ["note"]),
            ("second_page_of_task_runs", {"type": "task_run", "limit": 1, "offset": 1}, 3, ["middle"]),
        ]
    )
    def test_synthetic_rows_count_and_interleave_chronologically(
        self, _name: str, query: dict[str, str | int], expected_count: int, expected_rows: list[str]
    ) -> None:
        report = self._create_report()
        older_task = self._create_task()
        newer_task = self._create_task()
        # A real artefact dated between the two legacy rows, so a correct merge interleaves by time.
        older = SignalReportTask.objects.create(team=self.team, report=report, task=older_task, relationship="research")
        SignalReportTask.objects.filter(id=older.id).update(created_at=timezone.now() - timedelta(hours=2))
        middle = append_task_run_artefact(
            team_id=self.team.id,
            report_id=str(report.id),
            product="signals",
            type="repo_selection",
            task_id=str(self._create_task().id),
        )
        SignalReportArtefact.objects.filter(id=middle.id).update(created_at=timezone.now() - timedelta(hours=1))
        note = SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.NOTE,
            content=json.dumps({"note": "Checked the export job."}),
        )
        SignalReportArtefact.objects.filter(id=note.id).update(created_at=F("created_at") - timedelta(minutes=30))
        newer = SignalReportTask.objects.create(
            team=self.team, report=report, task=newer_task, relationship="implementation"
        )
        ids = {"newer": str(newer.id), "note": str(note.id), "middle": str(middle.id), "older": str(older.id)}

        response = self.client.get(self._artefacts_url(str(report.id)), query)
        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        # count covers every matching row, real and synthetic, not only the page.
        assert body["count"] == expected_count
        # Default order is newest-first; the legacy rows land at their own timestamps, not appended last.
        assert [a["id"] for a in body["results"]] == [ids[name] for name in expected_rows]

    def test_legacy_rows_do_not_cross_reports(self):
        report = self._create_report()
        other_report = self._create_report()
        task = self._create_task()
        SignalReportTask.objects.create(team=self.team, report=other_report, task=task, relationship="research")

        # The gate row belongs to `other_report`, so `report`'s log stays empty.
        assert self._task_runs(str(report.id)) == []
        assert len(self._task_runs(str(other_report.id))) == 1


class TestSignalReportContentUpdateAPI(APIBaseTest):
    def test_priority_edit_keeps_dismissed_report_suppressed(self) -> None:
        report = self._create_report(report_status=SignalReport.Status.SUPPRESSED)
        response = self.client.put(self._url(str(report.id)) + "priority/", {"priority": "P2"}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["priority"] == "P2"
        report.refresh_from_db()
        assert report.status == SignalReport.Status.SUPPRESSED

    @parameterized.expand([(priority,) for priority in ReportPriority])
    def test_priority_edit_preserves_prediction_and_records_correction(self, priority: ReportPriority) -> None:
        report = self._create_report()
        previous_priority = ReportPriority.P4 if priority != ReportPriority.P4 else ReportPriority.P0
        previous = SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=PriorityAssessment(priority=previous_priority, explanation="Original assessment", dollar_value=100),
            attribution=ArtefactAttribution.system(),
        )
        url = self._url(str(report.id)) + "priority/"
        response = self.client.put(url, {"priority": priority}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["priority"] == priority
        correction = report.artefacts.filter(type="priority_judgment").latest("created_at")
        assert correction.created_by_id == self.user.id
        assert correction.actor_kind == "user"
        assert correction.created_at >= previous.created_at
        assert json.loads(correction.content)["adjustment"] == {
            "previous_priority": previous_priority,
            "previous_judgment_id": str(previous.id),
            "source": "inbox_sidebar",
        }
        previous.refresh_from_db()
        assert json.loads(previous.content)["priority"] == previous_priority
        assert json.loads(previous.content)["dollar_value"] == 100
        assert self.client.get(self._url(str(report.id))).json()["priority"] == priority
        listed = self.client.get(f"/api/projects/{self.team.id}/signals/reports/?priority={priority}")
        assert str(report.id) in {row["id"] for row in listed.json()["results"]}
        assert self.client.put(url, {"priority": priority}, format="json").status_code == status.HTTP_200_OK
        assert report.artefacts.filter(type="priority_judgment").count() == 2

    @parameterized.expand([(None,), ("P5",), ("high",)])
    def test_priority_edit_rejects_invalid_values(self, priority: str | None) -> None:
        report = self._create_report()
        response = self.client.put(self._url(str(report.id)) + "priority/", {"priority": priority}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not report.artefacts.exists()

    @parameterized.expand(
        [
            ("agent_named_a_repository", "acme/website", True),
            ("person_confirmed_the_agent_target", "acme/checkout", True),
            ("agent_found_no_repository", None, False),
        ]
    )
    def test_repository_edit_appends_attributed_selection_and_keeps_research_context(
        self, _name: str, previous_repository: str | None, expected_autostart_eligible: bool
    ) -> None:
        report = self._create_report()
        previous = SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=RepoSelectionResult(
                repository=previous_repository,
                reason="Stack trace paths match this repository.",
                research_context={"mode": "code", "repository_status": "available"},
                autostart_eligible=True,
            ),
            attribution=ArtefactAttribution.system(),
        )
        url = self._url(str(report.id)) + "repository/"
        with patch(
            "products.tasks.backend.facade.repo_selection.list_team_connected_repositories",
            return_value=["acme/website", "acme/checkout"],
        ):
            response = self.client.put(url, {"repository": "Acme/Checkout"}, format="json")
            repeat = self.client.put(url, {"repository": "acme/checkout"}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["repo_slug"] == "acme/checkout"
        assert body["decisions"]["repository"]["value"] == "acme/checkout"
        assert body["decisions"]["repository"]["reason"] == INBOX_REPOSITORY_REASON
        assert body["decisions"]["repository"]["set_by"]["kind"] == "user"
        assert body["decisions"]["repository"]["set_by"]["user"]["id"] == self.user.id
        assert repeat.status_code == status.HTTP_200_OK
        first, correction = report.artefacts.filter(type="repo_selection").order_by("created_at")
        assert first.id == previous.id
        assert correction.created_by_id == self.user.id
        assert RepoSelectionResult.model_validate_json(correction.content).model_dump(exclude={"reason"}) == {
            "discovery_scope": None,
            "repository": "acme/checkout",
            "blocked_reason": None,
            "research_context": {"mode": "code", "repository_status": "available"},
            "task_id": None,
            "autostart_eligible": expected_autostart_eligible,
        }

    @parameterized.expand(
        [
            ("unreachable", "acme/other"),
            ("not_owner_repo", "checkout"),
            ("blank", ""),
        ]
    )
    def test_repository_edit_rejects_repositories_the_integration_cannot_use(self, _name: str, repository: str) -> None:
        report = self._create_report()
        with patch(
            "products.tasks.backend.facade.repo_selection.list_team_connected_repositories",
            return_value=["acme/checkout"],
        ):
            response = self.client.put(
                self._url(str(report.id)) + "repository/", {"repository": repository}, format="json"
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "repository"
        assert not report.artefacts.exists()

    def test_retrieve_returns_decisions_with_reason_and_setter_but_list_does_not(self) -> None:
        report = self._create_report()
        SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=PriorityAssessment(priority=ReportPriority.P1, explanation="Breaks checkout for many users."),
            attribution=ArtefactAttribution.system(),
        )
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.ACTIONABILITY_JUDGMENT,
            content=json.dumps(
                {"actionability": "made_up", "already_addressed": True, "explanation": "A fix PR is open."}
            ),
            actor_kind="user",
            created_by=self.user,
        )

        decisions = self.client.get(self._url(str(report.id))).json()["decisions"]

        assert decisions["repository"] is None
        assert decisions["priority"]["value"] == "P1"
        assert decisions["priority"]["reason"] == "Breaks checkout for many users."
        assert decisions["priority"]["set_by"] == {"kind": "system", "user": None, "agent": None, "task_id": None}
        assert decisions["actionability"]["value"] is None
        assert decisions["already_addressed"]["value"] is True
        assert decisions["already_addressed"]["reason"] == "A fix PR is open."
        assert decisions["already_addressed"]["set_by"]["user"]["id"] == self.user.id
        listed = self.client.get(f"/api/projects/{self.team.id}/signals/reports/").json()["results"]
        assert next(row for row in listed if row["id"] == str(report.id))["decisions"] is None

    @parameterized.expand(
        [
            (
                "ready_needs_input",
                "ready",
                "immediately_actionable",
                {"actionability": "requires_human_input"},
                "pending_input",
            ),
            (
                "needs_input_ready",
                "pending_input",
                "requires_human_input",
                {"actionability": "immediately_actionable"},
                "ready",
            ),
            (
                "not_actionable_stays_in_inbox",
                "pending_input",
                "requires_human_input",
                {"actionability": "not_actionable"},
                "ready",
            ),
            (
                "dismissed_stays_dismissed",
                "suppressed",
                "immediately_actionable",
                {"actionability": "requires_human_input"},
                "suppressed",
            ),
            ("already_addressed_moves_nothing", "ready", "requires_human_input", {"already_addressed": True}, "ready"),
        ]
    )
    def test_actionability_edit_records_person_judgment_and_moves_inbox_status(
        self, _name: str, initial_status: str, previous: str, payload: dict, expected_status: str
    ) -> None:
        report = self._create_report(report_status=SignalReport.Status(initial_status))
        SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=ActionabilityAssessment(
                explanation="Agent reason.", actionability=ActionabilityChoice(previous), already_addressed=False
            ),
            attribution=ArtefactAttribution.system(),
        )
        url = self._url(str(report.id)) + "actionability/"

        response = self.client.put(url, payload, format="json")
        repeat = self.client.put(url, payload, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert repeat.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] == expected_status
        assert body["actionability"] == payload.get("actionability", previous)
        assert body["already_addressed"] is payload.get("already_addressed", False)
        decision = body["decisions"]["actionability"]
        assert decision["reason"] == INBOX_ACTIONABILITY_EXPLANATION
        assert (decision["set_by"]["kind"], decision["set_by"]["user"]["id"]) == ("user", self.user.id)
        assert report.artefacts.filter(type="actionability_judgment").count() == 2
        report.refresh_from_db()
        assert report.status == expected_status
        assert report.latest_actionability == payload.get("actionability", previous)

    @parameterized.expand(
        [
            ("nothing_to_set", {}),
            ("unknown_actionability", {"actionability": "maybe"}),
            ("no_judgment_to_keep_actionability_from", {"already_addressed": True}),
        ]
    )
    def test_actionability_edit_rejects_incomplete_changes(self, _name: str, payload: dict) -> None:
        report = self._create_report()
        response = self.client.put(self._url(str(report.id)) + "actionability/", payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not report.artefacts.exists()

    def test_priority_edit_cannot_write_to_another_project(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        report = self._create_report(team=other_team)
        response = self.client.put(self._url(str(report.id)) + "priority/", {"priority": "P1"}, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not report.artefacts.exists()

    def _url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/"

    def _create_report(self, team=None, report_status=SignalReport.Status.READY) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team,
            status=report_status,
            title="Original title",
            summary="Original summary",
            signal_count=3,
            total_weight=1.5,
        )

    def test_update_title_and_summary(self):
        report = self._create_report()
        response = self.client.patch(
            self._url(str(report.id)),
            data={"title": "New title", "summary": "New summary"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["title"] == "New title"
        assert body["summary"] == "New summary"
        report.refresh_from_db()
        assert report.title == "New title"
        assert report.summary == "New summary"

    def test_update_title_only_leaves_summary_unchanged(self):
        report = self._create_report()
        response = self.client.patch(self._url(str(report.id)), data={"title": "Just the title"}, format="json")
        assert response.status_code == status.HTTP_200_OK
        report.refresh_from_db()
        assert report.title == "Just the title"
        assert report.summary == "Original summary"

    def test_rewriting_the_summary_takes_the_suggested_questions_down(self):
        # The questions were written against the prose the rewrite replaces, so leaving them offers a
        # reader questions the report no longer answers. The field is read-only on this endpoint, so
        # nothing else could retract them. A title-only edit leaves the prose, and the questions with it.
        report = self._create_report()
        report.suggested_prompts = ["Which teams are affected?"]
        report.save(update_fields=["suggested_prompts"])

        self.client.patch(self._url(str(report.id)), data={"title": "Just the title"}, format="json")
        report.refresh_from_db()
        assert report.suggested_prompts == ["Which teams are affected?"]

        response = self.client.patch(self._url(str(report.id)), data={"summary": "New summary"}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["suggested_prompts"] == []
        report.refresh_from_db()
        assert report.suggested_prompts == []

    def test_update_summary_trims_whitespace(self):
        report = self._create_report()
        response = self.client.patch(self._url(str(report.id)), data={"summary": "  padded  "}, format="json")
        assert response.status_code == status.HTTP_200_OK
        report.refresh_from_db()
        assert report.summary == "padded"

    def test_update_with_no_editable_fields_is_rejected(self):
        report = self._create_report()
        response = self.client.patch(self._url(str(report.id)), data={}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        report.refresh_from_db()
        assert report.title == "Original title"

    @parameterized.expand([("blank_title", "title", ""), ("blank_summary", "summary", "")])
    def test_update_rejects_blank_values(self, _name, field, value):
        report = self._create_report()
        response = self.client.patch(self._url(str(report.id)), data={field: value}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_rejects_overlong_title(self):
        report = self._create_report()
        response = self.client.patch(self._url(str(report.id)), data={"title": "x" * 301}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_other_teams_report_returns_404(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        report = self._create_report(team=other_team)
        response = self.client.patch(self._url(str(report.id)), data={"title": "Nope"}, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        report.refresh_from_db()
        assert report.title == "Original title"

    def test_update_deleted_report_returns_404(self):
        report = self._create_report(report_status=SignalReport.Status.DELETED)
        response = self.client.patch(self._url(str(report.id)), data={"title": "Nope"}, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_update_suppressed_report_returns_404(self):
        # Suppressed reports are hidden from mutating-by-id actions unless an explicit status
        # filter asks for them, matching the delete/reingest contract.
        report = self._create_report(report_status=SignalReport.Status.SUPPRESSED)
        response = self.client.patch(self._url(str(report.id)), data={"title": "Nope"}, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def _artefacts_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/artefacts/"

    def _create_task(self, team=None) -> "Task":
        Task = apps.get_model("tasks", "Task")
        return Task.objects.create(
            team=team or self.team,
            title="task",
            description="desc",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )

    def _artefacts(self, report: SignalReport, artefact_type: str) -> list[SignalReportArtefact]:
        return list(report.artefacts.filter(type=artefact_type).order_by("created_at"))

    def test_update_title_records_title_change_artefact(self):
        report = self._create_report()
        self.client.patch(self._url(str(report.id)), data={"title": "New title"}, format="json")

        artefacts = self._artefacts(report, SignalReportArtefact.ArtefactType.TITLE_CHANGE)
        assert len(artefacts) == 1
        content = json.loads(artefacts[0].content)
        assert content == {"old_title": "Original title", "new_title": "New title"}
        # Attributed to the requesting user, not a task, when no task header is present.
        assert artefacts[0].actor_kind == "user"
        assert artefacts[0].actor_agent is None
        assert artefacts[0].created_by_id == self.user.id
        assert artefacts[0].task_id is None

    def test_update_summary_records_summary_change_artefact(self):
        report = self._create_report()
        self.client.patch(self._url(str(report.id)), data={"summary": "New summary"}, format="json")

        artefacts = self._artefacts(report, SignalReportArtefact.ArtefactType.SUMMARY_CHANGE)
        assert len(artefacts) == 1
        content = json.loads(artefacts[0].content)
        assert content == {"old_summary": "Original summary", "new_summary": "New summary"}

    def test_redacting_edit_does_not_expose_credential_through_artefacts_api(self):
        token = "ghp_" + "Fake0Token" * 4
        report = self._create_report()
        report.summary = f"Run with token {token} to reproduce."
        report.save(update_fields=["summary"])
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.SUMMARY_CHANGE,
            content=json.dumps({"old_summary": f"Legacy {token}", "new_summary": "Legacy edit"}),
        )

        response = self.client.patch(
            self._url(str(report.id)), data={"summary": "Run with token [redacted token]."}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK

        stored = [a.content for a in self._artefacts(report, SignalReportArtefact.ArtefactType.SUMMARY_CHANGE)]
        assert len(stored) == 2
        assert token not in stored[1]
        listed = self.client.get(self._artefacts_url(str(report.id)))
        assert listed.status_code == status.HTTP_200_OK
        assert token not in listed.content.decode()
        assert "Run with token [redacted] to reproduce." in listed.content.decode()

    def test_update_both_records_one_artefact_per_field(self):
        report = self._create_report()
        self.client.patch(
            self._url(str(report.id)),
            data={"title": "New title", "summary": "New summary"},
            format="json",
        )
        assert len(self._artefacts(report, SignalReportArtefact.ArtefactType.TITLE_CHANGE)) == 1
        assert len(self._artefacts(report, SignalReportArtefact.ArtefactType.SUMMARY_CHANGE)) == 1

    def test_no_op_edit_records_no_artefact(self):
        # Setting a field to its current value isn't a change, so it leaves no edit-history entry.
        report = self._create_report()
        response = self.client.patch(
            self._url(str(report.id)),
            data={"title": "Original title", "summary": "New summary"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert self._artefacts(report, SignalReportArtefact.ArtefactType.TITLE_CHANGE) == []
        assert len(self._artefacts(report, SignalReportArtefact.ArtefactType.SUMMARY_CHANGE)) == 1

    def test_edit_attributed_to_task_when_header_present(self):
        # Mirrors the other artefact-writing paths: an agent's task header overrides user attribution.
        report = self._create_report()
        task = self._create_task()
        response = self.client.patch(
            self._url(str(report.id)),
            data={"title": "Agent title"},
            format="json",
            headers={"X-PostHog-Task-Id": str(task.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        artefacts = self._artefacts(report, SignalReportArtefact.ArtefactType.TITLE_CHANGE)
        assert len(artefacts) == 1
        assert artefacts[0].actor_kind == "task"
        assert artefacts[0].actor_agent is None
        assert str(artefacts[0].task_id) == str(task.id)
        assert artefacts[0].created_by_id is None

    def test_edit_attributed_to_external_agent_from_mcp_registration(self):
        report = self._create_report()

        response = self.client.patch(
            self._url(str(report.id)),
            data={"title": "Externally edited title"},
            format="json",
            headers={"X-PostHog-Client": "mcp", "X-Posthog-Mcp-Client-Name": "codex"},
        )

        assert response.status_code == status.HTTP_200_OK
        artefacts = self._artefacts(report, SignalReportArtefact.ArtefactType.TITLE_CHANGE)
        assert len(artefacts) == 1
        assert artefacts[0].actor_kind == "agent"
        assert artefacts[0].actor_agent == "codex"
        assert artefacts[0].created_by_id == self.user.id
        assert artefacts[0].task_id is None

    @parameterized.expand([("title_change",), ("summary_change",)])
    def test_change_artefacts_are_read_only_via_artefact_api(self, artefact_type):
        # Edit-history artefacts are system-generated; the generic artefact write API must refuse
        # them so a caller can't fabricate edits that never happened.
        report = self._create_report()
        response = self.client.post(
            self._artefacts_url(str(report.id)),
            data=json.dumps({"artefact_type": artefact_type, "content": {}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "read-only" in response.json()["error"]


class TestSignalReportPrEndpoints(APIBaseTest):
    @patch("products.signals.backend.report_assignments.GitHubIntegration.first_for_team_repository", return_value=None)
    def test_selecting_a_linked_pr_and_rejecting_another_reports_pr(self, _integration):
        report = self._create_report(with_pr=False)
        other_report = self._create_report(with_pr=False)
        linked = self.client.post(
            f"/api/projects/{self.team.id}/signals/reports/{report.id}/claim/",
            {"pull_requests": ["https://github.com/example/app/pull/1", "https://github.com/example/sdk/pull/2"]},
            format="json",
        ).json()["pull_requests"]
        selected = next(pr for pr in linked if pr["url"].endswith("/2"))
        with patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository") as integration:
            integration.return_value.get_pull_request_checks.return_value = {
                "success": True,
                "checks": [],
                "has_conflict": False,
            }
            response = self.client.get(f"{self._checks_url(str(report.id))}?pull_request_id={selected['id']}")
            assert response.status_code == 200
            integration.return_value.get_pull_request_checks.assert_called_once_with("example/sdk", 2)
            assert (
                self.client.get(
                    f"{self._checks_url(str(other_report.id))}?pull_request_id={selected['id']}"
                ).status_code
                == 404
            )

    def _create_report(self, report_status: str = SignalReport.Status.READY, *, with_pr: bool = True) -> SignalReport:
        report = SignalReport.objects.create(
            team=self.team,
            status=report_status,
            title="Test report",
            summary="Test summary",
            signal_count=1,
        )
        if with_pr:
            SignalReportAssignment.all_teams.create(
                team=self.team,
                report=report,
                pr_url="https://github.com/PostHog/posthog/pull/7",
                repository="PostHog/posthog",
                pr_number=7,
                pr_state=SignalReportAssignment.PrState.OPEN,
            )
        return report

    def _checks_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/pr_checks/"

    def _comments_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/pr_comments/"

    def _review_comment_url(self, report_id: str, comment_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/pr_review_comments/{comment_id}/"

    @parameterized.expand(
        [
            ("edit_other_pr", "patch", "", {"body": "edited"}, "8", status.HTTP_404_NOT_FOUND),
            ("delete_other_pr", "delete", "", None, "8", status.HTTP_404_NOT_FOUND),
            ("react_other_pr", "post", "reactions/", {"content": "+1"}, "8", status.HTTP_404_NOT_FOUND),
            ("unreact_other_pr", "delete", "reactions/5/", None, "8", status.HTTP_404_NOT_FOUND),
            ("delete_own_pr", "delete", "", None, "7", status.HTTP_204_NO_CONTENT),
        ]
    )
    def test_review_comment_writes_are_scoped_to_the_reports_pr(
        self, _name, method, suffix, payload, comment_pr, expected_status
    ):
        report = self._create_report()
        UserIntegration.objects.create(user=self.user, kind=UserIntegration.IntegrationKind.GITHUB, integration_id="42")
        user_github = patch("products.signals.backend.views.UserGitHubIntegration").start()
        self.addCleanup(patch.stopall)
        user_github.return_value.get_pull_request_review_comment.return_value = {
            "success": True,
            "comment": {
                "id": 99,
                "pull_request_url": f"https://api.github.com/repos/PostHog/posthog/pulls/{comment_pr}",
            },
        }
        user_github.return_value.delete_pull_request_review_comment.return_value = {"success": True}

        response = getattr(self.client, method)(
            self._review_comment_url(str(report.id), "99") + suffix, data=payload, format="json"
        )

        assert response.status_code == expected_status

    @parameterized.expand(
        [
            ("create", "post", "", {"body": "hi", "in_reply_to": "1"}),
            ("edit", "patch", "99/", {"body": "edited"}),
            ("delete", "delete", "99/", None),
            ("react", "post", "99/reactions/", {"content": "+1"}),
            ("unreact", "delete", "99/reactions/5/", None),
        ]
    )
    def test_sandbox_oauth_token_cannot_write_review_comments_as_the_user(self, _name, method, suffix, payload):
        report = self._create_report()
        UserIntegration.objects.create(user=self.user, kind=UserIntegration.IntegrationKind.GITHUB, integration_id="42")
        user_github = patch("products.signals.backend.views.UserGitHubIntegration").start()
        self.addCleanup(patch.stopall)
        authenticate_as_sandbox_token(self)

        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/signals/reports/{report.id}/pr_review_comments/{suffix}",
            data=payload,
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        user_github.assert_not_called()

    def test_personal_api_key_cannot_write_review_comments_as_the_user(self):
        report = self._create_report()
        UserIntegration.objects.create(user=self.user, kind=UserIntegration.IntegrationKind.GITHUB, integration_id="42")
        user_github = patch("products.signals.backend.views.UserGitHubIntegration").start()
        self.addCleanup(patch.stopall)
        key_value = self.create_personal_api_key_with_scopes(["task:read", "task:write"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key_value}")

        response = self.client.post(
            f"/api/projects/{self.team.id}/signals/reports/{report.id}/pr_review_comments/",
            data={"body": "hi", "in_reply_to": "1"},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        user_github.assert_not_called()

    def test_pr_checks_404_when_report_has_no_implementation_pr(self):
        report = self._create_report(with_pr=False)

        response = self.client.get(self._checks_url(str(report.id)))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand([("checks", "_checks_url"), ("comments", "_comments_url")])
    def test_pr_detail_404_when_no_integration_can_access_repo(self, _name: str, url_method: str) -> None:
        report = self._create_report()
        with patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository", return_value=None):
            response = self.client.get(getattr(self, url_method)(str(report.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json() == {
            "code": "github_repository_inaccessible",
            "error": (
                "PostHog's GitHub connection can't access PostHog/posthog. A project admin must give the GitHub app "
                "access to this repository, or reconnect GitHub."
            ),
            "remediation_url": f"/project/{self.team.id}/settings/project-integrations",
        }

    @parameterized.expand(
        [
            ("checks_lookup", "_checks_url", "get_pull_request_checks", "lookup"),
            ("comments_lookup", "_comments_url", "get_pull_request_comments", "lookup"),
            ("checks_fetch", "_checks_url", "get_pull_request_checks", "fetch"),
            ("comments_fetch", "_comments_url", "get_pull_request_comments", "fetch"),
        ]
    )
    def test_pr_detail_403_when_github_installation_is_unavailable(
        self, _name: str, url_method: str, fetch_name: str, stage: str
    ) -> None:
        report = self._create_report()
        github = patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository").start()
        self.addCleanup(patch.stopall)
        if stage == "lookup":
            github.side_effect = GitHubInstallationUnavailableError("token refresh after 401 failed")
        else:
            getattr(github.return_value, fetch_name).side_effect = GitHubIntegrationError(
                "token refresh after 401 failed"
            )
            github.return_value.installation_unavailable.return_value = True

        response = self.client.get(getattr(self, url_method)(str(report.id)))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json() == {
            "code": "github_installation_unavailable",
            "error": (
                "PostHog's GitHub connection is suspended or was uninstalled. A project admin must reconnect GitHub."
            ),
            "remediation_url": f"/project/{self.team.id}/settings/project-integrations",
        }

    @parameterized.expand([("checks", "_checks_url"), ("comments", "_comments_url")])
    def test_pr_detail_502_when_github_lookup_errors(self, _name: str, url_method: str) -> None:
        report = self._create_report()
        with patch(
            "products.signals.backend.views.GitHubIntegration.first_for_team_repository",
            side_effect=GitHubIntegrationError("unavailable", status_code=503),
        ):
            response = self.client.get(getattr(self, url_method)(str(report.id)))
        assert response.status_code == status.HTTP_502_BAD_GATEWAY

    def test_pr_checks_503_when_egress_budget_sheds_request(self):
        report = self._create_report()
        with patch(
            "products.signals.backend.views.GitHubIntegration.first_for_team_repository",
            side_effect=GitHubEgressBudgetExhausted("shed"),
        ):
            response = self.client.get(self._checks_url(str(report.id)))
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_pr_checks_503_when_egress_budget_sheds_fetch(self):
        report = self._create_report()
        github = patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository").start()
        self.addCleanup(patch.stopall)
        github.return_value.get_pull_request_checks.side_effect = GitHubEgressBudgetExhausted("shed")

        response = self.client.get(self._checks_url(str(report.id)))

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    @parameterized.expand([("assignment",), ("legacy",), ("claim",)])
    def test_pr_checks_success_returns_checks(self, source: str):
        report = self._create_report()
        if source != "assignment":
            SignalReportAssignment.objects.for_team(self.team.id).filter(report=report).delete()
            Task = apps.get_model("tasks", "Task")
            TaskRun = apps.get_model("tasks", "TaskRun")
            task = Task.objects.create(team=self.team, title="Implementation", description="Fix a bug")
            TaskRun.objects.create(
                team=self.team, task=task, output={"pr_url": "https://github.com/PostHog/posthog/pull/7"}
            )
            SignalReportTask.objects.create(team=self.team, report=report, task=task, relationship="implementation")
            if source == "claim":
                SignalReportAssignment.objects.for_team(self.team.id).create(team=self.team, report=report)
        github = patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository").start()
        self.addCleanup(patch.stopall)
        checks = [{"name": "unit", "status": "completed", "conclusion": "success", "url": "https://gh/1"}]
        github.return_value.get_pull_request_checks.return_value = {
            "success": True,
            "checks": checks,
            "has_conflict": True,
        }

        response = self.client.get(self._checks_url(str(report.id)))
        cached_response = self.client.get(self._checks_url(str(report.id)))

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"checks": checks, "has_conflict": True}
        assert cached_response.status_code == status.HTTP_200_OK
        assert cached_response.json() == {"checks": checks, "has_conflict": True}
        assert github.return_value.get_pull_request_checks.call_args.args == ("PostHog/posthog", 7)
        github.return_value.get_pull_request_checks.assert_called_once()
        github.assert_called_once_with(
            self.team.id,
            "PostHog/posthog",
            source="signals_pr_detail",
            priority=Priority.NORMAL,
        )

    @parameterized.expand(
        [
            (f"{endpoint}_{visibility}", url_attr, fetch_name, body, report_status, flag_enabled, expected_status)
            for endpoint, url_attr, fetch_name, body in [
                ("checks", "_checks_url", "get_pull_request_checks", {"checks": [], "has_conflict": False}),
                ("comments", "_comments_url", "get_pull_request_comments", {"comments": []}),
            ]
            for visibility, report_status, flag_enabled, expected_status in [
                ("suppressed", SignalReport.Status.SUPPRESSED, False, status.HTTP_200_OK),
                ("monitoring_disabled", SignalReport.Status.MONITORING, False, status.HTTP_200_OK),
                ("monitoring_enabled", SignalReport.Status.MONITORING, True, status.HTTP_200_OK),
            ]
        ]
    )
    def test_pr_reads_follow_report_visibility(
        self,
        _name: str,
        url_attr: str,
        fetch_name: str,
        body: dict,
        report_status: str,
        flag_enabled: bool,
        expected_status: int,
    ) -> None:
        report = self._create_report(report_status=report_status)
        with (
            patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository") as github,
            patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=flag_enabled),
        ):
            fetch = getattr(github.return_value, fetch_name)
            fetch.return_value = {"success": True, **body}
            response = self.client.get(getattr(self, url_attr)(str(report.id)))

        assert response.status_code == expected_status
        if expected_status == status.HTTP_200_OK:
            assert response.json() == body
            fetch.assert_called_once_with("PostHog/posthog", 7)
        else:
            github.assert_not_called()

    def test_pr_checks_maps_upstream_failure_to_502(self):
        report = self._create_report()
        github = patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository").start()
        self.addCleanup(patch.stopall)
        github.return_value.get_pull_request_checks.return_value = {"success": False, "error": "boom"}
        github.return_value.installation_unavailable.return_value = False

        response = self.client.get(self._checks_url(str(report.id)))

        assert response.status_code == status.HTTP_502_BAD_GATEWAY

    def test_pr_checks_missing_permission_returns_remediation_for_selected_legacy_task_output(self):
        report = self._create_report()
        SignalReportAssignment.objects.for_team(self.team.id).filter(report=report).delete()
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(team=self.team, title="Implementation", description="Fix a bug")
        TaskRun.objects.create(team=self.team, task=task, output={"pr_url": "https://github.com/example/legacy/pull/7"})
        SignalReportTask.objects.create(team=self.team, report=report, task=task, relationship="implementation")
        selected_pr_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"signals:{self.team.id}:example/legacy:7"))
        github = patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository").start()
        self.addCleanup(patch.stopall)
        github.return_value.get_pull_request_checks.return_value = {
            "success": False,
            "error_code": "github_checks_permission_missing",
        }

        response = self.client.get(f"{self._checks_url(str(report.id))}?pull_request_id={selected_pr_id}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json() == {
            "code": "github_checks_permission_missing",
            "error": (
                "GitHub can't read pull request checks. A project admin must reconnect GitHub and grant the Checks "
                "permission."
            ),
            "remediation_url": f"/project/{self.team.id}/settings/project-integrations",
        }
        github.return_value.get_pull_request_checks.assert_called_once_with("example/legacy", 7)

    def test_pr_comments_success_returns_comments(self):
        report = self._create_report()
        github = patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository").start()
        self.addCleanup(patch.stopall)
        comments: list[dict[str, object]] = [
            {
                "id": "1",
                "author": "alice",
                "author_avatar_url": None,
                "body": "lgtm",
                "created_at": "2026-07-06T09:00:00Z",
                "url": "https://gh/c/1",
                "comment_type": "conversation",
                "path": None,
                "line": None,
                "start_line": None,
                "side": None,
                "diff_hunk": None,
                "in_reply_to_id": None,
                "commit_id": None,
                "reactions": [],
            }
        ]
        github.return_value.get_pull_request_comments.return_value = {"success": True, "comments": comments}

        response = self.client.get(self._comments_url(str(report.id)))

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"comments": comments}


class TestPrCiStatusReportIdsParsing(SimpleTestCase):
    @parameterized.expand(
        [
            ("missing", None),
            ("blank", "   "),
            ("only_separators", ",,"),
            ("not_a_uuid", "not-a-uuid"),
            ("one_bad_id_among_good_ones", "3f1e0f4a-0000-4000-8000-000000000001,nope"),
        ]
    )
    def test_an_unusable_report_ids_param_is_rejected(self, _name, raw):
        # A list scan asks about ids it holds, so a malformed list is the caller's bug. Answering for
        # the ids that happen to parse would hide it behind rows that quietly never show CI state.
        with self.assertRaises(exceptions.ValidationError):
            parse_pr_ci_status_report_ids(raw)

    def test_more_ids_than_one_request_may_ask_about_are_rejected(self):
        raw = ",".join(str(uuid.uuid4()) for _ in range(PR_CI_STATUS_MAX_REPORTS + 1))
        with self.assertRaises(exceptions.ValidationError):
            parse_pr_ci_status_report_ids(raw)

    def test_padded_ids_are_accepted(self):
        report_id = uuid.uuid4()
        assert parse_pr_ci_status_report_ids(f" {report_id} , {report_id} ") == [report_id, report_id]


class TestSignalReportPrCiStatuses(APIBaseTest):
    def setUp(self):
        super().setUp()
        # The resolved statuses are cached per team, repo, and PR, so a test must not read what an
        # earlier one warmed.
        cache.clear()
        self.addCleanup(cache.clear)

    def _create_report(self, title: str) -> SignalReport:
        return SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.READY,
            title=title,
            summary="Test summary",
            signal_count=1,
        )

    def _url(self, report_ids) -> str:
        query = urlencode({"report_ids": ",".join(str(report_id) for report_id in report_ids)})
        return f"/api/projects/{self.team.id}/signals/reports/pr_ci_statuses/?{query}"

    @staticmethod
    def _pr(number: int, *, merged: bool = False) -> ImplementationPr:
        return ImplementationPr(url=f"https://github.com/PostHog/posthog/pull/{number}", merged=merged)

    def _patch_github(self):
        github = patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository").start()
        self.addCleanup(patch.stopall)
        return github

    def test_open_prs_resolve_in_one_batch_and_everything_else_is_left_out(self):
        # The mapping is the whole contract: a report has to get its own PR's CI state, and a merged
        # or PR-less report must not be painted at all. One GitHub call covers the page.
        red = self._create_report("red")
        green = self._create_report("green")
        landed = self._create_report("landed")
        without_pr = self._create_report("no pr")
        github = self._patch_github()
        github.return_value.get_pull_request_ci_statuses.side_effect = lambda references: {
            reference: _ci_status("failing" if reference.number == 7 else "passing") for reference in references
        }

        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={
                str(red.id): [self._pr(6), self._pr(7)],
                str(green.id): [self._pr(8)],
                str(landed.id): [self._pr(9, merged=True)],
            },
        ):
            response = self.client.get(self._url([red.id, green.id, landed.id, without_pr.id]))

        assert response.status_code == status.HTTP_200_OK
        assert sorted(response.json()["statuses"], key=lambda entry: entry["report_id"]) == sorted(
            [
                {"report_id": str(red.id), "ci_status": "failing"},
                {"report_id": str(green.id), "ci_status": "passing"},
            ],
            key=lambda entry: entry["report_id"],
        )
        github.return_value.get_pull_request_ci_statuses.assert_called_once()
        requested = github.return_value.get_pull_request_ci_statuses.call_args.args[0]
        assert sorted(reference.number for reference in requested) == [6, 7, 8]
        github.assert_called_once_with(
            self.team.id,
            "PostHog/posthog",
            source="signals_pr_ci_status",
            priority=Priority.NORMAL,
        )

    @parameterized.expand(
        [
            ("failing", ["passing", "failing"], "failing"),
            ("pending", ["passing", "pending"], "pending"),
            ("incomplete", ["passing", None], None),
            ("known_failure", ["failing", None], "failing"),
            ("no_checks", ["passing", "none"], "none"),
        ]
    )
    def test_stack_ci_never_hides_secondary_or_unreadable_pr(self, _name, states, expected):
        report = self._create_report("stack")
        github = self._patch_github()
        github.return_value.get_pull_request_ci_statuses.side_effect = lambda refs: {
            ref: _ci_status(states[ref.number - 1]) for ref in refs if states[ref.number - 1] is not None
        }
        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={
                str(report.id): [
                    self._pr(1),
                    self._pr(2),
                    ImplementationPr(url="https://github.com/PostHog/posthog/pull/3", state="closed", merged=False),
                ]
            },
        ):
            response = self.client.get(self._url([report.id]))
        assert response.status_code == 200
        assert response.json()["statuses"] == (
            [{"report_id": str(report.id), "ci_status": expected}] if expected else []
        )

    def test_a_second_scan_reads_the_cached_status_instead_of_calling_github(self):
        # Every list load and poll would otherwise cost a GitHub call per open PR.
        report = self._create_report("cached")
        github = self._patch_github()
        github.return_value.get_pull_request_ci_statuses.side_effect = lambda references: dict.fromkeys(
            references, _ci_status("passing")
        )

        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={str(report.id): [self._pr(7)]},
        ):
            first = self.client.get(self._url([report.id]))
            second = self.client.get(self._url([report.id]))

        assert first.json() == second.json() == {"statuses": [{"report_id": str(report.id), "ci_status": "passing"}]}
        github.return_value.get_pull_request_ci_statuses.assert_called_once()

    @parameterized.expand(
        [
            ("no_integration_reaches_the_repository", "lookup", None),
            ("the_lookup_is_rate_limited", "lookup", GitHubRateLimitError("slow down")),
            ("the_lookup_is_shed", "lookup", GitHubEgressBudgetExhausted("shed")),
            ("the_fetch_is_rate_limited", "fetch", GitHubRateLimitError("slow down")),
            ("the_fetch_is_shed", "fetch", GitHubEgressBudgetExhausted("shed")),
            ("the_fetch_fails_upstream", "fetch", Exception("boom")),
        ]
    )
    def test_the_list_still_loads_when(self, _name, failing_step, failure):
        # CI state decorates a list the reader already has. A GitHub problem has to cost them the
        # glyph, never the list.
        report = self._create_report("unreachable")
        github = self._patch_github()
        if failing_step == "lookup":
            github.return_value = None
            github.side_effect = failure
        else:
            github.return_value.get_pull_request_ci_statuses.side_effect = failure

        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={str(report.id): [self._pr(7)]},
        ):
            response = self.client.get(self._url([report.id]))

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"statuses": []}

    def test_a_batch_that_landed_before_a_rate_limit_is_kept(self):
        # An inbox wider than one GraphQL batch splits into several calls. Throwing away the batch
        # GitHub already answered for would cost every row its glyph, and the next poll would buy the
        # same answer again while GitHub is still limiting us.
        batch_size = GitHubIntegration.PR_CI_STATUS_BATCH_SIZE
        reports = [self._create_report(f"pr {n}") for n in range(batch_size + 1)]
        pr_by_report = {str(report.id): [self._pr(n + 1)] for n, report in enumerate(reports)}
        github = self._patch_github()
        calls: list[int] = []

        def fetch(references):
            calls.append(len(references))
            if len(calls) > 1:
                raise GitHubRateLimitError("slow down")
            return dict.fromkeys(references, _ci_status("passing"))

        github.return_value.get_pull_request_ci_statuses.side_effect = fetch
        url = self._url([report.id for report in reports])

        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value=pr_by_report,
        ):
            first = self.client.get(url)
            # The batch that never went out is not remembered as unreadable, because nothing was
            # learned about it, so it resolves as soon as GitHub answers again.
            github.return_value.get_pull_request_ci_statuses.side_effect = lambda references: dict.fromkeys(
                references, _ci_status("passing")
            )
            second = self.client.get(url)

        assert calls == [batch_size, 1]
        assert len(first.json()["statuses"]) == batch_size
        assert len(second.json()["statuses"]) == batch_size + 1

    def test_another_teams_report_is_never_answered_for(self):
        other_team = Team.objects.create(organization=self.organization, name="other")
        other_report = SignalReport.objects.create(
            team=other_team, status=SignalReport.Status.READY, title="theirs", summary="s", signal_count=1
        )
        github = self._patch_github()

        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={str(other_report.id): [self._pr(7)]},
        ) as fetch_pr_state:
            response = self.client.get(self._url([other_report.id]))

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"statuses": []}
        fetch_pr_state.assert_not_called()
        github.assert_not_called()

    def test_a_malformed_report_ids_param_is_a_400(self):
        # Wiring guard for the parsing covered in TestPrCiStatusReportIdsParsing.
        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/pr_ci_statuses/?report_ids=nope")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand([("resolved", SignalReport.Status.RESOLVED), ("failed", SignalReport.Status.FAILED)])
    def test_a_terminal_report_costs_no_github_call(self, _name, report_status):
        # Its pull request has landed or been closed, so the pill never shows a CI glyph for it and
        # the fetch would be spent on something no reader can act on.
        report = self._create_report("terminal")
        SignalReport.objects.filter(id=report.id).update(status=report_status)
        github = self._patch_github()

        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={str(report.id): [self._pr(7)]},
        ) as fetch_pr_state:
            response = self.client.get(self._url([report.id]))

        assert response.json() == {"statuses": []}
        fetch_pr_state.assert_not_called()
        github.assert_not_called()

    @parameterized.expand(
        [
            ("rate_limited", GitHubRateLimitError("slow down")),
            ("shed", GitHubEgressBudgetExhausted("shed")),
            ("failing_upstream", Exception("boom")),
        ]
    )
    def test_a_lookup_that_never_reached_github_is_asked_again(self, _name, failure):
        # A lookup that was throttled, shed, or failed learned nothing about the repository. Recording
        # it as unreadable would hold the glyph off the row for the whole five-minute window, over a
        # condition that usually clears within one poll.
        report = self._create_report("transient")
        github = self._patch_github()
        github.side_effect = failure

        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={str(report.id): [self._pr(7)]},
        ):
            first = self.client.get(self._url([report.id]))
            github.side_effect = None
            github.return_value.get_pull_request_ci_statuses.side_effect = lambda references: dict.fromkeys(
                references, _ci_status("passing")
            )
            second = self.client.get(self._url([report.id]))

        assert first.json() == {"statuses": []}
        assert second.json() == {"statuses": [{"report_id": str(report.id), "ci_status": "passing"}]}

    def test_a_pull_request_github_cannot_read_is_not_probed_again(self):
        # The repository probe and the query would otherwise run on every list load and every poll
        # for a pull request that is never going to resolve.
        report = self._create_report("unreadable")
        github = self._patch_github()
        github.return_value = None

        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={str(report.id): [self._pr(7)]},
        ):
            first = self.client.get(self._url([report.id]))
            second = self.client.get(self._url([report.id]))

        assert first.json() == second.json() == {"statuses": []}
        github.assert_called_once()
