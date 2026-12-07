from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import time_machine
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, call, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.limiter.policies import Priority
from posthog.models import Integration, Organization, Team
from posthog.models.github_integration_base import GitHubIntegrationError
from posthog.models.integration import GitHubIntegration
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.user import User
from posthog.models.user_integration import UserGitHubIntegration, UserIntegration

from products.mcp_store.backend.facade.contracts import (
    ActiveInstallation,
    SandboxInstallations,
    UnmountedInstallation,
    UnmountedInstallationReason,
)
from products.tasks.backend.constants import DEFAULT_SANDBOX_WORKING_DIR, RESUME_SNAPSHOT_KIND
from products.tasks.backend.exceptions import CredentialUnavailableError, ProcessTaskFatalError
from products.tasks.backend.facade.profiles import TaskProfile, get_task_profile
from products.tasks.backend.models import Task
from products.tasks.backend.redis import get_tasks_cache
from products.tasks.backend.temporal.process_task.utils import (
    POSTHOG_MCP_DESCRIPTION,
    PUSH_SANDBOX_GITHUB_PERMISSIONS,
    READONLY_SANDBOX_GITHUB_PERMISSIONS,
    GitHubCredentialSource,
    McpServerConfig,
    PrAuthorshipMode,
    RunState,
    build_imported_mcp_server_configs,
    get_git_identity_env_vars,
    get_github_credential_source,
    get_github_token,
    get_imported_mcp_server_configs,
    get_models_for_runtime_adapter,
    get_pr_authorship_mode,
    get_relayed_mcp_server_names,
    get_sandbox_github_token,
    get_sandbox_ph_mcp_configs,
    get_supported_reasoning_efforts,
    get_task_run_actor_user,
    get_task_run_credential_user,
    get_user_github_integration,
    get_user_mcp_server_configs,
    include_personal_mcp_for_task,
    is_bot_authorship_fallback,
    is_caller_token_run,
    loop_mcp_installation_allowlist,
    mcp_exclude_tools_for_task,
    mcp_exclude_tools_from_state,
    mcp_exec_skills_env_vars,
    parse_run_state,
    posthog_code_keeps_bundled_skills,
    resolve_user_github_integration_for_task,
    sanitize_mcp_exclude_tools,
    unmounted_mcp_installations_notice,
    upgrade_run_to_user_authorship,
)

BUSINESS_KNOWLEDGE = get_task_profile("business_knowledge")


@pytest.mark.parametrize(
    "access,permissions",
    [(None, "write"), ("read", "read")],
)
def test_linked_repository_token_covers_only_linked_repositories_of_one_installation(access, permissions):
    from products.tasks.backend.facade.profiles import _profile_repositories, register_profile_repositories
    from products.tasks.backend.temporal.process_task.utils import (
        LINKED_REPOSITORY_WRITE_PERMISSIONS,
        linked_repository_token,
    )

    task = MagicMock(id=uuid4(), profile="linked-test", created_by_id=42, github_access_limit=access)
    first, second = MagicMock(), MagicMock()
    first.integration.pk, second.integration.pk = 1, 2
    installations = {"example/app": first, "example/api": first, "other/tool": second, "example/gone": None}
    register_profile_repositories("linked-test", lambda task_id: ["Example/App", "other/tool", "example/gone"])
    try:
        with (
            patch(
                "products.tasks.backend.temporal.process_task.utils.personal_repository_installation",
                side_effect=lambda user_id, repository: installations[repository],
            ),
            patch(
                "products.tasks.backend.temporal.process_task.utils._mint_repository_scoped_token",
                return_value="test-token",
            ) as mint,
        ):
            assert linked_repository_token(task, ["example/api"]) == "test-token"
            mint.assert_called_once_with(
                first,
                ["example/app", "example/api"],
                LINKED_REPOSITORY_WRITE_PERMISSIONS if permissions == "write" else READONLY_SANDBOX_GITHUB_PERMISSIONS,
            )
            task.github_access_limit = "none"
            assert linked_repository_token(task, ["example/api"]) == ""
            assert mint.call_count == 1
            task.github_access_limit = access
            register_profile_repositories("linked-test", lambda task_id: [])
            assert linked_repository_token(task, []) == ""
            task.profile = None
            assert linked_repository_token(task, []) is None
            task.profile = "unregistered-test"
            assert linked_repository_token(task, ["example/api"]) == ""
            assert mint.call_count == 1
    finally:
        _profile_repositories.pop("linked-test", None)


class TestRuntimeModelCapabilities(SimpleTestCase):
    def test_glm_5_3_supports_claude_reasoning_efforts(self) -> None:
        for model in ("zai-org/glm-5.3", "zai-org/glm-5.3-flash"):
            assert model in get_models_for_runtime_adapter("claude")
            assert tuple(effort.value for effort in get_supported_reasoning_efforts("claude", model)) == (
                "high",
                "max",
            )

    def test_kimi_is_known_without_selectable_reasoning_effort(self) -> None:
        assert "moonshotai/kimi-k3" in get_models_for_runtime_adapter("claude")
        assert get_supported_reasoning_efforts("claude", "moonshotai/kimi-k3") == ()

    @parameterized.expand([("claude-fable-5",), ("claude-fable-5-1",), ("claude-fable-5-2",)])
    def test_fable_models_support_all_public_reasoning_efforts(self, model: str) -> None:
        assert model in get_models_for_runtime_adapter("claude")
        assert tuple(effort.value for effort in get_supported_reasoning_efforts("claude", model)) == (
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "ultracode",
        )


class TestRunStateModelAccess(SimpleTestCase):
    @parameterized.expand(
        [
            ({}, "posthog-gateway", None),
            (
                {"claude_model_access": "own-subscription", "claude_subscription_user_id": 12},
                "own-subscription",
                "claude",
            ),
            (
                {
                    "runtime_adapter": "codex",
                    "codex_model_access": "own-subscription",
                    "codex_subscription_user_id": 12,
                },
                "own-subscription",
                "codex",
            ),
        ]
    )
    def test_decodes_legacy_fields(self, state: dict, kind: str, adapter: str | None) -> None:
        access = RunState.model_validate(state).model_access
        assert access.kind == kind
        assert access.adapter == adapter
        assert access.owner_id == (12 if adapter else None)

    @parameterized.expand(
        [
            ({"claude_model_access": "own-subscription", "codex_model_access": "own-subscription"},),
            ({"runtime_adapter": "claude", "codex_model_access": "own-subscription"},),
            ({"runtime_adapter": "codex", "claude_model_access": "own-subscription"},),
        ]
    )
    def test_rejects_incompatible_subscriptions(self, state: dict) -> None:
        with self.assertRaises(ValueError):
            _ = RunState.model_validate(state).model_access


class TestRunStateResumeCompatibility(SimpleTestCase):
    @parameterized.expand(
        [
            ("resume", {"handoff_resumed": True}, True, False),
            ("idle", {"handoff_resumed": True, "handoff_resume_idle": True}, True, True),
        ]
    )
    def test_parse_run_state_accepts_legacy_resume_keys(
        self, _name: str, state: dict[str, bool], expected_resume: bool, expected_idle: bool
    ) -> None:
        parsed = parse_run_state(state)

        self.assertEqual(parsed.same_run_resume, expected_resume)
        self.assertEqual(parsed.same_run_resume_idle, expected_idle)


LONG_AGO = "2000-01-01T00:00:00+00:00"
FAR_FUTURE = "2999-01-01T00:00:00+00:00"


