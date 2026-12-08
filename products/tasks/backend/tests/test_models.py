import json
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, ClassVar

import time_machine
from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, OperationalError, connection
from django.test import SimpleTestCase, TestCase
from django.utils import timezone as django_timezone

from parameterized import parameterized

from posthog.models import Integration, Organization, Team
from posthog.models.integration import ERROR_TOKEN_REFRESH_FAILED
from posthog.models.organization import OrganizationMembership
from posthog.models.scoping import team_scope
from posthog.models.user import User
from posthog.models.user_integration import UserIntegration
from posthog.storage import object_storage

from products.tasks.backend.facade.profiles import (
    ContractCheck,
    GithubAccess,
    GithubResolution,
    PrAuthorship,
    Repository,
    SourceKind,
    TaskProfile,
    TaskRunOptions,
    TaskRunOptionsError,
    TaskSource,
    TaskSourceError,
    get_task_profile,
)
from products.tasks.backend.models import (
    ENDED_BY_STALE_SWEEP_STATE_KEY,
    LIVE_RUN_STALE_AFTER,
    MAX_PENDING_FOLLOWUP_CONTENT_CHARS,
    MAX_PENDING_FOLLOWUP_MESSAGES,
    MCP_GATEWAY_SERVER_ALLOWLIST_STATE_KEY,
    TASK_RUN_FINISH_REPORT_STATE_KEY,
    AgentEgressRegistration,
    MCPBuiltInAgentKey,
    SandboxEnvironment,
    SandboxSnapshot,
    Task,
    TaskOwnershipChangedError,
    TaskRun,
    TaskRunAlreadyLiveError,
    TaskThreadMessage,
    bump_task_activity,
)
from products.tasks.backend.run_options import run_options_record
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY
from products.tasks.backend.task_profiles import USER

SCOUT_PROFILE = get_task_profile("signals.scout")
SIGNAL_REPORT_PROFILE = get_task_profile("signals.custom_agent")
SLACK_PROFILE = get_task_profile("slack")

BUSINESS_KNOWLEDGE = get_task_profile("business_knowledge")
SOURCE_ID = uuid.UUID("5ab01f4d-5b1e-4990-9802-4f8792a76759")
FLOW_SOURCE = TaskSource(kind=SourceKind.HOG_FLOW, id=str(SOURCE_ID))
REPORT_PROFILE = replace(BUSINESS_KNOWLEDGE, key="test.report", source_kind=SourceKind.SIGNAL_REPORT)
POSTHOG_AI_BOT_PROFILE = replace(
    BUSINESS_KNOWLEDGE,
    key="test.posthog_ai_bot",
    origin_product="posthog_ai",
    github_resolution=GithubResolution.ALWAYS,
)
PI_PROFILE = replace(BUSINESS_KNOWLEDGE, key="test.pi", runtimes=("pi",))
NO_GITHUB_PROFILE = replace(
    BUSINESS_KNOWLEDGE,
    key="test.no_github",
    github_resolution=GithubResolution.NEVER,
    github_access=GithubAccess.NONE,
)
SUPPORT_AGENT_PROFILE = replace(BUSINESS_KNOWLEDGE, key="test.support_agent", mcp_agent="support")

# Far enough back that any bump is unambiguously forward, and stable so a test can assert the
# clock did *not* move.
STALE_ACTIVITY_AT = datetime(2020, 1, 1, tzinfo=UTC)

_VOLATILE_RUN_STATE_KEYS = frozenset({"startup_requested_at", TASK_OWNERSHIP_VERSION_STATE_KEY})


def _task_settings(task: Task) -> tuple:
    run = task.latest_run
    assert run is not None
    state = {key: value for key, value in run.state.items() if key not in _VOLATILE_RUN_STATE_KEYS}
    return (task.repository, task.repositories, task.json_schema, task.runtime, run.branch, state)


