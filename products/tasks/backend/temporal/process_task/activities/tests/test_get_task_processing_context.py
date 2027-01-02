import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from unittest.mock import MagicMock, call, patch

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import override_settings

from asgiref.sync import async_to_sync
from posthoganalytics.types import FlagsAndPayloads
from structlog.testing import capture_logs
from temporalio.testing import ActivityEnvironment

from posthog.ingress.dispatch.database import bounded_statement_timeout
from posthog.models import OrganizationMembership, User
from posthog.models.user_integration import UserIntegration

from products.signals.backend.models import SignalTeamConfig
from products.skills.backend.models.skills import LLMSkill
from products.tasks.backend.constants import (
    AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG,
    AGENT_SERVER_SHADOW_FEATURE_FLAG,
    BENJAMIN_FEATURE_FLAG,
    CLAUDE_OWN_SUBSCRIPTION_CLOUD_FEATURE_FLAG,
    DEFAULT_RESUME_SNAPSHOT_TTL_DAYS,
    DEFAULT_TRUSTED_DOMAINS,
    DESKTOP_WORKSPACE_WARM_FEATURE_FLAG,
    DEV_STACK_IMAGE_NAME,
    DEV_STACK_PREVIEW_FEATURE_FLAG,
    HOGLAND_SANDBOX_FEATURE_FLAG,
    MODAL_VM_SANDBOX_FEATURE_FLAG,
    PR_LOOP_ENABLED_STATE_KEY,
    RTK_DISABLED_FEATURE_FLAG,
    STORE_SKILLS_BRIDGE_STATE_KEY,
    STORE_SKILLS_STATE_KEY,
    vm_sandbox_allowed_origin_products,
    vm_sandbox_default_base_origin_products,
    vm_sandbox_default_custom_image,
    vm_sandbox_origin_in_rollout,
    vm_sandbox_origin_rollout_percentages,
)
from products.tasks.backend.exceptions import (
    ProcessTaskFatalError,
    ProcessTaskTransientError,
    TaskInvalidStateError,
    TaskRunEnrollmentUnavailableError,
    TaskRunNotReadyError,
)
from products.tasks.backend.facade.profiles import get_task_profile
from products.tasks.backend.logic.services.agent_egress_enrollment import (
    AgentEgressEnrollmentConfig,
    AgentEgressScoutCohort,
)
from products.tasks.backend.logic.services.agent_egress_probe import AgentEgressProbeConfig
from products.tasks.backend.logic.services.agent_instructions import AgentInstructionsStore
from products.tasks.backend.logic.services.agentsh import INFRASTRUCTURE_DOMAINS, RUN_INFRASTRUCTURE_DOMAINS
from products.tasks.backend.models import SandboxCustomImage, SandboxEnvironment, Task, TaskRun, TaskSession
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY
from products.tasks.backend.temporal.process_task.activities import provision_sandbox
from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import (
    CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY,
    RUN_FEATURE_FLAG_KEYS,
    GetTaskProcessingContextInput,
    TaskProcessingContext,
    VmSandboxDecision,
    _agent_egress_enrollment_config,
    _agent_egress_git_enabled,
    _agent_egress_observation_config,
    _check_report_implementation_target,
    _ensure_subscription_allowed,
    _fetch_run_flags,
    _is_agent_shadow_enabled,
    _is_benjamin_enabled,
    _is_burstable_sandbox_resources_enabled,
    _is_desktop_workspace_warm_enabled,
    _is_dev_stack_preview_enabled,
    _is_rtk_enabled,
    _is_sandbox_event_ingest_enabled,
    _require_template_compatible_with_custom_image,
    _resolve_modal_vm_sandbox,
    _resolve_sandbox_backend,
    get_task_processing_context,
)
from products.tasks.backend.temporal.process_task.utils import get_actor_distinct_id

FEATURE_ENABLED_TARGET = (
    "products.tasks.backend.temporal.process_task.activities."
    "get_task_processing_context.posthoganalytics.feature_enabled"
)

ALL_FLAGS_TARGET = (
    "products.tasks.backend.temporal.process_task.activities."
    "get_task_processing_context.posthoganalytics.get_all_flags_and_payloads"
)


def _flags(flags: dict[str, Any] | None = None, payloads: dict[str, Any] | None = None) -> FlagsAndPayloads:
    return {"featureFlags": flags or {}, "featureFlagPayloads": payloads or {}}


def _failed_flags() -> FlagsAndPayloads:
    with patch(ALL_FLAGS_TARGET, side_effect=RuntimeError("flag service failed")):
        return _fetch_run_flags(distinct_id="distinct-id", organization_id="organization-id", run_id="run-id")


async def _run_context(
    activity_environment: ActivityEnvironment, input_data: GetTaskProcessingContextInput
) -> TaskProcessingContext:
    return await activity_environment.run(get_task_processing_context, input_data)


def _write_observation_config(directory: Path, *, team_id: int, run_id: str) -> str:
    path = directory / "observation.json"
    path.write_text(
        AgentEgressProbeConfig(
            team_id=team_id,
            run_id=UUID(run_id),
            endpoint="https://run-a.egress.example.com",
            relay_image_id="im-example",
            server_ca_file=directory / "server.pem",
            client_ca_file=directory / "client.pem",
            client_ca_key_file=directory / "client-key.pem",
        ).model_dump_json()
    )
    return str(path)


@pytest.mark.parametrize(
    "case",
    [
        "enabled",
        "disabled",
        "production",
        "provider",
        "resumed",
        "snapshot",
        "local",
        "interactive",
        "hogland",
        "gvisor",
        "restricted",
        "team",
        "run",
    ],
)
def test_egress_observation_requires_an_explicit_eligible_development_run(case: str, tmp_path: Path) -> None:
    context = TaskProcessingContext(
        task_id=str(uuid4()),
        run_id=str(uuid4()),
        team_id=1,
        team_uuid=str(uuid4()),
        organization_id=str(uuid4()),
        github_integration_id=None,
        repository=None,
        distinct_id="egress-observation",
        environment="cloud",
        use_modal_vm_sandbox=True,
    )
    path = _write_observation_config(tmp_path, team_id=context.team_id, run_id=context.run_id)
    if case == "snapshot":
        context.state = {"same_run_resume": True, "snapshot_external_id": "snapshot-example"}
    elif case == "local":
        context.environment = "local"
    elif case == "interactive":
        context.state = {"mode": "interactive"}
    elif case == "hogland":
        context.sandbox_backend = "hogland"
    elif case == "gvisor":
        context.use_modal_vm_sandbox = False
    elif case == "restricted":
        context.allowed_domains = []
    elif case == "team":
        context.team_id += 1
    elif case == "run":
        context.run_id = str(uuid4())
    if case not in {"enabled", "team", "run", "interactive"}:
        Path(path).unlink()
    with override_settings(
        DEBUG=case != "production",
        SANDBOX_PROVIDER="modal" if case == "provider" else "MODAL_DOCKER",
        AGENT_EGRESS_PROBE_CONFIG_DIR=str(tmp_path),
        AGENT_EGRESS_OBSERVATION_CONFIG="" if case == "disabled" else path,
    ):
        assert _agent_egress_observation_config(context, resumed=case == "resumed") == (
            path if case == "enabled" else None
        )


@pytest.mark.parametrize(
    "case",
    [
        "enabled",
        "flag_off",
        "implicit_provider",
        "empty_provider",
        "docker_provider",
        "hogland_provider",
        "small_memory",
        "missing",
        "disabled",
        "region",
        "resumed",
        "snapshot",
        "interactive",
        "interactive_maintained",
        "interactive_maintained_flag_off",
        "restricted",
        "gvisor",
        "hogland",
        "handoff",
        "handoff_interactive",
        "handoff_snapshot",
        "handoff_foreign_sandbox",
        "handoff_bounded",
        "handoff_flag_off",
        "handoff_restricted",
        "handoff_backend_changed",
        "git_selected",
        "git_missing_payload",
        "git_malformed_payload",
        "git_empty_cohort",
        "git_unknown_field",
        "git_wrong_team",
        "git_wrong_scout",
        "git_wrong_repository",
        "git_wrong_profile",
        "git_wrong_origin",
        "git_legacy_workflow",
        "git_missing_scout",
        "git_string_team",
        "git_resumed",
        "git_write",
        "git_without_grant",
        "git_without_maintenance",
    ],
)
def test_enrollment_requires_a_selected_compatible_run_and_regional_config(case: str, tmp_path: Path) -> None:
    context = TaskProcessingContext(
        task_id=str(uuid4()),
        run_id=str(uuid4()),
        team_id=1,
        team_uuid=str(uuid4()),
        organization_id=str(uuid4()),
        github_integration_id=None,
        repository="example/private",
        origin_product="signals_scout",
        profile_key="signals.scout_full_network",
        state={"github_read_access": True, "ai_agent_name": "example-scout"},
        distinct_id="enrollment",
        environment="cloud",
        use_modal_vm_sandbox=True,
    )
    path = tmp_path / "enrollment.json"
    path.write_text(
        AgentEgressEnrollmentConfig(
            endpoint_domain="egress.example.com",
            region="test-us",
            relay_image_id="im-example",
            server_ca_file=tmp_path / "server.pem",
            client_ca_file=tmp_path / "client.pem",
            client_ca_key_file=tmp_path / "client-key.pem",
            maintain_for_run=(case.startswith("handoff") and case != "handoff_bounded")
            or case.startswith("interactive_maintained")
            or (case.startswith("git_") and case != "git_without_maintenance"),
            renew_relay_certificate=True,
            route_git_reads=case.startswith("git_"),
            publish_git_read_grant=case.startswith("git_") and case != "git_without_grant",
        ).model_dump_json()
    )
    if case == "missing":
        path.unlink()
    elif case == "small_memory":
        context.state = {"sandbox_memory_gb": 1}
    elif case == "snapshot":
        context.state = {"same_run_resume": True, "snapshot_external_id": "snapshot-example"}
    elif case.startswith("interactive"):
        context.state = {"mode": "interactive"}
    elif case == "restricted":
        context.allowed_domains = []
    elif case == "gvisor":
        context.use_modal_vm_sandbox = False
    elif case == "hogland":
        context.sandbox_backend = "hogland"
    if case.startswith("handoff"):
        context.state = {"sandbox_id": "sb-current", "sandbox_backend": "modal"}
        if case == "handoff_interactive":
            context.state["mode"] = "interactive"
        elif case == "handoff_snapshot":
            context.state.update(same_run_resume=True, snapshot_external_id="snapshot-example")
        elif case == "handoff_foreign_sandbox":
            context.state["sandbox_id"] = "sb-other"
        elif case == "handoff_restricted":
            context.allowed_domains = []
        elif case == "handoff_backend_changed":
            context.state["sandbox_backend"] = "hogland"
    target_overrides: dict[str, dict[str, int | str]] = {
        "git_wrong_team": {"team_id": 2},
        "git_wrong_scout": {"skill_name": "another-scout"},
        "git_wrong_repository": {"repository": "example/other"},
        "git_string_team": {"team_id": "1"},
    }
    target = {"team_id": 1, "skill_name": "example-scout", "repository": "example/private"} | target_overrides.get(
        case, {}
    )
    payload: object = {
        "git_missing_payload": None,
        "git_malformed_payload": "{",
        "git_empty_cohort": {"scouts": []},
        "git_unknown_field": {"scouts": [target], "teams": [1]},
        "git_selected": json.dumps({"scouts": [target]}),
    }.get(case, {"scouts": [target]})
    context.profile_key = {"git_wrong_profile": "signals.first_report_scout_full_network"}.get(
        case, context.profile_key
    )
    context.origin_product = {"git_wrong_origin": "user_created"}.get(case, context.origin_product)
    state_overrides: dict[str, dict[str, bool | str]] = {
        "git_missing_scout": {"github_read_access": True},
        "git_write": {"github_read_access": False, "ai_agent_name": "example-scout"},
    }
    context.state = state_overrides.get(case, context.state)
    with override_settings(
        DEBUG=False,
        CLOUD_DEPLOYMENT="DEV",
        SANDBOX_PROVIDER={
            "implicit_provider": None,
            "empty_provider": "",
            "docker_provider": "docker",
            "hogland_provider": "hogland",
        }.get(case, "modal"),
        AGENT_EGRESS_REGION="test-eu" if case == "region" else "test-us",
        AGENT_EGRESS_PROBE_CONFIG_DIR=str(tmp_path),
        AGENT_EGRESS_ENROLLMENT_CONFIG="" if case == "disabled" else str(path),
    ):
        config = _agent_egress_enrollment_config(
            context,
            flags=_flags(
                {AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG: not case.endswith("flag_off")},
                {AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG: payload},
            ),
            input=GetTaskProcessingContextInput(
                run_id=context.run_id,
                resumed_sandbox_id="sb-current"
                if case in {"resumed", "git_resumed"} or case.startswith("handoff")
                else None,
                supports_agent_egress_git_reads=case != "git_legacy_workflow",
                resume_agent_egress_enrollment=case.startswith("handoff"),
            ),
        )
        assert (config is not None) is (
            case
            in {
                "enabled",
                "git_selected",
                "implicit_provider",
                "empty_provider",
                "interactive_maintained",
                "handoff",
                "handoff_interactive",
                "handoff_snapshot",
            }
        )