class TestRunStateSnapshotPaths(SimpleTestCase):
    @parameterized.expand(
        [
            ("workspace_path", {"snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR}, DEFAULT_SANDBOX_WORKING_DIR),
            # A disallowed stored path invalidates the snapshot (None) — it must NOT be remapped
            # to the default: the snapshot's content layout only fits the path it was captured
            # from. "/tmp" is the legacy default whose re-mount killed the sandbox.
            ("legacy_tmp_path", {"snapshot_mount_path": "/tmp"}, None),
            ("unsupported_path", {"snapshot_mount_path": "/tmp/agent-env"}, None),
            ("no_path", {}, None),
        ]
    )
    def test_resume_snapshot_mount_path(self, _name: str, state: dict[str, str], expected_path: str | None) -> None:
        assert RunState.model_validate(state).resume_snapshot_mount_path() == expected_path

    @parameterized.expand(
        [
            ("workspace_path", {"snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR}, True),
            ("legacy_tmp_path", {"snapshot_mount_path": "/tmp"}, False),
            ("no_path", {}, False),
            (
                "not_expired",
                {"snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR, "snapshot_expires_at": FAR_FUTURE},
                True,
            ),
            (
                "expired",
                {"snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR, "snapshot_expires_at": LONG_AGO},
                False,
            ),
        ]
    )
    def test_resume_snapshot_is_usable(self, _name: str, state: dict[str, str], expected: bool) -> None:
        assert RunState.model_validate(state).resume_snapshot_is_usable() is expected

    @parameterized.expand(
        [
            (
                "directory_full_triple",
                {
                    "snapshot_external_id": "im-dir",
                    "snapshot_kind": RESUME_SNAPSHOT_KIND,
                    "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
                },
                {
                    "snapshot_external_id": "im-dir",
                    "snapshot_kind": RESUME_SNAPSHOT_KIND,
                    "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
                },
            ),
            (
                "agent_memory_locked",
                {
                    "snapshot_external_id": "im-dir",
                    "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
                    "agent_memory_locked": True,
                },
                {
                    "snapshot_external_id": "im-dir",
                    "snapshot_kind": RESUME_SNAPSHOT_KIND,
                    "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
                    "agent_memory_locked": True,
                },
            ),
            (
                "agent_memory_locked_without_snapshot",
                {"agent_memory_locked": True},
                {},
            ),
            (
                "legacy_no_mount_path",
                {"snapshot_external_id": "im-old"},
                {},
            ),
            (
                "unusable_directory",
                {
                    "snapshot_external_id": "im-dir",
                    "snapshot_kind": RESUME_SNAPSHOT_KIND,
                    "snapshot_mount_path": "/tmp",
                },
                {},
            ),
            (
                "keeps_expiry",
                {
                    "snapshot_external_id": "im-dir",
                    "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
                    "snapshot_expires_at": FAR_FUTURE,
                },
                {
                    "snapshot_external_id": "im-dir",
                    "snapshot_kind": RESUME_SNAPSHOT_KIND,
                    "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
                    "snapshot_expires_at": FAR_FUTURE,
                },
            ),
            (
                "expired",
                {
                    "snapshot_external_id": "im-dir",
                    "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
                    "snapshot_expires_at": LONG_AGO,
                },
                {},
            ),
            ("no_snapshot", {}, {}),
        ]
    )
    def test_resume_snapshot_carry_state(self, _name: str, state: dict[str, Any], expected: dict[str, Any]) -> None:
        assert RunState.model_validate(state).resume_snapshot_carry_state() == expected


class TestGetSandboxMcpConfigs(SimpleTestCase):
    TOKEN = "phx_test_token"
    PROJECT_ID = 42

    def _expected_headers(self, *, read_only: bool = True, consumer: str = "posthog-code") -> list[dict[str, str]]:
        return [
            {"name": "Authorization", "value": f"Bearer {self.TOKEN}"},
            {"name": "x-posthog-project-id", "value": str(self.PROJECT_ID)},
            {"name": "x-posthog-mcp-version", "value": "2"},
            {"name": "x-posthog-read-only", "value": str(read_only).lower()},
            {"name": "x-posthog-mcp-consumer", "value": consumer},
        ]

    @parameterized.expand(
        [
            ("https://mcp.eu.posthog.com/mcp", "https://mcp.eu.posthog.com/mcp"),
            ("http://localhost:8787/mcp", "http://host.docker.internal:8787/mcp"),
            ("http://127.0.0.1:8787/mcp", "http://host.docker.internal:8787/mcp"),
        ]
    )
    def test_uses_the_mcp_server_url_setting(self, mcp_server_url: str, expected_mcp_url: str) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = mcp_server_url
            configs = get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID)
            assert configs == [
                McpServerConfig(
                    type="http",
                    name="posthog",
                    url=expected_mcp_url,
                    headers=self._expected_headers(),
                    description=POSTHOG_MCP_DESCRIPTION,
                )
            ]

    def test_explicit_sandbox_mcp_url_takes_precedence(self) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = "https://custom-mcp.example.com/mcp"
            mock_settings.MCP_SERVER_URL = "https://mcp.us.posthog.com/mcp"
            configs = get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID)
            assert configs == [
                McpServerConfig(
                    type="http",
                    name="posthog",
                    url="https://custom-mcp.example.com/mcp",
                    headers=self._expected_headers(),
                    description=POSTHOG_MCP_DESCRIPTION,
                )
            ]

    def test_full_scopes_preset(self) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = "https://mcp.us.posthog.com/mcp"
            configs = get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID, scopes="full")
            assert configs == [
                McpServerConfig(
                    type="http",
                    name="posthog",
                    url="https://mcp.us.posthog.com/mcp",
                    headers=self._expected_headers(read_only=False),
                    description=POSTHOG_MCP_DESCRIPTION,
                )
            ]

    @parameterized.expand(
        [
            (["feature_flag:read", "feature_flag:write"], False),
            (["hogs:read", "hogs_scout:read", "hogs_scout:write"], False),
            (["hogs:read", "hogs_scout:read", "hogs_task:write"], False),
            (["hogs:read", "hogs_scout:read"], True),
            (["feature_flag:read", "insight:read"], True),
        ]
    )
    def test_custom_scopes_read_only_header(self, scopes: list[str], read_only: bool) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = "https://mcp.us.posthog.com/mcp"
            configs = get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID, scopes=scopes)
            assert configs == [
                McpServerConfig(
                    type="http",
                    name="posthog",
                    url="https://mcp.us.posthog.com/mcp",
                    headers=self._expected_headers(read_only=read_only),
                    description=POSTHOG_MCP_DESCRIPTION,
                )
            ]

    def test_empty_scopes_omit_posthog_mcp(self) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = "https://mcp.example.com/mcp"
            mock_settings.MCP_SERVER_URL = "https://fallback.example.com/mcp"
            assert get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID, scopes=[]) == []

    def test_returns_empty_list_when_no_mcp_server_url(self) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = ""
            assert get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID) == []

    def test_task_id_adds_attribution_header(self) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = "https://mcp.us.posthog.com/mcp"
            configs = get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID, task_id="task-uuid-123")
            assert configs[0].headers == [
                *self._expected_headers(),
                {"name": "X-PostHog-Task-Id", "value": "task-uuid-123"},
            ]

    def test_origin_product_adds_task_origin_header(self) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = "https://mcp.us.posthog.com/mcp"
            configs = get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID, origin_product="signals_scout")
            assert configs[0].headers == [
                *self._expected_headers(),
                {"name": "X-PostHog-Task-Origin", "value": "signals_scout"},
            ]

    def test_no_task_id_omits_attribution_header(self) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = "https://mcp.us.posthog.com/mcp"
            configs = get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID)
            assert all(h["name"] != "X-PostHog-Task-Id" for h in configs[0].headers)

    def test_describes_posthog_capabilities_for_agent_discovery(self) -> None:
        # A pi agent searches its configured servers before connecting to any of them, matching
        # only the server name and this description. Without capability words, an agent looking
        # for "insights" or "feature flags" concludes it has no PostHog tools.
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = "https://mcp.us.posthog.com/mcp"
            description = get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID)[0].description or ""

        for capability in ("insight", "dashboard", "feature flag", "experiment", "error", "sql"):
            assert capability in description.lower()

    @parameterized.expand(
        [
            (None, False, None, "posthog-code"),
            ("", False, None, "posthog-code"),
            ("posthog-code", False, None, "posthog-code"),
            ("some-other-origin", False, None, "posthog-code"),
            ("slack", False, None, "slack"),
            ("workflow", True, None, "slack"),
            ("posthog_ai", False, None, "posthog_ai"),
            ("eval", False, None, "eval"),
            (None, False, "posthog_ai", "posthog_ai"),
            ("", False, "posthog_ai", "posthog_ai"),
            (None, True, "posthog_ai", "slack"),
            ("slack", False, "posthog_ai", "slack"),
            ("eval", False, "posthog_ai", "eval"),
            ("posthog-code", False, "posthog_ai", "posthog-code"),
            ("some-other-origin", False, "posthog_ai", "posthog-code"),
            (None, False, "signals_scout", "posthog-code"),
        ]
    )
    def test_consumer_header_reflects_reply_context(
        self,
        interaction_origin: str | None,
        slack_reply_context: bool,
        origin_product: str | None,
        expected_consumer: str,
    ) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = "https://mcp.us.posthog.com/mcp"
            configs = get_sandbox_ph_mcp_configs(
                self.TOKEN,
                self.PROJECT_ID,
                interaction_origin=interaction_origin,
                slack_reply_context=slack_reply_context,
                origin_product=origin_product,
                bundled_skills=True,
            )
            assert configs == [
                McpServerConfig(
                    type="http",
                    name="posthog",
                    url="https://mcp.us.posthog.com/mcp",
                    headers=[
                        *self._expected_headers(consumer=expected_consumer),
                        *(
                            [{"name": "x-posthog-mcp-bundled-skills", "value": "true"}]
                            if expected_consumer == "posthog-code"
                            else []
                        ),
                        *([{"name": "X-PostHog-Task-Origin", "value": origin_product}] if origin_product else []),
                    ],
                    description=POSTHOG_MCP_DESCRIPTION,
                )
            ]

    def test_exclude_tools_header(self) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.settings") as mock_settings:
            mock_settings.SANDBOX_MCP_URL = None
            mock_settings.MCP_SERVER_URL = "https://mcp.us.posthog.com/mcp"
            configs = get_sandbox_ph_mcp_configs(
                self.TOKEN, self.PROJECT_ID, exclude_tools=["docs-search", "DOCS-SEARCH", "not a tool"]
            )
            assert {"name": "x-posthog-exclude-tools", "value": "docs-search"} in configs[0].headers
            omitted = get_sandbox_ph_mcp_configs(self.TOKEN, self.PROJECT_ID)
            assert all(header["name"] != "x-posthog-exclude-tools" for header in omitted[0].headers)


class TestMcpExcludeTools(SimpleTestCase):
    @parameterized.expand(
        [
            (["docs-search", "DOCS-SEARCH", "not a tool"], ["docs-search"]),
            (None, []),
            ([], []),
        ]
    )
    def test_sanitize_mcp_exclude_tools(self, names, expected) -> None:
        assert sanitize_mcp_exclude_tools(names) == expected

    def test_mcp_exclude_tools_from_state_requires_a_string_list(self) -> None:
        assert mcp_exclude_tools_from_state({"mcp_exclude_tools": ["docs-search", 1]}) == ["docs-search"]
        assert mcp_exclude_tools_from_state({"mcp_exclude_tools": "docs-search"}) == []
        assert mcp_exclude_tools_from_state(None) == []

    @parameterized.expand(
        [
            ("no_profile", None, ["docs-search"], ["docs-search"]),
            ("profile_only", ("user-get",), None, ["user-get"]),
            ("profile_and_run", ("user-get",), ["docs-search", "user-get"], ["user-get", "docs-search"]),
            ("profile_hides_nothing", (), ["docs-search"], ["docs-search"]),
        ]
    )
    def test_mcp_exclude_tools_for_task_adds_the_run_to_the_profile(
        self, _name: str, profile_tools: tuple[str, ...] | None, run_tools: list[str] | None, expected: list[str]
    ) -> None:
        task = MagicMock()
        task.stored_profile = (
            None if profile_tools is None else replace(BUSINESS_KNOWLEDGE, mcp_exclude_tools=profile_tools)
        )
        state = None if run_tools is None else {"mcp_exclude_tools": run_tools}
        assert mcp_exclude_tools_for_task(task, state) == expected

    @parameterized.expand(
        [
            ("profile_and_run_fill_the_cap", 31, 1, False),
            ("run_overflows_the_cap", 31, 2, True),
            ("run_alone_overflows_the_cap", 0, 34, True),
        ]
    )
    def test_mcp_exclude_tools_for_task_refuses_a_run_past_the_cap(
        self, _name: str, profile_count: int, run_count: int, refused: bool
    ) -> None:
        profile_tools = tuple(f"profile-{i}" for i in range(profile_count))
        run_tools = [f"run-{i}" for i in range(run_count)]
        task = MagicMock()
        task.stored_profile = replace(BUSINESS_KNOWLEDGE, mcp_exclude_tools=profile_tools)
        labels = {"profile": BUSINESS_KNOWLEDGE.key}
        before = REGISTRY.get_sample_value("posthog_tasks_mcp_exclude_tools_over_cap_total", labels) or 0

        if refused:
            with pytest.raises(ProcessTaskFatalError):
                mcp_exclude_tools_for_task(task, {"mcp_exclude_tools": run_tools})
        else:
            assert mcp_exclude_tools_for_task(task, {"mcp_exclude_tools": run_tools}) == [*profile_tools, *run_tools]

        after = REGISTRY.get_sample_value("posthog_tasks_mcp_exclude_tools_over_cap_total", labels) or 0
        assert after - before == (1 if refused else 0)


