from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import uuid4

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.db import transaction
from django.utils import timezone as django_timezone

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, Throttled
from temporalio.service import RPCError, RPCStatusCode

from posthog.exceptions import QuotaLimitExceeded
from posthog.models import Integration, User
from posthog.models.user_integration import UserIntegration
from posthog.temporal.oauth import PosthogMcpScopes

from products.signals.backend.facade.testing import claim_trial
from products.signals.backend.models import SignalReport
from products.signals.backend.task_run_artefacts import record_report_task
from products.tasks.backend.constants import DEFAULT_SANDBOX_WORKING_DIR
from products.tasks.backend.facade import (
    access as tasks_access,
    api as facade,
    cancellation as cancellation_facade,
    contracts,
)
from products.tasks.backend.facade.profiles import get_task_profile
from products.tasks.backend.logic.services.agent_command import CommandResult
from products.tasks.backend.logic.services.staged_artifacts import (
    build_task_artifact_entry,
    build_task_staged_artifact_cache_key,
)
from products.tasks.backend.logic.services.warm import ActiveSessionCaps, SandboxWarmer, WarmResult
from products.tasks.backend.models import (
    SandboxCustomImage,
    SandboxEnvironment,
    SandboxSession,
    Task,
    TaskClientProvenance,
    TaskRun,
)
from products.tasks.backend.redis import get_tasks_cache
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY
from products.tasks.backend.task_profiles import USER

FACADE = "products.tasks.backend.facade.api"


def _artifact_entry(artifact_id: str) -> dict[str, Any]:
    return build_task_artifact_entry(
        artifact_id=artifact_id,
        name="millie.zip",
        artifact_type="skill_bundle",
        source="user_attachment",
        size=128,
        content_type="application/zip",
        storage_path=f"tasks/artifacts/{artifact_id}/millie.zip",
        metadata={
            "skill_name": "millie",
            "skill_source": "user",
            "content_sha256": "a" * 64,
            "bundle_format": "zip",
            "schema_version": 1,
        },
    )


WARM_SRC = "products.tasks.backend.logic.services.warm.SandboxWarmer"
TITLE_SRC = "products.tasks.backend.logic.services.title_generator"


def _allow_desktop_access(test_case: APIBaseTest) -> None:
    access_patcher = patch(
        "products.tasks.backend.logic.services.code_usage_gate.get_desktop_access_decision",
        return_value=tasks_access.DesktopAccessDecision.ALLOWED,
    )
    access_patcher.start()
    test_case.addCleanup(access_patcher.stop)


def _allow_posthog_ai_access(test_case: APIBaseTest) -> None:
    for module in ("logic.services.code_usage_gate", "logic.services.warm", "facade.access"):
        access_patcher = patch(
            f"products.tasks.backend.{module}.get_posthog_ai_access_decision",
            return_value=tasks_access.PostHogAIAccessDecision.GRANDFATHERED,
        )
        access_patcher.start()
        test_case.addCleanup(access_patcher.stop)