@pytest.mark.parametrize(
    "targets,repositories,selected",
    [
        ([{"repository": "example/one"}], ("example/one",), True),
        ([{"repository": "example/one"}], ("example/one", "example/two"), False),
        ([{"repositories": ["example/one", "example/two"]}], ("example/one", "example/two"), True),
        ([{"repositories": ["Example/TWO", "example/ONE"]}], ("example/one", "EXAMPLE/two"), True),
        ([{"repositories": ["example/one", "example/two"]}], ("example/one",), False),
        ([{"repositories": ["example/one"]}], ("example/one", "example/two"), False),
        ([{"repository": "example/one"}, {"repository": "example/two"}], ("example/one", "example/two"), False),
        ([{"team_id": 2, "repositories": ["example/one", "example/two"]}], ("example/one", "example/two"), False),
        (
            [{"skill_name": "other-scout", "repositories": ["example/one", "example/two"]}],
            ("example/one", "example/two"),
            False,
        ),
        ([{"repository": "example/one", "repositories": ["example/one"]}], ("example/one",), False),
        ([{"repositories": []}], ("example/one",), False),
        ([{"repositories": "example/one"}], ("example/one",), False),
        ([{"repositories": ["example/one", "EXAMPLE/ONE"]}], ("example/one", "EXAMPLE/ONE"), False),
        ([{"repositories": ["example/one", "../two"]}], ("example/one", "../two"), False),
        (
            [{"repositories": [f"example/repo-{index}" for index in range(11)]}],
            tuple(f"example/repo-{index}" for index in range(11)),
            False,
        ),
        ([{"repositories": ["example/one"]}], ("example/one", "EXAMPLE/ONE"), False),
        ([{"repositories": ["example/one"]}], (), False),
    ],
)
def test_scout_cohort_matches_one_complete_repository_set(
    targets: list[dict[str, object]], repositories: tuple[str, ...], selected: bool
) -> None:
    payload = {"scouts": [{"team_id": 1, "skill_name": "example-scout", **target} for target in targets]}
    assert (
        AgentEgressScoutCohort.selects(payload, team_id=1, skill_name="example-scout", repositories=repositories)
        is selected
    )
    assert (
        AgentEgressScoutCohort.selects(
            json.dumps(payload), team_id=1, skill_name="example-scout", repositories=repositories
        )
        is selected
    )


@pytest.mark.parametrize(
    "case",
    [
        "eligible",
        "disabled",
        "unselected",
        "write",
        "public",
        "multiple",
        "extra_access",
        "access_only",
        "duplicate_checkout",
        "invalid_checkout",
        "public_access",
        "different_access",
        "empty_access",
        "gitlab",
        "interactive",
        "custom",
        "snapshot",
        "resumed",
    ],
)
def test_git_route_requires_fresh_readonly_authorized_repositories(case: str, tmp_path: Path) -> None:
    state_overrides: dict[str, dict[str, object]] = {
        "multiple": {"repositories": ["example/one", "example/two"]},
        "extra_access": {"github_access_repositories": ["example/private", "example/other"]},
        "access_only": {"repositories": [], "github_access_repositories": ["example/one", "example/two"]},
        "duplicate_checkout": {
            "repositories": ["example/private", "EXAMPLE/private"],
            "github_access_repositories": ["example/private"],
        },
        "invalid_checkout": {
            "repositories": "example/private",
            "github_access_repositories": ["example/private"],
        },
        "public_access": {"github_access_repositories": ["example/private", "posthog/hedgebox"]},
        "different_access": {"github_access_repositories": ["example/other"]},
        "empty_access": {"github_access_repositories": []},
        "interactive": {"mode": "interactive"},
        "snapshot": {"resume_from_run_id": "old", "snapshot_external_id": "im-old"},
    }
    state = {"github_read_access": case != "write"} | state_overrides.get(case, {})
    context = TaskProcessingContext(
        task_id="task",
        run_id="run",
        team_id=1,
        team_uuid="team",
        organization_id="org",
        github_integration_id=None,
        repository="posthog/hedgebox" if case == "public" else "example/private",
        repository_integration_id=1 if case == "gitlab" else None,
        custom_image_name="custom" if case == "custom" else None,
        distinct_id="test",
        state=state,
    )
    config = AgentEgressEnrollmentConfig(
        endpoint_domain="egress.example.com",
        region="test",
        relay_image_id="im-test",
        server_ca_file=tmp_path / "server",
        client_ca_file=tmp_path / "client",
        client_ca_key_file=tmp_path / "key",
        route_git_reads=case != "disabled",
    )
    assert _agent_egress_git_enabled(context, None if case == "unselected" else config, resumed=case == "resumed") is (
        case in {"eligible", "multiple", "extra_access", "access_only"}
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "case,expected_image,enrolled,git_reads",
    [
        ("selected", None, True, True),
        ("selected_multiple", None, True, True),
        ("selected_access_only", None, True, True),
        ("unselected_second_repository", DEV_STACK_IMAGE_NAME, False, False),
        ("other_scout", DEV_STACK_IMAGE_NAME, False, False),
        ("other_team", DEV_STACK_IMAGE_NAME, False, False),
        ("other_repository", DEV_STACK_IMAGE_NAME, False, False),
        ("flag_off", DEV_STACK_IMAGE_NAME, False, False),
        ("missing_config", DEV_STACK_IMAGE_NAME, False, False),
        ("legacy_workflow", DEV_STACK_IMAGE_NAME, False, False),
        ("run_image", DEV_STACK_IMAGE_NAME, False, False),
        ("environment_image", DEV_STACK_IMAGE_NAME, False, False),
        ("unavailable_environment_image", DEV_STACK_IMAGE_NAME, False, False),
        ("unavailable_image", DEV_STACK_IMAGE_NAME, False, False),
        ("probe_only", DEV_STACK_IMAGE_NAME, True, False),
        ("not_launching", DEV_STACK_IMAGE_NAME, False, False),
        ("resumed", DEV_STACK_IMAGE_NAME, False, False),
    ],
)
def test_git_scout_selection_replaces_only_the_organization_default_image(
    activity_environment: ActivityEnvironment,
    test_task: Task,
    tmp_path: Path,
    case: str,
    expected_image: str | None,
    enrolled: bool,
    git_reads: bool,
) -> None:
    test_task.origin_product = Task.OriginProduct.SIGNALS_SCOUT
    test_task.profile = "signals.scout_full_network"
    test_task.save(update_fields=["origin_product", "profile"])
    state: dict[str, Any] = {
        "github_read_access": True,
        "repositories": ["example/private"],
        "ai_agent_name": "example-scout",
    }
    if case in {"selected_multiple", "unselected_second_repository"}:
        state["repositories"] = ["example/private", "example/other"]
    elif case == "selected_access_only":
        state.update(repositories=[], github_access_repositories=["example/private", "example/other"])
    if case in {"run_image", "environment_image", "unavailable_environment_image"}:
        image = SandboxCustomImage.objects.for_team(test_task.team_id).create(
            team_id=test_task.team_id,
            created_by=test_task.created_by,
            name="selected-image",
            status=SandboxCustomImage.Status.BUILD_FAILED
            if case == "unavailable_environment_image"
            else SandboxCustomImage.Status.READY,
            modal_image_name=DEV_STACK_IMAGE_NAME,
        )
        if case == "run_image":
            state["custom_image_id"] = str(image.id)
        else:
            environment = SandboxEnvironment.objects.create(
                team_id=test_task.team_id,
                created_by=test_task.created_by,
                name="Selected image environment",
                custom_image=image,
                network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
            )
            state["sandbox_environment_id"] = str(environment.id)
    elif case == "unavailable_image":
        state["custom_image_id"] = str(uuid4())
    task_run = test_task.create_run(extra_state=state)
    config_path = tmp_path / "enrollment.json"
    config_path.write_text(
        AgentEgressEnrollmentConfig(
            endpoint_domain="egress.example.com",
            region="test-us",
            relay_image_id="im-example",
            server_ca_file=tmp_path / "server.pem",
            client_ca_file=tmp_path / "client.pem",
            client_ca_key_file=tmp_path / "client-key.pem",
            maintain_for_run=True,
            renew_relay_certificate=True,
            publish_git_read_grant=True,
            route_git_reads=case != "probe_only",
        ).model_dump_json()
    )
    flags = _flags(
        flags={AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG: case != "flag_off"},
        payloads={
            MODAL_VM_SANDBOX_FEATURE_FLAG: {
                "origin_product_rollout_percentages": {"signals_scout": 100},
                "default_custom_image": DEV_STACK_IMAGE_NAME,
            },
            AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG: {
                "scouts": [
                    {
                        "team_id": test_task.team_id + (case == "other_team"),
                        "skill_name": "other-scout" if case == "other_scout" else "example-scout",
                        **(
                            {"repositories": ["example/other", "example/private"]}
                            if case in {"selected_multiple", "selected_access_only"}
                            else {"repository": "example/other" if case == "other_repository" else "example/private"}
                        ),
                    }
                ]
            },
        },
    )
    with (
        override_settings(
            DEBUG=False,
            CLOUD_DEPLOYMENT="DEV",
            SANDBOX_PROVIDER="modal",
            AGENT_EGRESS_REGION="test-us",
            AGENT_EGRESS_ENROLLMENT_CONFIG="" if case == "missing_config" else str(config_path),
            AGENT_EGRESS_PROBE_CONFIG_DIR=str(tmp_path),
            AGENT_EGRESS_OBSERVATION_CONFIG="",
        ),
        patch(ALL_FLAGS_TARGET, return_value=flags),
    ):
        context = async_to_sync(_run_context)(
            activity_environment,
            GetTaskProcessingContextInput(
                run_id=str(task_run.id),
                launches_agent=case != "not_launching",
                supports_agent_egress_git_reads=case != "legacy_workflow",
                resumed_sandbox_id="sb-current" if case == "resumed" else None,
            ),
        )
    task_run.refresh_from_db()
    assert context.use_modal_vm_sandbox
    assert context.custom_image_name == expected_image
    assert context.agent_egress_enrollment_enabled is enrolled
    assert context.agent_egress_git_reads is git_reads
    assert bool(task_run.state.get("agent_egress_git_reads")) is git_reads


@pytest.mark.parametrize(
    "state,expected",
    [
        ({}, False),
        ({"resume_from_run_id": "previous-run"}, False),
        ({"same_run_resume": True}, False),
        ({"snapshot_external_id": "snapshot-id"}, False),
        (
            {
                "resume_from_run_id": "previous-run",
                "snapshot_external_id": "snapshot-id",
            },
            True,
        ),
        (
            {
                "same_run_resume": True,
                "snapshot_external_id": "snapshot-id",
            },
            True,
        ),
    ],
)
def test_snapshot_resume_requires_a_resume_marker_and_snapshot(state: dict[str, str | bool], expected: bool):
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=None,
        repository=None,
        distinct_id="distinct-id",
        state=state,
    )

    assert context.is_snapshot_resume is expected