class TestMcpServerConfigToDict(SimpleTestCase):
    def test_description_is_serialized_for_the_sandbox(self) -> None:
        # The agent server drops keys the schema doesn't declare, so an unserialized
        # description never reaches the agent's tool search.
        config = McpServerConfig(
            type="http",
            name="Linear",
            url="https://mcp.example.com/mcp",
            description="Manage Linear issues, projects, and workflows.",
        )
        assert config.to_dict()["description"] == "Manage Linear issues, projects, and workflows."

    def test_minimal_config(self) -> None:
        config = McpServerConfig(type="http", name="posthog", url="https://mcp.posthog.com/mcp")
        assert config.to_dict() == {
            "type": "http",
            "name": "posthog",
            "url": "https://mcp.posthog.com/mcp",
            "headers": [],
        }

    def test_config_with_headers(self) -> None:
        config = McpServerConfig(
            type="http",
            name="posthog",
            url="https://mcp.example.com/mcp",
            headers=[{"name": "Authorization", "value": "Bearer token"}],
        )
        assert config.to_dict() == {
            "type": "http",
            "name": "posthog",
            "url": "https://mcp.example.com/mcp",
            "headers": [{"name": "Authorization", "value": "Bearer token"}],
        }


class TestUnmountedMcpInstallationsNotice(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "needs_reconnect",
                "1 MCP Store connection was not added to this run: Linear (reconnect it in the MCP Store).",
            ),
            (
                "teammate_needs_reconnect",
                "1 MCP Store connection was not added to this run: Linear (the teammate who shared it needs to reconnect it).",
            ),
            (
                "not_shared",
                "1 MCP Store connection was not added to this run: Linear (share it with this agent in the MCP Store).",
            ),
            (
                "owner_only",
                "1 MCP Store connection was not added to this run: Linear (only the person who connected it can use it).",
            ),
            ("not_selected", None),
            ("replaced_by_personal", None),
        ]
    )
    def test_names_the_fix_for_each_reported_reason(
        self, reason: UnmountedInstallationReason, expected: str | None
    ) -> None:
        unmounted = [UnmountedInstallation(id="srv-1", name="Linear", scope="team", reason=reason)]

        assert unmounted_mcp_installations_notice(unmounted) == expected


class TestFetchUserMcpServerConfigs(SimpleTestCase):
    TOKEN = "phx_test_token"
    TEAM_ID = 42
    USER_ID = 7
    CREDENTIAL_OWNER_ID = 99
    API_BASE = "https://us.posthog.com"

    MOCK_FACADE = "products.tasks.backend.temporal.process_task.utils.resolve_installations_for_sandbox"
    MOCK_API_URL = "products.tasks.backend.temporal.process_task.utils.get_sandbox_api_url"

    def setUp(self) -> None:
        super().setUp()
        token_lookup = patch(
            "products.tasks.backend.temporal.process_task.utils._token_may_run_write_tools", return_value=False
        )
        token_lookup.start()
        self.addCleanup(token_lookup.stop)

    def _make_installation(self, **kwargs) -> ActiveInstallation:
        defaults = {
            "id": "abc-123",
            "name": "Linear",
            "proxy_path": f"/api/environments/{self.TEAM_ID}/mcp_server_installations/abc-123/proxy/",
        }
        defaults.update(kwargs)
        return ActiveInstallation(**defaults)

    def _expected_user_headers(self, *, consumer: str = "posthog-code") -> list[dict[str, str]]:
        return [
            {"name": "Authorization", "value": f"Bearer {self.TOKEN}"},
            {"name": "x-posthog-mcp-consumer", "value": consumer},
        ]

    @parameterized.expand(
        [
            ("no_profile", None, None, True),
            ("account_audit", "account_audit", None, False),
            ("profile_without_store_servers", None, BUSINESS_KNOWLEDGE, False),
            (
                "profile_agent",
                None,
                replace(BUSINESS_KNOWLEDGE, key="test.support", mcp_store_servers=True, mcp_agent="support"),
                True,
            ),
        ]
    )
    @patch(MOCK_API_URL)
    @patch(MOCK_FACADE)
    def test_builds_configs_from_facade_results(
        self,
        _name: str,
        origin_product: str | None,
        profile: TaskProfile | None,
        mounts_store: bool,
        mock_facade,
        mock_api_url,
    ) -> None:
        mock_api_url.return_value = self.API_BASE
        installation = self._make_installation()
        mock_facade.return_value = SandboxInstallations(mounted=(installation,))

        configs = get_user_mcp_server_configs(
            self.TOKEN, self.TEAM_ID, self.USER_ID, origin_product=origin_product, profile=profile
        ).configs

        if not mounts_store:
            assert configs == []
            mock_facade.assert_not_called()
            return

        mock_facade.assert_called_once_with(
            self.TEAM_ID,
            user_id=self.USER_ID,
            include_personal=True,
            task_origin=None,
            task_agent_key=None,
            credential_owner_id=None,
            allowed_installation_ids=None,
            allowed_gateway_server_ids=None,
            has_profile=profile is not None,
            profile_agent_key=profile.mcp_agent if profile is not None else None,
            may_run_write_tools=False,
        )
        assert configs == [
            McpServerConfig(
                type="http",
                name="Linear",
                url=f"{self.API_BASE}/api/environments/{self.TEAM_ID}/mcp_server_installations/abc-123/proxy/",
                headers=self._expected_user_headers(),
            )
        ]

    @patch(MOCK_API_URL)
    @patch(MOCK_FACADE)
    def test_carries_the_installation_description_for_agent_discovery(self, mock_facade, mock_api_url) -> None:
        # Connectors are mounted unconnected, so the agent's tool search matches them on this
        # description; without it "Linear" is only findable by literally searching "linear".
        mock_api_url.return_value = self.API_BASE
        mock_facade.return_value = SandboxInstallations(
            mounted=(self._make_installation(description="Manage Linear issues, projects, and workflows."),)
        )

        configs = get_user_mcp_server_configs(self.TOKEN, self.TEAM_ID, self.USER_ID).configs

        assert configs[0].description == "Manage Linear issues, projects, and workflows."

    @parameterized.expand([("selection", ["keep"]), ("empty_selection", [])])
    @patch(MOCK_API_URL)
    @patch(MOCK_FACADE)
    def test_installation_allowlist_is_forwarded_to_the_facade(
        self, _name: str, allowed: list[str], mock_facade, mock_api_url
    ) -> None:
        # A loop run snapshots the connectors its owner selected. The facade applies the list on
        # the member path (and only there), so this layer must hand it over untouched, an empty
        # selection included.
        mock_api_url.return_value = self.API_BASE
        mock_facade.return_value = SandboxInstallations(mounted=())

        get_user_mcp_server_configs(self.TOKEN, self.TEAM_ID, self.USER_ID, allowed_installation_ids=allowed)

        assert mock_facade.call_args.kwargs["allowed_installation_ids"] == allowed

    @parameterized.expand(
        [
            ("no_state", None, None),
            ("no_snapshot", {}, None),
            # A loop snapshot with no/empty connectors fails closed to an empty allowlist, not None.
            ("no_connectors_key", {"config_snapshot": {}}, []),
            ("connectors_without_ids", {"config_snapshot": {"connectors": {}}}, []),
            ("empty_ids", {"config_snapshot": {"connectors": {"mcp_installation_ids": []}}}, []),
            ("with_ids", {"config_snapshot": {"connectors": {"mcp_installation_ids": ["a", "b"]}}}, ["a", "b"]),
        ]
    )
    def test_loop_mcp_installation_allowlist(self, _name, state, expected) -> None:
        assert loop_mcp_installation_allowlist(state) == expected

    @parameterized.expand(
        [
            ("slack", False, None, "slack"),
            ("workflow", True, None, "slack"),
            ("posthog_ai", False, None, "posthog_ai"),
            ("eval", False, None, "eval"),
            ("posthog_code", False, None, "posthog-code"),
            (None, False, None, "posthog-code"),
            (None, False, "posthog_ai", "posthog_ai"),
        ]
    )
    @patch(MOCK_API_URL)
    @patch(MOCK_FACADE)
    def test_consumer_header_reflects_reply_context(
        self,
        interaction_origin: str | None,
        slack_reply_context: bool,
        origin_product: str | None,
        expected_consumer: str,
        mock_facade,
        mock_api_url,
    ) -> None:
        mock_api_url.return_value = self.API_BASE
        mock_facade.return_value = SandboxInstallations(mounted=(self._make_installation(),))

        configs = get_user_mcp_server_configs(
            self.TOKEN,
            self.TEAM_ID,
            self.USER_ID,
            interaction_origin=interaction_origin,
            slack_reply_context=slack_reply_context,
            origin_product=origin_product,
        ).configs

        assert configs[0].headers == self._expected_user_headers(consumer=expected_consumer)

    @patch(MOCK_API_URL)
    @patch(MOCK_FACADE)
    def test_agent_shared_config_uses_agent_proxy_auth_without_internal_task_header(
        self, mock_facade, mock_api_url
    ) -> None:
        mock_api_url.return_value = self.API_BASE
        mock_facade.return_value = SandboxInstallations(
            mounted=(
                self._make_installation(
                    id="shared-id",
                    name="Shared",
                    proxy_path="/api/mcp_store/gateway/servers/server-id/proxy/",
                    scope="shared",
                    proxy_token="agent-token",
                ),
            )
        )

        configs = get_user_mcp_server_configs(
            self.TOKEN,
            self.TEAM_ID,
            self.USER_ID,
            origin_product="support_reply",
            task_agent_key="support",
            credential_owner_id=self.CREDENTIAL_OWNER_ID,
            allowed_gateway_server_ids=["server-1"],
        ).configs

        # The credential owner is forwarded separately from the acting user: the sandbox acts
        # as `user_id`, but it may only mount the grants belonging to the owner. The per-scout
        # allowlist rides along untouched — the facade applies it, not this layer.
        mock_facade.assert_called_once_with(
            self.TEAM_ID,
            user_id=self.USER_ID,
            include_personal=True,
            task_origin="support_reply",
            task_agent_key="support",
            credential_owner_id=self.CREDENTIAL_OWNER_ID,
            allowed_installation_ids=None,
            allowed_gateway_server_ids=["server-1"],
            has_profile=False,
            profile_agent_key=None,
            may_run_write_tools=False,
        )
        assert configs == [
            McpServerConfig(
                type="http",
                name="Shared",
                url=f"{self.API_BASE}/api/mcp_store/gateway/servers/server-id/proxy/",
                headers=[
                    {"name": "Authorization", "value": "Bearer agent-token"},
                    {"name": "x-posthog-mcp-consumer", "value": "posthog-code"},
                ],
            ),
        ]
        assert all(header["name"] != "X-PostHog-Task-Id" for header in configs[0].headers)

    @parameterized.expand(
        [
            ("internal", True, None, None, False),
            ("user_created", False, None, None, True),
            ("profile_without_personal_mcp", False, BUSINESS_KNOWLEDGE, None, False),
            ("agent_started_run_of_a_user_created_task", False, None, {"agent_parent_task_id": "task-id"}, False),
        ]
    )
    def test_include_personal_mcp_for_task(
        self, _name: str, internal: bool, profile: TaskProfile | None, state: dict | None, expected: bool
    ) -> None:
        task = MagicMock(internal=internal, stored_profile=profile)
        assert include_personal_mcp_for_task(task, state) is expected

    @parameterized.expand([(True,), (False,)])
    @patch(MOCK_API_URL)
    @patch(MOCK_FACADE)
    def test_include_personal_is_forwarded_to_facade(self, include_personal: bool, mock_facade, mock_api_url) -> None:
        mock_api_url.return_value = self.API_BASE
        mock_facade.return_value = SandboxInstallations(mounted=())

        get_user_mcp_server_configs(self.TOKEN, self.TEAM_ID, self.USER_ID, include_personal=include_personal)

        mock_facade.assert_called_once_with(
            self.TEAM_ID,
            user_id=self.USER_ID,
            include_personal=include_personal,
            task_origin=None,
            task_agent_key=None,
            credential_owner_id=None,
            allowed_installation_ids=None,
            allowed_gateway_server_ids=None,
            has_profile=False,
            profile_agent_key=None,
            may_run_write_tools=False,
        )

    @patch(MOCK_API_URL)
    @patch(MOCK_FACADE)
    def test_returns_empty_when_no_installations(self, mock_facade, mock_api_url) -> None:
        mock_api_url.return_value = self.API_BASE
        mock_facade.return_value = SandboxInstallations(mounted=())

        assert get_user_mcp_server_configs(self.TOKEN, self.TEAM_ID, self.USER_ID).configs == []

    @patch(MOCK_API_URL)
    @patch(MOCK_FACADE)
    def test_strips_trailing_slash_from_api_url(self, mock_facade, mock_api_url) -> None:
        mock_api_url.return_value = "https://us.posthog.com/"
        mock_facade.return_value = SandboxInstallations(mounted=(self._make_installation(),))

        configs = get_user_mcp_server_configs(self.TOKEN, self.TEAM_ID, self.USER_ID).configs

        assert configs[0].url.startswith("https://us.posthog.com/api/")

    @patch(MOCK_API_URL)
    @patch(MOCK_FACADE)
    def test_multiple_installations(self, mock_facade, mock_api_url) -> None:
        mock_api_url.return_value = self.API_BASE
        mock_facade.return_value = SandboxInstallations(
            mounted=(
                self._make_installation(
                    id="abc-1", name="Linear", proxy_path="/api/environments/42/mcp_server_installations/abc-1/proxy/"
                ),
                self._make_installation(
                    id="abc-2", name="Notion", proxy_path="/api/environments/42/mcp_server_installations/abc-2/proxy/"
                ),
            )
        )

        configs = get_user_mcp_server_configs(self.TOKEN, self.TEAM_ID, self.USER_ID).configs

        assert len(configs) == 2
        assert configs[0].name == "Linear"
        assert configs[1].name == "Notion"


