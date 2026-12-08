from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.apps import apps
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from social_django.models import UserSocialAuth
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.egress.browserless.transport import BrowserlessEgressBudgetExhausted
from posthog.mcp_tool_definitions import get_mcp_tool_definitions
from posthog.models import OAuthApplication
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import Integration
from posthog.models.oauth import OAuthAccessToken, find_oauth_access_token
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.scopes.catalog import APIScopeObject
from posthog.temporal.oauth import (
    ARRAY_APP_CLIENT_ID_DEV,
    ARRAY_APP_CLIENT_ID_EU,
    ARRAY_APP_CLIENT_ID_US,
    SCOUT_GRANTABLE_WRITE_SCOPES,
    SCOUT_SCOPE_PRESETS,
    PosthogMcpScopes,
    create_oauth_access_token_for_user,
)
from posthog.test.anti_ssrf import mock_anti_ssrf_dns_lookup

from products.access_control.backend.facade.user_access_control import AccessControlLevel, UserAccessControl
from products.engineering_analytics.backend.facade.contracts import GitHubTeamMembership, GitHubTeamRoster
from products.signals.backend.daily_limit import DailyReportLimitGate
from products.signals.backend.models import (
    SignalProjectProfile,
    SignalReport,
    SignalReportArtefact,
    SignalReportCheck,
    SignalScoutConfig,
    SignalScoutEmission,
    SignalScoutNote,
    SignalScoutRun,
    SignalScratchpad,
    SignalScratchpadRevision,
    SignalSpend,
)
from products.signals.backend.pipeline_identity import AI_STAGE_RESEARCH
from products.signals.backend.presentation.spend import MonthlyUsageQuerySerializer
from products.signals.backend.quota import SelfDrivingQuotaGate
from products.signals.backend.scout_harness.config_registry import register_missing_configs
from products.signals.backend.scout_harness.derived_metadata import DERIVED_METADATA_KEY, stamp_derived_metadata
from products.signals.backend.scout_harness.lazy_seed import (
    HARNESS_SEEDED_BY,
    SyncResult,
    _compute_row_hash,
    canonical_skill_names,
    discover_canonical_skills,
)
from products.signals.backend.scout_harness.lifecycle_lock import user_holds_scout_lifecycle_claims
from products.signals.backend.scout_harness.limits import (
    MAX_ENABLED_SCOUTS_PER_TEAM,
    MAX_RUN_NOTE_CHARS,
    STALE_RUN_CUTOFF_S,
)
from products.signals.backend.scout_harness.note_targets import PIPELINE_AUDIENCE_REPORT_RESEARCH as PIPELINE_AUDIENCE
from products.signals.backend.scout_harness.prompt import FOLLOWUP_KEY_PREFIX, MEMORY_UPKEEP_SCOUT
from products.signals.backend.scout_harness.serializers import (
    SearchMemoryQuerySerializer,
    SignalScoutConfigUpdateSerializer,
    SignalScoutRunSummarySerializer,
    SignalScoutSlackDestinationSerializer,
)
from products.signals.backend.scout_harness.skill_loader import SIGNALS_SCOUT_SKILL_PREFIX
from products.signals.backend.scout_harness.team_limits import MAX_RUNS_PER_TEAM_PER_TICK
from products.signals.backend.scout_harness.tools import structured_output as structured_output_tool
from products.signals.backend.scout_harness.tools.lighthouse import MAX_AUDITS_PER_RUN, RUN_AUDIT_COUNT_KEY
from products.signals.backend.scout_harness.tools.profile import compute_project_profile
from products.signals.backend.scout_harness.tools.runs import RUN_SUMMARY_LEAD_CHARS, run_summary_lead
from products.signals.backend.scout_harness.tools.scratchpad import NOT_IN_USE_WRITES_KEY
from products.signals.backend.scout_harness.tools.structured_output import STRUCTURED_OUTPUT_COUNT_KEY
from products.signals.backend.scout_harness.trial_state import initial_trial_state
from products.signals.backend.spend_reporting import SpendReporting
from products.signals.backend.temporal.signal_queries import fetch_report_ids_for_source_ids
from products.skills.backend.models.skills import LLMSkill, LLMSkillOwner

if TYPE_CHECKING:
    from products.tasks.backend.models import TaskRun


def _authenticate_as_scout(
    test: APIBaseTest,
    *,
    scopes: PosthogMcpScopes = "signals_scout",
    sandbox_task_id: UUID | None = None,
    team_id: int | None = None,
) -> None:
    """Auth the test client with a scout-internal token, mirroring how the harness sandbox
    reaches these endpoints in production. The emit action requires `signal_scout_internal:write`
    and the scratchpad writes `signal_scratchpad_internal:write` — both are server-mint-only and
    reject session auth, so the default `APIBaseTest` force-login isn't enough for the write
    surface — only reads pass on a session. `logout()` first so the token is the sole credential
    on every request.

    `scopes` selects the posture: the default `signals_scout` covers emit-signal / scratchpad;
    pass `signals_scout_reports` (the report-channel posture, which adds `signal_scout_report:write`)
    to exercise the emit-report / edit-report surface.

    `sandbox_task_id` binds the token to a task, which is how a report-pipeline run is minted and
    the only way the scratchpad write path can resolve its writer identity.

    `team_id` confines the token to a team other than the test's own, which is how a child
    environment's token is minted.
    """
    # `create_oauth_access_token_for_user` resolves the Array app by `get_instance_region()`,
    # which isn't deterministic across test contexts — create the app for every region client
    # id so the lookup always resolves.
    for client_id in (ARRAY_APP_CLIENT_ID_DEV, ARRAY_APP_CLIENT_ID_US, ARRAY_APP_CLIENT_ID_EU):
        OAuthApplication.objects.get_or_create(
            client_id=client_id,
            defaults={
                "name": "Array Test App",
                "client_type": OAuthApplication.CLIENT_PUBLIC,
                "authorization_grant_type": OAuthApplication.GRANT_AUTHORIZATION_CODE,
                "redirect_uris": "https://app.posthog.com/callback",
                # RS256 is enforced by the `enforce_rs256_algorithm` DB constraint.
                "algorithm": "RS256",
            },
        )
    token = create_oauth_access_token_for_user(
        test.user,
        team_id if team_id is not None else test.team.id,
        scopes=scopes,
        include_internal_scopes=True,
        sandbox_task_id=sandbox_task_id,
    )
    if sandbox_task_id is not None:
        access_token = find_oauth_access_token(token)
        assert access_token is not None
        TaskRun = apps.get_model("tasks", "TaskRun")
        run = (
            TaskRun.objects.filter(task_id=sandbox_task_id, team_id=team_id if team_id is not None else test.team.id)
            .order_by("-created_at", "-id")
            .first()
        )
        if run is not None:
            TaskRun.update_state_atomic(
                run.id,
                updates={
                    "sandbox_oauth_token_ids": [
                        *(run.state or {}).get("sandbox_oauth_token_ids", []),
                        str(access_token.pk),
                    ]
                },
            )
    test.client.logout()
    test.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")


def _make_task_run(team: Team, *, status: str | None = None) -> TaskRun:
    Task = apps.get_model("tasks", "Task")
    TaskRun = apps.get_model("tasks", "TaskRun")
    task = Task.objects.create(
        team=team,
        title="scout run",
        description="scout run",
        origin_product=Task.OriginProduct.SIGNALS_SCOUT,
    )
    task_run = TaskRun.objects.create(task=task, team=team)
    if status is not None:
        TaskRun.objects.filter(id=task_run.id).update(status=status)
        task_run.refresh_from_db()
    return task_run


def _make_run(team: Team, *, task_run_status: str | None = None, **overrides) -> SignalScoutRun:
    """Build a SignalScoutRun bridge row whose TaskRun is in the given status."""
    TaskRun = apps.get_model("tasks", "TaskRun")
    if task_run_status is None:
        task_run_status = TaskRun.Status.IN_PROGRESS
    config, _ = SignalScoutConfig.objects.get_or_create(
        team=team, skill_name="signals-scout-general", defaults={"emit": True}
    )
    task_run = _make_task_run(team, status=task_run_status)
    defaults: dict = {
        "task_run": task_run,
        "scout_config": config,
        "skill_name": "signals-scout-general",
        "skill_version": 1,
    }
    defaults.update(overrides)
    if metadata := defaults.get("metadata"):
        marker = metadata.get("scout_trial")
        if isinstance(marker, dict) and marker.get("version") == 1:
            marker = {"launch_id": str(uuid4()), **marker}
            defaults["metadata"] = {**metadata, "scout_trial": marker}
            defaults.setdefault("trial_state", initial_trial_state())
            task = defaults["task_run"].task
            task.origin_key = f"scout-trial:{marker['launch_id']}"
            task.save(update_fields=["origin_key"])
    return SignalScoutRun.objects.create(team=team, **defaults)


class TestScoutRunMetadataSerializer(SimpleTestCase):
    @parameterized.expand(
        [("absent", {}), ("denied", {"may_read_reports": False}), ("allowed", {"may_read_reports": True})]
    )
    def test_report_briefs_require_explicit_permission_context(self, _name: str, context: dict[str, bool]) -> None:
        metadata = {"triggered_by": "check", "run_note": "Report context", "model": "example-model"}
        result = SignalScoutRunSummarySerializer(context=context).fields["metadata"].to_representation(metadata)
        assert ("run_note" in result) is context.get("may_read_reports", False)
        assert result["model"] == "example-model"
        assert metadata["run_note"] == "Report context"


class TestRunSummaryLead(SimpleTestCase):
    @parameterized.expand(
        [
            ("short", "Checked  /checkout\n- nothing new", "Checked /checkout - nothing new"),
            ("empty", None, ""),
            ("long", "word " * 200, ("word " * 120).strip() + "…"),
        ]
    )
    def test_lead_is_one_bounded_line(self, _name: str, summary: str | None, expected: str) -> None:
        lead = run_summary_lead(summary)
        assert lead == expected
        assert len(lead) <= RUN_SUMMARY_LEAD_CHARS + 1