class TestWarmTaskSandbox(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.integration = Integration.objects.create(team=self.team, kind="github", config={})
        # The warm endpoint gates on Desktop and PostHog AI access; these tests cover warm forwarding, not the gates.
        _allow_desktop_access(self)
        _allow_posthog_ai_access(self)

    def _warm(self, **overrides):
        kwargs: dict[str, Any] = {
            "team_id": self.team.id,
            "user_id": self.user.id,
            "repository": "posthog/posthog",
            "github_integration_id": self.integration.id,
            "branch": "main",
            "profile": USER,
        }
        kwargs.update(overrides)
        return facade.warm_task_sandbox(**kwargs)

    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    def test_warm_endpoint_forwards_sandbox_selection(self, mock_warm, _mock_warm_enabled):
        sandbox_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Custom environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )
        custom_image = SandboxCustomImage.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name="Custom image",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="custom-image:v1",
        )
        mock_warm.return_value = None

        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {
                "repository": "posthog/posthog",
                "github_integration": self.integration.id,
                "branch": "main",
                "sandbox_environment_id": str(sandbox_environment.id),
                "custom_image_id": str(custom_image.id),
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        assert mock_warm.call_args.kwargs["sandbox_environment_id"] == sandbox_environment.id
        assert mock_warm.call_args.kwargs["custom_image_id"] == custom_image.id

    @parameterized.expand(
        [
            ("posthog_ai_warms_without_a_warm_flag", facade.TaskOriginProduct.POSTHOG_AI, False, True),
            ("code_app_stays_gated_when_off", facade.TaskOriginProduct.USER_CREATED, False, False),
            ("code_app_warms_when_on", facade.TaskOriginProduct.USER_CREATED, True, True),
        ]
    )
    def test_origin_product_decides_whether_a_flag_gates_warming(
        self, _name: str, origin_product: str, flag_enabled: bool, should_warm: bool
    ):
        with (
            patch("products.tasks.backend.facade.api.warm_task_sandbox") as mock_warm,
            patch(
                "products.tasks.backend.presentation.views.api.posthoganalytics.feature_enabled",
                return_value=flag_enabled,
            ),
        ):
            mock_warm.return_value = None
            response = self.client.post(
                "/api/projects/@current/tasks/warm/",
                {
                    "repository": "posthog/posthog",
                    "github_integration": self.integration.id,
                    "branch": "main",
                    "origin_product": origin_product,
                },
                format="json",
            )

        assert response.status_code == 200, response.content
        assert mock_warm.called is should_warm

    @parameterized.expand(
        [
            ("default_origin", {}, "user"),
            ("code_app", {"origin_product": "user_created"}, "user"),
            ("posthog_ai", {"origin_product": "posthog_ai"}, "posthog_ai"),
            ("signal_report", {"origin_product": "signal_report"}, "signals.inbox"),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox", return_value=None)
    def test_warm_endpoint_warms_under_the_public_profile_of_the_origin(
        self, _name: str, origin: dict[str, str], profile_key: str, mock_warm, _mock_warm_enabled
    ):
        mock_warm.return_value = contracts.WarmTaskDTO(task_id=uuid4(), run_id=uuid4())
        selection = {"repository": "posthog/posthog", "github_integration": self.integration.id, "branch": "main"}
        if origin.get("origin_product") == "signal_report":
            origin = {**origin, "signal_report": str(SignalReport.objects.create(team=self.team).id)}
            selection = {}
        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {**selection, **origin},
            format="json",
        )

        assert response.status_code == 200, response.content
        assert mock_warm.call_args.kwargs["profile"].key == profile_key
        assert response.json()["permission_mode_mutable"] is (profile_key in ("user", "posthog_ai"))

    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    def test_warm_endpoint_does_not_warm_an_origin_without_a_public_profile(self, mock_warm, _mock_warm_enabled):
        with patch("products.tasks.backend.presentation.views.api.public_profile_for_origin", return_value=None):
            response = self.client.post(
                "/api/projects/@current/tasks/warm/",
                {"repository": "posthog/posthog", "github_integration": self.integration.id, "branch": "main"},
                format="json",
            )

        assert response.status_code == 200, response.content
        mock_warm.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_resume_sandbox")
    def test_resume_warm_endpoint_forwards_terminal_run_selection(self, mock_warm, _mock_warm_enabled):
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user,
        )
        terminal = task.create_run(mode="interactive")
        terminal.status = TaskRun.Status.CANCELLED
        terminal.save(update_fields=["status"])
        mock_warm.return_value = contracts.WarmTaskDTO(task_id=task.id, run_id=terminal.id)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/warm/",
            {
                "resume_from_run_id": str(terminal.id),
                "runtime_adapter": "claude",
                "model": "claude-sonnet-5",
                "reasoning_effort": "high",
                "initial_permission_mode": "plan",
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        mock_warm.assert_called_once_with(
            str(task.id),
            self.team.id,
            self.user.id,
            resume_from_run_id=terminal.id,
            runtime_adapter="claude",
            model="claude-sonnet-5",
            reasoning_effort="high",
            initial_permission_mode="plan",
        )

    @parameterized.expand(
        [
            ("without_integration", False),
            # The PostHog AI composer sends the team's integration even with no repo picked.
            ("with_integration", True),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    def test_warm_endpoint_accepts_repo_less_request(self, _name, with_integration, mock_warm, _mock_warm_enabled):
        mock_warm.return_value = None
        integration_id = self.integration.id if with_integration else None

        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {"repository": None, "github_integration": integration_id, "branch": None},
            format="json",
        )

        assert response.status_code == 200, response.content
        assert mock_warm.call_args.kwargs["repository"] is None
        assert mock_warm.call_args.kwargs["github_integration_id"] == integration_id

    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    def test_warm_endpoint_rejects_repository_without_integration(self, mock_warm, _mock_warm_enabled):
        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {"repository": "posthog/posthog", "github_integration": None, "branch": "main"},
            format="json",
        )

        assert response.status_code == 400, response.content
        mock_warm.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    def test_warm_endpoint_rejects_duplicate_repositories(self, _mock_warm_enabled):
        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {
                "repositories": ["PostHog/PostHog", "posthog/posthog"],
                "github_integration": self.integration.id,
            },
            format="json",
        )

        assert response.status_code == 400
        assert b"Repositories must be unique" in response.content

    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    def test_warm_endpoint_limits_repository_clone_budget(self, _mock_warm_enabled):
        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {
                "repositories": ["posthog/one", "posthog/two", "posthog/three", "posthog/four"],
                "github_integration": self.integration.id,
            },
            format="json",
        )

        assert response.status_code == 400

    @parameterized.expand(
        [
            (
                "claude_rejects_codex_mode",
                "claude",
                "claude-opus-4-6",
                "full-access",
            ),
            (
                "codex_rejects_claude_mode",
                "codex",
                "gpt-5.4",
                "bypassPermissions",
            ),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    def test_warm_endpoint_rejects_mismatched_permission_mode(
        self,
        _case_name,
        runtime_adapter,
        model,
        initial_permission_mode,
        mock_warm,
        _mock_warm_enabled,
    ):
        # The mode is fixed when the sandbox boots, so a pair the run request would reject must not
        # reach one here either — the submit that follows would be rejected against a booted sandbox.
        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {
                "repository": "posthog/posthog",
                "github_integration": self.integration.id,
                "branch": "main",
                "runtime_adapter": runtime_adapter,
                "model": model,
                "initial_permission_mode": initial_permission_mode,
            },
            format="json",
        )

        assert response.status_code == 400, response.content
        assert response.json()["attr"] == "initial_permission_mode"
        mock_warm.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    def test_warm_endpoint_accepts_a_mode_without_a_runtime(self, mock_warm, _mock_warm_enabled):
        # A composer whose selection is untouched states the launch mode but pins no runtime, leaving
        # the triple to the stored default. Requiring the adapter alongside the mode would 400 every
        # one of those warms, so no default-selection submit could ever land on a warm sandbox.
        mock_warm.return_value = None

        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {
                "repository": "posthog/posthog",
                "github_integration": self.integration.id,
                "branch": "main",
                "initial_permission_mode": "plan",
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        assert mock_warm.call_args.kwargs["initial_permission_mode"] == "plan"
        assert mock_warm.call_args.kwargs["runtime_adapter"] is None

    def test_provisions_selected_sandbox_environment_and_custom_image(self):
        sandbox_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Custom environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )
        custom_image = SandboxCustomImage.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name="Custom image",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="custom-image:v1",
        )

        def fake_warm(self_warmer, **kwargs):
            run = self_warmer.task.create_run(mode="interactive", extra_state=kwargs["extra_state"])
            return WarmResult(run=run, just_created=True)

        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm):
            result = self._warm(
                sandbox_environment_id=sandbox_environment.id,
                custom_image_id=custom_image.id,
            )

        assert result is not None
        run = TaskRun.objects.get(id=result.run_id)
        assert run.state["sandbox_environment_id"] == str(sandbox_environment.id)
        assert run.state["custom_image_id"] == str(custom_image.id)
        assert "use_modal_network_allowlist" not in run.state

    def test_births_draft_task_and_returns_warm_dto(self):
        def fake_warm(self_warmer, **kwargs):
            run = self_warmer.task.create_run(mode="interactive", extra_state={"await_user_message": True})
            return WarmResult(run=run, just_created=True)

        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm):
            result = self._warm()

        assert isinstance(result, contracts.WarmTaskDTO)
        task = Task.objects.get(id=result.task_id)
        assert task.origin_product == Task.OriginProduct.USER_CREATED
        assert task.profile == "user"
        assert task.created_by_id == self.user.id
        assert task.repository == "posthog/posthog"
        assert task.github_integration_id == self.integration.id
        assert task.description == ""
        assert task.runs.filter(id=result.run_id).exists()

    @parameterized.expand(
        [
            ("without_integration", False),
            ("with_integration", True),
        ]
    )
    def test_births_repo_less_draft_and_returns_warm_dto(self, _name, with_integration):
        def fake_warm(self_warmer, **kwargs):
            run = self_warmer.task.create_run(mode="interactive", extra_state={"await_user_message": True})
            return WarmResult(run=run, just_created=True)

        integration_id = self.integration.id if with_integration else None
        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm):
            result = self._warm(repository=None, github_integration_id=integration_id, branch=None)

        assert result is not None
        task = Task.objects.get(id=result.task_id)
        assert task.repository is None
        assert task.github_integration_id == integration_id

    @parameterized.expand(
        [
            ("posthog_ai_connected", True, "user"),
            ("posthog_ai_without_personal_github", False, "bot"),
        ]
    )
    def test_repo_less_warm_stamps_authorship_from_the_creators_personal_github(self, _name, connected, expected_mode):
        user_integration = (
            UserIntegration.objects.create(
                user=self.user,
                kind=UserIntegration.IntegrationKind.GITHUB,
                integration_id="install-1",
                config={},
                sensitive_config={"user_access_token": "at", "user_refresh_token": "rt"},
            )
            if connected
            else None
        )

        def fake_warm(self_warmer, **kwargs):
            run = self_warmer.task.create_run(
                mode="interactive", extra_state={**kwargs["extra_state"], "await_user_message": True}
            )
            return WarmResult(run=run, just_created=True)

        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm):
            result = self._warm(
                repository=None, github_integration_id=None, branch=None, profile=get_task_profile("posthog_ai")
            )

        assert result is not None
        task = Task.objects.get(id=result.task_id)
        assert task.github_integration_id is None
        assert task.github_user_integration == user_integration
        assert TaskRun.objects.get(id=result.run_id).state["pr_authorship_mode"] == expected_mode

    @parameterized.expand(
        [
            ("entitled_caller_carries_the_team_credential", True),
            ("refused_caller_stays_credential_less", False),
        ]
    )
    def test_births_repo_less_report_discussion_draft_without_consuming_the_report_cap(self, _name, entitled):
        from products.signals.backend.models import SignalReport, SignalTeamConfig

        report = SignalReport.objects.create(team=self.team)
        default_image = SandboxCustomImage.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name="Implementation image",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="implementation-image:v1",
        )
        SignalTeamConfig.objects.create(team=self.team, implementation_custom_image_id=default_image.id)
        captured: dict[str, Any] = {}

        def fake_warm(self_warmer, **kwargs):
            captured.update(kwargs)
            run = self_warmer.task.create_run(
                mode="interactive", extra_state={**kwargs["extra_state"], "await_user_message": True}
            )
            return WarmResult(run=run, just_created=True)

        report_kwargs: dict[str, Any] = {
            "repository": None,
            "github_integration_id": None,
            "branch": None,
            "profile": get_task_profile("signals.inbox"),
            "signal_report_id": report.id,
            "code_access_allowed": entitled,
        }
        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm):
            result = self._warm(**report_kwargs)
            again = self._warm(**report_kwargs)

        assert result is not None
        task = Task.objects.get(id=result.task_id)
        assert task.origin_product == Task.OriginProduct.SIGNAL_REPORT
        assert task.profile == "signals.inbox"
        assert str(task.signal_report_id) == str(report.id)
        assert task.repository is None
        assert task.repositories == []
        assert task.github_integration_id == (self.integration.id if entitled else None)
        assert captured["extra_state"]["run_source"] == "signal_report"
        assert captured["extra_state"]["signal_report_id"] == str(report.id)
        assert captured["extra_state"].get("custom_image_id") == (str(default_image.id) if entitled else None)
        assert (
            SignalReport.associated_task_runs(report_id=str(report.id), team_id=self.team.id, product="signals") == []
        )
        assert again is not None
        assert again.run_id == result.run_id

    @parameterized.expand(
        [
            ("entitled", tasks_access.DesktopAccessDecision.ALLOWED, True),
            ("refused", tasks_access.DesktopAccessDecision.STARTUP_PLAN, False),
        ]
    )
    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    def test_warm_endpoint_forwards_the_report_and_the_desktop_gate_outcome(self, _name, decision, entitled, mock_warm):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        mock_warm.return_value = None

        with patch(
            "products.tasks.backend.logic.services.code_usage_gate.get_desktop_access_decision",
            return_value=decision,
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/warm/",
                {"origin_product": "signal_report", "signal_report": str(report.id), "branch": None},
                format="json",
            )

        assert response.status_code == 200, response.content
        kwargs = mock_warm.call_args.kwargs
        assert kwargs["signal_report_id"] == report.id
        assert kwargs["code_access_allowed"] is entitled
        assert kwargs["repository"] is None
        assert kwargs["github_integration_id"] is None

    @parameterized.expand(
        [
            ("report_origin_without_report", {"origin_product": "signal_report"}, "signal_report"),
            ("report_without_report_origin", {"signal_report": "<report>"}, "signal_report"),
            (
                "report_origin_with_client_repository",
                {
                    "origin_product": "signal_report",
                    "signal_report": "<report>",
                    "repository": "posthog/posthog",
                    "github_integration": "<integration>",
                },
                "repository",
            ),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    def test_warm_endpoint_rejects_malformed_report_shapes(self, _name, body, attr, mock_warm, _mock_warm_enabled):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        placeholders = {"<report>": str(report.id), "<integration>": self.integration.id}
        payload = {key: placeholders.get(value, value) for key, value in body.items()}

        response = self.client.post("/api/projects/@current/tasks/warm/", payload, format="json")

        assert response.status_code == 400, response.content
        assert response.json()["attr"] == attr
        mock_warm.assert_not_called()

    @parameterized.expand([("origin_only", {}), ("with_a_stray_profile", {"profile": "user"})])
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox", return_value=None)
    def test_warm_endpoint_throttles_report_warms_in_their_own_bucket(
        self, _name, extra_body, _mock_warm, _mock_warm_enabled
    ):
        from django.core.cache import cache

        from products.signals.backend.models import SignalReport
        from products.tasks.backend.presentation.views.api import SignalReportTaskWarmBurstThrottle

        cache.clear()
        reports = [SignalReport.objects.create(team=self.team) for _ in range(2)]

        def warm(report):
            return self.client.post(
                "/api/projects/@current/tasks/warm/",
                {"origin_product": "signal_report", "signal_report": str(report.id), "branch": None, **extra_body},
                format="json",
            )

        with patch.object(SignalReportTaskWarmBurstThrottle, "rate", "1/day"):
            assert warm(reports[0]).status_code == 200
            assert warm(reports[1]).status_code == 429
            other_origin = self.client.post(
                "/api/projects/@current/tasks/warm/",
                {"repository": "posthog/posthog", "github_integration": self.integration.id, "branch": "main"},
                format="json",
            )
            assert other_origin.status_code == 200, other_origin.content
            create = self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "title": "Discuss report",
                    "description": "From a signal report",
                    "origin_product": "signal_report",
                    "signal_report": str(reports[0].id),
                    "signal_report_task_relationship": "discussion",
                },
                format="json",
            )
            assert create.status_code == 201, create.content

    def test_births_multi_repository_draft(self):
        def fake_warm(self_warmer, **kwargs):
            run = self_warmer.task.create_run(mode="interactive", extra_state={"await_user_message": True})
            return WarmResult(run=run, just_created=True)

        repositories = ["posthog/posthog", "posthog/posthog-js"]
        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm):
            result = self._warm(repositories=repositories)

        assert result is not None
        task = Task.objects.get(id=result.task_id)
        run = TaskRun.objects.get(id=result.run_id)
        assert task.repository == repositories[0]
        assert task.repositories == repositories
        assert run.state["repositories"] == repositories

    def test_returns_none_and_soft_deletes_draft_when_capped(self):
        with patch(f"{WARM_SRC}.warm", side_effect=Throttled()):
            result = self._warm()

        assert result is None
        task = Task.objects.get(team=self.team)
        assert task.deleted is True

    def test_returns_none_when_quota_exceeded(self):
        with patch(f"{WARM_SRC}.warm", side_effect=QuotaLimitExceeded("over")):
            result = self._warm()
        assert result is None
        assert Task.objects.get(team=self.team).deleted is True

    def test_returns_none_when_product_not_enabled(self):
        with patch(f"{WARM_SRC}.warm", side_effect=PermissionDenied()):
            result = self._warm()
        assert result is None
        assert Task.objects.get(team=self.team).deleted is True

    def test_returns_none_when_github_integration_missing(self):
        with patch(f"{WARM_SRC}.warm") as m_warm:
            result = self._warm(github_integration_id=self.integration.id + 9999)
        assert result is None
        m_warm.assert_not_called()
        assert not Task.objects.filter(team=self.team).exists()

    def test_dedups_an_existing_idling_warm_for_the_same_selection(self):
        def fake_warm(self_warmer, **kwargs):
            run = self_warmer.task.create_run(
                mode="interactive", extra_state={"await_user_message": True, "branch": "main"}, branch="main"
            )
            return WarmResult(run=run, just_created=True)

        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm) as m_warm:
            first = self._warm()
            second = self._warm()

        assert first is not None and second is not None
        assert second.run_id == first.run_id
        assert second.task_id == first.task_id
        m_warm.assert_called_once()
        assert Task.objects.filter(team=self.team, deleted=False).count() == 1

    def test_dedups_when_only_reasoning_effort_changes(self):
        def fake_warm(self_warmer, **kwargs):
            state = {"await_user_message": True, **kwargs["extra_state"]}
            run = self_warmer.task.create_run(mode="interactive", extra_state=state, branch=state.get("branch"))
            return WarmResult(run=run, just_created=True)

        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm) as mock_warm:
            first = self._warm(runtime_adapter="codex", model="gpt-5.6-sol", reasoning_effort="high")
            second = self._warm(runtime_adapter="codex", model="gpt-5.6-sol", reasoning_effort="xhigh")

        assert first is not None and second is not None
        assert second.run_id == first.run_id
        mock_warm.assert_called_once()

    def test_does_not_reuse_warm_run_after_environment_access_is_revoked(self):
        other_user = User.objects.create_and_join(self.organization, "other-warm-owner@posthog.com", None)
        sandbox_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=other_user,
            name="Shared environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
            private=False,
        )

        def fake_warm(self_warmer, **kwargs):
            state = kwargs["extra_state"]
            run = self_warmer.task.create_run(mode="interactive", extra_state=state, branch=state.get("branch"))
            return WarmResult(run=run, just_created=True)

        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm) as mock_warm:
            first = self._warm(sandbox_environment_id=sandbox_environment.id)
            sandbox_environment.private = True
            sandbox_environment.save(update_fields=["private", "updated_at"])
            second = self._warm(sandbox_environment_id=sandbox_environment.id)

        assert first is not None
        assert second is None
        mock_warm.assert_called_once()

    def test_does_not_dedup_across_different_sandbox_environments(self):
        first_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="First environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )
        second_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Second environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )

        def fake_warm(self_warmer, **kwargs):
            state = kwargs["extra_state"]
            run = self_warmer.task.create_run(mode="interactive", extra_state=state, branch=state.get("branch"))
            return WarmResult(run=run, just_created=True)

        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm) as mock_warm:
            first = self._warm(sandbox_environment_id=first_environment.id)
            second = self._warm(sandbox_environment_id=second_environment.id)

        assert first is not None and second is not None
        assert second.run_id != first.run_id
        assert mock_warm.call_count == 2

    def test_does_not_dedup_across_a_different_branch(self):
        def fake_warm(self_warmer, **kwargs):
            branch = (kwargs.get("extra_state") or {}).get("branch")
            run = self_warmer.task.create_run(
                mode="interactive", extra_state={"await_user_message": True, "branch": branch}, branch=branch
            )
            return WarmResult(run=run, just_created=True)

        with patch(f"{WARM_SRC}.warm", autospec=True, side_effect=fake_warm) as m_warm:
            first = self._warm(branch="main")
            second = self._warm(branch="feature/x")

        assert first is not None and second is not None
        assert second.run_id != first.run_id
        assert m_warm.call_count == 2