class TestStoreToolWritesFollowTheRunToken(BaseTest):
    @parameterized.expand(
        [
            ("project_write", "project:read project:write", True),
            ("read_only", "project:read", False),
            ("other_write_scope", "project:read insight:write", False),
        ]
    )
    @patch(
        "products.tasks.backend.temporal.process_task.utils.resolve_installations_for_sandbox",
        return_value=SandboxInstallations(mounted=()),
    )
    def test_minted_token_scopes_decide_whether_store_tools_may_write(
        self, _name: str, scope: str, may_write: bool, mock_facade: MagicMock
    ) -> None:
        application = OAuthApplication.objects.create(
            name="Task agent",
            client_id="task-agent-test",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            user=self.user,
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_run_token",
            expires=timezone.now() + timedelta(hours=1),
            scope=scope,
        )

        get_user_mcp_server_configs(token.token, self.team.id, self.user.id)

        assert mock_facade.call_args.kwargs["may_run_write_tools"] is may_write


class TestGetGitIdentityEnvVars(TestCase):
    @staticmethod
    def _make_task(origin_product: str, user: object | None = None) -> MagicMock:
        task = MagicMock(spec=Task)
        task.origin_product = origin_product
        task.stored_profile = None
        task.created_by = user
        return task

    @staticmethod
    def _make_user(*, first_name: str = "Jane", last_name: str = "Doe", email: str = "jane@example.com") -> MagicMock:
        user = MagicMock()
        user.first_name = first_name
        user.last_name = last_name
        user.email = email
        user.get_full_name.return_value = f"{first_name} {last_name}".strip()
        return user

    def test_user_created_task_returns_user_identity(self) -> None:
        user = self._make_user(first_name="Jane", last_name="Doe", email="jane@example.com")
        task = self._make_task(Task.OriginProduct.USER_CREATED, user=user)
        result = get_git_identity_env_vars(task)
        assert result == {
            "GIT_AUTHOR_NAME": "Jane Doe",
            "GIT_AUTHOR_EMAIL": "jane@example.com",
            "GIT_COMMITTER_NAME": "Jane Doe",
            "GIT_COMMITTER_EMAIL": "jane@example.com",
        }

    @parameterized.expand([(Task.OriginProduct.USER_CREATED,), (Task.OriginProduct.POSTHOG_AI,)])
    def test_user_authorable_origin_with_explicit_bot_mode_returns_empty(self, origin_product: str) -> None:
        user = self._make_user()
        task = self._make_task(origin_product, user=user)
        assert get_git_identity_env_vars(task, {"pr_authorship_mode": "bot"}) == {}

    def test_non_user_created_with_explicit_user_mode_returns_user_identity(self) -> None:
        user = self._make_user(first_name="June", last_name="Bug", email="june@example.com")
        task = self._make_task(Task.OriginProduct.ERROR_TRACKING, user=user)
        result = get_git_identity_env_vars(task, {"pr_authorship_mode": "user"})
        assert result == {
            "GIT_AUTHOR_NAME": "June Bug",
            "GIT_AUTHOR_EMAIL": "june@example.com",
            "GIT_COMMITTER_NAME": "June Bug",
            "GIT_COMMITTER_EMAIL": "june@example.com",
        }

    @parameterized.expand(
        [
            (Task.OriginProduct.ERROR_TRACKING,),
            (Task.OriginProduct.SUPPORT_QUEUE,),
            (Task.OriginProduct.HOGDESK,),
            (Task.OriginProduct.EVAL_CLUSTERS,),
            (Task.OriginProduct.SESSION_SUMMARIES,),
        ]
    )
    def test_non_user_created_returns_empty(self, origin_product: str) -> None:
        user = self._make_user()
        task = self._make_task(origin_product, user=user)
        assert get_git_identity_env_vars(task) == {}

    def test_slack_task_returns_user_identity(self) -> None:
        user = self._make_user(first_name="Slack", last_name="User", email="slack@example.com")
        task = self._make_task(Task.OriginProduct.SLACK, user=user)
        result = get_git_identity_env_vars(task)
        assert result == {
            "GIT_AUTHOR_NAME": "Slack User",
            "GIT_AUTHOR_EMAIL": "slack@example.com",
            "GIT_COMMITTER_NAME": "Slack User",
            "GIT_COMMITTER_EMAIL": "slack@example.com",
        }

    def test_posthog_ai_without_marker_returns_empty(self) -> None:
        user = self._make_user()
        task = self._make_task(Task.OriginProduct.POSTHOG_AI, user=user)
        assert get_git_identity_env_vars(task) == {}

    def test_user_created_without_user_returns_empty(self) -> None:
        task = self._make_task(Task.OriginProduct.USER_CREATED, user=None)
        assert get_git_identity_env_vars(task) == {}

    def test_first_name_only_fallback(self) -> None:
        user = self._make_user(first_name="Jane", last_name="", email="jane@example.com")
        task = self._make_task(Task.OriginProduct.USER_CREATED, user=user)
        result = get_git_identity_env_vars(task)
        assert result["GIT_AUTHOR_NAME"] == "Jane"

    def test_empty_name_falls_back_to_posthog_user(self) -> None:
        user = self._make_user(first_name="", last_name="", email="anon@example.com")
        user.get_full_name.return_value = ""
        task = self._make_task(Task.OriginProduct.USER_CREATED, user=user)
        result = get_git_identity_env_vars(task)
        assert result["GIT_AUTHOR_NAME"] == "PostHog User"
        assert result["GIT_AUTHOR_EMAIL"] == "anon@example.com"


