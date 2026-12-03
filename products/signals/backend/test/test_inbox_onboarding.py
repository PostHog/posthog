from datetime import timedelta

from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import override_settings
from django.utils import timezone

from celery.exceptions import Retry
from parameterized import parameterized
from requests import Timeout
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.transport.transport import EgressBudgetExhausted
from posthog.models import OAuthApplication
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.github_integration_base import GitHubIntegrationError
from posthog.models.integration import GitHubIntegration, Integration
from posthog.models.oauth import OAuthAccessToken
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.oauth_provenance import SANDBOX_OAUTH_APP_CLIENT_IDS

from products.signals.backend.first_report_experiment import DISPATCHED_VARIANT_KEY
from products.signals.backend.models import (
    SignalFirstReportNotification,
    SignalReport,
    SignalScoutConfig,
    SignalScoutSuggestionSet,
    SignalSourceConfig,
    SignalTeamConfig,
)
from products.signals.backend.onboarding_activation import InboxOnboardingActivation
from products.signals.backend.onboarding_completion import InboxOnboardingReconciler
from products.signals.backend.scout_harness.config_registry import register_missing_configs
from products.signals.backend.scout_harness.lazy_seed import seed_canonical_skills
from products.signals.backend.slack_dm_experiment import (
    SLACK_DM_EXPERIMENT_FLAG,
    SLACK_DM_ROLLOUT_FLAG,
    SLACK_DM_VARIANT_KEY,
    automatic_direct_messages_enabled,
)
from products.signals.backend.tasks import launch_inbox_onboarding_job