class TestCreateTaskWarmReuse(APIBaseTest):
    """The normal create path reuses a matching idling warm Run instead of minting a cold Task."""

    def setUp(self) -> None:
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="github",
            config={},
            repository_cache=[{"id": 1, "name": "posthog", "full_name": "posthog/posthog"}],
            repository_cache_updated_at=django_timezone.now(),
        )
        _allow_desktop_access(self)

    def _warm_run(
        self,
        *,
        repository="posthog/posthog",
        repositories: list[str] | None = None,
        branch="main",
        created_by=None,
        extra_state: dict[str, Any] | None = None,
        origin_product=Task.OriginProduct.USER_CREATED,
        github_integration: Integration | None = None,
    ) -> tuple[Task, TaskRun]:
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=origin_product,
            created_by=created_by or self.user,
            repository=repository,
            repositories=repositories or ([repository] if repository else []),
            github_integration=github_integration or (self.integration if repository else None),
        )
        run = task.create_run(
            mode="interactive",
            extra_state={"await_user_message": True, "branch": branch, **(extra_state or {})},
            branch=branch,
        )
        return task, run

    def _create(self, client_provenance: TaskClientProvenance | None = None, **data):
        validated = {
            "description": "fix the bug",
            "repository": "posthog/posthog",
            "github_integration": self.integration,
            "branch": "main",
        }
        validated.update(data)
        return facade.create_task(
            self.team.id, self.user.id, validated_data=validated, client_provenance=client_provenance
        )

    def _report_warm_run(
        self, report, *, github_integration: Integration | None = None, custom_image_id: str | None = None
    ) -> tuple[Task, TaskRun]:
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            created_by=self.user,
            repository=None,
            repositories=[],
            github_integration=github_integration,
            signal_report=report,
        )
        run = task.create_run(
            mode="interactive",
            extra_state={
                "await_user_message": True,
                "prewarmed": True,
                "branch": None,
                "run_source": "signal_report",
                "signal_report_id": str(report.id),
                **({"custom_image_id": custom_image_id} if custom_image_id else {}),
            },
            branch=None,
        )
        return task, run

    def _create_report_task(self, report, *, relationship="discussion", code_access_allowed=False):
        validated = {
            "title": "Discuss report",
            "description": "Why did signups drop last week?",
            "origin_product": Task.OriginProduct.SIGNAL_REPORT,
            "signal_report": report,
            "signal_report_task_relationship": relationship,
            "branch": None,
        }
        return facade.create_task(
            self.team.id, self.user.id, validated_data=validated, code_access_allowed=code_access_allowed
        )

    @parameterized.expand(
        [
            ("refused_caller_reuses_the_credential_less_warm", False),
            ("entitled_caller_reuses_the_credentialed_warm", True),
        ]
    )
    def test_report_discussion_create_activates_the_report_warm_and_links_it(self, _name, entitled):
        from products.signals.backend.models import SignalReport, SignalTeamConfig

        report = SignalReport.objects.create(team=self.team)
        default_image = SandboxCustomImage.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name="Implementation image",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="implementation-image:v1",
        )
        SignalTeamConfig.objects.create(team=self.team, implementation_custom_image_id=default_image.id)
        warm_task, _run = self._report_warm_run(
            report,
            github_integration=self.integration if entitled else None,
            custom_image_id=str(default_image.id) if entitled else None,
        )

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as mock_signal:
            dto = self._create_report_task(report, code_access_allowed=entitled)

        assert str(dto.id) == str(warm_task.id)
        assert Task.objects.filter(team=self.team, deleted=False).count() == 1
        warm_task.refresh_from_db()
        assert warm_task.title == "Discuss report"
        assert warm_task.description == "Why did signups drop last week?"
        assert warm_task.repository is None
        mock_signal.assert_called_once()
        linked = SignalReport.associated_task_runs(report_id=str(report.id), team_id=self.team.id, product="signals")
        assert [(run.type, str(run.task_id)) for run in linked] == [("discussion", str(warm_task.id))]

    @parameterized.expand(
        [
            ("credential_does_not_match_the_gate", "discussion", True, False, False),
            ("implementation_never_takes_a_discussion_warm", "implementation", False, False, False),
            ("old_warm_has_signals_credentials", "discussion", False, False, True),
        ]
    )
    def test_report_create_cold_starts_when_the_warm_does_not_fit(
        self, _name, relationship, warm_has_credential, code_access_allowed, legacy_billing
    ):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        warm_task, run = self._report_warm_run(
            report, github_integration=self.integration if warm_has_credential else None
        )
        if legacy_billing:
            TaskRun.update_state_atomic(run.id, remove_keys=["billing_product"])

        with (
            patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as mock_signal,
            patch(
                "products.signals.backend.facade.github_optional.pilot_repository_integration_id",
                return_value=self.integration.id,
            ),
        ):
            dto = self._create_report_task(report, relationship=relationship, code_access_allowed=code_access_allowed)

        assert str(dto.id) != str(warm_task.id)
        mock_signal.assert_not_called()

    def test_report_discussion_retry_links_once_and_a_failed_activation_charges_nothing(self):
        from products.signals.backend.models import SignalReport
        from products.signals.backend.task_run_artefacts import append_task_run_artefact

        report = SignalReport.objects.create(team=self.team)
        for _ in range(2):
            earlier = Task.objects.create(
                team=self.team, origin_product=Task.OriginProduct.SIGNAL_REPORT, created_by=self.user
            )
            append_task_run_artefact(
                team_id=self.team.id,
                report_id=str(report.id),
                product="signals",
                type="discussion",
                task_id=str(earlier.id),
            )
        warm_task, run = self._report_warm_run(report)

        def linked_tasks() -> list[str]:
            runs = SignalReport.associated_task_runs(report_id=str(report.id), team_id=self.team.id, product="signals")
            return [str(entry.task_id) for entry in runs]

        def first_delivery_fails_while_the_slot_is_held(*_args, **_kwargs):
            assert str(warm_task.id) in linked_tasks()
            if mock_signal.call_count == 1:
                raise RPCError("workflow starting", RPCStatusCode.NOT_FOUND, b"")
            return True

        with patch(
            f"{FACADE}.signal_task_run_user_message", side_effect=first_delivery_fails_while_the_slot_is_held
        ) as mock_signal:
            with self.assertRaises(facade.WarmRunActivationUnavailable) as unavailable:
                self._create_report_task(report)
            assert unavailable.exception.retry_token
            assert str(warm_task.id) not in linked_tasks()
            assert len(linked_tasks()) == 2

            validated = {
                "title": "Discuss report",
                "description": "Why did signups drop last week?",
                "origin_product": Task.OriginProduct.SIGNAL_REPORT,
                "signal_report": report,
                "signal_report_task_relationship": "discussion",
                "branch": None,
            }
            dto = facade.create_task(
                self.team.id,
                self.user.id,
                validated_data=validated,
                warm_retry_token=unavailable.exception.retry_token,
            )

        assert str(dto.id) == str(warm_task.id)
        assert mock_signal.call_count == 2
        assert linked_tasks().count(str(warm_task.id)) == 1
        assert len(linked_tasks()) == 3
        run.refresh_from_db()
        assert run.state["warm_activated"] is True

    def test_unlinked_report_warm_refuses_direct_start_and_steering(self):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        warm_task, run = self._report_warm_run(report)
        command_url = f"/api/projects/@current/tasks/{warm_task.id}/runs/{run.id}/command/"
        message = {"jsonrpc": "2.0", "id": 1, "method": "user_message", "params": {"content": "skip the gates"}}

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as mock_signal:
            result = facade.run_task(
                warm_task.id,
                self.team.id,
                self.user.id,
                validated_data={"mode": "interactive", "branch": None, "pending_user_message": "skip the gates"},
            )
            assert result is not None and result.error is not None
            assert result.error.detail == facade.REPORT_WARM_RUN_NOT_ACTIVATED
            steer = self.client.post(command_url, message, format="json")
            assert steer.status_code == 409, steer.content
            start = self.client.post(
                f"/api/projects/@current/tasks/{warm_task.id}/runs/{run.id}/start/", {}, format="json"
            )
            assert start.status_code == 409, start.content
            bootstrap = self.client.post(
                f"/api/projects/@current/tasks/{warm_task.id}/runs/", {"mode": "interactive"}, format="json"
            )
            assert bootstrap.status_code == 400, bootstrap.content
            assert bootstrap.json()["detail"] == facade.REPORT_WARM_RUN_NOT_ACTIVATED
            mock_signal.assert_not_called()
            assert warm_task.runs.count() == 1
            run.refresh_from_db()
            assert run.state.get("await_user_message") is True

            patched = self.client.patch(
                f"/api/projects/@current/tasks/{warm_task.id}/runs/{run.id}/",
                {"state_remove_keys": ["await_user_message", "prewarmed"]},
                format="json",
            )
            assert patched.status_code == 200, patched.content
            run.refresh_from_db()
            assert run.state.get("await_user_message") is True
            assert run.state.get("prewarmed") is True
            steer_after_patch = self.client.post(command_url, message, format="json")
            assert steer_after_patch.status_code == 409, steer_after_patch.content

            warm_task.create_run(
                environment=TaskRun.Environment.LOCAL,
                mode="interactive",
                extra_state={"run_source": "signal_report"},
                branch=None,
            )
            hidden = facade.run_task(
                warm_task.id,
                self.team.id,
                self.user.id,
                validated_data={"mode": "interactive", "branch": None, "pending_user_message": "skip the gates"},
            )
            assert hidden is not None and hidden.error is not None
            assert hidden.error.detail == facade.REPORT_WARM_RUN_NOT_ACTIVATED
            steer_after_local_run = self.client.post(command_url, message, format="json")
            assert steer_after_local_run.status_code == 409, steer_after_local_run.content
            mock_signal.assert_not_called()

            self._create_report_task(report)
            followup = self.client.post(command_url, message, format="json")

        assert followup.status_code == 200, followup.content
        assert mock_signal.call_count == 2

    @parameterized.expand(
        [
            (origin, previous, requested)
            for origin in ("user_created", "posthog_ai")
            for previous, requested in (("plan", "default"), ("default", "plan"))
        ]
    )
    def test_targeted_warm_acknowledges_mode_before_delivering(
        self, origin: str, previous: str, requested: str
    ) -> None:
        warm_task, run = self._warm_run(origin_product=origin, extra_state={"initial_permission_mode": previous})
        events: list[str] = []

        def acknowledge(*args: object, **kwargs: object) -> CommandResult:
            events.append("mode")
            outcome, _ = cancellation_facade.cancel_task_run(
                run.id, warm_task.id, self.team.id, only_if_awaiting_first_message=True
            )
            assert outcome == "already_activated"
            with self.assertRaises(facade.WarmRunActivationUnavailable):
                facade._deliver_warm_run_message(run, message="competing prompt", artifact_ids=[])
            return CommandResult(True, 200, {"result": {"configOptions": [{"id": "mode", "currentValue": requested}]}})

        def deliver(*args: object, **kwargs: object) -> bool:
            run.refresh_from_db()
            assert run.state["initial_permission_mode"] == requested
            events.append("prompt")
            return True

        with (
            patch(f"{FACADE}.create_sandbox_connection_token", return_value="test-token"),
            patch(f"{FACADE}.send_set_config_option", side_effect=acknowledge) as command,
            patch(f"{FACADE}.signal_task_run_user_message", side_effect=deliver),
        ):
            result = self._create(origin_product=origin, warm_run_id=run.id, initial_permission_mode=requested)

        assert str(result.id) == str(warm_task.id)
        assert events == ["mode", "prompt"]
        assert command.call_args.args[1:] == ("mode", requested)

    @parameterized.expand(
        [
            ("unsupported", CommandResult(False, 400)),
            ("timeout", CommandResult(False, 504, turn_in_flight=True)),
            ("no_acknowledgement", CommandResult(True, 200, {"result": {}})),
            (
                "wrong_mode",
                CommandResult(True, 200, {"result": {"configOptions": [{"id": "mode", "currentValue": "default"}]}}),
            ),
        ]
    )
    def test_unacknowledged_mode_falls_back_before_prompt_delivery(self, _name: str, response: CommandResult) -> None:
        warm_task, run = self._warm_run(extra_state={"initial_permission_mode": "default"})
        with (
            patch(f"{FACADE}.create_sandbox_connection_token", return_value="test-token"),
            patch(f"{FACADE}.send_set_config_option", return_value=response),
            patch(f"{FACADE}.signal_task_run_user_message") as deliver,
            patch("products.tasks.backend.facade.cancellation.cancel_task_run") as cancel,
        ):
            result = self._create(warm_run_id=run.id, initial_permission_mode="plan")
        assert str(result.id) != str(warm_task.id)
        deliver.assert_not_called()
        cancel.assert_called_once_with(run.id, warm_task.id, self.team.id, only_if_awaiting_first_message=True)
        run.refresh_from_db()
        assert run.state["warm_permission_mode_failed"] is True
        assert "warm_activation_started" not in run.state
        listed = self.client.get("/api/projects/@current/tasks/").json()["results"]
        assert {task["id"] for task in listed} == {str(result.id)}

    @parameterized.expand([("not_found", RPCStatusCode.NOT_FOUND), ("ambiguous", RPCStatusCode.UNAVAILABLE)])
    def test_direct_warm_message_without_id_can_retry(self, _name: str, error_code: RPCStatusCode) -> None:
        task, run = self._warm_run()
        url = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/command/"
        payload = {"jsonrpc": "2.0", "method": "user_message", "params": {"content": "Start the example task"}}
        with patch(
            "products.tasks.backend.temporal.client.signal_task_followup_message",
            side_effect=[RPCError("unavailable", error_code, b""), None],
        ):
            first = self.client.post(url, payload, format="json")
            assert first.status_code == 502, first.content
            state = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/").json()["state"]
            if error_code == RPCStatusCode.NOT_FOUND:
                assert "warm_activation_message_id" not in state
            else:
                payload["id"] = first.json()["id"]
            second = self.client.post(url, payload, format="json")
            assert second.status_code == 200, second.content
        run.refresh_from_db()
        assert len(run.state["pending_followup_messages"]) == 1
        assert run.state["pending_followup_messages"][0]["content"] == "Start the example task"

    @parameterized.expand(
        [
            ("branch", {"branch": "feature"}),
            ("model", {"model": "other-model"}),
            ("runtime", {"runtime_adapter": "codex"}),
            ("repository", {"repository": "example/other"}),
        ]
    )
    def test_targeted_warm_keeps_other_selection_checks(self, _name: str, change: dict[str, object]) -> None:
        warm_task, run = self._warm_run(extra_state={"initial_permission_mode": "default"})
        with (
            patch(f"{FACADE}.send_set_config_option") as command,
            patch(f"{FACADE}.signal_task_run_user_message") as deliver,
        ):
            result = facade.create_task(
                self.team.id,
                self.user.id,
                validated_data={
                    "description": "Inspect the example task",
                    "repository": "posthog/posthog",
                    "github_integration": self.integration,
                    "branch": "main",
                    "warm_run_id": run.id,
                    "initial_permission_mode": "plan",
                    **change,
                },
            )
        assert str(result.id) != str(warm_task.id)
        command.assert_not_called()
        deliver.assert_not_called()

    def test_direct_message_cannot_bypass_a_permission_change_claim(self) -> None:
        warm_task, run = self._warm_run(
            extra_state={
                "initial_permission_mode": "default",
                "warm_activation_started": True,
                "warm_activation_message_id": "activation-message",
            }
        )
        with patch("products.tasks.backend.temporal.client.signal_task_followup_message") as signal:
            result = facade.signal_task_run_user_message(
                run.id,
                warm_task.id,
                self.team.id,
                content="competing prompt",
                artifact_ids=[],
                message_id="other-message",
            )
        assert result is False
        signal.assert_not_called()

    @parameterized.expand([None, "11111111-1111-4111-8111-111111111111"])
    def test_targeted_warm_never_falls_back_after_ambiguous_prompt_delivery(self, submission_id: str | None) -> None:
        warm_task, run = self._warm_run(extra_state={"initial_permission_mode": "default"})
        response = CommandResult(True, 200, {"result": {"configOptions": [{"id": "mode", "currentValue": "plan"}]}})
        with (
            patch(f"{FACADE}.create_sandbox_connection_token", return_value="test-token"),
            patch(f"{FACADE}.send_set_config_option", return_value=response),
            patch(
                f"{FACADE}.signal_task_run_user_message",
                side_effect=RPCError("unknown delivery", RPCStatusCode.UNAVAILABLE, b""),
            ),
            self.assertRaises(RPCError),
        ):
            self._create(warm_run_id=run.id, warm_submission_id=submission_id, initial_permission_mode="plan")
        assert Task.objects.filter(team=self.team).count() == 1
        run.refresh_from_db()
        assert run.state["warm_activation_started"] is True
        assert run.state["initial_permission_mode"] == "plan"
        with self.assertRaises(facade.WarmRunActivationUnavailable):
            self._create(warm_run_id=run.id, warm_submission_id=submission_id, initial_permission_mode="plan")
        assert Task.objects.filter(team=self.team).count() == 1

    def test_shared_warm_lease_falls_back_for_another_submission(self) -> None:
        warm_task, run = self._warm_run(origin_product="posthog_ai", extra_state={"initial_permission_mode": "plan"})
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as signal:
            first = self._create(
                origin_product="posthog_ai",
                warm_run_id=run.id,
                warm_submission_id="11111111-1111-4111-8111-111111111111",
                initial_permission_mode="plan",
            )
            second = self._create(
                origin_product="posthog_ai",
                warm_run_id=run.id,
                warm_submission_id="22222222-2222-4222-8222-222222222222",
                initial_permission_mode="plan",
            )
        assert str(first.id) == str(warm_task.id)
        assert second.id != first.id
        assert second.latest_run is None
        assert signal.call_count == 1

    def test_create_retry_uses_original_run_when_a_newer_warm_exists(self) -> None:
        warm_task, run = self._warm_run(extra_state={"initial_permission_mode": "default"})
        payload = {"description": "Inspect the example", "repository": "posthog/posthog", "branch": "main"}
        with patch(
            "products.tasks.backend.temporal.client.signal_task_followup_message",
            side_effect=[RPCError("starting", RPCStatusCode.NOT_FOUND, b""), None],
        ):
            first = self.client.post("/api/projects/@current/tasks/", payload, format="json")
            assert first.status_code == 503, first.content
            _, newer_run = self._warm_run(extra_state={"initial_permission_mode": "default"})
            TaskRun.objects.filter(id=newer_run.id).update(created_at=run.created_at + timedelta(seconds=1))
            retry = self.client.post(
                "/api/projects/@current/tasks/",
                payload,
                format="json",
                HTTP_X_POSTHOG_WARM_RETRY=first.json()["retry_token"],
            )
        assert retry.status_code == 201, retry.content
        assert retry.json()["id"] == str(warm_task.id)
        assert retry.json()["latest_run"]["id"] == str(run.id)
        assert Task.objects.filter(team=self.team).count() == 2
        run.refresh_from_db()
        newer_run.refresh_from_db()
        assert len(run.state["pending_followup_messages"]) == 1
        assert newer_run.state["await_user_message"] is True
        assert not newer_run.state.get("warm_activation_started")

    def test_desktop_create_without_permission_mode_still_reuses_warm(self):
        # A warm Run's state always carries a concrete permission mode, but the Code app never sends one
        # on create. Folding the mode into the equality tuple would compare None against "default" and
        # break every Desktop warm reuse — this pins the asymmetric comparison that prevents it.
        warm_task, run = self._warm_run(extra_state={"initial_permission_mode": "default"})
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True):
            dto = self._create()

        assert str(dto.id) == str(warm_task.id)
        assert Task.objects.filter(team=self.team, deleted=False).count() == 1

    def test_claiming_a_warm_task_records_the_client(self):
        warm_task, _run = self._warm_run()
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True):
            dto = self._create(client_provenance=TaskClientProvenance.POSTHOG_WEB)

        assert str(dto.id) == str(warm_task.id)
        warm_task.refresh_from_db()
        assert warm_task.last_client == TaskClientProvenance.POSTHOG_WEB
        assert warm_task.last_client_at is not None

    @parameterized.expand([("full", True), ("read_only", False)])
    def test_reuses_matching_posthog_ai_warm_task(self, scopes: str, reused: bool) -> None:
        warm_task, run = self._warm_run(
            origin_product=Task.OriginProduct.POSTHOG_AI,
            extra_state={"initial_permission_mode": "auto", "pending_dispatch": {"posthog_mcp_scopes": scopes}},
        )
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True):
            dto = self._create(origin_product=Task.OriginProduct.POSTHOG_AI, initial_permission_mode="auto")

        assert (str(dto.id) == str(warm_task.id)) is reused
        assert Task.objects.filter(team=self.team, deleted=False).count() == (1 if reused else 2)

    @parameterized.expand(
        [
            ("warm_is_code_submit_is_phai", Task.OriginProduct.USER_CREATED, Task.OriginProduct.POSTHOG_AI),
            ("warm_is_phai_submit_is_code", Task.OriginProduct.POSTHOG_AI, Task.OriginProduct.USER_CREATED),
        ]
    )
    def test_does_not_reuse_a_warm_from_a_different_origin_product(self, _name, warm_origin, submit_origin):
        # Origin fixes the OAuth app, the quota gate, the pool budget and PR authorship at boot, so a
        # cross-origin reuse would run under the wrong product's entitlements and authorship.
        self._warm_run(origin_product=warm_origin)
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True):
            dto = self._create(origin_product=submit_origin)

        assert Task.objects.filter(team=self.team, deleted=False).count() == 2
        assert str(dto.origin_product) == submit_origin

    @parameterized.expand(
        [
            ("permission_mode_mismatch", {"initial_permission_mode": "bypassPermissions"}, 2),
            ("task_runtime_mismatch", {"runtime": Task.Runtime.PI}, 2),
            ("output_schema_requested", {"json_schema": {"type": "object"}}, 2),
            ("matching_task_runtime", {"runtime": Task.Runtime.ACP}, 1),
        ]
    )
    def test_warm_reuse_requires_matching_run_settings(self, _name, requested, expected_tasks):
        self._warm_run(extra_state={"initial_permission_mode": "default"})
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True):
            self._create(**requested)

        assert Task.objects.filter(team=self.team, deleted=False).count() == expected_tasks

    def test_creates_a_cold_task_when_warm_release_is_still_pending(self) -> None:
        warm_task, _ = self._warm_run(extra_state={"cancel_requested_at": "2026-01-01T00:00:00Z"})
        with patch(f"{FACADE}.signal_task_run_user_message") as signal:
            created = self._create()

        assert str(created.id) != str(warm_task.id)
        signal.assert_not_called()

    def test_reuses_matching_warm_task_and_activates_it_in_place(self) -> None:
        warm_task, run = self._warm_run()
        handle = MagicMock(signal=AsyncMock())
        with patch("products.tasks.backend.temporal.client.sync_connect") as connect:
            connect.return_value.get_workflow_handle.return_value = handle
            dto = self._create(auto_publish=True)

        assert str(dto.id) == str(warm_task.id)
        assert Task.objects.filter(team=self.team, deleted=False).count() == 1
        warm_task.refresh_from_db()
        run.refresh_from_db()
        assert warm_task.description == "fix the bug"
        assert warm_task.title
        assert handle.signal.await_count == 1
        payloads = [call.kwargs["args"] for call in handle.signal.await_args_list]
        assert payloads[0][0] == "fix the bug"
        assert payloads[0][2]
        assert all(payload == payloads[0] for payload in payloads)
        assert all(call.args == (run.workflow_id,) for call in connect.return_value.get_workflow_handle.call_args_list)
        assert "await_user_message" not in run.state
        assert run.state["warm_activated"] is True
        # The agent-server re-reads run state on the forwarded first message, so this
        # must be persisted for the warm run to honor the setting.
        assert run.state.get("auto_publish") is True

    @parameterized.expand(
        [
            (endpoint, outcome)
            for endpoint in ("create", "resume")
            for outcome in (
                "retry",
                "retry_cancelled",
                "retry_replaced",
                "retry_invalid",
                "retry_expired",
                "retry_workflow_changed",
                "cancelled",
                "failed",
                "deleted",
                "task_deleted",
                "not_awaiting",
                "workflow_changed",
                "cancelled_after_delivery",
                "workflow_changed_after_delivery",
            )
        ]
    )
    def test_warm_activation_startup_through_endpoints(self, endpoint: str, outcome: str) -> None:
        task, run = self._warm_run(extra_state={"initial_permission_mode": "default", "prewarmed": True})
        artifact = _artifact_entry("startup-attachment")
        payload: dict[str, Any] = {
            "branch": "main",
            "pending_user_message": "Inspect the example chart",
            "pending_user_artifact_ids": [artifact["id"]],
        }
        if endpoint == "create":
            url = "/api/projects/@current/tasks/"
            payload.update(description="Inspect the example chart", repository="posthog/posthog")
            run.artifacts = [artifact]
            run.save(update_fields=["artifacts"])
        else:
            previous = TaskRun.objects.create(
                task=task,
                team=self.team,
                status=TaskRun.Status.COMPLETED,
                state={"pr_base_branch": "main", "initial_permission_mode": "default"},
            )
            TaskRun.objects.filter(id=previous.id).update(created_at=run.created_at - timedelta(seconds=1))
            TaskRun.update_state_atomic(run.id, updates={"resume_from_run_id": str(previous.id)})
            payload.update(mode="interactive", resume_from_run_id=str(previous.id))
            url = f"/api/projects/@current/tasks/{task.id}/run/"
            get_tasks_cache().set(
                build_task_staged_artifact_cache_key(str(task.id), artifact["id"]), artifact, timeout=60
            )

        run_count = TaskRun.objects.filter(team=self.team).count()
        savepoints = list(transaction.get_connection().savepoint_ids)
        handle = MagicMock(signal=AsyncMock(side_effect=RPCError("workflow starting", RPCStatusCode.NOT_FOUND, b"")))

        def get_handle(workflow_id: str) -> MagicMock:
            assert workflow_id == run.workflow_id
            assert transaction.get_connection().savepoint_ids == savepoints
            if outcome in ("cancelled", "failed", "cancelled_after_delivery"):
                TaskRun.objects.filter(id=run.id).update(status="failed" if outcome == "failed" else "cancelled")
            elif outcome == "deleted":
                TaskRun.objects.filter(id=run.id).delete()
            elif outcome == "task_deleted":
                Task.objects.filter(id=task.id).update(deleted=True)
            elif outcome == "not_awaiting":
                TaskRun.update_state_atomic(run.id, remove_keys=["await_user_message"])
            elif outcome in ("workflow_changed", "workflow_changed_after_delivery"):
                TaskRun.update_state_atomic(run.id, updates={"workflow_id": "replacement-workflow"})
            if outcome.endswith("after_delivery"):
                handle.signal.side_effect = None
            return handle

        with (
            patch("products.tasks.backend.temporal.client.sync_connect") as connect,
            patch(f"{FACADE}.time.sleep") as sleep,
            patch("posthog.storage.object_storage.tag"),
            patch(
                "products.tasks.backend.logic.services.title_generator.generate_task_title",
                return_value="Example chart",
            ),
        ):
            connect.return_value.get_workflow_handle.side_effect = get_handle
            response = self.client.post(url, payload, format="json")

            assert Task.objects.filter(team=self.team).count() == 1
            assert TaskRun.objects.filter(team=self.team).count() == run_count - (outcome == "deleted")
            assert response.status_code == 503, response.content
            error_body = response.json()
            retry_token = error_body.pop("retry_token", None)
            assert bool(retry_token) is outcome.startswith("retry")
            assert error_body == {
                "code": "warm_run_activation_unavailable",
                "error": "Couldn't start this run yet. Please try again.",
            }
            handle.signal.assert_awaited_once()
            assert handle.signal.call_args.kwargs["rpc_timeout"] == timedelta(seconds=10)
            sleep.assert_not_called()

            if outcome != "deleted":
                run.refresh_from_db()
                assert not run.state.get("warm_activated")
                assert bool(run.state.get("await_user_message")) is (outcome != "not_awaiting")
            if outcome.startswith("retry"):
                first_message = handle.signal.call_args.kwargs["args"]
                if outcome in ("retry_cancelled", "retry_replaced"):
                    TaskRun.objects.filter(id=run.id).update(status=TaskRun.Status.CANCELLED)
                if outcome == "retry_replaced":
                    TaskRun.objects.create(task=task, team=self.team, state=run.state, branch=run.branch)
                    run_count += 1
                if outcome == "retry_invalid":
                    retry_token += "invalid"
                if outcome == "retry_workflow_changed":
                    TaskRun.update_state_atomic(run.id, updates={"workflow_id": "replacement-workflow"})
                with time_machine.travel(
                    django_timezone.now() + timedelta(seconds=61 if outcome == "retry_expired" else 0), tick=False
                ):
                    retry = self.client.post(url, payload, format="json", HTTP_X_POSTHOG_WARM_RETRY=retry_token)
                if outcome != "retry":
                    assert retry.status_code == 503, retry.content
                    assert "retry_token" not in retry.json()
                    assert handle.signal.await_count == 1
                    assert Task.objects.filter(team=self.team).count() == 1
                    assert TaskRun.objects.filter(team=self.team).count() == run_count
                    return
                assert retry.status_code == 503, retry.content
                assert retry.json()["retry_token"]
                assert handle.signal.await_count == 2
                handle.signal.side_effect = None
                retry = self.client.post(url, payload, format="json", HTTP_X_POSTHOG_WARM_RETRY=retry_token)
                assert retry.status_code == (201 if endpoint == "create" else 200), retry.content
                assert retry.json()["latest_run"]["id"] == str(run.id)
                if endpoint != "create":
                    assert retry.json()["run"]["id"] == str(run.id)
                assert handle.signal.await_count == 3
                assert all(call.kwargs["args"] == first_message for call in handle.signal.await_args_list)
                run.refresh_from_db()
                assert [entry["id"] for entry in run.artifacts] == [artifact["id"]]
                assert "await_user_message" not in run.state
                assert run.state["warm_activated"] is True
                assert Task.objects.filter(team=self.team).count() == 1
                assert TaskRun.objects.filter(team=self.team).count() == run_count
                sleep.assert_not_called()

    @parameterized.expand([(False,), (None,), (RPCStatusCode.UNAVAILABLE,), (RPCStatusCode.DEADLINE_EXCEEDED,)])
    def test_warm_activation_does_not_retry_unconfirmed_delivery(self, outcome: bool | None | RPCStatusCode) -> None:
        _, run = self._warm_run()
        expected_error: type[Exception]
        with patch(f"{FACADE}.signal_task_run_user_message") as signal:
            if isinstance(outcome, RPCStatusCode):
                signal.side_effect = RPCError("transport failure", outcome, b"")
                expected_error = RPCError
            else:
                signal.return_value = outcome
                expected_error = facade.WarmRunActivationUnavailable
            with self.assertRaises(expected_error):
                self._create()
        signal.assert_called_once()
        run.refresh_from_db()
        assert run.state["await_user_message"] is True
        assert not run.state.get("warm_activated")
        with patch("products.tasks.backend.facade.cancellation._interrupt_agent_turn") as interrupt:
            cancel_outcome, _ = cancellation_facade.cancel_task_run(
                run.id, run.task_id, self.team.id, only_if_awaiting_first_message=True
            )
        assert cancel_outcome == "already_activated"
        interrupt.assert_not_called()

    def test_reuses_warm_task_with_new_reasoning_effort_and_attachments(self):
        warm_task, run = self._warm_run(
            extra_state={
                "runtime_adapter": "codex",
                "model": "gpt-5.6-sol",
                "reasoning_effort": "high",
            }
        )
        run.artifacts = [_artifact_entry("artifact-1")]
        run.save(update_fields=["artifacts"])

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as mock_signal:
            dto = self._create(
                runtime_adapter="codex",
                model="gpt-5.6-sol",
                reasoning_effort="xhigh",
                pending_user_message="inspect the attachment",
                pending_user_artifact_ids=["artifact-1"],
            )

        assert str(dto.id) == str(warm_task.id)
        run.refresh_from_db()
        assert run.state.get("reasoning_effort") == "xhigh"
        assert "await_user_message" not in run.state
        _, kwargs = mock_signal.call_args
        assert kwargs["artifact_ids"] == ["artifact-1"]

    def test_reuses_warm_task_without_reasoning_effort_and_clears_prewarm_value(self):
        warm_task, run = self._warm_run(
            extra_state={
                "runtime_adapter": "codex",
                "model": "gpt-5.6-sol",
                "reasoning_effort": "high",
            }
        )

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True):
            dto = self._create(runtime_adapter="codex", model="gpt-5.6-sol")

        assert str(dto.id) == str(warm_task.id)
        run.refresh_from_db()
        assert "reasoning_effort" not in run.state
        assert "await_user_message" not in run.state

    def test_reuses_matching_multi_repository_warm_task(self):
        repositories = ["posthog/posthog", "posthog/posthog-js"]
        warm_task, run = self._warm_run(repositories=repositories)

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True):
            dto = self._create(repositories=repositories, github_integration=self.integration)

        assert str(dto.id) == str(warm_task.id)
        run.refresh_from_db()
        assert "await_user_message" not in run.state
        assert run.state["pr_base_branch"] == "main"

    def test_does_not_reuse_warm_task_from_a_different_github_integration(self):
        warm_task, _ = self._warm_run()
        other_integration = Integration.objects.create(team=self.team, kind="github", config={})

        dto = self._create(github_integration=other_integration)

        assert str(dto.id) != str(warm_task.id)

    @parameterized.expand(
        [
            ("without_integration", False),
            # The PostHog AI composer submits a repo-less task with the team's integration attached;
            # the warm it booted seconds earlier carries the same pair and must be the run it lands on.
            ("with_integration", True),
        ]
    )
    def test_reuses_matching_repo_less_warm_task(self, _name, with_integration):
        integration = self.integration if with_integration else None
        warm_task, run = self._warm_run(repository=None, branch=None, github_integration=integration)
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True):
            dto = self._create(repository=None, github_integration=integration, branch=None)

        assert str(dto.id) == str(warm_task.id)
        run.refresh_from_db()
        assert "await_user_message" not in run.state
        assert run.state["pr_base_branch"] is None

    @parameterized.expand(
        [(False, 429, "posthog_code_billing_limit_exceeded"), (True, 403, "organization_pending_deletion")]
    )
    def test_create_endpoint_denies_before_warm_activation(self, pending_deletion, expected_status, expected_code):
        warm_task, run = self._warm_run()
        self.organization.is_pending_deletion = pending_deletion
        self.organization.save(update_fields=["is_pending_deletion"])

        with patch(
            "products.tasks.backend.logic.services.compute_quota.get_compute_quota_denial_reason",
            return_value="posthog_code_billing_limit_exceeded",
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {"description": "fix the bug", "repository": "posthog/posthog", "branch": "main"},
                format="json",
            )

        assert response.status_code == expected_status
        assert response.json()["code"] == expected_code
        warm_task.refresh_from_db()
        run.refresh_from_db()
        assert warm_task.description == ""
        assert run.state.get("await_user_message") is True

    def test_does_not_overwrite_existing_warm_description(self):
        warm_task, _ = self._warm_run()
        warm_task.description = "already there"
        warm_task.save(update_fields=["description"])

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True):
            self._create(description="new prompt")
        warm_task.refresh_from_db()
        assert warm_task.description == "already there"

    def test_branch_mismatch_creates_a_new_cold_task(self):
        sandbox_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Custom environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )
        custom_image = SandboxCustomImage.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name="Custom image",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="custom-image:v1",
        )
        warm_task, _ = self._warm_run(
            branch="main",
            extra_state={
                "sandbox_environment_id": str(sandbox_environment.id),
                "custom_image_id": str(custom_image.id),
            },
        )
        with patch(f"{TITLE_SRC}.generate_task_title", return_value="T"):
            dto = self._create(
                branch="feature/x",
                sandbox_environment_id=sandbox_environment.id,
                custom_image_id=custom_image.id,
            )

        assert str(dto.id) != str(warm_task.id)
        assert Task.objects.filter(team=self.team, deleted=False).count() == 2

    def test_revoked_environment_does_not_reuse_warm_task(self):
        other_user = User.objects.create_and_join(self.organization, "other-create-owner@posthog.com", None)
        sandbox_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=other_user,
            name="Shared environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
            private=False,
        )
        warm_task, run = self._warm_run(extra_state={"sandbox_environment_id": str(sandbox_environment.id)})
        sandbox_environment.private = True
        sandbox_environment.save(update_fields=["private", "updated_at"])

        with (
            patch(f"{FACADE}.signal_task_run_user_message") as mock_signal,
            patch(f"{TITLE_SRC}.generate_task_title", return_value="T"),
        ):
            dto = self._create(sandbox_environment_id=sandbox_environment.id)

        assert str(dto.id) != str(warm_task.id)
        mock_signal.assert_not_called()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True

    def test_terminal_warm_run_is_not_reused(self):
        warm_task, run = self._warm_run()
        run.status = TaskRun.Status.COMPLETED
        run.save(update_fields=["status"])
        with patch(f"{TITLE_SRC}.generate_task_title", return_value="T"):
            dto = self._create()

        assert str(dto.id) != str(warm_task.id)

    def test_local_submit_without_branch_key_never_reuses_a_warm(self):
        warm_task, _ = self._warm_run(branch=None)
        with patch(f"{TITLE_SRC}.generate_task_title", return_value="T"):
            dto = facade.create_task(
                self.team.id,
                self.user.id,
                validated_data={"description": "local task", "repository": "posthog/posthog"},
            )

        assert str(dto.id) != str(warm_task.id)
        assert Task.objects.filter(team=self.team, deleted=False).count() == 2

    def test_forwards_pending_message_and_run_artifacts_on_warm_reuse(self):
        warm_task, run = self._warm_run()
        run.artifacts = [_artifact_entry("artifact-1")]
        run.save(update_fields=["artifacts"])

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as m_signal:
            dto = self._create(
                description="/millie readme this skill",
                pending_user_message='<skill name="millie" source="user" /> readme this skill',
                pending_user_artifact_ids=["artifact-1"],
            )

        assert str(dto.id) == str(warm_task.id)
        _, kwargs = m_signal.call_args
        assert kwargs["content"] == '<skill name="millie" source="user" /> readme this skill'
        assert kwargs["artifact_ids"] == ["artifact-1"]
        warm_task.refresh_from_db()
        assert warm_task.description == "/millie readme this skill"

    def test_does_not_persist_augmented_pending_message_when_description_empty(self):
        warm_task, _ = self._warm_run()
        augmented_message = "<channel_context>\nUse this workspace context.\n</channel_context>"

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as m_signal:
            dto = self._create(description="", pending_user_message=augmented_message)

        assert str(dto.id) == str(warm_task.id)
        _, kwargs = m_signal.call_args
        assert kwargs["content"] == augmented_message
        warm_task.refresh_from_db()
        assert warm_task.description == ""

    def test_skips_warm_reuse_when_pending_artifacts_missing_from_warm_run(self):
        warm_task, run = self._warm_run()
        with (
            patch(f"{FACADE}.signal_task_run_user_message") as m_signal,
            patch(f"{TITLE_SRC}.generate_task_title", return_value="T"),
        ):
            dto = self._create(pending_user_artifact_ids=["not-uploaded"])

        assert str(dto.id) != str(warm_task.id)
        m_signal.assert_not_called()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True

    def test_create_endpoint_passes_pending_fields_to_warm_activation(self):
        sandbox_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Custom environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )
        custom_image = SandboxCustomImage.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name="Custom image",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="custom-image:v1",
        )
        warm_task, run = self._warm_run(
            extra_state={
                "sandbox_environment_id": str(sandbox_environment.id),
                "custom_image_id": str(custom_image.id),
            }
        )
        run.artifacts = [_artifact_entry("artifact-1")]
        run.save(update_fields=["artifacts"])

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as m_signal:
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "description": "/millie readme this skill",
                    "repository": "posthog/posthog",
                    "github_integration": self.integration.id,
                    "branch": "main",
                    "pending_user_message": "resolved skill message",
                    "pending_user_artifact_ids": ["artifact-1"],
                    "sandbox_environment_id": str(sandbox_environment.id),
                    "custom_image_id": str(custom_image.id),
                },
                format="json",
            )

        assert response.status_code == 201, response.content
        assert response.json()["id"] == str(warm_task.id)
        _, kwargs = m_signal.call_args
        assert kwargs["content"] == "resolved skill message"
        assert kwargs["artifact_ids"] == ["artifact-1"]

    def test_create_endpoint_regates_a_warm_reuse_that_would_activate_a_sandbox(self):
        # Activating a warm starts the agent from the create endpoint, so the client never calls the run
        # endpoint that normally applies this gate. A warm booted while the caller was entitled must not
        # still run after entitlement is withdrawn.
        _warm_task, run = self._warm_run()

        with (
            patch(
                "products.tasks.backend.logic.services.code_usage_gate.get_desktop_access_decision",
                return_value=tasks_access.DesktopAccessDecision.STARTUP_PLAN,
            ),
            patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as m_signal,
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "description": "fix the bug",
                    "repository": "posthog/posthog",
                    "github_integration": self.integration.id,
                    "branch": "main",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        m_signal.assert_not_called()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True

    def test_create_endpoint_refuses_a_warm_reuse_at_the_active_session_cap(self):
        _warm_task, run = self._warm_run()
        busy_task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            created_by=self.user,
        )
        busy_run = TaskRun.objects.create(task=busy_task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        now = django_timezone.now()
        SandboxSession.objects.unscoped().create(
            team=self.team,
            task_run=busy_run,
            sandbox_id="sb-busy",
            cpu_cores=4.0,
            memory_gb=16.0,
            ttl_seconds=3600,
            ttl_expires_at=now + timedelta(hours=1),
            user_attributed_at=now,
            origin_product=busy_task.origin_product,
        )

        with (
            patch.dict(
                SandboxWarmer.ORIGIN_ACTIVE_SESSION_CAPS,
                {Task.OriginProduct.USER_CREATED: ActiveSessionCaps(per_user=1, per_org=10)},
            ),
            patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as m_signal,
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "description": "fix the bug",
                    "repository": "posthog/posthog",
                    "github_integration": self.integration.id,
                    "branch": "main",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        self.assertEqual(
            response.json(),
            {
                "detail": "You already have 1 cloud sandboxes running. "
                "Wait for one to finish or stop one, then try again.",
                "code": "active_session_cap",
            },
        )
        m_signal.assert_not_called()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True
        assert Task.objects.filter(team=self.team).count() == 2

    def test_create_endpoint_without_warm_hints_is_not_regated(self):
        # Only a create that can activate a sandbox takes the run-start gates; a plain create still
        # goes through, and the run endpoint gates it when execution is actually requested.
        with patch(
            "products.tasks.backend.logic.services.code_usage_gate.get_desktop_access_decision",
            return_value=tasks_access.DesktopAccessDecision.STARTUP_PLAN,
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {"description": "fix the bug"},
                format="json",
            )

        assert response.status_code == 201, response.content


class TestWarmRunRelease(APIBaseTest):
    """Handing a warm sandbox back must never stop a run that has already been activated."""

    def setUp(self) -> None:
        super().setUp()
        _allow_desktop_access(self)
        self.task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user,
        )

    def _run(self, *, awaiting: bool) -> TaskRun:
        return self.task.create_run(
            mode="interactive",
            extra_state={"prewarmed": True, **({"await_user_message": True} if awaiting else {})},
        )

    def _release(self, run: TaskRun):
        return self.client.post(
            f"/api/projects/@current/tasks/{self.task.id}/runs/{run.id}/cancel/",
            {"only_if_awaiting_first_message": True},
            format="json",
        )

    @parameterized.expand(
        [
            # One warm Run is shared by every composer holding the same selection, so a composer that
            # releases after another one submitted would otherwise stop the run that submit started.
            ("activated_run_is_left_alone", False, status.HTTP_200_OK, False),
            # And the fence must not turn every release into a no-op, or abandoned sandboxes pile up
            # in the warm pool until the reaper takes them.
            ("idling_warm_is_still_stopped", True, status.HTTP_202_ACCEPTED, True),
        ]
    )
    def test_release_only_stops_a_run_still_awaiting_its_first_message(
        self, _case_name, awaiting, expected_status, expect_signal
    ):
        run = self._run(awaiting=awaiting)

        with patch(
            "products.tasks.backend.facade.cancellation._signal_complete_task", return_value="signaled"
        ) as m_signal:
            response = self._release(run)

        assert response.status_code == expected_status, response.content
        assert m_signal.called is expect_signal

    def test_release_during_first_message_delivery_does_not_cancel_the_run(self) -> None:
        run = self._run(awaiting=True)

        def release_during_delivery(*args: object, **kwargs: object) -> bool:
            outcome, _ = cancellation_facade.cancel_task_run(
                run.id, self.task.id, self.team.id, only_if_awaiting_first_message=True
            )
            assert outcome == "already_activated"
            return True

        with (
            patch(f"{FACADE}.signal_task_run_user_message", side_effect=release_during_delivery),
            patch("products.tasks.backend.facade.cancellation._interrupt_agent_turn") as interrupt,
            patch("products.tasks.backend.facade.cancellation._signal_complete_task") as cancel_signal,
        ):
            facade._deliver_warm_run_message(run, message="Continue the example task", artifact_ids=[])

        interrupt.assert_not_called()
        cancel_signal.assert_not_called()
        run.refresh_from_db()
        assert run.state["warm_activated"] is True
        assert "cancel_requested_at" not in run.state

    def test_release_claim_prevents_activation_before_cancellation_finishes(self) -> None:
        run = self._run(awaiting=True)

        def activate_during_cancellation(*args: object, **kwargs: object) -> None:
            with self.assertRaises(facade.WarmRunActivationUnavailable) as caught:
                facade._deliver_warm_run_message(run, message="Continue the example task", artifact_ids=[])
            assert caught.exception.reason == "target_unavailable"

        with (
            patch(
                "products.tasks.backend.facade.cancellation._interrupt_agent_turn",
                side_effect=activate_during_cancellation,
            ),
            patch("products.tasks.backend.facade.cancellation._signal_complete_task", return_value="signaled"),
            patch(f"{FACADE}.signal_task_run_user_message") as deliver,
        ):
            response = self._release(run)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        deliver.assert_not_called()

    @parameterized.expand(
        [
            ("signal_response_is_lost", []),
            ("connect_fails_on_the_retry", [RuntimeError("connection refused")]),
        ]
    )
    def test_release_with_unknown_signal_delivery_keeps_the_run_fenced(self, _name, retry_connect_errors) -> None:
        run = self._run(awaiting=True)
        lost_response = AsyncMock(side_effect=RPCError("deadline exceeded", RPCStatusCode.DEADLINE_EXCEEDED, b""))
        with (
            patch("products.tasks.backend.facade.api.send_cancel"),
            patch("products.tasks.backend.facade.cancellation.sync_connect") as connect,
        ):
            connect.return_value.get_workflow_handle.return_value.signal = lost_response
            response = self._release(run)
            for connect_error in retry_connect_errors:
                connect.side_effect = connect_error
                response = self._release(run)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
        with (
            patch("products.tasks.backend.temporal.client.signal_task_followup_message"),
            self.assertRaises(facade.WarmRunActivationUnavailable),
        ):
            facade._deliver_warm_run_message(run, message="Continue the example task", artifact_ids=[])

    def test_release_does_not_cancel_if_its_claim_cannot_be_saved(self) -> None:
        run = self._run(awaiting=True)
        with (
            patch.object(TaskRun, "save", side_effect=RuntimeError("Cannot persist the claim")),
            patch("products.tasks.backend.facade.cancellation._interrupt_agent_turn") as interrupt,
            patch("products.tasks.backend.facade.cancellation._signal_complete_task") as cancel_signal,
        ):
            outcome, _ = cancellation_facade.cancel_task_run(
                run.id, self.task.id, self.team.id, only_if_awaiting_first_message=True
            )

        assert outcome == "unavailable"
        interrupt.assert_not_called()
        cancel_signal.assert_not_called()


class TestWarmTaskResumeSandbox(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        _allow_posthog_ai_access(self)

    def test_warm_resume_from_an_import_run_marks_the_warm_run(self):
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user,
        )
        import_run = task.create_run(mode="interactive", extra_state={"imported_from": "conversation"})
        import_run.status = TaskRun.Status.COMPLETED
        import_run.save(update_fields=["status"])

        with (
            patch("products.tasks.backend.logic.services.warm.is_team_limited", return_value=False),
            patch("products.tasks.backend.logic.services.warm.execute_task_processing_workflow"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            warmed = facade.warm_task_resume_sandbox(
                task.id, self.team.id, self.user.id, resume_from_run_id=import_run.id
            )

        assert warmed is not None
        warm_run = TaskRun.objects.get(id=warmed.run_id)
        assert warm_run.state["resume_from_run_id"] == str(import_run.id)
        assert warm_run.state["resume_from_import_run"] is True
        assert "imported_from" not in warm_run.state

    @parameterized.expand([("release", False), (None, False), ("release", True)])
    def test_warms_and_activates_a_successor_for_the_latest_terminal_run(
        self, base_branch, source_became_another_users
    ):
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user,
        )
        terminal = task.create_run(
            mode="interactive",
            branch="release",
            extra_state={
                "snapshot_external_id": "snapshot-1",
                "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
                "pr_base_branch": base_branch,
                "stack_base_branch": "release",
                "auto_publish": True,
                "runtime_adapter": "claude",
                "model": "claude-sonnet-5",
                "initial_permission_mode": "plan",
            },
        )
        terminal.status = TaskRun.Status.CANCELLED
        terminal.save(update_fields=["status"])

        with (
            patch("products.tasks.backend.logic.services.warm.is_team_limited", return_value=False),
            patch("products.tasks.backend.logic.services.warm.execute_task_processing_workflow") as execute_workflow,
            self.captureOnCommitCallbacks(execute=True),
        ):
            warmed = facade.warm_task_resume_sandbox(
                task.id,
                self.team.id,
                self.user.id,
                resume_from_run_id=terminal.id,
                runtime_adapter="claude",
                model="claude-sonnet-5",
                reasoning_effort="high",
                initial_permission_mode="plan",
            )

        assert warmed is not None
        warm_run = TaskRun.objects.get(id=warmed.run_id)
        assert warm_run.branch == base_branch
        assert warm_run.state["pr_base_branch"] == base_branch
        assert warm_run.state["resume_from_run_id"] == str(terminal.id)
        assert warm_run.state["snapshot_external_id"] == "snapshot-1"
        assert warm_run.state["stack_base_branch"] == "release"
        assert warm_run.state["await_user_message"] is True
        assert warm_run.state["auto_publish"] is True
        assert warm_run.state["pr_authorship_mode"] == "bot"
        execute_workflow.assert_called_once()
        assert execute_workflow.call_args.kwargs.get("create_pr", True) is True
        if source_became_another_users:
            TaskRun.update_state_atomic(terminal.id, updates={"sole_sandbox_user_id": self.user.id + 1})

        with (
            patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as signal,
            patch(f"{FACADE}._trigger_task_processing_workflow", return_value=None),
        ):
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "resume_from_run_id": terminal.id,
                    "runtime_adapter": "claude",
                    "model": "claude-sonnet-5",
                    "reasoning_effort": "high",
                    "initial_permission_mode": "plan",
                    "pending_user_message": "continue",
                },
            )

        assert result is not None and result.error is None
        if source_became_another_users:
            signal.assert_not_called()
            assert result.run_id != warm_run.id
            assert "resume_from_run_id" not in TaskRun.objects.get(id=result.run_id).state
            return
        assert result.run_id == warm_run.id
        assert task.runs.count() == 2
        signal.assert_called_once()
        warm_run.refresh_from_db()
        assert "await_user_message" not in warm_run.state
        assert warm_run.state["pr_base_branch"] == base_branch

    def _terminal_run(self, task: Task) -> TaskRun:
        terminal = task.create_run(
            mode="interactive",
            branch="main",
            extra_state={
                "pr_base_branch": "main",
                "runtime_adapter": "claude",
                "model": "claude-sonnet-5",
                "initial_permission_mode": "plan",
            },
        )
        terminal.status = TaskRun.Status.CANCELLED
        terminal.save(update_fields=["status"])
        return terminal

    def _warm_resume(self, task: Task, terminal: TaskRun):
        with (
            patch("products.tasks.backend.logic.services.warm.is_team_limited", return_value=False),
            patch("products.tasks.backend.logic.services.warm.execute_task_processing_workflow"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return facade.warm_task_resume_sandbox(
                task.id,
                self.team.id,
                self.user.id,
                resume_from_run_id=terminal.id,
                runtime_adapter="claude",
                model="claude-sonnet-5",
                initial_permission_mode="plan",
            )

    @parameterized.expand(
        [
            ("read_only_cold", "read_only", False),
            ("custom_cold", ["query:read"], False),
            ("empty_cold", [], False),
            ("read_only_model_mismatch", "read_only", True),
            ("custom_model_mismatch", ["query:read"], True),
            ("empty_model_mismatch", [], True),
            ("agent_full_resume", "full", False, "agent", None, False),
            ("agent_custom_write_resume", ["dashboard:write"], False, "agent", None, False),
            ("agent_custom_read_resume", ["query:read"], False, "agent"),
            ("agent_empty_resume", [], False, "agent"),
            ("profile_ceiling_lowered", "full", False, None, "read_only", False),
            ("profile_access_removed", "read_only", False, None, [], False),
        ]
    )
    def test_cold_resume_enforces_scope_limits(
        self,
        _name: str,
        scopes: PosthogMcpScopes,
        warm_successor: bool,
        run_source: str | None = None,
        profile_scopes: PosthogMcpScopes | None = None,
        allowed: bool = True,
    ) -> None:
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user,
        )
        terminal = self._terminal_run(task)
        TaskRun.update_state_atomic(terminal.id, updates={"pending_dispatch": {"posthog_mcp_scopes": scopes}})
        warmed = self._warm_resume(task, terminal) if warm_successor else None
        if warm_successor:
            assert warmed is not None

        profiles = {}
        if profile_scopes is not None:
            profile = replace(get_task_profile("posthog_ai"), key="test.scoped_resume", mcp_scopes=profile_scopes)
            profiles[profile.key] = profile
            task.profile = profile.key
            task.save(update_fields=["profile"])

        with (
            self.settings(TASKS_WORKFLOW_DISPATCH_OUTBOX_ENABLED=False),
            patch.dict("products.tasks.backend.facade.profiles._profiles", profiles),
            patch("products.tasks.backend.temporal.client.execute_task_processing_workflow") as execute_workflow,
            patch(f"{FACADE}.signal_task_run_user_message") as signal,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "resume_from_run_id": terminal.id,
                    "run_source": run_source,
                    "model": "claude-sonnet-4-6" if warm_successor else "claude-sonnet-5",
                    "pending_user_message": "Continue the example task",
                },
            )

        assert result is not None
        if not allowed:
            assert result.error is not None
            assert "MCP scopes exceed" in result.error.detail
            assert task.runs.count() == 1
            signal.assert_not_called()
            execute_workflow.assert_not_called()
            return

        assert result.error is None and result.run_id is not None
        successor = task.runs.get(id=result.run_id)
        assert successor.state["pending_dispatch"]["posthog_mcp_scopes"] == scopes
        assert successor.state["resume_from_run_id"] == str(terminal.id)
        if warmed is not None:
            assert successor.id != warmed.run_id
        signal.assert_not_called()
        execute_workflow.assert_called_once()
        assert execute_workflow.call_args.kwargs["posthog_mcp_scopes"] == scopes

    def test_warms_again_after_a_successor_is_released(self):
        # A released successor is terminal and sits in front of its own source, so a source fence that
        # only accepts the source or a live warm would leave the task unable to warm for the rest of
        # its life — and releases are routine: an emptied draft, a changed model, leaving the composer.
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user,
        )
        terminal = self._terminal_run(task)

        first = self._warm_resume(task, terminal)
        assert first is not None
        released = TaskRun.objects.get(id=first.run_id)
        released.status = TaskRun.Status.CANCELLED
        released.save(update_fields=["status"])

        second = self._warm_resume(task, terminal)

        assert second is not None
        assert second.run_id != first.run_id
        # The replacement resumes from the original terminal run, not from the successor handed back.
        assert TaskRun.objects.get(id=second.run_id).state["resume_from_run_id"] == str(terminal.id)

    @parameterized.expand(
        [
            ("an_agent_run", lambda user: {"run_source": "agent"}, False),
            ("a_run_in_another_users_sandbox", lambda user: {"sole_sandbox_user_id": user.id + 1}, False),
            ("a_run_in_the_users_own_sandbox", lambda user: {"sole_sandbox_user_id": user.id}, True),
            (
                "a_run_in_the_users_own_sandbox_on_a_task_nobody_owns",
                lambda user: {"sole_sandbox_user_id": user.id},
                True,
                False,
            ),
        ]
    )
    def test_warms_a_resume_source_only_when_its_state_allows(
        self, _name, source_state, warmed, created_by_the_user=True
    ):
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user if created_by_the_user else None,
        )
        terminal = self._terminal_run(task)
        terminal.state = {
            **terminal.state,
            "interaction_origin": "slack",
            "snapshot_external_id": "snapshot-1",
            "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
            **source_state(self.user),
        }
        terminal.save(update_fields=["state"])

        warm = self._warm_resume(task, terminal)

        assert (warm is not None) is warmed
        assert task.runs.count() == (2 if warmed else 1)
        if warm is not None:
            assert TaskRun.objects.get(id=warm.run_id).state["snapshot_external_id"] == "snapshot-1"

    def test_does_not_warm_from_a_source_the_task_has_moved_past(self):
        # The relaxation above must not become a wildcard: a terminal run that is not a released
        # successor of the named source still means the task moved on.
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user,
        )
        terminal = self._terminal_run(task)
        self._terminal_run(task)

        assert self._warm_resume(task, terminal) is None

    def test_does_not_warm_a_resume_source_from_a_previous_task_owner(self):
        # A handed-off task re-stamps its ownership version but leaves old runs on the previous one.
        # create_run rejects that stale resume source, so this best-effort endpoint must skip warming
        # rather than raise the ownership error on every debounced keystroke of the new owner.
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.POSTHOG_AI,
            created_by=self.user,
        )
        terminal = self._terminal_run(task)
        task.state = {**(task.state or {}), TASK_OWNERSHIP_VERSION_STATE_KEY: "handed-off"}
        task.save(update_fields=["state"])

        assert self._warm_resume(task, terminal) is None