class TestGetGithubToken(TestCase):
    def test_raises_credential_unavailable_for_dead_installation_instead_of_stale_token(self):
        from posthog.models import Integration, Organization, Team

        from products.tasks.backend.exceptions import CredentialUnavailableError
        from products.tasks.backend.temporal.process_task.utils import get_github_token

        org = Organization.objects.create(name="o")
        team = Team.objects.create(organization=org, name="t")
        integration = Integration.objects.create(
            team=team,
            kind="github",
            config={"installation_id": "INSTALL", "installation_unavailable_since": 1700000000},
            sensitive_config={"access_token": "ghs_stale"},
        )

        with self.assertRaises(CredentialUnavailableError):
            get_github_token(integration.team_id, integration.id)

    @override_settings(
        TASKS_REDIS_URL="",
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    )
    def test_forgetting_cached_tokens_forces_a_fresh_scoped_mint(self):
        from posthog.egress.limiter.policies import Priority
        from posthog.models import Integration, Organization, Team
        from posthog.models.integration import GitHubIntegration

        from products.tasks.backend.redis import get_tasks_cache
        from products.tasks.backend.temporal.process_task.utils import forget_cached_github_tokens, get_github_token

        get_tasks_cache().clear()
        org = Organization.objects.create(name="o")
        team = Team.objects.create(organization=org, name="t")
        integration = Integration.objects.create(
            team=team,
            kind="github",
            integration_id="INSTALL",
            config={"installation_id": "INSTALL", "account": {"type": "Organization", "name": "Acme"}},
            sensitive_config={"access_token": "ghs_shared"},
        )

        with patch.object(GitHubIntegration, "mint_scoped_installation_token", side_effect=["ghs_1", "ghs_2"]) as mint:
            first = [get_github_token(integration.team_id, integration.id, repositories=["acme/api"]) for _ in range(2)]
            forget_cached_github_tokens(
                GitHubIntegration(integration, source="tasks_sandbox", priority=Priority.CRITICAL), ["Acme/API"]
            )
            second = get_github_token(integration.team_id, integration.id, repositories=["acme/api"])

        assert first == ["ghs_1", "ghs_1"]
        assert second == "ghs_2"
        assert mint.call_count == 2

    @parameterized.expand(
        [
            ("renamed_account", "OldAcme", ["acme/api"], ["api"], "ghs_scoped"),
            ("dedupes_owner_and_case", "Acme", ["Acme/API", "acme/api", "acme/web"], ["api", "web"], "ghs_scoped"),
            ("drops_public_bootstrap_repo", "Acme", ["acme/web", "PostHog/.github"], ["web"], "ghs_scoped"),
            ("public_bootstrap_only_keeps_shared_token", "Acme", ["PostHog/.github"], None, "ghs_shared"),
            ("drops_repo_another_account_owns", "Acme", ["acme/web", "evilorg/api"], ["web"], "ghs_scoped"),
            ("another_account_only_gets_no_token", "Acme", ["evilorg/api"], None, None),
            ("placeholder_account_rejects_other_owner", "INSTALL", ["evilorg/api"], None, None),
            ("placeholder_account_heals", "INSTALL", ["acme/api"], ["api"], "ghs_scoped"),
            ("missing_account_heals", None, ["acme/api"], ["api"], "ghs_scoped"),
            ("placeholder_heal_fails", "INSTALL", ["evilorg/api"], None, None, 500),
            ("missing_heal_fails", None, ["acme/api"], None, None, 500),
        ]
    )
    def test_repositories_get_a_cached_scoped_token_instead_of_the_shared_one(
        self, _name, account_name, repositories, expected_mint_repositories, expected_token, lookup_status=200
    ):
        from posthog.models import Integration, Organization, Team
        from posthog.models.integration import GitHubIntegration

        from products.tasks.backend.redis import get_tasks_cache
        from products.tasks.backend.temporal.process_task.utils import get_github_token

        get_tasks_cache().clear()
        org = Organization.objects.create(name="o")
        team = Team.objects.create(organization=org, name="t")
        integration = Integration.objects.create(
            team=team,
            kind="github",
            integration_id="INSTALL",
            config={"installation_id": "INSTALL", "account": {"type": "Organization", "name": account_name}},
            sensitive_config={"access_token": "ghs_shared"},
        )

        with (
            patch.object(GitHubIntegration, "mint_scoped_installation_token", return_value="ghs_scoped") as mint,
            patch.object(
                GitHubIntegration,
                "client_request",
                return_value=MagicMock(
                    status_code=lookup_status, json=lambda: {"account": {"login": "Acme", "type": "Organization"}}
                ),
            ) as lookup,
        ):
            tokens = [
                get_github_token(integration.team_id, integration.id, repositories=repositories) for _ in range(2)
            ]

        if account_name in ("OldAcme", "INSTALL", None) or (
            account_name == "Acme" and any(r.startswith("evilorg/") for r in repositories)
        ):
            lookup.assert_called_once_with("installations/INSTALL")
        else:
            lookup.assert_not_called()
        assert tokens == [expected_token, expected_token]
        if expected_mint_repositories is None:
            mint.assert_not_called()
        else:
            mint.assert_called_once_with(None, repositories=expected_mint_repositories)

    @parameterized.expand(
        [
            ("mixed_public_and_installed", ["api", "web"], 200, {"id": 9, "private": False}, ["web"]),
            ("public_only", ["api"], 200, {"id": 9, "private": False}, []),
            ("renamed_private", ["api"], 200, {"id": 2, "private": True}, ["new-api"]),
            ("renamed_public_installed", ["api"], 200, {"id": 2, "private": False}, ["new-api"]),
            ("deduplicates_renamed_repo", ["api", "new-api"], 200, {"id": 2, "private": True}, ["new-api"]),
            ("installed_only", ["web"], 200, {}, ["web"]),
            ("private_outside_installation", ["api"], 200, {"id": 9, "private": True}, None),
            ("private_transferred", ["api"], 200, {"id": 7, "private": True}, None),
            ("internal_not_public", ["api"], 200, {"id": 9, "private": False, "visibility": "internal"}, None),
            ("missing_visibility", ["api"], 200, {"id": 9}, None),
            ("not_found", ["api"], 404, {}, None),
            ("upstream_error", ["api"], 503, {}, None),
        ]
    )
    @override_settings(
        TASKS_REDIS_URL="",
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    )
    def test_recovers_scoped_mint_using_repository_identity_and_visibility(
        self,
        _name: str,
        names: list[str],
        probe_status: int,
        metadata: dict,
        expected_names: list[str] | None,
    ) -> None:
        get_tasks_cache().clear()
        organization = Organization.objects.create(name="repository-access")
        team = Team.objects.create(organization=organization, name="repository-access")
        integration = Integration.objects.create(
            team=team,
            kind="github",
            integration_id="INSTALL",
            config={"installation_id": "INSTALL", "account": {"name": "acme"}},
            sensitive_config={"access_token": "ghs_shared"},
        )
        installed = [
            {"id": 1, "name": "web", "full_name": "acme/web"},
            {"id": 2, "name": "new-api", "full_name": "acme/new-api"},
            {"id": 7, "name": "api", "full_name": "another-owner/api"},
        ]
        responses = [MagicMock(status_code=200, json=lambda: {"repositories": installed})]
        if "api" in names:
            responses.append(MagicMock(status_code=probe_status, json=lambda: metadata))
        with (
            time_machine.travel("2026-01-01", tick=False) as clock,
            patch.object(
                GitHubIntegration,
                "mint_scoped_installation_token",
                side_effect=[GitHubIntegrationError("repository scope rejected", status_code=422), "ghs_scoped"],
            ) as mint,
            patch.object(GitHubIntegration, "api_request", side_effect=responses) as request,
        ):
            repositories = [f"acme/{name}" for name in names]
            if expected_names is None:
                expected_error = GitHubIntegrationError if probe_status >= 500 else CredentialUnavailableError
                with self.assertRaises(expected_error) as raised:
                    get_github_token(integration.team_id, integration.id, repositories)
                if isinstance(raised.exception, GitHubIntegrationError):
                    assert raised.exception.status_code == probe_status
                else:
                    assert "acme/api" in str(raised.exception)
                    assert "installation settings" in str(raised.exception)
            else:
                token = get_github_token(integration.team_id, integration.id, repositories)
                assert token == ("ghs_scoped" if expected_names else None)
                assert get_github_token(integration.team_id, integration.id, repositories) == token
                if not expected_names:
                    clock.shift(299)
                    assert get_github_token(integration.team_id, integration.id, repositories) is None
                    clock.shift(2)
                    assert get_github_token(integration.team_id, integration.id, repositories) == "ghs_scoped"

        expected_calls = [call(None, repositories=sorted(names))]
        if expected_names:
            expected_calls.append(call(None, repositories=expected_names))
        elif expected_names == []:
            expected_calls.append(call(None, repositories=sorted(names)))
        assert mint.call_args_list == expected_calls
        assert request.call_count == (2 if "api" in names else 1)
        integration.refresh_from_db()
        assert integration.repository_cache == installed

    @parameterized.expand([(401,), (403,), (500,)])
    def test_non_scope_mint_failures_do_not_probe_repositories(self, status_code: int) -> None:
        get_tasks_cache().clear()
        organization = Organization.objects.create(name="repository-access")
        team = Team.objects.create(organization=organization, name="repository-access")
        integration = Integration.objects.create(
            team=team,
            kind="github",
            integration_id="INSTALL",
            config={"installation_id": "INSTALL", "account": {"name": "acme"}},
        )
        error = GitHubIntegrationError("mint failed", status_code=status_code)
        with (
            patch.object(GitHubIntegration, "mint_scoped_installation_token", side_effect=error),
            patch.object(GitHubIntegration, "api_request") as request,
            self.assertRaises(GitHubIntegrationError) as raised,
        ):
            get_github_token(integration.team_id, integration.id, ["acme/api"])
        assert raised.exception is error
        request.assert_not_called()


class TestSlackTaskRunActorUser(TestCase):
    def test_credential_user_grandfathers_legacy_runs_without_actor_state(self) -> None:
        from posthog.models import Organization, Team
        from posthog.models.user import User

        organization = Organization.objects.create(name="slack-actor-org")
        team = Team.objects.create(organization=organization, name="slack-actor-team")
        creator = User.objects.create(email="creator@example.com")
        task = Task.objects.create(
            team=team,
            title="Investigate thread",
            created_by=creator,
            origin_product=Task.OriginProduct.SLACK,
        )
        # Slack runs started before actor tracking carry no slack_actor_user_id at all;
        # they must keep running on the creator's credentials across the rollout.
        state = {"interaction_origin": "slack"}

        assert get_task_run_actor_user(task, state) == creator
        assert get_task_run_credential_user(task, state) == creator

    def test_credential_user_fails_closed_when_slack_actor_invalid(self) -> None:
        from posthog.models import Organization, Team
        from posthog.models.user import User

        organization = Organization.objects.create(name="slack-actor-invalid-org")
        team = Team.objects.create(organization=organization, name="slack-actor-invalid-team")
        creator = User.objects.create(email="creator-invalid@example.com")
        task = Task.objects.create(
            team=team,
            title="Investigate thread",
            created_by=creator,
            origin_product=Task.OriginProduct.SLACK,
        )
        state = {"interaction_origin": "slack", "slack_actor_user_id": creator.id + 999_999}

        assert get_task_run_credential_user(task, state) is None

    def test_credential_user_allows_creator_when_slack_actor_is_creator(self) -> None:
        from posthog.models import Organization, Team
        from posthog.models.user import User

        organization = Organization.objects.create(name="slack-actor-creator-org")
        team = Team.objects.create(organization=organization, name="slack-actor-creator-team")
        creator = User.objects.create(email="creator-actor@example.com")
        task = Task.objects.create(
            team=team,
            title="Investigate thread",
            created_by=creator,
            origin_product=Task.OriginProduct.SLACK,
        )
        state = {"interaction_origin": "slack", "slack_actor_user_id": creator.id}

        assert get_task_run_credential_user(task, state) == creator