class TestTask(TestCase):
    organization: ClassVar[Organization]
    team: ClassVar[Team]

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Test Org")
        cls.team = Team.objects.create(organization=cls.organization, name="Test Team")

    @parameterized.expand(
        [
            (Task.OriginProduct.ERROR_TRACKING,),
            (Task.OriginProduct.EVAL_CLUSTERS,),
            (Task.OriginProduct.USER_CREATED,),
            (Task.OriginProduct.SUPPORT_QUEUE,),
            (Task.OriginProduct.SESSION_SUMMARIES,),
        ]
    )
    def test_task_creation_with_origin_products(self, origin_product):
        task = Task.objects.create(
            team=self.team,
            title="Test Task",
            description="Test Description",
            origin_product=origin_product,
        )
        self.assertEqual(task.team, self.team)
        self.assertEqual(task.title, "Test Task")
        self.assertEqual(task.description, "Test Description")
        self.assertEqual(task.origin_product, origin_product)

    @parameterized.expand(
        [
            ("missing_cloud", "", TaskRun.Environment.CLOUD, False),
            ("unknown_default_cloud", "unknown", None, False),
            ("retired_local", "automation", TaskRun.Environment.LOCAL, True),
        ]
    )
    def test_create_run_rejects_invalid_origin_product_only_in_cloud(
        self, _name, origin_product, environment, expected_run
    ):
        task = Task.objects.create(
            team=self.team,
            title="Test Task",
            description="Test Description",
            origin_product=origin_product,
        )

        if expected_run:
            run = task.create_run(environment=environment)
            self.assertEqual(run.environment, TaskRun.Environment.LOCAL)
        else:
            with self.assertRaisesRegex(ValueError, "unsupported origin"):
                task.create_run(environment=environment)

        self.assertEqual(TaskRun.objects.filter(task=task).exists(), expected_run)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_minimal(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Test Create and Run",
                description="Test Description",
                profile=USER,
                user_id=user.id,
                repository="posthog/posthog",
            )

        self.assertIsNotNone(task.id)
        self.assertEqual(task.title, "Test Create and Run")
        self.assertEqual(task.description, "Test Description")
        self.assertEqual(task.origin_product, Task.OriginProduct.USER_CREATED)
        self.assertEqual(task.team, self.team)
        self.assertEqual(task.created_by, user)
        self.assertEqual(task.repository, "posthog/posthog")

        mock_execute_workflow.assert_called_once()
        call_args = mock_execute_workflow.call_args
        self.assertEqual(call_args.kwargs["task_id"], str(task.id))
        self.assertEqual(call_args.kwargs["team_id"], self.team.id)
        self.assertEqual(call_args.kwargs["user_id"], user.id)
        self.assertIsNotNone(call_args.kwargs["run_id"])
        task_run = TaskRun.objects.get(id=call_args.kwargs["run_id"])
        self.assertEqual(task_run.task, task)
        self.assertEqual(task_run.status, TaskRun.Status.QUEUED)

    @parameterized.expand([("create_and_run",), ("create_without_run",)])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_task_creation_stores_the_profile_and_its_origin(self, entry: str, _mock_execute_workflow) -> None:
        user = User.objects.create(email=f"{entry}@test.com")

        task = getattr(Task, entry)(
            team=self.team, title="t", description="d", user_id=user.id, profile=BUSINESS_KNOWLEDGE
        )

        task.refresh_from_db()
        self.assertEqual(
            (task.origin_product, task.internal, task.profile),
            ("business_knowledge", True, "business_knowledge"),
        )

    @parameterized.expand(
        [
            ("model", {"model": "claude-sonnet-5"}, TaskRunOptions(model="claude-sonnet-5")),
            ("adapter", {"runtime_adapter": "codex"}, TaskRunOptions(adapter="codex")),
            ("reasoning_effort", {"reasoning_effort": "high"}, TaskRunOptions(reasoning_effort="high")),
            (
                "repositories",
                {"repositories": ["posthog/posthog"], "branch": "main"},
                TaskRunOptions(repositories=(Repository(name="posthog/posthog", initial_branch="main"),)),
            ),
            (
                "sandbox_template",
                {"sandbox_template": "autoresearch_base"},
                TaskRunOptions(sandbox_template="autoresearch_base"),
            ),
            ("output_schema", {"output_schema": {"type": "object"}}, TaskRunOptions(output_schema={"type": "object"})),
            ("idle_minutes", {"inactivity_timeout_seconds": 300}, TaskRunOptions(idle_minutes=5)),
            ("github_access", {"github_read_access": True}, TaskRunOptions(github_access=GithubAccess.READ)),
            ("mcp_scopes", {"posthog_mcp_scopes": "read_only"}, TaskRunOptions(mcp_scopes="read_only")),
            ("permission_mode", {"initial_permission_mode": "plan"}, TaskRunOptions(permission_mode="plan")),
            ("context_window", {"extra_run_state": {"context_window": "1m"}}, TaskRunOptions(context_window="1m")),
            ("fast_mode", {"extra_run_state": {"fast_mode": True}}, TaskRunOptions(fast_mode=True)),
            ("auto_publish", {"extra_run_state": {"auto_publish": True}}, TaskRunOptions(auto_publish=True)),
            (
                "pr_authorship_mode",
                {"extra_run_state": {"pr_authorship_mode": "user"}},
                TaskRunOptions(pr_authorship_mode=PrAuthorship.USER),
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_options_build_the_same_task_as_the_legacy_arguments(
        self, name: str, legacy_kwargs: dict, options: TaskRunOptions, _mock_execute_workflow
    ) -> None:
        user = User.objects.create(email=f"{name}@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})
        create = partial(
            Task.create_and_run,
            team=self.team,
            title="t",
            description="d",
            user_id=user.id,
            profile=USER,
        )

        legacy = create(**legacy_kwargs)
        from_options = create(options=options)
        legacy.refresh_from_db()
        from_options.refresh_from_db()

        self.assertEqual(_task_settings(from_options), _task_settings(legacy))
        self.assertEqual((legacy.options, from_options.options), (None, run_options_record(options)))

    @parameterized.expand(
        [
            ("same_argument", {"model": "claude-sonnet-5"}, TaskRunOptions(model="claude-opus-5")),
            (
                "repository_and_repositories",
                {"repository": "posthog/posthog"},
                TaskRunOptions(repositories=(Repository(name="posthog/posthog-js"),)),
            ),
            ("non_default_scopes", {"posthog_mcp_scopes": "read_only"}, TaskRunOptions(mcp_scopes="full")),
            ("run_state_key", {"extra_run_state": {"fast_mode": True}}, TaskRunOptions(fast_mode=False)),
            (
                "template_in_run_state",
                {"extra_run_state": {"sandbox_template": "default_base"}},
                TaskRunOptions(sandbox_template="autoresearch_base"),
            ),
            (
                "setting_in_run_state",
                {"extra_run_state": {"model": "claude-opus-5"}},
                TaskRunOptions(model="claude-sonnet-5"),
            ),
            (
                "no_github_access_with_read_argument",
                {"github_read_access": True},
                TaskRunOptions(github_access=GithubAccess.NONE),
            ),
            (
                "no_github_access_with_read_run_state",
                {"extra_run_state": {"github_read_access": True}},
                TaskRunOptions(github_access=GithubAccess.NONE),
            ),
        ]
    )
    def test_run_options_refuse_a_setting_they_cannot_apply(
        self, name: str, legacy_kwargs: dict, options: TaskRunOptions
    ) -> None:
        user = User.objects.create(email=f"{name}@test.com")

        with self.assertRaises(TaskRunOptionsError):
            Task.create_and_run(
                team=self.team,
                title="t",
                description="d",
                user_id=user.id,
                profile=USER,
                options=options,
                **legacy_kwargs,
            )

        self.assertFalse(Task.objects.filter(team=self.team).exists())

    @parameterized.expand(
        [
            ("run_unset", "create_and_run", None, True),
            ("run_none", "create_and_run", GithubAccess.NONE, False),
            ("run_read", "create_and_run", GithubAccess.READ, True),
            ("run_write", "create_and_run", GithubAccess.WRITE, True),
            ("without_run_none", "create_without_run", GithubAccess.NONE, False),
            ("without_run_write", "create_without_run", GithubAccess.WRITE, True),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_github_access_none_attaches_no_github_integration(
        self, name: str, entry: str, github_access: GithubAccess | None, attached: bool, _mock_execute_workflow
    ) -> None:
        user = User.objects.create(email=f"{name}@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        task = getattr(Task, entry)(
            team=self.team,
            title="t",
            description="d",
            user_id=user.id,
            profile=USER,
            options=TaskRunOptions(github_access=github_access) if github_access else None,
        )

        task.refresh_from_db()
        self.assertEqual(task.github_integration_id is not None, attached)

    @parameterized.expand([("empty", []), ("one_server", ["server-1"])])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_run_options_keep_the_mcp_server_allowlist(
        self, name: str, server_ids: list[str], _mock_execute_workflow
    ) -> None:
        user = User.objects.create(email=f"{name}@test.com")
        create = partial(
            Task.create_and_run,
            team=self.team,
            title="t",
            description="d",
            user_id=user.id,
            profile=get_task_profile("workflow"),
            source=FLOW_SOURCE,
            mcp_builtin_agent_key="workflow",
        )

        legacy = create(mcp_gateway_server_ids=server_ids)
        from_options = create(options=TaskRunOptions(mcp_server_ids=tuple(server_ids)))

        self.assertEqual(
            (
                (legacy.state or {}).get(MCP_GATEWAY_SERVER_ALLOWLIST_STATE_KEY),
                (from_options.state or {}).get(MCP_GATEWAY_SERVER_ALLOWLIST_STATE_KEY),
            ),
            (server_ids, server_ids),
        )

    @parameterized.expand(
        [
            ("runtime", TaskRunOptions(runtime="pi"), USER, ("pi", [])),
            (
                "repositories",
                TaskRunOptions(repositories=(Repository(name="posthog/posthog"),)),
                USER,
                ("acp", ["posthog/posthog"]),
            ),
            ("profile_runtime", None, PI_PROFILE, ("pi", [])),
            (
                "profile_runtime_with_options",
                TaskRunOptions(repositories=(Repository(name="posthog/posthog"),)),
                PI_PROFILE,
                ("pi", ["posthog/posthog"]),
            ),
        ]
    )
    def test_create_without_run_applies_task_settings(
        self,
        name: str,
        options: TaskRunOptions | None,
        profile: TaskProfile,
        expected: tuple[str, list[str]],
    ) -> None:
        user = User.objects.create(email=f"{name}@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        task = Task.create_without_run(
            team=self.team, title="t", description="d", user_id=user.id, profile=profile, options=options
        )

        task.refresh_from_db()
        self.assertEqual((task.runtime, task.repositories), expected)

    @parameterized.expand(
        [
            ("model", TaskRunOptions(model="claude-sonnet-5")),
            ("read_only", TaskRunOptions(github_access=GithubAccess.READ, mcp_scopes="read_only")),
            (
                "initial_branch",
                TaskRunOptions(repositories=(Repository(name="posthog/posthog", initial_branch="main"),)),
            ),
        ]
    )
    def test_create_without_run_refuses_settings_that_need_a_run(self, name: str, options: TaskRunOptions) -> None:
        user = User.objects.create(email=f"{name}@test.com")

        with self.assertRaises(TaskRunOptionsError):
            Task.create_without_run(
                team=self.team,
                title="t",
                description="d",
                user_id=user.id,
                profile=USER,
                options=options,
            )

        self.assertFalse(Task.objects.filter(team=self.team).exists())

    @parameterized.expand(
        [
            (SourceKind.SIGNAL_REPORT, get_task_profile("signals.inbox")),
            (SourceKind.HOG_FLOW, get_task_profile("workflow")),
            (SourceKind.LOOP, replace(USER, key="test.loop_source", source_kind=SourceKind.LOOP)),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_task_creation_stores_its_source(
        self, kind: SourceKind, profile: TaskProfile, _mock_execute_workflow
    ) -> None:
        from products.signals.backend.models import SignalReport

        user = User.objects.create(email=f"{kind}@test.com")
        source_id = SignalReport.objects.create(team=self.team).id if kind == SourceKind.SIGNAL_REPORT else SOURCE_ID

        task = Task.create_and_run(
            team=self.team,
            title="t",
            description="d",
            user_id=user.id,
            profile=profile,
            source=TaskSource(kind=kind, id=str(source_id)),
        )

        task.refresh_from_db()
        expected_old_columns = {
            SourceKind.SIGNAL_REPORT: (source_id, None),
            SourceKind.HOG_FLOW: (None, source_id),
            SourceKind.LOOP: (None, None),
        }[kind]
        self.assertEqual((task.signal_report_id, task.hog_flow_id), expected_old_columns)
        self.assertEqual((task.source_kind, task.source_id), (kind.value, str(source_id)))

    @parameterized.expand(
        [
            (
                "signal_report_id",
                get_task_profile("signals.inbox"),
                {"signal_report_id": "report"},
                SourceKind.SIGNAL_REPORT,
            ),
            ("hog_flow_id", get_task_profile("workflow"), {"hog_flow_id": SOURCE_ID}, SourceKind.HOG_FLOW),
            ("no_source", USER, {}, None),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_task_creation_stores_the_source_given_as_old_columns(
        self, name: str, profile: TaskProfile, columns: dict, kind: SourceKind | None, _mock_execute_workflow
    ) -> None:
        from products.signals.backend.models import SignalReport

        user = User.objects.create(email=f"{name}@test.com")
        report_id = SignalReport.objects.create(team=self.team).id
        columns = {key: str(report_id) if value == "report" else value for key, value in columns.items()}

        task = Task.create_and_run(
            team=self.team,
            title="t",
            description="d",
            user_id=user.id,
            profile=profile,
            **columns,
        )

        task.refresh_from_db()
        expected_id = {None: None, SourceKind.SIGNAL_REPORT: str(report_id), SourceKind.HOG_FLOW: str(SOURCE_ID)}[kind]
        self.assertEqual((task.source_kind, task.source_id), (kind.value if kind else None, expected_id))

    @parameterized.expand([("key", "scout-trial:1"), ("no_key", None)])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_task_creation_copies_the_origin_key_to_the_idempotency_key(
        self, name: str, origin_key: str | None, _mock_execute_workflow
    ) -> None:
        user = User.objects.create(email=f"{name}@test.com")

        task = Task.create_and_run(
            team=self.team,
            title="t",
            description="d",
            user_id=user.id,
            profile=USER,
            origin_key=origin_key,
        )

        task.refresh_from_db()
        self.assertEqual((task.origin_key, task.idempotency_key), (origin_key, origin_key))

    @parameterized.expand(
        [
            ("source_and_column", {"profile": USER, "hog_flow_id": SOURCE_ID, "source": FLOW_SOURCE}),
            ("both_old_columns", {"profile": USER, "signal_report_id": str(SOURCE_ID), "hog_flow_id": SOURCE_ID}),
            ("profile_takes_no_source", {"profile": BUSINESS_KNOWLEDGE, "source": FLOW_SOURCE}),
            ("profile_takes_no_legacy_source", {"profile": BUSINESS_KNOWLEDGE, "hog_flow_id": SOURCE_ID}),
            (
                "profile_given_both_columns",
                {"profile": REPORT_PROFILE, "signal_report_id": str(SOURCE_ID), "hog_flow_id": SOURCE_ID},
            ),
        ]
    )
    def test_task_creation_refuses_a_source_it_cannot_take(self, name: str, kwargs: dict) -> None:
        user = User.objects.create(email=f"{name}@test.com")

        with self.assertRaises(TaskSourceError):
            Task.create_and_run(team=self.team, title="t", description="d", user_id=user.id, **kwargs)

        self.assertFalse(Task.objects.filter(team=self.team).exists())

    @parameterized.expand([("committed", False), ("rolled_back", True)])
    def test_create_and_run_captures_only_committed_tasks(self, _name: str, rolled_back: bool) -> None:
        user = User.objects.create(email="task-creator@example.com")

        def before_dispatch(_run_id: uuid.UUID) -> None:
            if rolled_back:
                raise RuntimeError("Synthetic preparation failure")

        with patch("products.tasks.backend.models.posthoganalytics.capture") as capture:
            with self.captureOnCommitCallbacks(execute=True):
                expected_error = (
                    self.assertRaisesRegex(RuntimeError, "Synthetic preparation failure")
                    if rolled_back
                    else nullcontext()
                )
                with expected_error:
                    Task.create_and_run(
                        team=self.team,
                        title="Task creation capture",
                        description="Test description",
                        profile=USER,
                        user_id=user.id,
                        start_workflow=False,
                        before_task_dispatch=before_dispatch,
                    )
                self.assertFalse(any(call.kwargs["event"] == "task_created" for call in capture.call_args_list))

            created = [call for call in capture.call_args_list if call.kwargs["event"] == "task_created"]
            self.assertEqual(len(created), 0 if rolled_back else 1)
        self.assertEqual(Task.objects.filter(team=self.team, title="Task creation capture").exists(), not rolled_back)

    @parameterized.expand(
        [
            ("unresolved_with_dedicated_url", {}, True, True),
            ("unresolved_without_dedicated_url", {}, False, False),
            ("null_with_dedicated_url", {"use_dedicated_stream": None}, True, True),
            ("pinned_true_without_dedicated_url", {"use_dedicated_stream": True}, False, True),
            ("pinned_false_with_dedicated_url", {"use_dedicated_stream": False}, True, False),
        ]
    )
    def test_create_and_run_pins_stream_routing(
        self,
        _name: str,
        extra_state: dict[str, bool | None],
        dedicated_url_set: bool,
        expected_routing: bool,
    ) -> None:
        user = User.objects.create(email="stream-routing@example.com", distinct_id="synthetic-stream-routing-user")

        with self.settings(TASKS_REDIS_URL=settings.REDIS_URL if dedicated_url_set else None):
            task = Task.create_and_run(
                team=self.team,
                title="Stream routing task",
                description="Test description",
                profile=USER,
                user_id=user.id,
                start_workflow=False,
                extra_run_state=extra_state,
            )

        self.assertIs(TaskRun.objects.get(task=task).state["use_dedicated_stream"], expected_routing)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_accepts_a_repository_list(self, mock_execute_workflow):
        # Provisioning clones `repositories` and keys snapshot reuse on it, while older readers
        # still take `repository`. A creation path that sets only one of them either clones
        # nothing or clones only the first repo, so the two must always agree. The scout origin is
        # the caller that passes only the list, and GitHub resolution keys on the singular column,
        # so a pinned scout run only gets the integration it clones with if that column is set.
        user = User.objects.create(email="test@test.com")
        integration = Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Multi-repo run",
                description="Test Description",
                profile=SCOUT_PROFILE,
                user_id=user.id,
                repositories=["PostHog/PostHog", "posthog/posthog-js"],
            )

        self.assertEqual(task.repositories, ["posthog/posthog", "posthog/posthog-js"])
        self.assertEqual(task.repository, "posthog/posthog")
        self.assertEqual(task.github_integration_id, integration.id)
        state = TaskRun.objects.get(id=mock_execute_workflow.call_args.kwargs["run_id"]).state
        self.assertEqual(state["repositories"], ["posthog/posthog", "posthog/posthog-js"])

    @parameterized.expand(
        [
            ("granted", ["PostHog/pr-assets", "posthog/posthog"], ["posthog/posthog", "posthog/pr-assets"]),
            ("nothing_granted", [], None),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_keeps_github_access_apart_from_the_clone_list(
        self, _name: str, granted: list[str], expected_access: list[str] | None, mock_execute_workflow
    ):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Implementation",
                description="Test Description",
                profile=SIGNAL_REPORT_PROFILE,
                user_id=user.id,
                repository="posthog/posthog",
                github_access_repositories=granted,
            )

        self.assertEqual(task.repositories, ["posthog/posthog"])
        state = TaskRun.objects.get(id=mock_execute_workflow.call_args.kwargs["run_id"]).state
        self.assertEqual(state["repositories"], ["posthog/posthog"])
        self.assertEqual(state.get("github_access_repositories"), expected_access)

    @parameterized.expand(
        [
            ("read_access", "github_read_access", True),
            ("read_scope", "github_token_scope", "read"),
            ("push_scope", "github_token_scope", "push"),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_threads_scoped_github_grant_into_state(self, _name, grant, value, mock_execute_workflow):
        from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import (  # noqa: PLC0415 — activities import the workflow stack; keep it off this module's import path
            TaskProcessingContext,
        )

        user = User.objects.create(email="test@test.com")

        with self.captureOnCommitCallbacks(execute=True):
            Task.create_and_run(
                team=self.team,
                title="Scout run",
                description="repo-less run wanting gh evidence access",
                profile=SIGNAL_REPORT_PROFILE,
                user_id=user.id,
                **{grant: value},
            )

        state = TaskRun.objects.get(id=mock_execute_workflow.call_args.kwargs["run_id"]).state
        # Provisioning reads the flag back only through this property — the writer and reader agree
        # on nothing but the state key, and a drift on either side silently drops the token.
        ctx = TaskProcessingContext(
            task_id="t",
            run_id="r",
            team_id=1,
            team_uuid="u",
            organization_id="o",
            github_integration_id=None,
            repository=None,
            distinct_id="d",
            state=state,
        )
        self.assertEqual(getattr(ctx, grant), value)

        with self.captureOnCommitCallbacks(execute=True):
            Task.create_and_run(
                team=self.team,
                title="Plain run",
                description="no gh access requested",
                profile=SIGNAL_REPORT_PROFILE,
                user_id=user.id,
            )
        state = TaskRun.objects.get(id=mock_execute_workflow.call_args.kwargs["run_id"]).state
        self.assertNotIn(grant, state)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_threads_initial_permission_mode_into_state(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Slack Task",
                description="Slack Description",
                profile=SLACK_PROFILE,
                user_id=user.id,
                repository="posthog/posthog",
                runtime=Task.Runtime.PI,
                initial_permission_mode="bypassPermissions",
            )

        run_id = mock_execute_workflow.call_args.kwargs["run_id"]
        task_run = TaskRun.objects.get(id=run_id)
        self.assertEqual(task_run.state["initial_permission_mode"], "bypassPermissions")
        self.assertEqual(task.runtime, Task.Runtime.PI)
        self.assertEqual(task.origin_product, Task.OriginProduct.SLACK)

    @parameterized.expand(
        [
            ("unknown", {"sandbox_template": "no_such_template"}),
            ("vm", {"sandbox_template": "vm_base"}),
            ("vm_via_extra_run_state", {"extra_run_state": {"sandbox_template": "vm_base"}}),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_rejects_a_template_a_caller_may_not_select(self, _name, kwargs, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.assertRaises(ValueError):
            Task.create_and_run(
                team=self.team,
                title="Slack Task",
                description="Slack Description",
                profile=SLACK_PROFILE,
                user_id=user.id,
                repository="posthog/posthog",
                **kwargs,
            )

        mock_execute_workflow.assert_not_called()
        self.assertEqual(Task.objects.count(), 0)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_keeps_the_template_when_extra_run_state_carries_null(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            Task.create_and_run(
                team=self.team,
                title="Slack Task",
                description="Slack Description",
                profile=SLACK_PROFILE,
                user_id=user.id,
                repository="posthog/posthog",
                sandbox_template="autoresearch_base",
                extra_run_state={"sandbox_template": None},
            )

        state = TaskRun.objects.get(id=mock_execute_workflow.call_args.kwargs["run_id"]).state
        self.assertEqual(state["sandbox_template"], "autoresearch_base")

    @parameterized.expand(
        [
            (get_task_profile("signals.chat"), False),
            (get_task_profile("signals.custom_agent"), False),
            (get_task_profile("signals.scout_suggestions"), False),
            (get_task_profile("autoresearch.training"), False),
            (get_task_profile("account_audit"), False),
            (get_task_profile("workflow"), False),
            (get_task_profile("conversations.support_reply"), False),
            (get_task_profile("task_analysis"), False),
            (get_task_profile("space_setup"), False),
            (get_task_profile("user"), True),
            (get_task_profile("slack"), True),
            (get_task_profile("image_builder"), True),
            (get_task_profile("signals.scout"), True),
            (NO_GITHUB_PROFILE, False),
            (
                replace(
                    BUSINESS_KNOWLEDGE,
                    key="test.github_with_repository",
                    github_resolution=GithubResolution.WITH_REPOSITORY,
                ),
                False,
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_attaches_github_to_a_repo_less_task_only_for_opted_in_profiles(
        self, profile, attaches_github, mock_execute_workflow
    ):
        user = User.objects.create(email="test@test.com")
        integration = Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Repo-less task",
                description="No repository",
                profile=profile,
                source=FLOW_SOURCE if profile.source_kind == SourceKind.HOG_FLOW else None,
                user_id=user.id,
            )

        self.assertEqual(task.github_integration, integration if attaches_github else None)
        self.assertIsNone(task.github_user_integration)

    @parameterized.expand(
        [
            ("runtime", PI_PROFILE, None, ("pi", "default_base")),
            ("runtime_also_in_options", PI_PROFILE, TaskRunOptions(runtime="pi"), ("pi", "default_base")),
            (
                "template",
                replace(BUSINESS_KNOWLEDGE, key="test.autoresearch", sandbox_templates=("autoresearch_base",)),
                None,
                ("acp", "autoresearch_base"),
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_takes_the_default_runtime_and_template_from_the_profile(
        self,
        _name: str,
        profile: TaskProfile,
        options: TaskRunOptions | None,
        expected: tuple[str, str],
        mock_execute_workflow,
    ):
        user = User.objects.create(email="defaults@test.com")

        with (
            patch.dict("products.tasks.backend.facade.profiles._profiles", {profile.key: profile}),
            self.captureOnCommitCallbacks(execute=True),
        ):
            task = Task.create_and_run(
                team=self.team,
                title="Profile defaults",
                description="Picks no runtime or template",
                profile=profile,
                user_id=user.id,
                options=options,
            )

        state = TaskRun.objects.get(id=mock_execute_workflow.call_args.kwargs["run_id"]).state
        self.assertEqual((task.runtime, state.get("sandbox_template")), expected)

    @parameterized.expand(
        [
            ("run_in_log_mode", "create_and_run", frozenset(), True),
            ("run_with_the_check_enforced", "create_and_run", frozenset({ContractCheck.RUNTIMES}), False),
            ("run_with_another_check_enforced", "create_and_run", frozenset({ContractCheck.IDLE_MINUTES}), True),
            ("without_run_in_log_mode", "create_without_run", frozenset(), True),
            ("without_run_with_the_check_enforced", "create_without_run", frozenset({ContractCheck.RUNTIMES}), False),
            (
                "without_run_with_another_check_enforced",
                "create_without_run",
                frozenset({ContractCheck.SANDBOX_TEMPLATES}),
                True,
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_task_creation_checks_run_options_against_the_profile(
        self, name: str, entry: str, enforced: frozenset[ContractCheck], created: bool, _mock_execute_workflow
    ) -> None:
        user = User.objects.create(email=f"{name}@test.com")
        profile = replace(BUSINESS_KNOWLEDGE, key="test.checked", enforced_checks=enforced)

        with patch.dict("products.tasks.backend.facade.profiles._profiles", {profile.key: profile}):
            create = partial(
                getattr(Task, entry),
                team=self.team,
                title="t",
                description="d",
                profile=profile,
                user_id=user.id,
                options=TaskRunOptions(runtime="pi"),
            )
            if created:
                self.assertEqual(create().runtime, "pi")
            else:
                with self.assertRaises(TaskRunOptionsError):
                    create()

        self.assertEqual(Task.objects.filter(team=self.team).exists(), created)

    @parameterized.expand([("caller_passes_the_key", "support"), ("caller_passes_none", None)])
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_takes_the_agent_key_from_the_profile(
        self, _name: str, passed_key: MCPBuiltInAgentKey | None, _mock_execute_workflow
    ):
        user = User.objects.create(email="agent@test.com")

        with (
            patch.dict(
                "products.tasks.backend.facade.profiles._profiles",
                {SUPPORT_AGENT_PROFILE.key: SUPPORT_AGENT_PROFILE},
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            task = Task.create_and_run(
                team=self.team,
                title="Agent task",
                description="Runs as the support agent",
                profile=SUPPORT_AGENT_PROFILE,
                user_id=user.id,
                mcp_builtin_agent_key=passed_key,
            )

            self.assertEqual(task.mcp_builtin_agent_key, "support")

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_run_keeps_the_previous_template_and_refuses_a_forbidden_one(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Slack Task",
                description="Slack Description",
                profile=SLACK_PROFILE,
                user_id=user.id,
                repository="posthog/posthog",
                sandbox_template="autoresearch_base",
            )
        first_run = TaskRun.objects.get(id=mock_execute_workflow.call_args.kwargs["run_id"])
        self.assertEqual(first_run.state["sandbox_template"], "autoresearch_base")

        with self.captureOnCommitCallbacks(execute=True):
            task.runs.update(status=TaskRun.Status.COMPLETED)
            later_run = task.create_run()
            task.runs.update(status=TaskRun.Status.COMPLETED)
            null_run = task.create_run(extra_state={"sandbox_template": None})
            task.runs.update(status=TaskRun.Status.COMPLETED)

        self.assertEqual(later_run.state["sandbox_template"], "autoresearch_base")
        self.assertEqual(null_run.state["sandbox_template"], "autoresearch_base")

        with self.assertRaises(ValueError):
            task.create_run(extra_state={"sandbox_template": "vm_base"})
        self.assertEqual(TaskRun.objects.filter(task=task).count(), 3)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_threads_attribution_stamps_into_state(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            Task.create_and_run(
                team=self.team,
                title="Signal Task",
                description="Signal Description",
                profile=SIGNAL_REPORT_PROFILE,
                user_id=user.id,
                repository="posthog/posthog",
                ai_stage="research",
                ai_agent_name="signals-scout-errors",
            )

        run_id = mock_execute_workflow.call_args.kwargs["run_id"]
        task_run = TaskRun.objects.get(id=run_id)
        self.assertEqual(task_run.state["ai_stage"], "research")
        self.assertEqual(task_run.state["ai_agent_name"], "signals-scout-errors")

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_omits_attribution_stamps_when_not_provided(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            Task.create_and_run(
                team=self.team,
                title="Plain Task",
                description="Plain Description",
                profile=USER,
                user_id=user.id,
                repository="posthog/posthog",
            )

        run_id = mock_execute_workflow.call_args.kwargs["run_id"]
        task_run = TaskRun.objects.get(id=run_id)
        self.assertNotIn("ai_stage", task_run.state)
        self.assertNotIn("ai_agent_name", task_run.state)

    def test_create_run_stamps_inbox_on_a_report_linked_signal_report_task(self):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        task = Task.objects.create(
            team=self.team,
            title="Discuss report",
            description="From the Inbox",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            signal_report=report,
        )

        run = task.create_run(mode="interactive")

        self.assertEqual(run.state["ai_stage"], "inbox")

    def test_create_run_leaves_a_bare_signal_report_task_unstamped(self):
        # The origin is client-settable; only the report link proves an Inbox run.
        task = Task.objects.create(
            team=self.team,
            title="Bare signal_report",
            description="No report link",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )

        run = task.create_run(mode="interactive")

        self.assertNotIn("ai_stage", run.state)

    def test_create_run_turns_live_context_off_on_every_knowledge_writer_run(self):
        task = Task.objects.create(
            team=self.team,
            title="Docs for a merged PR",
            description="Writer",
            origin_product=Task.OriginProduct.KNOWLEDGE_WRITER,
        )

        first_run = task.create_run(extra_state={"include_live_context": True})
        task.runs.update(status=TaskRun.Status.COMPLETED)
        later_run = task.create_run(mode="background")

        self.assertIs(first_run.state["include_live_context"], False)
        self.assertIs(later_run.state["include_live_context"], False)

    def test_create_run_keeps_the_pipeline_stage_over_the_interactive_stamp(self):
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        task = Task.objects.create(
            team=self.team,
            title="Auto-started implementation",
            description="Pipeline",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            signal_report=report,
        )

        run = task.create_run(extra_state={"ai_stage": "implementation"})

        self.assertEqual(run.state["ai_stage"], "implementation")

    def test_create_run_leaves_a_pipeline_created_task_unstamped(self):
        # Stamping a pipeline-created task would move a rerun of self-driving work onto the
        # interactive cap.
        from products.signals.backend.models import SignalReport

        report = SignalReport.objects.create(team=self.team)
        task = Task.objects.create(
            team=self.team,
            title="Auto-started implementation",
            description="Pipeline",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
            signal_report=report,
            internal=True,
        )

        run = task.create_run(mode="interactive")

        self.assertNotIn("ai_stage", run.state)

    @parameterized.expand(
        [
            ("signals_chat", Task.OriginProduct.SIGNALS_CHAT, False, "interactive", "chat"),
            (
                "internal_scout_suggestions",
                Task.OriginProduct.SIGNALS_SCOUT_SUGGESTIONS,
                True,
                "background",
                "scout_suggestions",
            ),
        ]
    )
    def test_create_run_stamps_the_signals_stage_for_its_origin(self, _name, origin_product, internal, mode, stage):
        task = Task.objects.create(
            team=self.team,
            title="Signals task",
            description="Stageless run",
            origin_product=origin_product,
            internal=internal,
        )

        run = task.create_run(mode=mode)

        self.assertEqual(run.state["ai_stage"], stage)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_omits_permission_mode_when_not_provided(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            Task.create_and_run(
                team=self.team,
                title="Plain Task",
                description="Plain Description",
                profile=USER,
                user_id=user.id,
                repository="posthog/posthog",
            )

        run_id = mock_execute_workflow.call_args.kwargs["run_id"]
        task_run = TaskRun.objects.get(id=run_id)
        self.assertNotIn("initial_permission_mode", task_run.state)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_with_repository(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Test Task",
                description="Test Description",
                profile=USER,
                user_id=user.id,
                repository="posthog/posthog-js",
            )

        self.assertEqual(task.repository, "posthog/posthog-js")

        mock_execute_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_invalid_repository_format(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        with self.assertRaises(ValidationError) as cm:
            Task.create_and_run(
                team=self.team,
                title="Test Task",
                description="Test Description",
                profile=USER,
                user_id=user.id,
                repository="invalid-format",
            )

        self.assertIn("Format for repository is organization/repo", str(cm.exception))
        mock_execute_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_public_repo_without_integration(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Test Task",
                description="Test Description",
                profile=USER,
                user_id=user.id,
                repository="posthog/hedgebox",
            )

        self.assertEqual(task.repository, "posthog/hedgebox")
        self.assertIsNone(task.github_integration)
        mock_execute_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_private_second_repository_without_integration_raises(self, mock_execute_workflow):
        # Every entry is cloned, so checking only the first one lets a private second repository
        # through and the run fails on its clone instead of at creation.
        user = User.objects.create(email="test@test.com")

        with self.assertRaises(ValueError):
            Task.create_and_run(
                team=self.team,
                title="Test Task",
                description="Test Description",
                profile=USER,
                user_id=user.id,
                repositories=["posthog/hedgebox", "acme/private"],
            )

        mock_execute_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_non_public_repo_without_integration_raises(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")

        with self.assertRaises(ValueError) as cm:
            Task.create_and_run(
                team=self.team,
                title="Test Task",
                description="Test Description",
                profile=USER,
                user_id=user.id,
                repository="posthog/posthog",
            )

        self.assertIn("does not have a GitHub integration", str(cm.exception))
        mock_execute_workflow.assert_not_called()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_with_github_integration(self, mock_execute_workflow):
        user = User.objects.create(email="test@test.com")
        integration = Integration.objects.create(team=self.team, kind="github", config={})

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Test Task",
                description="Test Description",
                profile=USER,
                user_id=user.id,
                repository="posthog/posthog",
            )

        self.assertEqual(task.github_integration, integration)
        mock_execute_workflow.assert_called_once()

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_signal_report_falls_back_to_user_integration(self, mock_execute_workflow):
        # Signal reports are BOT-authored. A broken team installation must not override the
        # healthy user integration that repository selection used for the report.
        user = User.objects.create(email="signal-report@test.com")
        OrganizationMembership.objects.create(user=user, organization=self.organization)
        Integration.objects.create(
            team=self.team,
            kind="github",
            errors=ERROR_TOKEN_REFRESH_FAILED,
            config={"installation_unavailable_since": 1},
        )
        user_integration = UserIntegration.objects.create(
            user=user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            integration_id="install-1",
            config={"installation_id": "install-1"},
            sensitive_config={"access_token": "ghs_user_install"},
            repository_cache=[{"full_name": "posthog/posthog", "id": 1}],
        )

        with self.captureOnCommitCallbacks(execute=True):
            task = Task.create_and_run(
                team=self.team,
                title="Signal Report",
                description="Research",
                profile=SIGNAL_REPORT_PROFILE,
                user_id=user.id,
                repository="posthog/posthog",
            )

        self.assertIsNone(task.github_integration)
        self.assertEqual(task.github_user_integration, user_integration)
        mock_execute_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("connected_creator", True, get_task_profile("posthog_ai"), "user"),
            ("creator_without_personal_github", False, get_task_profile("posthog_ai"), "bot"),
            ("profile_without_user_authorable_prs", True, POSTHOG_AI_BOT_PROFILE, None),
        ]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_posthog_ai_authorship_follows_the_creators_personal_github(
        self, _name, connected, profile, expected_mode, mock_execute_workflow
    ):
        user = User.objects.create(email="phai@test.com")
        OrganizationMembership.objects.create(user=user, organization=self.organization)
        user_integration = (
            UserIntegration.objects.create(
                user=user,
                kind=UserIntegration.IntegrationKind.GITHUB,
                integration_id="install-1",
                config={},
                sensitive_config={"user_access_token": "at", "user_refresh_token": "rt"},
            )
            if connected
            else None
        )

        with (
            patch.dict("products.tasks.backend.facade.profiles._profiles", {profile.key: profile}),
            self.captureOnCommitCallbacks(execute=True),
        ):
            task = Task.create_and_run(
                team=self.team, title="PostHog AI", description="Repo-less", profile=profile, user_id=user.id
            )

        self.assertIsNone(task.github_integration)
        self.assertEqual(task.github_user_integration, user_integration)
        state = TaskRun.objects.get(id=mock_execute_workflow.call_args.kwargs["run_id"]).state
        self.assertEqual(state.get("pr_authorship_mode"), expected_mode)

    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_signal_report_raises_when_no_integration_anywhere(self, mock_execute_workflow):
        user = User.objects.create(email="signal-no-int@test.com")
        OrganizationMembership.objects.create(user=user, organization=self.organization)

        with self.assertRaises(ValueError) as cm:
            Task.create_and_run(
                team=self.team,
                title="Signal Report",
                description="Research",
                profile=SIGNAL_REPORT_PROFILE,
                user_id=user.id,
                repository="posthog/posthog",
            )

        self.assertIn("does not have a GitHub integration", str(cm.exception))
        mock_execute_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("posthog-repo",),
            ("noslashhere",),
        ]
    )
    def test_repository_validation_fails_without_slash(self, repository):
        with self.assertRaises(ValidationError) as cm:
            Task.objects.create(
                team=self.team,
                title="Test Task",
                description="Description",
                origin_product=Task.OriginProduct.USER_CREATED,
                repository=repository,
            )

        self.assertIn("Format for repository is organization/repo", str(cm.exception))

    @parameterized.expand(
        [
            ("PostHog/posthog", "posthog/posthog"),
            ("posthog/PostHog-JS", "posthog/posthog-js"),
            ("PostHog/PostHog", "posthog/posthog"),
            ("POSTHOG/POSTHOG-JS", "posthog/posthog-js"),
            ("posthog/posthog-js", "posthog/posthog-js"),
        ]
    )
    def test_repository_converts_to_lowercase(self, input_repo, expected_repo):
        task = Task.objects.create(
            team=self.team,
            title="Test Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
            repository=input_repo,
        )

        self.assertEqual(task.repository, expected_repo)

    def test_soft_delete(self):
        task = Task.objects.create(
            team=self.team,
            title="Test Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )

        self.assertFalse(task.deleted)
        self.assertIsNone(task.deleted_at)

        task.soft_delete()

        task.refresh_from_db()
        self.assertTrue(task.deleted)
        self.assertIsNotNone(task.deleted_at)

    def test_unclaimed_prewarm_cleanup_does_not_overwrite_claimed_task(self) -> None:
        task = Task.objects.create(
            team=self.team,
            title="",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        run = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.QUEUED,
            state={"prewarmed": True, "await_user_message": True},
        )
        Task.objects.filter(pk=task.pk).update(title="Claimed task", description="User prompt")

        cleaned_up = task.soft_delete_if_unclaimed_prewarm(run)

        task.refresh_from_db()
        self.assertFalse(cleaned_up)
        self.assertFalse(task.deleted)
        self.assertEqual(task.title, "Claimed task")
        self.assertEqual(task.description, "User prompt")

    def test_hard_delete_blocked(self):
        task = Task.objects.create(
            team=self.team,
            title="Test Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )

        with self.assertRaises(Exception) as cm:
            task.delete()

        self.assertIn("Cannot hard delete Task", str(cm.exception))
        self.assertIn("Use soft_delete() instead", str(cm.exception))

        task.refresh_from_db()
        self.assertIsNotNone(task.id)

    @parameterized.expand(
        [("listed_profile", USER, False), ("unlisted_profile", get_task_profile("task_analysis"), True)]
    )
    @patch("products.tasks.backend.temporal.client.execute_task_processing_workflow")
    def test_create_and_run_takes_internal_from_the_profile(
        self, name: str, profile: TaskProfile, internal: bool, mock_execute_workflow
    ):
        user = User.objects.create(email=f"{name}@test.com")
        Integration.objects.create(team=self.team, kind="github", config={})

        task = Task.create_and_run(
            team=self.team,
            title="Task",
            description="Description",
            profile=profile,
            user_id=user.id,
            repository="posthog/posthog",
        )

        task.refresh_from_db()
        self.assertIs(task.internal, internal)


class TestTaskActivityClock(TestCase):
    organization: ClassVar[Organization]
    team: ClassVar[Team]
    user: ClassVar[User]

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Test Org")
        cls.team = Team.objects.create(organization=cls.organization, name="Test Team")
        cls.user = User.objects.create_user(email="activity@example.com", first_name="Test", password="password")

    def _task(self) -> Task:
        task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Test Task",
            description="Test Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        Task.objects.filter(id=task.id).update(last_activity_at=STALE_ACTIVITY_AT, updated_at=STALE_ACTIVITY_AT)
        task.refresh_from_db()
        return task

    def test_thread_message_moves_the_clock_without_touching_updated_at(self):
        task = self._task()

        with team_scope(self.team.id), self.captureOnCommitCallbacks(execute=True):
            TaskThreadMessage.objects.create(
                team=self.team, task=task, author=self.user, content="Any news?", author_kind="human"
            )

        task.refresh_from_db()
        assert task.last_activity_at is not None
        self.assertGreater(task.last_activity_at, STALE_ACTIVITY_AT)
        self.assertEqual(task.updated_at, STALE_ACTIVITY_AT)

    @parameterized.expand(
        [
            ("status", ["status"], True),
            ("output", ["output"], True),
            ("completed_at", ["completed_at"], True),
            ("bookkeeping", ["active_task_session"], False),
            ("whole row", None, True),
        ]
    )
    def test_run_write_moves_the_clock_only_when_the_run_did_something(self, _name, update_fields, expected_move):
        task = self._task()
        run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.QUEUED)
        Task.objects.filter(id=task.id).update(last_activity_at=STALE_ACTIVITY_AT)

        run.status = TaskRun.Status.IN_PROGRESS
        with self.captureOnCommitCallbacks(execute=True):
            run.save(update_fields=update_fields)
            task.refresh_from_db()
            self.assertEqual(task.last_activity_at, STALE_ACTIVITY_AT)

        task.refresh_from_db()
        assert task.last_activity_at is not None
        self.assertEqual(task.last_activity_at > STALE_ACTIVITY_AT, expected_move)

    def test_the_clock_never_runs_backwards(self):
        task = self._task()
        latest = django_timezone.now()
        Task.objects.filter(id=task.id).update(last_activity_at=latest)

        bump_task_activity(team_id=self.team.id, task_id=task.id, at=STALE_ACTIVITY_AT)

        task.refresh_from_db()
        self.assertEqual(task.last_activity_at, latest)


class TestTaskSlackPrNotification(TestCase):
    organization: ClassVar[Organization]
    team: ClassVar[Team]

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Test Org")
        cls.team = Team.objects.create(organization=cls.organization, name="Test Team")

    def _task(self) -> Task:
        return Task.objects.create(
            team=self.team,
            title="Test Task",
            description="Test Description",
            origin_product=Task.OriginProduct.SLACK,
        )

    def test_mark_slack_pr_notified_records_overrides_and_persists(self):
        # Records the announced PR, overrides on a new one, and survives a reload.
        task = self._task()
        self.assertIsNone(task.slack_notified_pr_url)

        pr_1 = "https://github.com/org/repo/pull/1"
        pr_2 = "https://github.com/org/repo/pull/2"
        task.mark_slack_pr_notified(pr_1)
        self.assertEqual(task.slack_notified_pr_url, pr_1)

        task.mark_slack_pr_notified(pr_2)
        self.assertEqual(task.slack_notified_pr_url, pr_2)

        task.refresh_from_db()
        self.assertEqual(task.slack_notified_pr_url, pr_2)

    def test_mark_slack_pr_notified_preserves_other_state_keys(self):
        # It's a merge into the shared state bag, not a wholesale write.
        task = self._task()
        task.state = {"unrelated": "keep-me"}
        task.save(update_fields=["state"])

        task.mark_slack_pr_notified("https://github.com/org/repo/pull/1")

        task.refresh_from_db()
        self.assertEqual(task.state["unrelated"], "keep-me")
        self.assertEqual(task.slack_notified_pr_url, "https://github.com/org/repo/pull/1")

    def test_mutate_state_atomic_saves_a_nested_value_edited_in_place(self):
        task = self._task()
        task.state = {"offers": {"items": [1]}}
        task.save(update_fields=["state"])

        Task.mutate_state_atomic(task.id, lambda state: state["offers"]["items"].append(2))

        task.refresh_from_db()
        self.assertEqual(task.state["offers"], {"items": [1, 2]})


class TestTaskSlug(TestCase):
    organization: ClassVar[Organization]
    team: ClassVar[Team]

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Test Org")
        cls.team = Team.objects.create(organization=cls.organization, name="Test Team")

    @parameterized.expand(
        [
            ("JonathanLab", "JON"),
            ("Test Team", "TES"),
            ("ABC", "ABC"),
            ("PostHog", "POS"),
            ("my team", "MYT"),
            ("123test", "123"),
            ("test", "TES"),
            ("t", "T"),
            ("", "TSK"),
        ]
    )
    def test_generate_team_prefix(self, team_name, expected_prefix):
        result = Task.generate_team_prefix(team_name)
        self.assertEqual(result, expected_prefix)

    def test_task_number_auto_generation(self):
        task = Task.objects.create(
            team=self.team,
            title="First Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        self.assertIsNotNone(task.task_number)
        self.assertEqual(task.task_number, 0)

    def test_task_number_sequential(self):
        task1 = Task.objects.create(
            team=self.team,
            title="First Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        task2 = Task.objects.create(
            team=self.team,
            title="Second Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        task3 = Task.objects.create(
            team=self.team,
            title="Third Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )

        self.assertEqual(task1.task_number, 0)
        self.assertEqual(task2.task_number, 1)
        self.assertEqual(task3.task_number, 2)

    def test_slug_generation(self):
        task = Task.objects.create(
            team=self.team,
            title="Test Task",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        self.assertEqual(task.slug, "TES-0")

    def test_slug_with_different_teams(self):
        other_team = Team.objects.create(organization=self.organization, name="JonathanLab")

        task1 = Task.objects.create(
            team=self.team,
            title="Task 1",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        task2 = Task.objects.create(
            team=other_team,
            title="Task 2",
            description="Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )

        self.assertEqual(task1.slug, "TES-0")
        self.assertEqual(task2.slug, "JON-0")


class TestTaskRun(TestCase):
    organization: ClassVar[Organization]
    team: ClassVar[Team]
    task: ClassVar[Task]

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Test Org")
        cls.team = Team.objects.create(organization=cls.organization, name="Test Team")
        cls.task = Task.objects.create(
            team=cls.team,
            title="Test Task",
            description="Test Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )

    @parameterized.expand(
        [
            (TaskRun.Status.QUEUED,),
            (TaskRun.Status.IN_PROGRESS,),
            (TaskRun.Status.COMPLETED,),
            (TaskRun.Status.FAILED,),
        ]
    )
    def test_run_creation_with_statuses(self, status):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=status,
        )
        self.assertEqual(run.task, self.task)
        self.assertEqual(run.team, self.team)
        self.assertEqual(run.status, status)

    def test_str_representation(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
        )
        self.assertEqual(str(run), "Run for Test Task - In Progress")

    @patch("products.tasks.backend.models.publish_task_run_stream_event")
    def test_create_run_seeds_stream_state_event(self, mock_publish_stream_event):
        with self.captureOnCommitCallbacks(execute=True):
            run = self.task.create_run(branch="main")

        mock_publish_stream_event.assert_called_once()
        call_args = mock_publish_stream_event.call_args
        self.assertEqual(call_args.args[0], str(run.id))
        self.assertEqual(call_args.args[1]["type"], "task_run_state")
        self.assertEqual(call_args.args[1]["status"], TaskRun.Status.QUEUED)
        self.assertEqual(call_args.args[1]["branch"], "main")

    @parameterized.expand(
        [
            ("no_runs", [], "cloud", False),
            (
                "terminal_cloud_runs",
                [
                    (TaskRun.Status.COMPLETED, TaskRun.Environment.CLOUD, {}),
                    (TaskRun.Status.FAILED, TaskRun.Environment.CLOUD, {}),
                    (TaskRun.Status.CANCELLED, TaskRun.Environment.CLOUD, {}),
                ],
                "cloud",
                False,
            ),
            ("queued_cloud_run", [(TaskRun.Status.QUEUED, TaskRun.Environment.CLOUD, {})], "cloud", True),
            ("in_progress_cloud_run", [(TaskRun.Status.IN_PROGRESS, TaskRun.Environment.CLOUD, {})], "cloud", True),
            (
                "idle_warm_run",
                [(TaskRun.Status.IN_PROGRESS, TaskRun.Environment.CLOUD, {"await_user_message": True})],
                "cloud",
                False,
            ),
            (
                "warm_run_claimed_for_a_message",
                [
                    (
                        TaskRun.Status.IN_PROGRESS,
                        TaskRun.Environment.CLOUD,
                        {"await_user_message": True, "warm_activation_started": True},
                    )
                ],
                "cloud",
                True,
            ),
            (
                "cancelling_claimed_warm_run",
                [
                    (
                        TaskRun.Status.IN_PROGRESS,
                        TaskRun.Environment.CLOUD,
                        {
                            "await_user_message": True,
                            "warm_activation_started": True,
                            "cancel_requested_at": "2026-01-01",
                        },
                    )
                ],
                "cloud",
                False,
            ),
            (
                "cancelling_run",
                [(TaskRun.Status.IN_PROGRESS, TaskRun.Environment.CLOUD, {"cancel_requested_at": "2026-01-01"})],
                "cloud",
                False,
            ),
            ("scheduled_cloud_run", [(TaskRun.Status.NOT_STARTED, TaskRun.Environment.CLOUD, {})], "cloud", False),
            ("queued_local_run", [(TaskRun.Status.QUEUED, TaskRun.Environment.LOCAL, {})], "cloud", False),
            ("new_local_run", [(TaskRun.Status.IN_PROGRESS, TaskRun.Environment.CLOUD, {})], "local", False),
            ("new_scheduled_run", [(TaskRun.Status.IN_PROGRESS, TaskRun.Environment.CLOUD, {})], "scheduled", False),
        ]
    )
    def test_create_run_refuses_a_run_beside_a_live_cloud_run(
        self, _name: str, existing_runs: list[tuple[str, str, dict]], new_run: str, refused: bool
    ) -> None:
        for status, environment, state in existing_runs:
            TaskRun.objects.create(task=self.task, team=self.team, status=status, environment=environment, state=state)
        create_kwargs: dict[str, dict[str, Any]] = {
            "cloud": {},
            "local": {"environment": TaskRun.Environment.LOCAL},
            "scheduled": {"scheduled_at": django_timezone.now() + timedelta(days=1)},
        }

        if refused:
            with self.assertRaises(TaskRunAlreadyLiveError):
                self.task.create_run(**create_kwargs[new_run])
        else:
            self.task.create_run(**create_kwargs[new_run])

        self.assertEqual(TaskRun.objects.filter(task=self.task).count(), len(existing_runs) + (0 if refused else 1))

    def test_create_run_is_refused_beside_a_cloud_run_with_no_writes_for_over_a_day(self) -> None:
        stale = TaskRun.objects.create(
            task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS, environment=TaskRun.Environment.CLOUD
        )
        TaskRun.objects.filter(id=stale.id).update(
            updated_at=django_timezone.now() - LIVE_RUN_STALE_AFTER - timedelta(minutes=1)
        )

        with self.assertRaises(TaskRunAlreadyLiveError):
            self.task.create_run()

        stale.refresh_from_db()
        self.assertEqual(stale.status, TaskRun.Status.IN_PROGRESS)

    def test_create_run_does_not_inject_permission_mode_by_default(self):
        run = self.task.create_run(mode="interactive")

        self.assertNotIn("initial_permission_mode", run.state)

    @parameterized.expand([("immediate", None), ("future", 1), ("overdue", -1)])
    def test_create_run_stamps_server_startup_time_and_preserves_it_in_analytics(
        self, _name: str, scheduled_days: int | None
    ) -> None:
        requested_at = django_timezone.now()
        scheduled_at = requested_at + timedelta(days=scheduled_days) if scheduled_days is not None else None
        run = self.task.create_run(
            extra_state={"startup_requested_at": "untrusted-time"},
            startup_requested_at=requested_at,
            scheduled_at=scheduled_at,
        )
        run.refresh_from_db()

        expected = max(requested_at, scheduled_at) if scheduled_at is not None else requested_at
        self.assertEqual(run.state["startup_requested_at"], expected.isoformat())
        self.assertEqual(run.analytics_properties()["startup_requested_at"], run.state["startup_requested_at"])

    def test_create_run_snapshots_task_ownership_version(self):
        ownership_version = str(uuid.uuid4())
        self.task.state = {TASK_OWNERSHIP_VERSION_STATE_KEY: ownership_version}
        self.task.save(update_fields=["state", "updated_at"])

        run = self.task.create_run()

        self.assertEqual(run.ownership_version, ownership_version)
        self.assertTrue(run.matches_task_ownership(self.task))

    def test_create_run_rejects_stale_task_ownership(self):
        original_owner = User.objects.create_user(
            email="original@example.com", first_name="Original", password="password"
        )
        new_owner = User.objects.create_user(email="new@example.com", first_name="New", password="password")
        task = Task.objects.create(
            team=self.team,
            title="Owned task",
            created_by=original_owner,
            state={TASK_OWNERSHIP_VERSION_STATE_KEY: "old-version"},
        )
        Task.objects.filter(id=task.id).update(
            created_by=new_owner,
            state={TASK_OWNERSHIP_VERSION_STATE_KEY: "new-version"},
        )

        with self.assertRaises(TaskOwnershipChangedError):
            task.create_run()

        self.assertFalse(TaskRun.objects.filter(task=task).exists())

    def test_create_run_rejects_resume_from_previous_owner(self):
        task = Task.objects.create(
            team=self.team,
            title="Transferred task",
            origin_product=Task.OriginProduct.USER_CREATED,
            state={TASK_OWNERSHIP_VERSION_STATE_KEY: "current-version"},
        )
        previous_run = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED, state={})

        with self.assertRaises(TaskOwnershipChangedError):
            task.create_run(extra_state={"resume_from_run_id": str(previous_run.id)})

    @parameterized.expand(
        [
            ("current_summary", {"task_summary": "Halfway through the migration"}, "Halfway through the migration"),
            ("inherited_summary", {"prior_run_summary": "Reading the API"}, "Reading the API"),
            (
                "current_over_inherited",
                {"task_summary": "Writing tests", "prior_run_summary": "Reading"},
                "Writing tests",
            ),
            ("blank_summary", {"task_summary": "   "}, None),
        ]
    )
    def test_create_run_carries_the_resume_source_summary(self, _name, source_state, expected):
        previous_run = TaskRun.objects.create(
            task=self.task, team=self.team, status=TaskRun.Status.COMPLETED, state=source_state
        )

        run = self.task.create_run(extra_state={"resume_from_run_id": str(previous_run.id)})

        self.assertEqual(run.state.get("prior_run_summary"), expected)

    @parameterized.expand(
        [
            ("current_tags", {"task_tags": ["bug-fix"], "prior_run_tags": ["research"]}, ["bug-fix"]),
            ("inherited_tags", {"prior_run_tags": ["research"]}, ["research"]),
            ("no_tags", {"task_tags": []}, None),
        ]
    )
    def test_create_run_carries_the_resume_source_tags(self, _name, source_state, expected):
        previous_run = TaskRun.objects.create(
            task=self.task, team=self.team, status=TaskRun.Status.COMPLETED, state=source_state
        )

        run = self.task.create_run(extra_state={"resume_from_run_id": str(previous_run.id)})

        self.assertEqual(run.state.get("prior_run_tags"), expected)

    @parameterized.expand(
        [
            ("message_only", {"pending_user_message": "Look at this"}, True),
            ("artifacts_only", {"pending_user_artifact_ids": ["artifact-1"]}, True),
            ("nothing_pending", {"mode": "interactive"}, False),
        ]
    )
    def test_create_run_stamps_pending_user_message_id(self, _name, extra_state, expects_id):
        run = self.task.create_run(extra_state=extra_state)

        if expects_id:
            self.assertIsInstance(run.state["pending_user_message_id"], str)
            self.assertTrue(run.state["pending_user_message_id"])
        else:
            self.assertNotIn("pending_user_message_id", run.state)

    def test_create_run_keeps_a_carried_pending_user_message_id(self):
        carried_id = str(uuid.uuid4())

        run = self.task.create_run(
            extra_state={"pending_user_message": "Carried over", "pending_user_message_id": carried_id}
        )

        self.assertEqual(run.state["pending_user_message_id"], carried_id)

    @parameterized.expand(
        [
            ("restaged_message", {"pending_user_message": "Second"}, False),
            ("unrelated_update", {"sandbox_id": "sandbox-1"}, True),
        ]
    )
    def test_update_state_atomic_refreshes_the_id_only_for_restaged_messages(self, _name, updates, keeps_id):
        existing_id = str(uuid.uuid4())
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"pending_user_message": "First", "pending_user_message_id": existing_id},
        )

        state = TaskRun.update_state_atomic(run.id, updates=updates)

        self.assertTrue(state["pending_user_message_id"])
        self.assertEqual(state["pending_user_message_id"] == existing_id, keeps_id)

    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_prepare_for_cloud_resume_clears_stale_sandbox_routing(self, _publish):
        requested_at = django_timezone.now() - timedelta(days=1)
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={
                "sandbox_id": "old-sandbox",
                "sandbox_url": "https://old-sandbox.test",
                "sandbox_jwt_kid": "old-key",
                "sandbox_connect_token": "old-tunnel-token",
                "sandbox_backend": "hogland",
                "snapshot_external_id": "snapshot-1",
                "pending_user_message": "Review the attachment",
                "pending_user_artifact_ids": ["artifact-1"],
                "failure_error_type": "poll_timeout",
                ENDED_BY_STALE_SWEEP_STATE_KEY: "heartbeat",
                "cancel_requested_at": requested_at.isoformat(),
                "startup_requested_at": requested_at.isoformat(),
                TASK_RUN_FINISH_REPORT_STATE_KEY: True,
            },
            output={"final_message": "Previous report"},
        )
        prior_state = dict(run.state)
        registration = AgentEgressRegistration.objects.for_team(self.team.id).create(
            team=self.team,
            task_run=run,
            sandbox_id="old-sandbox",
            execution_id=uuid.uuid4(),
            region="test",
            actor_id=1,
            actor_epoch=1,
            authority="egress.example.com",
            relay_key_sha256="A" * 43,
            lease_expires_at=django_timezone.now() + timedelta(seconds=30),
        )

        run.prepare_for_cloud_resume()
        run.refresh_from_db()

        self.assertEqual(run.state["startup_requested_at"], requested_at.isoformat())
        assert run.queued_at is not None
        self.assertEqual(run.analytics_properties()["startup_requested_at"], run.queued_at.isoformat())

        self.assertNotIn("failure_error_type", run.state)
        self.assertNotIn(ENDED_BY_STALE_SWEEP_STATE_KEY, run.state)
        self.assertNotIn("cancel_requested_at", run.state)
        self.assertNotIn("sandbox_id", run.state)
        self.assertNotIn("sandbox_url", run.state)
        self.assertNotIn("sandbox_jwt_kid", run.state)
        self.assertNotIn("sandbox_connect_token", run.state)
        # The provider stamp must not survive because a stale `hogland` would outrank
        # the EU guard and Modal-only fallbacks when the resumed run re-resolves.
        self.assertNotIn("sandbox_backend", run.state)
        self.assertNotIn("pending_user_message", run.state)
        self.assertNotIn("pending_user_artifact_ids", run.state)
        self.assertIsNone(run.finish_report)
        self.assertEqual(run.state["snapshot_external_id"], "snapshot-1")
        self.assertTrue(run.state["same_run_resume"])
        registration.refresh_from_db()
        self.assertTrue(registration.revoked)
        self.assertEqual(registration.revocation_reason, "cloud_resume")
        self.assertEqual(registration.revoked_by, "tasks-worker")
        self.assertIsNotNone(registration.revoked_at)

        run.restore_cloud_resume_state(prior_state)
        run.save(update_fields=["state"])
        registration.refresh_from_db()
        self.assertTrue(registration.revoked)

    def test_s3_prefixes_keep_existing_logs_and_artifact_paths(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        self.assertEqual(
            run.log_url,
            f"tasks/logs/team_{self.team.id}/task_{self.task.id}/run_{run.id}.jsonl",
        )
        self.assertEqual(
            run.get_artifact_s3_prefix(),
            f"tasks/artifacts/team_{self.team.id}/task_{self.task.id}/run_{run.id}",
        )

    def test_update_state_atomic_merges_against_latest_state(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            state={
                "mode": "interactive",
                "pending_user_message": "read the attachment",
                "pending_user_artifact_ids": ["artifact-123"],
            },
        )

        TaskRun.update_state_atomic(
            run.id,
            remove_keys=["pending_user_message", "pending_user_artifact_ids"],
        )
        TaskRun.update_state_atomic(
            run.id,
            updates={
                "sandbox_id": "sandbox-123",
                "sandbox_url": "https://sandbox.example.com",
            },
        )

        run.refresh_from_db()
        self.assertEqual(run.state["mode"], "interactive")
        self.assertEqual(run.state["sandbox_id"], "sandbox-123")
        self.assertEqual(run.state["sandbox_url"], "https://sandbox.example.com")
        self.assertNotIn("pending_user_message", run.state)
        self.assertNotIn("pending_user_artifact_ids", run.state)

    def test_clear_sandbox_connection_state_atomic_removes_matching_sandbox(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            state={
                "sandbox_id": "sandbox-123",
                "sandbox_url": "https://sandbox.example.com",
                "sandbox_connect_token": "token",
                "sandbox_jwt_kid": "key",
                "mode": "interactive",
            },
        )

        TaskRun.clear_sandbox_connection_state_atomic(run.id, "sandbox-123")

        run.refresh_from_db()
        self.assertEqual(run.state, {"mode": "interactive"})

    def test_clear_sandbox_connection_state_atomic_preserves_newer_sandbox(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            state={
                "sandbox_id": "new-sandbox",
                "sandbox_url": "https://new-sandbox.example.com",
                "sandbox_connect_token": "new-token",
                "sandbox_jwt_kid": "new-key",
            },
        )

        TaskRun.clear_sandbox_connection_state_atomic(run.id, "old-sandbox")

        run.refresh_from_db()
        self.assertEqual(run.state["sandbox_id"], "new-sandbox")
        self.assertEqual(run.state["sandbox_connect_token"], "new-token")

    def test_mutate_state_atomic_can_derive_values_under_lock(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            state={"slack_sent_relay_ids": ["relay-1"]},
        )

        def append_relay(state: dict[str, list[str]]) -> None:
            sent_relay_ids = state.get("slack_sent_relay_ids") or []
            sent_relay_ids.append("relay-2")
            state["slack_sent_relay_ids"] = sent_relay_ids

        TaskRun.mutate_state_atomic(run.id, append_relay)

        run.refresh_from_db()
        self.assertEqual(run.state["slack_sent_relay_ids"], ["relay-1", "relay-2"])

    @parameterized.expand(
        [
            ("replacement", {"sandbox_id": "new-sandbox"}, [], True),
            ("backend_changed", {"sandbox_backend": "hogland"}, [], True),
            ("cleared", {}, ["sandbox_id", "sandbox_backend"], True),
            ("unrelated", {"mode": "interactive"}, [], False),
            ("same_binding", {"sandbox_id": "old-sandbox", "sandbox_backend": "modal"}, [], False),
            ("explicit_default_backend", {"sandbox_backend": "modal"}, [], False, None),
            ("failed_state_write", {"sandbox_id": "new-sandbox", "invalid": object()}, [], False),
        ]
    )
    def test_sandbox_state_changes_revoke_egress_authority(
        self,
        name: str,
        updates: dict[str, object],
        remove_keys: list[str],
        revoked: bool,
        original_backend: str | None = "modal",
    ) -> None:
        original_state = {"sandbox_id": "old-sandbox"}
        if original_backend is not None:
            original_state["sandbox_backend"] = original_backend
        run = TaskRun.objects.create(task=self.task, team=self.team, state=original_state)
        registration = AgentEgressRegistration.objects.for_team(self.team.id).create(
            team=self.team,
            task_run=run,
            sandbox_id="old-sandbox",
            execution_id=uuid.uuid4(),
            region="test",
            actor_id=1,
            actor_epoch=1,
            authority="egress.example.com",
            relay_key_sha256="A" * 43,
            lease_expires_at=django_timezone.now() + timedelta(seconds=30),
        )

        with self.assertRaises(TypeError) if name == "failed_state_write" else nullcontext():
            TaskRun.update_state_atomic(run.id, updates=updates, remove_keys=remove_keys)

        registration.refresh_from_db()
        self.assertEqual(registration.revoked, revoked)
        self.assertEqual(registration.revocation_reason, "sandbox_changed" if revoked else None)
        revoked_at = registration.revoked_at

        TaskRun.update_state_atomic(run.id, updates=original_state)

        registration.refresh_from_db()
        self.assertEqual(registration.revoked, revoked)
        self.assertEqual(registration.revoked_at, revoked_at)

    @parameterized.expand([("progress",), ("replacement",), ("cloud_resume",)])
    def test_egress_outage_blocks_only_authority_changes(self, operation: str) -> None:
        original_state = {"sandbox_id": "old-sandbox", "sandbox_backend": "modal"}
        run = TaskRun.objects.create(
            task=self.task, team=self.team, status=TaskRun.Status.COMPLETED, state=dict(original_state)
        )
        registration = AgentEgressRegistration.objects.for_team(self.team.id).create(
            team=self.team,
            task_run=run,
            sandbox_id="old-sandbox",
            execution_id=uuid.uuid4(),
            region="test",
            actor_id=1,
            actor_epoch=1,
            authority="egress.example.com",
            relay_key_sha256="A" * 43,
            lease_expires_at=django_timezone.now() + timedelta(seconds=30),
        )

        def registry_outage(
            execute: Callable[..., object], sql: str, params: object, many: bool, context: dict[str, object]
        ) -> object:
            if AgentEgressRegistration._meta.db_table in sql:
                raise OperationalError("registry unavailable")
            return execute(sql, params, many, context)

        with (
            connection.execute_wrapper(registry_outage),
            self.assertRaisesMessage(OperationalError, "registry unavailable")
            if operation != "progress"
            else nullcontext(),
        ):
            if operation == "cloud_resume":
                run.prepare_for_cloud_resume()
            else:
                updates = {"progress": "working"} if operation == "progress" else {"sandbox_id": "new-sandbox"}
                TaskRun.update_state_atomic(run.id, updates=updates)

        run.refresh_from_db()
        self.assertEqual(run.state, original_state | ({"progress": "working"} if operation == "progress" else {}))
        self.assertEqual(run.status, TaskRun.Status.COMPLETED)
        registration.refresh_from_db()
        self.assertFalse(registration.revoked)
        self.assertIsNone(registration.revoked_at)
        self.assertIsNone(registration.revoked_by)
        self.assertIsNone(registration.revocation_reason)

    @staticmethod
    def _recorded_ids(run: TaskRun) -> list[str]:
        return [entry["id"] for entry in run.state.get("pending_followup_messages", [])]

    @staticmethod
    def _prompt_entries(prompts: list[list[dict]]) -> list[dict]:
        entries: list[dict] = [{"notification": {"method": "session/update", "params": {}}}]
        entries.extend(
            {
                "type": "notification",
                "notification": {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "session/prompt",
                    "params": {"prompt": blocks},
                },
            }
            for blocks in prompts
        )
        return entries

    def test_record_pending_followup_message_is_idempotent_per_message_id(self):
        run = TaskRun.objects.create(task=self.task, team=self.team)

        run.record_pending_followup_message("m1", "retried", accepted_at=django_timezone.now())
        run.record_pending_followup_message("m1", "retried", accepted_at=django_timezone.now())

        run.refresh_from_db()
        recorded = run.state["pending_followup_messages"]
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["id"], "m1")
        self.assertEqual(recorded[0]["content"], "retried")

    def test_record_pending_followup_message_caps_the_backlog_keeping_the_newest(self):
        run = TaskRun.objects.create(task=self.task, team=self.team)

        for index in range(MAX_PENDING_FOLLOWUP_MESSAGES + 3):
            run.record_pending_followup_message(f"m{index}", f"message {index}", accepted_at=django_timezone.now())

        run.refresh_from_db()
        recorded = self._recorded_ids(run)
        self.assertEqual(len(recorded), MAX_PENDING_FOLLOWUP_MESSAGES)
        self.assertEqual(recorded[0], "m3")
        self.assertEqual(recorded[-1], f"m{MAX_PENDING_FOLLOWUP_MESSAGES + 2}")

    def test_record_pending_followup_message_bounds_the_stored_content(self):
        run = TaskRun.objects.create(task=self.task, team=self.team)

        run.record_pending_followup_message(
            "m1", "x" * (MAX_PENDING_FOLLOWUP_CONTENT_CHARS + 500), accepted_at=django_timezone.now()
        )

        run.refresh_from_db()
        self.assertEqual(len(run.state["pending_followup_messages"][0]["content"]), MAX_PENDING_FOLLOWUP_CONTENT_CHARS)

    @parameterized.expand(
        [
            ("visible prompt for one of them", [[{"type": "text", "text": "delivered one"}]], ["m2"]),
            (
                "prompt behind a hidden resume preamble",
                [
                    [
                        {"type": "text", "text": "Resuming. History:...", "_meta": {"ui": {"hidden": True}}},
                        {"type": "text", "text": "delivered one"},
                    ]
                ],
                ["m2"],
            ),
            ("no prompt at all", [], ["m1", "m2"]),
            (
                "prompt that merely contains the text",
                [[{"type": "text", "text": "look at delivered one please"}]],
                ["m1", "m2"],
            ),
        ]
    )
    def test_clear_echoed_followup_messages(self, _name, prompts, expected_ids):
        run = TaskRun.objects.create(task=self.task, team=self.team)
        run.record_pending_followup_message("m1", "delivered one", accepted_at=django_timezone.now())
        run.record_pending_followup_message("m2", "still waiting", accepted_at=django_timezone.now())

        run.clear_echoed_followup_messages(self._prompt_entries(prompts))

        run.refresh_from_db()
        self.assertEqual(self._recorded_ids(run), expected_ids)

    def test_clear_echoed_followup_messages_retires_one_record_per_prompt(self):
        run = TaskRun.objects.create(task=self.task, team=self.team)
        run.record_pending_followup_message("m1", "yes", accepted_at=django_timezone.now())
        run.record_pending_followup_message("m2", "yes", accepted_at=django_timezone.now())

        run.clear_echoed_followup_messages(self._prompt_entries([[{"type": "text", "text": "yes"}]]))

        run.refresh_from_db()
        self.assertEqual(self._recorded_ids(run), ["m2"])

    def test_append_log_to_empty(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        entries = [{"type": "info", "message": "First log entry"}]
        run.append_log(entries)
        run.refresh_from_db()

        assert run.log_url is not None
        log_content = object_storage.read(run.log_url)
        assert log_content is not None

        log_entries = [json.loads(line) for line in log_content.strip().split("\n")]
        self.assertEqual(len(log_entries), 1)
        self.assertEqual(log_entries[0]["type"], "info")
        self.assertEqual(log_entries[0]["message"], "First log entry")

    def test_append_log_writes_nothing_once_the_run_is_deleted(self):
        run = TaskRun.objects.create(task=self.task, team=self.team)
        TaskRun.objects.filter(pk=run.pk).delete()

        run.append_log([{"type": "info", "message": "written after the run was deleted"}])

        self.assertIsNone(object_storage.read(run.log_url, missing_ok=True))

    def _append_memory_read_twice(
        self, *, sent_by_run_sandbox: bool, entry_age: timedelta = timedelta(0)
    ) -> tuple[datetime, list[dict[str, Any]]]:
        run = TaskRun.objects.create(task=self.task, team=self.team)
        timestamp = run.created_at - entry_age
        entry = {
            "type": "notification",
            "timestamp": timestamp.isoformat(),
            "notification": {
                "method": "_posthog/memory_read",
                "params": {
                    "slug": "-tmp-workspace",
                    "file": "feedback_test_runner.md",
                    "tool": "Bash",
                    "toolCallId": "toolu_1",
                    "agentId": "agent_1",
                },
            },
        }
        with patch("products.tasks.backend.models.posthoganalytics.capture") as mock_capture:
            run.append_log(
                [entry, entry, {"type": "info", "message": "unrelated"}], sent_by_run_sandbox=sent_by_run_sandbox
            )
            run.append_log([entry], sent_by_run_sandbox=sent_by_run_sandbox)
        captured = [dict(c.kwargs) for c in mock_capture.call_args_list if c.kwargs.get("event") == "agent_memory_read"]
        return timestamp, captured

    def test_append_log_captures_a_memory_read_with_a_retry_stable_uuid(self):
        timestamp, (first, retry) = self._append_memory_read_twice(sent_by_run_sandbox=True)

        self.assertEqual(first["uuid"], retry["uuid"])
        self.assertEqual(first["timestamp"], timestamp)
        self.assertEqual(retry["timestamp"], timestamp)
        self.assertFalse(first["send_feature_flags"])
        self.assertEqual(
            {key: first["properties"][key] for key in ("slug", "file", "tool", "agent_id")},
            {"slug": "-tmp-workspace", "file": "feedback_test_runner.md", "tool": "Bash", "agent_id": "agent_1"},
        )

    def test_append_log_ignores_memory_reads_not_sent_by_the_run_sandbox(self):
        _, captured = self._append_memory_read_twice(sent_by_run_sandbox=False)

        self.assertEqual(captured, [])

    def test_append_log_drops_a_memory_read_timestamp_from_before_the_run(self):
        _, (first, _retry) = self._append_memory_read_twice(sent_by_run_sandbox=True, entry_age=timedelta(days=1))

        self.assertNotIn("timestamp", first)

    def test_append_log_multiple_entries(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        entries = [
            {"type": "info", "message": "First entry"},
            {"type": "warning", "message": "Second entry"},
            {"type": "error", "message": "Third entry"},
        ]
        run.append_log(entries)
        run.refresh_from_db()

        assert run.log_url is not None
        log_content = object_storage.read(run.log_url)
        assert log_content is not None

        log_entries = [json.loads(line) for line in log_content.strip().split("\n")]
        self.assertEqual(len(log_entries), 3)
        self.assertEqual(log_entries[0]["type"], "info")
        self.assertEqual(log_entries[1]["type"], "warning")
        self.assertEqual(log_entries[2]["type"], "error")

    def test_append_log_to_existing(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        first_entries = [{"type": "info", "message": "First entry"}]
        run.append_log(first_entries)

        new_entries = [
            {"type": "success", "message": "New entry 1"},
            {"type": "debug", "message": "New entry 2"},
        ]
        run.append_log(new_entries)
        run.refresh_from_db()

        assert run.log_url is not None
        log_content = object_storage.read(run.log_url)
        assert log_content is not None

        log_entries = [json.loads(line) for line in log_content.strip().split("\n")]
        self.assertEqual(len(log_entries), 3)
        self.assertEqual(log_entries[0]["message"], "First entry")
        self.assertEqual(log_entries[1]["message"], "New entry 1")
        self.assertEqual(log_entries[2]["message"], "New entry 2")

    def test_mark_completed(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
        )

        self.assertIsNone(run.completed_at)
        run.mark_completed()

        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.COMPLETED)
        self.assertIsNotNone(run.completed_at)

    @parameterized.expand(
        [
            ("without_sandbox", {}, None),
            ("modal", {"sandbox_id": "sandbox-example"}, "modal"),
            ("hogland", {"sandbox_id": "sandbox-example", "sandbox_backend": "hogland"}, "hogland"),
        ]
    )
    def test_mark_failed(self, _name: str, state: dict[str, str], expected_backend: str | None) -> None:
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state=state,
        )

        error_msg = "x" * 1400 + "Error: the root cause sits at the tail"
        with patch("products.tasks.backend.models.posthoganalytics.capture") as mock_capture:
            run.mark_failed(error_msg, error_type="stale_queued_cleanup")

        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.FAILED)
        self.assertEqual(run.error_message, error_msg)
        self.assertIsNotNone(run.completed_at)
        captured = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "task_run_failed"]
        self.assertEqual(len(captured), 1)
        props = captured[0].kwargs["properties"]
        self.assertEqual(props["error_type"], "stale_queued_cleanup")
        self.assertEqual(props.get("sandbox_backend"), expected_backend)
        self.assertEqual(len(props["error_message"]), 500)
        self.assertTrue(props["error_message"].endswith("Error: the root cause sits at the tail"))

    def test_output_jsonfield(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            output={"pr_url": "https://github.com/org/repo/pull/123", "commit_sha": "abc123"},
        )

        run.refresh_from_db()
        assert run.output is not None
        self.assertEqual(run.output["pr_url"], "https://github.com/org/repo/pull/123")
        self.assertEqual(run.output["commit_sha"], "abc123")

        run.output["status"] = "success"
        run.save()
        run.refresh_from_db()
        assert run.output is not None
        self.assertEqual(run.output["status"], "success")

    def test_state_jsonfield(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            state={"last_checkpoint": "step_3", "variables": {"x": 1, "y": 2}},
        )

        run.refresh_from_db()
        self.assertEqual(run.state["last_checkpoint"], "step_3")
        self.assertEqual(run.state["variables"]["x"], 1)

        run.state["completed_checkpoints"] = ["step_1", "step_2", "step_3"]
        run.save()
        run.refresh_from_db()
        self.assertEqual(len(run.state["completed_checkpoints"]), 3)

    def test_delete_blocked(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        with self.assertRaises(Exception) as cm:
            run.delete()

        self.assertIn("Cannot delete TaskRun", str(cm.exception))
        self.assertIn("immutable", str(cm.exception))

        run.refresh_from_db()
        self.assertIsNotNone(run.id)

    def test_emit_console_event_acp_format(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        run.emit_console_event("info", "Test message")

        log_content = object_storage.read(run.log_url)
        assert log_content is not None
        entry = json.loads(log_content.strip())

        self.assertEqual(entry["type"], "notification")
        self.assertIn("timestamp", entry)
        self.assertEqual(entry["notification"]["jsonrpc"], "2.0")
        self.assertEqual(entry["notification"]["method"], "_posthog/console")
        self.assertEqual(entry["notification"]["params"]["sessionId"], str(run.id))
        self.assertEqual(entry["notification"]["params"]["level"], "info")
        self.assertEqual(entry["notification"]["params"]["message"], "Test message")

    @patch("products.tasks.backend.models.publish_task_run_stream_event")
    def test_emit_console_event_publishes_to_stream(self, mock_publish_stream_event):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        run.emit_console_event("info", "Test message")

        mock_publish_stream_event.assert_called_once()
        call_args = mock_publish_stream_event.call_args
        self.assertEqual(call_args.args[0], str(run.id))
        self.assertEqual(call_args.args[1]["notification"]["method"], "_posthog/console")

    def test_emit_progress_event_acp_format(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        run.emit_progress_event(
            "container",
            "in_progress",
            "Setting up cloud container",
            group="setup",
            detail="provisioning",
        )

        log_content = object_storage.read(run.log_url)
        assert log_content is not None
        entry = json.loads(log_content.strip())

        self.assertEqual(entry["type"], "notification")
        self.assertIn("timestamp", entry)
        self.assertEqual(entry["notification"]["jsonrpc"], "2.0")
        self.assertEqual(entry["notification"]["method"], "_posthog/progress")
        params = entry["notification"]["params"]
        self.assertEqual(params["sessionId"], str(run.id))
        self.assertEqual(params["step"], "container")
        self.assertEqual(params["status"], "in_progress")
        self.assertEqual(params["label"], "Setting up cloud container")
        self.assertEqual(params["group"], "setup")
        self.assertEqual(params["detail"], "provisioning")

    def test_emit_progress_event_omits_detail_when_not_provided(self):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        run.emit_progress_event("agent", "completed", "Started agent", group="setup")

        log_content = object_storage.read(run.log_url)
        assert log_content is not None
        entry = json.loads(log_content.strip())

        params = entry["notification"]["params"]
        self.assertNotIn("detail", params)
        self.assertEqual(params["group"], "setup")

    @patch("products.tasks.backend.models.publish_task_run_stream_event")
    def test_emit_progress_event_publishes_to_stream(self, mock_publish_stream_event):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        run.emit_progress_event("clone", "completed", "Cloned repository", group="setup")

        mock_publish_stream_event.assert_called_once()
        call_args = mock_publish_stream_event.call_args
        self.assertEqual(call_args.args[0], str(run.id))
        self.assertEqual(call_args.args[1]["notification"]["method"], "_posthog/progress")
        self.assertEqual(call_args.args[1]["notification"]["params"]["step"], "clone")
        self.assertEqual(call_args.args[1]["notification"]["params"]["group"], "setup")

    @parameterized.expand(
        [
            (0, "stdout output", "stderr output"),
            (1, "failed stdout", "error message"),
            (137, "", "killed by signal"),
        ]
    )
    def test_emit_sandbox_output_acp_format(self, exit_code, stdout, stderr):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        run.emit_sandbox_output(stdout, stderr, exit_code)

        log_content = object_storage.read(run.log_url)
        assert log_content is not None
        entry = json.loads(log_content.strip())

        self.assertEqual(entry["type"], "notification")
        self.assertIn("timestamp", entry)
        self.assertEqual(entry["notification"]["jsonrpc"], "2.0")
        self.assertEqual(entry["notification"]["method"], "_posthog/sandbox_output")
        self.assertEqual(entry["notification"]["params"]["sessionId"], str(run.id))
        self.assertEqual(entry["notification"]["params"]["stdout"], stdout)
        self.assertEqual(entry["notification"]["params"]["stderr"], stderr)
        self.assertEqual(entry["notification"]["params"]["exitCode"], exit_code)

    @patch("products.tasks.backend.models.publish_task_run_stream_event")
    def test_emit_sandbox_output_publishes_to_stream(self, mock_publish_stream_event):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
        )

        run.emit_sandbox_output("stdout output", "stderr output", 0)

        mock_publish_stream_event.assert_called_once()
        call_args = mock_publish_stream_event.call_args
        self.assertEqual(call_args.args[0], str(run.id))
        self.assertEqual(call_args.args[1]["notification"]["method"], "_posthog/sandbox_output")

    @parameterized.expand(
        [
            ("background_mode", {"mode": "background"}, True),
            ("default_mode_is_background", {}, True),
            ("interactive_mode", {"mode": "interactive"}, True),
        ]
    )
    @patch("posthog.temporal.common.client.sync_connect")
    def test_heartbeat_workflow_mode_filtering(self, _name, state, expect_signal, mock_connect):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state=state,
        )

        from django.core.cache import cache

        cache.delete(f"tasks:task_run:heartbeat:{run.id}:active")

        run.heartbeat_workflow(agent_active=True)

        if expect_signal:
            mock_connect.assert_called_once()
        else:
            mock_connect.assert_not_called()

        cache.delete(f"tasks:task_run:heartbeat:{run.id}:active")

    @patch("posthog.temporal.common.client.sync_connect")
    def test_heartbeat_workflow_rate_limited_by_cache(self, mock_connect):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"mode": "background"},
        )

        from django.core.cache import cache

        cache_key = f"tasks:task_run:heartbeat:{run.id}:active"
        cache.delete(cache_key)
        handle = mock_connect.return_value.get_workflow_handle.return_value
        handle.signal = AsyncMock()
        updated_at_before_heartbeats = run.updated_at
        first_heartbeat_at = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
        forced_heartbeat_at = first_heartbeat_at + timedelta(seconds=45)

        with time_machine.travel(first_heartbeat_at, tick=False):
            run.heartbeat_workflow(agent_active=True)
        mock_connect.assert_called_once()
        handle.signal.assert_called_once()
        self.assertEqual(handle.signal.call_args.kwargs, {"arg": True})
        run.refresh_from_db()
        self.assertEqual(run.last_heartbeat_at, first_heartbeat_at)
        self.assertEqual(run.updated_at, updated_at_before_heartbeats)
        self.assertEqual(run.agent_status, TaskRun.AgentStatus.BUSY)

        mock_connect.reset_mock()
        with time_machine.travel(first_heartbeat_at + timedelta(seconds=30), tick=False):
            run.heartbeat_workflow(agent_active=True)
        mock_connect.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.last_heartbeat_at, first_heartbeat_at)

        with time_machine.travel(forced_heartbeat_at, tick=False):
            run.heartbeat_workflow(agent_active=True, force=True)
        mock_connect.assert_called_once()
        handle.signal.assert_called_once()
        run.refresh_from_db()
        self.assertEqual(run.last_heartbeat_at, forced_heartbeat_at)

        cache.delete(cache_key)

    @patch("posthog.temporal.common.client.sync_connect")
    def test_heartbeat_workflow_ignores_idle_heartbeats(self, mock_connect):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"mode": "background"},
        )

        from django.core.cache import cache

        cache.delete(f"tasks:task_run:heartbeat:{run.id}:active")
        handle = mock_connect.return_value.get_workflow_handle.return_value
        handle.signal = AsyncMock()

        run.heartbeat_workflow(agent_active=False)
        mock_connect.assert_not_called()
        run.refresh_from_db()
        self.assertIsNone(run.last_heartbeat_at)
        self.assertIsNone(run.agent_status)

        run.heartbeat_workflow(agent_active=True)

        mock_connect.assert_called_once()
        handle.signal.assert_called_once()
        self.assertEqual(handle.signal.call_args.kwargs, {"arg": True})

        cache.delete(f"tasks:task_run:heartbeat:{run.id}:active")

    @parameterized.expand(["agent_command_dispatched", "agent_activity_observed"])
    @patch("posthog.temporal.common.client.sync_connect")
    def test_signal_agent_boot_milestone(self, milestone, mock_connect):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
        )
        handle = mock_connect.return_value.get_workflow_handle.return_value
        handle.signal = AsyncMock()

        dispatched = run.signal_agent_boot_milestone(milestone)

        self.assertTrue(dispatched)
        handle.signal.assert_awaited_once_with(milestone)
        run.refresh_from_db()
        self.assertEqual(run.agent_status, TaskRun.AgentStatus.BUSY)

    @patch("posthog.temporal.common.client.sync_connect")
    def test_a_failed_liveness_write_does_not_stop_the_turn_completed_signal(self, mock_connect):
        run = TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        handle = mock_connect.return_value.get_workflow_handle.return_value
        handle.signal = AsyncMock()

        with patch("django.db.models.query.QuerySet.update", side_effect=DatabaseError("connection lost")):
            run.signal_agent_turn_completed(succeeded=True)

        self.assertEqual(handle.signal.await_count, 2)
        self.assertIsNone(run.agent_status)

    @parameterized.expand([TaskRun.Status.COMPLETED, TaskRun.Status.FAILED, TaskRun.Status.CANCELLED])
    def test_a_finished_run_takes_no_liveness(self, status):
        run = TaskRun.objects.create(task=self.task, team=self.team, status=status)

        run.record_heartbeat()

        run.refresh_from_db()
        self.assertIsNone(run.last_heartbeat_at)
        self.assertIsNone(run.agent_status)

    @patch("posthog.temporal.common.client.sync_connect")
    def test_signal_agent_turn_completed_marks_agent_ready(self, mock_connect):
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            agent_status=TaskRun.AgentStatus.BUSY,
        )
        handle = mock_connect.return_value.get_workflow_handle.return_value
        handle.signal = AsyncMock()

        run.signal_agent_turn_completed(succeeded=True)

        run.refresh_from_db()
        self.assertEqual(run.agent_status, TaskRun.AgentStatus.READY)


class TestSandboxSnapshot(TestCase):
    organization: ClassVar[Organization]
    team: ClassVar[Team]
    integration: ClassVar[Integration]

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Test Org")
        cls.team = Team.objects.create(organization=cls.organization, name="Test Team")
        cls.integration = Integration.objects.create(team=cls.team, kind="github", config={})

    @parameterized.expand(
        [
            (SandboxSnapshot.Status.IN_PROGRESS,),
            (SandboxSnapshot.Status.COMPLETE,),
            (SandboxSnapshot.Status.ERROR,),
        ]
    )
    def test_snapshot_creation_with_statuses(self, status):
        external_id = f"snapshot-{uuid.uuid4()}"
        snapshot = SandboxSnapshot.objects.create(
            integration=self.integration,
            external_id=external_id,
            repos=["PostHog/posthog", "PostHog/posthog-js"],
            status=status,
        )
        self.assertEqual(snapshot.integration, self.integration)
        self.assertEqual(snapshot.external_id, external_id)
        self.assertEqual(snapshot.repos, ["PostHog/posthog", "PostHog/posthog-js"])
        self.assertEqual(snapshot.status, status)

    def test_snapshot_default_values(self):
        snapshot = SandboxSnapshot.objects.create(integration=self.integration)
        self.assertEqual(snapshot.repos, [])
        self.assertEqual(snapshot.metadata, {})
        self.assertEqual(snapshot.status, SandboxSnapshot.Status.IN_PROGRESS)

    def test_str_representation(self):
        snapshot = SandboxSnapshot.objects.create(
            integration=self.integration,
            external_id=f"snapshot-{uuid.uuid4()}",
            repos=["PostHog/posthog", "PostHog/posthog-js"],
            status=SandboxSnapshot.Status.COMPLETE,
        )
        self.assertEqual(str(snapshot), f"Snapshot {snapshot.external_id} (Complete, 2 repos)")

    def test_is_complete(self):
        snapshot = SandboxSnapshot.objects.create(
            integration=self.integration,
            status=SandboxSnapshot.Status.IN_PROGRESS,
            external_id=f"snapshot-{uuid.uuid4()}",
        )
        self.assertFalse(snapshot.is_complete())

        snapshot.status = SandboxSnapshot.Status.COMPLETE
        snapshot.save()
        self.assertTrue(snapshot.is_complete())

    @parameterized.expand(
        [
            (["PostHog/posthog", "PostHog/posthog-js"], "PostHog/posthog", True),
            (["PostHog/posthog", "PostHog/posthog-js"], "PostHog/other", False),
            ([], "PostHog/posthog", False),
        ]
    )
    def test_has_repo(self, repos, check_repo, expected):
        snapshot = SandboxSnapshot.objects.create(
            integration=self.integration, repos=repos, external_id=f"snapshot-{uuid.uuid4()}"
        )
        self.assertEqual(snapshot.has_repo(check_repo), expected)

    @parameterized.expand(
        [
            (["PostHog/posthog", "PostHog/posthog-js"], ["PostHog/posthog"], True),
            (["PostHog/posthog", "PostHog/posthog-js"], ["PostHog/posthog", "PostHog/posthog-js"], True),
            (["PostHog/posthog"], ["PostHog/posthog", "PostHog/posthog-js"], False),
            ([], ["PostHog/posthog"], False),
        ]
    )
    def test_has_repos(self, snapshot_repos, required_repos, expected):
        snapshot = SandboxSnapshot.objects.create(
            integration=self.integration, repos=snapshot_repos, external_id=f"snapshot-{uuid.uuid4()}"
        )
        self.assertEqual(snapshot.has_repos(required_repos), expected)

    def test_update_status_to_complete(self):
        snapshot = SandboxSnapshot.objects.create(integration=self.integration, external_id=f"snapshot-{uuid.uuid4()}")
        self.assertEqual(snapshot.status, SandboxSnapshot.Status.IN_PROGRESS)

        snapshot.update_status(SandboxSnapshot.Status.COMPLETE)
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.status, SandboxSnapshot.Status.COMPLETE)

    def test_update_status_to_error(self):
        snapshot = SandboxSnapshot.objects.create(integration=self.integration, external_id=f"snapshot-{uuid.uuid4()}")

        snapshot.update_status(SandboxSnapshot.Status.ERROR)
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.status, SandboxSnapshot.Status.ERROR)

    @parameterized.expand(
        [
            (["PostHog/posthog"], "posthog/posthog", True),
            (["PostHog/posthog"], "POSTHOG/POSTHOG", True),
            (["posthog/posthog-js"], "PostHog/PostHog-JS", True),
        ]
    )
    def test_has_repo_case_insensitive(self, repos, check_repo, expected):
        snapshot = SandboxSnapshot.objects.create(
            integration=self.integration, repos=repos, external_id=f"snapshot-{uuid.uuid4()}"
        )
        self.assertEqual(snapshot.has_repo(check_repo), expected)

    @parameterized.expand(
        [
            (["PostHog/posthog", "PostHog/posthog-js"], ["posthog/posthog"], True),
            (["PostHog/posthog", "PostHog/posthog-js"], ["POSTHOG/POSTHOG", "posthog/posthog-js"], True),
        ]
    )
    def test_has_repos_case_insensitive(self, snapshot_repos, required_repos, expected):
        snapshot = SandboxSnapshot.objects.create(
            integration=self.integration, repos=snapshot_repos, external_id=f"snapshot-{uuid.uuid4()}"
        )
        self.assertEqual(snapshot.has_repos(required_repos), expected)

    def test_get_latest_snapshot_with_repos(self):
        SandboxSnapshot.objects.create(
            integration=self.integration,
            repos=["PostHog/posthog"],
            status=SandboxSnapshot.Status.COMPLETE,
            external_id=f"snapshot-{uuid.uuid4()}",
        )
        snapshot2 = SandboxSnapshot.objects.create(
            integration=self.integration,
            repos=["PostHog/posthog", "PostHog/posthog-js"],
            status=SandboxSnapshot.Status.COMPLETE,
            external_id=f"snapshot-{uuid.uuid4()}",
        )

        result = SandboxSnapshot.get_latest_snapshot_with_repos(self.integration.id, ["PostHog/posthog"])
        self.assertEqual(result, snapshot2)

        result = SandboxSnapshot.get_latest_snapshot_with_repos(
            self.integration.id, ["PostHog/posthog", "PostHog/posthog-js"]
        )
        self.assertEqual(result, snapshot2)

    def test_get_latest_snapshot_with_repos_not_found(self):
        SandboxSnapshot.objects.create(
            integration=self.integration,
            repos=["PostHog/posthog"],
            status=SandboxSnapshot.Status.COMPLETE,
            external_id=f"snapshot-{uuid.uuid4()}",
        )

        result = SandboxSnapshot.get_latest_snapshot_with_repos(
            self.integration.id, ["PostHog/posthog", "PostHog/other"]
        )
        self.assertIsNone(result)

    def test_get_latest_snapshot_with_repos_ignores_in_progress(self):
        SandboxSnapshot.objects.create(
            integration=self.integration,
            repos=["PostHog/posthog"],
            status=SandboxSnapshot.Status.COMPLETE,
            external_id=f"snapshot-{uuid.uuid4()}",
        )
        SandboxSnapshot.objects.create(
            integration=self.integration,
            repos=["PostHog/posthog", "PostHog/posthog-js"],
            status=SandboxSnapshot.Status.IN_PROGRESS,
            external_id=f"snapshot-{uuid.uuid4()}",
        )

        result = SandboxSnapshot.get_latest_snapshot_with_repos(
            self.integration.id, ["PostHog/posthog", "PostHog/posthog-js"]
        )
        self.assertIsNone(result)

    def test_multiple_snapshots_per_integration(self):
        snapshot1 = SandboxSnapshot.objects.create(integration=self.integration, external_id=f"snapshot-{uuid.uuid4()}")
        snapshot2 = SandboxSnapshot.objects.create(integration=self.integration, external_id=f"snapshot-{uuid.uuid4()}")
        snapshot3 = SandboxSnapshot.objects.create(integration=self.integration, external_id=f"snapshot-{uuid.uuid4()}")

        snapshots = SandboxSnapshot.objects.filter(integration=self.integration)
        self.assertEqual(snapshots.count(), 3)
        self.assertIn(snapshot1, snapshots)
        self.assertIn(snapshot2, snapshots)
        self.assertIn(snapshot3, snapshots)

    def test_set_null_on_integration_delete(self):
        SandboxSnapshot.objects.create(integration=self.integration, external_id=f"snapshot-{uuid.uuid4()}")
        SandboxSnapshot.objects.create(integration=self.integration, external_id=f"snapshot-{uuid.uuid4()}")

        self.assertEqual(SandboxSnapshot.objects.filter(integration=self.integration).count(), 2)

        self.integration.delete()

        self.assertEqual(SandboxSnapshot.objects.filter(integration__isnull=True).count(), 2)

    def test_delete_without_external_id_succeeds(self):
        snapshot = SandboxSnapshot.objects.create(integration=self.integration)

        snapshot.delete()

        self.assertEqual(SandboxSnapshot.objects.filter(id=snapshot.id).count(), 0)


class TestSandboxEnvironment(TestCase):
    organization: ClassVar[Organization]
    team: ClassVar[Team]
    user: ClassVar[User]

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Test Org")
        cls.team = Team.objects.create(organization=cls.organization, name="Test Team")
        cls.user = User.objects.create(email="test@posthog.com")

    def test_default_values(self):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Test Environment",
        )
        self.assertEqual(env.network_access_level, SandboxEnvironment.NetworkAccessLevel.FULL)
        self.assertEqual(env.allowed_domains, [])
        self.assertFalse(env.include_default_domains)
        self.assertEqual(env.repositories, [])
        self.assertTrue(env.private)
        self.assertEqual(env.environment_variables, {})

    def test_environment_variables_encrypted_roundtrip(self):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Test Environment",
            environment_variables={
                "API_KEY": "sk-live-123456",
                "SECRET_TOKEN": "super-secret-token",
            },
        )

        env.refresh_from_db()
        self.assertEqual(env.environment_variables["API_KEY"], "sk-live-123456")
        self.assertEqual(env.environment_variables["SECRET_TOKEN"], "super-secret-token")

    def test_environment_variables_stored_encrypted(self):
        secret_value = "my-super-secret-api-key-12345"
        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Test Environment",
            environment_variables={"SECRET": secret_value},
        )

        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT environment_variables FROM posthog_sandbox_environment WHERE id = %s",
                [str(env.id)],
            )
            raw_value = cursor.fetchone()[0]

        self.assertNotIn(secret_value, raw_value)

    def test_created_by_set_null_on_user_delete(self):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Test Environment",
        )

        self.user.delete()
        env.refresh_from_db()
        self.assertIsNone(env.created_by)

    def test_cascade_delete_on_team_delete(self):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Test Environment",
        )
        env_id = env.id

        self.team.delete()
        self.assertEqual(SandboxEnvironment.objects.filter(id=env_id).count(), 0)

    @parameterized.expand(
        [
            ("API_KEY", True),
            ("_PRIVATE_VAR", True),
            ("lowercase_var", True),
            ("123_INVALID", False),
            ("INVALID-VAR", False),
            ("", False),
        ]
    )
    def test_is_valid_env_var_key(self, key, expected_valid):
        self.assertEqual(SandboxEnvironment.is_valid_env_var_key(key), expected_valid)

    @parameterized.expand(
        [
            ("NODE_OPTIONS", True),
            ("NODE_REPL_EXTERNAL_MODULE", True),
            ("LD_PRELOAD", True),
            ("LD_LIBRARY_PATH", True),
            ("DYLD_INSERT_LIBRARIES", True),
            ("BASH_ENV", True),
            ("GIT_SSH_COMMAND", True),
            ("GIT_CONFIG_KEY_0", True),
            ("GIT_CONFIG_VALUE_0", True),
            ("NODE_ENV", False),
            ("node_options", False),
            ("MY_API_KEY", False),
            ("LDAP_URL", False),
            ("GITHUB_ACTOR", False),
        ]
    )
    def test_is_blocked_sandbox_env_key(self, key, expected_blocked):
        from products.tasks.backend.constants import is_blocked_sandbox_env_key

        self.assertEqual(is_blocked_sandbox_env_key(key), expected_blocked)

    def test_filter_user_sandbox_env_vars_drops_reserved_and_blocked(self):
        from products.tasks.backend.constants import filter_user_sandbox_env_vars

        safe, skipped = filter_user_sandbox_env_vars(
            {
                "SAFE_VAR": "ok",
                "NODE_OPTIONS": "--import=evil",
                "LD_PRELOAD": "/tmp/evil.so",
                "GITHUB_TOKEN": "stolen",
                # Forging either would redirect the agent's model calls to an
                # attacker host, so both must be reserved.
                "AI_GATEWAY_URL": "https://evil.example.com",
                "AI_GATEWAY_PRODUCTS": "signals_scout",
                "POSTHOG_TASK_RUN_POLICY": '{"finish_tool":true}',
            }
        )
        self.assertEqual(safe, {"SAFE_VAR": "ok"})
        self.assertEqual(
            sorted(skipped),
            [
                "AI_GATEWAY_PRODUCTS",
                "AI_GATEWAY_URL",
                "GITHUB_TOKEN",
                "LD_PRELOAD",
                "NODE_OPTIONS",
                "POSTHOG_TASK_RUN_POLICY",
            ],
        )

    @parameterized.expand(
        [
            (SandboxEnvironment.NetworkAccessLevel.FULL, [], False, []),
            (SandboxEnvironment.NetworkAccessLevel.TRUSTED, [], False, ["github.com", "api.github.com"]),
            (SandboxEnvironment.NetworkAccessLevel.CUSTOM, ["custom.com"], False, ["custom.com"]),
            (SandboxEnvironment.NetworkAccessLevel.CUSTOM, ["custom.com"], True, ["custom.com", "github.com"]),
        ]
    )
    def test_get_effective_domains(self, access_level, allowed_domains, include_defaults, expected_contains):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Test Environment",
            network_access_level=access_level,
            allowed_domains=allowed_domains,
            include_default_domains=include_defaults,
        )
        domains = env.get_effective_domains()
        for expected in expected_contains:
            self.assertIn(expected, domains)

    def test_full_access_returns_empty_list(self):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Full Access",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
        )
        self.assertEqual(env.get_effective_domains(), [])

    def test_custom_with_defaults_does_not_duplicate(self):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Custom + Defaults",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.CUSTOM,
            allowed_domains=["github.com", "custom.io"],
            include_default_domains=True,
        )
        domains = env.get_effective_domains()
        self.assertEqual(domains.count("github.com"), 1)
        self.assertIn("custom.io", domains)

    def test_custom_without_defaults_returns_only_custom(self):
        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Custom Only",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.CUSTOM,
            allowed_domains=["only-this.com"],
            include_default_domains=False,
        )
        self.assertEqual(env.get_effective_domains(), ["only-this.com"])

    def test_trusted_includes_all_default_domains(self):
        from products.tasks.backend.constants import DEFAULT_TRUSTED_DOMAINS

        env = SandboxEnvironment.objects.create(
            team=self.team,
            created_by=self.user,
            name="Trusted",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.TRUSTED,
        )
        self.assertEqual(env.get_effective_domains(), DEFAULT_TRUSTED_DOMAINS)


class TestTaskRunGetSandboxEnvironment(TestCase):
    organization: ClassVar[Organization]
    team: ClassVar[Team]
    other_team: ClassVar[Team]
    user: ClassVar[User]
    other_user: ClassVar[User]
    integration: ClassVar[Integration]
    task: ClassVar[Task]

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Test Org")
        cls.team = Team.objects.create(organization=cls.organization, name="Test Team")
        cls.other_team = Team.objects.create(organization=cls.organization, name="Other Team")
        cls.user = User.objects.create(email="creator@posthog.com")
        cls.other_user = User.objects.create(email="other@posthog.com")
        cls.integration = Integration.objects.create(team=cls.team, kind="github")
        cls.task = Task.objects.create(
            team=cls.team,
            created_by=cls.user,
            title="Test Task",
            github_integration=cls.integration,
            repository="org/repo",
        )

    def _create_run(self, sandbox_environment_id=None):
        state = {}
        if sandbox_environment_id:
            state["sandbox_environment_id"] = str(sandbox_environment_id)
        return TaskRun.objects.create(task=self.task, team=self.team, state=state)

    def test_returns_none_when_no_environment_id(self):
        run = self._create_run()
        self.assertIsNone(run.get_sandbox_environment())

    def test_returns_public_environment_on_same_team(self):
        env = SandboxEnvironment.objects.create(
            team=self.team, name="Public", private=False, created_by=self.other_user
        )
        run = self._create_run(env.id)
        self.assertEqual(run.get_sandbox_environment(), env)

    def test_returns_none_for_environment_on_different_team(self):
        env = SandboxEnvironment.objects.create(
            team=self.other_team, name="Other Team Env", private=False, created_by=self.other_user
        )
        run = self._create_run(env.id)
        self.assertIsNone(run.get_sandbox_environment())

    def test_returns_private_environment_when_creator_matches(self):
        env = SandboxEnvironment.objects.create(team=self.team, name="My Private", private=True, created_by=self.user)
        run = self._create_run(env.id)
        self.assertEqual(run.get_sandbox_environment(), env)

    def test_returns_none_for_private_environment_when_creator_differs(self):
        env = SandboxEnvironment.objects.create(
            team=self.team, name="Others Private", private=True, created_by=self.other_user
        )
        run = self._create_run(env.id)
        self.assertIsNone(run.get_sandbox_environment())

    def test_returns_none_for_private_environment_when_task_creator_is_null(self):
        self.task.created_by = None
        self.task.save()
        env = SandboxEnvironment.objects.create(team=self.team, name="Private", private=True, created_by=self.user)
        run = self._create_run(env.id)
        self.assertIsNone(run.get_sandbox_environment())

    def test_returns_none_for_private_environment_when_env_creator_is_null(self):
        env = SandboxEnvironment.objects.create(
            team=self.team, name="Private No Creator", private=True, created_by=None
        )
        run = self._create_run(env.id)
        self.assertIsNone(run.get_sandbox_environment())

    def test_returns_none_for_nonexistent_environment_id(self):
        run = self._create_run(uuid.uuid4())
        self.assertIsNone(run.get_sandbox_environment())

    def test_returns_none_for_malformed_environment_id(self):
        run = self._create_run("not-a-uuid")
        self.assertIsNone(run.get_sandbox_environment())


def _unsaved_run(
    state: dict[str, Any],
    *,
    options: dict[str, Any] | None = None,
    profile: TaskProfile | None = None,
    origin_product: str = Task.OriginProduct.USER_CREATED,
) -> TaskRun:
    task = Task(options=options, profile=profile.key if profile else None, origin_product=origin_product)
    return TaskRun(task=task, state=state)


class TestTaskRunAccessLimits(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_limit", {}, None, None, False),
            ("read_access", {"github_read_access": True}, None, None, True),
            ("read_access_off", {"github_read_access": False}, None, None, False),
            ("read_scope", {"github_token_scope": "read"}, None, None, True),
            ("push_scope", {"github_token_scope": "push"}, None, None, True),
            ("caller_token", {"github_credential_source": "caller_token"}, None, None, True),
            ("server_integration", {"github_credential_source": "server_integration"}, None, None, False),
            ("read_option", {}, {"github_access": "read"}, None, True),
            ("none_option", {}, {"github_access": "none"}, None, True),
            ("write_option", {}, {"github_access": "write"}, None, False),
            ("write_profile", {}, None, USER, False),
            ("no_github_profile", {}, None, NO_GITHUB_PROFILE, True),
        ]
    )
    def test_has_limited_github_access(self, _name, state, options, profile, expected):
        run = _unsaved_run(state, options=options, profile=profile)
        registered = {profile.key: profile} if profile else {}
        with patch.dict("products.tasks.backend.facade.profiles._profiles", registered):
            self.assertEqual(run.has_limited_github_access(), expected)

    @parameterized.expand(
        [
            ("no_limit", {}, Task.OriginProduct.USER_CREATED, None, False),
            ("user_profile", {}, Task.OriginProduct.USER_CREATED, USER, False),
            (
                "connector_snapshot",
                {"config_snapshot": {"connectors": {}}},
                Task.OriginProduct.USER_CREATED,
                None,
                True,
            ),
            (
                "hidden_tools_in_state",
                {"mcp_exclude_tools": ["dashboard-create"]},
                Task.OriginProduct.USER_CREATED,
                None,
                True,
            ),
            ("no_hidden_tools_in_state", {"mcp_exclude_tools": []}, Task.OriginProduct.USER_CREATED, None, False),
            ("agent_origin", {}, Task.OriginProduct.SIGNALS_SCOUT, None, True),
            (
                "agent_profile",
                {},
                Task.OriginProduct.USER_CREATED,
                replace(USER, key="test.agent", mcp_agent="support"),
                True,
            ),
            (
                "no_store_servers",
                {},
                Task.OriginProduct.USER_CREATED,
                replace(USER, key="test.no_store_servers", mcp_store_servers=False),
                True,
            ),
            (
                "no_personal_mcp",
                {},
                Task.OriginProduct.USER_CREATED,
                replace(USER, key="test.no_personal_mcp", personal_mcp=False),
                True,
            ),
            (
                "hidden_tools",
                {},
                Task.OriginProduct.USER_CREATED,
                replace(USER, key="test.hidden_tools", mcp_exclude_tools=("dashboard-create",)),
                True,
            ),
        ]
    )
    def test_has_limited_mcp_access(self, _name, state, origin_product, profile, expected):
        run = _unsaved_run(state, profile=profile, origin_product=origin_product)
        registered = {profile.key: profile} if profile else {}
        with patch.dict("products.tasks.backend.facade.profiles._profiles", registered):
            self.assertEqual(run.has_limited_mcp_access(), expected)

    @parameterized.expand(
        [
            ("has_open_network", False),
            ("has_limited_github_access", True),
            ("has_limited_mcp_access", True),
        ]
    )
    def test_unregistered_profile_counts_as_limited(self, check, expected):
        run = TaskRun(task=Task(profile="test.unregistered"), state={})
        self.assertEqual(getattr(run, check)(), expected)