class TestInboxOnboarding(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/signals/onboarding/"
        SignalTeamConfig.objects.get_or_create(team=self.team)
        self.source = SignalSourceConfig.objects.create(
            team=self.team, source_product="error_tracking", source_type="issue_created", enabled=True
        )
        self.scout_skill_name = "signals-scout-general"
        self.suggestion = {
            "id": "general",
            "kind": "canonical",
            "skill_name": self.scout_skill_name,
            "title": "General scout",
            "why_here": "Watch the product",
            "description": "",
            "draft_body": "",
            "proposed_config": {"run_interval_minutes": 1440, "emit": True},
            "gap": True,
            "confidence": "high",
        }
        self.draft = {
            "step": "github",
            "sources": [{"source_product": "error_tracking", "source_type": "issue_created", "enabled": True}],
            "scanner_ids": [],
            "suggestions": [],
            "automatic_implementation": False,
            "implementation_priority": "P1",
        }

    def test_draft_survives_reload_without_enabling_work(self) -> None:
        self.source.enabled = False
        self.source.save()
        response = self.client.post(self.url, self.draft, format="json")
        assert response.status_code == 200, response.json()
        assert self.client.get(self.url).json()["draft"] == self.draft
        self.source.refresh_from_db()
        assert self.source.enabled is False
        assert SignalTeamConfig.objects.get(team=self.team).autostart_enabled is None

    @parameterized.expand([(None,), ("agent",)])
    def test_exposure_is_recorded_once(self, onboarding_origin: str | None) -> None:
        body = {"onboarding_origin": onboarding_origin} if onboarding_origin else {}
        with (
            patch("posthog.event_usage.posthoganalytics.capture") as capture,
            patch(
                "products.signals.backend.onboarding_analytics.posthoganalytics.feature_enabled", return_value=True
            ) as flag,
            self.captureOnCommitCallbacks(execute=True),
        ):
            first = self.client.post(f"{self.url}expose/", body, format="json")
            second = self.client.post(f"{self.url}expose/", body, format="json")
        assert first.status_code == 200, first.json()
        assert first.json() == second.json()
        assert capture.call_count == 1
        assert capture.call_args.kwargs["properties"]["setup_mode"] is None
        assert capture.call_args.kwargs["properties"]["self_driving_ubp"] is True
        assert capture.call_args.kwargs["properties"]["onboarding_origin"] == (onboarding_origin or "app")
        state = SignalTeamConfig.objects.get(team=self.team).onboarding
        assert state is not None
        assert state["exposed_by"] == self.user.pk
        assert state["onboarding_origin"] == (onboarding_origin or "app")
        assert "variant" not in state
        assert capture.call_args.kwargs["properties"]["$set_once"] == {"email": self.user.email}
        assert capture.call_args.kwargs["groups"]["project"] == str(self.team.uuid)
        assert capture.call_args.kwargs["groups"]["organization"] == str(self.organization.id)
        assert flag.call_args.args == ("self-driving-ubp", str(self.user.distinct_id))
        assert flag.call_args.kwargs["groups"]["organization"] == str(self.organization.id)

    @parameterized.expand(
        [
            ("test", False, True),
            ("control", False, True),
            (None, False, False),
            ("test", True, False),
        ]
    )
    def test_github_optional_experiment_exposes_projects_without_github_once(
        self, variant: str | None, connected: bool, exposed: bool
    ) -> None:
        if connected:
            Integration.objects.create(team=self.team, kind="github")
        with (
            patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=variant),
            patch("products.signals.backend.github_optional.ph_background_capture") as background_capture,
            self.captureOnCommitCallbacks(execute=True),
        ):
            for _ in range(2):
                response = self.client.post(f"{self.url}expose/", {}, format="json")
                assert response.status_code == 200, response.json()
        capture = background_capture.return_value
        if not exposed:
            capture.assert_not_called()
            return
        capture.assert_called_once()
        assert capture.call_args.kwargs["event"] == "$experiment_exposure"
        assert capture.call_args.kwargs["distinct_id"] == str(self.team.uuid)
        assert capture.call_args.kwargs["groups"]["project"] == str(self.team.uuid)
        assert capture.call_args.kwargs["properties"]["$feature/self-driving-github-optional"] == variant
        assert capture.call_args.kwargs["properties"]["$feature_flag_response"] == variant

    @parameterized.expand(
        [
            ("github",),
            ("source",),
            ("disabled_source",),
            ("scanner",),
            ("empty",),
        ]
    )
    def test_incomplete_setup_never_converts(self, missing: str) -> None:
        if missing == "source":
            self.source.enabled = False
            self.source.save()
        if missing == "disabled_source":
            self.draft["sources"] = [
                {"source_product": "error_tracking", "source_type": "issue_created", "enabled": False}
            ]
        if missing == "scanner":
            self.draft["scanner_ids"] = ["11111111-1111-4111-8111-111111111111"]
        if missing == "empty":
            self.draft["sources"] = []
        with patch(
            "products.signals.backend.onboarding_completion.InboxOnboardingReconciler.has_repository",
            return_value=None if missing == "github" else object(),
        ):
            response = self.client.post(f"{self.url}complete/", self.draft, format="json")
        assert response.status_code == 400, response.json()
        assert not (SignalTeamConfig.objects.get(team=self.team).onboarding or {}).get("completed_at")

    @parameterized.expand(
        [
            (None, False, None, None),
            ("guided", False, None, None),
            ("guided", False, "test-terra", "agent"),
            ("guided", False, "control", None),
            ("quick", False, None, "agent"),
            ("quick", True, "test-terra", None),
        ]
    )
    def test_completion_is_durable_and_retry_safe(
        self, setup_mode: str | None, automatic_implementation: bool, arm: str | None, onboarding_origin: str | None
    ) -> None:
        self.draft["automatic_implementation"] = automatic_implementation
        if setup_mode:
            self.draft["setup_mode"] = setup_mode
        if onboarding_origin:
            self.draft["onboarding_origin"] = onboarding_origin
        quick = setup_mode == "quick"
        has_scout = quick and automatic_implementation
        if has_scout:
            self.draft["suggestions"] = [self.suggestion]
            SignalScoutConfig.objects.create(team=self.team, skill_name=self.scout_skill_name, enabled=True, emit=True)
        with (
            patch(
                "products.signals.backend.onboarding_completion.InboxOnboardingReconciler.has_repository",
                return_value=object(),
            ),
            patch("posthog.event_usage.posthoganalytics.capture") as capture,
            patch(
                "products.signals.backend.onboarding_analytics.posthoganalytics.feature_enabled",
                return_value=not automatic_implementation,
            ),
            patch("products.signals.backend.tasks.launch_inbox_onboarding_job.delay") as launch,
            patch(
                "products.signals.backend.first_report_experiment.posthoganalytics.get_feature_flag",
                return_value=arm or False,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            first = self.client.post(f"{self.url}complete/", self.draft, format="json")
            second = self.client.post(f"{self.url}complete/", self.draft, format="json")
        assert first.status_code == 200, first.json()
        assert first.json() == second.json()
        config = SignalTeamConfig.objects.get(team=self.team)
        assert config.onboarding is not None
        assert config.onboarding["jobs"] == {
            "scout": "pending",
            "recommendations": "pending" if quick else "skipped",
        }
        pending_jobs = {job for job, status in config.onboarding["jobs"].items() if status == "pending"}
        assert {call.args for call in launch.call_args_list} == {(self.team.id, job) for job in pending_jobs}
        assert config.onboarding.get("first_report_variant") == arm
        assert first.json()["first_report"] == {"status": "pending"}
        assert config.autostart_enabled is automatic_implementation
        assert config.default_autostart_priority == "P1"
        assert config.onboarding["activated_by"] == self.user.id
        notification = SignalFirstReportNotification.objects.for_team(self.team.id).get()
        assert notification.activated_by_id == self.user.id
        assert notification.queued_at is None
        assert capture.call_args.kwargs["properties"] == {
            "$set_once": {"email": self.user.email},
            "project_id": self.team.id,
            "flow_version": "ui-first-v1",
            "inbox_client": "cloud",
            "onboarding_origin": onboarding_origin or "app",
            "setup_mode": setup_mode or "guided",
            "self_driving_ubp": not automatic_implementation,
            "automatic_implementation": automatic_implementation,
            "implementation_priority": "P1",
            "enabled_source_products": ["error_tracking", "signals_scout"] if has_scout else ["error_tracking"],
            "scout_count": 1 if has_scout else 0,
        }
        assert (
            len(
                [
                    call
                    for call in capture.call_args_list
                    if call.kwargs.get("event") == "self-driving onboarding completed"
                ]
            )
            == 1
        )

    @parameterized.expand(
        [
            (False, False, 400, False),
            (True, True, 400, False),
            (True, False, 200, False),
            (True, False, 200, True),
            (True, False, 403, True, False),
            (True, False, 200, False, True, True),
        ]
    )
    def test_pilot_activation_requires_eligibility_and_keeps_implementation_off(
        self,
        eligible: bool,
        automatic: bool,
        status: int,
        child_environment: bool,
        parent_task_editor: bool = True,
        guided: bool = False,
    ) -> None:
        self.draft.update(
            activation_mode="github_optional", automatic_implementation=automatic, suggestions=[self.suggestion]
        )
        if guided:
            self.draft.update(setup_mode="guided", suggestions=[])
        SignalScoutConfig.objects.create(team=self.team, skill_name=self.scout_skill_name, enabled=True, emit=True)
        activation_team = self.team
        if child_environment:
            activation_team = Team.objects.create(organization=self.organization, parent_team=self.team)
            SignalSourceConfig.objects.create(
                team=activation_team, source_product="error_tracking", source_type="issue_created", enabled=True
            )
        config, _ = SignalTeamConfig.objects.get_or_create(team=activation_team)
        config.onboarding = {"variant": "control"}
        config.save()
        with (
            patch("products.signals.backend.github_optional.ResearchAccessPolicy.enabled", return_value=eligible),
            patch("products.signals.backend.facade.onboarding.UserAccessControl") as parent_access,
            patch.object(
                InboxOnboardingReconciler,
                "has_repository",
                side_effect=AssertionError("Pilot must not depend on GitHub"),
            ),
            patch("products.signals.backend.tasks.launch_inbox_onboarding_job.delay") as launch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            parent_access.return_value.check_access_level_for_resource.return_value = parent_task_editor
            response = self.client.post(
                f"/api/projects/{activation_team.id}/signals/onboarding/complete/", self.draft, format="json"
            )
        assert response.status_code == status, response.json()
        if child_environment and eligible and not automatic:
            parent_access.assert_called_once_with(user=self.user, team=self.team)
            parent_access.return_value.check_access_level_for_resource.assert_called_once_with("task", "editor")
        config.refresh_from_db()
        assert config.onboarding["variant"] == "control"
        if status == 200:
            assert config.autostart_enabled is False
            assert SignalTeamConfig.objects.get(team=self.team).autostart_enabled is False
            assert config.onboarding["completed_at"]
            jobs = {"scout": "pending", "recommendations": "skipped" if guided else "pending"}
            assert config.onboarding["jobs"] == jobs
            assert {call.args for call in launch.call_args_list} == {
                (activation_team.id, job) for job, job_status in jobs.items() if job_status == "pending"
            }
        else:
            assert not config.onboarding.get("completed_at")
            launch.assert_not_called()

    def test_completed_quick_activation_checks_scout_write_access_before_retrying_jobs(self) -> None:
        self.draft["suggestions"] = [self.suggestion]
        config = SignalTeamConfig.objects.get(team=self.team)
        config.onboarding = {
            "completed_at": timezone.now().isoformat(),
            "draft": self.draft,
            "jobs": {"scout": "failed", "recommendations": "failed"},
        }
        config.save()
        raw = self.create_personal_api_key_with_scopes(["task:write", "signal_scout:read"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        with patch("products.signals.backend.tasks.launch_inbox_onboarding_job.delay") as launch:
            response = self.client.post(f"{self.url}complete/", self.draft, format="json")
        assert response.status_code == 403, response.json()
        launch.assert_not_called()

    @parameterized.expand([(None,), (True,), (False,)])
    def test_scout_only_completion_respects_source_gate(self, enabled: bool | None) -> None:
        self.source.enabled = False
        self.source.save()
        self.draft["sources"] = []
        self.draft["suggestions"] = [self.suggestion]
        SignalScoutConfig.objects.create(team=self.team, skill_name=self.scout_skill_name, enabled=True, emit=True)
        if enabled is not None:
            SignalSourceConfig.objects.create(
                team=self.team, source_product="signals_scout", source_type="cross_source_issue", enabled=enabled
            )
        Integration.objects.create(team=self.team, kind="github")
        with patch.object(
            GitHubIntegration, "list_repositories", return_value=([{"full_name": "example/product"}], False)
        ):
            response = self.client.post(f"{self.url}complete/", self.draft, format="json")
        assert response.status_code == (400 if enabled is False else 200), response.json()
        config = SignalTeamConfig.objects.get(team=self.team)
        assert bool((config.onboarding or {}).get("completed_at")) is (enabled is not False)

    @parameterized.expand(
        [
            (False, "scout", 403),
            (True, "scout", 200),
            (False, "source", 403),
            (True, "source", 200),
            (False, "none", 403),
            (True, "none", 200),
        ]
    )
    def test_child_completion_checks_parent_scout_access(
        self, parent_access: bool, selection: str, expected_status: int
    ) -> None:
        child = Team.objects.create(organization=self.organization, parent_team=self.team, name="Child")
        SignalTeamConfig.objects.create(team=child)
        SignalSourceConfig.objects.create(
            team=child, source_product="error_tracking", source_type="issue_created", enabled=True
        )
        SignalScoutConfig.objects.create(team=self.team, skill_name=self.scout_skill_name)
        Integration.objects.create(team=child, kind="github")
        if selection == "scout":
            self.draft["suggestions"] = [self.suggestion]
        elif selection == "source":
            SignalSourceConfig.objects.create(
                team=self.team, source_product="signals_scout", source_type="cross_source_issue", enabled=True
            )
            self.draft["sources"] = [
                {"source_product": "signals_scout", "source_type": "cross_source_issue", "enabled": True}
            ]
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="onboarding",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=["task:write", "signal_scout:write", "llm_skill:write"],
            scoped_teams=[child.id, self.team.id] if parent_access else [child.id],
        )
        self.client.logout()
        with patch.object(
            GitHubIntegration, "list_repositories", return_value=([{"full_name": "example/product"}], False)
        ):
            response = self.client.post(
                f"/api/projects/{child.id}/signals/onboarding/complete/",
                self.draft,
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {raw}",
            )
        assert response.status_code == expected_status, response.content

    @parameterized.expand([("",), ("complete/",), ("expose/",)])
    def test_onboarding_writes_require_a_non_sandbox_credential(self, action: str) -> None:
        application = OAuthApplication.objects.create(
            client_id=sorted(SANDBOX_OAUTH_APP_CLIENT_IDS)[0],
            name="Onboarding test",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm=OAuthApplication.RS256_ALGORITHM,
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_onboarding_test_token",
            scope="task:read task:write internal_run:read",
            expires=timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
        response = self.client.post(f"{self.url}{action}", self.draft, format="json")
        assert response.status_code == 403, response.content
        assert self.client.get(self.url).status_code == 200
        assert SignalTeamConfig.objects.get(team=self.team).onboarding is None

    def test_onboarding_activity_masks_scout_drafts(self) -> None:
        self.draft["suggestions"] = [{**self.suggestion, "draft_body": "Investigate example checkout errors."}]
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url, self.draft, format="json")
        assert response.status_code == 200, response.content
        log = ActivityLog.objects.filter(team_id=self.team.id, scope="SignalTeamConfig").latest("created_at")
        assert log.detail is not None
        change = next(change for change in log.detail["changes"] if change["field"] == "onboarding")
        assert change["after"] == "masked"
        change["after"] = {"draft": self.draft}
        safe_detail = log.safe_detail
        assert safe_detail is not None
        assert next(change for change in safe_detail["changes"] if change["field"] == "onboarding")["after"] == "masked"

    @parameterized.expand(
        [
            ("inbox_only_with_implementation", ["inbox:write"], True, 403),
            ("inbox_only_without_implementation", ["inbox:write"], False, 200),
            ("inbox_and_task_with_implementation", ["inbox:write", "task:write"], True, 200),
        ]
    )
    def test_completion_with_automatic_implementation_needs_task_scope(
        self, _name: str, scopes: list[str], automatic_implementation: bool, expected: int
    ) -> None:
        self.draft["automatic_implementation"] = automatic_implementation
        raw = self.create_personal_api_key_with_scopes([*scopes, "signal_scout:write", "llm_skill:write"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        with (
            patch(
                "products.signals.backend.onboarding_completion.InboxOnboardingReconciler.has_repository",
                return_value=object(),
            ),
            patch("products.signals.backend.tasks.launch_inbox_onboarding_job.delay"),
        ):
            response = self.client.post(f"{self.url}complete/", self.draft, format="json")
        assert response.status_code == expected, response.content
        if expected == 403:
            assert "task:write" in response.json()["detail"]
        config = SignalTeamConfig.objects.get(team=self.team)
        assert bool((config.onboarding or {}).get("completed_at")) is (expected == 200)
        if expected == 200:
            assert config.autostart_enabled is automatic_implementation
        else:
            assert config.autostart_enabled is not True

    @parameterized.expand([("unchanged", True), ("user_paused", False), ("withheld", False), ("task_only", False)])
    def test_activation_resumes_only_onboarding_operational_pauses(self, state: str, enabled: bool) -> None:
        seed_canonical_skills(self.team)
        register_missing_configs(self.team.id, enable_new_configs=False)
        scout = SignalScoutConfig.objects.for_team(self.team.id).get(skill_name="signals-scout-inbox-validation")
        register_missing_configs(self.team.id)
        scout.refresh_from_db()
        assert not scout.enabled
        if state == "user_paused":
            scout.status_changed_at = timezone.now() + timedelta(seconds=1)
            scout.save(update_fields=["status_changed_at"])
        withheld = [scout.skill_name] if state == "withheld" else []
        if state == "task_only":
            raw = self.create_personal_api_key_with_scopes(["task:write"])
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        with (
            patch.object(
                GitHubIntegration, "list_repositories", return_value=([{"full_name": "example/product"}], False)
            ),
            patch(
                "products.signals.backend.scout_harness.team_limits.posthoganalytics.get_feature_flag_payload",
                return_value={"default_team_config": {"withheld_skills": withheld}},
            ),
        ):
            Integration.objects.create(team=self.team, kind="github")
            response = self.client.post(f"{self.url}complete/", self.draft, format="json")
        assert response.status_code == (403 if state == "task_only" else 200), response.content
        scout.refresh_from_db()
        assert scout.enabled is enabled
        assert not SignalScoutConfig.objects.for_team(self.team.id).get(skill_name="signals-scout-general").enabled
        if state == "task_only":
            onboarding = SignalTeamConfig.objects.get(team=self.team).onboarding
            assert onboarding is not None
            assert not onboarding.get("completed_at")
        elif state == "withheld":
            register_missing_configs(self.team.id, withheld_skill_names=set(withheld))
            scout.refresh_from_db()
            assert not scout.enabled
            register_missing_configs(self.team.id, withheld_skill_names=set())
            scout.refresh_from_db()
            assert scout.enabled

    @parameterized.expand([("expose",), ("read",)])
    def test_child_scoped_credential_cannot_access_parent_onboarding(self, action: str) -> None:
        child = Team.objects.create(organization=self.organization, parent_team=self.team, name="Child")
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="onboarding",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=["task:write", "signal_scout:read"],
            scoped_teams=[child.id],
        )
        self.client.logout()
        response = (
            self.client.get(f"/api/projects/{child.id}/signals/onboarding/", HTTP_AUTHORIZATION=f"Bearer {raw}")
            if action == "read"
            else self.client.post(
                f"/api/projects/{child.id}/signals/onboarding/{action}/", HTTP_AUTHORIZATION=f"Bearer {raw}"
            )
        )
        assert response.status_code == 403, response.content

    @parameterized.expand(
        [
            (GitHubIntegrationError, True),
            (GitHubRateLimitError, True),
            (EgressBudgetExhausted, True),
            (Timeout, True),
            (GitHubRateLimitError, False),
        ]
    )
    def test_repository_discovery_continues_after_failure(self, error: type[Exception], healthy: bool) -> None:
        Integration.objects.create(team=self.team, kind="github")
        Integration.objects.create(team=self.team, kind="github")
        result = ([{"full_name": "example/product"}], True) if healthy else ([], False)
        with patch.object(
            GitHubIntegration, "list_repositories", side_effect=[error("unavailable"), result]
        ) as listing:
            response = self.client.post(f"{self.url}complete/", self.draft, format="json")
        assert response.status_code == (200 if healthy else 503), response.content
        assert listing.call_count == 2
        assert all(call.kwargs == {"per_page": 1} for call in listing.call_args_list)

    @parameterized.expand(
        [
            ("get", ["task:read"], True, 403),
            ("get", ["task:read"], False, 200),
            ("get", ["task:read", "signal_scout:read"], True, 200),
            ("post", ["task:write"], True, 403),
            ("post", ["task:write", "signal_scout:write"], True, 403),
            ("post", ["task:write", "signal_scout:write", "llm_skill:write"], True, 200),
            ("post", ["task:write"], False, 200),
        ]
    )
    def test_draft_scout_permissions(
        self, method: str, scopes: list[str], with_scout: bool, expected_status: int
    ) -> None:
        if with_scout:
            self.draft["suggestions"] = [{**self.suggestion, "kind": "custom", "draft_body": "Watch failed upgrades."}]
        config = SignalTeamConfig.objects.get(team=self.team)
        if method == "get":
            config.onboarding = {"draft": self.draft}
            config.save()
        raw = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        response = (
            self.client.get(self.url) if method == "get" else self.client.post(self.url, self.draft, format="json")
        )
        assert response.status_code == expected_status, response.content
        if method == "post" and expected_status == 403:
            config.refresh_from_db()
            assert config.onboarding is None

    @parameterized.expand([("suggestions",), ("activation_scouts",)])
    def test_task_only_writer_cannot_clear_existing_scout_choices(self, field: str) -> None:
        config = SignalTeamConfig.objects.get(team=self.team)
        original = [self.suggestion] if field == "suggestions" else [self.scout_skill_name]
        config.onboarding = {"draft": {**self.draft, field: original}}
        config.save()
        raw = self.create_personal_api_key_with_scopes(["task:write"])
        self.client.logout()
        response = self.client.post(self.url, self.draft, format="json", HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert response.status_code == 403, response.content
        config.refresh_from_db()
        assert config.onboarding["draft"][field] == original

    @parameterized.expand(
        [
            (False, -60, -30, "started"),
            (False, 1, 2, "failed"),
            (False, 1, -1, "started"),
            (True, 1, 2, "failed"),
        ]
    )
    def test_activation_state_reports_only_current_recommendation_failure(
        self, child_project: bool, requested_offset: int, finished_offset: int, expected_status: str
    ) -> None:
        team = (
            Team.objects.create(organization=self.organization, parent_team=self.team) if child_project else self.team
        )
        activated_at = timezone.now()
        config, _ = SignalTeamConfig.objects.get_or_create(team=team)
        config.onboarding = {
            "completed_at": activated_at.isoformat(),
            "jobs": {"scout": "started", "recommendations": "started"},
        }
        config.save()
        SignalScoutSuggestionSet.objects.create(
            team=self.team,
            status=SignalScoutSuggestionSet.Status.FAILED,
            generated_at=activated_at - timedelta(days=1),
            last_requested_at=activated_at + timedelta(seconds=requested_offset),
            last_completed_at=activated_at + timedelta(seconds=finished_offset),
        )
        response = self.client.get(f"/api/projects/{team.id}/signals/onboarding/")
        assert response.status_code == 200, response.content
        assert response.json()["jobs"] == {"scout": "started", "recommendations": expected_status}
        config.refresh_from_db()
        assert config.onboarding["jobs"]["recommendations"] == "started"

    @parameterized.expand(
        [
            ("no_payload", None, None, [], ["signals-scout-general"]),
            (
                "team_layer",
                {"setup_default_skills": ["signals-scout-anomaly-detection"]},
                {"setup_default_skills": ["signals-scout-logs"]},
                [],
                ["signals-scout-general", "signals-scout-anomaly-detection"],
            ),
            (
                "malformed_team_layer_falls_through",
                {"setup_default_skills": "signals-scout-anomaly-detection"},
                {"setup_default_skills": ["signals-scout-logs"]},
                [],
                ["signals-scout-general", "signals-scout-logs"],
            ),
            (
                "drops_unusable_names",
                {
                    "setup_default_skills": [
                        "signals-scout-logs",
                        "signals-scout-not-shipped",
                        "signals-scout-first-report",
                        "signals-scout-error-tracking",
                        "signals-scout-general",
                        "signals-scout-logs",
                    ],
                    "withheld_skills": ["signals-scout-error-tracking"],
                },
                None,
                [],
                ["signals-scout-general", "signals-scout-logs"],
            ),
            (
                "draft_cap",
                {
                    "setup_default_skills": [
                        "signals-scout-logs",
                        "signals-scout-apm",
                        "signals-scout-surveys",
                        "signals-scout-experiments",
                        "signals-scout-web-vitals",
                    ]
                },
                None,
                [],
                [
                    "signals-scout-general",
                    "signals-scout-logs",
                    "signals-scout-apm",
                    "signals-scout-surveys",
                    "signals-scout-experiments",
                ],
            ),
            (
                "enabled_scout_cap",
                {
                    "setup_default_skills": ["signals-scout-logs", "signals-scout-apm"],
                    "max_enabled_scouts": 3,
                },
                None,
                ["custom-scout"],
                ["signals-scout-general", "signals-scout-logs"],
            ),
            (
                "enabled_scout_cap_keeps_listed_enabled_scouts",
                {
                    "setup_default_skills": ["signals-scout-logs", "signals-scout-apm"],
                    "max_enabled_scouts": 3,
                },
                None,
                ["signals-scout-apm", "custom-scout"],
                ["signals-scout-general", "signals-scout-apm"],
            ),
        ]
    )
    def test_state_reports_setup_default_skills_from_flag_payload(
        self,
        _name: str,
        team_layer: dict | None,
        default_layer: dict | None,
        enabled_skills: list[str],
        expected: list[str],
    ) -> None:
        payload = (
            None
            if team_layer is None and default_layer is None
            else {
                "team_configs": {str(self.team.id): team_layer} if team_layer else {},
                "default_team_config": default_layer or {},
            }
        )
        for skill_name in enabled_skills:
            SignalScoutConfig.objects.create(team=self.team, skill_name=skill_name, enabled=True)
        with patch("products.signals.backend.scout_harness.team_limits._read_flag_payload", return_value=payload):
            response = self.client.get(self.url)
        assert response.status_code == 200, response.content
        assert response.json()["setup_default_skills"] == expected

    @parameterized.expand(
        [
            ("app_test", "app", False, False, "test", "test", True),
            ("app_control", "app", False, False, "control", "control", True),
            ("agent_origin_skipped", "agent", False, False, "test", None, False),
            ("second_project_skipped", "app", True, False, "test", None, False),
            ("org_with_report_skipped", "app", False, True, "test", None, False),
        ]
    )
    def test_slack_dm_experiment_enrollment_on_onboarding_complete(
        self,
        _name: str,
        origin: str,
        other_project_completed: bool,
        org_has_report: bool,
        flag_variant: str,
        expected_variant: str | None,
        expects_exposure: bool,
    ) -> None:
        config = SignalTeamConfig.objects.get(team=self.team)
        config.onboarding = {"onboarding_origin": origin}
        config.save()
        if other_project_completed:
            other_team = Team.objects.create(organization=self.organization, name="Other project")
            SignalTeamConfig.objects.create(
                team=other_team,
                onboarding={"completed_at": timezone.now().isoformat()},
            )
        if org_has_report:
            SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)

        captured_exposures: list[dict] = []

        def fake_capture(**kwargs: object) -> None:
            captured_exposures.append(dict(kwargs))

        def fake_get_feature_flag(key: str, *_args: object, **_kwargs: object) -> str | bool:
            return flag_variant if key == SLACK_DM_EXPERIMENT_FLAG else False

        with (
            patch.object(InboxOnboardingReconciler, "has_repository", return_value=True),
            patch("products.signals.backend.tasks.launch_inbox_onboarding_job.delay"),
            patch(
                "products.signals.backend.slack_dm_experiment.posthoganalytics.get_feature_flag",
                side_effect=fake_get_feature_flag,
            ) as eval_flag,
            patch("products.signals.backend.slack_dm_experiment.ph_scoped_capture") as ph_scope,
            self.captureOnCommitCallbacks(execute=True),
        ):
            ph_scope.return_value.__enter__.return_value = fake_capture
            response = self.client.post(f"{self.url}complete/", self.draft, format="json")

        assert response.status_code == 200, response.json()
        config.refresh_from_db()
        assert config.onboarding is not None
        assert config.onboarding.get(SLACK_DM_VARIANT_KEY) == expected_variant
        slack_dm_calls = [
            call for call in eval_flag.call_args_list if call.args and call.args[0] == SLACK_DM_EXPERIMENT_FLAG
        ]
        if expects_exposure:
            assert len(slack_dm_calls) == 1
            assert slack_dm_calls[0].args[:2] == (SLACK_DM_EXPERIMENT_FLAG, str(self.organization.id))
            assert len(captured_exposures) == 1
            assert captured_exposures[0]["event"] == "$experiment_exposure"
            assert captured_exposures[0]["distinct_id"] == str(self.organization.id)
            assert captured_exposures[0]["groups"] == {"organization": str(self.organization.id)}
            assert captured_exposures[0]["properties"]["$feature_flag"] == SLACK_DM_EXPERIMENT_FLAG
            assert captured_exposures[0]["properties"]["$feature_flag_response"] == expected_variant
        else:
            assert slack_dm_calls == []
            assert captured_exposures == []

    @parameterized.expand(
        [
            ("unenrolled", None, False, None),
            ("control_arm", "control", False, None),
            ("test_arm_without_slack", "test", False, {"show_prompt": True}),
            ("test_arm_with_slack", "test", True, {"show_prompt": False}),
        ]
    )
    def test_slack_prompt_state(
        self,
        _name: str,
        variant: str | None,
        has_slack: bool,
        expected: dict[str, object] | None,
    ) -> None:
        from posthog.models.integration import Integration

        onboarding: dict[str, object] = {"completed_at": timezone.now().isoformat()}
        if variant is not None:
            onboarding[SLACK_DM_VARIANT_KEY] = variant
        SignalTeamConfig.objects.update_or_create(team=self.team, defaults={"onboarding": onboarding})
        if has_slack:
            Integration.objects.create(
                team=self.team,
                kind="slack",
                integration_id="T12345",
                config={"team": {"id": "T12345", "name": "Acme"}},
                sensitive_config={"access_token": "xoxb-test"},
            )

        response = self.client.get(self.url)
        assert response.status_code == 200, response.json()
        assert response.json()["slack_prompt"] == expected

    @parameterized.expand(
        [
            ("completed_without_slack", True, False, None, False, True),
            ("has_report_without_completed_at", False, True, None, False, True),
            ("not_completed_and_no_reports", False, False, None, False, False),
            ("already_has_slack", True, False, None, True, False),
            ("enrolled_in_onboarding_experiment_test", True, False, "test", False, False),
            ("enrolled_in_onboarding_experiment_control", True, False, "control", False, False),
        ]
    )
    def test_existing_org_slack_prompt_eligible(
        self,
        _name: str,
        completed: bool,
        has_report: bool,
        onboarding_variant: str | None,
        has_slack: bool,
        expected: bool,
    ) -> None:
        from posthog.models.integration import Integration

        from products.signals.backend.models import SignalReport

        onboarding: dict[str, object] = {}
        if completed:
            onboarding["completed_at"] = timezone.now().isoformat()
        if onboarding_variant is not None:
            onboarding[SLACK_DM_VARIANT_KEY] = onboarding_variant
        SignalTeamConfig.objects.update_or_create(team=self.team, defaults={"onboarding": onboarding})
        if has_report:
            SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)
        if has_slack:
            Integration.objects.create(
                team=self.team,
                kind="slack",
                integration_id="T12345",
                config={"team": {"id": "T12345", "name": "Acme"}},
                sensitive_config={"access_token": "xoxb-test"},
            )

        response = self.client.get(self.url)
        assert response.status_code == 200, response.json()
        assert response.json()["existing_org_slack_prompt_eligible"] is expected


class TestInboxOnboardingActivation(BaseTest):
    @parameterized.expand([(False, True), (True, True), (False, False), (False, True, False)])
    def test_scout_dispatch_requires_data_and_eligibility(
        self, first_probe_fails: bool, enrolled: bool, source_enabled: bool = True
    ) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        if not source_enabled:
            SignalSourceConfig.objects.create(
                team=self.team, source_product="signals_scout", source_type="cross_source_issue", enabled=False
            )
        config = SignalTeamConfig.objects.create(
            team=self.team,
            onboarding={
                "first_report_scout": True,
                "completed_at": timezone.now().isoformat(),
                "activated_by": self.user.pk,
                "jobs": {"scout": "pending"},
            },
        )
        with (
            patch("products.signals.backend.onboarding_activation.ph_scoped_capture") as capture,
            self.captureOnCommitCallbacks(execute=True),
            patch(
                "products.signals.backend.scout_harness.profile.builders.execute_hogql_query",
                return_value=MagicMock(results=[["$pageview", 100, 10, 20, 5, timezone.now(), timezone.now()]]),
            ),
            patch(
                "products.signals.backend.first_report_scout.execute_hogql_query",
                side_effect=lambda **kwargs: MagicMock(results=[[0, None]] if len(kwargs["query"].select) == 2 else []),
            ) as probe,
            patch("products.signals.backend.onboarding_activation.sync_connect") as connect,
            patch(
                "products.signals.backend.first_report_experiment.posthoganalytics.get_feature_flag",
                return_value="test-terra" if enrolled else False,
            ),
            patch(
                "posthoganalytics.get_feature_flag_payload",
                return_value={"enabled": True, "guaranteed_team_ids": [self.team.id]},
            ),
        ):
            if first_probe_fails:
                healthy_probe = probe.side_effect
                probe.side_effect = RuntimeError("Query unavailable")
                with self.assertRaisesRegex(RuntimeError, "data availability is unknown"):
                    InboxOnboardingActivation(self.team.id).run("scout", final_attempt=False)
                config.refresh_from_db()
                assert config.onboarding is not None
                assert config.onboarding["jobs"]["scout"] == "pending"
                probe.side_effect = healthy_probe
            InboxOnboardingActivation(self.team.id).run("scout")
        connect.assert_not_called()
        config.refresh_from_db()
        assert config.onboarding is not None
        assert config.onboarding["first_report"]["status"] == ("no_data" if source_enabled else "incomplete")
        assert (
            capture.return_value.__enter__.return_value.call_args.kwargs["properties"]["first_report_outcome"]
            == config.onboarding["first_report"]["status"]
        )
        if not source_enabled:
            probe.assert_not_called()
        assert (
            not SignalScoutConfig.objects.for_team(self.team.id)
            .filter(skill_name="signals-scout-first-report")
            .exists()
        )

    @parameterized.expand(
        [
            ("scout", 0, False, None),
            ("scout", 5, False, None),
            ("scout", 0, True, "test-terra"),
            ("scout", 5, True, "test-terra"),
            ("scout", 0, True, "control"),
            ("scout", 0, True, None),
            ("scout", 0, True, "test-terra", "flag_error"),
            ("scout", 5, True, "test-terra", "flag_error"),
            ("recommendations", 0, True, "test-terra"),
            ("recommendations", 5, True, "test-terra"),
            ("scout", 0, False, None, "workflow", True),
            ("recommendations", 0, False, None, "workflow", True),
        ]
    )
    def test_dispatch_retries_use_one_workflow_and_preserve_completed_jobs(
        self,
        job: str,
        retry_count: int,
        first_report: bool,
        arm: str | None,
        failure_source: str = "workflow",
        pilot: bool = False,
    ) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        config = SignalTeamConfig.objects.create(
            team=self.team,
            onboarding={
                "draft": {"activation_mode": "github_optional"} if pilot else {"setup_mode": "quick"},
                **({"first_report_scout": True} if first_report else {}),
                **({"first_report_variant": arm} if arm else {}),
                "completed_at": timezone.now().isoformat(),
                "activated_by": self.user.pk,
                "jobs": {"scout": "pending", "recommendations": "pending"},
            },
        )
        SignalScoutConfig.objects.create(team=self.team, skill_name="signals-scout-general", enabled=True, emit=True)
        client = MagicMock()
        client.start_workflow = AsyncMock()
        with (
            patch("products.signals.backend.onboarding_activation.sync_connect", return_value=client),
            patch(
                "products.signals.backend.first_report_experiment.posthoganalytics.get_feature_flag",
                return_value=arm or False,
            ) as flag,
            patch("products.signals.backend.first_report_experiment.ph_scoped_capture") as exposure,
            patch(
                "products.signals.backend.scout_harness.profile.builders.execute_hogql_query",
                return_value=MagicMock(results=[["$pageview", 100, 10, 20, 5, timezone.now(), timezone.now()]]),
            ),
            patch(
                "products.signals.backend.first_report_scout.execute_hogql_query",
                return_value=MagicMock(results=[[100, timezone.now()]]),
            ),
            patch("products.signals.backend.onboarding_activation.ph_scoped_capture") as capture,
            patch("products.signals.backend.onboarding_analytics.posthoganalytics.feature_enabled", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
            patch("products.signals.backend.temporal.agentic.scout_suggestions.stamp_requested"),
            patch(
                "posthoganalytics.get_feature_flag_payload",
                return_value={"enabled": True, "guaranteed_team_ids": [self.team.id]},
            ),
        ):
            if failure_source == "flag_error":
                flag.side_effect = RuntimeError("Flag evaluation unavailable")
            else:
                client.start_workflow.side_effect = RuntimeError("Temporarily unavailable")
            launch_inbox_onboarding_job.push_request(retries=retry_count)
            try:
                with patch.object(launch_inbox_onboarding_job, "retry", side_effect=Retry()), self.assertRaises(Retry):
                    launch_inbox_onboarding_job.run(self.team.id, job)
            finally:
                launch_inbox_onboarding_job.pop_request()
            config.refresh_from_db()
            assert config.onboarding is not None
            assert config.onboarding["jobs"][job] == ("failed" if retry_count == 5 else "pending")
            if job == "scout" and first_report and failure_source == "workflow":
                assert config.onboarding["first_report_activation_team_id"] == self.team.id
            if failure_source != "workflow":
                client.start_workflow.assert_not_called()
                if retry_count == 5:
                    assert config.onboarding["first_report"]["status"] == "incomplete"
            flag.side_effect = None
            flag.return_value = arm or False
            client.start_workflow.reset_mock(side_effect=True)
            activation = InboxOnboardingActivation(self.team.id)
            activation.run(job)
            activation.run(job)
            client.start_workflow.assert_awaited_once()
            dispatch = client.start_workflow.call_args.kwargs
            assert dispatch["id_reuse_policy"] == WorkflowIDReusePolicy.REJECT_DUPLICATE
            config.refresh_from_db()
            assert config.onboarding is not None
            assert config.onboarding["jobs"][job] == "started"
            config.onboarding["jobs"][job] = "pending"
            config.save()
            client.start_workflow.side_effect = WorkflowAlreadyStartedError(dispatch["id"], "workflow")
            activation.run(job)
        config.refresh_from_db()
        assert config.onboarding is not None
        assert config.onboarding["jobs"][job] == "started"
        assert client.start_workflow.call_args.kwargs["id"] == dispatch["id"]
        if job == "scout":
            started_skill = client.start_workflow.call_args.args[1].skill_name
            assert started_skill == ("signals-scout-first-report" if first_report else "signals-scout-general")
            exposures = exposure.return_value.__enter__.return_value.call_args_list
            assert {event.kwargs["properties"]["$feature_flag_response"] for event in exposures} == (
                {arm} if first_report and arm else set()
            )
            assert config.onboarding.get(DISPATCHED_VARIANT_KEY, "absent") == (
                (arm or None) if first_report else "absent"
            )
        assert SignalScoutConfig.objects.for_team(self.team.id).filter(
            skill_name="signals-scout-first-report"
        ).exists() is (job == "scout" and first_report)
        events = capture.return_value.__enter__.return_value.call_args_list
        assert [event.kwargs["properties"]["status"] for event in events] == (
            ["failed", "started", "started"] if retry_count == 5 else ["started", "started"]
        )
        assert all(event.kwargs["event"] == "self-driving onboarding job status changed" for event in events)
        assert all(event.kwargs["properties"]["job"] == job for event in events)
        assert all(event.kwargs["properties"]["setup_mode"] == "quick" for event in events)

    @parameterized.expand([("scout",), ("recommendations",)])
    def test_no_background_work_without_ai_consent(self, job: str) -> None:
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        config = SignalTeamConfig.objects.create(
            team=self.team,
            onboarding={
                "completed_at": timezone.now().isoformat(),
                "jobs": {"scout": "pending", "recommendations": "pending"},
            },
        )
        with (
            patch("products.signals.backend.onboarding_activation.sync_connect") as connect,
            patch("products.signals.backend.onboarding_activation.ph_scoped_capture") as capture,
            patch("products.signals.backend.onboarding_analytics.posthoganalytics.feature_enabled", return_value=None),
            self.captureOnCommitCallbacks(execute=True),
        ):
            InboxOnboardingActivation(self.team.id).run(job)
        connect.assert_not_called()
        config.refresh_from_db()
        assert config.onboarding is not None
        assert config.onboarding["jobs"][job] == "skipped"
        capture.return_value.__enter__.return_value.assert_called_once()
        assert (
            capture.return_value.__enter__.return_value.call_args.kwargs["properties"]["reason"]
            == "ai_consent_required"
        )

    @parameterized.expand(
        [
            ("stored_test_wins", "test", False, False, True),
            ("stored_control_wins", "control", True, False, False),
            ("no_variant_off_in_debug", None, True, True, False),
            ("no_variant_rollout_on", None, True, False, True),
            ("no_variant_rollout_off", None, False, False, False),
        ]
    )
    def test_automatic_direct_messages_enabled(
        self,
        _name: str,
        stored_variant: str | None,
        rollout_flag: bool,
        debug_mode: bool,
        expected: bool,
    ) -> None:
        if stored_variant is not None:
            other_team = Team.objects.create(organization=self.organization, name="Enrolled project")
            SignalTeamConfig.objects.create(team=other_team, onboarding={SLACK_DM_VARIANT_KEY: stored_variant})

        with (
            override_settings(DEBUG=debug_mode),
            patch(
                "products.signals.backend.slack_dm_experiment.feature_enabled_or_false",
                return_value=rollout_flag,
            ) as eval_rollout,
        ):
            assert automatic_direct_messages_enabled(self.team) is expected

        if stored_variant is None and not debug_mode:
            eval_rollout.assert_called_once()
            assert eval_rollout.call_args.args[:2] == (SLACK_DM_ROLLOUT_FLAG, str(self.organization.id))
            assert eval_rollout.call_args.kwargs["only_evaluate_locally"] is True
        else:
            eval_rollout.assert_not_called()