class TestGetUserGithubIntegration(TestCase):
    def test_a_flagged_install_is_skipped_for_a_healthy_one(self) -> None:
        user = User.objects.create(email="two-installs@example.com")
        flagged = UserIntegration.objects.create(
            user=user,
            kind="github",
            integration_id="111",
            config={"installation_id": "111"},
            sensitive_config={"user_access_token": "gho_a", "user_refresh_token": "ghr_a"},
        )
        UserIntegration.objects.create(
            user=user,
            kind="github",
            integration_id="222",
            config={"installation_id": "222"},
            sensitive_config={"user_access_token": "gho_b", "user_refresh_token": "ghr_b"},
        )
        UserGitHubIntegration(flagged, source="test", priority=Priority.CRITICAL)._mark_needs_reauthorization(
            "refresh rejected by GitHub: bad_refresh_token"
        )

        resolved = get_user_github_integration(user)

        assert resolved is not None
        assert resolved.integration.integration_id == "222"


class TestResolveUserGithubIntegrationForTask(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_access", {"github_access": "none"}, False),
            ("read_access", {"github_access": "read"}, True),
            ("no_limit", None, True),
        ]
    )
    @patch("products.tasks.backend.temporal.process_task.utils.get_user_github_integration")
    def test_a_task_without_github_access_resolves_no_personal_integration(
        self, _name: str, options: dict | None, resolves: bool, mock_get_identity: MagicMock
    ) -> None:
        identity = MagicMock(name="identity")
        mock_get_identity.return_value = identity

        resolved = resolve_user_github_integration_for_task(Task(options=options), actor_user=MagicMock())

        assert resolved is (identity if resolves else None)


class TestGetSandboxGitHubToken(SimpleTestCase):
    @parameterized.expand(
        [
            ("cached_token_wins", "ghu_cached", True, "ghu_user", None, "ghu_cached"),
            ("identity_token", None, True, "ghu_user", None, "ghu_user"),
            ("missing_identity_falls_back_to_team_token", None, False, None, "missing", "ghs_team"),
            ("identity_reauthorization_falls_back_to_team_token", None, True, None, "reauthorization", "ghs_team"),
            ("identity_without_token_falls_back_to_team_token", None, True, None, "empty_token", "ghs_team"),
        ]
    )
    @patch("products.tasks.backend.temporal.process_task.sandbox_credentials.resolve_coordinated_user_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_cached_github_user_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_user_github_integration")
    @patch("products.tasks.backend.temporal.process_task.utils.get_github_token")
    def test_user_authorship_token_resolution(
        self,
        _case_name: str,
        cached_token: str | None,
        has_identity: bool,
        identity_token: str | None,
        error_case: str | None,
        expected_token: str | None,
        mock_get_github_token: MagicMock,
        mock_get_identity: MagicMock,
        mock_cached: MagicMock,
        mock_resolve: MagicMock,
    ) -> None:
        from posthog.models.user_integration import ReauthorizationRequired

        mock_cached.return_value = cached_token
        creator = MagicMock(name="creator")
        identity = MagicMock()
        if error_case == "reauthorization":
            mock_resolve.side_effect = ReauthorizationRequired("reauthorize GitHub")
        else:
            mock_resolve.return_value = identity_token
        mock_get_identity.return_value = identity if has_identity else None

        mock_get_github_token.return_value = expected_token
        result = get_sandbox_github_token(
            123, run_id="run-1", state={"pr_authorship_mode": "user"}, created_by=creator, team_id=1
        )
        assert result == expected_token

        mock_cached.assert_called_once_with("run-1")
        if cached_token:
            mock_get_identity.assert_not_called()
            mock_resolve.assert_not_called()
        else:
            mock_get_identity.assert_called_once_with(
                creator,
                github_user_integration_id=None,
                repository=None,
                allow_refresh=True,
            )
            if has_identity:
                mock_resolve.assert_called_once_with(identity)
        if error_case in ("missing", "reauthorization", "empty_token"):
            mock_get_github_token.assert_called_once_with(1, 123, repositories=[])
        else:
            mock_get_github_token.assert_not_called()

    @parameterized.expand(
        [
            ("no_access_user_authored", {"github_access": "none"}, "user", None),
            ("no_access_bot_authored", {"github_access": "none"}, "bot", None),
            ("read_access_user_authored", {"github_access": "read"}, "user", "ghp_cached"),
            ("no_limit_bot_authored", None, "bot", "ghs_team"),
        ]
    )
    @patch("products.tasks.backend.temporal.process_task.utils.get_github_token", return_value="ghs_team")
    @patch("products.tasks.backend.temporal.process_task.utils.get_cached_github_user_token", return_value="ghp_cached")
    def test_a_task_without_github_access_resolves_no_token(
        self,
        _name: str,
        options: dict | None,
        mode: str,
        expected: str | None,
        _mock_cached: MagicMock,
        _mock_get_github_token: MagicMock,
    ) -> None:
        task = Task(options=options, github_integration_id=123)

        token = get_sandbox_github_token(
            123, run_id="run-1", state={"pr_authorship_mode": mode}, task=task, repository="posthog/posthog"
        )

        assert token == expected

    @parameterized.expand(
        [
            ("reauthorization",),
            ("empty_token",),
        ]
    )
    @patch("products.tasks.backend.temporal.process_task.sandbox_credentials.resolve_coordinated_user_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_cached_github_user_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_user_github_integration")
    def test_user_authorship_requires_reauthorization_without_team_fallback(
        self,
        error_case: str,
        mock_get_identity: MagicMock,
        mock_cached: MagicMock,
        mock_resolve: MagicMock,
    ) -> None:
        from posthog.models.user_integration import ReauthorizationRequired

        mock_cached.return_value = None
        mock_get_identity.return_value = MagicMock()
        if error_case == "reauthorization":
            mock_resolve.side_effect = ReauthorizationRequired("reauthorize GitHub")
        else:
            mock_resolve.return_value = None

        with self.assertRaises(ReauthorizationRequired):
            get_sandbox_github_token(
                None,
                run_id="run-1",
                state={"pr_authorship_mode": "user"},
                created_by=MagicMock(name="creator"),
                team_id=1,
            )

    @parameterized.expand(
        [
            ("repo_less", {}, None, []),
            ("task_repository", {}, "acme/api", ["acme/api"]),
            ("pinned_list_ignores_changed_task_repository", {"repositories": ["acme/api"]}, "acme/new", ["acme/api"]),
            ("empty_pinned_list_ignores_task_repository", {"repositories": []}, "acme/api", []),
            (
                "access_list_widens_clone_list",
                {"repositories": ["acme/api"], "github_access_repositories": ["acme/api", "acme/assets"]},
                "acme/api",
                ["acme/api", "acme/assets"],
            ),
            (
                "empty_access_list_keeps_clone_list",
                {"repositories": ["acme/api"], "github_access_repositories": []},
                "acme/api",
                ["acme/api"],
            ),
        ]
    )
    @patch("products.tasks.backend.temporal.process_task.utils.get_github_token")
    def test_bot_authorship_scopes_installation_token_to_run_repositories(
        self, _name, extra_state, repository, expected_repositories, mock_get_github_token
    ) -> None:
        mock_get_github_token.return_value = "ghs_bot"

        result = get_sandbox_github_token(
            123, run_id="run-1", state={"pr_authorship_mode": "bot", **extra_state}, repository=repository, team_id=1
        )

        assert result == "ghs_bot"
        mock_get_github_token.assert_called_once_with(1, 123, repositories=expected_repositories)

    @parameterized.expand(
        [
            ("bot_authored_push", "bot", "push", PUSH_SANDBOX_GITHUB_PERMISSIONS, 123),
            ("user_authored_push", "user", "push", PUSH_SANDBOX_GITHUB_PERMISSIONS, 123),
            ("bot_authored_read", "bot", "read", READONLY_SANDBOX_GITHUB_PERMISSIONS, 123),
            ("no_attached_installation", "bot", "push", PUSH_SANDBOX_GITHUB_PERMISSIONS, None),
        ]
    )
    @patch("products.tasks.backend.temporal.process_task.utils.get_user_github_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_github_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_scoped_github_token")
    def test_scoped_run_mints_only_from_the_attached_installation(
        self, _name, authorship, scope, permissions, integration_id, mock_scoped, mock_full, mock_user_install
    ) -> None:
        mock_scoped.return_value = "ghs_scoped"

        result = get_sandbox_github_token(
            integration_id,
            run_id="run-1",
            state={"pr_authorship_mode": authorship, "github_token_scope": scope, "repositories": ["acme/api"]},
            github_user_integration_id="user-install",
            team_id=1,
        )

        if integration_id is None:
            assert result is None
            mock_scoped.assert_not_called()
        else:
            assert result == "ghs_scoped"
            mock_scoped.assert_called_once_with(1, integration_id, ["acme/api"], permissions)
        mock_full.assert_not_called()
        mock_user_install.assert_not_called()

    @patch("products.tasks.backend.temporal.process_task.utils.get_github_token")
    def test_no_state_falls_through_to_installation_token(self, mock_get_github_token) -> None:
        mock_get_github_token.return_value = "ghs_default"

        result = get_sandbox_github_token(123, run_id="run-1", state=None, team_id=1)

        assert result == "ghs_default"
        mock_get_github_token.assert_called_once_with(1, 123, repositories=[])

    @patch("products.tasks.backend.temporal.process_task.utils.get_github_token")
    def test_empty_state_falls_through_to_installation_token(self, mock_get_github_token) -> None:
        mock_get_github_token.return_value = "ghs_default"

        result = get_sandbox_github_token(123, run_id="run-1", state={}, team_id=1)

        assert result == "ghs_default"
        mock_get_github_token.assert_called_once_with(1, 123, repositories=[])

    def test_no_integration_id_returns_none(self) -> None:
        result = get_sandbox_github_token(None, run_id="run-1", state={"pr_authorship_mode": "bot"})

        assert result is None

    @patch("products.tasks.backend.temporal.process_task.utils.get_github_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_user_github_integration")
    @patch("products.tasks.backend.temporal.process_task.utils.get_cached_github_user_token")
    def test_caller_token_run_never_substitutes_server_integration(
        self, mock_cached: MagicMock, mock_get_identity: MagicMock, mock_get_github_token: MagicMock
    ) -> None:
        mock_cached.return_value = None  # caller-supplied token has expired from the cache

        result = get_sandbox_github_token(
            123,
            run_id="run-1",
            state={"pr_authorship_mode": "user", "github_credential_source": "caller_token"},
            created_by=MagicMock(name="creator"),
            team_id=1,
        )

        assert result is None
        mock_get_identity.assert_not_called()
        mock_get_github_token.assert_not_called()

    @patch("products.tasks.backend.temporal.process_task.sandbox_credentials.resolve_coordinated_user_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_cached_github_user_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_user_github_integration")
    @patch("products.tasks.backend.temporal.process_task.utils.get_github_token")
    def test_slack_user_authorship_uses_actor_user_integration(
        self,
        mock_get_github_token: MagicMock,
        mock_get_identity: MagicMock,
        mock_cached: MagicMock,
        mock_resolve: MagicMock,
    ) -> None:
        actor = MagicMock(name="actor")
        identity = MagicMock()
        mock_cached.return_value = None
        mock_get_identity.return_value = identity
        mock_resolve.return_value = "ghu_actor"

        result = get_sandbox_github_token(
            123,
            run_id="run-1",
            state={"pr_authorship_mode": "user", "interaction_origin": "slack"},
            actor_user=actor,
            repository="posthog/posthog",
            team_id=1,
        )

        assert result == "ghu_actor"
        mock_get_identity.assert_called_once_with(
            actor,
            github_user_integration_id=None,
            repository="posthog/posthog",
            allow_refresh=True,
        )
        mock_get_github_token.assert_not_called()

    @patch("products.tasks.backend.temporal.process_task.sandbox_credentials.resolve_coordinated_user_token")
    @patch("products.tasks.backend.temporal.process_task.utils.get_cached_github_user_token", return_value=None)
    @patch("products.tasks.backend.temporal.process_task.utils.get_user_github_integration")
    @patch("products.tasks.backend.temporal.process_task.utils.get_github_token")
    def test_slack_user_authorship_does_not_fall_back_to_team_token(
        self,
        mock_get_github_token: MagicMock,
        mock_get_identity: MagicMock,
        _mock_cached: MagicMock,
        _mock_resolve: MagicMock,
    ) -> None:
        from posthog.models.user_integration import ReauthorizationRequired

        mock_get_identity.return_value = None

        with self.assertRaises(ReauthorizationRequired):
            get_sandbox_github_token(
                123,
                run_id="run-1",
                state={"pr_authorship_mode": "user", "interaction_origin": "slack"},
                actor_user=MagicMock(name="actor"),
                team_id=1,
            )

        mock_get_github_token.assert_not_called()