class TestScoutHarnessRunsAPI(APIBaseTest):
    @parameterized.expand(
        [
            ("scout_only", ["signal_scout:read"], False, False),
            ("report_scope", ["signal_scout:read", "task:read"], False, True),
            ("rbac_denied", None, True, False),
            ("session", None, False, True),
        ]
    )
    def test_history_respects_report_permissions_for_check_briefs(
        self, _name: str, scopes: list[str] | None, deny_reports: bool, allowed: bool
    ) -> None:
        check_run = _make_run(
            self.team, metadata={"triggered_by": "check", "run_note": "Checkout report: resolution note"}
        )
        monitoring_run = _make_run(
            self.team, metadata={"triggered_by": "monitoring", "run_note": "Monitoring report context"}
        )
        manual_run = _make_run(self.team, metadata={"triggered_by": "manual", "run_note": "Ordinary scout steering"})
        if scopes is not None:
            raw = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="history", user=self.user, secure_value=hash_key_value(raw), scopes=scopes
            )
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        real_check = UserAccessControl.check_access_level_for_resource

        def resource_access(
            access: UserAccessControl, resource: APIScopeObject, required_level: AccessControlLevel
        ) -> bool:
            return False if deny_reports and resource == "task" else real_check(access, resource, required_level)

        with patch.object(
            UserAccessControl, "check_access_level_for_resource", autospec=True, side_effect=resource_access
        ):
            for url in [self._list_url(), self._list_url() + "recent-per-scout/", self._detail_url(str(check_run.id))]:
                response = self.client.get(url)
                assert response.status_code == status.HTTP_200_OK, response.content
                rows = response.json() if isinstance(response.json(), list) else [response.json()]
                by_id = {row["run_id"]: row for row in rows}
                assert ("run_note" in by_id[str(check_run.id)]["metadata"]) is allowed
                if str(monitoring_run.id) in by_id:
                    assert ("run_note" in by_id[str(monitoring_run.id)]["metadata"]) is allowed
                    assert by_id[str(manual_run.id)]["metadata"]["run_note"] == "Ordinary scout steering"

    @parameterized.expand([(False,), (True,)])
    def test_first_report_runs_are_available_through_the_api(self, is_staff: bool) -> None:
        self.user.is_staff = is_staff
        self.user.save()
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-first-report", enabled=False
        )
        run = _make_run(self.team, skill_name=config.skill_name, scout_config=config)
        run.task_run.task.internal = True
        run.task_run.task.save(update_fields=["internal"])
        ordinary = _make_run(self.team)
        response = self.client.get(self._list_url())
        assert response.status_code == 200
        assert {row["run_id"] for row in response.json()} == {str(run.id), str(ordinary.id)}
        assert self.client.get(self._detail_url(str(run.id))).status_code == 200
        assert (
            self.client.get(
                f"/api/projects/{self.team.id}/tasks/{run.task_run.task_id}/runs/{run.task_run_id}/"
            ).status_code
            == 200
        )
        response = self.client.get(self._list_url() + "recent-per-scout/")
        assert {row["run_id"] for row in response.json()} == {str(run.id), str(ordinary.id)}
        response = self.client.post(self._list_url() + "emissions/batch/", {"run_ids": [str(run.id)]}, format="json")
        assert response.status_code == 200

    def _list_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/"

    def _detail_url(self, run_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/{run_id}/"

    def test_list_returns_runs_for_team_newest_first(self) -> None:
        older = _make_run(self.team)
        newer = _make_run(self.team)
        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        ids = [row["run_id"] for row in response.json()]
        # newer first (created_at desc).
        assert ids == [str(newer.id), str(older.id)]

    def test_list_does_not_leak_runs_from_another_team(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        _make_run(other)
        own = _make_run(self.team)
        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        ids = [row["run_id"] for row in response.json()]
        assert ids == [str(own.id)]

    def test_list_limit_clamped_to_max(self) -> None:
        for _ in range(3):
            _make_run(self.team)
        response = self.client.get(f"{self._list_url()}?limit=2")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == 2

    def test_list_text_filter_matches_summary_ilike(self) -> None:
        keep = _make_run(self.team, summary="emit-free /checkout pass")
        _make_run(self.team, summary="LLM cost scan, all normal")
        response = self.client.get(f"{self._list_url()}?text=checkout")
        assert response.status_code == status.HTTP_200_OK
        ids = [row["run_id"] for row in response.json()]
        assert ids == [str(keep.id)]

    def test_list_text_matches_past_the_summary_lead(self) -> None:
        run = _make_run(self.team, summary=f"{'scanned the fleet ' * 50}then found the /checkout regression")
        response = self.client.get(self._list_url(), {"text": "checkout"})
        assert response.status_code == status.HTTP_200_OK
        [row] = response.json()
        assert row["run_id"] == str(run.id)
        assert "checkout" not in row["summary_lead"]
        assert row["summary_lead"].endswith("…")
        assert "summary_lead" not in self.client.get(self._detail_url(str(run.id))).json()

    def test_list_exclude_skill_name_applies_before_the_limit(self) -> None:
        sibling = _make_run(self.team, skill_name="signals-scout-errors", summary="checkout errors spiked")
        _make_run(self.team, skill_name="signals-scout-general", summary="checkout funnel looked fine")
        _make_run(self.team, skill_name="signals-scout-general", summary="checkout again, nothing new")
        response = self.client.get(
            self._list_url(), {"text": "checkout", "exclude_skill_name": "signals-scout-general", "limit": "1"}
        )
        assert response.status_code == status.HTTP_200_OK
        assert [row["run_id"] for row in response.json()] == [str(sibling.id)]

    def test_list_surfaces_emit_tally(self) -> None:
        _make_run(
            self.team,
            emitted_count=2,
            emitted_finding_ids=["f-a", "f-b"],
            emitted_report_ids=["r-1"],
            edited_report_ids=["r-2"],
        )
        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = response.json()[0]
        assert row["emitted_count"] == 2
        assert row["emitted_finding_ids"] == ["f-a", "f-b"]
        # Both report-id channels must surface through the serializer. Guards a real gap: these are
        # carried on the run DTO but were not declared on the serializer, so they were silently dropped
        # from the API/MCP response.
        assert row["emitted_report_ids"] == ["r-1"]
        assert row["edited_report_ids"] == ["r-2"]

    @parameterized.expand([("list",), ("detail",)])
    def test_deleted_reports_drop_out_of_the_touched_report_ids(self, surface: str) -> None:
        live = SignalReport.objects.create(team=self.team, title="Checkout 500s", status=SignalReport.Status.READY)
        deleted_author = SignalReport.objects.create(team=self.team, status=SignalReport.Status.DELETED)
        deleted_edit = SignalReport.objects.create(team=self.team, status=SignalReport.Status.DELETED)
        run = _make_run(
            self.team,
            emitted_report_ids=[str(live.id), str(deleted_author.id)],
            edited_report_ids=[str(deleted_edit.id)],
        )
        url = self._list_url() if surface == "list" else self._detail_url(str(run.id))
        response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        row = body[0] if surface == "list" else body
        assert row["emitted_report_ids"] == [str(live.id)]
        assert row["edited_report_ids"] == []

    @parameterized.expand([("emitted_true", "true"), ("emitted_false", "false")])
    def test_list_emitted_filter_keeps_only_the_matching_runs(self, _name: str, emitted_param: str) -> None:
        emitting = _make_run(self.team, emitted_count=1, emitted_finding_ids=["f-x"])
        quiet = _make_run(self.team)  # emitted_count defaults to 0
        response = self.client.get(f"{self._list_url()}?emitted={emitted_param}")
        assert response.status_code == status.HTTP_200_OK
        ids = [row["run_id"] for row in response.json()]
        expected = emitting if emitted_param == "true" else quiet
        assert ids == [str(expected.id)]

    def test_list_passes_report_status_and_cursor_filters_through(self) -> None:
        TaskRun = apps.get_model("tasks", "TaskRun")
        cursor = _make_run(self.team, task_run_status=TaskRun.Status.FAILED, edited_report_ids=["r-1"])
        older = _make_run(self.team, task_run_status=TaskRun.Status.CANCELLED, emitted_report_ids=["r-2"])
        _make_run(self.team, task_run_status=TaskRun.Status.FAILED)
        _make_run(self.team, task_run_status=TaskRun.Status.COMPLETED, edited_report_ids=["r-3"])
        cursor.refresh_from_db()
        SignalScoutRun.objects.filter(id=older.id).update(created_at=cursor.created_at)
        newer_id, older_id = sorted([cursor.id, older.id], reverse=True)

        response = self.client.get(
            self._list_url(),
            {
                "touched_report": "true",
                "status": "failed",
                "date_to": cursor.created_at.isoformat(),
                "before_id": str(newer_id),
            },
        )

        assert response.status_code == status.HTTP_200_OK
        assert [row["run_id"] for row in response.json()] == [str(older_id)]

    def test_list_rejects_before_id_without_date_to(self) -> None:
        response = self.client.get(self._list_url(), {"before_id": str(uuid.uuid4())})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_skill_name_filter_scopes_to_one_scout(self) -> None:
        errors = _make_run(self.team, skill_name="signals-scout-errors")
        _make_run(self.team, skill_name="signals-scout-llm")
        response = self.client.get(f"{self._list_url()}?skill_name=signals-scout-errors")
        assert response.status_code == status.HTTP_200_OK
        ids = [row["run_id"] for row in response.json()]
        assert ids == [str(errors.id)]

    def test_list_surfaces_error_and_failure_reason_for_failed_run(self) -> None:
        TaskRun = apps.get_model("tasks", "TaskRun")
        run = _make_run(self.team, task_run_status=TaskRun.Status.FAILED)
        TaskRun.objects.filter(id=run.task_run_id).update(error_message="boom: sandbox died\nstack line 2")
        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        row = response.json()[0]
        assert row["error"] == "boom: sandbox died\nstack line 2"
        assert row["failure_reason"] == "boom: sandbox died"

    def test_retrieve_returns_bridge_projection(self) -> None:
        TaskRun = apps.get_model("tasks", "TaskRun")
        run = _make_run(self.team, summary="looked at /checkout, nothing actionable")
        response = self.client.get(self._detail_url(str(run.id)))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["run_id"] == str(run.id)
        assert body["skill_name"] == "signals-scout-general"
        assert body["task_run_id"] == str(run.task_run_id)
        # Status flows from the linked TaskRun (default fixture sets IN_PROGRESS).
        assert body["status"] == TaskRun.Status.IN_PROGRESS
        assert body["summary"] == "looked at /checkout, nothing actionable"
        # Emit tally defaults surface even on a run that emitted nothing.
        assert body["emitted_count"] == 0
        assert body["emitted_finding_ids"] == []

    def test_retrieve_unknown_id_returns_404(self) -> None:
        response = self.client.get(self._detail_url("00000000-0000-0000-0000-000000000000"))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_other_teams_run_returns_404(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        run = _make_run(other)
        response = self.client.get(self._detail_url(str(run.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_malformed_run_id_returns_404(self) -> None:
        # Anything URL-safe that isn't a UUID must 404 cleanly — not 500 from
        # Django's UUIDField conversion blowing up on `.filter(id=...)`.
        for bad in ("not-a-uuid", "abc-def-ghi", "123", "deadbeef"):
            response = self.client.get(self._detail_url(bad))
            assert response.status_code == status.HTTP_404_NOT_FOUND, (
                f"expected 404 for {bad!r}, got {response.status_code}"
            )


def _make_emission(team: Team, run: SignalScoutRun, *, finding_id: str, **overrides) -> SignalScoutEmission:
    defaults: dict = {
        "description": "Checkout 500s post-deploy",
        "severity": "P1",
        "source_id": f"run:{run.id}:finding:{finding_id}",
    }
    defaults.update(overrides)
    return SignalScoutEmission.objects.create(team=team, scout_run=run, finding_id=finding_id, **defaults)


class TestScoutHarnessRunEmissionsAPI(APIBaseTest):
    def _emissions_url(self, run_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/{run_id}/emissions/"

    def test_returns_emissions_for_run_newest_first(self) -> None:
        run = _make_run(self.team, emitted_count=2, emitted_finding_ids=["f-a", "f-b"])
        _make_emission(self.team, run, finding_id="f-a")
        newer = _make_emission(self.team, run, finding_id="f-b", tags=["cost-spike"])
        response = self.client.get(self._emissions_url(str(run.id)))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert [row["finding_id"] for row in body] == ["f-b", "f-a"]
        first = body[0]
        assert first["run_id"] == str(run.id)
        assert first["description"] == "Checkout 500s post-deploy"
        assert "weight" not in first
        assert "confidence" not in first
        assert first["severity"] == "P1"
        assert first["tags"] == ["cost-spike"]
        assert first["source_id"] == f"run:{run.id}:finding:{newer.finding_id}"
        # Untagged emissions surface an empty list, not null.
        assert body[1]["tags"] == []

    def test_emissions_scoped_to_the_requested_run(self) -> None:
        run_a = _make_run(self.team)
        run_b = _make_run(self.team)
        _make_emission(self.team, run_a, finding_id="f-a")
        _make_emission(self.team, run_b, finding_id="f-b")
        response = self.client.get(self._emissions_url(str(run_a.id)))
        assert response.status_code == status.HTTP_200_OK
        assert [row["finding_id"] for row in response.json()] == ["f-a"]

    def test_emissions_empty_for_run_that_emitted_nothing(self) -> None:
        run = _make_run(self.team)
        response = self.client.get(self._emissions_url(str(run.id)))
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    def test_emissions_unknown_run_returns_404(self) -> None:
        response = self.client.get(self._emissions_url("00000000-0000-0000-0000-000000000000"))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_emissions_other_teams_run_returns_404(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        run = _make_run(other)
        _make_emission(other, run, finding_id="f-a")
        response = self.client.get(self._emissions_url(str(run.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND


# Patch target: the helper is hot-imported into the view module, so patch it there, not at source.
_FETCH_REPORT_IDS = "products.signals.backend.temporal.signal_queries.fetch_report_ids_for_source_ids"


class TestScoutHarnessEmissionReportsAPI(APIBaseTest):
    def _url(self, run_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/{run_id}/emissions/reports/"

    def test_pairs_each_finding_with_its_linked_report(self) -> None:
        run = _make_run(self.team, emitted_finding_ids=["f-a", "f-b"])
        linked = _make_emission(self.team, run, finding_id="f-a")
        _make_emission(self.team, run, finding_id="f-b")  # unmatched — no report
        report = SignalReport.objects.create(team=self.team, title="Checkout 500s", status=SignalReport.Status.READY)
        with patch(_FETCH_REPORT_IDS, return_value={linked.source_id: str(report.id)}) as mock_fetch:
            response = self.client.get(self._url(str(run.id)))
        assert response.status_code == status.HTTP_200_OK
        # The helper is called once for the whole run with every finding's source_id.
        assert sorted(mock_fetch.call_args.args[1]) == sorted(
            [f"run:{run.id}:finding:f-a", f"run:{run.id}:finding:f-b"]
        )
        body = {row["finding_id"]: row for row in response.json()}
        assert body["f-a"]["report"] == {
            "id": str(report.id),
            "title": "Checkout 500s",
            "status": "ready",
        }
        assert body["f-a"]["source_id"] == linked.source_id
        # A finding whose signal never grouped into a report links to null, not an error.
        assert body["f-b"]["report"] is None

    @parameterized.expand([("per_run",), ("batch",)])
    def test_caller_without_report_access_gets_findings_without_reports(self, endpoint: str) -> None:
        run = _make_run(self.team, emitted_finding_ids=["f-a"])
        linked = _make_emission(self.team, run, finding_id="f-a")
        report = SignalReport.objects.create(team=self.team, title="Checkout 500s", status=SignalReport.Status.READY)
        real_check = UserAccessControl.check_access_level_for_resource

        def deny_reports(
            access: UserAccessControl, resource: APIScopeObject, required_level: AccessControlLevel
        ) -> bool:
            return resource != "task" and real_check(access, resource, required_level)

        with (
            patch(_FETCH_REPORT_IDS, return_value={linked.source_id: str(report.id)}),
            patch.object(UserAccessControl, "check_access_level_for_resource", autospec=True, side_effect=deny_reports),
        ):
            if endpoint == "per_run":
                response = self.client.get(self._url(str(run.id)))
            else:
                response = self.client.post(
                    f"/api/projects/{self.team.id}/signals/scout/runs/emissions/reports/batch/",
                    data={"run_ids": [str(run.id)]},
                    format="json",
                )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [{"finding_id": "f-a", "source_id": linked.source_id, "report": None}]

    def test_deleted_report_is_treated_as_no_link(self) -> None:
        # ClickHouse soft-delete and Postgres status can drift, so the reverse lookup can resolve a
        # report id that's since been deleted — surface that as "no link", not a dangling chip.
        run = _make_run(self.team)
        emission = _make_emission(self.team, run, finding_id="f-a")
        deleted = SignalReport.objects.create(team=self.team, status=SignalReport.Status.DELETED)
        with patch(_FETCH_REPORT_IDS, return_value={emission.source_id: str(deleted.id)}):
            response = self.client.get(self._url(str(run.id)))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["report"] is None

    def test_suppressed_report_is_treated_as_no_link(self) -> None:
        # The inbox hides suppressed reports from its default flow, so a chip to one would deep-link
        # to a page that can't load it — surface suppressed reports as "no link" here too.
        run = _make_run(self.team)
        emission = _make_emission(self.team, run, finding_id="f-a")
        suppressed = SignalReport.objects.create(team=self.team, status=SignalReport.Status.SUPPRESSED)
        with patch(_FETCH_REPORT_IDS, return_value={emission.source_id: str(suppressed.id)}):
            response = self.client.get(self._url(str(run.id)))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["report"] is None

    def test_clickhouse_failure_degrades_to_null_links(self) -> None:
        # A transient CH/HogQL failure shouldn't 500 the whole page — each finding still
        # comes back, just with `report: null` instead of a resolved link.
        run = _make_run(self.team, emitted_finding_ids=["f-a"])
        _make_emission(self.team, run, finding_id="f-a")
        with patch(_FETCH_REPORT_IDS, side_effect=Exception("ClickHouse timeout")):
            response = self.client.get(self._url(str(run.id)))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["report"] is None

    def test_report_lookup_query_compiles_without_alias_collision(self) -> None:
        # Regression: the lookup pushes the `source_id` filter into the shared dedup subquery,
        # which exposes `metadata` as an `argMax(...)` alias. HogQL resolved the `metadata`
        # reference in that pushed-down WHERE to the aggregate alias and rejected the whole
        # query ("aggregate function ... found in WHERE"), so `fetch_report_ids_for_source_ids`
        # raised on every call. The view swallowed it, degrading *every* finding to
        # `report: null` — the chip never rendered for anyone. The other tests in this class
        # mock the helper, so they never exercised the query and the break shipped silently.
        # Run the real query (no mock) against an empty ClickHouse: it must compile and return
        # an empty map rather than raise.
        result = fetch_report_ids_for_source_ids(self.team, ["run:00000000-0000-0000-0000-000000000000:finding:f-a"])
        assert result == {}

    def test_empty_run_returns_empty_and_skips_clickhouse(self) -> None:
        run = _make_run(self.team)
        with patch(_FETCH_REPORT_IDS) as mock_fetch:
            response = self.client.get(self._url(str(run.id)))
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []
        mock_fetch.assert_not_called()

    def test_unknown_run_returns_404(self) -> None:
        response = self.client.get(self._url("00000000-0000-0000-0000-000000000000"))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_other_teams_run_returns_404(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        run = _make_run(other)
        _make_emission(other, run, finding_id="f-a")
        response = self.client.get(self._url(str(run.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestScoutHarnessEmissionsBatchAPI(APIBaseTest):
    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/emissions/batch/"

    def test_batches_emissions_across_runs_newest_first(self) -> None:
        # The findings page opens one batched request instead of one per run; the response flattens
        # every run's findings newest-first, each row tagged with its own run_id so the UI can regroup.
        run_a = _make_run(self.team)
        run_b = _make_run(self.team)
        _make_emission(self.team, run_a, finding_id="a-old")
        _make_emission(self.team, run_b, finding_id="b-mid")
        _make_emission(self.team, run_a, finding_id="a-new")
        response = self.client.post(self._url(), data={"run_ids": [str(run_a.id), str(run_b.id)]}, format="json")
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert [row["finding_id"] for row in body] == ["a-new", "b-mid", "a-old"]
        run_by_finding = {row["finding_id"]: row["run_id"] for row in body}
        assert run_by_finding["a-new"] == str(run_a.id)
        assert run_by_finding["b-mid"] == str(run_b.id)

    def test_foreign_team_run_ids_contribute_no_rows(self) -> None:
        # A stale or cross-team run id must not 404 the whole batch (one bad id would blank the page) —
        # team scoping just drops its rows.
        run = _make_run(self.team)
        _make_emission(self.team, run, finding_id="mine")
        other = Team.objects.create(organization=self.organization, name="Other")
        other_run = _make_run(other)
        _make_emission(other, other_run, finding_id="theirs")
        response = self.client.post(self._url(), data={"run_ids": [str(run.id), str(other_run.id)]}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert [row["finding_id"] for row in response.json()] == ["mine"]

    def test_empty_run_ids_rejected(self) -> None:
        response = self.client.post(self._url(), data={"run_ids": []}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestScoutHarnessEmissionReportsBatchAPI(APIBaseTest):
    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/emissions/reports/batch/"

    def test_resolves_every_runs_links_in_one_clickhouse_call(self) -> None:
        # The whole point of the batch endpoint: the per-run page fired one ClickHouse query per run,
        # which made Findings slow to open. The batched form resolves every run's findings in a single
        # `fetch_report_ids_for_source_ids` round-trip — assert it's called exactly once with the source
        # ids from both runs, and that links map back correctly across runs.
        run_a = _make_run(self.team)
        run_b = _make_run(self.team)
        linked_a = _make_emission(self.team, run_a, finding_id="f-a")
        linked_b = _make_emission(self.team, run_b, finding_id="f-b")
        report = SignalReport.objects.create(team=self.team, title="Checkout 500s", status=SignalReport.Status.READY)
        with patch(
            _FETCH_REPORT_IDS,
            return_value={linked_a.source_id: str(report.id), linked_b.source_id: str(report.id)},
        ) as mock_fetch:
            response = self.client.post(self._url(), data={"run_ids": [str(run_a.id), str(run_b.id)]}, format="json")
        assert response.status_code == status.HTTP_200_OK
        mock_fetch.assert_called_once()
        assert sorted(mock_fetch.call_args.args[1]) == sorted([linked_a.source_id, linked_b.source_id])
        body = {row["finding_id"]: row for row in response.json()}
        assert body["f-a"]["report"]["id"] == str(report.id)
        assert body["f-b"]["report"]["id"] == str(report.id)

    def test_foreign_team_run_ids_contribute_no_rows(self) -> None:
        run = _make_run(self.team)
        _make_emission(self.team, run, finding_id="mine")
        other = Team.objects.create(organization=self.organization, name="Other")
        other_run = _make_run(other)
        _make_emission(other, other_run, finding_id="theirs")
        with patch(_FETCH_REPORT_IDS, return_value={}):
            response = self.client.post(self._url(), data={"run_ids": [str(run.id), str(other_run.id)]}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert [row["finding_id"] for row in response.json()] == ["mine"]


class TestScoutHarnessRecentEmissionsAPI(APIBaseTest):
    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/emissions/recent/"

    def test_flattens_emissions_across_runs_newest_first_without_run_ids(self) -> None:
        # The cross-run reader: unlike the per-run `emissions` action (one run) and the batch action
        # (caller supplies run_ids), this returns the team's recent findings across every run in one
        # call, each row tagged with its own run_id. Guards that an agent can ask "what has the fleet
        # surfaced lately?" without first listing runs and fanning out.
        run_a = _make_run(self.team)
        run_b = _make_run(self.team)
        _make_emission(self.team, run_a, finding_id="a-old")
        _make_emission(self.team, run_b, finding_id="b-mid")
        _make_emission(self.team, run_a, finding_id="a-new")
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert [row["finding_id"] for row in body] == ["a-new", "b-mid", "a-old"]
        run_by_finding = {row["finding_id"]: row["run_id"] for row in body}
        assert run_by_finding["a-new"] == str(run_a.id)
        assert run_by_finding["b-mid"] == str(run_b.id)

    def test_does_not_leak_emissions_from_another_team(self) -> None:
        own_run = _make_run(self.team)
        _make_emission(self.team, own_run, finding_id="mine")
        other = Team.objects.create(organization=self.organization, name="Other")
        other_run = _make_run(other)
        _make_emission(other, other_run, finding_id="theirs")
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert [row["finding_id"] for row in response.json()] == ["mine"]

    def test_skill_name_filter_scopes_to_the_emitting_scout(self) -> None:
        # The filter walks the FK to the emitting run's skill (`scout_run__skill_name`) — a distinct
        # join path from the run-list's own-column filter, easy to break independently.
        errors_run = _make_run(self.team, skill_name="signals-scout-errors")
        llm_run = _make_run(self.team, skill_name="signals-scout-llm")
        _make_emission(self.team, errors_run, finding_id="err")
        _make_emission(self.team, llm_run, finding_id="llm")
        response = self.client.get(self._url(), data={"skill_name": "signals-scout-errors"})
        assert response.status_code == status.HTTP_200_OK
        assert [row["finding_id"] for row in response.json()] == ["err"]

    def test_limit_caps_the_page(self) -> None:
        run = _make_run(self.team)
        for i in range(3):
            _make_emission(self.team, run, finding_id=f"f-{i}")
        response = self.client.get(self._url(), data={"limit": 2})
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == 2

    def test_date_to_excludes_emissions_at_or_after_the_bound(self) -> None:
        # `date_to` is the exclusive upper bound that backs cursor pagination; guard the half-open
        # window so a caller can walk back without re-seeing the boundary row.
        run = _make_run(self.team)
        older = _make_emission(self.team, run, finding_id="older")
        newer = _make_emission(self.team, run, finding_id="newer")
        # emitted_at is auto_now_add, so pin distinct timestamps after the fact.
        SignalScoutEmission.objects.filter(id=older.id).update(emitted_at="2026-01-01T00:00:00Z")
        SignalScoutEmission.objects.filter(id=newer.id).update(emitted_at="2026-01-02T00:00:00Z")
        response = self.client.get(self._url(), data={"date_to": "2026-01-02T00:00:00Z"})
        assert response.status_code == status.HTTP_200_OK
        assert [row["finding_id"] for row in response.json()] == ["older"]


class TestScoutHarnessRecentPerScoutAPI(APIBaseTest):
    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/recent-per-scout/"

    def test_returns_each_scouts_newest_runs(self) -> None:
        # Wiring guard: the action reaches `recent_runs_per_scout` and honours `per_scout_limit`.
        # The probe rules themselves are covered against the helper in test_scout_harness_tools.
        for skill_name in ("signals-scout-errors", "signals-scout-surveys"):
            SignalScoutConfig.objects.create(team=self.team, skill_name=skill_name)
        busy = [_make_run(self.team, skill_name="signals-scout-errors") for _ in range(3)]
        quiet = _make_run(self.team, skill_name="signals-scout-surveys")
        response = self.client.get(self._url(), data={"per_scout_limit": 1})
        assert response.status_code == status.HTTP_200_OK
        assert {row["run_id"] for row in response.json()} == {str(busy[-1].id), str(quiet.id)}

    def test_skill_name_returns_only_that_scouts_runs(self) -> None:
        for skill_name in ("signals-scout-errors", "signals-scout-surveys"):
            SignalScoutConfig.objects.create(team=self.team, skill_name=skill_name)
        wanted = _make_run(self.team, skill_name="signals-scout-errors")
        _make_run(self.team, skill_name="signals-scout-surveys")
        response = self.client.get(self._url(), data={"skill_name": "signals-scout-errors"})
        assert response.status_code == status.HTTP_200_OK
        assert [row["run_id"] for row in response.json()] == [str(wanted.id)]

    def test_rejects_a_per_scout_limit_over_the_cap(self) -> None:
        response = self.client.get(self._url(), data={"per_scout_limit": 5000})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_an_unchanged_fleet_revalidates_without_hydrating_the_runs(self) -> None:
        _make_run(self.team)
        first = self.client.get(self._url())
        assert first.status_code == status.HTTP_200_OK
        with patch("products.signals.backend.scout_harness.views.runs_by_id") as runs_by_id:
            second = self.client.get(self._url(), HTTP_IF_NONE_MATCH=first["ETag"])
        assert second.status_code == status.HTTP_304_NOT_MODIFIED
        runs_by_id.assert_not_called()

    def test_a_failed_if_match_is_a_failed_precondition_not_a_cache_hit(self) -> None:
        _make_run(self.team)
        response = self.client.get(self._url(), HTTP_IF_MATCH='"stale"')
        assert response.status_code == status.HTTP_412_PRECONDITION_FAILED

    @parameterized.expand(
        ["emit_tally", "task_run_settles", "total_spend", "report_deleted", "new_run", "report_scope", "report_rbac"]
    )
    def test_a_change_the_summary_shows_moves_the_etag(self, change: str) -> None:
        report = SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)
        run = _make_run(
            self.team,
            emitted_report_ids=[str(report.id)],
            metadata={"triggered_by": "check", "run_note": "Report context"},
        )
        first = self.client.get(self._url())

        if change == "emit_tally":
            run.emitted_finding_ids = ["finding-1"]
            run.emitted_count = 1
            run.save(update_fields=["emitted_finding_ids", "emitted_count"])
        elif change == "task_run_settles":
            run.task_run.status = run.task_run.Status.COMPLETED
            run.task_run.save(update_fields=["status"])
        elif change == "total_spend":
            run.total_spend = Decimal("16.3456")
            run.save(update_fields=["total_spend"])
        elif change == "report_deleted":
            SignalReport.objects.filter(id=report.id).update(status=SignalReport.Status.DELETED)
        elif change == "report_scope":
            raw = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="history", user=self.user, secure_value=hash_key_value(raw), scopes=["signal_scout:read"]
            )
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        elif change == "report_rbac":
            real_check = UserAccessControl.check_access_level_for_resource

            def deny_reports(
                access: UserAccessControl, resource: APIScopeObject, required_level: AccessControlLevel
            ) -> bool:
                return resource != "task" and real_check(access, resource, required_level)

            self.enterContext(
                patch.object(
                    UserAccessControl, "check_access_level_for_resource", autospec=True, side_effect=deny_reports
                )
            )
        else:
            _make_run(self.team)

        second = self.client.get(self._url(), HTTP_IF_NONE_MATCH=first["ETag"])
        assert second.status_code == status.HTTP_200_OK
        assert second["ETag"] != first["ETag"]
        if change == "total_spend":
            assert second.json()[0]["total_spend"] == 16.3456
        if change in {"report_scope", "report_rbac"}:
            assert first.json()[0]["metadata"]["run_note"] == "Report context"
            assert "run_note" not in second.json()[0]["metadata"]


class TestScoutHarnessFindingsSummaryAPI(APIBaseTest):
    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/findings/summary/"

    def test_summary_tallies_emitted_findings_across_scouts(self) -> None:
        # The cheap callout tally that replaced the client walking the whole paginated runs window:
        # sums each emitted run's emitted_count, counts distinct scouts, and ignores both quiet runs
        # and other teams. Drop any of those and the callout count drifts.
        _make_run(self.team, skill_name="signals-scout-errors", emitted_count=2, emitted_finding_ids=["a", "b"])
        _make_run(self.team, skill_name="signals-scout-llm", emitted_count=1, emitted_finding_ids=["c"])
        _make_run(self.team, skill_name="signals-scout-errors")  # quiet — emitted_count defaults to 0
        other = Team.objects.create(organization=self.organization, name="Other")
        _make_run(other, emitted_count=5, emitted_finding_ids=["x", "y", "z", "w", "v"])
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["count"] == 3
        assert body["scout_count"] == 2
        # The quiet run counts as a run; the other team's does not.
        assert body["run_count"] == 3
        assert body["latest_at"] is not None

    def test_summary_counts_report_channel_activity(self) -> None:
        # Scouts now author/edit inbox reports directly instead of only emitting legacy findings.
        # Reverting the summary to `emitted_count > 0` alone would make a report-channel fleet read
        # as zero output and hide the callout entirely. Also guards the dedupe rules: report ids
        # dedupe across runs, and a report both authored and edited counts once, as authored.
        _make_run(self.team, skill_name="signals-scout-errors", emitted_report_ids=["r-1"])
        _make_run(self.team, skill_name="signals-scout-errors", emitted_report_ids=["r-1"])
        _make_run(self.team, skill_name="signals-scout-llm", edited_report_ids=["r-1", "r-2"])
        _make_run(self.team, skill_name="signals-scout-general")  # quiet — no output on either channel
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["count"] == 0
        assert body["authored_report_count"] == 1
        assert body["edited_report_count"] == 1
        assert body["scout_count"] == 2
        assert body["latest_at"] is not None

    def test_summary_caps_report_tallies_to_most_recently_touched(self) -> None:
        # The report tallies share the findings page's 50-report slice (most recently touched first).
        # Uncapping them would let the callout advertise reports the page never lists — with the cap
        # patched to 1, only the newest-touched report may count.
        _make_run(self.team, skill_name="signals-scout-errors", edited_report_ids=["r-old"])
        _make_run(self.team, skill_name="signals-scout-llm", emitted_report_ids=["r-new"])
        with patch("products.signals.backend.scout_harness.tools.runs.FLEET_FINDINGS_SUMMARY_REPORT_CAP", 1):
            response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["authored_report_count"] == 1
        assert body["edited_report_count"] == 0
        # The errors scout's only touched report fell outside the cap — it must not count either,
        # or the callout advertises a scout the findings page's filter won't show.
        assert body["scout_count"] == 1

    def test_summary_caps_runs_by_completion_among_the_newest_candidates(self) -> None:
        # The page keeps the most recently *completed* runs, so a run that completes after a newer
        # one must win the cap. Runs older than the candidate set are never ranked.
        now = timezone.now()
        timings = {"outside": (3, 0), "late": (2, 1), "newest": (1, 50)}
        for emitted_count, (name, (created_hours_ago, completed_minutes_ago)) in zip((4, 2, 1), timings.items()):
            run = _make_run(self.team, skill_name=f"signals-scout-{name}", emitted_count=emitted_count)
            SignalScoutRun.objects.filter(id=run.id).update(created_at=now - timedelta(hours=created_hours_ago))
            run.task_run.completed_at = now - timedelta(minutes=completed_minutes_ago)
            run.task_run.save(update_fields=["completed_at"])
        with (
            patch("products.signals.backend.scout_harness.tools.runs.FLEET_FINDINGS_SUMMARY_RUN_CAP", 1),
            patch("products.signals.backend.scout_harness.tools.runs.FLEET_FINDINGS_SUMMARY_CANDIDATE_RUNS", 2),
        ):
            response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 2

    def test_summary_excludes_runs_outside_the_window(self) -> None:
        # Guards the `created_at` window filter: a finding emitted before the lookback must not count,
        # else the callout would advertise stale findings the findings page won't show.
        _make_run(self.team, emitted_count=1, emitted_finding_ids=["recent"])
        stale = _make_run(self.team, emitted_count=4, emitted_finding_ids=["a", "b", "c", "d"])
        SignalScoutRun.objects.filter(id=stale.id).update(created_at=timezone.now() - timedelta(hours=80))
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["count"] == 1
        assert body["scout_count"] == 1
        assert body["run_count"] == 1


class TestScoutHarnessEmitFindingAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        # The harness preflight mirrors `emit_signal()`'s downstream gates: the org
        # must have AI processing approved and the team must have an enabled
        # SignalSourceConfig for the signals_scout source. Without this setup, the
        # preflight short-circuits before `emit_signal` runs.
        from products.signals.backend.models import SignalSourceConfig

        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        SignalSourceConfig.objects.get_or_create(
            team=self.team,
            source_product="signals_scout",
            source_type="cross_source_issue",
            defaults={"enabled": True},
        )
        # emit-signal requires `signal_scout_internal:write` — session auth is rejected.
        _authenticate_as_scout(self)

    def _emit_signal_url(self, run_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/{run_id}/emit-signal/"

    def _payload(self, **overrides) -> dict:
        body: dict = {
            "description": "Checkout 500s spike correlates with payment-flag rollout",
            "evidence": [
                {
                    "source_product": "error_tracking",
                    "summary": "issue id <abc> increased 4x after 14:00",
                    "entity_id": "abc",
                },
            ],
            "finding_id": "f-1",
        }
        body.update(overrides)
        return body

    def test_emit_finding_calls_emit_signal_with_deterministic_source_id(self) -> None:
        run = _make_run(self.team)
        with patch("products.signals.backend.facade.api.emit_signal", new_callable=AsyncMock) as mock_emit:
            response = self.client.post(self._emit_signal_url(str(run.id)), data=self._payload(), format="json")
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["emitted"] is True
        assert body["finding_id"] == "f-1"
        assert body["skipped_reason"] is None
        mock_emit.assert_awaited_once()
        assert mock_emit.await_args is not None
        # Idempotency is via the deterministic `source_id` keyed on (run, finding).
        assert mock_emit.await_args.kwargs["source_id"] == f"run:{run.id}:finding:f-1"

    def test_emit_finding_normalizes_tags_into_extra(self) -> None:
        run = _make_run(self.team)
        with patch("products.signals.backend.facade.api.emit_signal", new_callable=AsyncMock) as mock_emit:
            response = self.client.post(
                self._emit_signal_url(str(run.id)),
                data=self._payload(tags=["Cost Spike", "cost_spike", "silent-failure"]),
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK
        assert mock_emit.await_args is not None
        assert mock_emit.await_args.kwargs["extra"]["tags"] == ["cost-spike", "silent-failure"]
        emission = SignalScoutEmission.objects.get(scout_run=run)
        assert emission.tags == ["cost-spike", "silent-failure"]

    def test_emit_finding_rejects_too_many_tags(self) -> None:
        run = _make_run(self.team)
        with patch("products.signals.backend.facade.api.emit_signal", new_callable=AsyncMock) as mock_emit:
            response = self.client.post(
                self._emit_signal_url(str(run.id)),
                data=self._payload(tags=[f"tag-{i}" for i in range(11)]),
                format="json",
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_emit.assert_not_called()

    @parameterized.expand([("in_range", 0.7), ("out_of_range", 1.1)])
    def test_emit_finding_ignores_retired_confidence_field(self, _name: str, confidence: float) -> None:
        # A custom scout still sending the retired field must keep emitting: the serializer drops the
        # unknown key, so no value reaches the signal's `extra`, whatever it holds.
        run = _make_run(self.team)
        with patch("products.signals.backend.facade.api.emit_signal", new_callable=AsyncMock) as mock_emit:
            response = self.client.post(
                self._emit_signal_url(str(run.id)), data=self._payload(confidence=confidence), format="json"
            )
        assert response.status_code == status.HTTP_200_OK
        assert mock_emit.await_args is not None
        assert "confidence" not in mock_emit.await_args.kwargs["extra"]

    def test_emit_finding_rejects_non_in_progress_run(self) -> None:
        TaskRun = apps.get_model("tasks", "TaskRun")
        run = _make_run(self.team, task_run_status=TaskRun.Status.COMPLETED)
        response = self.client.post(self._emit_signal_url(str(run.id)), data=self._payload(), format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_emit_finding_unknown_run_returns_404(self) -> None:
        response = self.client.post(
            self._emit_signal_url("00000000-0000-0000-0000-000000000000"), data=self._payload(), format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_emit_finding_other_teams_run_returns_404(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        run = _make_run(other)
        response = self.client.post(self._emit_signal_url(str(run.id)), data=self._payload(), format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_emit_finding_malformed_run_id_returns_404(self) -> None:
        # Same guard as `retrieve`: a URL-safe non-UUID must 404 before any DB
        # call, not 500 from `.filter(id=...)` on a non-UUID string.
        for bad in ("not-a-uuid", "abc-def-ghi", "123", "deadbeef"):
            response = self.client.post(self._emit_signal_url(bad), data=self._payload(), format="json")
            assert response.status_code == status.HTTP_404_NOT_FOUND, (
                f"expected 404 for {bad!r}, got {response.status_code}"
            )


_STRUCTURED_OUTPUT_SCHEMA: dict = {
    "type": "object",
    "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, "reason": {"type": "string"}},
    "required": ["verdict", "reason"],
    "additionalProperties": False,
}


class TestScoutHarnessStructuredOutputAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        # record-output requires `signal_scout_internal:write` — session auth is rejected.
        _authenticate_as_scout(self)

    def _record_url(self, run_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/{run_id}/record-output/"

    def _make_run_with_schema(self, team: Team | None = None, **config_overrides) -> SignalScoutRun:
        run = _make_run(team or self.team)
        assert run.scout_config is not None
        run.scout_config.structured_output_schema = _STRUCTURED_OUTPUT_SCHEMA
        for field, value in config_overrides.items():
            setattr(run.scout_config, field, value)
        run.scout_config.save()
        return run

    def test_record_output_forwards_events_and_counts_on_the_run(self) -> None:
        run = self._make_run_with_schema()
        records = [
            {"payload": {"verdict": "good", "reason": "coherent grouping"}, "subject": "report-1"},
            {"payload": {"verdict": "bad", "reason": "two unrelated issues merged"}, "subject": "report-2"},
            {"payload": {"verdict": "unsure", "reason": "not enough signals"}},
        ]
        with patch(
            "products.signals.backend.scout_harness.tools.structured_output.capture_batch_internal"
        ) as mock_capture:
            response = self.client.post(self._record_url(str(run.id)), data={"records": records}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["recorded_count"] == 3
        # One batch POST carrying one event per record, person processing off, scalar payload
        # keys flattened for breakdowns, and distinct deterministic uuids per record. The
        # response's record_ids ARE those event uuids — the events are the record.
        assert mock_capture.call_count == 1
        kwargs = mock_capture.call_args.kwargs
        events = kwargs["events"]
        assert len(events) == 3
        assert kwargs["process_person_profile"] is False
        assert events[0]["event"] == "$scout_structured_output"
        assert events[0]["properties"]["output_verdict"] == "good"
        assert events[0]["properties"]["subject"] == "report-1"
        assert events[0]["properties"]["run_id"] == str(run.id)
        assert len({event["event_uuid"] for event in events}) == 3
        assert body["record_ids"] == [event["event_uuid"] for event in events]
        # A stable timestamp (the run's created_at) keeps the dedupe sorting key — which
        # includes toDate(timestamp) — identical across retries, even past UTC midnight.
        assert {event["timestamp"] for event in events} == {run.created_at.isoformat()}
        # The per-run cap counter is the only Postgres trace, on the run row itself.
        run.refresh_from_db()
        assert (run.metadata or {}).get("structured_output_count") == 3

    def test_record_output_is_all_or_nothing_on_invalid_record(self) -> None:
        run = self._make_run_with_schema()
        records = [
            {"payload": {"verdict": "good", "reason": "fine"}},
            {"payload": {"verdict": "terrible", "reason": "not in the enum"}},
        ]
        with patch(
            "products.signals.backend.scout_harness.tools.structured_output.capture_batch_internal"
        ) as mock_capture:
            response = self.client.post(self._record_url(str(run.id)), data={"records": records}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "records[1]" in str(response.json())
        mock_capture.assert_not_called()
        run.refresh_from_db()
        assert (run.metadata or {}).get("structured_output_count") is None

    def test_record_output_fails_closed_without_configured_schema(self) -> None:
        run = _make_run(self.team)
        response = self.client.post(
            self._record_url(str(run.id)),
            data={"records": [{"payload": {"verdict": "good", "reason": "x"}}]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "structured_output_schema" in str(response.json())

    def test_record_output_rejects_non_in_progress_run(self) -> None:
        TaskRun = apps.get_model("tasks", "TaskRun")
        run = self._make_run_with_schema()
        TaskRun.objects.filter(id=run.task_run_id).update(status=TaskRun.Status.COMPLETED)
        response = self.client.post(
            self._record_url(str(run.id)),
            data={"records": [{"payload": {"verdict": "good", "reason": "x"}}]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_record_output_other_teams_run_returns_404(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        run = self._make_run_with_schema(team=other)
        response = self.client.post(
            self._record_url(str(run.id)),
            data={"records": [{"payload": {"verdict": "good", "reason": "x"}}]},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_record_output_fails_closed_for_disabled_source(self) -> None:
        # Same inactive-skip rule as the emit/report channels — but with events as the only
        # record, suppressing them quietly would silently lose the batch, so the call fails
        # loudly instead.
        from products.signals.backend.models import SignalSourceConfig

        run = self._make_run_with_schema()
        SignalSourceConfig.objects.get_or_create(
            team=self.team,
            source_product="signals_scout",
            source_type="cross_source_issue",
            defaults={"enabled": False},
        )
        with patch(
            "products.signals.backend.scout_harness.tools.structured_output.capture_batch_internal"
        ) as mock_capture:
            response = self.client.post(
                self._record_url(str(run.id)),
                data={"records": [{"payload": {"verdict": "good", "reason": "x"}}]},
                format="json",
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "disabled" in str(response.json())
        mock_capture.assert_not_called()

    def test_record_output_fails_closed_for_dry_run_scout(self) -> None:
        # The runner also withholds the prompt section for a dry-run scout; this guards the
        # backstop for a mid-run emit flip.
        run = self._make_run_with_schema(emit=False)
        with patch(
            "products.signals.backend.scout_harness.tools.structured_output.capture_batch_internal"
        ) as mock_capture:
            response = self.client.post(
                self._record_url(str(run.id)),
                data={"records": [{"payload": {"verdict": "good", "reason": "x"}}]},
                format="json",
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "dry-run" in str(response.json())
        mock_capture.assert_not_called()

    def test_record_output_fails_closed_without_ai_processing_consent(self) -> None:
        # Mirrors the emit channel's org-level gate: an org that has not approved AI data
        # processing must not receive AI-generated records into its project.
        run = self._make_run_with_schema()
        self.organization.is_ai_data_processing_approved = False
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        with patch(
            "products.signals.backend.scout_harness.tools.structured_output.capture_batch_internal"
        ) as mock_capture:
            response = self.client.post(
                self._record_url(str(run.id)),
                data={"records": [{"payload": {"verdict": "good", "reason": "x"}}]},
                format="json",
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "AI data processing" in str(response.json())
        mock_capture.assert_not_called()

    def test_record_output_delivery_failure_is_retryable_with_stable_event_ids(self) -> None:
        # The forward is the only write, so a failed batch POST must fail the call (a
        # swallowed failure silently loses the run's output — the regression this guards),
        # and a retry of the same batch must produce identical event uuids so it collapses
        # at ingestion instead of double-counting.
        run = self._make_run_with_schema()
        records = [{"payload": {"verdict": "good", "reason": "x"}, "subject": "report-1"}]
        with patch(
            "products.signals.backend.scout_harness.tools.structured_output.capture_batch_internal",
            side_effect=RuntimeError("capture down"),
        ) as failing_capture:
            failed = self.client.post(self._record_url(str(run.id)), data={"records": records}, format="json")
        assert failed.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert "etry" in str(failed.json())
        failed_uuids = [event["event_uuid"] for event in failing_capture.call_args.kwargs["events"]]

        with patch(
            "products.signals.backend.scout_harness.tools.structured_output.capture_batch_internal"
        ) as mock_capture:
            retried = self.client.post(self._record_url(str(run.id)), data={"records": records}, format="json")
        assert retried.status_code == status.HTTP_200_OK
        assert retried.json()["record_ids"] == failed_uuids
        assert [event["event_uuid"] for event in mock_capture.call_args.kwargs["events"]] == failed_uuids

    def test_record_output_validates_against_dispatch_time_schema_snapshot(self) -> None:
        # The prompt renders the dispatch-time schema, so a mid-run config edit must not
        # reject records matching what the run was shown — but clearing the schema entirely
        # stays a kill switch.
        run = self._make_run_with_schema()
        SignalScoutRun.objects.filter(pk=run.pk).update(
            metadata={"structured_output_schema": _STRUCTURED_OUTPUT_SCHEMA}
        )
        assert run.scout_config is not None
        run.scout_config.structured_output_schema = {
            "type": "object",
            "properties": {"grade": {"type": "integer"}},
            "required": ["grade"],
            "additionalProperties": False,
        }
        run.scout_config.save()
        with patch("products.signals.backend.scout_harness.tools.structured_output.capture_batch_internal"):
            response = self.client.post(
                self._record_url(str(run.id)),
                data={"records": [{"payload": {"verdict": "good", "reason": "matches the shown schema"}}]},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.json()

        run.scout_config.structured_output_schema = None
        run.scout_config.save()
        cleared = self.client.post(
            self._record_url(str(run.id)),
            data={"records": [{"payload": {"verdict": "good", "reason": "x"}}]},
            format="json",
        )
        assert cleared.status_code == status.HTTP_400_BAD_REQUEST

    def test_run_read_strips_schema_snapshot_from_metadata(self) -> None:
        # The snapshot exists for record validation; leaking it into run reads repeats up to
        # 20 KB of schema per row on listings scouts read inside their own prompts.
        run = self._make_run_with_schema()
        SignalScoutRun.objects.filter(pk=run.pk).update(
            metadata={"structured_output_schema": _STRUCTURED_OUTPUT_SCHEMA, "report_channel": "none"}
        )
        response = self.client.get(f"/api/projects/{self.team.id}/signals/scout/runs/{run.id}/")
        assert response.status_code == status.HTTP_200_OK
        metadata = response.json()["metadata"]
        assert "structured_output_schema" not in metadata
        assert metadata["report_channel"] == "none"

    def test_record_output_fails_closed_when_schema_cleared_mid_request(self) -> None:
        # Simulates a clear committing between the schema read and the capacity reservation —
        # the in-transaction recheck must fail the call closed with nothing forwarded.
        run = self._make_run_with_schema()
        assert run.scout_config_id is not None
        config_id = run.scout_config_id
        original_validate = structured_output_tool._validate_records

        def clear_then_validate(records: list, schema: dict) -> None:
            SignalScoutConfig.objects.filter(pk=config_id).update(structured_output_schema=None)
            original_validate(records, schema)

        with (
            patch.object(structured_output_tool, "_validate_records", side_effect=clear_then_validate),
            patch.object(structured_output_tool, "capture_batch_internal") as mock_capture,
        ):
            response = self.client.post(
                self._record_url(str(run.id)),
                data={"records": [{"payload": {"verdict": "good", "reason": "x"}}]},
                format="json",
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_capture.assert_not_called()

    def test_record_output_enforces_per_run_cap_across_calls(self) -> None:
        # The cap counter lives on the run row, so it must accumulate across calls — a
        # reservation that doesn't persist would let a looping agent flood events.
        run = self._make_run_with_schema()
        with (
            patch("products.signals.backend.scout_harness.tools.structured_output.MAX_RECORDS_PER_RUN", 2),
            patch("products.signals.backend.scout_harness.tools.structured_output.capture_batch_internal"),
        ):
            first = self.client.post(
                self._record_url(str(run.id)),
                data={"records": [{"payload": {"verdict": "good", "reason": f"r{i}"}} for i in range(2)]},
                format="json",
            )
            second = self.client.post(
                self._record_url(str(run.id)),
                data={"records": [{"payload": {"verdict": "good", "reason": "one too many"}}]},
                format="json",
            )
        assert first.status_code == status.HTTP_200_OK, first.json()
        assert second.status_code == status.HTTP_400_BAD_REQUEST
        assert "per-run cap" in str(second.json())


class TestStructuredOutputSchemaValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("valid_schema", _STRUCTURED_OUTPUT_SCHEMA, True),
            ("null_clears", None, True),
            ("non_object_root", {"type": "array", "items": {"type": "string"}}, False),
            ("empty_object", {}, False),
            ("not_a_valid_json_schema", {"type": "object", "properties": {"x": {"type": 42}}}, False),
            # A remote reference would have the worker fetch an arbitrary URL at record time (SSRF).
            (
                "remote_ref_rejected",
                {"type": "object", "properties": {"x": {"$ref": "https://169.254.169.254/schema.json"}}},
                False,
            ),
            (
                "local_ref_allowed",
                {
                    "type": "object",
                    "$defs": {"verdict": {"enum": ["good", "bad"]}},
                    "properties": {"verdict": {"$ref": "#/$defs/verdict"}},
                },
                True,
            ),
            # A catastrophic regex (`^(a+)+$`) pins the validating worker with no way to
            # interrupt it, so regex keywords fail closed at the boundary.
            (
                "regex_pattern_rejected",
                {"type": "object", "properties": {"x": {"type": "string", "pattern": "^(a+)+$"}}},
                False,
            ),
            (
                "property_named_pattern_allowed",
                {"type": "object", "properties": {"pattern": {"type": "string"}}},
                True,
            ),
        ]
    )
    def test_config_schema_validation(self, _name: str, schema: dict | None, valid: bool) -> None:
        serializer = SignalScoutConfigUpdateSerializer(data={"structured_output_schema": schema}, partial=True)
        assert serializer.is_valid() is valid, serializer.errors
        if not valid:
            assert "structured_output_schema" in serializer.errors


class TestScoutHarnessConfigStructuredOutputSchemaAPI(APIBaseTest):
    def _detail_url(self, config_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/configs/{config_id}/"

    def test_patch_persists_schema_and_read_surfaces_it(self) -> None:
        # Wiring guard for the SimpleTestCase matrix above: the viewset actually routes
        # `structured_output_schema` through the update serializer and the read shape returns it.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-judge")
        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"structured_output_schema": _STRUCTURED_OUTPUT_SCHEMA},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["structured_output_schema"] == _STRUCTURED_OUTPUT_SCHEMA
        config.refresh_from_db()
        assert config.structured_output_schema == _STRUCTURED_OUTPUT_SCHEMA

    @parameterized.expand(
        [
            ("custom_scout_clears", "signals-scout-judge", _STRUCTURED_OUTPUT_SCHEMA, status.HTTP_200_OK, None),
            (
                "canonical_shipped_schema_refused",
                "signals-scout-mcp-tool-calls",
                _STRUCTURED_OUTPUT_SCHEMA,
                status.HTTP_400_BAD_REQUEST,
                _STRUCTURED_OUTPUT_SCHEMA,
            ),
            ("canonical_null_to_null_is_a_no_op", "signals-scout-mcp-tool-calls", None, status.HTTP_200_OK, None),
        ]
    )
    def test_patch_null_clears_a_custom_schema_but_not_a_shipped_one(
        self, _name: str, skill_name: str, stored: dict | None, expected_status: int, expected_schema: dict | None
    ) -> None:
        # The per-tick reconcile refills a null schema on a canonical scout, so accepting the clear
        # would turn recording back on within the hour with nothing in the response saying so. A
        # patch that sends null over a null column is not a clear and must not be refused.
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name=skill_name, structured_output_schema=stored
        )
        response = self.client.patch(
            self._detail_url(str(config.id)), data={"structured_output_schema": None}, format="json"
        )
        assert response.status_code == expected_status, response.json()
        config.refresh_from_db()
        assert config.structured_output_schema == expected_schema

    def test_patch_rejects_invalid_schema(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-judge")
        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"structured_output_schema": {"type": "array"}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        config.refresh_from_db()
        assert config.structured_output_schema is None

    @parameterized.expand(
        [
            # The schema is rendered verbatim into a privileged run prompt, so setting it is
            # skill-authoring-level steering: a config-only key must not open the channel.
            ("config_scope_only", ["signal_scout:write"], status.HTTP_403_FORBIDDEN),
            ("with_skill_authoring_scope", ["signal_scout:write", "llm_skill:write"], status.HTTP_200_OK),
        ]
    )
    def test_setting_schema_requires_skill_authoring_scope(self, _name: str, scopes: list[str], expected: int) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-judge")
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw), scopes=scopes)
        self.client.logout()
        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"structured_output_schema": _STRUCTURED_OUTPUT_SCHEMA},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {raw}",
        )
        assert response.status_code == expected, response.json()

    def test_clearing_schema_needs_only_config_scope(self) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-judge", structured_output_schema=_STRUCTURED_OUTPUT_SCHEMA
        )
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="k", user=self.user, secure_value=hash_key_value(raw), scopes=["signal_scout:write"]
        )
        self.client.logout()
        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"structured_output_schema": None},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {raw}",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        config.refresh_from_db()
        assert config.structured_output_schema is None


class TestScoutHarnessConfigWriteScopesAPI(APIBaseTest):
    def _detail_url(self, config_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/configs/{config_id}/"

    def _config(self, **kwargs) -> SignalScoutConfig:
        return SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-hygiene", **kwargs)

    def _own_the_scout(self, user: User) -> None:
        LLMSkillOwner.objects.for_team(self.team.id).create(
            team=self.team, skill_name="signals-scout-hygiene", user=user
        )

    def _authored_by(self, user: User) -> None:
        LLMSkill.objects.create(team=self.team, name="signals-scout-hygiene", description="", body="", created_by=user)

    def _other_member(self) -> User:
        return User.objects.create_and_join(self.organization, "other@example.com", None)

    def _become_admin(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _personal_api_key(self, scopes: list[str]) -> str:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw), scopes=scopes)
        self.client.logout()
        return raw

    def test_patch_persists_a_grant_and_read_surfaces_it(self) -> None:
        # Wiring guard for the serializer matrix below: the viewset routes `write_scopes` through
        # the update serializer, and the read shape hands it back so the settings UI can show it.
        self._become_admin()
        config = self._config()

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"write_scopes": ["insight:write", "dashboard:write"]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["write_scopes"] == ["dashboard:write", "insight:write"]
        config.refresh_from_db()
        assert config.write_scopes == ["dashboard:write", "insight:write"]

    def test_patch_rejects_a_scope_outside_the_allowlist(self) -> None:
        # The whole point of the field is that it can only ever carry the reviewed set, so a
        # rejection names the grantable values rather than only the refusal.
        self._become_admin()
        config = self._config()

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"write_scopes": ["feature_flag:write"]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "dashboard:write" in str(response.json())
        config.refresh_from_db()
        assert config.write_scopes == ["notebook:write"]

    @parameterized.expand(
        [
            # A member who neither authored the scout nor administers the project must not widen
            # what the scout's runs can change in this project.
            ("plain_member", False, False, False, status.HTTP_403_FORBIDDEN),
            # Any skill editor can rewrite a skill's owner list, so being on it must not be enough:
            # otherwise a member appoints themselves an owner and grants the scout from there.
            ("skill_owner_only", True, False, False, status.HTTP_403_FORBIDDEN),
            # The runs act as whoever authored the scout body, so that person may widen them.
            ("scout_author", False, True, False, status.HTTP_200_OK),
            ("project_admin", False, False, True, status.HTTP_200_OK),
        ]
    )
    def test_granting_write_access_requires_the_acting_user_or_an_admin(
        self, _name: str, is_owner: bool, is_author: bool, is_admin: bool, expected: int
    ) -> None:
        config = self._config()
        self._authored_by(self.user if is_author else self._other_member())
        if is_owner:
            self._own_the_scout(self.user)
        if is_admin:
            self._become_admin()

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"write_scopes": ["dashboard:write"]},
            format="json",
        )

        assert response.status_code == expected, response.json()
        config.refresh_from_db()
        assert config.write_scopes == (["dashboard:write"] if expected == status.HTTP_200_OK else ["notebook:write"])

    def test_a_non_author_may_still_edit_other_fields_and_resend_the_grant(self) -> None:
        # Clients resend whole config objects, so an unchanged `write_scopes` must not turn an
        # ordinary schedule edit into a permission error.
        config = self._config(write_scopes=["dashboard:write"])
        self._authored_by(self._other_member())

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"write_scopes": ["dashboard:write"], "run_interval_minutes": 720},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        config.refresh_from_db()
        assert config.run_interval_minutes == 720

    @parameterized.expand(
        [
            ("plain_member", False, False, "shared", False, None, False, status.HTTP_403_FORBIDDEN),
            ("plain_member_resends_unchanged", False, False, "shared", True, None, False, status.HTTP_200_OK),
            ("scout_author", True, False, "shared", False, None, False, status.HTTP_200_OK),
            ("project_admin_private_image", False, True, "private", False, None, False, status.HTTP_400_BAD_REQUEST),
            ("project_admin_missing_image", False, True, "missing", False, None, False, status.HTTP_400_BAD_REQUEST),
            (
                "scout_author_key_without_skill_scope",
                True,
                False,
                "shared",
                False,
                ["signal_scout:write"],
                False,
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "scout_author_key_with_skill_scope",
                True,
                False,
                "shared",
                False,
                ["signal_scout:write", "llm_skill:write"],
                False,
                status.HTTP_200_OK,
            ),
            ("project_admin_without_skill_editor", False, True, "shared", False, None, True, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_custom_image_needs_the_acting_user_or_an_admin_and_a_shared_image(
        self,
        _name: str,
        is_author: bool,
        is_admin: bool,
        lookup: str,
        already_set: bool,
        key_scopes: list[str] | None,
        deny_skill_editor: bool,
        expected: int,
    ) -> None:
        image_id = uuid4()
        config = self._config(custom_image_id=image_id if already_set else None)
        self._authored_by(self.user if is_author else self._other_member())
        if is_admin:
            self._become_admin()
        found = None if lookup == "missing" else SimpleNamespace(private=lookup == "private")
        if key_scopes:
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self._personal_api_key(key_scopes)}")
        real_check = UserAccessControl.check_access_level_for_resource

        def resource_access(
            access: UserAccessControl, resource: APIScopeObject, required_level: AccessControlLevel
        ) -> bool:
            if deny_skill_editor and resource == "llm_skill":
                return False
            return real_check(access, resource, required_level)

        with (
            patch("products.tasks.backend.facade.api.get_sandbox_custom_image", return_value=found),
            patch.object(
                UserAccessControl, "check_access_level_for_resource", autospec=True, side_effect=resource_access
            ),
        ):
            response = self.client.patch(
                self._detail_url(str(config.id)),
                data={"custom_image_id": str(image_id), "run_interval_minutes": 720},
                format="json",
            )

        assert response.status_code == expected, response.json()
        config.refresh_from_db()
        if expected == status.HTTP_200_OK:
            assert response.json()["custom_image_id"] == str(image_id)
            assert config.custom_image_id == image_id
            assert config.run_interval_minutes == 720
        else:
            assert config.custom_image_id is None

    def test_revoking_write_access_needs_the_same_claim(self) -> None:
        # Narrowing is safe, but the refusal keeps one rule to state: a member who cannot grant
        # cannot rewrite the field at all, so nobody can flip a scout's access behind its author.
        config = self._config(write_scopes=["dashboard:write"])
        self._authored_by(self._other_member())

        response = self.client.patch(self._detail_url(str(config.id)), data={"write_scopes": []}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        config.refresh_from_db()
        assert config.write_scopes == ["dashboard:write"]

    @parameterized.expand(
        [
            ("plain_member_widens", False, False, False, False, status.HTTP_403_FORBIDDEN),
            ("scout_author_widens", True, False, False, False, status.HTTP_200_OK),
            # The started run acts with the author's full access, so an admin must not expose it.
            ("project_admin_widens", False, True, False, False, status.HTTP_403_FORBIDDEN),
            ("project_admin_narrows", False, True, False, True, status.HTTP_200_OK),
            ("plain_member_narrows", False, False, False, True, status.HTTP_403_FORBIDDEN),
            # The scout's runs act as its author, so the author leg alone would let a scout grant itself actions.
            ("authors_sandbox_token_widens", True, False, True, False, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_only_the_acting_user_widens_report_actions_and_an_admin_may_narrow_them(
        self, _name: str, is_author: bool, is_admin: bool, from_sandbox: bool, granted_before: bool, expected: int
    ) -> None:
        granted = {"report_actions": ["make_it_green"], "max_report_actions_per_day": 5}
        ungranted = {"report_actions": [], "max_report_actions_per_day": 3}
        before, requested = (granted, ungranted) if granted_before else (ungranted, granted)
        config = self._config(**before)
        self._authored_by(self.user if is_author else self._other_member())
        if is_admin:
            self._become_admin()
        if from_sandbox:
            app = OAuthApplication.objects.create(
                name="Synthetic scout sandbox",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://example.com/callback",
                algorithm="RS256",
                organization=self.organization,
                user=self.user,
            )
            token = OAuthAccessToken.objects.create(
                user=self.user,
                application=app,
                token="pha_synthetic_scout_config",
                scope="signal_scout:read signal_scout:write inbox:write task:write",
                expires=timezone.now() + timedelta(hours=1),
                scoped_teams=[self.team.id],
                sandbox_task_id=uuid4(),
            )
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")

        response = self.client.patch(self._detail_url(str(config.id)), data=requested, format="json")

        assert response.status_code == expected, response.json()
        config.refresh_from_db()
        stored = {
            "report_actions": config.report_actions,
            "max_report_actions_per_day": config.max_report_actions_per_day,
        }
        assert stored == (requested if expected == status.HTTP_200_OK else before)

    def test_a_stored_object_is_not_a_grant_to_compare_against(self) -> None:
        # The mint path treats a non-list column as no grant, so the gate must read it the same
        # way. Iterating the object's keys would make a non-author's request for exactly those
        # keys look unchanged, and the save would turn a value that grants nothing into a grant.
        config = self._config(write_scopes={"dashboard:write": False})
        self._authored_by(self._other_member())

        response = self.client.patch(
            self._detail_url(str(config.id)), data={"write_scopes": ["dashboard:write"]}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        config.refresh_from_db()
        assert config.write_scopes == {"dashboard:write": False}

    @parameterized.expand(
        [
            # The config API, not only the model, has to give a new scout the default grant.
            ("omitted_takes_the_default", None, status.HTTP_201_CREATED, ["notebook:write"]),
            # Turning the default off at creation narrows nobody's approval, so any member may.
            ("narrowing_the_default_needs_no_claim", [], status.HTTP_201_CREATED, []),
            ("adding_to_the_default_needs_the_claim", ["dashboard:write"], status.HTTP_403_FORBIDDEN, None),
        ]
    )
    def test_a_new_config_starts_with_the_default_grant(
        self, _name: str, requested: list[str] | None, expected: int, stored: list[str] | None
    ) -> None:
        self._authored_by(self._other_member())
        data: dict = {"skill_name": "signals-scout-hygiene"}
        if requested is not None:
            data["write_scopes"] = requested

        response = self.client.post(f"/api/projects/{self.team.id}/signals/scout/configs/", data=data, format="json")

        assert response.status_code == expected, response.json()
        config = SignalScoutConfig.objects.filter(team=self.team, skill_name="signals-scout-hygiene").first()
        assert (config.write_scopes if config else None) == stored

    def test_creating_a_scout_with_a_grant_records_it_in_the_activity_log(self) -> None:
        # A creation diffs against nothing, so without this the log's first entry for a granted
        # scout says nothing about its access and a later revoke has no "before" to point at.
        self._authored_by(self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/signals/scout/configs/",
            data={"skill_name": "signals-scout-hygiene", "write_scopes": ["dashboard:write"]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        entry = ActivityLog.objects.filter(team_id=self.team.id, scope="SignalScoutConfig", activity="created").latest(
            "created_at"
        )
        assert entry.detail is not None
        assert [(change["field"], change["action"], change["after"]) for change in entry.detail["changes"]] == [
            ("write access", "created", ["dashboard:write"])
        ]

    @parameterized.expand(
        [
            # A key minted with only the config scope must not turn into `dashboard:write` on the
            # scout's next run; the person narrowed that credential on purpose.
            ("narrow_key_cannot_grant", ["signal_scout:write"], [], ["dashboard:write"], status.HTTP_403_FORBIDDEN),
            (
                "key_carrying_the_scope_can_grant",
                ["signal_scout:write", "dashboard:write"],
                [],
                ["dashboard:write"],
                status.HTTP_200_OK,
            ),
            # Revoking adds nothing to the credential, so the narrow key may still do it.
            ("narrow_key_can_revoke", ["signal_scout:write"], ["dashboard:write"], [], status.HTTP_200_OK),
        ]
    )
    def test_a_scoped_api_key_must_carry_each_scope_it_grants(
        self, _name: str, key_scopes: list[str], current: list[str], requested: list[str], expected: int
    ) -> None:
        self._become_admin()
        config = self._config(write_scopes=current)
        raw = self._personal_api_key(key_scopes)

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"write_scopes": requested},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {raw}",
        )

        assert response.status_code == expected, response.json()
        config.refresh_from_db()
        assert config.write_scopes == (requested if expected == status.HTTP_200_OK else current)

    @parameterized.expand(
        [
            ("legacy_task_key", ["signal_scout:write", "task:write"], status.HTTP_200_OK),
            ("inbox_and_task_key", ["signal_scout:write", "inbox:write", "task:write"], status.HTTP_200_OK),
            ("inbox_only_key", ["signal_scout:write", "inbox:write"], status.HTTP_403_FORBIDDEN),
            ("narrow_key", ["signal_scout:write"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_adding_an_inbox_tool_accepts_the_legacy_task_scope(
        self, _name: str, key_scopes: list[str], expected: int
    ) -> None:
        self._become_admin()
        config = self._config()
        SignalScoutConfig.objects.filter(pk=config.pk).update(allowed_mcp_tools=["insight-get"])
        raw = self._personal_api_key(key_scopes)

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(
                self._detail_url(str(config.id)),
                data={"allowed_mcp_tools": ["insight-get", "inbox-reports-claim"]},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {raw}",
            )

        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            ("read", ["insight-get"], []),
            ("write", ["dashboard-create"], ["dashboard:write"]),
            ("empty", [], []),
        ]
    )
    def test_tool_list_derives_scopes_and_audits(self, _name: str, tools: list[str], scopes: list[str]) -> None:
        self._authored_by(self.user)
        config = self._config(write_scopes=["insight:write"])
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(self._detail_url(str(config.id)), {"allowed_mcp_tools": tools}, format="json")
        assert response.status_code == 200, response.json()
        config.refresh_from_db()
        assert config.allowed_mcp_tools == tools
        assert config.tool_preset == "custom"
        assert config.write_scopes == scopes
        assert response.json()["allowed_mcp_tools"] == tools
        log = ActivityLog.objects.filter(scope="SignalScoutConfig", item_id=str(config.id), activity="updated").latest(
            "created_at"
        )
        assert log.detail is not None
        fields = {change["field"] for change in log.detail["changes"]}
        assert {"allowed MCP tools", "tool preset", "write access"} <= fields

    @parameterized.expand(
        [
            ("add_scope", None, [], ["dashboard-create"], 403),
            ("same_scope_new_tool", ["dashboard-create"], ["dashboard:write"], ["dashboard-update"], 403),
            ("remove", ["dashboard-create"], ["dashboard:write"], [], 200),
            ("narrow_unrestricted", None, ["dashboard:write"], ["dashboard-create"], 200),
            ("clear", ["dashboard-create"], ["dashboard:write"], None, 403),
        ]
    )
    def test_tool_grant_actor_boundary(
        self, _name: str, current: list[str] | None, scopes: list[str], requested: list[str] | None, expected: int
    ) -> None:
        self._authored_by(self._other_member())
        config = self._config(allowed_mcp_tools=current, write_scopes=scopes)
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(
                self._detail_url(str(config.id)), {"allowed_mcp_tools": requested}, format="json"
            )
        assert response.status_code == expected, response.json()
        config.refresh_from_db()
        assert config.allowed_mcp_tools == (requested if expected == 200 else current)
        if expected == 403:
            assert config.write_scopes == scopes

    @parameterized.expand(
        [
            ("missing", ["signal_scout:write"], 403),
            ("present", ["signal_scout:write", "dashboard:write"], 200),
        ]
    )
    def test_new_tool_requires_credential_scope_even_if_already_granted(
        self, _name: str, scopes: list[str], expected: int
    ) -> None:
        self._authored_by(self.user)
        config = self._config(allowed_mcp_tools=["dashboard-create"], write_scopes=["dashboard:write"])
        token = self._personal_api_key(scopes)
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(
                self._detail_url(str(config.id)),
                {"allowed_mcp_tools": ["dashboard-update"]},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        assert response.status_code == expected, response.json()

    def test_clear_tool_list_preserves_scopes_then_allows_direct_edit(self) -> None:
        self._authored_by(self.user)
        config = self._config(
            allowed_mcp_tools=["dashboard-create"], tool_preset="custom", write_scopes=["dashboard:write"]
        )
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(self._detail_url(str(config.id)), {"allowed_mcp_tools": None}, format="json")
        assert response.status_code == 200, response.json()
        assert response.json()["write_scopes"] == ["dashboard:write"]
        assert response.json()["tool_preset"] is None
        response = self.client.patch(self._detail_url(str(config.id)), {"write_scopes": []}, format="json")
        assert response.status_code == 200, response.json()
        config.refresh_from_db()
        assert config.allowed_mcp_tools is None
        assert config.write_scopes == []

    @parameterized.expand(
        [
            ("saved", {"write_scopes": []}),
            ("incoming", {"write_scopes": [], "allowed_mcp_tools": []}),
            ("clearing", {"write_scopes": [], "allowed_mcp_tools": None}),
        ]
    )
    def test_explicit_list_refuses_direct_scope_edits(self, _name: str, payload: dict) -> None:
        self._authored_by(self.user)
        config = self._config(allowed_mcp_tools=["dashboard-create"], write_scopes=["dashboard:write"])
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(self._detail_url(str(config.id)), payload, format="json")
        assert response.status_code == 400, response.json()
        assert "Write access comes from the tool list" in str(response.json())

    @parameterized.expand(
        [
            ("derived_scopes", ["dashboard-create"], ["dashboard:write"]),
            ("no_write_tools", [], []),
        ]
    )
    def test_explicit_list_accepts_unchanged_scope_resend(
        self, _name: str, tools: list[str], scopes: list[str]
    ) -> None:
        self._authored_by(self.user)
        config = self._config(allowed_mcp_tools=tools, tool_preset="custom", write_scopes=scopes)
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(
                self._detail_url(str(config.id)), {"write_scopes": scopes, "emit": False}, format="json"
            )
        assert response.status_code == 200, response.json()
        config.refresh_from_db()
        assert config.allowed_mcp_tools == tools
        assert config.write_scopes == scopes
        assert config.emit is False

    @parameterized.expand([(False,), (None,), (RuntimeError("Flag unavailable"),)])
    def test_tool_list_fails_closed_without_flag(self, result: object) -> None:
        config = self._config()
        with patch(
            "posthoganalytics.feature_enabled",
            **({"side_effect": result} if isinstance(result, Exception) else {"return_value": result}),
        ):
            response = self.client.patch(self._detail_url(str(config.id)), {"allowed_mcp_tools": []}, format="json")
        assert response.status_code == 400, response.json()
        config.refresh_from_db()
        assert config.allowed_mcp_tools is None
        assert response.json()["attr"] == "allowed_mcp_tools"

    @parameterized.expand(
        [
            ({"allowed_mcp_tools": []},),
            ({"tool_preset": "read_only"},),
            ({"custom_image_id": "8f6d2c1e-4b7a-4e0f-9a3d-5c2b1e7f6a90"},),
            # A scout must not raise or remove its own spend limit.
            ({"spend_limit_usd": "100.00", "spend_limit_window": "month"},),
        ]
    )
    def test_sandbox_token_cannot_select_tools(self, payload: dict) -> None:
        self._authored_by(self.user)
        config = self._config()
        run = _make_run(self.team, scout_config=config, skill_name=config.skill_name)
        _authenticate_as_scout(self, scopes=["signal_scout:write"], sandbox_task_id=run.task_run.task_id)
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(self._detail_url(str(config.id)), payload, format="json")
        assert response.status_code == 403, response.json()
        config.refresh_from_db()
        assert config.allowed_mcp_tools is None
        assert config.custom_image_id is None
        assert config.spend_limit_usd is None

    def test_preset_is_snapshotted_and_reordered_list_does_not_log(self) -> None:
        config = self._config()
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(self._detail_url(str(config.id)), {"tool_preset": "read_only"}, format="json")
        assert response.status_code == 200, response.json()
        config.refresh_from_db()
        assert config.tool_preset == "read_only"
        assert config.allowed_mcp_tools is not None
        assert "insight-get" in config.allowed_mcp_tools
        assert "scout-notes-list" not in config.allowed_mcp_tools
        assert config.write_scopes == []
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(
                self._detail_url(str(config.id)),
                {"allowed_mcp_tools": ["insight-get", "dashboard-get"]},
                format="json",
            )
            assert response.status_code == 200, response.json()
            before = ActivityLog.objects.filter(scope="SignalScoutConfig", item_id=str(config.id)).count()
            response = self.client.patch(
                self._detail_url(str(config.id)),
                {"allowed_mcp_tools": ["dashboard-get", "insight-get", "insight-get"]},
                format="json",
            )
        assert response.status_code == 200, response.json()
        assert ActivityLog.objects.filter(scope="SignalScoutConfig", item_id=str(config.id)).count() == before

    def test_config_create_and_upsert_tool_grants(self) -> None:
        self._authored_by(self.user)
        url = f"/api/projects/{self.team.id}/signals/scout/configs/"
        payload = {"skill_name": "signals-scout-hygiene", "enabled": False, "allowed_mcp_tools": ["dashboard-create"]}
        with patch("posthoganalytics.feature_enabled", return_value=True):
            for expected in (201, 200):
                response = self.client.post(url, payload, format="json")
                assert response.status_code == expected, response.json()
                assert response.json()["write_scopes"] == ["dashboard:write"]
        config = SignalScoutConfig.objects.get(team=self.team, skill_name=payload["skill_name"])
        log = ActivityLog.objects.filter(scope="SignalScoutConfig", item_id=str(config.id), activity="created").latest(
            "created_at"
        )
        assert log.detail is not None
        fields = {change["field"]: change.get("after") for change in log.detail["changes"]}
        assert fields["allowed MCP tools"] == ["dashboard-create"]
        assert fields["tool preset"] == "custom"
        token = self._personal_api_key(["signal_scout:write", "llm_skill:write"])
        payload["allowed_mcp_tools"] = ["dashboard-update"]
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.post(url, payload, format="json", HTTP_AUTHORIZATION=f"Bearer {token}")
        assert response.status_code == 403, response.json()
        config.refresh_from_db()
        assert config.allowed_mcp_tools == ["dashboard-create"]


class TestScoutHarnessConfigLifecycleLockAPI(APIBaseTest):
    def _list_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/configs/"

    def _detail_url(self, config_id: str) -> str:
        return f"{self._list_url()}{config_id}/"

    def _config(self, **kwargs) -> SignalScoutConfig:
        return SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-hygiene", **kwargs)

    def _authored_by(self, user: User) -> None:
        LLMSkill.objects.create(team=self.team, name="signals-scout-hygiene", description="", body="", created_by=user)

    def _other_member(self) -> User:
        return User.objects.create_and_join(self.organization, "other@example.com", None)

    def _become_admin(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def test_batch_lifecycle_claims_preserve_ownership_without_per_scout_queries(self) -> None:
        other = self._other_member()
        configs = []
        for index in range(20):
            name = f"signals-scout-batch-{index}"
            source = index % 4
            config = SignalScoutConfig.objects.create(
                team=self.team,
                skill_name=name,
                lifecycle_locked=True,
                created_by=self.user if source == 3 else other,
                enabled_by=self.user if source == 2 else None,
            )
            configs.append(config)
            if source != 3:
                LLMSkill.objects.create(
                    team=self.team,
                    name=name,
                    description="",
                    body="",
                    created_by=None if source == 2 else self.user,
                    deleted=source == 1,
                )
            if source in (1, 2):
                previous = LLMSkill.objects.create(
                    team=self.team, name=name, description="", body="", created_by=other, deleted=True
                )
                LLMSkill.objects.filter(pk=previous.pk).update(updated_at=timezone.now() - timedelta(days=1))

        with CaptureQueriesContext(connection) as queries:
            assert user_holds_scout_lifecycle_claims(team=self.team, configs=configs, user=self.user)
        assert len(queries) < 20

        configs[-1].created_by_id = other.pk
        assert not user_holds_scout_lifecycle_claims(team=self.team, configs=configs, user=self.user)
        self._become_admin()
        assert user_holds_scout_lifecycle_claims(team=self.team, configs=configs, user=self.user)

    @parameterized.expand(
        [
            ("pause", {"enabled": False}),
            ("stop_emitting", {"emit": False}),
            # A low spend limit stops every run, so it is a pause by another name.
            ("spend_limit", {"spend_limit_usd": "0.01", "spend_limit_window": "month"}),
        ]
    )
    def test_a_locked_scout_refuses_a_lifecycle_write_from_another_member(self, _name: str, body: dict) -> None:
        # The gap this closes: `signal_scout:write` is project-wide, so anyone holding it — a
        # teammate, or an agent running on their credential — could silence any scout in the
        # fleet. Resuming passes the enabled-scout maximum, so the pause does not undo in one step.
        config = self._config(lifecycle_locked=True)
        self._authored_by(self._other_member())

        with patch("products.signals.backend.scout_harness.serializers.scout_spend_limit_enabled", return_value=True):
            response = self.client.patch(self._detail_url(str(config.id)), data=body, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        config.refresh_from_db()
        assert config.enabled is True
        assert config.emit is True
        assert config.spend_limit_usd is None

    @parameterized.expand(
        [
            # The runs act as whoever authored the scout body, so that person keeps the lifecycle.
            ("scout_author", True, False, status.HTTP_200_OK),
            ("project_admin", False, True, status.HTTP_200_OK),
            ("plain_member", False, False, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_pausing_a_locked_scout_needs_the_acting_user_or_an_admin(
        self, _name: str, is_author: bool, is_admin: bool, expected: int
    ) -> None:
        config = self._config(lifecycle_locked=True)
        self._authored_by(self.user if is_author else self._other_member())
        if is_admin:
            self._become_admin()

        response = self.client.patch(self._detail_url(str(config.id)), data={"enabled": False}, format="json")

        assert response.status_code == expected, response.json()
        config.refresh_from_db()
        assert config.enabled is (expected != status.HTTP_200_OK)

    def test_an_unlocked_scout_keeps_the_plain_scope_bar(self) -> None:
        # The lock is opt-in: without it the fleet must behave exactly as before, or every project
        # that never asked for the guard loses its own pause button.
        config = self._config()
        self._authored_by(self._other_member())

        response = self.client.patch(self._detail_url(str(config.id)), data={"enabled": False}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        config.refresh_from_db()
        assert config.enabled is False

    def test_a_locked_scout_still_takes_an_ordinary_edit_that_resends_its_lifecycle(self) -> None:
        # Clients resend whole config objects, so an unchanged `enabled` must not turn a schedule
        # edit into a permission error.
        config = self._config(lifecycle_locked=True)
        self._authored_by(self._other_member())

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"enabled": True, "emit": True, "lifecycle_locked": True, "run_interval_minutes": 720},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        config.refresh_from_db()
        assert config.run_interval_minutes == 720

    @parameterized.expand(
        [
            # Turning the lock on decides who may turn it off, so it asks for the claim from the
            # start — otherwise a member locks a scout out from under its author.
            ("locking", False, True),
            ("unlocking", True, False),
        ]
    )
    def test_changing_the_lock_needs_the_acting_user_or_an_admin(self, _name: str, current: bool, requested: bool):
        config = self._config(lifecycle_locked=current)
        self._authored_by(self._other_member())

        response = self.client.patch(
            self._detail_url(str(config.id)), data={"lifecycle_locked": requested}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        config.refresh_from_db()
        assert config.lifecycle_locked is current

    def test_deleting_a_locked_scout_needs_the_acting_user_or_an_admin(self) -> None:
        # Deletion is the one lifecycle action no cap or status can undo.
        config = self._config(lifecycle_locked=True)
        self._authored_by(self._other_member())

        response = self.client.delete(self._detail_url(str(config.id)))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert SignalScoutConfig.objects.filter(id=config.id).exists()

    def test_the_create_upsert_cannot_pause_a_locked_scout(self) -> None:
        # The create endpoint upserts, so a create body lands on the existing row as an edit —
        # a gate only on PATCH would leave the same pause one POST away.
        config = self._config(lifecycle_locked=True)
        self._authored_by(self._other_member())

        response = self.client.post(
            self._list_url(),
            data={"skill_name": "signals-scout-hygiene", "enabled": False},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        config.refresh_from_db()
        assert config.enabled is True

    def _archive_url(self) -> str:
        return f"/api/projects/{self.team.id}/llm_skills/name/signals-scout-hygiene/archive"

    def test_archiving_the_skill_cannot_delete_a_locked_scout_behind_the_lock(self) -> None:
        # The delete flow archives the scout's skill first and only then deletes its config, so a
        # gate on the config alone still let a non-owner stop a locked scout for good — and there
        # is no unarchive. The archive has to refuse before it tombstones anything.
        config = self._config(lifecycle_locked=True)
        self._authored_by(self._other_member())

        response = self.client.post(self._archive_url())

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert LLMSkill.objects.filter(name="signals-scout-hygiene", deleted=False).exists()
        config.refresh_from_db()
        assert config.enabled is True

    @parameterized.expand(
        [
            ("scout_author", True, False, status.HTTP_204_NO_CONTENT),
            ("project_admin", False, True, status.HTTP_204_NO_CONTENT),
            ("plain_member", False, False, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_archiving_a_locked_scouts_skill_needs_the_acting_user_or_an_admin(
        self, _name: str, is_author: bool, is_admin: bool, expected: int
    ) -> None:
        self._config(lifecycle_locked=True)
        self._authored_by(self.user if is_author else self._other_member())
        if is_admin:
            self._become_admin()

        response = self.client.post(self._archive_url())

        assert response.status_code == expected, response.content
        archived = not LLMSkill.objects.filter(name="signals-scout-hygiene", deleted=False).exists()
        assert archived is (expected == status.HTTP_204_NO_CONTENT)

    def test_archiving_an_unlocked_scouts_skill_keeps_the_plain_bar(self) -> None:
        # The lock is opt-in, so a project that never turned it on must keep deleting scouts the
        # way it always did.
        self._config()
        self._authored_by(self._other_member())

        response = self.client.post(self._archive_url())

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert not LLMSkill.objects.filter(name="signals-scout-hygiene", deleted=False).exists()

    def test_archiving_an_ordinary_skill_is_untouched_by_the_guard(self) -> None:
        # The guard runs on every archive in the project, so a skill that is not a scout at all
        # must not pay for it.
        LLMSkill.objects.create(team=self.team, name="not-a-scout", description="", body="")

        response = self.client.post(f"/api/projects/{self.team.id}/llm_skills/name/not-a-scout/archive")

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert not LLMSkill.objects.filter(name="not-a-scout", deleted=False).exists()

    @parameterized.expand(
        [
            ("scout_author", True, status.HTTP_201_CREATED),
            ("plain_member", False, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_registering_a_locked_config_needs_the_acting_user_or_an_admin(
        self, _name: str, is_author: bool, expected: int
    ) -> None:
        self._authored_by(self.user if is_author else self._other_member())

        response = self.client.post(
            self._list_url(),
            data={"skill_name": "signals-scout-hygiene", "enabled": False, "lifecycle_locked": True},
            format="json",
        )

        assert response.status_code == expected, response.json()
        assert SignalScoutConfig.objects.filter(skill_name="signals-scout-hygiene").exists() is (
            expected == status.HTTP_201_CREATED
        )

    @parameterized.expand(
        [
            ("scout_author", True, status.HTTP_200_OK),
            ("plain_member", False, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_renaming_a_locked_scouts_skill_needs_the_acting_user_and_moves_the_config(
        self, _name: str, is_author: bool, expected: int
    ) -> None:
        author = self.user if is_author else self._other_member()
        LLMSkill.objects.create(team=self.team, name="custom-watch", description="", body="", created_by=author)
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="custom-watch", lifecycle_locked=True)

        response = self.client.post(
            f"/api/projects/{self.team.id}/llm_skills/name/custom-watch/rename",
            data={"new_name": "custom-watch-renamed"},
            format="json",
        )

        assert response.status_code == expected, response.content
        config.refresh_from_db()
        renamed = expected == status.HTTP_200_OK
        assert config.skill_name == ("custom-watch-renamed" if renamed else "custom-watch")
        assert LLMSkill.objects.filter(name="custom-watch-renamed", deleted=False).exists() is renamed

    def test_the_owner_deletes_a_locked_scout_after_archiving_its_skill(self) -> None:
        config = self._config(lifecycle_locked=True, created_by=self._other_member())
        self._authored_by(self.user)

        archive = self.client.post(self._archive_url())
        destroy = self.client.delete(self._detail_url(str(config.id)))

        assert archive.status_code == status.HTTP_204_NO_CONTENT, archive.content
        assert destroy.status_code == status.HTTP_204_NO_CONTENT, destroy.content
        assert not SignalScoutConfig.objects.filter(id=config.id).exists()

    def test_the_owner_locks_the_scout_and_the_read_surfaces_it(self) -> None:
        # Wiring guard: the flag has to round-trip through the update serializer and the read
        # shape, or the settings UI cannot show or set the lock at all.
        config = self._config()
        self._authored_by(self.user)

        response = self.client.patch(self._detail_url(str(config.id)), data={"lifecycle_locked": True}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["lifecycle_locked"] is True
        config.refresh_from_db()
        assert config.lifecycle_locked is True


class TestWriteScopesValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("empty_is_read_only", [], True, []),
            ("allowlisted_pair", ["insight:write", "dashboard:write"], True, ["dashboard:write", "insight:write"]),
            # Sorted and deduped, so resending the same set in another order is not a change and
            # never shows up in the activity log as one.
            ("deduped_and_sorted", ["alert:write", "alert:write"], True, ["alert:write"]),
            (
                "skills_and_warehouse_scopes",
                ["warehouse_view:write", "llm_skill:write"],
                True,
                ["llm_skill:write", "warehouse_view:write"],
            ),
            ("ungrantable_scope", ["feature_flag:write"], False, None),
            # A scout run acts as its skill's author, so this scope would let a scout widen its own
            # grant through the scout config endpoint. It stays ungrantable until that has a gate.
            ("scout_config_scope", ["signal_scout:write"], False, None),
            # A read scope grants nothing but would read as a grant in the settings UI.
            ("read_scope", ["dashboard:read"], False, None),
            ("internal_scope", ["signal_scout_report:write"], False, None),
        ]
    )
    def test_write_scopes_validation(
        self, _name: str, scopes: list[str], valid: bool, expected: list[str] | None
    ) -> None:
        serializer = SignalScoutConfigUpdateSerializer(data={"write_scopes": scopes}, partial=True)
        assert serializer.is_valid() is valid, serializer.errors
        if valid:
            assert serializer.validated_data["write_scopes"] == expected
        else:
            assert "write_scopes" in serializer.errors

    @parameterized.expand(
        [
            ("make_it_green", ["make_it_green"], True, ["make_it_green"]),
            ("resolve_conflicts", ["resolve_conflicts"], True, ["resolve_conflicts"]),
            (
                "both_fixed_prompt_actions",
                ["resolve_conflicts", "make_it_green"],
                True,
                ["make_it_green", "resolve_conflicts"],
            ),
            # Both carry text a scout can write, and the run they start holds its acting user's full access.
            ("ask", ["ask"], False, None),
            ("suggested_prompt", ["suggested_prompt"], False, None),
            # Merging stays with a person, so no config can carry it.
            ("get_it_merged", ["get_it_merged"], False, None),
            ("unknown_kind", ["update_branch"], False, None),
        ]
    )
    def test_report_actions_validation(
        self, _name: str, kinds: list[str], valid: bool, expected: list[str] | None
    ) -> None:
        serializer = SignalScoutConfigUpdateSerializer(data={"report_actions": kinds}, partial=True)
        assert serializer.is_valid() is valid, serializer.errors
        if valid:
            assert serializer.validated_data["report_actions"] == expected
        else:
            assert "report_actions" in serializer.errors

    @parameterized.expand(
        [
            ("unknown", ["invented-tool", "another-unknown"]),
            ("superseded", ["signals-scout-config-update"]),
            ("unholdable", ["create-feature-flag"]),
            ("context", ["scout-emit-report", "scout-notes-list"]),
        ]
    )
    def test_tool_validation_names_every_rejected_tool(self, _name: str, tools: list[str]) -> None:
        serializer = SignalScoutConfigUpdateSerializer(data={"allowed_mcp_tools": tools}, partial=True)
        assert not serializer.is_valid()
        for tool in tools:
            assert tool in str(serializer.errors["allowed_mcp_tools"])

    def test_tool_list_and_preset_are_mutually_exclusive(self) -> None:
        serializer = SignalScoutConfigUpdateSerializer(
            data={"allowed_mcp_tools": [], "tool_preset": "read_only"}, partial=True
        )
        assert not serializer.is_valid()
        assert "not both" in str(serializer.errors)

    def test_support_notes_preset_is_accepted_once_its_write_scope_is_grantable(self) -> None:
        serializer = SignalScoutConfigUpdateSerializer(data={"tool_preset": "support_notes"}, partial=True)
        assert serializer.is_valid(), serializer.errors


class TestScoutHarnessConfigModelAPI(APIBaseTest):
    _FLAG_PATH = "products.signals.backend.scout_harness.serializers.scout_model_config_enabled"

    def _detail_url(self, config_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/configs/{config_id}/"

    def test_patch_persists_model_when_flag_on(self) -> None:
        # Wiring guard: the viewset routes `model` through the update serializer and the read
        # shape returns it for a team inside the `scouts-model-config` dogfood.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-judge")
        with patch(self._FLAG_PATH, return_value=True):
            response = self.client.patch(
                self._detail_url(str(config.id)), data={"model": "claude-opus-4-5"}, format="json"
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["model"] == "claude-opus-4-5"
        config.refresh_from_db()
        assert config.model == "claude-opus-4-5"

    def test_patch_rejects_model_outside_the_flag(self) -> None:
        # The dogfood gate on the write path: without the flag a pin can't be stored at all.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-judge")
        with patch(self._FLAG_PATH, return_value=False):
            response = self.client.patch(
                self._detail_url(str(config.id)), data={"model": "claude-opus-4-5"}, format="json"
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        config.refresh_from_db()
        assert config.model is None

    @parameterized.expand([("null_clears", None), ("blank_normalizes_to_null", "  ")])
    def test_clearing_model_stays_ungated(self, _name: str, cleared_value: str | None) -> None:
        # A team that leaves the preview must still be able to remove a stored pin.
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-judge", model="claude-opus-4-5"
        )
        with patch(self._FLAG_PATH, return_value=False):
            response = self.client.patch(self._detail_url(str(config.id)), data={"model": cleared_value}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()
        config.refresh_from_db()
        assert config.model is None

    def test_resending_stored_model_unchanged_stays_ungated(self) -> None:
        # Clients resend whole config objects, so after a team leaves the preview an unchanged
        # stored pin must not 400 an unrelated edit.
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-judge", model="claude-opus-4-5"
        )
        with patch(self._FLAG_PATH, return_value=False):
            response = self.client.patch(
                self._detail_url(str(config.id)),
                data={"model": "claude-opus-4-5", "emit": False},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        config.refresh_from_db()
        assert config.model == "claude-opus-4-5"
        assert config.emit is False

    def test_patch_rejects_model_outside_catalog(self) -> None:
        # A typo'd pin would fail every scheduled run until cleared, so the write names the
        # available models instead of storing it.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-judge")
        with patch(self._FLAG_PATH, return_value=True):
            response = self.client.patch(
                self._detail_url(str(config.id)), data={"model": "claude-opus-4-55"}, format="json"
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Available models" in str(response.json())
        config.refresh_from_db()
        assert config.model is None


class TestScoutHarnessScratchpadAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        # remember (create) and forget require `signal_scratchpad_internal:write` — session auth
        # is rejected, so authenticate with the scout-internal token like the harness does.
        _authenticate_as_scout(self)

    def _list_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/scratchpad/"

    def _forget_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/scratchpad/forget/"

    def test_remember_creates_entry(self) -> None:
        body = {"key": "k1", "content": "checkout regression noise — already tracked"}
        response = self.client.post(self._list_url(), data=body, format="json")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["key"] == "k1"
        assert data["content"] == "checkout regression noise — already tracked"

    def test_remember_stamps_the_pipeline_stage_behind_the_token(self) -> None:
        # The wiring guard for writer identity: the stage is derived from the token's bound task,
        # so a research run's memory has to come back attributed without the body saying anything.
        # A scout's write is unaffected — `test_remember_creates_entry` covers that path.
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(
            team=self.team,
            title="Research: checkout 500s",
            description="research",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )
        TaskRun.objects.create(task=task, team=self.team, state={"ai_stage": AI_STAGE_RESEARCH})
        _authenticate_as_scout(self, scopes="signals_research", sandbox_task_id=task.id)

        response = self.client.post(
            self._list_url(),
            data={"key": "k1", "content": "payments team owns checkout"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["created_by_skill"] == PIPELINE_AUDIENCE

    def test_remember_idempotent_upsert_on_team_key(self) -> None:
        first = self.client.post(self._list_url(), data={"key": "k1", "content": "v1"}, format="json")
        second = self.client.post(self._list_url(), data={"key": "k1", "content": "v2"}, format="json")
        assert first.status_code == status.HTTP_200_OK
        assert second.status_code == status.HTTP_200_OK
        assert SignalScratchpad.objects.filter(team=self.team, key="k1").count() == 1
        assert SignalScratchpad.objects.get(team=self.team, key="k1").content == "v2"

    def test_remember_with_a_stale_if_updated_at_keeps_the_other_writers_update(self) -> None:
        self.client.post(self._list_url(), data={"key": "k1", "content": "v1"}, format="json")
        read_by_both = self.client.get(self._list_url(), {"key": "k1"}).json()[0]["updated_at"]

        first = self.client.post(
            self._list_url(), data={"key": "k1", "content": "v2", "if_updated_at": read_by_both}, format="json"
        )
        second = self.client.post(
            self._list_url(), data={"key": "k1", "content": "v3", "if_updated_at": read_by_both}, format="json"
        )

        assert first.status_code == status.HTTP_200_OK
        assert first.json()["updated_at"] != read_by_both
        assert second.status_code == status.HTTP_409_CONFLICT
        assert second.json()["updated_at"] == first.json()["updated_at"]
        assert SignalScratchpad.objects.get(team=self.team, key="k1").content == "v2"

    @parameterized.expand(
        [
            ("missing_key", "2026-01-01T00:00:00+00:00", status.HTTP_409_CONFLICT),
            ("unparseable", "yesterday", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_remember_with_if_updated_at_writes_nothing_when_it_cannot_match(
        self, _name: str, if_updated_at: str, expected_status: int
    ) -> None:
        response = self.client.post(
            self._list_url(), data={"key": "k1", "content": "v1", "if_updated_at": if_updated_at}, format="json"
        )

        assert response.status_code == expected_status
        assert not SignalScratchpad.objects.filter(team=self.team, key="k1").exists()

    def test_key_search_returns_an_expired_marker_and_remember_reports_the_revived_expiry(self) -> None:
        self.client.post(self._list_url(), data={"key": "k1", "content": "v1"}, format="json")
        SignalScratchpad.objects.filter(team=self.team, key="k1").update(expires_at=timezone.now() - timedelta(days=1))

        [marker] = self.client.get(self._list_url(), {"key": "k1"}).json()
        prefix_search = self.client.get(self._list_url(), {"key_prefix": "k"}).json()
        revived = self.client.post(self._list_url(), data={"key": "k1", "content": "v2"}, format="json").json()

        assert (marker["content"], marker["expired"], marker["last_changed_by_skill"]) == ("", True, None)
        assert prefix_search == []
        assert revived["revived_expiry"]["expires_at"] == marker["expires_at"]

    def test_search_filters_by_creating_skill(self) -> None:
        errors_run = _make_run(self.team, skill_name="signals-scout-errors")
        flags_run = _make_run(self.team, skill_name="signals-scout-flags")
        SignalScratchpad.objects.create(team=self.team, key="errors", content="v", created_by_run=errors_run)
        SignalScratchpad.objects.create(team=self.team, key="flags", content="v", created_by_run=flags_run)

        response = self.client.get(self._list_url(), {"skill_name": "signals-scout-errors"})

        assert response.status_code == status.HTTP_200_OK
        assert [row["key"] for row in response.json()] == ["errors"]

    def test_search_filters_by_key_prefix(self) -> None:
        SignalScratchpad.objects.create(team=self.team, key="report:checkout", content="v")
        SignalScratchpad.objects.create(team=self.team, key="dedupe:checkout", content="filed as report:checkout")

        response = self.client.get(self._list_url(), {"key_prefix": "report:"})

        assert response.status_code == status.HTTP_200_OK
        assert [row["key"] for row in response.json()] == ["report:checkout"]

    def test_search_returns_team_entries(self) -> None:
        SignalScratchpad.objects.create(team=self.team, key="active", content="still relevant")
        SignalScratchpad.objects.create(team=self.team, key="another", content="more memory")
        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        keys = {row["key"] for row in response.json()}
        assert keys == {"active", "another"}

    def test_search_text_filter_uses_ilike(self) -> None:
        SignalScratchpad.objects.create(team=self.team, key="match", content="The CHECKOUT funnel is broken")
        SignalScratchpad.objects.create(team=self.team, key="miss", content="image loading is slow")
        response = self.client.get(f"{self._list_url()}?text=checkout")
        assert response.status_code == status.HTTP_200_OK
        keys = [row["key"] for row in response.json()]
        assert keys == ["match"]

    def test_search_rejects_text_the_trigram_indexes_cannot_serve(self) -> None:
        response = self.client.get(self._list_url(), {"text": "ai"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "text"

    def test_search_keys_only_blanks_content(self) -> None:
        SignalScratchpad.objects.create(team=self.team, key="k1", content="a long body")
        response = self.client.get(f"{self._list_url()}?keys_only=true")
        assert response.status_code == status.HTTP_200_OK
        row = response.json()[0]
        assert row["key"] == "k1"
        assert row["content"] == ""

    @parameterized.expand(
        [
            ("whole_body", {}, "abcdefghij", 10, None),
            ("preview", {"content_max_chars": 4}, "abcd", 10, 4),
            ("middle_page", {"content_offset": 4, "content_max_chars": 4}, "efgh", 10, 8),
            ("last_page", {"content_offset": 8, "content_max_chars": 4}, "ij", 10, None),
            ("rest_of_body", {"content_offset": 3}, "defghij", 10, None),
            ("past_the_end", {"content_offset": 20}, "", 10, None),
            ("keys_only", {"keys_only": "true", "content_offset": 4}, "", None, None),
        ]
    )
    def test_search_pages_long_content(
        self,
        _name: str,
        query: dict[str, str | int],
        content: str,
        total_length: int | None,
        next_offset: int | None,
    ) -> None:
        SignalScratchpad.objects.create(team=self.team, key="k1", content="abcdefghij")
        response = self.client.get(self._list_url(), {"key": "k1", **query})
        assert response.status_code == status.HTTP_200_OK
        [row] = response.json()
        assert (row["content"], row["content_total_length"], row["content_next_offset"]) == (
            content,
            total_length,
            next_offset,
        )

    @parameterized.expand([("default", "", ["live"]), ("include_expired", "?include_expired=true", ["live", "lapsed"])])
    def test_search_hides_expired_entries_unless_asked_for(
        self, _name: str, query: str, expected_keys: list[str]
    ) -> None:
        SignalScratchpad.objects.create(team=self.team, key="live", content="still true")
        SignalScratchpad.objects.create(
            team=self.team, key="lapsed", content="cooldown", expires_at=timezone.now() - timedelta(days=1)
        )
        response = self.client.get(f"{self._list_url()}{query}")
        assert response.status_code == status.HTTP_200_OK
        assert sorted(row["key"] for row in response.json()) == sorted(expected_keys)

    def test_remember_stores_and_returns_expires_at(self) -> None:
        expiry = timezone.now() + timedelta(days=2)
        response = self.client.post(
            self._list_url(),
            data={"key": "cooldown", "content": "hold off", "expires_at": expiry.isoformat()},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["expires_at"] == expiry.isoformat()
        assert SignalScratchpad.objects.get(team=self.team, key="cooldown").expires_at == expiry

    def test_remember_rejects_expiry_on_a_followup_queue_entry(self) -> None:
        # Wiring guard: the invariant lives in `remember`, so the endpoint has to surface it as a
        # 400 rather than writing a follow-up that vanishes from the scout's queue.
        response = self.client.post(
            self._list_url(),
            data={
                "key": f"{FOLLOWUP_KEY_PREFIX}signals-scout-errors:checkout",
                "content": "pending",
                "expires_at": (timezone.now() + timedelta(days=3)).isoformat(),
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalScratchpad.objects.filter(team=self.team).exists()

    @parameterized.expand(
        [
            ("past", "2020-01-01T00:00:00Z"),
            ("malformed", "in thirty days"),
        ]
    )
    def test_remember_drops_invalid_expires_at_without_losing_the_write(self, _name: str, expires_at: str) -> None:
        # The agent computes `expires_at` itself and a share of writes carry a past or unparseable
        # value. The content is the memory worth keeping, so an invalid expiry is dropped (the entry
        # lands durable) rather than rejecting the whole write. Wiring guard for the best-effort field.
        response = self.client.post(
            self._list_url(),
            data={"key": "k1", "content": "v", "expires_at": expires_at},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        row = SignalScratchpad.objects.get(team=self.team, key="k1")
        assert row.expires_at is None
        assert row.content == "v"

    @parameterized.expand(
        [
            # The agent writes the expiry from a clock it can only guess at, so it often omits the
            # UTC offset or gives the date alone. Both read as a valid instant in the project's
            # timezone. Each used to be refused at the client boundary, which cost the whole write.
            ("no_offset", "2035-10-05T09:30:00", datetime(2035, 10, 5, 9, 30, tzinfo=UTC)),
            ("bare_date", "2035-10-05", datetime(2035, 10, 5, 0, 0, tzinfo=UTC)),
        ]
    )
    def test_remember_honors_an_expiry_that_names_no_offset(
        self, _name: str, expires_at: str, expected: datetime
    ) -> None:
        response = self.client.post(
            self._list_url(),
            data={"key": "k1", "content": "v", "expires_at": expires_at},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert SignalScratchpad.objects.get(team=self.team, key="k1").expires_at == expected

    def test_search_does_not_leak_other_teams_memory(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        SignalScratchpad.objects.create(team=other, key="theirs", content="leaked?")
        SignalScratchpad.objects.create(team=self.team, key="ours", content="visible")
        response = self.client.get(self._list_url())
        keys = [row["key"] for row in response.json()]
        assert keys == ["ours"]

    def test_forget_removes_entry(self) -> None:
        SignalScratchpad.objects.create(team=self.team, key="k1", content="v")
        response = self.client.post(self._forget_url(), data={"key": "k1"}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"deleted": True}
        assert not SignalScratchpad.objects.filter(team=self.team, key="k1").exists()

    def test_forget_returns_false_when_key_missing(self) -> None:
        response = self.client.post(self._forget_url(), data={"key": "ghost"}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"deleted": False}

    @parameterized.expand(
        [
            ("memory_upkeep_scout", MEMORY_UPKEEP_SCOUT, status.HTTP_403_FORBIDDEN),
            ("other_scout", "signals-scout-errors", status.HTTP_200_OK),
        ]
    )
    def test_forget_refuses_a_memory_upkeep_sandbox_run(self, _name: str, skill_name: str, expected: int) -> None:
        SignalScratchpad.objects.create(team=self.team, key="k1", content="v")
        sandbox_run = _make_run(self.team, skill_name=skill_name)
        _authenticate_as_scout(self, sandbox_task_id=sandbox_run.task_run.task_id)

        response = self.client.post(self._forget_url(), data={"key": "k1"}, format="json")

        assert response.status_code == expected, response.json()
        refused = expected == status.HTTP_403_FORBIDDEN
        assert ("expires_at" in response.json().get("detail", "")) is refused
        assert SignalScratchpad.objects.filter(team=self.team, key="k1").exists() is refused

    def test_remember_accepts_run_id_belonging_to_same_team(self) -> None:
        run = _make_run(self.team)
        response = self.client.post(
            self._list_url(),
            data={"key": "k1", "content": "v", "run_id": str(run.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        row = SignalScratchpad.objects.get(team=self.team, key="k1")
        assert str(row.created_by_run_id) == str(run.id)

    def test_remember_drops_run_id_from_another_team(self) -> None:
        # A run UUID from another team must not create cross-team lineage on this
        # team's memory row — but lineage is best-effort, so the write still lands
        # with `created_by_run_id` left null rather than being rejected. This caller's
        # token names no task, so there is no sandbox run to fall back to either.
        other = Team.objects.create(organization=self.organization, name="Other")
        other_run = _make_run(other)
        response = self.client.post(
            self._list_url(),
            data={"key": "k1", "content": "v", "run_id": str(other_run.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        row = SignalScratchpad.objects.get(team=self.team, key="k1")
        assert row.created_by_run_id is None

    def test_remember_drops_unknown_run_id(self) -> None:
        # A well-formed UUID that doesn't reference any run row is dropped (no orphan
        # lineage), but the memory write itself must never be lost over it. This caller's
        # token names no task, so there is no sandbox run to fall back to either.
        response = self.client.post(
            self._list_url(),
            data={"key": "k1", "content": "v", "run_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        row = SignalScratchpad.objects.get(team=self.team, key="k1")
        assert row.created_by_run_id is None

    @parameterized.expand(
        [
            ("not_a_uuid", "not-a-uuid"),
            # The shape scouts actually send: a run UUID retyped out of the run prompt with a
            # group dropped.
            ("truncated_uuid", "01a0658a-30c3-7efb-bf14e4690b67"),
        ]
    )
    def test_remember_keeps_the_write_when_run_id_is_unparseable(self, _name: str, run_id: str) -> None:
        # The scout copies `run_id` out of its prompt by hand, so a share of writes carry a
        # mistyped one. Lineage is best-effort metadata and the memory is the part worth keeping,
        # so an unparseable id must not cost the whole write. Wiring guard for the best-effort field.
        response = self.client.post(
            self._list_url(),
            data={"key": "k1", "content": "v", "run_id": run_id},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert SignalScratchpad.objects.get(team=self.team, key="k1").content == "v"

    @parameterized.expand(
        [
            ("omitted", None),
            ("unparseable", "01a0658a-30c3-7efb-bf14e4690b67"),
            ("names_no_run", "00000000-0000-0000-0000-000000000000"),
        ]
    )
    def test_remember_attributes_the_entry_to_the_sandbox_run(self, _name: str, run_id: str | None) -> None:
        # The contract the scout fleet depends on: a memory written from a scout sandbox keeps its
        # run link even when the body carries no usable `run_id`. The token's bound task is the
        # server's own record of which run is writing, so the typo costs nothing.
        run = _make_run(self.team)
        _authenticate_as_scout(self, sandbox_task_id=run.task_run.task_id)
        body: dict = {"key": "k1", "content": "v"}
        if run_id is not None:
            body["run_id"] = run_id

        response = self.client.post(self._list_url(), data=body, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        row = SignalScratchpad.objects.get(team=self.team, key="k1")
        assert str(row.created_by_run_id) == str(run.id)

    def test_remember_prefers_a_run_id_the_body_names_over_the_sandbox_run(self) -> None:
        # The fallback only fills a gap. A scout writing on behalf of an earlier run still gets
        # the run it named.
        named = _make_run(self.team)
        sandbox_run = _make_run(self.team)
        _authenticate_as_scout(self, sandbox_task_id=sandbox_run.task_run.task_id)

        response = self.client.post(
            self._list_url(),
            data={"key": "k1", "content": "v", "run_id": str(named.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        row = SignalScratchpad.objects.get(team=self.team, key="k1")
        assert str(row.created_by_run_id) == str(named.id)

    def test_revisions_name_the_sandbox_run_and_survive_a_forget(self) -> None:
        # A body `run_id` can name a sibling's run, so a revision must name the token's run instead.
        named = _make_run(self.team)
        sandbox_run = _make_run(self.team)
        _authenticate_as_scout(self, sandbox_task_id=sandbox_run.task_run.task_id)
        for content in ("v1", "v2"):
            response = self.client.post(
                self._list_url(), data={"key": "k1", "content": content, "run_id": str(named.id)}, format="json"
            )
            assert response.status_code == status.HTTP_200_OK, response.json()
        assert self.client.post(self._forget_url(), data={"key": "k1"}, format="json").json() == {"deleted": True}

        response = self.client.get(self._list_url(), {"key": "k1", "include_revisions": "true"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        [entry] = response.json()
        assert [(r["content"], r["change"], r["changed_by_run_id"]) for r in entry["revisions"]] == [
            ("v2", "forget", str(sandbox_run.id)),
            ("v1", "overwrite", str(sandbox_run.id)),
        ]

    @parameterized.expand(
        [
            ("not_in_use_key", "not-in-use:feature-flags", None, 1),
            ("not_in_use_key_body_names_a_sibling_run", "not-in-use:feature-flags", "sibling", 1),
            ("pattern_key", "pattern:feature-flags:baseline", None, None),
        ]
    )
    def test_remember_counts_not_in_use_writes_against_the_sandbox_run(
        self, _name: str, key: str, body_run: str | None, expected: int | None
    ) -> None:
        sandbox_run = _make_run(self.team)
        sibling_run = _make_run(self.team)
        _authenticate_as_scout(self, sandbox_task_id=sandbox_run.task_run.task_id)
        body: dict = {"key": key, "content": "Product is off for this project."}
        if body_run == "sibling":
            body["run_id"] = str(sibling_run.id)

        response = self.client.post(self._list_url(), data=body, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        sandbox_run.refresh_from_db()
        sibling_run.refresh_from_db()
        assert (sandbox_run.metadata or {}).get(NOT_IN_USE_WRITES_KEY) == expected
        assert NOT_IN_USE_WRITES_KEY not in (sibling_run.metadata or {})


class TestScoutHarnessScratchpadDiscardAPI(APIBaseTest):
    def _discard_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/scratchpad/discard/"

    @parameterized.expand(
        [
            ("scout_scope_only", ["signal_scout:write"], status.HTTP_403_FORBIDDEN, True),
            ("scratchpad_internal_scope_only", ["signal_scratchpad_internal:write"], status.HTTP_403_FORBIDDEN, True),
            ("both_steering_scopes", ["signal_scout:write", "llm_skill:write"], status.HTTP_200_OK, False),
        ]
    )
    def test_api_keys_need_the_steering_scopes(
        self, _name: str, scopes: list[str], expected: int, entry_survives: bool
    ) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        SignalScratchpad.objects.create(team=self.team, key="dedupe:stale", content="old marker")
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw), scopes=scopes)
        self.client.logout()

        response = self.client.post(
            self._discard_url(), data={"key": "dedupe:stale"}, format="json", HTTP_AUTHORIZATION=f"Bearer {raw}"
        )

        assert response.status_code == expected, response.content
        assert SignalScratchpad.objects.filter(team=self.team, key="dedupe:stale").exists() == entry_survives

    @parameterized.expand([("live_entry", True), ("history_only", False)])
    def test_editor_discard_removes_the_entry_and_its_history(self, _name: str, live: bool) -> None:
        key = "dedupe:stale"
        if live:
            SignalScratchpad.objects.create(team=self.team, key=key, content="current")
        for history_key in (key, "dedupe:keep"):
            SignalScratchpadRevision.objects.create(
                team=self.team, key=history_key, content="previous", change=SignalScratchpadRevision.Change.OVERWRITE
            )

        response = self.client.post(self._discard_url(), data={"key": key}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {"deleted": True}
        assert not SignalScratchpad.objects.filter(team=self.team, key=key).exists()
        assert list(SignalScratchpadRevision.objects.filter(team=self.team).values_list("key", flat=True)) == [
            "dedupe:keep"
        ]

    def test_session_discard_requires_skill_editor_rbac(self) -> None:
        from products.access_control.backend.facade.user_access_control import UserAccessControl

        SignalScratchpad.objects.create(team=self.team, key="dedupe:stale", content="old marker")
        real_check = UserAccessControl.check_access_level_for_resource

        def deny_llm_skill(
            self_: UserAccessControl, resource: APIScopeObject, required_level: AccessControlLevel
        ) -> bool:
            if resource == "llm_skill":
                return False
            return real_check(self_, resource, required_level)

        with patch.object(UserAccessControl, "check_access_level_for_resource", autospec=True) as mock_check:
            mock_check.side_effect = deny_llm_skill
            denied = self.client.post(self._discard_url(), data={"key": "dedupe:stale"}, format="json")
        assert denied.status_code == status.HTTP_403_FORBIDDEN
        assert SignalScratchpad.objects.filter(team=self.team, key="dedupe:stale").exists()

        allowed = self.client.post(self._discard_url(), data={"key": "dedupe:stale"}, format="json")
        assert allowed.status_code == status.HTTP_200_OK
        assert allowed.json() == {"deleted": True}
        assert not SignalScratchpad.objects.filter(team=self.team, key="dedupe:stale").exists()


class TestSearchMemoryQuerySerializer(SimpleTestCase):
    @parameterized.expand(
        [
            ("blank", "", True),
            ("word", "checkout", True),
            ("key_prefix", "pattern:impl:posthog/posthog", True),
            ("three_digits", "404", True),
            ("non_ascii_word", "café", True),
            ("two_chars_before_separator", "ai_", True),
            ("two_chars_after_separator", ":pr", True),
            ("two_chars", "ai", False),
            ("short_words_split_by_separators", "a-b_c d", False),
            ("punctuation_only", "%%%", False),
        ]
    )
    def test_text_needs_a_trigram(self, _name: str, text: str, valid: bool) -> None:
        assert SearchMemoryQuerySerializer(data={"text": text}).is_valid() is valid


class TestScoutHarnessNotesAPI(APIBaseTest):
    # Session auth throughout — unlike the scratchpad, the notes surface is deliberately on the
    # user-grantable `signal_scout` scopes, so any team member's session/PAK can write.

    def _list_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/notes/"

    def _detail_url(self, note_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/notes/{note_id}/"

    def _make_scout_skill(self, name: str = "signals-scout-web-analytics") -> None:
        # A scout is a skill that holds a config, so a note target needs both rows.
        LLMSkill.objects.create(team=self.team, name=name, description="scout", body="watch")
        SignalScoutConfig.objects.create(team=self.team, skill_name=name)

    def test_create_and_list_roundtrip_with_attribution(self) -> None:
        self._make_scout_skill()
        self.user.first_name = "Ann"
        self.user.save()
        response = self.client.post(
            self._list_url(),
            data={"content": "watch the new checkout flow", "skill_name": "signals-scout-web-analytics"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        created = response.json()
        assert created["skill_name"] == "signals-scout-web-analytics"
        assert created["created_by_name"] == "Ann"
        # Author email must NOT surface: the list rides the public `signal_scout:read` scope,
        # while member emails are gated behind the internal-scope roster.
        assert "created_by_email" not in created

        listed = self.client.get(self._list_url())
        assert listed.status_code == status.HTTP_200_OK
        assert [row["id"] for row in listed.json()] == [created["id"]]

    def test_create_accepts_a_pipeline_audience_with_no_scout_skill(self) -> None:
        # A pipeline audience names a stage of the report pipeline, which has no `LLMSkill` row,
        # so it must clear the write path without one.
        response = self.client.post(
            self._list_url(),
            data={"content": "route billing-adjacent reports to the billing folks", "skill_name": PIPELINE_AUDIENCE},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["skill_name"] == PIPELINE_AUDIENCE

    @parameterized.expand(
        [
            # (target, include_general, expected contents) — a target's list must carry its own
            # notes plus the fleet-wide general notes, and never another target's. A pipeline
            # audience reads the same way a scout does, and neither one sees the other's notes.
            ("scout_with_general", "signals-scout-web-analytics", "true", {"for the fleet", "for web analytics"}),
            ("scout_own_notes_only", "signals-scout-web-analytics", "false", {"for web analytics"}),
            ("pipeline_with_general", PIPELINE_AUDIENCE, "true", {"for the fleet", "for research"}),
            ("pipeline_own_notes_only", PIPELINE_AUDIENCE, "false", {"for research"}),
        ]
    )
    def test_list_scopes_to_target_plus_general(
        self, _name: str, target: str, include_general: str, expected: set[str]
    ) -> None:
        SignalScoutNote.objects.create(team=self.team, skill_name="", content="for the fleet")
        SignalScoutNote.objects.create(
            team=self.team, skill_name="signals-scout-web-analytics", content="for web analytics"
        )
        SignalScoutNote.objects.create(team=self.team, skill_name="signals-scout-logs", content="for logs")
        SignalScoutNote.objects.create(team=self.team, skill_name=PIPELINE_AUDIENCE, content="for research")
        response = self.client.get(self._list_url(), data={"skill_name": target, "include_general": include_general})
        assert response.status_code == status.HTTP_200_OK
        assert {row["content"] for row in response.json()} == expected

    def test_list_content_max_chars_truncates_preview(self) -> None:
        SignalScoutNote.objects.create(team=self.team, content="abcdefghij")
        response = self.client.get(f"{self._list_url()}?content_max_chars=4")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["content"] == "abcd"

    def test_list_text_filter_finds_an_old_note_past_the_cap(self) -> None:
        # The filter has to run before the cap and ignore case, or a run searching for one entity
        # still gets only the newest notes back.
        SignalScoutNote.objects.create(team=self.team, content="the /checkout spike is expected")
        SignalScoutNote.objects.create(team=self.team, content="watch the EU signup funnel")
        SignalScoutNote.objects.create(team=self.team, content="billing reports go to the billing folks")
        response = self.client.get(self._list_url(), data={"text": "CHECKOUT", "limit": "1"})
        assert response.status_code == status.HTTP_200_OK
        assert [row["content"] for row in response.json()] == ["the /checkout spike is expected"]

    def test_list_filters_notes_by_expiry(self) -> None:
        SignalScoutNote.objects.create(
            team=self.team, content="stale steering", expires_at=timezone.now() - timedelta(days=1)
        )
        SignalScoutNote.objects.create(team=self.team, content="live steering")
        SignalScoutNote.objects.create(
            team=self.team, content="time-boxed steering", expires_at=timezone.now() + timedelta(days=1)
        )
        default = self.client.get(self._list_url())
        assert {row["content"] for row in default.json()} == {"live steering", "time-boxed steering"}
        with_expired = self.client.get(f"{self._list_url()}?include_expired=true")
        assert {row["content"] for row in with_expired.json()} == {
            "live steering",
            "stale steering",
            "time-boxed steering",
        }
        standing = self.client.get(f"{self._list_url()}?only_without_expiry=true")
        assert {row["content"] for row in standing.json()} == {"live steering"}

    @parameterized.expand(
        [
            # A typo'd target would silently steer no one (list matches exactly), so it's rejected —
            # both a non-scout name and a scout name with no matching skill on the project.
            ("bad_target", {"content": "note", "skill_name": "web-analytics"}),
            ("unknown_scout", {"content": "note", "skill_name": "signals-scout-web-anlytics"}),
            # Same reasoning for the pipeline family: it is an allowlist, not a free-form prefix,
            # so a stage that reads no notes cannot be addressed.
            ("unknown_pipeline_audience", {"content": "note", "skill_name": "pipeline:implementation"}),
            ("blank_content", {"content": "   ", "skill_name": ""}),
        ]
    )
    def test_create_rejects_invalid_notes(self, _name: str, body: dict) -> None:
        response = self.client.post(self._list_url(), data=body, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalScoutNote.objects.filter(team=self.team).exists()

    def test_create_rejects_a_note_for_a_skill_that_is_not_a_scout(self) -> None:
        # The name now says nothing about whether a skill runs, so the config row is what makes
        # it addressable. A note left for an ordinary skill would sit unread.
        LLMSkill.objects.create(team=self.team, name="my-ordinary-skill", description="s", body="b")

        response = self.client.post(
            self._list_url(), data={"content": "note", "skill_name": "my-ordinary-skill"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalScoutNote.objects.filter(team=self.team).exists()

    def test_create_accepts_a_note_for_a_scout_without_the_prefix(self) -> None:
        self._make_scout_skill("my-churn-watch")

        response = self.client.post(
            self._list_url(), data={"content": "watch weekend churn", "skill_name": "my-churn-watch"}, format="json"
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert SignalScoutNote.objects.get(team=self.team).skill_name == "my-churn-watch"

    @parameterized.expand(
        [
            # A note born expired would never be seen by anyone, so the expiry goes and the note
            # stays. Same stance for a value no clock can read.
            ("past", "2020-01-01T00:00:00Z"),
            ("malformed", "next Friday"),
        ]
    )
    def test_create_drops_invalid_expiry_without_losing_the_note(self, _name: str, expires_at: str) -> None:
        response = self.client.post(
            self._list_url(),
            data={"content": "watch checkout", "expires_at": expires_at},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        note = SignalScoutNote.objects.get(team=self.team)
        assert note.expires_at is None
        assert note.content == "watch checkout"

    def test_create_with_report_id_names_the_report_and_logs_it_on_the_report(self) -> None:
        self._make_scout_skill()
        report = SignalReport.objects.create(team=self.team, title="Checkout 500s", status=SignalReport.Status.READY)

        with (
            patch(
                "products.signals.backend.report_note_mentions.send_report_note_mention_notifications.delay"
            ) as mention_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                self._list_url(),
                data={
                    "content": "focus on the new checkout flow @member:5",
                    "skill_name": "signals-scout-web-analytics",
                    "report_id": str(report.id),
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert [call.kwargs["user_ids"] for call in mention_delay.call_args_list] == [[5]]
        note = response.json()
        assert str(report.id) in note["content"]
        assert "Checkout 500s" not in note["content"]
        # The content quotes a report id, so the row has to ride the derived-origin read gate.
        assert note["origin"] == SignalScoutNote.Origin.REPORT_NOTE
        listed = self.client.get(self._list_url(), data={"text": str(report.id)})
        assert [row["id"] for row in listed.json()] == [note["id"]]
        artefact = SignalReportArtefact.objects.get(
            report=report, type=SignalReportArtefact.ArtefactType.SCOUT_NOTE_LEFT
        )
        assert json.loads(artefact.content) == {
            "note": "focus on the new checkout flow @member:5",
            "skill_name": "signals-scout-web-analytics",
            "scout_note_id": note["id"],
        }
        assert artefact.created_by_id == self.user.id

    @parameterized.expand(
        [
            ("unknown_report", "unknown", ["*"], status.HTTP_400_BAD_REQUEST),
            ("other_teams_report", "other_team", ["*"], status.HTTP_400_BAD_REQUEST),
            ("deleted_report", "deleted", ["*"], status.HTTP_400_BAD_REQUEST),
            (
                "caller_without_report_read",
                "own",
                ["signal_scout:write", "llm_skill:write"],
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "caller_without_report_write",
                "own",
                ["signal_scout:write", "llm_skill:write", "task:read"],
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "caller_with_inbox_write_only",
                "own",
                ["signal_scout:write", "llm_skill:write", "inbox:write"],
                status.HTTP_403_FORBIDDEN,
            ),
        ]
    )
    def test_create_with_report_id_writes_nothing_when_refused(
        self, _name: str, report_kind: str, scopes: list[str], expected_status: int
    ) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        other = Team.objects.create(organization=self.organization, name="Other")
        report_id = {
            "unknown": lambda: str(uuid4()),
            "other_team": lambda: str(SignalReport.objects.create(team=other, status=SignalReport.Status.READY).id),
            "deleted": lambda: str(SignalReport.objects.create(team=self.team, status=SignalReport.Status.DELETED).id),
            "own": lambda: str(SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY).id),
        }[report_kind]()
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw), scopes=scopes)
        self.client.logout()

        response = self.client.post(
            self._list_url(),
            data={"content": "focus on the new checkout flow", "report_id": report_id},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {raw}",
        )

        assert response.status_code == expected_status, response.content
        assert not SignalScoutNote.objects.filter(team=self.team).exists()
        assert not SignalReportArtefact.objects.filter(type=SignalReportArtefact.ArtefactType.SCOUT_NOTE_LEFT).exists()

    def test_create_with_report_id_rejects_content_too_long_to_carry_the_reference(self) -> None:
        from products.signals.backend.report_scout_notes import MAX_REPORT_NOTE_TEXT_LENGTH

        report = SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)

        response = self.client.post(
            self._list_url(),
            data={"content": "x" * (MAX_REPORT_NOTE_TEXT_LENGTH + 1), "report_id": str(report.id)},
            format="json",
        )

        # The request serializer owns the shorter cap, so the caller gets a field error instead of
        # the note layer's cap firing on prose the schema advertised as acceptable.
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert not SignalScoutNote.objects.filter(team=self.team).exists()

    def test_notes_do_not_leak_across_teams(self) -> None:
        # Cross-team rows go through `all_teams`: the fail-closed `objects` manager is pinned
        # to `self.team` inside the test, so an `objects.filter(team=other)` is always empty.
        other = Team.objects.create(organization=self.organization, name="Other")
        theirs = SignalScoutNote.all_teams.create(team=other, content="theirs")
        SignalScoutNote.objects.create(team=self.team, content="ours")

        listed = self.client.get(self._list_url())
        assert {row["content"] for row in listed.json()} == {"ours"}

        # Deleting another team's note through this team's URL must 404 and leave the row.
        response = self.client.delete(self._detail_url(str(theirs.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert SignalScoutNote.all_teams.filter(team=other, id=theirs.id).exists()

    def test_delete_removes_note(self) -> None:
        note = SignalScoutNote.objects.create(team=self.team, content="acted on")
        response = self.client.delete(self._detail_url(str(note.id)))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not SignalScoutNote.objects.filter(team=self.team).exists()

    def test_delete_unknown_note_returns_404(self) -> None:
        response = self.client.delete(self._detail_url("00000000-0000-0000-0000-000000000000"))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_environment_url_reads_canonical_parent_notes(self) -> None:
        # Notes canonicalize to the parent team, so a child-environment URL must read the
        # parent's rows (a member of the project is authorized against the parent too).
        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        SignalScoutNote.objects.create(team=self.team, content="parent note")

        response = self.client.get(f"/api/projects/{env.id}/signals/scout/notes/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert {row["content"] for row in response.json()} == {"parent note"}

    def test_child_scoped_api_key_cannot_reach_parent_notes(self) -> None:
        # A key scoped only to the child environment passes the default scope check (URL team ==
        # child) but the rows belong to the parent — ScoutCanonicalTeamAccessPermission must 403.
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        SignalScoutNote.objects.create(team=self.team, content="parent note")
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="child-scoped",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=["signal_scout:read"],
            scoped_teams=[env.id],
        )
        self.client.logout()

        response = self.client.get(f"/api/projects/{env.id}/signals/scout/notes/", HTTP_AUTHORIZATION=f"Bearer {raw}")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content

    def test_writes_require_skill_editor_rbac(self) -> None:
        # A member an admin restricted from skill editing must not steer scouts through
        # notes instead — writes consult the same `llm_skill` RBAC gate as skill edits.
        # Deny only the `llm_skill` resource: a blanket False would also fail unrelated
        # resource checks in the request cycle and 403 the read path for the wrong reason.

        from products.access_control.backend.facade.user_access_control import UserAccessControl

        note = SignalScoutNote.objects.create(team=self.team, content="pre-existing")
        real_check = UserAccessControl.check_access_level_for_resource

        def deny_llm_skill(
            self_: UserAccessControl, resource: APIScopeObject, required_level: AccessControlLevel
        ) -> bool:
            if resource == "llm_skill":
                return False
            return real_check(self_, resource, required_level)

        with patch.object(UserAccessControl, "check_access_level_for_resource", autospec=True) as mock_check:
            mock_check.side_effect = deny_llm_skill
            create = self.client.post(self._list_url(), data={"content": "steer"}, format="json")
            assert create.status_code == status.HTTP_403_FORBIDDEN
            delete = self.client.delete(self._detail_url(str(note.id)))
            assert delete.status_code == status.HTTP_403_FORBIDDEN
            # Reads stay open — restriction is on steering, not observing.
            listed = self.client.get(self._list_url())
            assert listed.status_code == status.HTTP_200_OK
        assert SignalScoutNote.objects.filter(team=self.team).count() == 1

    @parameterized.expand(
        [
            # `signal_scout:write` alone must not reach the write surface — note content feeds a
            # privileged agent verbatim, so keys also need the skill-authoring `llm_skill:write`.
            ("scout_scope_only", ["signal_scout:write"], status.HTTP_403_FORBIDDEN),
            ("both_scopes", ["signal_scout:write", "llm_skill:write"], status.HTTP_201_CREATED),
        ]
    )
    def test_create_scope_requirements_for_api_keys(self, _name: str, scopes: list[str], expected: int) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw), scopes=scopes)
        self.client.logout()
        response = self.client.post(
            self._list_url(),
            data={"content": "steer"},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {raw}",
        )
        assert response.status_code == expected, response.content

    @parameterized.expand(
        [
            # Every report-derived note quotes a report's id, title, and reviewer/reader text, all of
            # which the report API gates on `inbox:read`. A scout-only token must not read around that,
            # so all derived origins are withheld together — a new one must not reopen the gap.
            ("without_report_read", ["signal_scout:read"], {"steering"}, set()),
            (
                "with_report_read",
                ["signal_scout:read", "inbox:read"],
                {"steering", "derived from a dismissal", "derived from feedback"},
                set(),
            ),
            (
                "with_legacy_task_read",
                ["signal_scout:read", "task:read"],
                {"steering", "derived from a dismissal", "derived from feedback"},
                {"inbox:read"},
            ),
        ]
    )
    def test_list_withholds_derived_notes_from_callers_without_report_read(
        self, _name: str, scopes: list[str], expected: set[str], fallback_scopes: set[str]
    ) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        SignalScoutNote.objects.create(team=self.team, content="steering")
        SignalScoutNote.objects.create(
            team=self.team,
            content="derived from a dismissal",
            origin=SignalScoutNote.Origin.REPORT_DISMISSAL,
        )
        SignalScoutNote.objects.create(
            team=self.team,
            content="derived from feedback",
            origin=SignalScoutNote.Origin.REPORT_FEEDBACK,
        )
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw), scopes=scopes)
        self.client.logout()

        cache.clear()
        with patch("posthog.permissions.posthoganalytics.capture") as capture:
            response = self.client.get(self._list_url(), HTTP_AUTHORIZATION=f"Bearer {raw}")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert {row["content"] for row in response.json()} == expected
        assert {
            call.kwargs["properties"]["required_scope"]
            for call in capture.call_args_list
            if call.kwargs["event"] == "api scope fallback used"
        } == fallback_scopes


class TestAgentHarnessProjectProfileAPI(APIBaseTest):
    """The project profile is the scout's orientation surface — read once at run start.

    The build path (per-section table scans + a ClickHouse aggregation, plus a row write)
    is gated to the internal scout token: a session GET bypasses CSRF, so letting it build
    on cache miss would make the rebuild CSRF-triggerable. These tests cover the read-only
    contract for untrusted callers (cached-or-404, never a build) and the scout's lazy build.
    """

    def _list_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/project_profile/current/"

    # A client that truncates a long tool result keeps the prefix, so the emit gate has to sit
    # inside a small leading slice of the response however large the inventory grows.
    GATE_PREFIX_CHARS = 2000

    def _seed_profile(self, *, team: Team | None = None) -> str:
        """Persist a real, schema-valid profile via the build path so a later read hits the
        cache, and return its profile_id. Building here is fine — the behavior under test is
        that the *read* doesn't build, not that nothing ever builds.
        """
        return compute_project_profile(team=team or self.team).profile_id

    def _pad_stored_inventory(self, *, entries: int) -> None:
        """Inflate the cached profile with schema-valid `recent_dashboards` rows.

        Creating hundreds of real dashboards would buy a slow test for a property of the
        response shape; padding the stored payload produces the same oversized inventory.
        """
        row = SignalProjectProfile.objects.filter(team=self.team).order_by("-computed_at").first()
        assert row is not None
        row.payload["inventory"]["recent_dashboards"] = [
            {
                "id": index,
                "name": f"Dashboard {index} " + "long enough to add up " * 8,
                "last_accessed_at": "2026-01-01T00:00:00+00:00",
                "last_refresh": None,
                "created_at": "2026-01-01T00:00:00+00:00",
            }
            for index in range(entries)
        ]
        row.save(update_fields=["payload"])

    # --- untrusted (session) callers: read-only, never build ---

    @patch("products.signals.backend.tasks.build_signal_project_profile.delay")
    def test_session_read_returns_404_and_queues_one_build_when_no_profile_exists(self, mock_delay: MagicMock) -> None:
        # A session GET bypasses CSRF, so it must not trigger an inline build. With no
        # cached row the read-only caller gets a 404 and a deduped background build.
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 0
        first = self.client.get(self._list_url())
        second = self.client.get(self._list_url())
        assert first.status_code == second.status_code == status.HTTP_404_NOT_FOUND
        assert "retry" in first.json()["detail"]
        mock_delay.assert_called_once_with(self.team.id)
        # No row written as a side effect of the GET.
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 0

    @parameterized.expand([("fresh", timedelta(minutes=30), False), ("a_day_old", -timedelta(days=1), True)])
    @patch("products.signals.backend.tasks.build_signal_project_profile.delay")
    def test_session_read_returns_stored_profile(
        self, _name: str, expires_in: timedelta, stale: bool, mock_delay: MagicMock
    ) -> None:
        seeded_id = self._seed_profile()
        SignalProjectProfile.objects.filter(id=seeded_id).update(expires_at=timezone.now() + expires_in)
        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["profile_id"] == seeded_id
        assert body["stale"] is stale
        assert {"summary", "profile_id", "computed_at", "expires_at", "source_version"} <= set(body.keys())
        assert "inventory" in body["payload"]
        # Read-only: no new row written, no build queued.
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 1
        mock_delay.assert_not_called()

    def test_session_read_ignores_force_refresh(self) -> None:
        # `force_refresh` is honored only for the internal scout token. A session caller
        # passing it still gets the cached row — no rebuild, no second row.
        seeded_id = self._seed_profile()
        response = self.client.get(self._list_url(), {"force_refresh": "true"})
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["profile_id"] == seeded_id
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 1

    def test_session_read_does_not_leak_other_teams_profile(self) -> None:
        # Another team in the same org has a profile; ours does not. A session GET must
        # neither build ours nor surface theirs — it 404s.
        other = Team.objects.create(organization=self.organization, name="Other")
        self._seed_profile(team=other)
        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_404_NOT_FOUND

    # --- internal scout token: lazy-builds on miss ---

    def test_scout_read_lazy_computes_a_profile_when_none_exists(self) -> None:
        _authenticate_as_scout(self)
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 0
        response = self.client.get(self._list_url())
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        # Response shape carries the cache metadata + the inventory payload.
        assert {"profile_id", "computed_at", "expires_at", "source_version"} <= set(body.keys())
        assert "inventory" in body["payload"]
        # And a row was persisted as a side effect of the scout's build.
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 1

    def test_scout_read_returns_cached_profile_on_repeat_call(self) -> None:
        _authenticate_as_scout(self)
        first = self.client.get(self._list_url()).json()
        second = self.client.get(self._list_url()).json()
        assert first["profile_id"] == second["profile_id"]
        # No second row written.
        assert SignalProjectProfile.objects.filter(team=self.team).count() == 1

    @parameterized.expand([(False,), (True,)])
    def test_scout_read_reports_its_own_dry_run_block_though_the_team_can_emit(self, summary_only: bool) -> None:
        run = _make_run(self.team)
        assert run.scout_config is not None
        SignalScoutConfig.objects.filter(pk=run.scout_config.pk).update(emit=False)
        self._seed_profile()
        # The sandbox token is bound to the task that dispatched the run, which is how the endpoint
        # knows which scout is asking — the scout passes nothing.
        _authenticate_as_scout(self, sandbox_task_id=run.task_run.task_id)

        response = self.client.get(self._list_url(), {"summary_only": str(summary_only).lower()})
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        eligibility = body["summary"]["emit_eligibility"]
        if summary_only:
            assert "payload" not in body
        else:
            assert body["payload"]["inventory"]["emit_eligibility"] == eligibility

        assert eligibility["can_emit"] is False
        assert eligibility["scout_emit_enabled"] is False
        assert eligibility["blocking_reason"] == "scout_emit_disabled"
        assert eligibility["remediation"]
        # The team-wide gates are untouched, so the block really is this scout's own posture.
        assert eligibility["ai_processing_approved"] is True
        assert eligibility["source_enabled"] is True
        stored = SignalProjectProfile.objects.get(team=self.team).payload["inventory"]["emit_eligibility"]
        assert stored["can_emit"] is True
        assert stored["scout_emit_enabled"] is None

    def test_read_outside_a_run_keeps_the_team_wide_eligibility(self) -> None:
        # No scout to answer for, so there is no per-scout toggle to report and the stored floor stands.
        self._seed_profile()
        eligibility = self.client.get(self._list_url()).json()["payload"]["inventory"]["emit_eligibility"]
        assert eligibility["scout_emit_enabled"] is None
        assert eligibility["can_emit"] is True

    def test_scout_read_inventory_payload_carries_expected_keys(self) -> None:
        _authenticate_as_scout(self)
        response = self.client.get(self._list_url())
        inventory = response.json()["payload"]["inventory"]
        assert set(inventory.keys()) == {
            "project_context",
            "products_in_use",
            "product_intents",
            "integrations",
            "external_data_sources",
            "signal_source_configs",
            "emit_eligibility",
            "scout_fleet",
            "existing_inbox_reports",
            "recent_activity",
            "recent_dashboards",
            "recent_surveys",
            "recent_feature_flags",
            "recent_experiments",
            "recent_alerts",
            "recent_hog_functions",
            "recent_hog_flows",
            "recent_notebooks",
            "recent_cohorts",
            "recent_actions",
            "recent_reviewer_corrections",
            "top_events",
        }

    def test_emit_gate_stays_in_the_response_prefix_for_a_large_profile(self) -> None:
        # The gate is the scout's first read and a long response can reach it truncated, so it
        # must arrive ahead of the inventory rather than buried behind it.
        _authenticate_as_scout(self)
        self._seed_profile()
        self._pad_stored_inventory(entries=500)

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        rendered = response.content.decode()
        assert len(rendered) > 20 * self.GATE_PREFIX_CHARS, "padding did not produce an oversized profile"
        body = response.json()
        # The envelope repeats the inventory rather than carrying a second, drifting copy.
        assert body["summary"]["emit_eligibility"] == body["payload"]["inventory"]["emit_eligibility"]
        assert body["summary"]["existing_inbox_reports"] == body["payload"]["inventory"]["existing_inbox_reports"]
        prefix = rendered[: self.GATE_PREFIX_CHARS]
        assert f'"can_emit":{json.dumps(body["summary"]["emit_eligibility"]["can_emit"])}' in prefix
        assert '"remediation"' in prefix
        assert '"existing_inbox_reports"' in prefix

    def test_summary_only_drops_the_payload_and_keeps_the_gate(self) -> None:
        _authenticate_as_scout(self)
        self._seed_profile()

        response = self.client.get(self._list_url(), {"summary_only": "true"})

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert "payload" not in body
        assert set(body["summary"]["emit_eligibility"]) == {
            "ai_processing_approved",
            "source_enabled",
            "scout_emit_enabled",
            "can_emit",
            "blocking_reason",
            "remediation",
        }
        assert set(body["summary"]["existing_inbox_reports"]) == {"total", "by_status"}


class TestRunCronScheduleValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("plain_daily", "30 9 * * *", True),
            ("twice_daily", "0 9,17 * * *", True),
            ("weekdays_only", "0 9 * * 1-5", True),
            ("padded_input_is_normalized", "  30 9 * * *  ", True),
            ("not_a_cron", "not a cron", False),
            ("minute_out_of_range", "60 9 * * *", False),
            ("alias_form_rejected", "@daily", False),
            ("six_field_form_rejected", "0 30 9 * * *", False),
            ("sub_30_minute_gap_rejected", "*/15 * * * *", False),
            ("uneven_gap_below_floor_rejected", "0,20 9 * * *", False),
        ]
    )
    def test_run_cron_schedule_validation(self, _name: str, expression: str, valid: bool) -> None:
        serializer = SignalScoutConfigUpdateSerializer(data={"run_cron_schedule": expression}, partial=True)

        assert serializer.is_valid() is valid
        if valid:
            assert serializer.validated_data["run_cron_schedule"] == expression.strip()
        else:
            assert "run_cron_schedule" in serializer.errors

    def test_null_clears_without_validation(self) -> None:
        serializer = SignalScoutConfigUpdateSerializer(data={"run_cron_schedule": None}, partial=True)

        assert serializer.is_valid()
        assert serializer.validated_data["run_cron_schedule"] is None


_PRECHECK_QUERY = "SELECT 1 FROM events WHERE timestamp > {since} AND timestamp <= {now}"


class TestPrecheckQueryValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("placeholders", _PRECHECK_QUERY, True, _PRECHECK_QUERY),
            ("padded", "  SELECT 1  ", True, "SELECT 1"),
            ("blank_turns_it_off", "   ", True, None),
            ("syntax_error", "SELEC 1", False, None),
            ("unknown_placeholder", "SELECT 1 WHERE {nope}", False, None),
            ("not_a_select", "DELETE FROM events", False, None),
        ]
    )
    def test_precheck_query_validation(self, _name: str, query: str, valid: bool, expected: str | None) -> None:
        serializer = SignalScoutConfigUpdateSerializer(data={"precheck_query": query}, partial=True)

        assert serializer.is_valid() is valid
        if valid:
            assert serializer.validated_data["precheck_query"] == expected
        else:
            assert "precheck_query" in serializer.errors


class TestScoutHarnessConfigAPI(APIBaseTest):
    @parameterized.expand([(False,), (True,)])
    def test_first_report_config_is_available_but_cannot_be_rerun(self, is_staff: bool) -> None:
        self.user.is_staff = is_staff
        self.user.save()
        self._make_skill("signals-scout-first-report")
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-first-report", enabled=False
        )
        response = self.client.get(self._list_url())
        assert response.status_code == 200
        assert [row["skill_name"] for row in response.json()] == [config.skill_name]
        assert self.client.post(f"{self._detail_url(str(config.id))}run/").status_code == 400

    def _list_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/configs/"

    def _detail_url(self, config_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/configs/{config_id}/"

    def _make_skill(self, name: str, team: Team | None = None) -> LLMSkill:
        return LLMSkill.objects.create(
            team=team or self.team,
            name=name,
            description="test scout",
            body="# test scout",
        )

    @time_machine.travel("2026-09-01T12:00:00Z", tick=False)
    def test_display_name_update_preserves_identity_and_running_history(self) -> None:
        skill = self._make_skill("signals-scout-daily-digest")
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name=skill.name,
            source_product="replay_vision",
            source_id=str(uuid4()),
            output_destinations={"webhook": {"hog_function_id": "test-webhook"}},
        )
        run = _make_run(self.team, scout_config=config, skill_name=skill.name)
        note = SignalScoutNote.objects.create(team=self.team, skill_name=skill.name, content="Check checkout errors.")
        memory = SignalScratchpad.objects.create(
            team=self.team, key=f"{FOLLOWUP_KEY_PREFIX}{skill.name}:test", content="Keep this memory."
        )
        original_config = next(
            item for item in self.client.get(self._list_url()).json() if item["id"] == str(config.id)
        )
        assert original_config["display_name"] == ""
        assert original_config["updated_at"] == "2026-09-01T12:00:00Z"

        with time_machine.travel("2026-09-01T13:00:00Z", tick=False):
            response = self.client.patch(
                self._detail_url(str(config.id)), data={"display_name": "  Checkout / daily digest  "}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            **original_config,
            "display_name": "Checkout / daily digest",
            "updated_at": "2026-09-01T13:00:00Z",
        }
        saved_config = next(item for item in self.client.get(self._list_url()).json() if item["id"] == str(config.id))
        assert saved_config == response.json()
        config.refresh_from_db()
        skill.refresh_from_db()
        run.refresh_from_db()
        note.refresh_from_db()
        memory.refresh_from_db()
        assert config.skill_name == skill.name == run.skill_name == note.skill_name == "signals-scout-daily-digest"
        assert memory.key == f"{FOLLOWUP_KEY_PREFIX}{skill.name}:test"
        assert memory.content == "Keep this memory."

    @parameterized.expand([("", 200), ("Shared name", 200), ("a" * 201, 400), (None, 400)])
    def test_display_name_validation(self, display_name: str | None, expected_status: int) -> None:
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-foo", display_name="Original"
        )
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-bar", display_name="Shared name")

        response = self.client.patch(
            self._detail_url(str(config.id)), data={"display_name": display_name}, format="json"
        )

        assert response.status_code == expected_status
        config.refresh_from_db()
        assert config.display_name == (display_name if expected_status == 200 else "Original")

    def test_list_returns_team_configs_ordered_by_skill(self) -> None:
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-beta")
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-alpha")

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert [c["skill_name"] for c in body] == ["signals-scout-alpha", "signals-scout-beta"]
        assert body[0]["enabled"] is True
        assert body[0]["emit"] is True
        assert body[0]["run_interval_minutes"] == 1440

    def test_list_orders_by_the_name_each_scout_displays_under(self) -> None:
        # A renamed scout has to sort where the reader sees it, not where its slug puts it —
        # ordering by the identifier files "Alpha" under S for `signals-scout-zeta`.
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-zeta", display_name="Alpha watch")
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-beta")

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert [c["skill_name"] for c in response.json()] == ["signals-scout-zeta", "signals-scout-beta"]

    @parameterized.expand(
        [
            ("by display name", "checkout", ["signals-scout-zeta"]),
            ("by skill name", "beta", ["signals-scout-beta"]),
            ("case-insensitively", "CHECKOUT", ["signals-scout-zeta"]),
            ("matching neither", "nothing here", []),
        ]
    )
    def test_list_search_matches_either_name(self, _name: str, search: str, expected: list[str]) -> None:
        # The two audiences know a scout by different names: a person types the label, a stored
        # client types the identifier. Matching only one leaves the other unable to find it.
        SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-zeta", display_name="Checkout failures"
        )
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-beta")

        response = self.client.get(self._list_url(), data={"search": search})

        assert response.status_code == status.HTTP_200_OK
        assert [c["skill_name"] for c in response.json()] == expected

    @parameterized.expand([("own", 200), ("other_team", 404), ("withheld", 404)])
    def test_retrieve_returns_the_list_row(self, case: str, expected_status: int) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        config = SignalScoutConfig.objects.create(
            team=other if case == "other_team" else self.team,
            skill_name="signals-scout-error-tracking" if case == "withheld" else "signals-scout-alpha",
            run_interval_minutes=720,
        )
        with patch(
            "products.signals.backend.scout_harness.team_limits.posthoganalytics.get_feature_flag_payload",
            return_value={"default_team_config": {"withheld_skills": ["signals-scout-error-tracking"]}},
        ):
            response = self.client.get(self._detail_url(str(config.id)))
            listed = self.client.get(self._list_url()).json()
        assert response.status_code == expected_status
        if expected_status == 200:
            assert [response.json()] == listed

    def test_list_excludes_withheld_config(self) -> None:
        # A held-back scout that still has a row (previously seeded, then withheld) is not surfaced
        # in the config list — the read surface stays consistent with the seeding + dispatch gates.
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-alpha")
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-error-tracking")
        payload_path = "products.signals.backend.scout_harness.team_limits.posthoganalytics.get_feature_flag_payload"
        with patch(
            payload_path,
            return_value={"default_team_config": {"withheld_skills": ["signals-scout-error-tracking"]}},
        ):
            response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert [c["skill_name"] for c in response.json()] == ["signals-scout-alpha"]

    @parameterized.expand(
        [
            ("skill_present", "Watches error tracking for new and spiking issues."),
            ("skill_absent", None),
        ]
    )
    def test_list_surfaces_skill_description(self, _name: str, skill_description: str | None) -> None:
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-errors")
        if skill_description is not None:
            LLMSkill.objects.create(
                team=self.team, name="signals-scout-errors", description=skill_description, body="..."
            )

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        # Absent skill (or no description) falls back to "".
        assert response.json()[0]["description"] == (skill_description or "")

    def test_list_description_ignores_non_latest_and_other_team_skills(self) -> None:
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-errors")
        LLMSkill.objects.create(
            team=self.team,
            name="signals-scout-errors",
            description="stale",
            body="...",
            version=1,
            is_latest=False,
        )
        LLMSkill.objects.create(
            team=self.team,
            name="signals-scout-errors",
            description="current",
            body="...",
            version=2,
            is_latest=True,
        )
        other_team = Team.objects.create(organization=self.organization, name="other")
        LLMSkill.objects.create(team=other_team, name="signals-scout-errors", description="other team", body="...")

        response = self.client.get(self._list_url())

        assert response.json()[0]["description"] == "current"

    def test_partial_update_surfaces_skill_description(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo", enabled=False)
        LLMSkill.objects.create(team=self.team, name="signals-scout-foo", description="Foo scout.", body="...")

        response = self.client.patch(self._detail_url(str(config.id)), data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["description"] == "Foo scout."
        # The partial_update path resolves skill_info independently of list — assert origin too.
        assert response.json()["scout_origin"] == "custom"

    @parameterized.expand(
        [
            # (label, skill_name, metadata, expected). `signals-scout-general` is a real on-disk
            # canonical scout; `signals-scout-my-fork` is a name the harness never ships.
            (
                "harness_seeded_canonical_name",
                "signals-scout-general",
                {"seeded_by": HARNESS_SEEDED_BY, "source": "products/signals/skills"},
                "canonical",
            ),
            ("hand_authored_no_metadata", "signals-scout-general", {}, "custom"),
            ("hand_authored_other_seed", "signals-scout-general", {"seeded_by": "some_other_thing"}, "custom"),
            # A fork via duplicate_skill() inherits the source row's seeded_by tag, but a fork can
            # never take a canonical name — so the name guard reclassifies it as custom.
            ("seeded_tag_but_non_canonical_name", "signals-scout-my-fork", {"seeded_by": HARNESS_SEEDED_BY}, "custom"),
        ]
    )
    def test_list_classifies_origin_from_skill_metadata(
        self, _name: str, skill_name: str, metadata: dict, expected_origin: str
    ) -> None:
        SignalScoutConfig.objects.create(team=self.team, skill_name=skill_name)
        LLMSkill.objects.create(team=self.team, name=skill_name, description="d", body="...", metadata=metadata)

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["scout_origin"] == expected_origin

    @parameterized.expand(
        [
            # Every name is a real on-disk canonical scout, of both roles.
            (
                "operational_canonical",
                "signals-scout-dreaming",
                {"seeded_by": HARNESS_SEEDED_BY},
                False,
                "operational",
                "included",
            ),
            # The role reads seed metadata only, but run billing checks the content: an edited copy is charged.
            (
                "operational_edited",
                "signals-scout-dreaming",
                {"seeded_by": HARNESS_SEEDED_BY},
                True,
                "operational",
                "billed",
            ),
            (
                "specialist_canonical",
                "signals-scout-general",
                {"seeded_by": HARNESS_SEEDED_BY},
                False,
                "specialist",
                "billed",
            ),
            ("hand_authored_lookalike", "signals-scout-inbox-validation", {}, False, "specialist", "billed"),
        ]
    )
    def test_list_classifies_role_and_run_billing_from_the_canonical_fleet(
        self,
        _name: str,
        skill_name: str,
        metadata: dict,
        edited: bool,
        expected_role: str,
        expected_run_billing: str,
    ) -> None:
        SignalScoutConfig.objects.create(team=self.team, skill_name=skill_name)
        skill = LLMSkill.objects.create(team=self.team, name=skill_name, description="d", body="...", metadata=metadata)
        skill.metadata["canonical_hash"] = _compute_row_hash(skill, [])
        if edited:
            skill.body = "team-edited body"
        skill.save(update_fields=["metadata", "body"])

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        row = response.json()[0]
        assert row["scout_role"] == expected_role
        assert row["run_billing"] == expected_run_billing

    @parameterized.expand(["list", "partial_update", "sync"])
    def test_config_responses_carry_the_skills_owners(self, action: str) -> None:
        # Every response path builds the serializer's context by hand, and one that forgets the
        # owners map reports the whole fleet as unowned instead of failing.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-checkout", enabled=False)
        self._make_skill("signals-scout-checkout")
        owner = User.objects.create_and_join(self.organization, "owner@example.com", None, first_name="Ada")
        LLMSkillOwner.objects.for_team(self.team.id).create(
            team=self.team, skill_name="signals-scout-checkout", user=owner
        )

        if action == "list":
            response = self.client.get(self._list_url())
        elif action == "sync":
            response = self.client.post(self._sync_url())
        else:
            response = self.client.patch(self._detail_url(str(config.id)), data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        rows = body if isinstance(body, list) else [body]
        serialized = next(row for row in rows if row["skill_name"] == "signals-scout-checkout")
        assert [o["email"] for o in serialized["owners"]] == ["owner@example.com"]

    def test_list_reports_no_owners_when_an_owner_lost_project_access(self) -> None:
        # An owner row outlives the member losing access, and the scout page turns owners into
        # "who to talk to" — pointing at someone who can't even open the project is worse than
        # saying nobody owns it.
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-checkout")
        self._make_skill("signals-scout-checkout")
        outsider = User.objects.create_user("outsider@example.com", None, first_name="Bo")
        LLMSkillOwner.objects.for_team(self.team.id).create(
            team=self.team, skill_name="signals-scout-checkout", user=outsider
        )

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["owners"] == []

    def test_list_hides_owners_from_a_scout_sandbox_token(self) -> None:
        # The sandbox token carries `signal_scout:read`, so this is the one config path a scout run
        # can reach. Owners are member PII that the skill API withholds from a sandbox caller unless
        # the skill opted into the report channel, and a config list that ignored that would
        # hand every custom scout's owners to any run.
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-checkout")
        self._make_skill("signals-scout-checkout")
        owner = User.objects.create_and_join(self.organization, "owner@example.com", None, first_name="Ada")
        LLMSkillOwner.objects.for_team(self.team.id).create(
            team=self.team, skill_name="signals-scout-checkout", user=owner
        )
        _authenticate_as_scout(self)

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["owners"] == []

    def test_list_says_who_turned_a_scout_off(self) -> None:
        # The roster could only say *when* a scout went off, so a reader had to open the activity
        # log to learn who did it, and a system pause looked like somebody's decision.
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-checkout")
        self.client.patch(
            self._detail_url(str(SignalScoutConfig.objects.get(skill_name="signals-scout-checkout").id)),
            data={"enabled": False},
            format="json",
        )

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["status_changed_by"]["email"] == self.user.email

    def test_list_hides_who_turned_a_scout_off_from_a_scout_sandbox_token(self) -> None:
        # Same rule as `owners`: the actor is member PII, and the sandbox token carries
        # `signal_scout:read`, so a run must not read it off the fleet's configs.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-checkout")
        self.client.patch(self._detail_url(str(config.id)), data={"enabled": False}, format="json")
        _authenticate_as_scout(self)

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["status_changed_by"] is None

    def test_list_origin_defaults_to_custom_when_skill_absent(self) -> None:
        # A config with no live skill row isn't a canonical scout.
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-errors")

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["scout_origin"] == "custom"

    def test_partial_update_changes_schedule_emit_and_records_enabled_by(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo", enabled=False)

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"enabled": True, "emit": True, "run_interval_minutes": 60},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.enabled is True
        assert config.emit is True
        assert config.run_interval_minutes == 60
        assert config.enabled_by_id == self.user.id

    def test_partial_update_stores_mcp_gateway_server_ids_as_strings(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        server_id = str(uuid4())

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"mcp_gateway_server_ids": [server_id]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["mcp_gateway_server_ids"] == [server_id]
        config.refresh_from_db()
        # The JSON column must hold canonical strings, or the row save crashes on UUID instances.
        assert config.mcp_gateway_server_ids == [server_id]

    @parameterized.expand(
        [
            (
                "normalized",
                ["PostHog/PostHog", " posthog/posthog-js "],
                status.HTTP_200_OK,
                ["posthog/posthog", "posthog/posthog-js"],
            ),
            ("malformed", ["posthog"], status.HTTP_400_BAD_REQUEST, None),
            ("duplicated", ["posthog/posthog", "PostHog/PostHog"], status.HTTP_400_BAD_REQUEST, None),
            ("unreachable", ["posthog/secret"], status.HTTP_400_BAD_REQUEST, None),
        ]
    )
    def test_partial_update_pins_repositories_the_scout_can_reach(
        self, _name: str, repositories: list[str], expected_status: int, expected_stored: list[str] | None
    ) -> None:
        # A pin the sandbox cannot clone must be refused on save. Discovered mid-run instead, it
        # costs the scout a whole run and trips the failure breaker on a fixable typo.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        integration = Integration.objects.create(team=self.team, kind="github", config={"account": {"type": "org"}})

        with (
            patch(
                "products.tasks.backend.facade.api.readonly_github_integration_id",
                return_value=integration.id,
            ),
            patch(
                "products.tasks.backend.github_repository_access.GitHubIntegration.list_all_cached_repositories",
                return_value=[{"full_name": "PostHog/posthog"}, {"full_name": "posthog/posthog-js"}],
            ),
        ):
            response = self.client.patch(
                self._detail_url(str(config.id)),
                data={"repositories": repositories},
                format="json",
            )

        assert response.status_code == expected_status
        config.refresh_from_db()
        assert config.repositories == (expected_stored or [])

    def test_partial_update_refuses_repositories_without_a_github_connection(self) -> None:
        # Nothing to clone with means the scout would run repo-less no matter what it holds, so the
        # pin is refused rather than silently ignored on every run.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"repositories": ["posthog/posthog"]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        config.refresh_from_db()
        assert config.repositories == []

    def test_partial_update_resending_stored_repositories_skips_the_github_check(self) -> None:
        # The settings form and an MCP update resend the whole config on every save. Re-checking
        # an unchanged pin against GitHub on each of them is a network call for nothing, and it
        # turns a GitHub outage into a save that fails for a scout whose pins did not change.
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-foo", repositories=["posthog/posthog"]
        )

        with patch("products.tasks.backend.facade.api.readonly_github_integration_id") as resolve_integration:
            response = self.client.patch(
                self._detail_url(str(config.id)),
                data={"repositories": ["PostHog/posthog"], "emit": False},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        resolve_integration.assert_not_called()
        config.refresh_from_db()
        assert config.repositories == ["posthog/posthog"]
        assert config.emit is False

    def test_partial_update_checks_repositories_against_the_canonical_team(self) -> None:
        # Scout configs live on the parent team and a run mints from the parent's installation, so
        # a PATCH that arrives on a child-environment URL has to check the pin there too, or a
        # connected project refuses every pin made from one of its environments.
        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        Integration.objects.create(team=self.team, kind="github", config={"account": {"type": "org"}})

        with patch(
            "products.tasks.backend.github_repository_access.GitHubIntegration.list_all_cached_repositories",
            return_value=[{"full_name": "PostHog/posthog"}],
        ):
            response = self.client.patch(
                f"/api/projects/{env.id}/signals/scout/configs/{config.id}/",
                data={"repositories": ["posthog/posthog"]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        config.refresh_from_db()
        assert config.repositories == ["posthog/posthog"]

    def test_partial_update_disable_records_a_user_pause(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")

        response = self.client.patch(self._detail_url(str(config.id)), data={"enabled": False}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["status"] == "paused_by_user"
        config.refresh_from_db()
        assert config.status == SignalScoutConfig.Status.PAUSED_BY_USER
        assert config.status_changed_by_id == self.user.id

    def test_partial_update_enable_resumes_a_system_pause_and_clears_the_reason(self) -> None:
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            enabled=False,
            status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
            pause_reason=SignalScoutConfig.PauseReason.NO_OUTPUT,
        )

        response = self.client.patch(self._detail_url(str(config.id)), data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] == "active"
        assert body["pause_reason"] is None
        config.refresh_from_db()
        assert config.status == SignalScoutConfig.Status.ACTIVE
        assert config.pause_reason is None
        assert config.enabled is True

    def test_partial_update_without_enabled_clears_a_pending_pause(self) -> None:
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            status=SignalScoutConfig.Status.PENDING_PAUSE,
            pause_reason=SignalScoutConfig.PauseReason.NO_OUTPUT,
        )

        response = self.client.patch(self._detail_url(str(config.id)), data={"run_interval_minutes": 60}, format="json")

        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.status == SignalScoutConfig.Status.ACTIVE
        assert config.pause_reason is None

    def test_partial_update_resets_the_failure_streak_but_not_a_breaker_pause(self) -> None:
        # An unrelated edit resets the breaker's evidence, but must not resume the pause —
        # resuming through an edit would sidestep the enabled-scout cap that `enabled=true`
        # and the probe's resume both re-check.
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            enabled=False,
            status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
            pause_reason=SignalScoutConfig.PauseReason.REPEATED_FAILURES,
        )
        SignalScoutConfig.objects.filter(pk=config.pk).update(consecutive_failure_count=5)

        response = self.client.patch(self._detail_url(str(config.id)), data={"run_interval_minutes": 60}, format="json")

        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.consecutive_failure_count == 0
        assert config.status == SignalScoutConfig.Status.PAUSED_BY_SYSTEM
        assert config.pause_reason == SignalScoutConfig.PauseReason.REPEATED_FAILURES

    def test_create_upsert_on_existing_config_resets_the_failure_streak(self) -> None:
        # The POST path re-registers an existing config through `_upsert_scout_config`, which is
        # a human edit like PATCH — the pre-trip streak must reset there too, or an edit through
        # this path leaves the scout one failure from pausing despite the intervening human touch.
        self._make_skill("signals-scout-foo")
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        SignalScoutConfig.objects.filter(pk=config.pk).update(consecutive_failure_count=4)

        response = self.client.post(
            self._list_url(),
            data={"skill_name": "signals-scout-foo", "run_interval_minutes": 120},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.consecutive_failure_count == 0
        assert config.run_interval_minutes == 120

    @parameterized.expand(
        [
            ("no_output", SignalScoutConfig.PauseReason.NO_OUTPUT, {"enabled": True}, False),
            ("ignored", SignalScoutConfig.PauseReason.IGNORED, {"enabled": True}, False),
            ("repeated_failures", SignalScoutConfig.PauseReason.REPEATED_FAILURES, {"enabled": True}, False),
            (
                "explicit_true_wins",
                SignalScoutConfig.PauseReason.IGNORED,
                {"enabled": True, "auto_pause_exempt": True},
                True,
            ),
        ]
    )
    def test_re_enabling_a_system_paused_scout_does_not_mark_it_exempt(
        self, _name: str, pause_reason: SignalScoutConfig.PauseReason, payload: dict, expected_exempt: bool
    ) -> None:
        # A resume re-anchors the cold-start grace, which already keeps the sweep from
        # re-judging the scout soon; minting the exemption here would remove it from the
        # sweep's jurisdiction forever on every revert. Exemption stays an explicit choice.
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            enabled=False,
            status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
            pause_reason=pause_reason,
        )

        response = self.client.patch(self._detail_url(str(config.id)), data=payload, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["auto_pause_exempt"] is expected_exempt
        config.refresh_from_db()
        assert config.enabled is True
        assert config.status == SignalScoutConfig.Status.ACTIVE
        assert config.pause_reason is None
        assert config.auto_pause_exempt is expected_exempt

    def test_re_enabling_an_inactivity_paused_scout_emits_the_revert_event(self) -> None:
        # The sweep's false-positive metric: a re-enable soon after the pause means the rule
        # paused something someone still wanted.
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            enabled=False,
            status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
            pause_reason=SignalScoutConfig.PauseReason.IGNORED,
            status_changed_at=timezone.now() - timedelta(hours=2),
        )

        with patch("products.signals.backend.scout_harness.serializers.posthoganalytics.capture") as capture:
            response = self.client.patch(self._detail_url(str(config.id)), data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK
        (call,) = [c for c in capture.call_args_list if c.kwargs.get("event") == "signals_scout_auto_pause_reverted"]
        assert call.kwargs["properties"]["pause_reason"] == SignalScoutConfig.PauseReason.IGNORED
        assert call.kwargs["properties"]["reverted_within_24h"] is True

    def test_exempting_a_scout_clears_its_pending_warning(self) -> None:
        # Exempting takes the scout out of the sweep, so nothing else would ever clear the
        # warning and the fleet page would keep saying it's about to pause.
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            status=SignalScoutConfig.Status.PENDING_PAUSE,
            pause_reason=SignalScoutConfig.PauseReason.NO_OUTPUT,
        )

        response = self.client.patch(self._detail_url(str(config.id)), data={"auto_pause_exempt": True}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["auto_pause_exempt"] is True
        config.refresh_from_db()
        assert config.auto_pause_exempt is True
        assert config.status == SignalScoutConfig.Status.ACTIVE
        assert config.pause_reason is None

    def test_resending_enabled_false_does_not_escalate_a_system_pause(self) -> None:
        # Clients resend whole config objects; an unchanged `enabled=false` must not convert
        # a system pause into a user pause the system may never resume.
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            enabled=False,
            status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
            pause_reason=SignalScoutConfig.PauseReason.NO_OUTPUT,
        )

        response = self.client.patch(
            self._detail_url(str(config.id)), data={"enabled": False, "run_interval_minutes": 120}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.status == SignalScoutConfig.Status.PAUSED_BY_SYSTEM
        assert config.pause_reason == SignalScoutConfig.PauseReason.NO_OUTPUT
        assert config.run_interval_minutes == 120

    def test_empty_partial_update_does_not_clear_a_pending_pause(self) -> None:
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            status=SignalScoutConfig.Status.PENDING_PAUSE,
            pause_reason=SignalScoutConfig.PauseReason.NO_OUTPUT,
        )

        response = self.client.patch(self._detail_url(str(config.id)), data={}, format="json")

        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.status == SignalScoutConfig.Status.PENDING_PAUSE
        assert config.pause_reason == SignalScoutConfig.PauseReason.NO_OUTPUT

    @parameterized.expand(
        [
            ("empty_write", {}, "background"),
            ("schedule_edit", {"run_interval_minutes": 60}, "team"),
            ("pause", {"enabled": False}, "team"),
        ]
    )
    def test_a_human_edit_takes_over_a_background_scout(
        self, _name: str, payload: dict, expected_managed_by: str
    ) -> None:
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            managed_by=SignalScoutConfig.ManagedBy.BACKGROUND,
        )

        response = self.client.patch(self._detail_url(str(config.id)), data=payload, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["managed_by"] == expected_managed_by
        config.refresh_from_db()
        assert config.managed_by == expected_managed_by
        managed_by_changes = [
            (change["before"], change["after"])
            for entry in ActivityLog.objects.filter(team_id=self.team.id, scope="SignalScoutConfig", item_id=config.id)
            for change in (entry.detail or {}).get("changes", [])
            if change["field"] == "managed by"
        ]
        assert managed_by_changes == ([("background", "team")] if expected_managed_by == "team" else [])

    def test_partial_update_slack_destination_is_project_scoped_and_round_trips(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        other_team = Team.objects.create(organization=self.organization, name="other")
        other_integration = Integration.objects.create(team=other_team, kind=Integration.IntegrationKind.SLACK)

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={
                "output_destinations": {"slack": {"integration_id": other_integration.id, "channel": "COTHER|#other"}}
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        config.refresh_from_db()
        assert config.output_destinations == {}

        child_team = Team.objects.create(
            organization=self.organization,
            project=self.team.project,
            parent_team=self.team,
            name="Child environment",
        )
        integration = Integration.objects.create(team=child_team, kind=Integration.IntegrationKind.SLACK)
        destination = {"slack": {"integration_id": integration.id, "channel": "CSCOUTS|#scout-findings"}}
        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"output_destinations": destination},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        # A partial update skips the `thread_reports` default, so the flag reaches the reader
        # through the response only and the stored destination keeps the shape it was sent in.
        assert response.json()["output_destinations"] == {
            "slack": {**destination["slack"], "users": None, "thread_reports": True},
            "webhook": None,
            "inbox": True,
        }
        config.refresh_from_db()
        assert config.output_destinations == destination

    def test_partial_update_slack_dm_destination_round_trips(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        integration = Integration.objects.create(team=self.team, kind=Integration.IntegrationKind.SLACK)
        destination = {"slack": {"integration_id": integration.id, "users": ["U0123ABC456|@andy"]}}

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"output_destinations": destination},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        # Reads render both target keys, null when unset; the stored JSON keeps only what was sent.
        assert response.json()["output_destinations"] == {
            "slack": {**destination["slack"], "channel": None, "thread_reports": True},
            "webhook": None,
            "inbox": True,
        }
        config.refresh_from_db()
        assert config.output_destinations == destination

    def test_partial_update_slack_destination_preserves_explicit_thread_opt_out(self) -> None:
        integration = Integration.objects.create(team=self.team, kind=Integration.IntegrationKind.SLACK)
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-foo",
            output_destinations={
                "slack": {
                    "integration_id": integration.id,
                    "channel": "CSCOUTS|#scout-findings",
                    "thread_reports": False,
                }
            },
        )

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"output_destinations": {"slack": {"integration_id": integration.id, "users": ["U0123ABC456|@andy"]}}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.output_destinations["slack"]["thread_reports"] is False

    def test_partial_update_inbox_opt_out_survives_a_write_that_omits_it(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")

        response = self.client.patch(
            self._detail_url(str(config.id)), data={"output_destinations": {"inbox": False}}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["output_destinations"]["inbox"] is False

        response = self.client.patch(
            self._detail_url(str(config.id)), data={"output_destinations": {"webhook": None}}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.output_destinations == {"inbox": False}

        response = self.client.patch(
            self._detail_url(str(config.id)), data={"output_destinations": {"inbox": True}}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.output_destinations == {"inbox": True}

    @parameterized.expand(
        [
            ("missing_integration_scope", ["signal_scout:write"], status.HTTP_403_FORBIDDEN, "integration:read"),
            (
                "missing_inbox_scope",
                ["signal_scout:write", "integration:read"],
                status.HTTP_403_FORBIDDEN,
                "inbox:read",
            ),
            (
                "integration_and_inbox_scopes",
                ["signal_scout:write", "integration:read", "inbox:read"],
                status.HTTP_200_OK,
                None,
            ),
            (
                "integration_and_legacy_task_scopes",
                ["signal_scout:write", "integration:read", "task:read"],
                status.HTTP_200_OK,
                None,
            ),
        ]
    )
    def test_partial_update_slack_destination_requires_integration_and_inbox_scopes(
        self, _name: str, scopes: list[str], expected_status: int, expected_missing_scope: str | None
    ) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        integration = Integration.objects.create(team=self.team, kind=Integration.IntegrationKind.SLACK)
        destination = {"slack": {"integration_id": integration.id, "channel": "CSCOUTS|#scout-findings"}}
        api_key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"output_destinations": destination},
            format="json",
        )

        assert response.status_code == expected_status
        config.refresh_from_db()
        assert config.output_destinations == (destination if expected_status == status.HTTP_200_OK else {})
        if expected_missing_scope is not None:
            assert expected_missing_scope in response.json()["detail"]

    _OLD_CHANNEL = {"slack": {"channel": "COLD|#old"}}
    _ROUTE = {"key": "urgent", "when": "Checkout breaks.", "to": [{"type": "slack_dm", "user": "U0123ABC456"}]}
    _SLACK_WRITE_CASES = [
        ("create_sets_channel", "create", None, {"slack": {"channel": "CNEW|#new"}}, False),
        ("upsert_sets_channel", "create", {}, {"slack": {"channel": "CNEW|#new"}}, False),
        ("patch_sets_channel", "patch", {}, {"slack": {"channel": "CNEW|#new"}}, False),
        ("patch_sets_dm", "patch", {}, {"slack": {"users": ["U0123ABC456"]}}, False),
        ("patch_changes_channel", "patch", _OLD_CHANNEL, {"slack": {"channel": "CNEW|#new"}}, False),
        ("patch_adds_route", "patch", _OLD_CHANNEL, {**_OLD_CHANNEL, "messages": [_ROUTE]}, False),
        ("patch_keeps_channel", "patch", _OLD_CHANNEL, _OLD_CHANNEL, True),
        ("upsert_keeps_channel", "create", _OLD_CHANNEL, _OLD_CHANNEL, True),
        ("patch_clears_slack", "patch", _OLD_CHANNEL, {"slack": None}, True),
        ("patch_clears_slack_keeping_routes", "patch", {**_OLD_CHANNEL, "messages": [_ROUTE]}, {"slack": None}, True),
    ]

    @parameterized.expand(
        [
            (f"{name}_{'with' if may_read else 'without'}_report_access", surface, stored, sent, may_read, allowed)
            for name, surface, stored, sent, allowed in _SLACK_WRITE_CASES
            for may_read in (True, False)
        ]
    )
    def test_slack_destination_write_needs_report_access_unless_it_adds_no_recipient(
        self, _name: str, surface: str, stored: dict | None, sent: dict, may_read: bool, allowed_without_access: bool
    ) -> None:
        integration = Integration.objects.create(team=self.team, kind=Integration.IntegrationKind.SLACK)

        def bind(destinations: dict) -> dict:
            slack = destinations.get("slack")
            return {**destinations, "slack": {**slack, "integration_id": integration.id}} if slack else destinations

        self._make_skill("signals-scout-fresh")
        config = (
            None
            if stored is None
            else SignalScoutConfig.objects.create(
                team=self.team, skill_name="signals-scout-fresh", output_destinations=bind(stored)
            )
        )
        real_check = UserAccessControl.check_access_level_for_resource

        def resource_access(
            access: UserAccessControl, resource: APIScopeObject, required_level: AccessControlLevel
        ) -> bool:
            return (may_read or resource != "task") and real_check(access, resource, required_level)

        with patch.object(
            UserAccessControl, "check_access_level_for_resource", autospec=True, side_effect=resource_access
        ):
            if surface == "create":
                response = self.client.post(
                    self._list_url(),
                    data={"skill_name": "signals-scout-fresh", "output_destinations": bind(sent)},
                    format="json",
                )
            else:
                assert config is not None
                response = self.client.patch(
                    self._detail_url(str(config.id)),
                    data={"run_interval_minutes": 120, "output_destinations": bind(sent)},
                    format="json",
                )

        if may_read or allowed_without_access:
            assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.json()
            return
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        stored_rows = SignalScoutConfig.objects.filter(team=self.team, skill_name="signals-scout-fresh")
        if config is None:
            assert not stored_rows.exists()
        else:
            assert stored_rows.values_list("output_destinations", "run_interval_minutes").get() == (
                config.output_destinations,
                config.run_interval_minutes,
            )

    def test_child_scoped_api_key_cannot_update_parent_config(self) -> None:
        # Config rows canonicalize to the parent team, so a key scoped only to a child
        # environment passes the default scope check (URL team == child) while the PATCH
        # targets the parent's row — ScoutCanonicalTeamAccessPermission must 403 before a
        # child-scoped credential can change the parent's sandbox posture (network_access).
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="child-scoped",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=["signal_scout:write"],
            scoped_teams=[env.id],
        )
        self.client.logout()

        response = self.client.patch(
            f"/api/projects/{env.id}/signals/scout/configs/{config.id}/",
            data={"network_access": "full"},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {raw}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        config.refresh_from_db()
        assert config.network_access == SignalScoutConfig.NetworkAccess.TRUSTED

    def test_partial_update_round_trips_network_access(self) -> None:
        # Wiring guard: DRF silently drops a field missing from the update serializer's
        # `Meta.fields` (the PATCH would 200 while never changing the sandbox posture), and the
        # read serializer must surface the stored value back.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        assert config.network_access == SignalScoutConfig.NetworkAccess.TRUSTED

        response = self.client.patch(self._detail_url(str(config.id)), data={"network_access": "full"}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["network_access"] == "full"
        config.refresh_from_db()
        assert config.network_access == SignalScoutConfig.NetworkAccess.FULL

    def test_partial_update_rejects_interval_below_min(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        # 20 is below the 30-minute floor (the tightest cadence the UI offers) but above the old
        # 10-minute floor, so this also guards against the floor being reverted.
        response = self.client.patch(self._detail_url(str(config.id)), data={"run_interval_minutes": 20}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_partial_update_sets_and_clears_cron_schedule(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")

        set_response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"run_cron_schedule": "30 9 * * 1-5"},
            format="json",
        )

        assert set_response.status_code == status.HTTP_200_OK
        assert set_response.json()["run_cron_schedule"] == "30 9 * * 1-5"
        config.refresh_from_db()
        assert config.run_cron_schedule == "30 9 * * 1-5"

        clear_response = self.client.patch(
            self._detail_url(str(config.id)), data={"run_cron_schedule": None}, format="json"
        )

        assert clear_response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.run_cron_schedule is None

    def test_partial_update_stamps_schedule_changed_at_only_for_schedule_changes(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")

        # Re-fetches rather than refresh_from_db so mypy doesn't narrow the attribute
        # (it can't see the mutation and would mark later assertions unreachable).
        def stored_stamp() -> datetime | None:
            return SignalScoutConfig.all_teams.get(id=config.id).schedule_changed_at

        emit_response = self.client.patch(self._detail_url(str(config.id)), data={"emit": False}, format="json")

        assert emit_response.status_code == status.HTTP_200_OK
        assert stored_stamp() is None

        cron_response = self.client.patch(
            self._detail_url(str(config.id)), data={"run_cron_schedule": "0 9 * * *"}, format="json"
        )

        assert cron_response.status_code == status.HTTP_200_OK
        first_stamp = stored_stamp()
        assert first_stamp is not None

        noop_response = self.client.patch(
            self._detail_url(str(config.id)), data={"run_cron_schedule": "0 9 * * *"}, format="json"
        )

        assert noop_response.status_code == status.HTTP_200_OK
        assert stored_stamp() == first_stamp

    def test_partial_update_rejects_invalid_cron_schedule(self) -> None:
        # Wiring guard for the serializer-level validation matrix in TestRunCronScheduleValidation.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")

        response = self.client.patch(
            self._detail_url(str(config.id)),
            data={"run_cron_schedule": "*/15 * * * *"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": "Scheduled runs must be at least 30 minutes apart (the same floor as run_interval_minutes).",
            "attr": "run_cron_schedule",
        }

    def test_partial_update_cannot_change_skill_name(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        self.client.patch(self._detail_url(str(config.id)), data={"skill_name": "signals-scout-bar"}, format="json")
        config.refresh_from_db()
        assert config.skill_name == "signals-scout-foo"

    def test_partial_update_unknown_id_returns_404(self) -> None:
        response = self.client.patch(
            self._detail_url("00000000-0000-0000-0000-000000000000"), data={"enabled": False}, format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_partial_update_other_teams_config_returns_404(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        config = SignalScoutConfig.all_teams.create(team=other_team, skill_name="signals-scout-foo")
        response = self.client.patch(self._detail_url(str(config.id)), data={"enabled": False}, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_destroy_removes_config(self) -> None:
        # The orphan-cleanup path: a config whose skill is gone can't be made to disappear via
        # partial_update (only inert), so destroy must actually remove the row.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")

        response = self.client.delete(self._detail_url(str(config.id)))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not SignalScoutConfig.all_teams.filter(id=config.id).exists()

    @parameterized.expand([(False,), (True,)])
    def test_destroy_refuses_an_operational_scout(self, archived: bool) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-inbox-validation")
        LLMSkill.objects.create(
            team=self.team,
            name="signals-scout-inbox-validation",
            description="d",
            body="...",
            metadata={"seeded_by": HARNESS_SEEDED_BY},
            deleted=archived,
        )

        response = self.client.delete(self._detail_url(str(config.id)))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert SignalScoutConfig.all_teams.filter(id=config.id).exists()

    def test_destroy_unknown_id_returns_404(self) -> None:
        response = self.client.delete(self._detail_url("00000000-0000-0000-0000-000000000000"))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_destroy_other_teams_config_returns_404_and_preserves_row(self) -> None:
        # Tenant isolation: deleting must be scoped by team — another team's config is neither
        # removed nor acknowledged.
        other_team = Team.objects.create(organization=self.organization, name="other")
        config = SignalScoutConfig.all_teams.create(team=other_team, skill_name="signals-scout-foo")

        response = self.client.delete(self._detail_url(str(config.id)))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert SignalScoutConfig.all_teams.filter(id=config.id).exists()

    def test_list_reports_no_tags_as_an_empty_list(self) -> None:
        # The column is nullable so the AddField could land without a rewrite; a consumer must
        # never have to tell "no tags" apart from "null".
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        SignalScoutConfig.objects.filter(pk=config.pk).update(tags=None)

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["tags"] == []

    @parameterized.expand(
        [
            ("single", "revenue", ["signals-scout-alpha", "signals-scout-beta"]),
            ("any_of_matches_either", "revenue,on-call", ["signals-scout-alpha", "signals-scout-beta"]),
            ("narrow", "on-call", ["signals-scout-beta"]),
            ("normalized_like_stored_tags", "On Call", ["signals-scout-beta"]),
            ("unknown_tag_matches_nothing", "nope", []),
        ]
    )
    def test_list_filters_by_tags(self, _name: str, tags_param: str, expected: list[str]) -> None:
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-alpha", tags=["revenue"])
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-beta", tags=["on-call", "revenue"])
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-gamma", tags=[])

        response = self.client.get(self._list_url(), data={"tags": tags_param})

        assert response.status_code == status.HTTP_200_OK
        assert [c["skill_name"] for c in response.json()] == expected

    @parameterized.expand(
        [
            ("slack", "slack", ["signals-scout-alpha"]),
            ("replay_vision", "replay_vision", ["signals-scout-beta"]),
            ("unused_product", "github", []),
        ]
    )
    def test_list_filters_by_source_product(self, _name: str, source_product: str, expected: list[str]) -> None:
        SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-alpha", source_product="slack", source_id="source-1"
        )
        SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-beta", source_product="replay_vision", source_id="scanner-1"
        )
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-gamma")

        response = self.client.get(self._list_url(), data={"source_product": source_product})

        assert response.status_code == status.HTTP_200_OK
        assert [c["skill_name"] for c in response.json()] == expected

    def test_list_without_a_tag_filter_returns_the_whole_fleet(self) -> None:
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-alpha", tags=["revenue"])
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-beta", tags=[])

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert [c["skill_name"] for c in response.json()] == ["signals-scout-alpha", "signals-scout-beta"]

    def test_list_rejects_a_tag_filter_that_normalizes_to_nothing(self) -> None:
        # An unusable filter must not silently widen to "the whole fleet" — that would read as
        # "these scouts carry the tag" when nothing was filtered at all.
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-alpha", tags=["revenue"])

        response = self.client.get(self._list_url(), data={"tags": "!!!"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("normalizes_and_sorts", ["Revenue", "on call"], ["on-call", "revenue"]),
            ("dedupes_after_normalization", ["revenue", "Revenue", "REVENUE"], ["revenue"]),
            ("slugifies_punctuation", ["cost_spike", "billing/usage"], ["billingusage", "cost-spike"]),
            ("empty_list_clears", [], []),
            # The length cap is measured on the slug, not the raw string. A raw entry longer than
            # the cap whose punctuation strips down to a short slug has to be accepted: rejecting
            # it would 400 a tag the desktop editor showed as fine, since the editor measures the
            # normalized form too.
            ("long_raw_input_that_normalizes_short", ["revenue" + "!" * 60], ["revenue"]),
        ]
    )
    def test_partial_update_normalizes_tags(self, _name: str, payload: list[str], expected: list[str]) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo", tags=["stale"])

        response = self.client.patch(self._detail_url(str(config.id)), data={"tags": payload}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["tags"] == expected
        config.refresh_from_db()
        assert config.tags == expected

    def test_partial_update_replaces_tags_rather_than_merging(self) -> None:
        config = SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-foo", tags=["revenue", "on-call"]
        )

        response = self.client.patch(self._detail_url(str(config.id)), data={"tags": ["revenue"]}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["tags"] == ["revenue"]

    def test_partial_update_leaves_tags_untouched_when_omitted(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo", tags=["revenue"])

        response = self.client.patch(self._detail_url(str(config.id)), data={"emit": False}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["tags"] == ["revenue"]

    @parameterized.expand(
        [
            ("blank_after_normalization", ["!!!"]),
            # Over the cap once normalized (all-alphanumeric, so the slug is the same length).
            ("over_the_per_tag_length_cap", ["a" * (SignalScoutConfig.MAX_TAG_LENGTH + 1)]),
            ("over_the_count_cap", [f"tag-{index}" for index in range(SignalScoutConfig.MAX_TAGS + 1)]),
        ]
    )
    def test_partial_update_rejects_invalid_tags(self, _name: str, payload: list[str]) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo", tags=["revenue"])

        response = self.client.patch(self._detail_url(str(config.id)), data={"tags": payload}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        config.refresh_from_db()
        assert config.tags == ["revenue"]

    def test_create_registers_tags(self) -> None:
        self._make_skill("signals-scout-foo")

        response = self.client.post(
            self._list_url(),
            data={"skill_name": "signals-scout-foo", "tags": ["Revenue", "on call"]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["tags"] == ["on-call", "revenue"]
        config = SignalScoutConfig.objects.get(team=self.team, skill_name="signals-scout-foo")
        assert config.tags == ["on-call", "revenue"]

    def test_create_upsert_applies_tags_to_an_existing_config(self) -> None:
        self._make_skill("signals-scout-foo")
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo", tags=["stale"])

        response = self.client.post(
            self._list_url(),
            data={"skill_name": "signals-scout-foo", "tags": ["revenue"]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        config.refresh_from_db()
        assert config.tags == ["revenue"]

    def _sync_url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/configs/sync/"

    @parameterized.expand([(None, True), ("onboarding", False)])
    def test_sync_materializes_fleet_for_fresh_team(self, surface: str | None, enabled: bool) -> None:
        canonical_names = {c.name for c in discover_canonical_skills()}
        scout_names = {
            n for n in canonical_names if n.startswith("signals-scout-") and n != "signals-scout-first-report"
        }
        companion_names = canonical_names - scout_names
        assert scout_names, "expected canonical signals-scout-* skills on disk"
        assert "authoring-scouts" in companion_names
        assert SignalScoutConfig.objects.filter(team=self.team).count() == 0

        response = self.client.post(self._sync_url() + (f"?surface={surface}" if surface else ""))

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        # Only scouts get configs — companion skills (authoring-scouts) are seeded
        # into the team's LLMSkill namespace below but never materialize a scout config.
        assert {c["skill_name"] for c in body} == scout_names
        assert [c["skill_name"] for c in body] == sorted(scout_names)
        assert all(c["enabled"] is enabled for c in body)
        assert all(c["emit"] is True for c in body)
        assert all(c["run_interval_minutes"] == 1440 for c in body)
        assert SignalScoutConfig.objects.filter(team=self.team).count() == len(scout_names)
        register_missing_configs(self.team.id)
        assert not SignalScoutConfig.objects.filter(team=self.team).exclude(enabled=enabled).exists()
        # Every canonical skill — fleet and companions — was seeded into the team's
        # LLMSkill namespace.
        assert (
            set(LLMSkill.objects.filter(team=self.team, deleted=False).values_list("name", flat=True))
            == canonical_names
        )

    def test_sync_respects_withheld_skills_holdback(self) -> None:
        # A scout held back via the `signals-scout` flag denylist must not be seeded or
        # config-materialized by the on-demand sync endpoint, the same as the scheduled path. The
        # holdback resolves through `team_limits.withheld_skills_for_team`, so patch the flag read
        # there (same module `_METADATA_PAYLOAD_PATH` points at).
        payload_path = "products.signals.backend.scout_harness.team_limits.posthoganalytics.get_feature_flag_payload"
        with patch(
            payload_path,
            return_value={"default_team_config": {"withheld_skills": ["signals-scout-error-tracking"]}},
        ):
            response = self.client.post(self._sync_url())

        assert response.status_code == status.HTTP_200_OK
        skill_names = {c["skill_name"] for c in response.json()}
        assert "signals-scout-error-tracking" not in skill_names
        assert "signals-scout-general" in skill_names
        assert not SignalScoutConfig.objects.filter(team=self.team, skill_name="signals-scout-error-tracking").exists()
        assert not LLMSkill.objects.filter(team=self.team, name="signals-scout-error-tracking", deleted=False).exists()

    def test_sync_excludes_previously_seeded_withheld_config(self) -> None:
        # A config seeded before the scout was withheld still exists in storage; the sync response
        # must not surface it (visibility boundary), even though we don't tombstone the row.
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-error-tracking")
        payload_path = "products.signals.backend.scout_harness.team_limits.posthoganalytics.get_feature_flag_payload"
        with patch(
            payload_path,
            return_value={"default_team_config": {"withheld_skills": ["signals-scout-error-tracking"]}},
        ):
            response = self.client.post(self._sync_url())

        assert response.status_code == status.HTTP_200_OK
        assert "signals-scout-error-tracking" not in {c["skill_name"] for c in response.json()}
        # Storage is untouched — the row is hidden from the response, not deleted.
        assert SignalScoutConfig.objects.filter(team=self.team, skill_name="signals-scout-error-tracking").exists()

    def test_sync_tombstones_a_retired_canonical_scout(self) -> None:
        # A scout removed from `products/signals/skills/` leaves a live row on every team the
        # harness seeded it into, and the roster keeps listing a scout that can never run again.
        # The sync reaps it, on the same terms as the coordinator tick.
        retired = LLMSkill.objects.create(
            team=self.team,
            name="signals-scout-retired",
            description="retired scout",
            body="# retired scout",
            metadata={"seeded_by": HARNESS_SEEDED_BY, "source": "products/signals/skills"},
            category="scout",
            version=1,
            is_latest=True,
        )
        retired.metadata["canonical_hash"] = _compute_row_hash(retired, [])
        retired.save(update_fields=["metadata"])
        hand_authored = self._make_skill("signals-scout-mine")

        response = self.client.post(self._sync_url())

        assert response.status_code == status.HTTP_200_OK
        retired.refresh_from_db()
        assert retired.deleted is True
        assert retired.is_latest is False
        assert "signals-scout-retired" not in {c["skill_name"] for c in response.json()}
        # A team's own scout carrying the same prefix is never the harness's to reap.
        hand_authored.refresh_from_db()
        assert hand_authored.deleted is False
        assert "signals-scout-mine" in {c["skill_name"] for c in response.json()}

    def test_sync_records_what_the_materialization_did(self) -> None:
        # The endpoint discarded the `SyncResult` it got back, so a materialization left nothing
        # countable behind: not the projects a tab-open rescued, not the scouts a sync seeded.
        with patch("products.signals.backend.scout_harness.fleet_sync.posthoganalytics.capture") as capture:
            response = self.client.post(f"{self._sync_url()}?surface=roster")

        assert response.status_code == status.HTTP_200_OK
        (call,) = [c for c in capture.call_args_list if c.kwargs.get("event") == "signals_scout_fleet_synced"]
        properties = call.kwargs["properties"]
        assert properties["surface"] == "roster"
        assert properties["team_id"] == self.team.id
        # The rescue metric: this project had nothing and now has its fleet.
        assert properties["was_empty"] is True
        assert properties["created_count"] == len(discover_canonical_skills())
        assert properties["configs_registered_count"] == len(response.json())
        assert properties["fleet_size"] == len(response.json())
        assert properties["pruned_count"] == 0
        assert properties["unexpected_prune"] is False
        assert properties["skipped_reason"] is None

    def test_sync_records_a_no_op_pass(self) -> None:
        # Zero counts are the denominator for "how often does opening the tab find work to do",
        # so a pass that changed nothing still has to report.
        self.client.post(self._sync_url())

        with patch("products.signals.backend.scout_harness.fleet_sync.posthoganalytics.capture") as capture:
            response = self.client.post(self._sync_url())

        assert response.status_code == status.HTTP_200_OK
        (call,) = [c for c in capture.call_args_list if c.kwargs.get("event") == "signals_scout_fleet_synced"]
        properties = call.kwargs["properties"]
        assert properties["created_count"] == 0
        assert properties["configs_registered_count"] == 0
        assert properties["was_empty"] is False
        assert properties["surface"] == "unknown"

    @parameterized.expand([("a retirement", False), ("a mass prune", True)])
    def test_sync_reports_a_prune_too_large_to_be_a_retirement(self, _name: str, mass: bool) -> None:
        # A deploy that ships a partial `products/signals/skills/` makes the reap strip live
        # scouts off every project that opens the tab. Retiring one scout at a time is ordinary
        # and must stay quiet; reaping the whole fleet in one pass has to reach error tracking,
        # because the server log line it used to leave is watched by nothing.
        fleet_size = len([n for n in canonical_skill_names() if n.startswith(SIGNALS_SCOUT_SKILL_PREFIX)])
        pruned = tuple(f"signals-scout-gone-{i}" for i in range(fleet_size if mass else 1))
        with (
            patch(
                "products.signals.backend.scout_harness.fleet_sync.sync_canonical_skills",
                return_value=SyncResult(pruned_skill_names=pruned),
            ),
            patch("products.signals.backend.scout_harness.fleet_sync.capture_exception") as capture_exception,
            patch("products.signals.backend.scout_harness.fleet_sync.posthoganalytics.capture") as capture,
        ):
            response = self.client.post(self._sync_url())

        assert response.status_code == status.HTTP_200_OK
        (call,) = [c for c in capture.call_args_list if c.kwargs.get("event") == "signals_scout_fleet_synced"]
        assert call.kwargs["properties"]["pruned_count"] == len(pruned)
        assert call.kwargs["properties"]["unexpected_prune"] is mass
        assert capture_exception.called is mass

    def test_sync_rejects_an_unknown_surface(self) -> None:
        # Wiring guard for `@validated_request`: the action reads `validated_query_data`, which
        # only the decorator sets, so dropping it turns every sync into a 500.
        response = self.client.post(f"{self._sync_url()}?surface=somewhere")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_sync_rejects_read_only_scope(self) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="read only",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scoped_teams=[self.team.id],
            scopes=["signal_scout:read"],
        )
        self.client.logout()

        response = self.client.post(self._sync_url(), HTTP_AUTHORIZATION=f"Bearer {key_value}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert SignalScoutConfig.objects.filter(team=self.team).count() == 0

    @parameterized.expand([(None,), ("onboarding",)])
    def test_sync_is_idempotent_and_preserves_tuned_configs(self, surface: str | None) -> None:
        first = self.client.post(self._sync_url())
        assert first.status_code == status.HTTP_200_OK
        fleet_size = len(first.json())

        # Tune one config the way a user would, then sync again.
        tuned = SignalScoutConfig.objects.filter(team=self.team).order_by("skill_name").first()
        assert tuned is not None
        tuned.enabled = False
        tuned.save(update_fields=["enabled"])

        second = self.client.post(self._sync_url() + (f"?surface={surface}" if surface else ""))

        assert second.status_code == status.HTTP_200_OK
        assert len(second.json()) == fleet_size
        assert SignalScoutConfig.objects.filter(team=self.team).count() == fleet_size
        tuned.refresh_from_db()
        assert tuned.enabled is False, "sync must not reset existing configs"
        assert sum(config["enabled"] for config in second.json()) == fleet_size - 1

    def test_list_is_side_effect_free_for_unregistered_scout_skills(self) -> None:
        # The list MCP tool is annotated readOnly — a scout skill without a config must not
        # get one minted by a GET; registration is the coordinator's or `create`'s job.
        self._make_skill("signals-scout-fresh")

        response = self.client.get(self._list_url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []
        assert not SignalScoutConfig.objects.filter(team=self.team, skill_name="signals-scout-fresh").exists()

    def test_create_registers_config_with_provided_fields(self) -> None:
        self._make_skill("signals-scout-fresh")

        response = self.client.post(
            self._list_url(),
            data={
                "skill_name": "signals-scout-fresh",
                "run_interval_minutes": 120,
                "emit": False,
                "network_access": "full",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        body = response.json()
        assert body["skill_name"] == "signals-scout-fresh"
        assert body["run_interval_minutes"] == 120
        assert body["emit"] is False
        assert body["enabled"] is True
        assert body["network_access"] == "full"
        config = SignalScoutConfig.objects.get(team=self.team, skill_name="signals-scout-fresh")
        assert config.created_by_id == self.user.id
        assert config.enabled_by_id == self.user.id
        assert config.network_access == SignalScoutConfig.NetworkAccess.FULL

    def test_create_stamps_scout_category_on_skill(self) -> None:
        skill = self._make_skill("signals-scout-fresh")
        assert skill.category == ""

        response = self.client.post(self._list_url(), data={"skill_name": "signals-scout-fresh"}, format="json")

        assert response.status_code == status.HTTP_201_CREATED
        skill.refresh_from_db()
        assert skill.category == "scout"

    def test_create_disabled_config_does_not_stamp_enabled_by(self) -> None:
        self._make_skill("signals-scout-fresh")

        response = self.client.post(
            self._list_url(), data={"skill_name": "signals-scout-fresh", "enabled": False}, format="json"
        )

        assert response.status_code == status.HTTP_201_CREATED
        config = SignalScoutConfig.objects.get(team=self.team, skill_name="signals-scout-fresh")
        assert config.enabled is False
        assert config.enabled_by_id is None
        assert config.status == SignalScoutConfig.Status.PAUSED_BY_USER

    def test_create_upserts_existing_config(self) -> None:
        self._make_skill("signals-scout-fresh")
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-fresh", enabled=False)

        response = self.client.post(
            self._list_url(),
            data={"skill_name": "signals-scout-fresh", "enabled": True, "run_interval_minutes": 120},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        config = SignalScoutConfig.objects.get(team=self.team, skill_name="signals-scout-fresh")
        assert config.enabled is True
        assert config.run_interval_minutes == 120
        assert config.enabled_by_id == self.user.id

    @parameterized.expand(
        [
            ("upsert_unattributed", "upsert", False, False, "caller"),
            ("upsert_attributed", "upsert", True, False, "other"),
            ("upsert_locked", "upsert", False, True, None),
            ("partial_update_unattributed", "partial_update", False, False, "caller"),
            ("partial_update_attributed", "partial_update", True, False, "other"),
            ("partial_update_locked", "partial_update", False, True, None),
        ]
    )
    def test_enabling_an_already_enabled_scout_records_enabled_by_only_when_unset(
        self, _name: str, path: str, attributed: bool, locked: bool, expected: str | None
    ) -> None:
        self._make_skill("signals-scout-fresh")
        other = User.objects.create_and_join(self.organization, "other@example.com", None)
        config = SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-fresh",
            enabled_by=other if attributed else None,
            lifecycle_locked=locked,
        )

        if path == "upsert":
            response = self.client.post(
                self._list_url(), data={"skill_name": "signals-scout-fresh", "enabled": True}, format="json"
            )
        else:
            response = self.client.patch(self._detail_url(str(config.id)), data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        config.refresh_from_db()
        assert config.enabled_by_id == {"caller": self.user.id, "other": other.id, None: None}[expected]

    def test_create_upsert_leaves_omitted_fields_untouched(self) -> None:
        self._make_skill("signals-scout-fresh")
        SignalScoutConfig.objects.create(
            team=self.team, skill_name="signals-scout-fresh", emit=False, run_interval_minutes=120
        )

        # Set only `emit` — the schedule must stay where it was.
        response = self.client.post(
            self._list_url(), data={"skill_name": "signals-scout-fresh", "emit": True}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        config = SignalScoutConfig.objects.get(team=self.team, skill_name="signals-scout-fresh")
        assert config.emit is True
        assert config.run_interval_minutes == 120

    def test_create_upsert_preserves_omitted_slack_thread_opt_out(self) -> None:
        self._make_skill("signals-scout-fresh")
        integration = Integration.objects.create(team=self.team, kind=Integration.IntegrationKind.SLACK)
        SignalScoutConfig.objects.create(
            team=self.team,
            skill_name="signals-scout-fresh",
            output_destinations={
                "slack": {
                    "integration_id": integration.id,
                    "channel": "COLD|#old",
                    "thread_reports": False,
                }
            },
        )

        response = self.client.post(
            self._list_url(),
            data={
                "skill_name": "signals-scout-fresh",
                "output_destinations": {"slack": {"integration_id": integration.id, "channel": "CNEW|#new"}},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        config = SignalScoutConfig.objects.get(team=self.team, skill_name="signals-scout-fresh")
        assert config.output_destinations["slack"]["thread_reports"] is False

    _CAP_PATCH = "products.signals.backend.scout_harness.team_limits.MAX_ENABLED_SCOUTS_PER_TEAM"

    def test_create_disabled_config_is_allowed_at_team_cap(self) -> None:
        self._make_skill("signals-scout-first")
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-first", enabled=True)
        self._make_skill("signals-scout-second")

        with patch(self._CAP_PATCH, 1):
            response = self.client.post(
                self._list_url(), data={"skill_name": "signals-scout-second", "enabled": False}, format="json"
            )

        assert response.status_code == status.HTTP_201_CREATED
        config = SignalScoutConfig.objects.get(team=self.team, skill_name="signals-scout-second")
        assert config.enabled is False

    @parameterized.expand(["create", "partial_update"])
    def test_enable_past_team_cap_is_rejected(self, surface: str) -> None:
        # Both write surfaces enforce the same cap: with one enabled scout filling the
        # (patched) cap, flipping a second scout on must 400 and leave it disabled.
        self._make_skill("signals-scout-first")
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-first", enabled=True)
        self._make_skill("signals-scout-second")
        second = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-second", enabled=False)

        with patch(self._CAP_PATCH, 1):
            if surface == "create":
                response = self.client.post(
                    self._list_url(), data={"skill_name": "signals-scout-second", "enabled": True}, format="json"
                )
            else:
                response = self.client.patch(self._detail_url(str(second.id)), data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "enabled scouts" in response.json()["detail"]
        second.refresh_from_db()
        assert second.enabled is False

    @parameterized.expand(
        [
            # A project given more capacity in the flag may enable past the code fallback.
            ("raised", {"max_enabled_scouts": 2}, status.HTTP_200_OK, True),
            # Lowering it below current usage blocks the next enable without touching what runs.
            ("lowered", {"max_enabled_scouts": 1}, status.HTTP_400_BAD_REQUEST, False),
        ]
    )
    def test_enable_is_gated_by_the_flag_configured_cap(
        self, _name: str, team_config: dict, expected_status: int, expected_enabled: bool
    ) -> None:
        self._make_skill("signals-scout-first")
        first = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-first", enabled=True)
        self._make_skill("signals-scout-second")
        second = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-second", enabled=False)

        with patch(_METADATA_PAYLOAD_PATH, return_value={"team_configs": {str(self.team.id): team_config}}):
            response = self.client.patch(self._detail_url(str(second.id)), data={"enabled": True}, format="json")

        assert response.status_code == expected_status
        second.refresh_from_db()
        assert second.enabled is expected_enabled
        # A lowered cap never pauses what is already running.
        first.refresh_from_db()
        assert first.enabled is True

    def test_cap_rejection_names_the_resolved_cap(self) -> None:
        # The number a person reads must be the number enforcement used, or the message sends
        # them looking for scouts that are not there.
        self._make_skill("signals-scout-first")
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-first", enabled=True)
        self._make_skill("signals-scout-second")

        with patch(_METADATA_PAYLOAD_PATH, return_value={"default_team_config": {"max_enabled_scouts": 1}}):
            response = self.client.post(
                self._list_url(), data={"skill_name": "signals-scout-second", "enabled": True}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already has 1 enabled scouts" in response.json()["detail"]

    def test_cap_rejection_above_a_lowered_cap_names_the_count_and_the_scouts_to_disable(self) -> None:
        # A lowered cap leaves every running scout enabled, so the count can sit above the cap.
        # Reporting the cap as the count, or asking for one disable, leaves the next enable refused.
        for name in ("signals-scout-first", "signals-scout-second", "signals-scout-third"):
            self._make_skill(name)
            SignalScoutConfig.objects.create(team=self.team, skill_name=name, enabled=True)
        self._make_skill("signals-scout-fourth")

        with patch(_METADATA_PAYLOAD_PATH, return_value={"default_team_config": {"max_enabled_scouts": 1}}):
            response = self.client.post(
                self._list_url(), data={"skill_name": "signals-scout-fourth", "enabled": True}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == (
            "This project already has 3 enabled scouts, and its limit is 1. Disable 3 scouts before you enable another."
        )

    def test_disabling_and_editing_stay_allowed_below_a_lowered_cap(self) -> None:
        # Lowering the cap must leave a project able to dig itself out: disabling frees a slot,
        # and tuning an enabled scout is not a net-new enable.
        self._make_skill("signals-scout-first")
        first = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-first", enabled=True)
        self._make_skill("signals-scout-second")
        second = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-second", enabled=True)

        with patch(_METADATA_PAYLOAD_PATH, return_value={"default_team_config": {"max_enabled_scouts": 1}}):
            tuned = self.client.patch(
                self._detail_url(str(first.id)), data={"run_interval_minutes": 120}, format="json"
            )
            disabled = self.client.patch(self._detail_url(str(second.id)), data={"enabled": False}, format="json")

        assert tuned.status_code == status.HTTP_200_OK
        assert disabled.status_code == status.HTTP_200_OK
        second.refresh_from_db()
        assert second.enabled is False

    @parameterized.expand(
        [
            # Re-asserting `enabled=True` on the already-enabled scout: it's excluded from
            # its own cap count, so the upsert must not read as exceeding the cap.
            ("create_reassert_enabled", "create", {"skill_name": "signals-scout-first", "enabled": True}),
            # Tuning a field on an already-enabled scout isn't a net-new enable, so the cap
            # check is skipped entirely.
            ("partial_update_tune", "partial_update", {"run_interval_minutes": 120}),
        ]
    )
    def test_tuning_enabled_scout_is_allowed_at_team_cap(self, _name: str, surface: str, data: dict) -> None:
        self._make_skill("signals-scout-first")
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-first", enabled=True)

        with patch(self._CAP_PATCH, 1):
            if surface == "create":
                response = self.client.post(self._list_url(), data=data, format="json")
            else:
                response = self.client.patch(self._detail_url(str(config.id)), data=data, format="json")

        assert response.status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("unknown_skill", "signals-scout-nonexistent", False),
            # The inbox reads these as sub-pages of `/inbox/scouts/`, so a scout under one could
            # never be opened. They stay valid as ordinary skill names.
            ("reserved_scratchpad", "scratchpad", True),
            ("reserved_findings", "findings", True),
            ("reserved_runs", "runs", True),
            # `create_skill` and the `skill-create` MCP tool never check the name pattern, so a
            # colon-bearing row can exist. Registering one as a scout would put its notes under a
            # `pipeline:` audience the report-research stage reads, crossing the two families
            # `note_targets` keeps apart.
            ("pipeline_audience", "pipeline:report-research", True),
            # `review-hog-` is another product's registered prefix, and both products re-stamp the
            # server-owned category on sync, so registering one as a scout would thrash its tab.
            ("foreign_product_prefix", "review-hog-security", True),
        ]
    )
    def test_create_rejects_invalid_skill_name(self, _name: str, skill_name: str, make_skill: bool) -> None:
        if make_skill:
            self._make_skill(skill_name)
        response = self.client.post(self._list_url(), data={"skill_name": skill_name}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalScoutConfig.objects.filter(team=self.team, skill_name=skill_name).exists()

    def test_create_registers_a_skill_without_the_scout_prefix(self) -> None:
        # Explicit registration is the only way a bare-named skill becomes a scout, since
        # auto-registration still scans for the prefix.
        self._make_skill("my-ordinary-skill")

        response = self.client.post(self._list_url(), data={"skill_name": "my-ordinary-skill"}, format="json")

        assert response.status_code == status.HTTP_201_CREATED
        assert SignalScoutConfig.objects.filter(team=self.team, skill_name="my-ordinary-skill").exists()

    @parameterized.expand(
        [
            # Registering puts the skill body on the schedule as the run's prompt, and the run acts
            # as the skill's author. A config-only key must not reach that, whatever the name.
            ("config_scope_only_prefixed", "signals-scout-fresh", ["signal_scout:write"], status.HTTP_403_FORBIDDEN),
            ("config_scope_only_bare", "my-ordinary-skill", ["signal_scout:write"], status.HTTP_403_FORBIDDEN),
            ("both_scopes", "my-ordinary-skill", ["signal_scout:write", "llm_skill:write"], status.HTTP_201_CREATED),
        ]
    )
    def test_create_requires_skill_authoring_scope(
        self, _name: str, skill_name: str, scopes: list[str], expected: int
    ) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        self._make_skill(skill_name)
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw), scopes=scopes)
        self.client.logout()

        response = self.client.post(
            self._list_url(), data={"skill_name": skill_name}, format="json", HTTP_AUTHORIZATION=f"Bearer {raw}"
        )

        assert response.status_code == expected, response.content
        assert SignalScoutConfig.objects.filter(team=self.team, skill_name=skill_name).exists() == (
            expected == status.HTTP_201_CREATED
        )

    def test_create_requires_skill_editor_access(self) -> None:
        # Same RBAC bar as creating a scout from scratch: a member who may tune scouts but may
        # not author skills cannot put someone else's skill on the schedule.
        self._make_skill("my-ordinary-skill")
        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_resource"
        ) as check_resource:
            check_resource.side_effect = lambda resource, *args, **kwargs: resource != "llm_skill"
            response = self.client.post(self._list_url(), data={"skill_name": "my-ordinary-skill"}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not SignalScoutConfig.objects.filter(team=self.team, skill_name="my-ordinary-skill").exists()

    def test_create_rejects_skill_belonging_to_another_team(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        self._make_skill("signals-scout-fresh", team=other_team)

        response = self.client.post(self._list_url(), data={"skill_name": "signals-scout-fresh"}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            not SignalScoutConfig.all_teams.filter(skill_name="signals-scout-fresh").exclude(team=other_team).exists()
        )

    def test_create_rejects_interval_below_min(self) -> None:
        self._make_skill("signals-scout-fresh")
        response = self.client.post(
            self._list_url(), data={"skill_name": "signals-scout-fresh", "run_interval_minutes": 20}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


_METADATA_PAYLOAD_PATH = "products.signals.backend.scout_harness.team_limits.posthoganalytics.get_feature_flag_payload"


class TestScoutHarnessToolCatalogueAPI(APIBaseTest):
    """The read-only MCP tool catalogue a per-scout tool picker is built on."""

    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/configs/tool_catalogue/"

    def _tools(self) -> dict[str, dict]:
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK, response.json()
        return {tool["name"]: tool for tool in response.json()["tools"]}

    def test_returns_the_catalogue_with_the_scout_scope_postures(self) -> None:
        body = self.client.get(self._url()).json()

        assert len(body["tools"]) > 500
        assert [preset["name"] for preset in body["presets"]] == list(SCOUT_SCOPE_PRESETS)
        assert set(body["grantable_write_scopes"]) == set(SCOUT_GRANTABLE_WRITE_SCOPES)
        presets = {preset["name"]: preset for preset in body["tool_presets"]}
        assert set(presets) == {"read_only", "support_notes"}
        assert set(presets["support_notes"]["tools"]) - set(presets["read_only"]["tools"]) == {
            "conversations-tickets-notes-create"
        }
        catalogue_names = {tool["name"] for tool in body["tools"]}
        for preset in presets.values():
            assert set(preset["tools"]) <= catalogue_names

    def test_leaves_out_the_tools_a_successor_replaced(self) -> None:
        # A picker that offered a superseded tool would configure a scout for a tool on its way out.
        superseded = {name for name, definition in get_mcp_tool_definitions().items() if definition.is_superseded}
        assert superseded, "expected the catalogue to hold at least one superseded tool"

        assert not superseded & set(self._tools())

    def test_catalogue_context_tools_can_be_removed_from_a_saved_selection_before_editing(self) -> None:
        body = self.client.get(self._url()).json()
        selected = ["skill-get", "skill-file-get", "dashboard-update"]
        serializer = SignalScoutConfigUpdateSerializer(
            data={"allowed_mcp_tools": [name for name in selected if name not in body["run_context_tools"]]},
            partial=True,
        )

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["allowed_mcp_tools"] == ["dashboard-update"]

    def test_reports_what_a_scout_would_have_to_be_granted(self) -> None:
        # `holdable` has to be measured against the scout postures, not against the full MCP scope
        # set: a picker built on the wrong set offers tools a scout is refused for at call time.
        tools = self._tools()

        # Read scopes ride every scout token.
        assert tools["insight-get"]["holdable"] is True
        assert tools["insight-get"]["missing_scopes"] == []
        # Scout tokens carry `signal_scout_internal:write` only, and a write scope satisfies its read scope.
        assert tools["scout-members-list"]["holdable"] is True
        assert tools["scout-members-list"]["missing_scopes"] == []
        # Grantable from the scout's own settings, so it is reachable but not by default.
        assert tools["dashboard-create"]["holdable"] is True
        assert tools["dashboard-create"]["missing_scopes"] == ["dashboard:write"]
        # Flag writes change what end users see, so no scout grant can ever cover them.
        assert tools["create-feature-flag"]["holdable"] is False
        assert tools["create-feature-flag"]["missing_scopes"] == ["feature_flag:write"]

    def test_read_scope_is_enough_to_read_the_catalogue(self) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="k", user=self.user, secure_value=hash_key_value(raw), scopes=["signal_scout:read"]
        )
        self.client.logout()

        response = self.client.get(self._url(), HTTP_AUTHORIZATION=f"Bearer {raw}")

        assert response.status_code == status.HTTP_200_OK, response.json()


class TestScoutHarnessMetadataAPI(APIBaseTest):
    """Scout metadata endpoint: enrollment, the alpha banner, and the enforced run limits, all
    resolved from the `signals-scout` flag payload so the UI shows the throttle dispatch applies."""

    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/metadata/current/"

    def _get(self, payload: dict | None):
        # The endpoint reads the flag payload via team_limits; stub it so enrollment + caps are
        # deterministic without depending on the live flag.
        with patch(_METADATA_PAYLOAD_PATH, return_value=payload):
            return self.client.get(self._url())

    def test_returns_metadata_shape(self) -> None:
        response = self._get({"guaranteed_team_ids": [self.team.id]})
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert set(body.keys()) == {"enrolled", "banner_message", "limits"}
        assert set(body["limits"].keys()) == {
            "max_runs_per_tick",
            "max_runs_per_day",
            "runs_today",
            "runs_remaining_today",
            "max_enabled_scouts",
        }

    @parameterized.expand(
        [
            ("no_override", {}, MAX_ENABLED_SCOUTS_PER_TEAM),
            ("fleet_default", {"default_team_config": {"max_enabled_scouts": 400}}, 400),
            (
                "project_override_wins",
                {
                    "default_team_config": {"max_enabled_scouts": 400},
                    "team_configs": {"__team__": {"max_enabled_scouts": 500}},
                },
                500,
            ),
        ]
    )
    def test_metadata_reports_the_enforced_enabled_cap(self, _name: str, extra: dict, expected: int) -> None:
        # The endpoint exists to show the enforced number, so the cap it reports must be the one
        # the write surfaces apply — the same three layers, resolved the same way.
        payload = {"guaranteed_team_ids": [self.team.id], **extra}
        if "team_configs" in payload:
            payload["team_configs"] = {str(self.team.id): payload["team_configs"]["__team__"]}

        body = self._get(payload).json()

        assert body["limits"]["max_enabled_scouts"] == expected

    @parameterized.expand([("listed", True), ("not_listed", False)])
    def test_enrolled_reflects_guaranteed_team_ids(self, _name: str, listed: bool) -> None:
        team_id = self.team.id if listed else self.team.id + 1
        assert self._get({"guaranteed_team_ids": [team_id]}).json()["enrolled"] is listed

    def test_falls_back_to_suppressed_metadata_when_flag_unavailable(self) -> None:
        # Flag service down → `_read_flag_payload` returns None: enrollment falls back to the
        # gated allowlist (which this fresh team isn't on), the banner is suppressed, and the caps
        # default to the code constants. The endpoint must stay up and fail closed, not error.
        body = self._get(None).json()
        assert body["enrolled"] is False
        assert body["banner_message"] is None
        assert body["limits"]["max_runs_per_tick"] == MAX_RUNS_PER_TEAM_PER_TICK
        assert body["limits"]["max_runs_per_day"] is None

    def test_banner_message_surfaced_from_payload(self) -> None:
        body = self._get(
            {"guaranteed_team_ids": [self.team.id], "scouts_banner_message": "Alpha: daily runs limited"}
        ).json()
        assert body["banner_message"] == "Alpha: daily runs limited"

    @parameterized.expand(
        [("unset", {}), ("blank", {"scouts_banner_message": "   "}), ("non_string", {"scouts_banner_message": 123})]
    )
    def test_banner_message_null_when_unset_blank_or_non_string(self, _name: str, extra: dict) -> None:
        body = self._get({"guaranteed_team_ids": [self.team.id], **extra}).json()
        assert body["banner_message"] is None

    def test_limits_unbounded_by_default(self) -> None:
        # No caps configured anywhere → day is uncapped and the per-tick cap falls back to the
        # code default; the UI should show "no daily limit" rather than a fabricated number.
        body = self._get({"guaranteed_team_ids": [self.team.id]}).json()
        assert body["limits"]["max_runs_per_day"] is None
        assert body["limits"]["runs_remaining_today"] is None
        assert body["limits"]["max_runs_per_tick"] == MAX_RUNS_PER_TEAM_PER_TICK

    def test_limits_resolved_from_default_team_config(self) -> None:
        body = self._get(
            {
                "guaranteed_team_ids": [self.team.id],
                "default_team_config": {"max_runs_per_day": 3, "max_runs_per_tick": 1},
            }
        ).json()
        assert body["limits"]["max_runs_per_day"] == 3
        assert body["limits"]["max_runs_per_tick"] == 1

    def test_per_team_config_overrides_default(self) -> None:
        body = self._get(
            {
                "guaranteed_team_ids": [self.team.id],
                "default_team_config": {"max_runs_per_day": 3},
                "team_configs": {str(self.team.id): {"max_runs_per_day": 50}},
            }
        ).json()
        assert body["limits"]["max_runs_per_day"] == 50

    def test_runs_today_and_remaining_count_recent_runs(self) -> None:
        _make_run(self.team)
        _make_run(self.team)
        body = self._get({"guaranteed_team_ids": [self.team.id], "default_team_config": {"max_runs_per_day": 5}}).json()
        assert body["limits"]["runs_today"] == 2
        assert body["limits"]["runs_remaining_today"] == 3

    def test_remaining_floors_at_zero_when_budget_spent(self) -> None:
        for _ in range(3):
            _make_run(self.team)
        body = self._get({"guaranteed_team_ids": [self.team.id], "default_team_config": {"max_runs_per_day": 1}}).json()
        assert body["limits"]["runs_today"] == 3
        assert body["limits"]["runs_remaining_today"] == 0

    def test_runs_today_does_not_count_other_teams(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        _make_run(other)
        _make_run(self.team)
        body = self._get({"guaranteed_team_ids": [self.team.id], "default_team_config": {"max_runs_per_day": 5}}).json()
        assert body["limits"]["runs_today"] == 1


# The gates themselves live in `run_gates`, shared with the workflow-triggered run path, so
# that's where they're patched; the view only maps their outcome onto DRF exceptions.
_QUOTA = "products.signals.backend.scout_harness.run_gates.self_driving_quota_gate"
_QUOTA_CAPTURE = "products.signals.backend.scout_harness.run_gates.capture_signal_report_quota_paused"
_UNDER_QUOTA = SelfDrivingQuotaGate(limited=False, enforced=False)
_DAILY_GATE = "products.signals.backend.scout_harness.run_gates.daily_report_limit_gate"
_FLAG = "products.signals.backend.scout_harness.run_gates._read_flag_payload"
_START = "products.signals.backend.temporal.agentic.scout_scheduler.start_manual_signals_scout_run"
_CONNECT = "products.signals.backend.scout_harness.views.sync_connect"
_WITHHELD = "products.signals.backend.scout_harness.views.withheld_skills_for_team"


class TestScoutHarnessConfigRunAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        # The run action requires a live backing skill; every dispatch case needs one present.
        LLMSkill.objects.create(team=self.team, name="signals-scout-foo", description="Foo scout.", body="...")
        # The manual run honors the same enrollment + daily-budget gates as the coordinator. Enroll
        # this team by default (no daily cap) so the dispatch cases reach the run path; the
        # enrollment/budget regression cases override this payload.
        flag = patch(_FLAG, return_value={"guaranteed_team_ids": [self.team.id]})
        flag.start()
        self.addCleanup(flag.stop)

    def _run_url(self, config_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/configs/{config_id}/run/"

    @parameterized.expand([("enabled", True), ("disabled", False)])
    def test_run_dispatches_and_returns_workflow_id(self, _name: str, enabled: bool) -> None:
        # Disabled scouts are dispatchable too (run-to-test before enabling) — that's the regression
        # guard for the "allow disabled" decision; a stray `enabled` gate would fail the disabled case.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo", enabled=enabled)
        with (
            patch(_QUOTA, return_value=_UNDER_QUOTA),
            patch(_CONNECT) as connect,
            patch(_START, return_value="wf-123") as start,
        ):
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == status.HTTP_202_ACCEPTED
        assert response.json() == {"skill_name": "signals-scout-foo", "workflow_id": "wf-123", "started": True}
        start.assert_called_once_with(
            connect.return_value, team_id=self.team.id, skill_name="signals-scout-foo", run_note=None
        )

    @parameterized.expand(
        [
            ("note", "Focus on the checkout regression.", "Focus on the checkout regression."),
            ("padded", "  Focus on the checkout regression.  ", "Focus on the checkout regression."),
            # Whitespace must not reach the prompt as a section saying someone left a note.
            ("blank", "   ", None),
        ]
    )
    def test_run_carries_a_one_off_note_to_the_dispatch(self, _name: str, note: str, expected: str | None) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        with (
            patch(_QUOTA, return_value=_UNDER_QUOTA),
            patch(_CONNECT) as connect,
            patch(_START, return_value="wf-123") as start,
        ):
            response = self.client.post(self._run_url(str(config.id)), data={"note": note}, format="json")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        start.assert_called_once_with(
            connect.return_value, team_id=self.team.id, skill_name="signals-scout-foo", run_note=expected
        )

    def test_run_with_oversized_note_returns_400_without_dispatching(self) -> None:
        # An unbounded note would crowd out the instructions it is meant to steer.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        with patch(_QUOTA, return_value=_UNDER_QUOTA), patch(_CONNECT), patch(_START) as start:
            response = self.client.post(
                self._run_url(str(config.id)), data={"note": "x" * (MAX_RUN_NOTE_CHARS + 1)}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        start.assert_not_called()

    def test_run_with_a_note_requires_skill_editor_access(self) -> None:
        # A note clears the scout-note RBAC bar; triggering a run without one stays on the config write.

        from products.access_control.backend.facade.user_access_control import UserAccessControl

        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        real_check = UserAccessControl.check_access_level_for_resource

        def deny_llm_skill(
            self_: UserAccessControl, resource: APIScopeObject, required_level: AccessControlLevel
        ) -> bool:
            return False if resource == "llm_skill" else real_check(self_, resource, required_level)

        with (
            patch.object(UserAccessControl, "check_access_level_for_resource", autospec=True) as mock_check,
            patch(_QUOTA, return_value=_UNDER_QUOTA),
            patch(_CONNECT),
            patch(_START, return_value="wf-123") as start,
        ):
            mock_check.side_effect = deny_llm_skill
            with_note = self.client.post(
                self._run_url(str(config.id)), data={"note": "focus on checkout"}, format="json"
            )
            assert with_note.status_code == status.HTTP_403_FORBIDDEN
            start.assert_not_called()

            plain = self.client.post(self._run_url(str(config.id)))
            assert plain.status_code == status.HTTP_202_ACCEPTED, plain.json()
            start.assert_called_once()

    @parameterized.expand(
        [
            # Steering a run with prose an agent reads verbatim is the skill-authoring capability.
            ("scout_scope_only", ["signal_scout:write"], status.HTTP_403_FORBIDDEN),
            ("both_scopes", ["signal_scout:write", "llm_skill:write"], status.HTTP_202_ACCEPTED),
        ]
    )
    def test_note_scope_requirements_for_api_keys(self, _name: str, scopes: list[str], expected: int) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw), scopes=scopes)
        self.client.logout()
        with (
            patch(_QUOTA, return_value=_UNDER_QUOTA),
            patch(_CONNECT),
            patch(_START, return_value="wf-123"),
        ):
            response = self.client.post(
                self._run_url(str(config.id)),
                data={"note": "focus on checkout"},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {raw}",
            )

        assert response.status_code == expected, response.content

    @parameterized.expand(
        [
            ("enforced", True, status.HTTP_429_TOO_MANY_REQUESTS, False),
            # Dark launch: the pause is reported, but the run still dispatches.
            ("dark_launch", False, status.HTTP_202_ACCEPTED, True),
        ]
    )
    def test_run_over_quota_reports_the_pause_and_blocks_only_when_enforced(
        self, _name: str, enforced: bool, expected_status: int, dispatches: bool
    ) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        gate = SelfDrivingQuotaGate(limited=True, enforced=enforced)
        with (
            patch(_QUOTA, return_value=gate),
            patch(_QUOTA_CAPTURE) as capture,
            patch(_CONNECT),
            patch(_START, return_value="wf-123") as start,
        ):
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == expected_status
        if not dispatches:
            assert response.json()["code"] == "quota_limited"
        assert start.called is dispatches
        # Without this the pause leaves no event trail: a rejected trigger never reaches the
        # activity that would otherwise report it.
        assert capture.call_args.kwargs["stage"] == "scout_run"
        assert capture.call_args.kwargs["enforced"] is enforced

    def test_run_over_daily_report_limit_returns_429_without_dispatching(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        with (
            patch(_QUOTA, return_value=_UNDER_QUOTA),
            patch(_DAILY_GATE, return_value=DailyReportLimitGate(limited=True, limit=2, reports_today=2)),
            patch(_START) as start,
        ):
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response.json()["code"] == "daily_report_limit"
        start.assert_not_called()

    def test_run_with_in_flight_run_returns_409_without_dispatching(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        _make_run(self.team, skill_name="signals-scout-foo")  # TaskRun IN_PROGRESS by default
        with patch(_QUOTA, return_value=_UNDER_QUOTA), patch(_START) as start:
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == status.HTTP_409_CONFLICT
        start.assert_not_called()

    def test_run_maps_workflow_already_started_race_to_409(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        race = WorkflowAlreadyStartedError("wf", "RunSignalsScoutWorkflow")
        with patch(_QUOTA, return_value=_UNDER_QUOTA), patch(_CONNECT), patch(_START, side_effect=race):
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == status.HTTP_409_CONFLICT

    def test_run_unknown_config_returns_404_without_dispatching(self) -> None:
        with patch(_QUOTA, return_value=_UNDER_QUOTA), patch(_START) as start:
            response = self.client.post(self._run_url("00000000-0000-0000-0000-000000000000"))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        start.assert_not_called()

    def test_run_withheld_scout_returns_404_without_dispatching(self) -> None:
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        with (
            patch(_WITHHELD, return_value={"signals-scout-foo"}),
            patch(_QUOTA, return_value=_UNDER_QUOTA),
            patch(_START) as start,
        ):
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        start.assert_not_called()

    def test_run_config_without_backing_skill_returns_404_without_dispatching(self) -> None:
        # A config can outlive its skill; dispatching would 202 then fail in the runner with no run
        # row to poll. Reject up front — guards the latest-non-deleted-skill check in `run`.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-orphan")
        with patch(_QUOTA, return_value=_UNDER_QUOTA), patch(_START) as start:
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        start.assert_not_called()

    def test_run_dispatches_when_only_in_flight_run_is_stale(self) -> None:
        # An orphan past the stale cutoff (crashed worker, never wrote a terminal status) must not
        # wedge the 409 fail-fast — otherwise a disabled scout, whose only run path is this endpoint,
        # could never recover. The dispatched run's own self-heal reaps it; the view must let it through.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        stale = _make_run(self.team, skill_name="signals-scout-foo")  # TaskRun IN_PROGRESS by default
        old = timezone.now() - timedelta(seconds=STALE_RUN_CUTOFF_S + 60)
        TaskRun = apps.get_model("tasks", "TaskRun")
        TaskRun.objects.filter(id=stale.task_run_id).update(created_at=old)
        with (
            patch(_QUOTA, return_value=_UNDER_QUOTA),
            patch(_CONNECT),
            patch(_START, return_value="wf-123") as start,
        ):
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == status.HTTP_202_ACCEPTED
        start.assert_called_once()

    def test_run_on_skipped_team_returns_403_without_dispatching(self) -> None:
        # `skip_team_ids` is the operator kill switch: the coordinator never schedules a skipped
        # team, so the manual trigger must refuse it too — otherwise any `signal_scout:write` caller
        # could run a scout an operator deliberately suppressed. Guards the enrollment check in `run`.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        with (
            patch(_FLAG, return_value={"guaranteed_team_ids": [self.team.id], "skip_team_ids": [self.team.id]}),
            patch(_QUOTA, return_value=_UNDER_QUOTA),
            patch(_START) as start,
        ):
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        start.assert_not_called()

    def test_run_over_daily_budget_returns_429_without_dispatching(self) -> None:
        # Manual runs count against the same per-team daily budget the coordinator enforces, so once
        # `max_runs_per_day` is spent the trigger is throttled instead of letting repeated manual runs
        # blow past the cap. One run already landed today and the cap is 1 → the next is refused.
        config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")
        TaskRun = apps.get_model("tasks", "TaskRun")
        _make_run(self.team, skill_name="signals-scout-foo", task_run_status=TaskRun.Status.COMPLETED)
        with (
            patch(
                _FLAG,
                return_value={"guaranteed_team_ids": [self.team.id], "default_team_config": {"max_runs_per_day": 1}},
            ),
            patch(_QUOTA, return_value=_UNDER_QUOTA),
            patch(_START) as start,
        ):
            response = self.client.post(self._run_url(str(config.id)))

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response.json()["code"] == "daily_run_budget"
        start.assert_not_called()


_TEAM_ROSTER = "products.signals.backend.report_generation.team_membership.get_github_team_roster"


def _membership(login: str, slug: str, *, is_maintainer: bool = False) -> GitHubTeamMembership:
    return GitHubTeamMembership(
        member_handle=login, team_slug=slug, team_name=slug.replace("-", " ").title(), is_maintainer=is_maintainer
    )


_CANCEL = "products.tasks.backend.facade.cancellation.cancel_task_run"


class TestScoutHarnessConfigStopAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.config = SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-foo")

    def _stop(self, config_id: str | None = None):
        return self.client.post(
            f"/api/projects/{self.team.id}/signals/scout/configs/{config_id or self.config.id}/stop/"
        )

    @parameterized.expand(
        [
            ("accepted", "accepted", status.HTTP_202_ACCEPTED),
            ("already_terminal", "already_terminal", status.HTTP_200_OK),
            ("workflow_unavailable", "unavailable", status.HTTP_503_SERVICE_UNAVAILABLE),
            ("not_cloud", "not_cloud", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_stop_cancels_the_lane_live_run(self, _name: str, outcome: str, expected_status: int) -> None:
        TaskRun = apps.get_model("tasks", "TaskRun")
        _make_run(self.team, skill_name="signals-scout-foo", task_run_status=TaskRun.Status.COMPLETED)
        _make_run(self.team, skill_name="signals-scout-bar")
        live = _make_run(self.team, skill_name="signals-scout-foo")

        with patch(_CANCEL, return_value=(outcome, None)) as cancel:
            response = self._stop()

        assert response.status_code == expected_status, response.content
        cancel.assert_called_once_with(
            live.task_run_id,
            live.task_run.task_id,
            self.team.id,
            source="scout_stop",
            requested_by_user_id=self.user.id,
            requested_by_distinct_id=self.user.distinct_id,
        )
        if expected_status < 300:
            assert response.json()["run_id"] == str(live.id)

    @parameterized.expand(
        [
            ("finished", {"task_run_status": "cancelled"}, False),
            ("stale", {}, True),
            ("trial", {"metadata": {"scout_trial": {"version": 1}}}, False),
            ("other_scout", {"skill_name": "signals-scout-bar"}, False),
        ]
    )
    def test_stop_without_a_live_run_returns_404_without_cancelling(
        self, _name: str, run_overrides: dict, stale: bool
    ) -> None:
        run = _make_run(self.team, **{"skill_name": "signals-scout-foo", **run_overrides})
        if stale:
            old = timezone.now() - timedelta(seconds=STALE_RUN_CUTOFF_S + 60)
            apps.get_model("tasks", "TaskRun").objects.filter(id=run.task_run_id).update(created_at=old)

        with patch(_CANCEL) as cancel:
            response = self._stop()

        assert response.status_code == status.HTTP_404_NOT_FOUND
        cancel.assert_not_called()

    @parameterized.expand(
        [
            ("unknown_config", "00000000-0000-0000-0000-000000000000", set()),
            ("withheld_scout", None, {"signals-scout-foo"}),
        ]
    )
    def test_stop_hidden_config_returns_404_without_cancelling(
        self, _name: str, config_id: str | None, withheld: set[str]
    ) -> None:
        _make_run(self.team, skill_name="signals-scout-foo")
        with patch(_WITHHELD, return_value=withheld), patch(_CANCEL) as cancel:
            response = self._stop(config_id)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        cancel.assert_not_called()


class TestScoutHarnessMembersAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        _authenticate_as_scout(self)

    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/members/"

    def _link_github(self, user: User, login: str) -> None:
        UserSocialAuth.objects.create(user=user, provider="github", uid=f"gh-{login}", extra_data={"login": login})

    @parameterized.expand([("signals_scout",), ("signals_research",)])
    def test_lists_project_members_with_resolved_github_login(self, scopes: PosthogMcpScopes) -> None:
        _authenticate_as_scout(self, scopes=scopes)
        # self.user has a GitHub identity (login lowercased on resolution); a second member has
        # none, so their `github_login` is null rather than dropping out of the roster.
        UserSocialAuth.objects.create(user=self.user, provider="github", uid="gh-self", extra_data={"login": "OctoCat"})
        User.objects.create_and_join(self.organization, "second@posthog.com", None, first_name="Sec")
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        by_email = {row["email"]: row for row in response.json()}
        assert by_email[self.user.email]["github_login"] == "octocat"
        assert by_email[self.user.email]["user_uuid"] == str(self.user.uuid)
        assert by_email["second@posthog.com"]["github_login"] is None

    @parameterized.expand(
        [
            # a single token matches an email / one name part …
            ("single_token", "alice", {"alice@posthog.com"}),
            # … and a full display name matches the concatenated first+last, not just one field —
            # the case a naive per-field filter misses (regression guard for the search predicate).
            ("full_display_name", "jane doe", {"jane@posthog.com"}),
        ]
    )
    def test_search_narrows_the_roster(self, _name: str, query: str, expected_emails: set[str]) -> None:
        # `search` is the bound on a large roster — it must filter to matching email/name so a scout
        # can pull just the owner instead of the whole directory. Case-insensitive substring.
        User.objects.create_and_join(self.organization, "alice@posthog.com", None, first_name="Alice")
        User.objects.create_and_join(self.organization, "jane@posthog.com", None, first_name="Jane", last_name="Doe")
        response = self.client.get(self._url(), data={"search": query})
        assert response.status_code == status.HTTP_200_OK
        emails = {row["email"] for row in response.json()}
        assert emails == expected_emails

    def test_does_not_leak_members_from_another_org(self) -> None:
        other_org = Organization.objects.create(name="Other Org")
        User.objects.create_and_join(other_org, "outsider@example.com", None)
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        emails = {row["email"] for row in response.json()}
        assert self.user.email in emails
        assert "outsider@example.com" not in emails

    def test_team_filter_returns_the_team_with_its_maintainers_first(self) -> None:
        # Routing input names a team while the artefact holds individuals, so the slug resolves to
        # people. Guards both halves: the filter dropping a non-member, and the maintainer split.
        self._link_github(self.user, "Plain")
        maintainer = User.objects.create_and_join(self.organization, "boss@posthog.com", None, first_name="Boss")
        self._link_github(maintainer, "boss")
        outsider = User.objects.create_and_join(self.organization, "other@posthog.com", None, first_name="Other")
        self._link_github(outsider, "other")
        roster = GitHubTeamRoster(
            memberships=(
                _membership("plain", "team-desktop"),
                _membership("boss", "team-desktop", is_maintainer=True),
                _membership("other", "team-signals"),
            ),
            synced=True,
        )

        with patch(_TEAM_ROSTER, return_value=roster):
            response = self.client.get(self._url(), data={"team": "@PostHog/Team-Desktop"})

        assert response.status_code == status.HTTP_200_OK, response.content
        rows = response.json()
        assert [row["email"] for row in rows] == ["boss@posthog.com", self.user.email]
        assert rows[0]["teams"] == [
            {"provider": "github", "slug": "team-desktop", "name": "Team Desktop", "is_maintainer": True}
        ]

    @parameterized.expand(
        [
            # Nothing synced, so a 200 with an empty list would read as "nobody is on that team".
            ("unsynced", GitHubTeamRoster(memberships=(), synced=False), "no synced team roster"),
            # Synced, but no rows under this slug. Teams sync one at a time, so it is not a missing team.
            (
                "slug_not_covered",
                GitHubTeamRoster(memberships=(_membership("someone", "team-signals"),), synced=True),
                "isn't synced here",
            ),
        ]
    )
    def test_team_filter_that_resolves_nothing_says_why(self, _name: str, roster, expected: str) -> None:
        with patch(_TEAM_ROSTER, return_value=roster):
            response = self.client.get(self._url(), data={"team": "team-desktop"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert expected in response.json()["detail"]

    def test_team_filter_reports_a_failed_roster_read_as_retryable(self) -> None:
        # A read failure and an unsynced project both resolve nothing, but the fixes differ. Telling
        # a scout to turn a sync on when the sync is already on sends it to change a correct setting,
        # and it caches that reason.
        with patch(_TEAM_ROSTER, side_effect=RuntimeError("warehouse down")):
            response = self.client.get(self._url(), data={"team": "team-desktop"})

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
        assert "Try the call again" in response.json()["detail"]

    def test_unfiltered_roster_survives_a_failing_membership_read(self) -> None:
        # Teams ride along on the member list, so a warehouse failure must not take the roster down.
        with patch(_TEAM_ROSTER, side_effect=RuntimeError("warehouse down")):
            response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [row["teams"] for row in response.json()] == [[]]

    @parameterized.expand([("session", None), ("public_read_token", "read_only")])
    def test_non_scout_auth_cannot_list_members(self, _name: str, scopes: PosthogMcpScopes | None) -> None:
        # The roster (member PII) is gated on the internal `signal_scout_internal` scope object, so neither
        # a logged-in session (the CSRF / PAK class) nor a public `read_only` MCP token — which carries no
        # internal scope — can reach it; only a sandbox scout token can. Guards the internal-vs-external
        # boundary: keeps member emails / logins off every user-grantable credential and the public catalog.
        if scopes is None:
            self.client.credentials()
            self.client.force_login(self.user)
        else:
            _authenticate_as_scout(self, scopes=scopes)
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_403_FORBIDDEN


class TestScoutCanonicalTeamGuardAPI(APIBaseTest):
    """Every scout surface that canonicalizes to the parent team must authorize against it.

    The scout models persist under the canonical (parent) team, so a request made through a child
    environment URL reads the parent's rows. A credential confined to the child alone passes the
    default team check (URL team == child) and would otherwise reach data it was never scoped to.
    """

    def setUp(self) -> None:
        super().setUp()
        self.env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")

    @parameterized.expand(
        [
            ("scratchpad", "scratchpad/"),
            ("project_profile", "project_profile/current/"),
            ("metadata", "metadata/current/"),
        ]
    )
    def test_child_scoped_api_key_cannot_read_parent_surface(self, _name: str, path: str) -> None:
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="child-scoped",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=["signal_scout:read"],
            scoped_teams=[self.env.id],
        )
        self.client.logout()

        response = self.client.get(
            f"/api/projects/{self.env.id}/signals/scout/{path}", HTTP_AUTHORIZATION=f"Bearer {raw}"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content

    def test_child_scoped_scout_token_cannot_read_parent_members(self) -> None:
        # The roster is member PII and only a sandbox token reaches it, so the child-scoped case
        # needs that token rather than a PAK — an internal scope is never on a user-grantable key.
        _authenticate_as_scout(self, team_id=self.env.id)

        response = self.client.get(f"/api/projects/{self.env.id}/signals/scout/members/")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content


class TestScoutRunDerivedMetadata(APIBaseTest):
    def _stamp(self, run: SignalScoutRun) -> dict:
        stamp_derived_metadata(run_id=run.id, team_id=self.team.id)
        run.refresh_from_db()
        return (run.metadata or {})[DERIVED_METADATA_KEY]

    def _make_report(self, *, title: str = "A finding", charts: list | None = None) -> SignalReport:
        return SignalReport.objects.create(team=self.team, title=title, charts=charts or [])

    def test_stamp_preserves_runner_stamped_keys(self) -> None:
        run = _make_run(self.team, metadata={"model": "some-model", "runtime_adapter": "some-adapter"})
        self._stamp(run)
        stamped = run.metadata or {}
        assert stamped["model"] == "some-model"
        assert stamped["runtime_adapter"] == "some-adapter"

    def test_stamp_writes_every_flag_so_absent_means_never_finalized(self) -> None:
        run = _make_run(self.team)
        assert set(self._stamp(run)) == {
            "has_emit_report",
            "has_edit_report",
            "has_self_improvement",
            "has_chart",
            "has_self_validation",
            "has_structured_output",
            "has_not_in_use_closeout",
        }

    @parameterized.expand(
        [
            ("authored", True, True),
            ("only_edited", False, False),
        ]
    )
    def test_report_derived_flags_only_count_authored_reports(self, _name: str, authored: bool, expected: bool) -> None:
        report = self._make_report(
            title="Scout self-improvement: signals-scout-general – noisy rule",
            charts=[{"chart_id": "c1", "title": "Trend", "query": "select 1"}],
        )
        ids = [str(report.id)]
        run = _make_run(
            self.team,
            emitted_report_ids=ids if authored else [],
            edited_report_ids=[] if authored else ids,
        )
        flags = self._stamp(run)
        assert flags["has_self_improvement"] is expected
        assert flags["has_chart"] is expected
        assert flags["has_emit_report"] is authored
        assert flags["has_edit_report"] is not authored

    @parameterized.expand(
        [
            ("closed_out_empty", {NOT_IN_USE_WRITES_KEY: 1}, {}, True),
            (
                "closed_out_but_emitted_a_report",
                {NOT_IN_USE_WRITES_KEY: 1},
                {"emitted_report_ids": [str(uuid4())]},
                False,
            ),
            (
                "closed_out_but_edited_a_report",
                {NOT_IN_USE_WRITES_KEY: 1},
                {"edited_report_ids": [str(uuid4())]},
                False,
            ),
            ("closed_out_but_emitted_a_finding", {NOT_IN_USE_WRITES_KEY: 1}, {"emitted_count": 1}, False),
            (
                "closed_out_but_recorded_structured_output",
                {NOT_IN_USE_WRITES_KEY: 1, STRUCTURED_OUTPUT_COUNT_KEY: 3},
                {},
                False,
            ),
            ("no_not_in_use_write", {}, {}, False),
        ]
    )
    def test_not_in_use_closeout_needs_the_write_and_no_output(
        self, _name: str, metadata: dict, output: dict, expected: bool
    ) -> None:
        run = _make_run(self.team, metadata=metadata, **output)
        assert self._stamp(run)["has_not_in_use_closeout"] is expected

    @parameterized.expand(
        [
            # An entry that predates the run and was written during it: the queue was worked.
            ("worked_existing_entry", timedelta(hours=-2), timedelta(minutes=1), True),
            ("existing_entry_untouched", timedelta(hours=-2), timedelta(hours=-1), False),
            # An entry this run created is an ordinary investigation recording a future probe,
            # not a validation pass. Both timestamps land inside the window, so only the
            # created-before-the-run guard separates the two.
            ("created_this_run", timedelta(minutes=1), timedelta(minutes=1), False),
        ]
    )
    def test_self_validation_counts_only_writes_to_a_queue_that_already_existed(
        self, _name: str, created_offset: timedelta, updated_offset: timedelta, expected: bool
    ) -> None:
        run = _make_run(self.team)
        entry = SignalScratchpad.objects.create(
            team=self.team,
            key=f"{FOLLOWUP_KEY_PREFIX}{run.skill_name}:checkout-errors",
            content="pending",
        )
        # Both columns are auto-managed, so a queryset update is the only way to place the row
        # relative to the run window.
        SignalScratchpad.all_teams.filter(pk=entry.pk).update(
            created_at=run.created_at + created_offset, updated_at=run.created_at + updated_offset
        )
        assert self._stamp(run)["has_self_validation"] is expected

    def test_self_validation_still_counts_a_followup_entry_that_has_expired(self) -> None:
        # The follow-up queue is read straight off the manager, deliberately unfiltered: this flag
        # records that the run did the work, and an entry lapsing afterwards doesn't undo that.
        # Routing this read through `search_scratchpad` would silently start dropping such runs.
        run = _make_run(self.team)
        entry = SignalScratchpad.objects.create(
            team=self.team,
            key=f"{FOLLOWUP_KEY_PREFIX}{run.skill_name}:checkout-errors",
            content="validated",
            expires_at=timezone.now() - timedelta(days=1),
        )
        SignalScratchpad.all_teams.filter(pk=entry.pk).update(
            created_at=run.created_at - timedelta(hours=2), updated_at=run.created_at + timedelta(minutes=1)
        )
        assert self._stamp(run)["has_self_validation"] is True

    def test_sibling_skills_queue_does_not_count(self) -> None:
        run = _make_run(self.team)
        entry = SignalScratchpad.objects.create(
            team=self.team,
            key=f"{FOLLOWUP_KEY_PREFIX}signals-scout-experiments:checkout-errors",
            content="pending",
        )
        SignalScratchpad.all_teams.filter(pk=entry.pk).update(created_at=run.created_at - timedelta(hours=2))
        assert self._stamp(run)["has_self_validation"] is False

    def test_self_validation_counts_a_run_that_wrote_a_report_check(self) -> None:
        # Writing a check *is* the validation being scheduled, unlike writing a queue entry, which
        # only asks a future run to do it. Keeping the same field name is deliberate: the flag means
        # "this run closed a loop", and scouts are moving from the queue onto checks.
        run = _make_run(self.team)
        report = SignalReport.objects.create(team=self.team, title="Checkout 500s")
        SignalReportCheck.objects.for_team(self.team.id).create(
            team=self.team,
            report=report,
            title="Checkout errors stay low",
            kind=SignalReportCheck.Kind.AGENT,
            config={"instructions": "Re-read the issue."},
            next_run_at=timezone.now() + timedelta(days=3),
            expires_at=timezone.now() + timedelta(days=30),
            task_id=run.task_run.task_id,
        )
        assert self._stamp(run)["has_self_validation"] is True

    def test_self_validation_counts_a_run_that_recorded_a_verdict(self) -> None:
        run = _make_run(self.team)
        report = SignalReport.objects.create(team=self.team, title="Checkout 500s")
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.CHECK_RESULT,
            content="{}",
            task_id=run.task_run.task_id,
        )
        assert self._stamp(run)["has_self_validation"] is True

    def test_another_runs_check_does_not_count(self) -> None:
        run = _make_run(self.team)
        other_run = _make_run(self.team)
        report = SignalReport.objects.create(team=self.team, title="Checkout 500s")
        SignalReportCheck.objects.for_team(self.team.id).create(
            team=self.team,
            report=report,
            title="Checkout errors stay low",
            kind=SignalReportCheck.Kind.AGENT,
            config={"instructions": "Re-read the issue."},
            next_run_at=timezone.now() + timedelta(days=3),
            expires_at=timezone.now() + timedelta(days=30),
            task_id=other_run.task_run.task_id,
        )
        assert self._stamp(run)["has_self_validation"] is False

    def test_derived_map_round_trips_as_an_object_not_a_string(self) -> None:
        # Guards the serializer field: a `DictField(child=CharField())` coerces the nested map to
        # its Python repr, which turns a queryable object into unparseable prose.
        run = _make_run(self.team, metadata={"model": "some-model"})
        self._stamp(run)
        response = self.client.get(f"/api/projects/{self.team.id}/signals/scout/runs/{run.id}/")
        assert response.status_code == status.HTTP_200_OK
        metadata = response.json()["metadata"]
        assert metadata["model"] == "some-model"
        assert metadata[DERIVED_METADATA_KEY]["has_emit_report"] is False


class TestSignalScoutSlackDestinationSerializerValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("both_channel_and_users", {"integration_id": 1, "channel": "C1|#alerts", "users": ["U0123ABC|@a"]}),
            ("not_a_member_id", {"integration_id": 1, "users": ["andy"]}),
            ("channel_id_in_users", {"integration_id": 1, "users": ["C0123ABC456|#alerts"]}),
            ("lowercase_member_id", {"integration_id": 1, "users": ["u0123abc456|@a"]}),
            ("too_many_users", {"integration_id": 1, "users": [f"U0{index}ABCDE|@u{index}" for index in range(6)]}),
        ]
    )
    def test_rejects_invalid_dm_destinations(self, _name: str, data: dict) -> None:
        serializer = SignalScoutSlackDestinationSerializer(data=data)
        assert not serializer.is_valid()

    def test_dedupes_users_by_member_id(self) -> None:
        serializer = SignalScoutSlackDestinationSerializer(
            data={"integration_id": 1, "users": ["U0123ABC|@a", "U0123ABC", "W0456DEF|@b"]}
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["users"] == ["U0123ABC|@a", "W0456DEF|@b"]


_LIGHTHOUSE_API_SETTINGS = {
    "LIGHTHOUSE_BROWSERLESS_URL": "https://browserless.example.com",
    "LIGHTHOUSE_BROWSERLESS_TOKEN": "secret-token",
    "SIGNALS_LIGHTHOUSE_ALLOWED_HOSTS": {"posthog.com"},
}

_LIGHTHOUSE_REPORT = {
    "data": {
        "lighthouseVersion": "13.4.1",
        "finalDisplayedUrl": "https://posthog.com/pricing",
        "categories": {"performance": {"score": 0.28}},
        "audits": {"largest-contentful-paint": {"numericValue": 4553.2}},
    }
}


# The endpoint's metering lives here rather than in the tool tests because the ordering under
# test — validate, then reserve under the row lock, then load the page — lives in the view.
class TestScoutHarnessLighthouseAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock_anti_ssrf_dns_lookup())
        # lighthouse-audit requires `signal_scout_internal:write` — session auth is rejected.
        _authenticate_as_scout(self)

    def _audit_url(self, run_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/scout/runs/{run_id}/lighthouse-audit/"

    def _post(self, run: SignalScoutRun, url: str = "https://posthog.com/pricing", **setting_overrides):
        response = MagicMock(status_code=200, content=b"{}")
        response.json.return_value = _LIGHTHOUSE_REPORT
        settings_used = {
            **_LIGHTHOUSE_API_SETTINGS,
            "SIGNALS_LIGHTHOUSE_TEAM_IDS": {self.team.id},
            **setting_overrides,
        }
        with self.settings(**settings_used):
            with patch(
                "products.signals.backend.scout_harness.tools.lighthouse.posthoganalytics.get_feature_flag_payload",
                return_value=None,
            ):
                with patch(
                    "products.signals.backend.scout_harness.tools.lighthouse.browserless_request", return_value=response
                ) as browserless:
                    return (
                        self.client.post(self._audit_url(str(run.id)), data={"url": url}, format="json"),
                        browserless,
                    )

    def _spent(self, run: SignalScoutRun) -> int:
        run.refresh_from_db()
        return (run.metadata or {}).get(RUN_AUDIT_COUNT_KEY, 0)

    def test_a_successful_audit_spends_exactly_one_slot(self) -> None:
        run = _make_run(self.team)

        response, browserless = self._post(run)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["audits_remaining"] == MAX_AUDITS_PER_RUN - 1
        assert self._spent(run) == 1
        assert browserless.call_count == 1

    @parameterized.expand(
        [
            ("off_allowlist_host", "https://example.com/pricing", {}),
            ("not_https", "http://posthog.com/pricing", {}),
            ("team_not_enabled", "https://posthog.com/pricing", {"SIGNALS_LIGHTHOUSE_TEAM_IDS": set()}),
        ]
    )
    def test_a_rejection_that_never_loads_a_page_costs_no_budget(self, _name: str, url: str, overrides: dict) -> None:
        # A scout that misread the host rule would otherwise burn all five slots on instant
        # round-trips and then be told it had spent them on audits.
        run = _make_run(self.team)

        response, browserless = self._post(run, url=url, **overrides)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        browserless.assert_not_called()
        assert self._spent(run) == 0
        # The remaining count rides in the message, so a scout can tell a rejection
        # (budget intact) from an exhausted budget.
        assert f"{MAX_AUDITS_PER_RUN} of {MAX_AUDITS_PER_RUN} audits still available" in response.json()["detail"]

    def test_the_per_run_cap_is_enforced_without_reaching_browserless(self) -> None:
        run = _make_run(self.team, metadata={RUN_AUDIT_COUNT_KEY: MAX_AUDITS_PER_RUN})

        response, browserless = self._post(run)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "0 still available" in response.json()["detail"]
        browserless.assert_not_called()

    def test_a_failed_page_load_still_spends_its_slot(self) -> None:
        # The runaway case the cap exists for is a scout retrying a page that cannot load.
        run = _make_run(self.team)
        broken = MagicMock(status_code=500, content=b"")
        broken.text = "upstream error"
        with self.settings(**_LIGHTHOUSE_API_SETTINGS, SIGNALS_LIGHTHOUSE_TEAM_IDS={self.team.id}):
            with patch(
                "products.signals.backend.scout_harness.tools.lighthouse.posthoganalytics.get_feature_flag_payload",
                return_value=None,
            ):
                with patch(
                    "products.signals.backend.scout_harness.tools.lighthouse.browserless_request", return_value=broken
                ):
                    response = self.client.post(
                        self._audit_url(str(run.id)),
                        data={"url": "https://posthog.com/pricing"},
                        format="json",
                    )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert self._spent(run) == 1

    def test_a_fleet_at_capacity_gives_the_slot_back(self) -> None:
        # The egress gate refuses before a browser starts, so five refusals must not read as five
        # audits — a busy fleet would otherwise empty a run's budget without measuring anything.
        run = _make_run(self.team)
        with self.settings(**_LIGHTHOUSE_API_SETTINGS, SIGNALS_LIGHTHOUSE_TEAM_IDS={self.team.id}):
            with patch(
                "products.signals.backend.scout_harness.tools.lighthouse.posthoganalytics.get_feature_flag_payload",
                return_value=None,
            ):
                with patch(
                    "products.signals.backend.scout_harness.tools.lighthouse.browserless_request",
                    side_effect=BrowserlessEgressBudgetExhausted("Browserless egress budget exhausted"),
                ):
                    response = self.client.post(
                        self._audit_url(str(run.id)),
                        data={"url": "https://posthog.com/pricing"},
                        format="json",
                    )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert self._spent(run) == 0
        assert f"{MAX_AUDITS_PER_RUN} of {MAX_AUDITS_PER_RUN} audits still available" in response.json()["detail"]

    def test_returns_501_when_the_deployment_has_no_browserless(self) -> None:
        run = _make_run(self.team)

        response, browserless = self._post(run, LIGHTHOUSE_BROWSERLESS_URL="")

        assert response.status_code == status.HTTP_501_NOT_IMPLEMENTED
        browserless.assert_not_called()
        assert self._spent(run) == 0

    def test_rejects_a_run_that_is_not_in_progress(self) -> None:
        TaskRun = apps.get_model("tasks", "TaskRun")
        run = _make_run(self.team, task_run_status=TaskRun.Status.COMPLETED)

        response, browserless = self._post(run)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        browserless.assert_not_called()

    def test_another_teams_run_is_not_auditable(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        run = _make_run(other_team)

        response, browserless = self._post(run)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        browserless.assert_not_called()

    def test_a_sandbox_token_may_only_spend_its_own_runs_budget(self) -> None:
        # Team scoping alone leaves the per-run cap in name only: a scout can list its siblings
        # and spend each one's five slots, and every slot is a real browser session. Both halves
        # matter — without the first, refusing everything would pass just as well.
        own_run = _make_run(self.team)
        sibling_run = _make_run(self.team)
        _authenticate_as_scout(self, sandbox_task_id=own_run.task_run.task_id)

        allowed, browserless_for_own = self._post(own_run)
        refused, browserless_for_sibling = self._post(sibling_run)

        assert allowed.status_code == status.HTTP_200_OK, allowed.json()
        assert browserless_for_own.call_count == 1
        assert self._spent(own_run) == 1

        assert refused.status_code == status.HTTP_404_NOT_FOUND
        browserless_for_sibling.assert_not_called()
        assert self._spent(sibling_run) == 0


class TestMonthlyUsageQuery(SimpleTestCase):
    @parameterized.expand(["2026-00", "2026-13", "2026-1", "0000-01", "9999-12", "2026-11-01", "2026-09"])
    def test_invalid_month(self, month: str) -> None:
        serializer = MonthlyUsageQuerySerializer(data={"month": month})
        assert not serializer.is_valid()
        assert "month" in serializer.errors


class TestScoutSpendOverview(APIBaseTest):
    @parameterized.expand(
        [
            (endpoint, scope, report_status)
            for endpoint in ("scouts", "sources", "report", "monthly", "monthly_query")
            for scope in ("signal_usage", "signal_scout", "task")
            for report_status in (
                [SignalReport.Status.POTENTIAL, SignalReport.Status.SUPPRESSED]
                if endpoint == "report"
                else [SignalReport.Status.POTENTIAL]
            )
        ]
    )
    def test_usage_requires_its_own_scope(self, endpoint: str, scope: str, report_status: str) -> None:
        report = SignalReport.objects.create(team=self.team, title="Synthetic report", status=report_status)
        path = {
            "scouts": "signals/spend/",
            "sources": "signals/source_spend/",
            "monthly": "signals/usage/",
            "monthly_query": "query/",
            "report": f"signals/reports/{report.id}/spend/",
        }[endpoint]
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="usage-read",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=[f"{scope}:read", "query:read"] if endpoint == "monthly_query" else [f"{scope}:read"],
            scoped_teams=[self.team.id],
        )
        self.client.logout()
        with patch("products.signals.backend.spend_reporting.execute_hogql_query") as query:
            query.return_value.results = []
            if endpoint == "monthly_query":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/{path}",
                    {"query": {"kind": "InboxUsageQuery", "dateRange": {"date_from": "-7d"}}},
                    format="json",
                    HTTP_AUTHORIZATION=f"Bearer {raw}",
                )
            else:
                response = self.client.get(f"/api/projects/{self.team.id}/{path}", HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert response.status_code == (200 if scope == "signal_usage" else 403), response.content

    @time_machine.travel("2026-12-15T12:00:00Z", tick=False)
    def test_monthly_scout_usage_counts_each_run_once_and_keeps_unsettled_separate(self) -> None:
        self.client.force_login(self.user)
        self.team.timezone = "America/Los_Angeles"
        self.team.save(update_fields=["timezone"])
        finalized_at = datetime(2026, 12, 1, tzinfo=UTC)
        report_ids = [str(uuid4()), str(uuid4())]
        first = _make_run(self.team, emitted_report_ids=report_ids)
        repeated = _make_run(self.team, emitted_report_ids=report_ids[:1])
        empty = _make_run(self.team, emitted_report_ids=[])
        pending = _make_run(self.team)
        untracked = _make_run(self.team)
        private = _make_run(self.team, metadata={"scout_trial": {"version": 1}})
        outside = _make_run(self.team)
        other_team = Team.objects.create(organization=self.organization)
        other = _make_run(other_team)
        for run, amount, completed in [
            (first, "12.1250", finalized_at),
            (repeated, "3.0000", finalized_at),
            (empty, "4.0000", finalized_at),
            (pending, "1.5000", None),
            (private, "999.0000", finalized_at),
            (outside, "999.0000", datetime(2027, 1, 1, tzinfo=UTC)),
            (other, "999.0000", finalized_at),
        ]:
            receipt = SignalSpend.objects.for_team(run.team_id).create(
                team_id=run.team_id,
                kind=SignalSpend.Kind.SCOUT_RUN,
                scout_run=run,
                task_run_id=run.task_run_id,
                spend=Decimal(amount),
                finalized_at=completed,
                billing_exempt=run == empty,
            )
            SignalSpend.objects.for_team(run.team_id).filter(id=receipt.id).update(
                created_at=datetime(2026, 12, 1, tzinfo=UTC)
            )
        SignalScoutRun.objects.for_team(self.team.id).filter(id=untracked.id).update(
            created_at=datetime(2026, 12, 1, tzinfo=UTC)
        )
        response = self.client.get(f"/api/projects/{self.team.id}/signals/usage/")
        assert response.status_code == 200, response.content
        data = response.json()
        assert data["period_start"] == "2026-12-01T00:00:00Z"
        assert data["period_end"] == "2027-01-01T00:00:00Z"
        assert data["total_credits"] == "19.1250"
        assert data["exempt_credits"] == "4.0000"
        assert data["unsettled_credits"] == "1.5000"
        assert data["untracked_scout_run_count"] == 1
        assert data["incomplete"] is True
        assert data["sources"] == []
        assert data["scouts"] == [
            {
                "scout_config_id": str(first.scout_config_id),
                "skill_name": first.skill_name,
                "display_name": first.skill_name,
                "total_credits": "19.1250",
                "exempt_credits": "4.0000",
                "run_count": 3,
                "reports_produced": 2,
                "incomplete": False,
            }
        ]
        assert Decimal(data["total_credits"]) * Decimal(data["pricing"]["usd_per_credit"]) == Decimal("0.191250")
        child = Team.objects.create(organization=self.organization, parent_team=self.team)
        child_response = self.client.get(f"/api/projects/{child.id}/signals/usage/")
        assert child_response.status_code == 200, child_response.content
        assert child_response.json()["project_id"] == self.team.id
        assert child_response.json()["total_credits"] == "19.1250"
        assert child_response.json()["scouts"] == data["scouts"]
        query_payload = {
            "query": {
                "kind": "InboxUsageQuery",
                "dateRange": {"date_from": "2026-12-01", "date_to": "2027-01-01", "explicitDate": True},
            }
        }
        query_response = self.client.post(f"/api/projects/{self.team.id}/query/", query_payload, format="json")
        assert query_response.status_code == 200, query_response.content
        assert query_response.json()["results"]["total_credits"] == data["total_credits"]
        assert query_response.json()["is_cached"] is True
        child_query = self.client.post(f"/api/projects/{child.id}/query/", query_payload, format="json")
        assert child_query.status_code == 400, child_query.content

        SignalSpend.objects.for_team(self.team.id).filter(scout_run=first).update(spend=Decimal("20.1250"))
        cached = self.client.get(f"/api/projects/{self.team.id}/signals/usage/").json()
        assert cached["total_credits"] == data["total_credits"]
        assert cached["as_of"] == data["as_of"]
        with time_machine.travel("2026-12-15T12:06:00Z", tick=False):
            refreshed = self.client.get(f"/api/projects/{self.team.id}/signals/usage/").json()
        assert refreshed["total_credits"] == "27.1250"
        with time_machine.travel("2027-01-02T12:00:00Z", tick=False):
            self.client.force_login(self.user)
            next_month_response = self.client.get(f"/api/projects/{self.team.id}/signals/usage/")
        assert next_month_response.status_code == 200, next_month_response.content
        next_month = next_month_response.json()
        assert next_month["period_start"] == "2027-01-01T00:00:00Z"
        assert next_month["total_credits"] == "999.0000"

    @parameterized.expand(
        [
            (
                "exact",
                {
                    "date_from": "2026-12-15T12:00:00+01:00",
                    "date_to": "2026-12-15T12:30:00+01:00",
                    "explicitDate": True,
                },
                "2026-12-15T11:00:00Z",
                "2026-12-15T11:30:00Z",
                "2.1250",
            ),
            (
                "exclusive_end",
                {"date_from": "2026-12-15T10:00:00Z", "date_to": "2026-12-15T11:00:00Z", "explicitDate": True},
                "2026-12-15T10:00:00Z",
                "2026-12-15T11:00:00Z",
                "0",
            ),
            (
                "relative",
                {"date_from": "-2h", "explicitDate": True},
                "2026-12-15T10:00:00Z",
                "2026-12-15T12:00:00Z",
                "2.1250",
            ),
            (
                "all",
                {"date_from": "all", "explicitDate": True},
                "2026-10-01T00:00:00Z",
                "2026-12-15T12:00:00Z",
                "2.1250",
            ),
            (
                "clipped_to_available_history",
                {"date_from": "2026-09-01", "explicitDate": True},
                "2026-10-01T00:00:00Z",
                "2026-12-15T12:00:00Z",
                "2.1250",
            ),
        ]
    )
    @time_machine.travel("2026-12-15T12:00:00Z", tick=False)
    def test_usage_query_date_range(
        self, _name: str, date_range: dict[str, str | bool], start: str, end: str, credits: str
    ) -> None:
        self.client.force_login(self.user)
        self.team.timezone = "America/Los_Angeles"
        self.team.save(update_fields=["timezone"])
        run = _make_run(self.team)
        receipt = SignalSpend.objects.for_team(self.team.id).create(
            team=self.team,
            kind=SignalSpend.Kind.SCOUT_RUN,
            scout_run=run,
            task_run_id=run.task_run_id,
            spend=Decimal("2.1250"),
            finalized_at=datetime(2026, 12, 15, 11, tzinfo=UTC),
        )
        SignalSpend.objects.for_team(self.team.id).filter(id=receipt.id).update(
            created_at=datetime(2026, 11, 1, tzinfo=UTC)
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/query/",
            {"query": {"kind": "InboxUsageQuery", "dateRange": date_range}},
            format="json",
        )
        assert response.status_code == 200, response.content
        data = response.json()["results"]
        assert data["period_start"] == start
        assert data["period_end"] == end
        assert data["total_credits"] == credits

    @parameterized.expand([("2026-11", "2026-12-01"), ("2026-12", "2027-01-01")])
    @time_machine.travel("2027-03-15T12:00:00Z", tick=False)
    def test_usage_rejects_expired_and_partially_expired_months(self, month: str, end: str) -> None:
        self.client.force_login(self.user)
        monthly = self.client.get(f"/api/projects/{self.team.id}/signals/usage/?month={month}")
        direct = self.client.post(
            f"/api/projects/{self.team.id}/query/",
            {
                "query": {
                    "kind": "InboxUsageQuery",
                    "dateRange": {"date_from": f"{month}-01", "date_to": end, "explicitDate": True},
                }
            },
            format="json",
        )
        for response in (monthly, direct):
            assert response.status_code == 400, response.content
            assert "Usage receipts expire after three calendar months" in response.json()["detail"]

    @time_machine.travel("2027-02-01T00:00:00Z", tick=False)
    def test_usage_rejects_expired_range_before_cache_lookup(self) -> None:
        self.client.force_login(self.user)
        path = f"/api/projects/{self.team.id}/signals/usage/?month=2026-11"
        response = self.client.get(path)
        assert response.status_code == 200, response.content
        assert Decimal(response.json()["total_credits"]) == 0
        assert response.json()["incomplete"] is False

        with time_machine.travel("2027-02-01T00:00:01Z", tick=False):
            expired = self.client.get(path)
            retained = self.client.get(f"/api/projects/{self.team.id}/signals/usage/?month=2026-12")
        assert expired.status_code == 400, expired.content
        assert "Usage receipts expire after three calendar months" in expired.json()["detail"]
        assert retained.status_code == 200, retained.content
        assert Decimal(retained.json()["total_credits"]) == 0

    @parameterized.expand(["2026-13", "2026-09"])
    def test_monthly_usage_rejects_invalid_month(self, month: str) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/signals/usage/?month={month}")
        assert response.status_code == 400

    @parameterized.expand([False, True])
    def test_spend_is_team_scoped_and_excludes_private_and_old_runs(self, child_environment: bool) -> None:
        run = _make_run(self.team)
        _make_run(self.team)
        second_tracked = _make_run(self.team)
        another_scout = _make_run(self.team, skill_name="signals-scout-errors")
        private = _make_run(self.team, metadata={"scout_trial": {"version": 1}})
        old = _make_run(self.team)
        SignalScoutRun.objects.for_team(self.team.id).filter(id=old.id).update(
            created_at=timezone.now() - timedelta(days=40)
        )
        other_team = Team.objects.create(organization=self.organization)
        other = _make_run(other_team)
        for row, amount in [
            (run, 125.25),
            (second_tracked, 74.75),
            (another_scout, 0.375),
            (private, 999),
            (old, 999),
            (other, 999),
        ]:
            SignalSpend.objects.for_team(row.team_id).create(
                team_id=row.team_id,
                scout_run=row,
                task_run_id=row.task_run_id,
                kind="scout_run",
                spend=amount,
                finalized_at=timezone.now(),
            )
        url_team = (
            Team.objects.create(organization=self.organization, parent_team=self.team)
            if child_environment
            else self.team
        )
        response = self.client.get(f"/api/projects/{url_team.id}/signals/spend/")
        assert response.status_code == 200, response.content
        assert response.json()["scout_spend"] == {"total_spend": 200.375, "incomplete": True}
        assert response.json()["scouts"] == [
            {
                "skill_name": "signals-scout-errors",
                "spend": {"total_spend": 0.375, "incomplete": False},
                "average_spend": 0.375,
            },
            {
                "skill_name": "signals-scout-general",
                "spend": {"total_spend": 200, "incomplete": True},
                "average_spend": 100,
            },
        ]
        with self.assertNumQueries(0):
            cached = SpendReporting(self.team).scouts()
        assert cached.scout_spend.total_spend == 200.375

    @parameterized.expand(["spend", "usage"])
    def test_child_scoped_api_key_cannot_read_parent_spend(self, endpoint: str) -> None:
        child = Team.objects.create(organization=self.organization, parent_team=self.team, name="Child")
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="child-scoped",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=["signal_usage:read"],
            scoped_teams=[child.id],
        )
        self.client.logout()

        response = self.client.get(f"/api/projects/{child.id}/signals/{endpoint}/", HTTP_AUTHORIZATION=f"Bearer {raw}")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand([("empty", False, 0), ("untracked", True, None)])
    def test_total_without_receipts(self, _name: str, has_run: bool, expected: float | None) -> None:
        if has_run:
            _make_run(self.team)
        response = self.client.get(f"/api/projects/{self.team.id}/signals/spend/")
        assert response.status_code == 200, response.content
        assert response.json()["scout_spend"] == {"total_spend": expected, "incomplete": has_run}