@pytest.mark.parametrize(
    "origin_product,gateway_ai_product,model,expected",
    [
        ("posthog_ai", "posthog_ai", "deepseek-ai/deepseek-v4-flash-0731", None),
        ("posthog_ai", "posthog_ai", "zai-org/glm-5.3", None),
        ("posthog_ai", "posthog_ai", "claude-opus-5-5", "claude-opus-5-5"),
        ("posthog_ai", "posthog_ai", "gpt-6-sol", "gpt-6-sol"),
        ("posthog_ai", "posthog_ai", None, None),
        ("slack", "slack_app", "zai-org/glm-5.3", None),
        ("slack", "slack_app", "zai-org/glm-5.3-flash", "zai-org/glm-5.3-flash"),
        ("feature_flags", "posthog_ai", "zai-org/glm-5.3-flash", None),
        ("signal_report", "posthog_ai", "deepseek-ai/deepseek-v4-flash-0731", None),
        ("user_created", "workflows", "zai-org/glm-5.2", None),
        ("slack", "slack_app", "claude-opus-5-5", "claude-opus-5-5"),
        # Outside posthog_code's own pin, so only the posthog_code exemption keeps it.
        ("user_created", "posthog_code", "gpt-6.1-terra", "gpt-6.1-terra"),
        ("posthog_ai", None, "zai-org/glm-5.3", None),
        ("slack", None, "zai-org/glm-5.3", "zai-org/glm-5.3"),
    ],
)
def test_a_run_drops_a_model_outside_its_gateway_products_pin(
    origin_product: str, gateway_ai_product: str | None, model: str | None, expected: str | None
):
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=None,
        repository=None,
        distinct_id="distinct-id",
        origin_product=origin_product,
        state={"model": model},
        gateway_ai_product=gateway_ai_product,
    )

    assert context.model == expected


@pytest.mark.parametrize("flag_value,expected", [(True, True), (False, False), (None, False)])
def test_desktop_workspace_warm_follows_the_flag_value(flag_value, expected):
    flags = _flags({DESKTOP_WORKSPACE_WARM_FEATURE_FLAG: flag_value})
    assert _is_desktop_workspace_warm_enabled(flags=flags, run_id="run-id") is expected


def test_run_flags_keep_local_results_and_ask_remotely_only_for_the_rest():
    def all_flags(distinct_id: str, *, only_evaluate_locally: bool, **kwargs: Any) -> FlagsAndPayloads:
        if only_evaluate_locally:
            return _flags({RTK_DISABLED_FEATURE_FLAG: True})
        return _flags({AGENT_SERVER_SHADOW_FEATURE_FLAG: True})

    with patch(ALL_FLAGS_TARGET, side_effect=all_flags) as all_flags_mock:
        flags = _fetch_run_flags(distinct_id="distinct-id", organization_id="organization-id", run_id="run-id")

    assert _is_agent_shadow_enabled(flags=flags) is True
    assert _is_rtk_enabled(flags=flags, run_id="run-id") is False
    targeting = {
        "groups": {"organization": "organization-id"},
        "group_properties": {"organization": {"id": "organization-id"}},
    }
    assert all_flags_mock.call_args_list == [
        call("distinct-id", **targeting, only_evaluate_locally=True, flag_keys_to_evaluate=RUN_FEATURE_FLAG_KEYS),
        call(
            "distinct-id",
            **targeting,
            only_evaluate_locally=False,
            flag_keys_to_evaluate=[key for key in RUN_FEATURE_FLAG_KEYS if key != RTK_DISABLED_FEATURE_FLAG],
        ),
    ]


@pytest.mark.parametrize(
    "read_flag,expected",
    [
        (lambda flags: _is_agent_shadow_enabled(flags=flags), False),
        (lambda flags: _is_desktop_workspace_warm_enabled(flags=flags, run_id="run-id"), False),
        (lambda flags: _is_rtk_enabled(flags=flags, run_id="run-id"), True),
        (
            lambda flags: _is_benjamin_enabled(
                flags=flags, run_id="run-id", origin_product=Task.OriginProduct.USER_CREATED
            ),
            False,
        ),
        (
            lambda flags: (
                _resolve_modal_vm_sandbox(
                    flags=flags, run_id="run-id", origin_product="user_created", custom_image_available=True
                ).use_vm_sandbox
            ),
            False,
        ),
        (lambda flags: _preview_gate(flags=flags), False),
    ],
    ids=[
        "agent_shadow",
        "desktop_workspace_warm",
        "rtk",
        "benjamin",
        "modal_vm_sandbox",
        "dev_stack_preview",
    ],
)
def test_flags_fall_back_to_defaults_when_the_flags_request_fails(read_flag, expected):
    assert read_flag(_failed_flags()) is expected


def _preview_gate(
    *,
    flags: FlagsAndPayloads,
    origin_product: str = Task.OriginProduct.USER_CREATED,
    use_modal_vm_sandbox: bool = True,
    custom_image_name: str | None = DEV_STACK_IMAGE_NAME,
    repository: str | None = "PostHog/PostHog",
) -> bool:
    return _is_dev_stack_preview_enabled(
        flags=flags,
        run_id="run-id",
        origin_product=origin_product,
        use_modal_vm_sandbox=use_modal_vm_sandbox,
        custom_image_name=custom_image_name,
        repository=repository,
    )


@pytest.mark.parametrize(
    "flag_value,overrides,expected",
    [
        (True, {}, True),
        (False, {}, False),
        (None, {}, False),
        (True, {"origin_product": Task.OriginProduct.ONBOARDING}, False),
        (True, {"use_modal_vm_sandbox": False}, False),
        (True, {"custom_image_name": "posthog-sandbox-custom-abc"}, False),
        (True, {"custom_image_name": None}, False),
        (True, {"repository": "posthog/posthog-js"}, False),
        (True, {"repository": None}, False),
    ],
)
def test_dev_stack_preview_needs_the_flag_and_the_right_shape_of_run(flag_value, overrides, expected):
    assert _preview_gate(flags=_flags({DEV_STACK_PREVIEW_FEATURE_FLAG: flag_value}), **overrides) is expected


@pytest.mark.parametrize("implementation", [False, True])
def test_report_target_lost_before_sandbox(implementation):
    task = MagicMock()
    with (
        patch(
            "products.signals.backend.facade.report_tasks.is_report_implementation_task", return_value=implementation
        ),
        patch(
            "products.signals.backend.facade.github_optional.pilot_repository_integration_id", return_value=None
        ) as access,
        pytest.raises(ProcessTaskFatalError, match="no longer has GitHub access") if implementation else nullcontext(),
    ):
        _check_report_implementation_target(task, "example/app", "run-id")
    assert access.call_count == int(implementation)
    task.save.assert_not_called()