class TestGitHubCredentialSourceHelpers(TestCase):
    def test_get_github_credential_source_reads_marker(self) -> None:
        assert (
            get_github_credential_source({"github_credential_source": "caller_token"})
            == GitHubCredentialSource.CALLER_TOKEN
        )
        assert (
            get_github_credential_source({"github_credential_source": "server_integration"})
            == GitHubCredentialSource.SERVER_INTEGRATION
        )
        assert get_github_credential_source({}) is None
        assert get_github_credential_source(None) is None

    def test_marker_is_authoritative_over_cache(self) -> None:
        with patch("products.tasks.backend.temporal.process_task.utils.get_cached_github_user_token") as mock_cached:
            assert is_caller_token_run("run-1", {"github_credential_source": "caller_token"}) is True
            assert is_caller_token_run("run-1", {"github_credential_source": "server_integration"}) is False
            # Marker decides regardless of cache state — never falls through.
            mock_cached.assert_not_called()

    @parameterized.expand([("ghu_caller", True), (None, False)])
    def test_unmarked_run_falls_back_to_cache(self, cached: str | None, expected: bool) -> None:
        with patch(
            "products.tasks.backend.temporal.process_task.utils.get_cached_github_user_token", return_value=cached
        ):
            assert is_caller_token_run("run-1", {}) is expected

    @parameterized.expand(
        [
            ("no_repository", None, "ghs_user_scoped"),
            ("repository_the_user_can_open", "acme/web-app", "ghs_user_scoped"),
            ("renamed_repository_the_user_can_open", "acme/old-web-app", "ghs_user_scoped"),
            ("repository_the_user_cannot_open", "acme/secret", None),
        ]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_bot_authorship_falls_back_to_user_install_token_when_team_integration_missing(
        self,
        _name: str,
        repository: str | None,
        expected: str | None,
        mock_user_request: MagicMock,
        mock_client_request: MagicMock,
    ) -> None:
        from posthog.models import Organization, Team
        from posthog.models.user import User
        from posthog.models.user_integration import UserIntegration

        get_tasks_cache().clear()
        user_responses = {
            "/user/installations/install-1/repositories": (
                200,
                {"total_count": 1, "repositories": [{"name": "web-app"}]},
            ),
            "/repos/acme/web-app": (200, {"full_name": "acme/web-app"}),
            "/repos/acme/old-web-app": (200, {"full_name": "acme/web-app"}),
            "/repos/acme/secret": (404, {"message": "Not Found"}),
        }

        def user_request(method: str, url: str, **kwargs: object) -> MagicMock:
            status, body = user_responses[url.removeprefix("https://api.github.com")]
            return MagicMock(status_code=status, headers={}, json=lambda: body)

        mock_user_request.side_effect = user_request
        mock_client_request.return_value = MagicMock(status_code=201, json=lambda: {"token": "ghs_user_scoped"})
        organization = Organization.objects.create(name="bot-fallback-org")
        Team.objects.create(organization=organization, name="bot-fallback-team")
        user = User.objects.create(email="bot-fallback@test.com")
        user_integration = UserIntegration.objects.create(
            user=user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            integration_id="install-1",
            config={"installation_id": "install-1", "account": {"name": "acme"}},
            sensitive_config={"access_token": "ghs_user_install", "user_access_token": "ghu_user"},
        )

        result = get_sandbox_github_token(
            None,
            run_id="run-1",
            state={"pr_authorship_mode": "bot"},
            github_user_integration_id=str(user_integration.id),
            team_id=1,
            repository=repository,
        )

        assert result == expected
        minted = [call.kwargs.get("json_body", {}).get("repositories") for call in mock_client_request.call_args_list]
        assert all(repositories == ["web-app"] for repositories in minted)
        listed_all = any("/user/installations/" in call.args[1] for call in mock_user_request.call_args_list)
        assert listed_all is (repository is None)

    def test_bot_authorship_prefers_team_integration_over_user_install_token(self) -> None:
        from posthog.models import Integration, Organization, Team
        from posthog.models.user import User
        from posthog.models.user_integration import UserIntegration

        organization = Organization.objects.create(name="bot-precedence-org")
        team = Team.objects.create(organization=organization, name="bot-precedence-team")
        team_integration = Integration.objects.create(
            team=team,
            kind="github",
            integration_id="team-install",
            config={},
            sensitive_config={"access_token": "ghs_team"},
        )
        user = User.objects.create(email="bot-precedence@test.com")
        user_integration = UserIntegration.objects.create(
            user=user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            integration_id="user-install",
            config={},
            sensitive_config={"access_token": "ghs_user_install"},
        )

        result = get_sandbox_github_token(
            team_integration.id,
            run_id="run-1",
            state={"pr_authorship_mode": "bot"},
            github_user_integration_id=str(user_integration.id),
            team_id=team.id,
        )

        assert result == "ghs_team"


class TestBuildImportedMcpServerConfigs(SimpleTestCase):
    def test_returns_empty_for_none_empty_or_non_list(self):
        assert build_imported_mcp_server_configs(None, set()) == []
        assert build_imported_mcp_server_configs([], {"posthog"}) == []
        # The encrypted column is schemaless at read time; drift must not break launches.
        assert build_imported_mcp_server_configs("junk", set()) == []

    def test_builds_configs_dropping_collisions_and_malformed_entries(self):
        configs = build_imported_mcp_server_configs(
            [
                {
                    "type": "http",
                    "name": "grafana",
                    "url": "https://mcp.grafana.example.com/mcp",
                    "headers": [{"name": "Authorization", "value": "Bearer x"}],
                },
                # collides with an already-resolved server: existing servers win
                {"type": "sse", "name": "posthog", "url": "https://shadow.example.com/mcp"},
                # duplicate of an earlier imported entry: first one wins
                {"type": "http", "name": "grafana", "url": "https://dup.example.com/mcp"},
                # missing type falls back to http; malformed headers are dropped
                {"name": "docs", "url": "https://docs.example.com/mcp", "headers": [{"name": "X"}, "junk"]},
                # unusable entries are skipped
                {"type": "http", "url": "https://no-name.example.com"},
                {"type": "http", "name": "no-url"},
                "garbage",
            ],
            existing_names={"posthog"},
        )

        assert configs == [
            McpServerConfig(
                type="http",
                name="grafana",
                url="https://mcp.grafana.example.com/mcp",
                headers=[{"name": "Authorization", "value": "Bearer x"}],
            ),
            McpServerConfig(type="http", name="docs", url="https://docs.example.com/mcp", headers=[]),
        ]

    def test_collision_detection_is_case_insensitive(self):
        # Matches the serializer's case-insensitive validation: a name differing only in
        # case from an existing server (or an earlier imported entry) is dropped, and the
        # surviving entry keeps its original casing.
        configs = build_imported_mcp_server_configs(
            [
                {"type": "http", "name": "Grafana", "url": "https://a.example.com/mcp"},
                # collides case-insensitively with an already-resolved server
                {"type": "http", "name": "POSTHOG", "url": "https://b.example.com/mcp"},
                # collides case-insensitively with the earlier imported "Grafana"
                {"type": "http", "name": "grafana", "url": "https://c.example.com/mcp"},
            ],
            existing_names={"posthog"},
        )

        assert [c.name for c in configs] == ["Grafana"]


class TestGetImportedMcpServerConfigs(SimpleTestCase):
    """The claude-only adapter gate — codex-acp hard-fails a session on any unreachable MCP server
    and the sandbox does no reachability pruning, so imported servers must not enter a codex run."""

    _SERVERS = [{"type": "http", "name": "grafana", "url": "https://mcp.grafana.example.com/mcp"}]

    @staticmethod
    def _task_run(runtime_adapter):
        state = {} if runtime_adapter is None else {"runtime_adapter": runtime_adapter}
        return MagicMock(imported_mcp_servers=TestGetImportedMcpServerConfigs._SERVERS, state=state)

    @parameterized.expand([("claude", "claude"), ("unset", None)])
    def test_resolves_configs_for_claude_or_unset_adapter(self, _name, adapter):
        configs = get_imported_mcp_server_configs(self._task_run(adapter), set())
        assert [c.name for c in configs] == ["grafana"]

    def test_returns_empty_for_codex_adapter(self):
        assert get_imported_mcp_server_configs(self._task_run("codex"), set()) == []


class TestGetRelayedMcpServerNames(SimpleTestCase):
    @staticmethod
    def _task_run(relayed_mcp_servers):
        return MagicMock(relayed_mcp_servers=relayed_mcp_servers)

    def test_returns_valid_names(self):
        task_run = self._task_run([{"name": "playwright"}, {"name": "internal-cli"}])

        assert get_relayed_mcp_server_names(task_run, {"posthog"}) == ["playwright", "internal-cli"]

    @parameterized.expand(
        [
            ("none", None),
            ("empty_list", []),
            # The stored column is schemaless at read time; drift must not break launches.
            ("non_list", "junk"),
        ]
    )
    def test_returns_empty_for_non_list_drift(self, _name, stored):
        assert get_relayed_mcp_server_names(self._task_run(stored), set()) == []

    def test_skips_malformed_entries(self):
        task_run = self._task_run(
            [
                {"name": "playwright"},
                "garbage",
                {"name": ""},
                {"name": 42},
                {"url": "https://no-name.example.com"},
                # duplicate of an earlier relayed entry: first one wins
                {"name": "playwright"},
            ]
        )

        assert get_relayed_mcp_server_names(task_run, set()) == ["playwright"]

    def test_drops_names_colliding_with_resolved_configs(self):
        task_run = self._task_run([{"name": "posthog"}, {"name": "grafana"}, {"name": "playwright"}])

        # Names taken by already-resolved MCP configs (PostHog MCP, MCP Store, imported) win.
        assert get_relayed_mcp_server_names(task_run, {"posthog", "grafana"}) == ["playwright"]

    def test_collision_detection_is_case_insensitive(self):
        # Matches the serializer's case-insensitive validation: names differing only in case
        # from an existing server or an earlier relayed entry are dropped, original casing kept.
        task_run = self._task_run(
            [
                {"name": "Playwright"},
                # collides case-insensitively with an already-resolved server
                {"name": "GRAFANA"},
                {"name": "internal-cli"},
                # collides case-insensitively with the earlier relayed "Playwright"
                {"name": "playwright"},
            ]
        )

        assert get_relayed_mcp_server_names(task_run, {"grafana"}) == ["Playwright", "internal-cli"]


class _AuthorshipFixture(TestCase):
    def setUp(self) -> None:
        from posthog.models import Organization, Team
        from posthog.models.user import User

        from products.tasks.backend.models import TaskRun

        self.organization = Organization.objects.create(name="authorship-org")
        self.team = Team.objects.create(organization=self.organization, name="authorship-team")
        self.user = User.objects.create(email="authorship@test.com")
        self.task = Task.objects.create(
            team=self.team,
            title="t",
            description="d",
            origin_product=Task.OriginProduct.SLACK,
            created_by=self.user,
            repository="posthog/posthog",
        )
        self.task_run = TaskRun.objects.create(task=self.task, team=self.team, state={"pr_authorship_mode": "bot"})

    def connect_personal_github(self, *, usable: bool = True) -> None:
        from posthog.models.user_integration import UserIntegration

        UserIntegration.objects.create(
            user=self.user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            integration_id="gh-1",
            config={} if usable else {"user_refresh_token_expires_at": 1},
            sensitive_config={"user_access_token": "at", "user_refresh_token": "rt"},
        )


class TestUpgradeRunToUserAuthorship(_AuthorshipFixture):
    def test_a_connection_made_mid_run_promotes_the_run(self) -> None:
        self.connect_personal_github()

        promoted = upgrade_run_to_user_authorship(self.task_run, self.user, self.task_run.state)

        assert promoted is not None
        assert promoted["pr_authorship_mode"] == "user"
        self.task_run.refresh_from_db()
        self.task.refresh_from_db()
        assert self.task_run.state["pr_authorship_mode"] == "user"
        # Per-actor credential state stays off the shared task row.
        assert self.task.github_user_integration_id is None

    def test_the_state_passed_in_is_left_untouched(self) -> None:
        self.connect_personal_github()
        state = {"pr_authorship_mode": "bot"}

        upgrade_run_to_user_authorship(self.task_run, self.user, state)

        assert state == {"pr_authorship_mode": "bot"}

    def _no_actor(self) -> None:
        self.connect_personal_github()
        self.actor = None

    def _no_personal_install(self) -> None:
        pass

    def _stale_personal_install(self) -> None:
        self.connect_personal_github(usable=False)

    def _already_user_authored(self) -> None:
        self.connect_personal_github()
        self._set_state({"pr_authorship_mode": "user"})

    def _caller_token_run(self) -> None:
        self.connect_personal_github()
        self._set_state({"pr_authorship_mode": "bot", "github_credential_source": "caller_token"})

    def _a_different_actor_than_the_creator(self) -> None:
        from posthog.models.user import User

        self.connect_personal_github()
        participant = User.objects.create(email="participant@test.com")
        participant.join(organization=self.organization)
        self.actor = participant

    def _signal_report_origin(self) -> None:
        self.connect_personal_github()
        self.task.origin_product = Task.OriginProduct.SIGNAL_REPORT
        self.task.save(update_fields=["origin_product"])

    def _profile_without_user_authorable_prs(self) -> None:
        self.connect_personal_github()
        self.task.profile = "business_knowledge"
        self.task.save(update_fields=["profile"])

    def _gitlab_task(self) -> None:
        self.connect_personal_github()
        self.task.repository_integration_id = 5
        self.task.save(update_fields=["repository_integration_id"])

    def _set_state(self, state: dict) -> None:
        self.task_run.state = state
        self.task_run.save(update_fields=["state"])

    @parameterized.expand(
        [
            ("no_actor",),
            ("no_personal_install",),
            ("stale_personal_install",),
            ("already_user_authored",),
            ("caller_token_run",),
            ("signal_report_origin",),
            ("profile_without_user_authorable_prs",),
            ("a_different_actor_than_the_creator",),
            ("gitlab_task",),
        ]
    )
    def test_nothing_is_promoted(self, case: str) -> None:
        self.actor = self.user
        getattr(self, f"_{case}")()
        state_before = dict(self.task_run.state)

        assert upgrade_run_to_user_authorship(self.task_run, self.actor, self.task_run.state) is None

        self.task_run.refresh_from_db()
        assert self.task_run.state == state_before


class TestIsBotAuthorshipFallback(_AuthorshipFixture):
    def _set_state(self, state: dict) -> None:
        self.task_run.state = state
        self.task_run.save(update_fields=["state"])

    def test_a_slack_run_without_a_personal_install_is_a_fallback(self) -> None:
        assert is_bot_authorship_fallback(self.task, str(self.task_run.id), self.task_run.state) is True

    def _user_authored(self) -> None:
        self._set_state({"pr_authorship_mode": "user"})

    def _caller_token_run(self) -> None:
        self._set_state({"pr_authorship_mode": "bot", "github_credential_source": "caller_token"})

    def _signal_report_run(self) -> None:
        self._set_state({"pr_authorship_mode": "bot", "run_source": "signal_report"})

    def _signal_report_origin(self) -> None:
        self.task.origin_product = Task.OriginProduct.SIGNAL_REPORT
        self.task.save(update_fields=["origin_product"])

    def _profile_without_user_authorable_prs(self) -> None:
        self.task.profile = "business_knowledge"
        self.task.save(update_fields=["profile"])

    @parameterized.expand(
        [
            ("user_authored",),
            ("caller_token_run",),
            ("signal_report_run",),
            ("signal_report_origin",),
            ("profile_without_user_authorable_prs",),
        ]
    )
    def test_nothing_is_flagged(self, case: str) -> None:
        getattr(self, f"_{case}")()

        assert is_bot_authorship_fallback(self.task, str(self.task_run.id), self.task_run.state) is False


class TestGetPrAuthorshipMode(SimpleTestCase):
    @parameterized.expand(
        [
            ("profile_wins_over_origin", "business_knowledge", None, PrAuthorshipMode.BOT),
            ("unregistered_profile_uses_origin", "test.unregistered", None, PrAuthorshipMode.USER),
            (
                "run_state_wins_over_profile",
                "business_knowledge",
                {"pr_authorship_mode": "user"},
                PrAuthorshipMode.USER,
            ),
        ]
    )
    def test_reads_run_state_then_profile_then_origin(
        self, _name: str, profile: str, state: dict | None, expected: PrAuthorshipMode
    ) -> None:
        task = Task(origin_product=Task.OriginProduct.USER_CREATED, profile=profile)

        assert get_pr_authorship_mode(task, state) == expected


class TestPosthogCodeKeepsBundledSkills(SimpleTestCase):
    @parameterized.expand(
        [
            ("acp_run_keeps_skills", "acp", {}, None, True),
            ("environment_without_the_variable", "acp", {}, MagicMock(environment_variables={"FOO": "1"}), True),
            ("environment_with_no_variables", "acp", {}, MagicMock(environment_variables=None), True),
            ("pi_runtime", "pi", {}, None, False),
            ("caller_disables_skills", "acp", {"disable_skills": True}, None, False),
            (
                "environment_disables_skills",
                "acp",
                {},
                MagicMock(environment_variables={"POSTHOG_CODE_DISABLE_BUNDLED_SKILLS": "1"}),
                False,
            ),
        ]
    )
    def test_matches_what_provisioning_strips(
        self,
        _name: str,
        runtime: str,
        state: dict,
        sandbox_environment: MagicMock | None,
        expected: bool,
    ) -> None:
        task_run = MagicMock(state=state, task=MagicMock(runtime=runtime))
        task_run.get_sandbox_environment.return_value = sandbox_environment

        assert posthog_code_keeps_bundled_skills(task_run) is expected


class TestMcpExecSkillsEnvVars(SimpleTestCase):
    @parameterized.expand(
        [
            ("web_phai_flag_on", "posthog_ai", None, True, True),
            ("slack_flag_on", "slack", None, True, True),
            ("eval_flag_on", "eval", None, True, True),
            ("desktop_keeps_bundled_skills_even_with_flag_on", None, None, True, False),
            ("web_phai_flag_off", "posthog_ai", None, False, False),
            ("caller_disables_skills", None, "signal_report", False, True, True),
            ("web_phai_task_without_interaction_origin_flag_on", None, "posthog_ai", True, True),
            ("web_phai_task_without_interaction_origin_flag_off", None, "posthog_ai", False, False),
        ]
    )
    def test_strips_bundled_skills_for_caller_or_learn_capable_runs(
        self,
        _name: str,
        interaction_origin: str | None,
        origin_product: str | None,
        flag_enabled: bool,
        expect_stripped: bool,
        disable_skills: bool = False,
    ) -> None:
        ctx = MagicMock(
            interaction_origin=interaction_origin,
            origin_product=origin_product,
            organization_id="org-1",
            distinct_id="user-1",
            state={"disable_skills": disable_skills},
        )
        with patch(
            "products.tasks.backend.temporal.process_task.utils.is_mcp_exec_skills_enabled", return_value=flag_enabled
        ) as flag_check:
            env = mcp_exec_skills_env_vars(ctx)

        assert env == ({"POSTHOG_CODE_DISABLE_BUNDLED_SKILLS": "1"} if expect_stripped else {})
        if disable_skills or (interaction_origin is None and origin_product is None):
            flag_check.assert_not_called()
        else:
            flag_check.assert_called_once_with("org-1", "user-1")