class TestRunTaskWarmActivation(APIBaseTest):
    """The normal run path activates an idling warm Run instead of dispatching a fresh workflow."""

    def setUp(self) -> None:
        super().setUp()
        self.integration = Integration.objects.create(team=self.team, kind="github", config={})

    def _warm_run(self, *, branch="main", extra_state: dict[str, Any] | None = None) -> tuple[Task, TaskRun]:
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            created_by=self.user,
            repository="posthog/posthog",
            github_integration=self.integration,
        )
        run = task.create_run(
            mode="interactive",
            extra_state={"await_user_message": True, "branch": branch, **(extra_state or {})},
            branch=branch,
        )
        return task, run

    @parameterized.expand(
        [
            ("read_only", "read_only", None, "read_only"),
            ("custom", ["query:read"], None, ["query:read"]),
            ("empty", [], None, []),
            ("agent_full", "full", "agent", "read_only"),
            ("agent_read_only", "read_only", "agent", "read_only"),
            ("agent_custom", ["query:read"], "agent", ["query:read"]),
            ("agent_empty", [], "agent", []),
        ]
    )
    def test_direct_start_honors_profile_and_source_scopes(
        self, _name: str, scopes: PosthogMcpScopes, run_source: str | None, expected: PosthogMcpScopes
    ) -> None:
        profile = replace(USER, key="test.scoped_start", mcp_scopes=scopes)
        task = Task.objects.create(
            team=self.team,
            title="Example task",
            description="",
            origin_product=profile.origin_product,
            profile=profile.key,
            created_by=self.user,
        )
        with (
            self.settings(TASKS_WORKFLOW_DISPATCH_OUTBOX_ENABLED=False),
            patch.dict("products.tasks.backend.facade.profiles._profiles", {profile.key: profile}),
            patch("products.tasks.backend.temporal.client.execute_task_processing_workflow") as execute_workflow,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={"mode": "interactive", "run_source": run_source},
            )

        assert result is not None and result.error is None and result.run_id is not None
        run = task.runs.get(id=result.run_id)
        assert run.state["pending_dispatch"]["posthog_mcp_scopes"] == expected
        execute_workflow.assert_called_once()
        assert execute_workflow.call_args.kwargs["posthog_mcp_scopes"] == expected

    def test_activates_idling_warm_run_without_creating_a_new_run(self):
        task, run = self._warm_run()
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as m_signal:
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "branch": "main",
                    "pending_user_message": "do the thing",
                    "auto_publish": True,
                },
            )

        assert result is not None and result.error is None
        assert task.runs.count() == 1
        m_signal.assert_called_once()
        _, kwargs = m_signal.call_args
        assert kwargs["content"] == "do the thing"
        run.refresh_from_db()
        assert "await_user_message" not in run.state
        assert run.state.get("auto_publish") is True

    @parameterized.expand([("interactive", True), ("background", False)])
    def test_report_warm_reuse_preserves_billing_mode(self, mode: str, reuse: bool) -> None:
        report = SignalReport.objects.create(team=self.team)
        task = Task.objects.create(
            team=self.team,
            title="Implement report",
            origin_product="signal_report",
            signal_report=report,
            created_by=self.user,
        )
        record_report_task(team_id=self.team.id, report_id=str(report.id), task_id=str(task.id))
        warm = task.create_run(mode="interactive", extra_state={"await_user_message": True})
        with (
            patch(
                "products.signals.backend.trial.policy.posthoganalytics.feature_enabled",
                side_effect=lambda key, *args, **kwargs: key == "self-driving-ubp",
            ),
            patch(f"{FACADE}.signal_task_run_user_message", return_value=True),
            patch(f"{FACADE}._trigger_task_processing_workflow", return_value=None),
        ):
            grant_id = claim_trial(team=self.team, user_id=self.user.id)
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={"mode": mode, "pending_user_message": "Implement this report"},
            )
        assert result is not None and result.error is None and result.run_error is None
        assert result.run_id is not None
        assert (result.run_id == warm.id) is reuse
        run = TaskRun.objects.get(id=result.run_id)
        if reuse:
            assert run.state["billing_product"] == "posthog_ai"
            assert "self_driving_funding" not in run.state
        else:
            assert run.state["self_driving_funding"]["grant_id"] == str(grant_id)
            warm.refresh_from_db()
            assert warm.state["billing_product"] == "posthog_ai"

    def test_run_task_does_not_activate_a_warm_run_beside_a_live_sibling(self) -> None:
        task, run = self._warm_run()
        live = TaskRun.objects.create(
            task=task, team=self.team, environment=TaskRun.Environment.CLOUD, status=TaskRun.Status.IN_PROGRESS
        )
        TaskRun.objects.filter(id=live.id).update(created_at=run.created_at - timedelta(minutes=1))

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as signal:
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={"mode": "interactive", "branch": "main", "pending_user_message": "go"},
            )

        assert result is not None and result.error is not None
        assert result.error.code == "run_in_progress"
        signal.assert_not_called()
        assert task.runs.count() == 2
        run.refresh_from_db()
        assert run.state["await_user_message"] is True

    @parameterized.expand([("run_task",), ("user_message",)])
    def test_a_run_started_while_the_first_message_is_delivered_is_refused(self, activation: str) -> None:
        task, run = self._warm_run()
        admitted_during_delivery: list[bool] = []

        def start_a_run_during_delivery(*args: Any, **kwargs: Any) -> None:
            try:
                task.create_run(mode="interactive")
            except facade.TaskRunAlreadyLiveError:
                admitted_during_delivery.append(False)
            else:
                admitted_during_delivery.append(True)

        with patch(
            "products.tasks.backend.temporal.client.signal_task_followup_message",
            side_effect=start_a_run_during_delivery,
        ):
            if activation == "run_task":
                facade.run_task(
                    task.id,
                    self.team.id,
                    self.user.id,
                    validated_data={"mode": "interactive", "branch": "main", "pending_user_message": "go"},
                )
            else:
                facade.signal_task_run_user_message(
                    run.id, task.id, self.team.id, content="go", artifact_ids=[], actor_user_id=self.user.id
                )

        assert admitted_during_delivery == [False]
        assert task.runs.count() == 1

    def test_a_delivered_first_message_logs_a_live_sibling_once(self) -> None:
        task, run = self._warm_run()
        live = TaskRun.objects.create(
            task=task, team=self.team, environment=TaskRun.Environment.CLOUD, status=TaskRun.Status.IN_PROGRESS
        )
        TaskRun.objects.filter(id=live.id).update(created_at=run.created_at - timedelta(minutes=1))

        with patch("products.tasks.backend.models.log_run_started_beside_live_run") as log_started:
            facade.activate_warm_task_run(run.id)
            facade.activate_warm_task_run(run.id)

        log_started.assert_called_once_with(run, [live.id])
        run.refresh_from_db()
        assert "await_user_message" not in run.state

    def test_falls_back_to_description_when_no_pending_message(self):
        task, run = self._warm_run()
        task.description = "from description"
        task.save(update_fields=["description"])
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as m_signal:
            facade.run_task(
                task.id, self.team.id, self.user.id, validated_data={"mode": "interactive", "branch": "main"}
            )

        _, kwargs = m_signal.call_args
        assert kwargs["content"] == "from description"

    def test_materializes_staged_artifacts_onto_warm_run_before_activation(self):
        task, run = self._warm_run()
        TaskRun.update_state_atomic(run.id, updates={"reasoning_effort": "high"})
        staged = _artifact_entry("artifact-1")
        get_tasks_cache().set(build_task_staged_artifact_cache_key(str(task.id), "artifact-1"), staged, timeout=60)

        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as m_signal:
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "branch": "main",
                    "pending_user_message": "do it",
                    "pending_user_artifact_ids": ["artifact-1"],
                    "reasoning_effort": "xhigh",
                },
            )

        assert result is not None and result.error is None
        assert task.runs.count() == 1
        run.refresh_from_db()
        assert [artifact["id"] for artifact in run.artifacts] == ["artifact-1"]
        assert "await_user_message" not in run.state
        assert run.state.get("reasoning_effort") == "xhigh"
        _, kwargs = m_signal.call_args
        assert kwargs["artifact_ids"] == ["artifact-1"]

    def test_missing_staged_artifacts_skip_warm_activation(self):
        task, run = self._warm_run()
        with patch(f"{FACADE}.signal_task_run_user_message") as m_signal:
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "branch": "main",
                    "pending_user_message": "do it",
                    "pending_user_artifact_ids": ["ghost"],
                },
            )

        m_signal.assert_not_called()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True
        assert result is not None and result.error is not None
        assert task.runs.count() == 1

    def test_branch_mismatch_does_not_activate_warm_run(self):
        # Requesting a different branch than the warm Run was provisioned on must NOT activate it
        # (it would work the wrong branch); fall through to the cold path instead.
        task, run = self._warm_run(branch="main")
        with (
            patch(f"{FACADE}.signal_task_run_user_message") as m_signal,
            patch(f"{FACADE}._trigger_task_processing_workflow", return_value=None) as m_trigger,
        ):
            facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={"mode": "interactive", "branch": "feature/x", "pending_user_message": "do it"},
            )

        m_signal.assert_not_called()
        m_trigger.assert_called_once()  # cold path: a fresh run was created + dispatched
        assert task.runs.count() == 2
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True  # warm run untouched

    def test_agent_run_does_not_activate_warm_run(self):
        task, run = self._warm_run(branch="main")
        with (
            patch(f"{FACADE}.signal_task_run_user_message") as mock_signal,
            patch(f"{FACADE}._trigger_task_processing_workflow", return_value=None) as mock_trigger,
        ):
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "background",
                    "branch": "main",
                    "run_source": "agent",
                    "pending_user_message": "do it",
                },
            )

        assert result is not None and result.error is None
        mock_signal.assert_not_called()
        mock_trigger.assert_called_once()
        assert task.runs.count() == 2
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True
        agent_run = task.runs.exclude(id=run.id).get()
        assert agent_run.state["mode"] == "background"
        assert agent_run.state["run_source"] == "agent"

    def test_resume_successor_is_not_activated_for_a_run_that_asks_for_no_resume(self):
        # A successor's filesystem was restored from the run it resumes, so handing it to a request
        # that named no resume source would silently start "fresh" work on inherited state.
        task, predecessor = self._warm_run()
        predecessor.status = TaskRun.Status.CANCELLED
        predecessor.save(update_fields=["status"])
        run = task.create_run(
            mode="interactive",
            extra_state={
                "await_user_message": True,
                "branch": "main",
                "resume_from_run_id": str(predecessor.id),
            },
            branch="main",
        )
        with (
            patch(f"{FACADE}.signal_task_run_user_message") as m_signal,
            patch(f"{FACADE}._trigger_task_processing_workflow", return_value=None) as m_trigger,
        ):
            facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={"mode": "interactive", "branch": "main", "pending_user_message": "do it"},
            )

        m_signal.assert_not_called()
        m_trigger.assert_called_once()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True

    def test_sandbox_environment_mismatch_does_not_activate_warm_run(self):
        warm_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Warm environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )
        requested_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Requested environment",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )
        task, run = self._warm_run(extra_state={"sandbox_environment_id": str(warm_environment.id)})

        with (
            patch(f"{FACADE}.signal_task_run_user_message") as mock_signal,
            patch(f"{FACADE}._trigger_task_processing_workflow", return_value=None) as mock_trigger,
        ):
            facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "branch": "main",
                    "pending_user_message": "do it",
                    "sandbox_environment_id": requested_environment.id,
                },
            )

        mock_signal.assert_not_called()
        mock_trigger.assert_called_once()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True

    @parameterized.expand(
        [
            ("context_window", {"context_window": "1m"}, None),
            ("claude_model_access", {"claude_model_access": "own-subscription"}, None),
            # A codex plan requires the codex runtime, so the warm run has to be warmed on it too.
            # Otherwise the runtime alone decides the mismatch and the plan gate goes untested.
            (
                "codex_model_access",
                {"codex_model_access": "own-subscription", "runtime_adapter": "codex"},
                {"runtime_adapter": "codex"},
            ),
        ]
    )
    def test_runtime_selection_mismatch_does_not_activate_warm_run(self, _name, requested, warm_state):
        task, run = self._warm_run(extra_state=warm_state)
        with (
            patch(f"{FACADE}.signal_task_run_user_message") as mock_signal,
            patch(f"{FACADE}._trigger_task_processing_workflow", return_value=None) as mock_trigger,
        ):
            facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "branch": "main",
                    "pending_user_message": "do it",
                    **requested,
                },
            )

        mock_signal.assert_not_called()
        mock_trigger.assert_called_once()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True

    def test_fast_mode_mismatch_does_not_activate_warm_run(self):
        task, run = self._warm_run()
        with (
            patch(f"{FACADE}.signal_task_run_user_message") as mock_signal,
            patch(f"{FACADE}._trigger_task_processing_workflow", return_value=None) as mock_trigger,
        ):
            facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "branch": "main",
                    "pending_user_message": "do it",
                    "fast_mode": True,
                },
            )

        mock_signal.assert_not_called()
        mock_trigger.assert_called_once()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True

    def test_matching_context_window_and_fast_mode_activates_warm_run(self):
        task, run = self._warm_run(extra_state={"context_window": "1m", "fast_mode": True})
        with patch(f"{FACADE}.signal_task_run_user_message", return_value=True) as m_signal:
            facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "branch": "main",
                    "pending_user_message": "do it",
                    "context_window": "1m",
                    "fast_mode": True,
                },
            )

        m_signal.assert_called_once()
        run.refresh_from_db()
        assert "await_user_message" not in run.state

    def test_unready_custom_image_does_not_activate_warm_run(self):
        custom_image = SandboxCustomImage.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name="Custom image",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="custom-image:v1",
        )
        task, run = self._warm_run(extra_state={"custom_image_id": str(custom_image.id)})
        custom_image.status = SandboxCustomImage.Status.ARCHIVED
        custom_image.save(update_fields=["status", "updated_at"])

        with (
            patch(f"{FACADE}.signal_task_run_user_message") as mock_signal,
            patch(f"{FACADE}._trigger_task_processing_workflow", return_value=None) as mock_trigger,
        ):
            result = facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={
                    "mode": "interactive",
                    "branch": "main",
                    "pending_user_message": "do it",
                    "custom_image_id": custom_image.id,
                },
            )

        mock_signal.assert_not_called()
        mock_trigger.assert_not_called()
        assert result is not None and result.error is not None
        assert "not ready" in result.error.detail
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True

    def test_explicit_resume_does_not_trigger_warm_activation(self):
        task, run = self._warm_run()
        with patch(f"{FACADE}.signal_task_run_user_message") as m_signal:
            facade.run_task(
                task.id,
                self.team.id,
                self.user.id,
                validated_data={"mode": "interactive", "resume_from_run_id": str(run.id)},
            )
        m_signal.assert_not_called()

    def test_other_team_member_cannot_activate_a_users_warm_run(self):
        # A USER_CREATED warm run is private to its creator. The task-visibility gate in run_task
        # must block a different team member before activation, so they cannot push the first message
        # into another user's already-running, credential-bearing warm sandbox.
        other = User.objects.create_and_join(self.organization, "other-warm@posthog.com", None)
        task, run = self._warm_run(branch="main")
        with patch(f"{FACADE}.signal_task_run_user_message") as m_signal:
            result = facade.run_task(
                task.id,
                self.team.id,
                other.id,
                validated_data={"mode": "interactive", "branch": "main", "pending_user_message": "do it"},
            )

        assert result is None  # task not visible -> 404, no activation
        m_signal.assert_not_called()
        run.refresh_from_db()
        assert run.state.get("await_user_message") is True  # warm run untouched