class TestGetTaskProcessingContextActivity:
    @pytest.mark.django_db(transaction=True)
    def test_github_api_resume_history_timeout_retries_pi_startup(
        self, activity_environment: ActivityEnvironment, test_task: Task
    ) -> None:
        test_task.runtime = Task.Runtime.PI
        test_task.save(update_fields=["runtime"])
        run = test_task.create_run()

        def delayed_query(
            execute: Callable[..., object], sql: str, params: object, many: bool, context: dict[str, object]
        ) -> object:
            if sql.lstrip().startswith("WITH RECURSIVE"):
                return execute("SELECT pg_sleep(%s)", [0.1], many, context)
            return execute(sql, params, many, context)

        @contextmanager
        def timed_out_history(timeout_ms: int, *, aliases: list[str]) -> Iterator[None]:
            with connection.execute_wrapper(delayed_query), bounded_statement_timeout(1, aliases=aliases):
                yield

        with (
            patch("products.tasks.backend.github_api_resume.bounded_statement_timeout", timed_out_history),
            pytest.raises(ProcessTaskTransientError, match="Couldn't check run history") as error,
        ):
            async_to_sync(_run_context)(activity_environment, GetTaskProcessingContextInput(run_id=str(run.id)))
        assert error.value.non_retryable is False
        run.refresh_from_db()
        assert run.status == TaskRun.Status.QUEUED
        context = async_to_sync(_run_context)(activity_environment, GetTaskProcessingContextInput(run_id=str(run.id)))
        assert context.run_id == str(run.id)

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("prewarmed", [False, True])
    @pytest.mark.parametrize("rejected_successors", [0, 2])
    @pytest.mark.parametrize("runtime", [Task.Runtime.ACP, Task.Runtime.PI])
    def test_scoped_api_predecessor_cannot_resume_with_legacy_credentials(
        self,
        activity_environment: ActivityEnvironment,
        test_task: Task,
        prewarmed: bool,
        rejected_successors: int,
        runtime: Task.Runtime,
    ) -> None:
        test_task.runtime = runtime
        test_task.save(update_fields=["runtime"])
        session = TaskSession.create_for_task(test_task) if runtime == "pi" else None
        previous = test_task.create_run()
        TaskRun.objects.filter(id=previous.id).update(
            github_api_read_access={"repositories": []},
            status=TaskRun.Status.COMPLETED,
            active_task_session=session,
        )
        for _ in range(rejected_successors):
            previous = TaskRun.objects.create(
                task=test_task,
                team_id=test_task.team_id,
                status=TaskRun.Status.FAILED,
                state={**previous.state, "resume_from_run_id": str(previous.id)} if runtime == "acp" else {},
                active_task_session=session,
            )
        count = test_task.runs.count()
        state = {"resume_from_run_id": str(previous.id), "prewarmed": prewarmed, "github_read_access": True}
        with pytest.raises(ValueError, match="cannot be resumed"):
            test_task.create_run(extra_state=state)
        assert test_task.runs.count() == count
        if runtime == "pi":
            state.pop("resume_from_run_id")
        successor = TaskRun.objects.create(
            task=test_task,
            team_id=test_task.team_id,
            status=TaskRun.Status.QUEUED,
            state=state,
            active_task_session=session,
        )
        with pytest.raises(TaskInvalidStateError, match="cannot be resumed"):
            async_to_sync(_run_context)(activity_environment, GetTaskProcessingContextInput(run_id=str(successor.id)))

    @pytest.mark.django_db(transaction=True)
    def test_internal_research_gets_project_and_role_instructions_at_start(
        self, activity_environment: ActivityEnvironment, test_task: Task
    ) -> None:
        test_task.origin_product = Task.OriginProduct.SIGNAL_REPORT
        test_task.internal = True
        test_task.save(update_fields=["origin_product", "internal"])
        AgentInstructionsStore().set_project(test_task.team_id, "Use pnpm.")
        SignalTeamConfig.objects.update_or_create(
            team_id=test_task.team_id,
            defaults={
                "research_instructions": "Check the product intent.",
                "implementation_instructions": "Open draft PRs.",
            },
        )
        run = test_task.create_run(extra_state={"ai_stage": "research"})
        async_to_sync(_run_context)(activity_environment, GetTaskProcessingContextInput(run_id=str(run.id)))
        run.refresh_from_db()
        assert "Use pnpm." in run.state["agent_instructions"]
        assert "Check the product intent." in run.state["agent_instructions"]
        assert "Open draft PRs." not in run.state["agent_instructions"]

    @pytest.mark.parametrize(
        "access_repositories,expects_paragraph",
        [
            (["posthog/posthog-js", "posthog/pr-assets"], True),
            (["posthog/posthog-js"], False),
            (None, False),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_client_started_run_is_told_about_its_extra_repositories(
        self,
        activity_environment: ActivityEnvironment,
        test_task: Task,
        access_repositories: list[str] | None,
        expects_paragraph: bool,
    ) -> None:
        test_task.origin_product = Task.OriginProduct.SIGNAL_REPORT
        test_task.save(update_fields=["origin_product"])
        extra_state: dict[str, Any] = {"pending_user_message": "Fix the bug the report describes."}
        if access_repositories is not None:
            extra_state["github_access_repositories"] = access_repositories
        run = test_task.create_run(extra_state=extra_state)
        async_to_sync(_run_context)(activity_environment, GetTaskProcessingContextInput(run_id=str(run.id)))
        run.refresh_from_db()
        instructions = run.state.get("agent_instructions") or ""
        assert ("Your GitHub credentials also cover `posthog/pr-assets`" in instructions) is expects_paragraph
        assert "`posthog/posthog-js`, " not in instructions

    def _create_task_with_repo(self, team, user, github_integration, repo_config):
        return Task.objects.create(
            team=team,
            title="Test Task",
            description="Test task description",
            origin_product=Task.OriginProduct.USER_CREATED,
            github_integration=github_integration,
            repository=repo_config,
            created_by=user,
        )

    def _cleanup_task(self, task):
        task.soft_delete()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "subscription,is_trial,resume,launches_agent",
        [
            (False, False, False, True),
            (True, False, False, True),
            (False, True, False, True),
            (False, False, True, True),
            (False, False, False, False),
        ],
    )
    def test_get_task_processing_context_success(
        self, activity_environment, test_task, subscription, is_trial, resume, launches_agent
    ):
        owner = User.objects.create_user(
            email="subscription-owner@example.com", password=None, first_name="Owner", distinct_id="subscription-owner"
        )
        OrganizationMembership.objects.create(organization=test_task.team.organization, user=owner)
        extra_state: dict[str, object] = {"claude_model_access": "own-subscription"} if subscription else {}
        if is_trial:
            test_task.origin_product = Task.OriginProduct.SIGNALS_SCOUT
            test_task.origin_key = "scout-trial:11111111-1111-1111-1111-111111111111"
            test_task.save(update_fields=["origin_product", "origin_key"])
        task_run = test_task.create_run(acting_user_id=owner.id, extra_state=extra_state)
        if resume:
            task_run.prepare_for_cloud_resume()
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id), launches_agent=launches_agent)

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.get_task_processing_context.posthoganalytics.feature_enabled",
                return_value=False,
            ) as flag,
            patch(
                "products.tasks.backend.temporal.process_task.activities.get_task_processing_context.context_layer_facade.is_context_layer_enabled",
                return_value=True,
            ),
            patch(ALL_FLAGS_TARGET, return_value=_flags({AGENT_SERVER_SHADOW_FEATURE_FLAG: True})),
        ):
            flag.side_effect = lambda key, distinct_id=None, **kwargs: (
                key == CLAUDE_OWN_SUBSCRIPTION_CLOUD_FEATURE_FLAG and distinct_id == owner.distinct_id
            )
            result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert result.agent_shadow_enabled is launches_agent

        assert isinstance(result, TaskProcessingContext)
        assert result.task_id == str(test_task.id)
        assert result.run_id == str(task_run.id)
        assert result.startup_requested_at == (
            task_run.queued_at.isoformat() if resume else task_run.state["startup_requested_at"]
        )
        assert result.stream_generation is not None
        assert result.team_id == test_task.team_id
        assert result.github_integration_id == test_task.github_integration_id
        assert result.repository == "posthog/posthog-js"
        assert result.create_pr is True
        assert result.claude_model_access == ("own-subscription" if subscription else "posthog-gateway")
        assert result.agent_otel_telemetry_enabled is (not is_trial)
        assert result.context_layer_enabled is (not is_trial)
        assert result.state is not None

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "resumed_backend,state_backend,flag_enabled,expected_backend",
        [
            ("modal", None, True, "modal"),
            (None, None, True, "modal"),
            ("hogland", "hogland", False, "hogland"),
            (None, "hogland", False, "hogland"),
        ],
    )
    def test_continued_run_keeps_attached_sandbox_backend(
        self,
        activity_environment: ActivityEnvironment,
        test_task: Task,
        resumed_backend: str | None,
        state_backend: str | None,
        flag_enabled: bool,
        expected_backend: str,
    ) -> None:
        sandbox_id = "sandbox-example"
        sandbox_state = {"sandbox_id": sandbox_id}
        if state_backend is not None:
            sandbox_state["sandbox_backend"] = state_backend
        task_run = test_task.create_run(extra_state=sandbox_state)

        with (
            override_settings(
                HOGLAND_API_URL="https://hogland.example", HOGLAND_API_TOKEN="hog-tok", CLOUD_DEPLOYMENT="US"
            ),
            patch(ALL_FLAGS_TARGET, return_value=_flags({HOGLAND_SANDBOX_FEATURE_FLAG: flag_enabled})),
        ):
            result = async_to_sync(_run_context)(
                activity_environment,
                GetTaskProcessingContextInput(
                    run_id=str(task_run.id),
                    resumed_sandbox_id=sandbox_id,
                    resumed_sandbox_backend=resumed_backend,
                ),
            )

        assert result.sandbox_backend == expected_backend

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("integration_status", [None, "reauth_required", "connected"])
    def test_codex_subscription_run_needs_a_connected_chatgpt_account(
        self, activity_environment, test_task, integration_status
    ):
        owner = User.objects.create_user(
            email="codex-owner@example.com", password=None, first_name="Owner", distinct_id="codex-owner"
        )
        OrganizationMembership.objects.create(organization=test_task.team.organization, user=owner)
        if integration_status is not None:
            UserIntegration.objects.create(
                user=owner, kind="codex", integration_id="acct_1", config={"status": integration_status}
            )
        task_run = test_task.create_run(
            acting_user_id=owner.id,
            extra_state={"codex_model_access": "own-subscription", "runtime_adapter": "codex"},
        )
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))

        with patch(
            "products.tasks.backend.temporal.process_task.activities.get_task_processing_context.posthoganalytics.feature_enabled",
            return_value=True,
        ):
            if integration_status == "connected":
                result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)
                assert result.codex_model_access == "own-subscription"
            else:
                with pytest.raises(ProcessTaskFatalError, match="ChatGPT account is not connected"):
                    async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_rejects_previous_owner_run(self, activity_environment, test_task):
        task_run = test_task.create_run()
        test_task.state = {TASK_OWNERSHIP_VERSION_STATE_KEY: "new-owner"}
        test_task.save(update_fields=["state", "updated_at"])

        with pytest.raises(TaskInvalidStateError):
            async_to_sync(activity_environment.run)(
                get_task_processing_context,
                GetTaskProcessingContextInput(run_id=str(task_run.id)),
            )

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_task_not_found_is_retryable(self, activity_environment):
        # A missing TaskRun is treated as a transient (retryable) condition, not a fatal error,
        # so the activity's retry policy can recover once a just-created row becomes visible.
        non_existent_run_id = "550e8400-e29b-41d4-a716-446655440000"
        input_data = GetTaskProcessingContextInput(run_id=non_existent_run_id)

        with pytest.raises(TaskRunNotReadyError) as exc_info:
            async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert exc_info.value.non_retryable is False

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_reports_lost_git_egress_enrollment(self, activity_environment, test_task):
        task_run = test_task.create_run(extra_state={"agent_egress_git_reads": True})
        input_data = GetTaskProcessingContextInput(
            run_id=str(task_run.id), launches_agent=True, supports_agent_egress_git_reads=True
        )

        with (
            override_settings(AGENT_EGRESS_ENROLLMENT_CONFIG=""),
            patch(ALL_FLAGS_TARGET, return_value=_flags()),
        ):
            with pytest.raises(TaskRunEnrollmentUnavailableError) as exc_info:
                async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert exc_info.value.non_retryable is False

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_invalid_uuid(self, activity_environment):
        invalid_run_id = "not-a-uuid"
        input_data = GetTaskProcessingContextInput(run_id=invalid_run_id)

        with pytest.raises(ValidationError):
            async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_with_different_repository(
        self, activity_environment, team, user, github_integration
    ):
        task = self._create_task_with_repo(team, user, github_integration, "posthog/posthog-js")
        task_run = task.create_run()

        try:
            input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))
            result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

            assert result.task_id == str(task.id)
            assert result.run_id == str(task_run.id)
            assert result.team_id == task.team_id
            assert result.github_integration_id == github_integration.id
            assert result.repository == "posthog/posthog-js"
        finally:
            self._cleanup_task(task)

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "stored_profile,requested,expected",
        [
            (None, True, True),
            (None, False, False),
            ("business_knowledge", True, False),
            ("business_knowledge", False, False),
            ("posthog_ai", True, True),
            ("posthog_ai", False, False),
            ("posthog_ai.internal", True, True),
            ("posthog_ai.internal", False, False),
            ("space_setup", True, True),
            ("space_setup", False, False),
            ("test.unregistered", True, True),
        ],
    )
    def test_get_task_processing_context_lets_the_profile_turn_off_create_pr(
        self, activity_environment, test_task, stored_profile, requested, expected
    ):
        test_task.profile = stored_profile
        test_task.save(update_fields=["profile"])
        task_run = test_task.create_run()

        result = async_to_sync(activity_environment.run)(
            get_task_processing_context, GetTaskProcessingContextInput(run_id=str(task_run.id), create_pr=requested)
        )

        assert result.create_pr is expected

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "stored_profile,expected_product,expected_model",
        [
            ("slack", "slack_app", None),
            ("feature_flags.code", "posthog_ai", None),
            ("workflow", "workflows", None),
            (None, "posthog_code", "zai-org/glm-5.3"),
        ],
    )
    def test_get_task_processing_context_drops_a_model_its_gateway_product_would_refuse(
        self, activity_environment, test_task, stored_profile, expected_product, expected_model
    ):
        test_task.profile = stored_profile
        test_task.save(update_fields=["profile"])
        task_run = test_task.create_run(extra_state={"model": "zai-org/glm-5.3"})

        result = async_to_sync(activity_environment.run)(
            get_task_processing_context, GetTaskProcessingContextInput(run_id=str(task_run.id))
        )

        assert (result.gateway_ai_product, result.model) == (expected_product, expected_model)

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "stored_profile,expected_profile",
        [
            (None, None),
            ("business_knowledge", "business_knowledge"),
            ("test.unregistered", None),
            ("test.short_snapshot_ttl", "test.short_snapshot_ttl"),
        ],
    )
    def test_get_task_processing_context_carries_the_stored_profile_timeouts(
        self, activity_environment, test_task, stored_profile, expected_profile
    ):
        short_ttl_profile = replace(
            get_task_profile("business_knowledge"), key="test.short_snapshot_ttl", resume_snapshot_ttl_days=7
        )
        test_task.profile = stored_profile
        test_task.save(update_fields=["profile"])
        task_run = test_task.create_run()

        with patch.dict("products.tasks.backend.facade.profiles._profiles", {short_ttl_profile.key: short_ttl_profile}):
            result = async_to_sync(activity_environment.run)(
                get_task_processing_context, GetTaskProcessingContextInput(run_id=str(task_run.id))
            )
            profile = get_task_profile(expected_profile) if expected_profile else None

        assert (
            result.profile_key,
            result.profile_idle_minutes,
            result.profile_max_wake_minutes,
            result.resume_snapshot_ttl_days,
        ) == (
            expected_profile,
            profile.idle_minutes if profile else None,
            profile.max_wake_minutes if profile else None,
            profile.resume_snapshot_ttl_days if profile else DEFAULT_RESUME_SNAPSHOT_TTL_DAYS,
        )

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_with_create_pr_false(self, activity_environment, test_task):
        task_run = test_task.create_run()
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id), create_pr=False)
        result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert isinstance(result, TaskProcessingContext)
        assert result.create_pr is False

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_resolves_user_github_integration_without_repository(
        self, activity_environment, team, user
    ):
        user_integration = UserIntegration.objects.create(
            user=user,
            kind="github",
            integration_id="12345",
            config={"installation_id": "12345"},
            sensitive_config={"user_access_token": "gho_test", "user_refresh_token": "ghr_test"},
        )
        task = Task.objects.create(
            team=team,
            created_by=user,
            title="Slack task without repository",
            description="Clone a repo later from chat",
            origin_product=Task.OriginProduct.SLACK,
        )
        task_run = task.create_run(
            extra_state={
                "interaction_origin": "slack",
                "pr_authorship_mode": "user",
                "slack_actor_user_id": user.id,
            }
        )

        result = async_to_sync(activity_environment.run)(
            get_task_processing_context,
            GetTaskProcessingContextInput(run_id=str(task_run.id)),
        )

        assert result.repository is None
        assert result.github_integration_id is None
        assert result.github_user_integration_id == str(user_integration.id)
        assert result.has_github_credentials is True

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_requires_valid_slack_actor(self, activity_environment, team, user):
        task = Task.objects.create(
            team=team,
            created_by=user,
            title="Slack task with unresolvable actor",
            description="Summarize the thread",
            origin_product=Task.OriginProduct.SLACK,
        )
        task_run = task.create_run(
            extra_state={
                "interaction_origin": "slack",
                "pr_authorship_mode": "user",
                "slack_actor_user_id": user.id + 999_999,
            }
        )

        with pytest.raises(TaskInvalidStateError):
            async_to_sync(activity_environment.run)(
                get_task_processing_context,
                GetTaskProcessingContextInput(run_id=str(task_run.id)),
            )

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_grandfathers_slack_runs_without_actor_state(
        self, activity_environment, team, user
    ):
        task = Task.objects.create(
            team=team,
            created_by=user,
            title="Slack task started before actor tracking",
            description="Summarize the thread",
            origin_product=Task.OriginProduct.SLACK,
        )
        task_run = task.create_run(extra_state={"interaction_origin": "slack", "pr_authorship_mode": "bot"})

        result = async_to_sync(activity_environment.run)(
            get_task_processing_context,
            GetTaskProcessingContextInput(run_id=str(task_run.id)),
        )

        assert result.distinct_id == get_actor_distinct_id(user)

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_uses_team_integration_without_repository(
        self, activity_environment, team, user, github_integration
    ):
        task = Task.objects.create(
            team=team,
            created_by=user,
            title="Slack task without repository",
            description="Clone a repo later from chat",
            origin_product=Task.OriginProduct.SLACK,
            github_integration=github_integration,
        )
        task_run = task.create_run(
            extra_state={
                "interaction_origin": "slack",
                "pr_authorship_mode": "bot",
                "slack_actor_user_id": user.id,
            }
        )

        result = async_to_sync(activity_environment.run)(
            get_task_processing_context,
            GetTaskProcessingContextInput(run_id=str(task_run.id)),
        )

        assert result.repository is None
        assert result.github_integration_id == github_integration.id
        assert result.github_user_integration_id is None
        assert result.has_github_credentials is True

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_resolves_allowed_domains(self, activity_environment, test_task):
        sandbox_environment = SandboxEnvironment.objects.create(
            team=test_task.team,
            created_by=test_task.created_by,
            name="Restricted env",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.CUSTOM,
            allowed_domains=["example.com"],
        )
        task_run = test_task.create_run(extra_state={"sandbox_environment_id": str(sandbox_environment.id)})

        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))
        result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert result.sandbox_environment_id == str(sandbox_environment.id)
        assert result.sandbox_environment_name == "Restricted env"
        assert result.allowed_domains == ["example.com"]

    @pytest.mark.django_db(transaction=True)
    def test_codex_subscription_run_can_reach_chatgpt_on_a_restricted_network(self, activity_environment, test_task):
        owner = User.objects.create_user(
            email="codex-owner@example.com", password=None, first_name="Owner", distinct_id="codex-owner"
        )
        OrganizationMembership.objects.create(organization=test_task.team.organization, user=owner)
        UserIntegration.objects.create(
            user=owner, kind="codex", integration_id="acct_1", config={"status": "connected"}
        )
        sandbox_environment = SandboxEnvironment.objects.create(
            team=test_task.team,
            created_by=test_task.created_by,
            name="Restricted env",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.CUSTOM,
            allowed_domains=["example.com"],
        )
        task_run = test_task.create_run(
            acting_user_id=owner.id,
            extra_state={
                "sandbox_environment_id": str(sandbox_environment.id),
                "codex_model_access": "own-subscription",
                "runtime_adapter": "codex",
            },
        )

        with patch(
            "products.tasks.backend.temporal.process_task.activities.get_task_processing_context.posthoganalytics.feature_enabled",
            return_value=True,
        ):
            result = async_to_sync(activity_environment.run)(
                get_task_processing_context, GetTaskProcessingContextInput(run_id=str(task_run.id))
            )

        assert result.codex_model_access == "own-subscription"
        assert result.allowed_domains == ["example.com", "chatgpt.com"]
        assert "chatgpt.com" in (result.agentsh_domain_allowlist or [])
        assert "chatgpt.com" in (result.modal_domain_allowlist or [])

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_preserves_empty_restricted_domains(self, activity_environment, test_task):
        sandbox_environment = SandboxEnvironment.objects.create(
            team=test_task.team,
            created_by=test_task.created_by,
            name="Restricted empty env",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.CUSTOM,
            allowed_domains=[],
        )
        task_run = test_task.create_run(extra_state={"sandbox_environment_id": str(sandbox_environment.id)})

        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))
        result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert result.sandbox_environment_id == str(sandbox_environment.id)
        assert result.allowed_domains == []

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_keeps_the_dream_off_shared_infrastructure(
        self, activity_environment, test_task
    ):
        test_task.profile = "context_layer.dream"
        test_task.save(update_fields=["profile"])
        task_run = test_task.create_run()

        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))
        result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        shared_only = set(INFRASTRUCTURE_DOMAINS) - set(RUN_INFRASTRUCTURE_DOMAINS)
        assert not shared_only & {*result.agentsh_domain_allowlist, *result.modal_domain_allowlist}

    @pytest.mark.django_db(transaction=True)
    def test_codex_subscription_run_does_not_reopen_chatgpt_for_the_dream(self, activity_environment, test_task):
        test_task.profile = "context_layer.dream"
        test_task.save(update_fields=["profile"])
        owner = User.objects.create_user(
            email="codex-owner@example.com", password=None, first_name="Owner", distinct_id="codex-owner"
        )
        OrganizationMembership.objects.create(organization=test_task.team.organization, user=owner)
        UserIntegration.objects.create(
            user=owner, kind="codex", integration_id="acct_1", config={"status": "connected"}
        )
        task_run = test_task.create_run(
            acting_user_id=owner.id,
            extra_state={"codex_model_access": "own-subscription", "runtime_adapter": "codex"},
        )

        with patch(
            "products.tasks.backend.temporal.process_task.activities.get_task_processing_context.posthoganalytics.feature_enabled",
            return_value=True,
        ):
            result = async_to_sync(activity_environment.run)(
                get_task_processing_context, GetTaskProcessingContextInput(run_id=str(task_run.id))
            )

        assert "chatgpt.com" not in {*result.agentsh_domain_allowlist, *result.modal_domain_allowlist}

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "configuration",
        [
            "disabled",
            "valid",
            "missing",
            "unconfigured_directory",
            "malformed",
            "outside_directory",
            "enrollment",
            "enrollment_maintained",
            "enrollment_git",
            "enrollment_git_legacy",
            "enrollment_interactive",
            "enrollment_continued",
            "enrollment_continued_interactive",
        ],
    )
    def test_get_task_processing_context_keeps_full_access_unrestricted(
        self, activity_environment, test_task, tmp_path: Path, configuration: str
    ) -> None:
        sandbox_environment = SandboxEnvironment.objects.create(
            team=test_task.team,
            created_by=test_task.created_by,
            name="Full access env",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
            allowed_domains=[],
        )
        if configuration.startswith("enrollment_git"):
            test_task.origin_product = Task.OriginProduct.SIGNALS_SCOUT
            test_task.profile = "signals.scout_full_network"
            test_task.save(update_fields=["origin_product", "profile"])
        task_run = test_task.create_run(extra_state={"sandbox_environment_id": str(sandbox_environment.id)})

        directory = tmp_path / "approved"
        directory.mkdir()
        path = _write_observation_config(
            tmp_path if configuration == "outside_directory" else directory,
            team_id=task_run.team_id,
            run_id=str(task_run.id),
        )
        marker = "synthetic-observation-private-material"
        enrollment = configuration.startswith("enrollment")
        continued = configuration.startswith("enrollment_continued")
        if configuration.endswith("interactive"):
            TaskRun.update_state_atomic(task_run.id, updates={"mode": "interactive"})
        if continued:
            TaskRun.update_state_atomic(task_run.id, updates={"sandbox_id": "sb-current", "sandbox_backend": "modal"})
        if enrollment:
            if configuration.startswith("enrollment_git"):
                TaskRun.update_state_atomic(
                    task_run.id,
                    updates={
                        "github_read_access": True,
                        "repositories": ["example/private"],
                        "ai_agent_name": "example-scout",
                    },
                )
            Path(path).write_text(
                AgentEgressEnrollmentConfig(
                    endpoint_domain="egress.example.com",
                    region="test-us",
                    relay_image_id="im-example",
                    server_ca_file=directory / "server.pem",
                    client_ca_file=directory / "client.pem",
                    client_ca_key_file=directory / "client-key.pem",
                    maintain_for_run=configuration != "enrollment",
                    renew_relay_certificate=True,
                    publish_git_read_grant=configuration.startswith("enrollment_git"),
                    route_git_reads=configuration.startswith("enrollment_git"),
                ).model_dump_json()
            )
        if configuration == "missing":
            Path(path).unlink()
        elif configuration == "malformed":
            Path(path).write_text('{"unexpected":"' + marker + '",')
        TaskRun.objects.filter(id=task_run.id).update(
            github_api_read_access={"repositories": []} if configuration == "enrollment_git" else None
        )
        input_data = GetTaskProcessingContextInput(
            run_id=str(task_run.id),
            launches_agent=True,
            supports_agent_egress_git_reads=configuration != "enrollment_git_legacy",
            resumed_sandbox_id="sb-current" if continued else None,
            resume_agent_egress_enrollment=continued,
        )

        def all_flags(_distinct_id: str, *, flag_keys_to_evaluate: list[str], **_kwargs: object) -> FlagsAndPayloads:
            return _flags(
                flags={key: enrollment for key in flag_keys_to_evaluate if key == AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG},
                payloads={
                    MODAL_VM_SANDBOX_FEATURE_FLAG: '{"default_base_origin_products": ["user_created", "signals_scout"]}',
                    AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG: {
                        "scouts": [
                            {
                                "team_id": task_run.team_id,
                                "skill_name": "example-scout",
                                "repository": "example/private",
                            }
                        ]
                    },
                },
            )

        with (
            capture_logs() as logs,
            override_settings(
                DEBUG=not enrollment,
                CLOUD_DEPLOYMENT="DEV",
                SANDBOX_PROVIDER="modal" if enrollment else "MODAL_DOCKER",
                AGENT_EGRESS_REGION="test-us",
                AGENT_EGRESS_ENROLLMENT_CONFIG=path if enrollment else "",
                AGENT_EGRESS_PROBE_CONFIG_DIR="" if configuration == "unconfigured_directory" else str(directory),
                AGENT_EGRESS_OBSERVATION_CONFIG="" if configuration == "disabled" else path,
            ),
            patch(ALL_FLAGS_TARGET, side_effect=all_flags),
        ):
            result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        enrollment = enrollment and configuration != "enrollment_git_legacy"
        assert result.sandbox_environment_id == str(sandbox_environment.id)
        assert result.allowed_domains is None
        assert result.agent_egress_observation_config == (path if configuration == "valid" or enrollment else None)
        assert result.agent_egress_enrollment_enabled is enrollment
        assert result.agent_egress_maintain_for_run is (enrollment and configuration != "enrollment")
        assert result.agent_egress_git_reads is (configuration == "enrollment_git")
        assert result.github_api_read_access_requested is (configuration == "enrollment_git")
        assert result.baked_repo_clone_enabled is (configuration != "enrollment_git")
        if configuration == "enrollment_git":
            task_run.refresh_from_db()
            assert task_run.state["agent_egress_git_reads"] is True
            assert not result.use_modal_resume_snapshots
            assert not result.sandbox_rotation_enabled
            assert not result.continue_as_new_enabled
        invalid = configuration not in {"disabled", "valid", "enrollment_git_legacy"} and not enrollment
        warnings = [record for record in logs if record["event"] == "agent_egress_observation_disabled"]
        assert len(warnings) == int(invalid)
        assert marker not in str(logs)
        assert path not in str(logs)
        if invalid:
            assert warnings[0]["run_id"] == str(task_run.id)
            assert warnings[0]["team_id"] == task_run.team_id
            assert warnings[0]["reason"] == "invalid_configuration"
            assert warnings[0]["log_level"] == "warning"
            assert not warnings[0].get("exc_info")
            repaired_path = _write_observation_config(directory, team_id=task_run.team_id, run_id=str(task_run.id))
            with override_settings(
                DEBUG=True,
                SANDBOX_PROVIDER="MODAL_DOCKER",
                AGENT_EGRESS_PROBE_CONFIG_DIR=str(directory),
                AGENT_EGRESS_OBSERVATION_CONFIG=repaired_path,
            ):
                assert _agent_egress_observation_config(result, resumed=False) == repaired_path

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "profile,environment,expected",
        [
            ("business_knowledge", "internal", []),
            ("business_knowledge", None, []),
            ("user", "picked_by_a_person", None),
            ("image_builder", "picked_by_a_person", None),
            ("business_knowledge", "picked_by_a_person", TaskInvalidStateError),
            ("mcp_analytics", "picked_by_a_person", TaskInvalidStateError),
            ("wizard", "picked_by_a_person", TaskInvalidStateError),
            ("workflow", None, DEFAULT_TRUSTED_DOMAINS),
            ("workflow", "picked_by_a_person", None),
        ],
    )
    def test_a_profiled_task_takes_its_network_from_the_profile_and_refuses_a_picked_environment_that_widens_it(
        self, activity_environment, test_task, profile, environment, expected
    ):
        test_task.profile = profile
        test_task.save(update_fields=["profile"])
        extra_state = {}
        if environment is not None:
            sandbox_environment = SandboxEnvironment.objects.create(
                team=test_task.team,
                created_by=test_task.created_by,
                name="Full access env",
                network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
                allowed_domains=[],
                private=False,
                internal=environment == "internal",
            )
            extra_state["sandbox_environment_id"] = str(sandbox_environment.id)
        task_run = test_task.create_run(extra_state=extra_state)
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))

        if expected is TaskInvalidStateError:
            with pytest.raises(TaskInvalidStateError, match="does not accept sandbox environment"):
                async_to_sync(activity_environment.run)(get_task_processing_context, input_data)
        else:
            result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)
            assert result.allowed_domains == expected

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "profile,with_image,environment_fields,expected_image",
        [
            ("user", True, {}, "custom:latest"),
            ("workflow", False, {}, None),
            ("workflow", True, {}, TaskInvalidStateError),
            ("workflow", False, {"environment_variables": {"API_TOKEN": "secret"}}, TaskInvalidStateError),
            ("workflow", False, {"private": True}, TaskInvalidStateError),
        ],
    )
    def test_a_workflow_run_takes_only_the_network_access_of_a_shared_environment(
        self, activity_environment, test_task, profile, with_image, environment_fields, expected_image
    ):
        test_task.profile = profile
        test_task.save(update_fields=["profile"])
        image = (
            SandboxCustomImage.objects.for_team(test_task.team_id).create(
                team=test_task.team,
                created_by=test_task.created_by,
                name="custom",
                status=SandboxCustomImage.Status.READY,
                modal_image_name="custom:latest",
            )
            if with_image
            else None
        )
        sandbox_environment = SandboxEnvironment.objects.create(
            team=test_task.team,
            created_by=test_task.created_by,
            name="Full access env",
            network_access_level=SandboxEnvironment.NetworkAccessLevel.FULL,
            custom_image=image,
            **{"private": False, **environment_fields},
        )
        task_run = test_task.create_run(extra_state={"sandbox_environment_id": str(sandbox_environment.id)})
        payloads = {MODAL_VM_SANDBOX_FEATURE_FLAG: '{"origin_products": ["user_created"]}'}
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id), launches_agent=True)

        with patch(ALL_FLAGS_TARGET, return_value=_flags(payloads=payloads)):
            if expected_image is TaskInvalidStateError:
                with pytest.raises(TaskInvalidStateError, match="Cloud environment not found"):
                    async_to_sync(activity_environment.run)(get_task_processing_context, input_data)
                return
            result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert (result.allowed_domains, result.custom_image_name) == (None, expected_image)

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_rejects_other_users_private_sandbox_environment(
        self, activity_environment, test_task
    ):
        other_user = User.objects.create_user(
            email="victim@example.com",
            first_name="Victim",
            password="password",
        )
        OrganizationMembership.objects.create(
            user=other_user,
            organization_id=test_task.team.organization_id,
        )
        sandbox_environment = SandboxEnvironment.objects.create(
            team=test_task.team,
            created_by=other_user,
            name="Victim's private env",
            private=True,
            environment_variables={"SECRET_KEY": "secret_value"},
        )
        task_run = test_task.create_run(extra_state={"sandbox_environment_id": str(sandbox_environment.id)})

        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))

        with pytest.raises(TaskInvalidStateError):
            async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

    @pytest.mark.django_db(transaction=True)
    def test_run_flags_are_evaluated_for_the_task_creator_and_organization(self, activity_environment, test_task):
        task_run = test_task.create_run()
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))

        with patch(ALL_FLAGS_TARGET, return_value=_flags()) as all_flags_mock:
            async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        args, kwargs = all_flags_mock.call_args
        assert args[0] == get_actor_distinct_id(test_task.created_by)
        org_id = str(test_task.team.organization_id)
        assert kwargs["groups"] == {"organization": org_id}
        assert kwargs["group_properties"] == {"organization": {"id": org_id}}

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "actor, expected",
        [
            ("creator", True),
            ("other_member", False),
            (None, True),
        ],
    )
    def test_agent_memory_follows_only_the_task_creator(self, activity_environment, test_task, actor, expected):
        extra_state: dict[str, Any] = {}
        if actor is not None:
            actor_user = (
                test_task.created_by
                if actor == "creator"
                else User.objects.create_and_join(test_task.team.organization, "teammate@example.com", None)
            )
            extra_state = {"interaction_origin": "slack", "slack_actor_user_id": actor_user.id}
        task_run = test_task.create_run(extra_state=extra_state)

        with patch(ALL_FLAGS_TARGET, return_value=_flags({"tasks-persist-agent-memory": True})):
            result = async_to_sync(activity_environment.run)(
                get_task_processing_context, GetTaskProcessingContextInput(run_id=str(task_run.id))
            )

        assert result.persist_agent_memory_enabled is expected

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "origin_product, extra_state, expected",
        [
            (Task.OriginProduct.USER_CREATED, {}, True),
            (Task.OriginProduct.WORKFLOW, {}, False),
            (Task.OriginProduct.ONBOARDING, {}, False),
            (Task.OriginProduct.HOGDESK, {}, False),
            (Task.OriginProduct.USER_CREATED, {"agent_memory_locked": True}, False),
        ],
    )
    def test_agent_memory_is_off_for_runs_any_member_can_drive(
        self, activity_environment, test_task, origin_product, extra_state, expected
    ):
        test_task.origin_product = origin_product
        test_task.save(update_fields=["origin_product"])
        task_run = test_task.create_run(extra_state=extra_state)

        with patch(ALL_FLAGS_TARGET, return_value=_flags({"tasks-persist-agent-memory": True})):
            result = async_to_sync(activity_environment.run)(
                get_task_processing_context, GetTaskProcessingContextInput(run_id=str(task_run.id))
            )

        assert result.persist_agent_memory_enabled is expected

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_keeps_stamped_event_ingest_off(self, activity_environment, test_task):
        task_run = test_task.create_run(extra_state={"sandbox_event_ingest_enabled": False})
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))

        result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert result.sandbox_event_ingest_enabled is False

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "flag_value,include_live_context,expected_state,disable_skills",
        [
            (True, None, "resolved", False),
            (False, None, [], False),
            (None, None, "untouched", False),  # a flag-service outage must not clear stubs a resumed sandbox still has
            (True, False, [], False),
            (None, False, [], False),
            (True, None, [], True),
            (None, None, [], True),
        ],
    )
    def test_store_skills_state_follows_the_sandbox_flag(
        self,
        activity_environment,
        test_task,
        user,
        mocker,
        flag_value,
        include_live_context,
        expected_state,
        disable_skills,
    ):
        LLMSkill.objects.create(
            team=test_task.team,
            name="my-skill",
            description="Forecast  quota\nusage. " + "x" * 400,
            body="# The real instructions\n",
            version=1,
            is_latest=True,
            created_by=user,
        )
        task_run = test_task.create_run(
            extra_state={"include_live_context": include_live_context, "disable_skills": disable_skills}
        )
        TaskRun.update_state_atomic(task_run.id, updates={STORE_SKILLS_STATE_KEY: [{"name": "from-last-session"}]})
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))

        with (
            patch(
                "products.tasks.backend.logic.services.store_skills.posthog_feature_flag_value",
                return_value=flag_value,
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.get_task_processing_context.context_layer_facade.is_context_layer_enabled",
                return_value=True,
            ),
        ):
            result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert result.context_layer_enabled is (include_live_context is not False)
        if include_live_context is False or disable_skills:
            assert result.state is not None
            assert result.state[STORE_SKILLS_STATE_KEY] == []
        for name in ("run_gateway_env_vars", "mcp_exec_skills_env_vars", "get_git_identity_env_vars"):
            mocker.patch.object(provision_sandbox, name, return_value={})
        mocker.patch.object(provision_sandbox, "get_sandbox_jwt_public_key", return_value="public-key")
        mocker.patch.object(
            provision_sandbox.context_layer_facade,
            "sandbox_environment_variables",
            return_value={"POSTHOG_CONTEXT_LAYER_PATH": "/tmp/workspace/context"},
        )
        environment = provision_sandbox._build_environment_variables(result, test_task, "", "fake-token")
        assert environment.get("POSTHOG_CONTEXT_LAYER_PATH") == (
            "/tmp/workspace/context" if include_live_context is not False else None
        )
        stored_state = TaskRun.objects.get(id=task_run.id).state
        stored = stored_state[STORE_SKILLS_STATE_KEY]
        expected_bridge = None if expected_state == "untouched" else expected_state == "resolved"
        assert stored_state.get(STORE_SKILLS_BRIDGE_STATE_KEY) == expected_bridge
        if expected_state == "untouched":
            assert stored == [{"name": "from-last-session"}]
        elif expected_state == "resolved":
            assert len(stored) == 1
            assert stored[0]["name"] == "my-skill"
            assert stored[0]["version"] == 1
            assert stored[0]["description"].startswith("Forecast quota usage. xxx")
            assert len(stored[0]["description"]) == 300
        else:
            assert stored == expected_state

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "origin_product, repository_integration_id, expected",
        [
            (Task.OriginProduct.SIGNAL_REPORT, None, True),
            (Task.OriginProduct.SIGNAL_REPORT, 1, False),
            (Task.OriginProduct.USER_CREATED, None, False),
        ],
    )
    def test_pr_loop_runs_only_for_github_signal_report_runs(
        self, activity_environment, test_task, origin_product, repository_integration_id, expected
    ):
        test_task.origin_product = origin_product
        test_task.repository_integration_id = repository_integration_id
        test_task.save(update_fields=["origin_product", "repository_integration_id"])
        task_run = test_task.create_run()
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))

        result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert result.pr_loop_enabled is expected
        assert result.pr_babysit_enabled is expected
        assert TaskRun.objects.get(id=task_run.id).state[PR_LOOP_ENABLED_STATE_KEY] is expected

    @pytest.mark.parametrize(
        "state, expected",
        [
            (None, True),
            ({}, True),
            ({"sandbox_event_ingest_enabled": True}, True),
            ({"sandbox_event_ingest_enabled": False}, False),
            # Permission brokering and Slack approval cards only exist on the relay path;
            # a Slack run in ingest mode would stall forever on its first gated tool call.
            ({"interaction_origin": "slack", "sandbox_event_ingest_enabled": True}, False),
        ],
    )
    def test_sandbox_event_ingest_defaults_on_and_respects_state(self, state, expected):
        assert _is_sandbox_event_ingest_enabled(run_id="run-id", state=state) is expected

    @pytest.mark.parametrize(
        "kill_switch_value, expected",
        [
            (True, False),
            (False, True),
            (None, True),
        ],
    )
    def test_rtk_enabled_defaults_on_with_kill_switch(self, kill_switch_value, expected):
        assert (
            _is_rtk_enabled(flags=_flags({RTK_DISABLED_FEATURE_FLAG: kill_switch_value}), run_id="run-id") is expected
        )

    @pytest.mark.parametrize("state_override", [True, False])
    def test_rtk_enabled_state_override_applies_when_kill_switch_inactive(self, state_override):
        assert (
            _is_rtk_enabled(
                flags=_flags({RTK_DISABLED_FEATURE_FLAG: False}),
                run_id="run-id",
                state={"rtk_enabled": state_override},
            )
            is state_override
        )

    @pytest.mark.parametrize("state_override", [True, False])
    def test_rtk_kill_switch_beats_any_state_override(self, state_override):
        assert (
            _is_rtk_enabled(
                flags=_flags({RTK_DISABLED_FEATURE_FLAG: True}),
                run_id="run-id",
                state={"rtk_enabled": state_override},
            )
            is False
        )

    def test_rtk_flag_error_still_honors_state_override(self):
        assert _is_rtk_enabled(flags=_failed_flags(), run_id="run-id", state={"rtk_enabled": False}) is False

    SUBSCRIPTION_CASES = [
        ("claude", CLAUDE_OWN_SUBSCRIPTION_CLOUD_FEATURE_FLAG, "Claude plan", "Claude"),
        ("codex", None, "ChatGPT plan", "Codex"),
    ]

    @pytest.mark.parametrize("adapter,flag_key,plan_name,runtime_name", SUBSCRIPTION_CASES)
    def test_subscription_asks_the_plan_owners_rollout_flag(self, adapter, flag_key, plan_name, runtime_name):
        with patch(FEATURE_ENABLED_TARGET, return_value=True) as feature_enabled_mock:
            _ensure_subscription_allowed(
                adapter=adapter,
                task_runtime=Task.Runtime.ACP,
                distinct_id="distinct-id",
                organization_id="organization-id",
                run_id="run-id",
            )

        if adapter == "codex":
            feature_enabled_mock.assert_not_called()
            return
        feature_enabled_mock.assert_called_once_with(
            flag_key,
            distinct_id="distinct-id",
            groups={"organization": "organization-id"},
            group_properties={"organization": {"id": "organization-id"}},
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )

    @pytest.mark.parametrize("adapter,flag_key,plan_name,runtime_name", SUBSCRIPTION_CASES)
    @pytest.mark.parametrize("flag_value", [False, None, RuntimeError("flag service failed")])
    def test_subscription_model_access_never_changes_requested_billing(
        self, adapter: str, flag_key: str | None, plan_name: str, runtime_name: str, flag_value: object
    ) -> None:
        expected_error = (
            pytest.raises(ProcessTaskFatalError, match=f"Using your {plan_name} for cloud tasks is unavailable")
            if adapter == "claude"
            else nullcontext()
        )
        with (
            patch(
                FEATURE_ENABLED_TARGET,
                return_value=flag_value,
                side_effect=flag_value if isinstance(flag_value, Exception) else None,
            ),
            expected_error,
        ):
            _ensure_subscription_allowed(
                adapter=adapter,
                task_runtime=Task.Runtime.ACP,
                distinct_id="distinct-id",
                organization_id="organization-id",
                run_id="run-id",
            )

    @pytest.mark.parametrize("adapter,flag_key,plan_name,runtime_name", SUBSCRIPTION_CASES)
    def test_subscription_rejects_a_pi_task(
        self, adapter: str, flag_key: str | None, plan_name: str, runtime_name: str
    ):
        with pytest.raises(ProcessTaskFatalError, match=f"requires the {runtime_name} runtime"):
            _ensure_subscription_allowed(
                adapter=adapter,
                task_runtime=Task.Runtime.PI,
                distinct_id="distinct-id",
                organization_id="organization-id",
                run_id="run-id",
            )

    @pytest.mark.parametrize("launched_value", [True, False])
    def test_benjamin_launch_persisted_value_pins_later_resolutions(self, launched_value):
        assert (
            _is_benjamin_enabled(
                flags=_flags(payloads={BENJAMIN_FEATURE_FLAG: {"default": 0 if launched_value else 1}}),
                run_id="run-id",
                origin_product=Task.OriginProduct.USER_CREATED,
                state={"benjamin_effective": launched_value, "benjamin_enabled": not launched_value},
            )
            is launched_value
        )

    @pytest.mark.parametrize("state_override", [True, False])
    def test_benjamin_state_override_wins_without_consulting_the_flag(self, state_override):
        assert (
            _is_benjamin_enabled(
                flags=_flags(payloads={BENJAMIN_FEATURE_FLAG: {"default": 0 if state_override else 1}}),
                run_id="run-id",
                origin_product=Task.OriginProduct.USER_CREATED,
                state={"benjamin_enabled": state_override},
            )
            is state_override
        )

    @pytest.mark.parametrize(
        "payload, origin_product, expected",
        [
            ({"origins": {"user_created": 1}}, Task.OriginProduct.USER_CREATED, True),
            ({"origins": {"user_created": 0}}, Task.OriginProduct.USER_CREATED, False),
            ({"origins": {"slack": 1}, "default": 0}, Task.OriginProduct.USER_CREATED, False),
            ({"origins": {"slack": 0}, "default": 1}, Task.OriginProduct.SLACK, False),
            ({"origins": {}, "default": 1}, Task.OriginProduct.USER_CREATED, True),
            ({"default": 1}, None, True),
            ('{"default": 1}', Task.OriginProduct.USER_CREATED, True),
            ("not json at all", Task.OriginProduct.USER_CREATED, False),
            ({"default": "1"}, Task.OriginProduct.USER_CREATED, False),
            ({"origins": ["user_created"]}, Task.OriginProduct.USER_CREATED, False),
            (None, Task.OriginProduct.USER_CREATED, False),
        ],
    )
    def test_benjamin_applies_the_payload_rollout_fraction(self, payload, origin_product, expected):
        assert (
            _is_benjamin_enabled(
                flags=_flags(payloads={BENJAMIN_FEATURE_FLAG: payload}),
                run_id="run-id",
                origin_product=origin_product,
            )
            is expected
        )

    @pytest.mark.parametrize(
        "run_id, fraction, expected",
        [
            ("run-a", 0.77, False),
            ("run-a", 0.78, True),
            ("run-b", 0.04, True),
            ("run-b", 0.03, False),
        ],
    )
    def test_benjamin_buckets_runs_deterministically_by_run_id(self, run_id, fraction, expected):
        assert (
            _is_benjamin_enabled(
                flags=_flags(payloads={BENJAMIN_FEATURE_FLAG: {"default": fraction}}),
                run_id=run_id,
                origin_product=Task.OriginProduct.USER_CREATED,
            )
            is expected
        )

    @pytest.mark.parametrize(
        "origin_product, custom_image_available, expected",
        [
            ("image_builder", False, True),
            ("user_created", False, False),
            ("user_created", True, True),
        ],
    )
    def test_modal_vm_sandbox_state_override_skips_flag_check(self, origin_product, custom_image_available, expected):
        assert (
            _resolve_modal_vm_sandbox(
                flags=_flags(),
                run_id="run-id",
                origin_product=origin_product,
                custom_image_available=custom_image_available,
                state={"use_modal_vm_sandbox": True},
            ).use_vm_sandbox
            is expected
        )

    def test_modal_vm_sandbox_custom_template_forces_gvisor_over_default_base(self):
        # A rollout that names the run's origin cannot move a custom-template run onto the VM
        # image, which carries none of the template's tooling; the flag is not consulted.
        assert (
            _resolve_modal_vm_sandbox(
                flags=_flags(
                    payloads={MODAL_VM_SANDBOX_FEATURE_FLAG: '{"default_base_origin_products": ["autoresearch"]}'}
                ),
                run_id="run-id",
                origin_product="autoresearch",
                state={"sandbox_template": "autoresearch_base"},
            ).use_vm_sandbox
            is False
        )

    def test_modal_vm_sandbox_false_state_override_forces_gvisor_over_default_base(self):
        # A trusted server-set use_modal_vm_sandbox=False forces gVisor even when the org's payload
        # would place this origin on the VM base; the bool override also skips the flag fetch.
        assert (
            _resolve_modal_vm_sandbox(
                flags=_flags(
                    payloads={MODAL_VM_SANDBOX_FEATURE_FLAG: '{"default_base_origin_products": ["user_created"]}'}
                ),
                run_id="run-id",
                origin_product="user_created",
                custom_image_available=True,
                state={"use_modal_vm_sandbox": False},
            ).use_vm_sandbox
            is False
        )

    @pytest.mark.parametrize(
        "origin_product, payload, custom_image_available, expected",
        [
            ("user_created", None, True, False),
            ("signals_scout", None, False, False),
            ("signals_scout", {"origin_products": ["signals_scout"]}, False, False),
            ("signals_scout", ["signals_scout", "user_created"], False, False),
            ("signals_scout", {"origin_products": ["signals_scout"]}, True, True),
            ("image_builder", {"origin_products": ["image_builder"]}, False, True),
            ("user_created", {"origin_products": ["signals_scout"]}, True, False),
            ("user_created", '{"origin_products": ["user_created"]}', False, False),
            ("user_created", '{"origin_products": ["user_created"]}', True, True),
            # default_base_origin_products: listed origins run on the bare VM base image
            # with no custom image at all — the "VM as default" rollout knob.
            (
                "user_created",
                {"origin_products": ["user_created"], "default_base_origin_products": ["user_created"]},
                False,
                True,
            ),
            # default-base alone (no origin_products) is enough for a no-custom-image run.
            ("user_created", {"default_base_origin_products": ["user_created"]}, False, True),
            # the waiver is scoped per origin — an unlisted origin still gets gVisor.
            ("signals_scout", {"default_base_origin_products": ["user_created"]}, False, False),
            ("signals_scout", {"origin_product_rollout_percentages": {"signals_scout": 100}}, False, True),
            # origin_products membership alone does NOT waive the custom-image requirement.
            (
                "user_created",
                {"origin_products": ["user_created"], "default_base_origin_products": ["signals_scout"]},
                False,
                False,
            ),
        ],
    )
    def test_modal_vm_sandbox_origin_product_gating(self, origin_product, payload, custom_image_available, expected):
        assert (
            _resolve_modal_vm_sandbox(
                flags=_flags(payloads={MODAL_VM_SANDBOX_FEATURE_FLAG: payload}),
                run_id="run-id",
                origin_product=origin_product,
                custom_image_available=custom_image_available,
            ).use_vm_sandbox
            is expected
        )

    @pytest.mark.parametrize(
        "payload, expected",
        [
            (None, set()),
            (["a", "b"], {"a", "b"}),
            ({"origin_products": ["x"]}, {"x"}),
            ('{"origin_products": ["y", "z"]}', {"y", "z"}),
            ("not-json", set()),
            ({"other": 1}, set()),
            ([1, 2], set()),
        ],
    )
    def test_vm_sandbox_allowed_origin_products_parsing(self, payload, expected):
        assert vm_sandbox_allowed_origin_products(payload) == expected

    @pytest.mark.parametrize(
        "payload, expected",
        [
            (None, set()),
            ({"default_base_origin_products": ["user_created"]}, {"user_created"}),
            ('{"default_base_origin_products": ["a", "b"]}', {"a", "b"}),
            # Distinct from vm_sandbox_allowed_origin_products: read only from the explicit
            # dict key, and a bare list is never an opt-in (it keeps origin_products meaning).
            ({"origin_products": ["user_created"]}, set()),
            (["user_created"], set()),
            ("not-json", set()),
            ({"default_base_origin_products": [1, 2]}, set()),
        ],
    )
    def test_vm_sandbox_default_base_origin_products_parsing(self, payload, expected):
        assert vm_sandbox_default_base_origin_products(payload) == expected

    @pytest.mark.parametrize(
        "payload,expected",
        [
            ({"origin_product_rollout_percentages": {"signals_scout": 10}}, {"signals_scout": 10.0}),
            ('{"origin_product_rollout_percentages":{"signals_scout":12.5}}', {"signals_scout": 12.5}),
            ({"origin_product_rollout_percentages": {"negative": -1, "large": 101, "bool": True}}, {}),
            ({"origin_product_rollout_percentages": ["signals_scout"]}, {}),
            (None, {}),
        ],
    )
    def test_vm_sandbox_origin_rollout_percentages_parsing(self, payload, expected):
        assert vm_sandbox_origin_rollout_percentages(payload) == expected

    def test_vm_sandbox_origin_percentage_rollout_is_stable_and_distributed(self):
        percentages = {"signals_scout": 10.0}
        decisions = [
            vm_sandbox_origin_in_rollout("signals_scout", f"run-{index}", percentages) for index in range(1000)
        ]

        assert decisions == [
            vm_sandbox_origin_in_rollout("signals_scout", f"run-{index}", percentages) for index in range(1000)
        ]
        assert 70 <= sum(decisions) <= 130
        assert not vm_sandbox_origin_in_rollout("onboarding", "run-1", percentages)
        assert vm_sandbox_origin_in_rollout(None, "run-1", {"": 50}) == vm_sandbox_origin_in_rollout(
            "", "run-1", {"": 50}
        )

    @pytest.mark.parametrize(
        "payload, expected",
        [
            (None, None),
            ({"default_custom_image": "posthog-dev-stack"}, "posthog-dev-stack"),
            ('{"default_custom_image": "posthog-dev-stack"}', "posthog-dev-stack"),
            ({"default_custom_image": "  padded  "}, "padded"),
            # Empty/whitespace/non-string values and payloads without the key must resolve
            # to "no default", never crash routing — the payload is human-edited flag JSON.
            ({"default_custom_image": ""}, None),
            ({"default_custom_image": "   "}, None),
            ({"default_custom_image": 3}, None),
            ({"origin_products": ["user_created"]}, None),
            (["posthog-dev-stack"], None),
            ("not-json", None),
        ],
    )
    def test_vm_sandbox_default_custom_image_parsing(self, payload, expected):
        assert vm_sandbox_default_custom_image(payload) == expected

    @pytest.mark.parametrize(
        "origin_product, expected",
        [
            # Default-base origin resolves to VM and picks up the org's default image.
            (
                "user_created",
                VmSandboxDecision(use_vm_sandbox=True, default_custom_image="posthog-dev-stack"),
            ),
            # An origin that stays on gVisor must not leak the (VM-only) default image out.
            ("signals_scout", VmSandboxDecision(use_vm_sandbox=False)),
        ],
    )
    def test_modal_vm_sandbox_default_custom_image_resolution(self, origin_product, expected):
        assert (
            _resolve_modal_vm_sandbox(
                flags=_flags(
                    payloads={
                        MODAL_VM_SANDBOX_FEATURE_FLAG: '{"default_base_origin_products": ["user_created"], "default_custom_image": "posthog-dev-stack"}'
                    }
                ),
                run_id="run-id",
                origin_product=origin_product,
            )
            == expected
        )

    def test_modal_vm_sandbox_state_override_never_gets_default_custom_image(self):
        # Image-builder runs (trusted state override) must keep layering on the plain VM
        # base: the flag is never consulted, so the org default image cannot apply.
        decision = _resolve_modal_vm_sandbox(
            flags=_flags(
                payloads={
                    MODAL_VM_SANDBOX_FEATURE_FLAG: '{"default_base_origin_products": ["image_builder"], "default_custom_image": "posthog-dev-stack"}'
                }
            ),
            run_id="run-id",
            origin_product="image_builder",
            state={"use_modal_vm_sandbox": True},
        )

        assert decision == VmSandboxDecision(use_vm_sandbox=True, default_custom_image=None)

    @pytest.mark.parametrize(
        "state,expected",
        [
            (None, True),
            ({}, True),
            ({"burstable_sandbox_resources_enabled": True}, True),
            ({"burstable_sandbox_resources_enabled": False}, False),
        ],
    )
    def test_burstable_sandbox_resources_defaults_true_and_respects_state(self, state, expected):
        assert _is_burstable_sandbox_resources_enabled(run_id="run-id", state=state) is expected

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_applies_org_default_custom_image(self, activity_environment, test_task):
        # Wiring guard for the elif chain in the activity body: a VM run with no
        # user/environment image must land the payload's default in custom_image_name.
        task_run = test_task.create_run()
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))

        with patch(
            ALL_FLAGS_TARGET,
            return_value=_flags(
                payloads={
                    MODAL_VM_SANDBOX_FEATURE_FLAG: '{"default_base_origin_products": ["user_created"], "default_custom_image": "posthog-dev-stack"}'
                }
            ),
        ):
            result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert result.use_modal_vm_sandbox is True
        assert result.custom_image_name == "posthog-dev-stack"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "image_status, modal_image_name, image_exists, vm_enabled, input_kwargs, expected_image, expected_reason",
        [
            (SandboxCustomImage.Status.READY, "custom:latest", True, True, {}, "custom:latest", None),
            (SandboxCustomImage.Status.BUILDING, "custom:latest", True, True, {}, "custom:latest", None),
            (SandboxCustomImage.Status.SCANNING, "custom:latest", True, True, {}, "custom:latest", None),
            (SandboxCustomImage.Status.BUILDING, "", True, True, {}, None, "not_ready"),
            (SandboxCustomImage.Status.BUILD_FAILED, "custom:latest", True, True, {}, None, "not_ready"),
            (SandboxCustomImage.Status.READY, "custom:latest", False, True, {}, None, "unavailable"),
            (SandboxCustomImage.Status.READY, "custom:latest", True, False, {}, None, "runtime_not_enabled"),
            (
                SandboxCustomImage.Status.READY,
                "custom:latest",
                True,
                True,
                {"resumed_sandbox_id": "sandbox-live"},
                "custom:latest",
                "stale",
            ),
            (
                SandboxCustomImage.Status.READY,
                "custom:latest",
                False,
                True,
                {"resumed_sandbox_id": "sandbox-live"},
                None,
                "stale",
            ),
            (SandboxCustomImage.Status.READY, "custom:latest", False, True, {"launches_agent": False}, None, "stale"),
        ],
        ids=[
            "ready",
            "rebuilding_serves_last_build",
            "rescanning_serves_last_build",
            "first_build",
            "build_failed",
            "missing",
            "runtime_not_enabled",
            "continuation_keeps_reason_when_image_became_ready",
            "continuation_keeps_reason_when_image_was_deleted",
            "orchestrator_context_keeps_reason",
        ],
    )
    def test_per_run_custom_image_resolution_records_the_fallback_reason(
        self,
        activity_environment,
        test_task,
        image_status,
        modal_image_name,
        image_exists,
        vm_enabled,
        input_kwargs,
        expected_image,
        expected_reason,
    ):
        image = SandboxCustomImage.objects.for_team(test_task.team_id).create(
            team=test_task.team,
            created_by=test_task.created_by,
            name="custom",
            status=image_status,
            modal_image_name=modal_image_name,
        )
        image_id = str(image.id)
        if not image_exists:
            SandboxCustomImage.objects.for_team(test_task.team_id).filter(id=image.id).delete()
        task_run = test_task.create_run(
            extra_state={"custom_image_id": image_id, CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY: "stale"}
        )
        payloads = {MODAL_VM_SANDBOX_FEATURE_FLAG: '{"origin_products": ["user_created"]}'} if vm_enabled else {}

        with patch(ALL_FLAGS_TARGET, return_value=_flags(payloads=payloads)):
            result = async_to_sync(activity_environment.run)(
                get_task_processing_context,
                GetTaskProcessingContextInput(run_id=str(task_run.id), **{"launches_agent": True, **input_kwargs}),
            )

        task_run.refresh_from_db()
        assert result.custom_image_name == expected_image
        assert task_run.state.get(CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY) == expected_reason
        assert result.state.get(CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY) == expected_reason

    @pytest.mark.django_db(transaction=True)
    @override_settings(HOGLAND_API_URL="https://hogland.example", HOGLAND_API_TOKEN="hog-tok")
    def test_hogland_run_drops_modal_vm_allowlist_and_default_image(self, activity_environment, test_task):
        # A run that resolves to hogland must carry use_modal_vm_sandbox and
        # use_modal_network_allowlist as False and custom_image_name as None, so
        # provisioning builds a plain hogland box on the golden instead of a Modal
        # VM_BASE config with the org default image and the provider allowlist. The
        # payload's default_custom_image (applied because the user picked none) must not
        # gate the run onto Modal, and the force-off must land all three Modal-only
        # values at their hogland state.
        task_run = test_task.create_run()
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))

        with patch(
            ALL_FLAGS_TARGET,
            return_value=_flags(
                {HOGLAND_SANDBOX_FEATURE_FLAG: True},
                payloads={
                    MODAL_VM_SANDBOX_FEATURE_FLAG: '{"default_base_origin_products": ["user_created"], "default_custom_image": "posthog-dev-stack"}'
                },
            ),
        ):
            result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert result.sandbox_backend == "hogland"
        assert result.use_modal_vm_sandbox is False
        assert result.use_modal_network_allowlist is False
        assert result.custom_image_name is None

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_exposes_ci_prompt(self, activity_environment, test_task):
        custom_prompt = "Re-run the failed mypy checks and push a fix."
        test_task.ci_prompt = custom_prompt
        test_task.save(update_fields=["ci_prompt"])

        task_run = test_task.create_run()
        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))
        result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        assert result.ci_prompt == custom_prompt

    @pytest.mark.django_db(transaction=True)
    def test_get_task_processing_context_creates_native_pi_session(self, activity_environment, test_task):
        test_task.runtime = Task.Runtime.PI
        test_task.save(update_fields=["runtime"])
        task_run = test_task.create_run()

        input_data = GetTaskProcessingContextInput(run_id=str(task_run.id))
        result = async_to_sync(activity_environment.run)(get_task_processing_context, input_data)

        task_run.refresh_from_db()
        assert task_run.active_task_session is not None
        assert task_run.active_task_session.object_storage_key is None
        assert task_run.active_task_session.team_id == test_task.team_id
        assert result.task_runtime == "pi"
        assert result.runtime_adapter is None
        assert result.provider is None
        assert result.model is None
        assert result.reasoning_effort is None
        assert result.initial_permission_mode is None


@pytest.mark.parametrize(
    "state, custom_image_name, compatible",
    [
        ({"sandbox_template": "autoresearch_base"}, "org-image", False),
        ({"sandbox_template": "autoresearch_base"}, None, True),
        ({"sandbox_template": "default_base"}, "org-image", True),
        ({}, "org-image", True),
    ],
    ids=["template_and_image", "template_only", "default_template_and_image", "image_only"],
)
def test_a_custom_template_cannot_compose_with_a_custom_image(state, custom_image_name, compatible):
    if compatible:
        _require_template_compatible_with_custom_image(state, custom_image_name, run_id="run-1")
    else:
        with pytest.raises(TaskInvalidStateError):
            _require_template_compatible_with_custom_image(state, custom_image_name, run_id="run-1")


_HOGLAND_SETTINGS = {"HOGLAND_API_URL": "https://hogland.example", "HOGLAND_API_TOKEN": "hog-tok"}


class TestResolveSandboxBackend:
    def _resolve(self, **overrides):
        kwargs: dict[str, Any] = {
            "flags": _flags(),
            "run_id": "run-1",
            "state": None,
            "task_runtime": "acp",
            "has_user_custom_image": False,
        }
        kwargs.update(overrides)
        return _resolve_sandbox_backend(**kwargs)

    def _resolve_with_flag(self, flag_enabled, **overrides):
        return self._resolve(flags=_flags({HOGLAND_SANDBOX_FEATURE_FLAG: flag_enabled}), **overrides)

    @override_settings(**_HOGLAND_SETTINGS)
    def test_flag_routes_a_plain_run_to_hogland(self):
        assert self._resolve_with_flag(True) == "hogland"
        assert self._resolve_with_flag(False) == "modal"

    @pytest.mark.parametrize(
        "overrides",
        [
            {"has_user_custom_image": True},
            {"task_runtime": "pi"},
            {"state": {"sandbox_template": "autoresearch_base"}},
        ],
        ids=["user_custom_image", "pi_runtime", "custom_sandbox_template"],
    )
    @override_settings(**_HOGLAND_SETTINGS)
    def test_hard_incapabilities_fall_back_to_modal_even_with_the_flag_on(self, overrides):
        # A real user/environment custom image, the Pi runtime or a non-default sandbox template
        # cannot run on hogland's golden, so they force Modal even with the flag on. The Modal VM-sandbox /
        # network-allowlist preferences and the org default image are deliberately not
        # gated here — a flagged run wins hogland over them (covered by the caller
        # force-off test).
        assert self._resolve_with_flag(True, **overrides) == "modal"

    @override_settings(**_HOGLAND_SETTINGS, CLOUD_DEPLOYMENT="EU")
    def test_eu_stays_on_modal(self):
        assert self._resolve_with_flag(True) == "modal"

    @override_settings(
        HOGLAND_API_URL="https://hogland.example",
        HOGLAND_API_TOKEN=None,
        HOGLAND_API_TOKEN_FILE="/var/run/secrets/hogland.posthog.dev/token",
    )
    def test_token_file_alone_enables_hogland_routing(self):
        assert self._resolve_with_flag(True) == "hogland"

    @override_settings(HOGLAND_API_URL=None, HOGLAND_API_TOKEN=None, HOGLAND_API_TOKEN_FILE=None)
    def test_unconfigured_hogland_stays_on_modal_without_evaluating_the_flag(self):
        assert self._resolve_with_flag(True) == "modal"

    @override_settings(**_HOGLAND_SETTINGS)
    def test_flag_evaluation_failure_fails_closed_to_modal(self):
        assert self._resolve(flags=_failed_flags()) == "modal"

    @pytest.mark.parametrize(
        "override,flag_enabled,expected",
        [
            ("hogland", False, "hogland"),
            ("modal", True, "modal"),
        ],
        ids=["pin_hogland", "pin_modal"],
    )
    @override_settings(**_HOGLAND_SETTINGS)
    def test_state_override_wins_over_the_flag(self, override, flag_enabled, expected):
        assert self._resolve_with_flag(flag_enabled, state={"sandbox_backend": override}) == expected

    @override_settings(**_HOGLAND_SETTINGS, CLOUD_DEPLOYMENT="EU")
    def test_hogland_override_cannot_defeat_the_eu_guard(self):
        # A stale or forged hogland override surviving a cloud resume must not run an
        # EU run on hogland — the capability gates sit ahead of the override.
        assert self._resolve_with_flag(True, state={"sandbox_backend": "hogland"}) == "modal"

    @pytest.mark.parametrize(
        "overrides",
        [
            {"has_user_custom_image": True},
            {"task_runtime": "pi"},
            {"state": {"sandbox_template": "autoresearch_base"}},
        ],
        ids=["user_custom_image", "pi_runtime", "custom_sandbox_template"],
    )
    @override_settings(**_HOGLAND_SETTINGS)
    def test_hogland_override_cannot_defeat_hard_incapabilities(self, overrides):
        # A stale or forged hogland override surviving a cloud resume must not route a
        # user-custom-image, Pi or custom-template run to hogland — the capability gates sit
        # ahead of the override.
        state = {"sandbox_backend": "hogland", **overrides.pop("state", {})}
        assert self._resolve_with_flag(True, state=state, **overrides) == "modal"

    @override_settings(**_HOGLAND_SETTINGS)
    def test_modal_override_still_wins_even_when_hogland_is_available(self):
        # The kill switch must always work.
        assert self._resolve_with_flag(True, state={"sandbox_backend": "modal"}) == "modal"
