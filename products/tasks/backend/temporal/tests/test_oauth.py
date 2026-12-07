from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from posthog.models import OAuthAccessToken, Organization, Team
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User
from posthog.temporal.oauth import RESEARCH_WITHHELD_SCOPES, PosthogMcpScopes, resolve_scopes

from products.tasks.backend.exceptions import TaskInvalidStateError
from products.tasks.backend.facade.profiles import OAuthApp, TaskSource, get_task_profile
from products.tasks.backend.models import INTERACTIVE_SIGNALS_AI_STAGE_BY_ORIGIN, MCPBuiltInAgentKey, Task, TaskRun
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY
from products.tasks.backend.task_profiles import USER
from products.tasks.backend.temporal.oauth import (
    INTERACTIVE_SIGNALS_ORIGIN_PRODUCTS,
    create_oauth_access_token,
    create_oauth_access_token_for_run,
)

SUPPORT_REPLY_PROFILE = get_task_profile("conversations.support_reply")
AUTORESEARCH_TRAINING_SCOPES = get_task_profile("autoresearch.training").mcp_scopes


@pytest.mark.parametrize(
    ("origin_product", "application"),
    [
        (Task.OriginProduct.SIGNALS_SCOUT, "signals"),
        (Task.OriginProduct.SUPPORT_REPLY, "array"),
        (Task.OriginProduct.WORKFLOW, "array"),
    ],
)
@patch("products.tasks.backend.temporal.oauth.is_builtin_agent_enforcement_enabled", return_value=True)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_built_in_agent_origins_use_restricted_oauth_scope(
    mock_create: MagicMock,
    mock_enforcement: MagicMock,
    origin_product: Task.OriginProduct,
    application: str,
) -> None:
    task = MagicMock(
        id="task-id",
        created_by=MagicMock(),
        stored_profile=None,
        team_id=123,
        origin_product=origin_product,
    )

    assert create_oauth_access_token(task) == "token"

    mock_create.assert_called_once_with(
        task.created_by,
        123,
        scopes="read_only",
        application=application,
        sandbox_task_id=task.id,
        include_mcp_builtin_agent_scope=True,
    )


@pytest.mark.parametrize(
    "origin, state",
    [
        (Task.OriginProduct.POSTHOG_AI, {}),
        (Task.OriginProduct.FEATURE_FLAGS, {}),
        (Task.OriginProduct.SIGNAL_REPORT, {"billing_product": "posthog_ai"}),
        (Task.OriginProduct.SIGNALS_SCOUT, {"billing_product": "posthog_ai"}),
    ],
)
@patch("products.tasks.backend.temporal.oauth.is_builtin_agent_enforcement_enabled", return_value=True)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_posthog_ai_task_keeps_member_token_and_posthog_ai_oauth_application(
    mock_create: MagicMock,
    mock_enforcement: MagicMock,
    origin: Task.OriginProduct,
    state: dict[str, str],
) -> None:
    task = MagicMock(
        id="task-id",
        created_by=MagicMock(),
        stored_profile=None,
        team_id=123,
        origin_product=origin,
    )

    assert create_oauth_access_token(task, run_state=state) == "token"

    expected = {"include_mcp_builtin_agent_scope": True} if origin == Task.OriginProduct.SIGNALS_SCOUT else {}
    mock_create.assert_called_once_with(
        task.created_by,
        123,
        scopes="read_only",
        application="posthog_ai",
        sandbox_task_id=task.id,
        **expected,
    )


@pytest.mark.parametrize(
    "origin_product,state,profile_fields,application,restricted",
    [
        (Task.OriginProduct.POSTHOG_AI, {}, {}, "array", False),
        (Task.OriginProduct.SIGNAL_REPORT, {"billing_product": "posthog_ai"}, {}, "posthog_ai", False),
        (
            Task.OriginProduct.USER_CREATED,
            {},
            {"oauth_app": OAuthApp.SIGNALS, "mcp_agent": "support"},
            "signals",
            True,
        ),
    ],
)
@patch("products.tasks.backend.temporal.oauth.is_builtin_agent_enforcement_enabled", return_value=True)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_profiled_task_takes_its_oauth_application_and_agent_scope_from_the_profile(
    mock_create: MagicMock,
    mock_enforcement: MagicMock,
    origin_product: Task.OriginProduct,
    state: dict[str, str],
    profile_fields: dict,
    application: str,
    restricted: bool,
) -> None:
    task = MagicMock(
        id="task-id",
        created_by=MagicMock(),
        team_id=123,
        origin_product=origin_product,
        stored_profile=replace(get_task_profile("business_knowledge"), **profile_fields),
    )

    assert create_oauth_access_token(task, run_state=state) == "token"

    expected = {"include_mcp_builtin_agent_scope": True} if restricted else {}
    mock_create.assert_called_once_with(
        task.created_by,
        123,
        scopes="read_only",
        application=application,
        sandbox_task_id=task.id,
        **expected,
    )


@patch("products.tasks.backend.temporal.oauth.is_builtin_agent_enforcement_enabled", return_value=False)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_built_in_agent_origin_keeps_member_token_until_gateway_flag_rollout(
    mock_create: MagicMock,
    mock_enforcement: MagicMock,
) -> None:
    task = MagicMock(
        id="task-id",
        created_by=MagicMock(),
        stored_profile=None,
        team_id=123,
        origin_product=Task.OriginProduct.SUPPORT_REPLY,
    )

    assert create_oauth_access_token(task) == "token"

    mock_create.assert_called_once_with(
        task.created_by,
        123,
        scopes="read_only",
        application="array",
        sandbox_task_id=task.id,
    )


@pytest.mark.parametrize(
    ("origin_product", "slack_run"),
    [
        (Task.OriginProduct.USER_CREATED, False),
        (Task.OriginProduct.SLACK, True),
    ],
)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_array_task_mints_only_slack_runs_with_the_slack_provenance_marker(
    mock_create: MagicMock, origin_product: Task.OriginProduct, slack_run: bool
) -> None:
    task = MagicMock(
        id="task-id",
        created_by=MagicMock(),
        stored_profile=None,
        team_id=123,
        origin_product=origin_product,
    )

    assert create_oauth_access_token(task) == "token"

    expected: dict[str, object] = {
        "scopes": "read_only",
        "application": "array",
        "sandbox_task_id": task.id,
    }
    if slack_run:
        expected["include_slack_run_scope"] = True
    mock_create.assert_called_once_with(task.created_by, 123, **expected)


# is_interactive_signals_run short-circuits on origin, so an omitted one reads as
# pipeline-started and leaves an interactive-mode run with no ceiling.
def test_every_stamped_origin_is_an_interactive_signals_origin() -> None:
    assert set(INTERACTIVE_SIGNALS_AI_STAGE_BY_ORIGIN) <= set(INTERACTIVE_SIGNALS_ORIGIN_PRODUCTS)


@pytest.mark.parametrize(
    ("origin_product", "internal", "run_state", "application", "interactive"),
    [
        # Inbox CTA: a person creates the task; create_run stamps the interactive `inbox` stage.
        (Task.OriginProduct.SIGNAL_REPORT, False, {"ai_stage": "inbox"}, "signals", True),
        # A bare signal_report task (no report link) gets no stamp and stays interactive.
        (Task.OriginProduct.SIGNAL_REPORT, False, None, "signals", True),
        # Auto-started implementation: the pipeline stamps the run it started.
        (Task.OriginProduct.SIGNAL_REPORT, True, {"ai_stage": "implementation"}, "signals", False),
        # A person starting a second run on that same auto-started task. `internal` still says
        # True because it answers for the task, but this run carries no stage of its own.
        (Task.OriginProduct.SIGNAL_REPORT, True, {"mode": "interactive"}, "signals", True),
        # A forged stage is impossible through the API, but an empty string must not read as one.
        (Task.OriginProduct.SIGNAL_REPORT, True, {"ai_stage": ""}, "signals", True),
        (Task.OriginProduct.SIGNAL_REPORT, True, {"ai_stage": "research"}, "signals", False),
        (Task.OriginProduct.SIGNAL_REPORT, True, {"ai_stage": "custom_agent"}, "signals", False),
        (Task.OriginProduct.SIGNALS_CHAT, False, {"ai_stage": "chat"}, "signals", True),
        (Task.OriginProduct.SIGNALS_CHAT, False, None, "signals", True),
        (Task.OriginProduct.SIGNALS_SCOUT, True, {"ai_stage": "scout"}, "signals", False),
        # The interactive stamp never reaches a scheduled origin, and would not make it interactive.
        (Task.OriginProduct.SIGNALS_SCOUT, True, {"ai_stage": "inbox"}, "signals", False),
        (Task.OriginProduct.USER_CREATED, False, None, "array", False),
    ],
)
@patch("products.tasks.backend.temporal.oauth.is_builtin_agent_enforcement_enabled", return_value=False)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_signals_origins_mint_under_the_signals_app_and_mark_only_user_started_runs(
    mock_create: MagicMock,
    mock_enforcement: MagicMock,
    origin_product: Task.OriginProduct,
    internal: bool,
    run_state: dict | None,
    application: str,
    interactive: bool,
) -> None:
    task = MagicMock(
        id="task-id",
        created_by=MagicMock(),
        stored_profile=None,
        team_id=123,
        origin_product=origin_product,
        internal=internal,
    )

    assert create_oauth_access_token(task, run_state=run_state) == "token"

    expected: dict = {
        "scopes": "read_only",
        "application": application,
        "sandbox_task_id": task.id,
    }
    if interactive:
        expected["include_interactive_run_scope"] = True
    mock_create.assert_called_once_with(task.created_by, 123, **expected)


@pytest.mark.django_db
@patch("products.tasks.backend.temporal.oauth.is_builtin_agent_enforcement_enabled", return_value=False)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_manual_resume_of_pipeline_task_uses_phai_oauth(
    mock_create: MagicMock,
    mock_enforcement: MagicMock,
) -> None:
    organization = Organization.objects.create(name="signals-budget-org")
    team = Team.objects.create(organization=organization, name="signals-budget-team")
    creator = User.objects.create(email="signals-budget-creator@example.com")
    task = Task.objects.create(
        team=team,
        title="Implementation: report",
        created_by=creator,
        origin_product=Task.OriginProduct.SIGNAL_REPORT,
        internal=True,
    )

    first = TaskRun.objects.create(task=task, team=team, state={"ai_stage": "implementation", "mode": "background"})
    token = OAuthAccessToken.objects.create(
        user=creator,
        token="token",
        expires=timezone.now() + timedelta(hours=1),
        scope="task:read",
        sandbox_task_id=task.id,
    )
    create_oauth_access_token_for_run(task, first.state, run_id=first.id)
    assert "include_interactive_run_scope" not in mock_create.call_args.kwargs
    first.refresh_from_db()
    assert first.state["sandbox_oauth_token_ids"] == [str(token.id)]
    second = task.create_run(mode="interactive", extra_state={"resume_from_run_id": str(first.id)})
    assert "sandbox_oauth_token_ids" not in second.state
    token.token = "second-token"
    token.pk = None
    token.save()
    mock_create.return_value = "second-token"
    create_oauth_access_token_for_run(task, second.state, run_id=second.id)
    assert mock_create.call_args.kwargs["application"] == "posthog_ai"
    assert "include_interactive_run_scope" not in mock_create.call_args.kwargs
    second.refresh_from_db()
    assert second.state["sandbox_oauth_token_ids"] == [str(token.id)]


def test_oauth_token_can_disable_task_creator_fallback() -> None:
    task = MagicMock(
        id="task-id",
        created_by=MagicMock(),
        stored_profile=None,
        team_id=123,
        origin_product=Task.OriginProduct.USER_CREATED,
    )

    with pytest.raises(TaskInvalidStateError):
        create_oauth_access_token(task, user=None, allow_task_creator_fallback=False)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("profile_key", "agent_key"),
    [
        ("signals.scout", "scout"),
        ("conversations.support_reply", "support"),
        ("workflow", "workflow"),
    ],
)
def test_server_created_task_persists_trusted_mcp_agent_marker(profile_key: str, agent_key: MCPBuiltInAgentKey) -> None:
    organization = Organization.objects.create(name=f"agent-marker-{agent_key}")
    team = Team.objects.create(organization=organization, name="agent-marker-team")
    creator = User.objects.create(email=f"agent-marker-{agent_key}@example.com")
    owner = User.objects.create(email=f"agent-owner-{agent_key}@example.com")

    profile = get_task_profile(profile_key)
    task = Task.create_without_run(
        team=team,
        title="Agent task",
        description="Run the agent",
        profile=profile,
        source=TaskSource(kind=profile.source_kind, id=str(uuid4())) if profile.source_kind else None,
        user_id=creator.id,
        mcp_builtin_agent_key=agent_key,
        mcp_credential_owner_id=owner.id,
    )

    assert task.state == {"mcp_builtin_agent_key": agent_key, "mcp_credential_owner_id": owner.id}
    assert task.mcp_builtin_agent_key == agent_key
    # The credential owner is its own value, not the task's creator: the run acts as `creator`
    # but may only mount `owner`'s MCP grants.
    assert task.mcp_credential_owner_id == owner.id


@pytest.mark.django_db
def test_reserved_origin_without_matching_server_marker_is_untrusted() -> None:
    organization = Organization.objects.create(name="legacy-agent-marker")
    team = Team.objects.create(organization=organization, name="legacy-agent-marker-team")
    creator = User.objects.create(email="legacy-agent-marker@example.com")
    legacy_task = Task.objects.create(
        team=team,
        created_by=creator,
        title="Legacy",
        description="Untrusted origin",
        origin_product=Task.OriginProduct.SUPPORT_REPLY,
        state={"mcp_credential_owner_id": creator.id},
    )

    assert legacy_task.mcp_builtin_agent_key is None
    # An owner id without the server-stamped agent marker resolves to nothing, so an
    # untrusted task can never borrow that person's grants.
    assert legacy_task.mcp_credential_owner_id is None

    unstamped = Task.create_without_run(
        team=team,
        title="Unstamped",
        description="No agent marker",
        profile=USER,
        user_id=creator.id,
        mcp_credential_owner_id=creator.id,
    )
    assert unstamped.state == {}
    assert unstamped.mcp_credential_owner_id is None

    with pytest.raises(ValueError, match="does not match task origin"):
        Task.create_without_run(
            team=team,
            title="Mismatch",
            description="Mismatched marker",
            profile=SUPPORT_REPLY_PROFILE,
            user_id=creator.id,
            mcp_builtin_agent_key="scout",
        )


@pytest.mark.django_db
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_run_token_fails_closed_for_slack_run_with_unresolvable_actor(mock_create: MagicMock) -> None:
    organization = Organization.objects.create(name="oauth-run-org")
    team = Team.objects.create(organization=organization, name="oauth-run-team")
    creator = User.objects.create(email="oauth-run-creator@example.com")
    task = Task.objects.create(
        team=team,
        title="Investigate thread",
        created_by=creator,
        origin_product=Task.OriginProduct.SLACK,
    )
    state = {"interaction_origin": "slack", "slack_actor_user_id": creator.id + 999_999}

    # A Slack run whose recorded actor can't be validated must never mint the
    # task creator's token.
    with pytest.raises(TaskInvalidStateError):
        create_oauth_access_token_for_run(task, state)
    mock_create.assert_not_called()

    # Non-Slack runs keep the creator fallback.
    assert create_oauth_access_token_for_run(task, {}) == "token"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "task_state,run_state",
    [
        pytest.param({TASK_OWNERSHIP_VERSION_STATE_KEY: "new-owner"}, {}, id="run_from_before_the_handoff"),
        pytest.param({}, {TASK_OWNERSHIP_VERSION_STATE_KEY: 7}, id="run_with_a_malformed_version"),
    ],
)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_run_token_rejects_a_run_of_another_owner(mock_create: MagicMock, task_state: dict, run_state: dict) -> None:
    organization = Organization.objects.create(name="oauth-handoff-org")
    team = Team.objects.create(organization=organization, name="oauth-handoff-team")
    creator = User.objects.create(email="oauth-handoff-creator@example.com")
    task = Task.objects.create(
        team=team,
        title="Transferred task",
        created_by=creator,
        state=task_state,
    )

    with pytest.raises(TaskInvalidStateError):
        create_oauth_access_token_for_run(task, run_state)

    mock_create.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "trial_origin,requested,allowed",
    [
        (False, "signals_scout_experiment", False),
        (False, ["scout_experiment_internal:read"], False),
        (True, "full", True),
    ],
)
@patch("products.tasks.backend.temporal.oauth.is_builtin_agent_enforcement_enabled", return_value=False)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_private_scout_token_requires_trusted_task_and_cannot_be_widened(
    mock_create: MagicMock,
    mock_enforcement: MagicMock,
    test_task: Task,
    trial_origin: bool,
    requested: PosthogMcpScopes,
    allowed: bool,
) -> None:
    if trial_origin:
        test_task.origin_product = Task.OriginProduct.SIGNALS_SCOUT
        test_task.origin_key = "scout-trial:11111111-1111-1111-1111-111111111111"
        test_task.save(update_fields=["origin_product", "origin_key"])
    task_run = test_task.create_run()

    if not allowed:
        with pytest.raises(TaskInvalidStateError, match="no trusted execution context"):
            create_oauth_access_token_for_run(test_task, task_run.state, scopes=requested)
        mock_create.assert_not_called()
        return

    assert create_oauth_access_token_for_run(test_task, task_run.state, scopes=requested) == "token"

    granted = mock_create.call_args.kwargs["scopes"]
    assert granted == "signals_scout_experiment"
    assert mock_create.call_args.kwargs["sandbox_task_id"] == test_task.id
    resolved = set(resolve_scopes(granted))
    assert "llm_gateway:read" not in resolved
    assert {
        "scout_experiment_internal:read",
        "signal_scratchpad_internal:write",
        "signal_scout_report:write",
    } <= resolved
    assert not {"dashboard:write", "notebook:write", "task:write"} & resolved


@pytest.mark.django_db
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_workflow_run_rechecks_owner_active_state_from_the_database(mock_create: MagicMock) -> None:
    from posthog.models import Organization, Team
    from posthog.models.organization import OrganizationMembership
    from posthog.models.user import User

    organization = Organization.objects.create(name="wf-fresh-org")
    team = Team.objects.create(organization=organization, name="wf-fresh-team")
    owner = User.objects.create(email="wf-fresh-owner@example.com")
    OrganizationMembership.objects.create(organization=organization, user=owner)
    task = Task.objects.create(
        team=team, title="Workflow run", created_by=owner, origin_product=Task.OriginProduct.WORKFLOW
    )
    state: dict = {}

    # Deactivate directly in the DB; `task.created_by` stays cached as active. The mint must re-read
    # the row, not trust the stale in-memory `is_active`.
    User.objects.filter(id=owner.id).update(is_active=False)

    with pytest.raises(TaskInvalidStateError):
        create_oauth_access_token_for_run(task, state)
    mock_create.assert_not_called()


@pytest.mark.parametrize("adapter", ["claude", "codex"])
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_subscription_run_withholds_the_gateway_scope(mock_create: MagicMock, adapter: str) -> None:
    task = MagicMock(
        id="task-id",
        created_by=MagicMock(),
        stored_profile=None,
        team_id=123,
        origin_product=Task.OriginProduct.USER_CREATED,
    )

    create_oauth_access_token(task, run_state={f"{adapter}_model_access": "own-subscription"})

    assert mock_create.call_args.kwargs["withhold_scopes"] == ["llm_gateway:read"]


@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_gateway_billed_run_keeps_the_gateway_scope(mock_create: MagicMock) -> None:
    task = MagicMock(
        id="task-id",
        created_by=MagicMock(),
        stored_profile=None,
        team_id=123,
        origin_product=Task.OriginProduct.USER_CREATED,
    )

    create_oauth_access_token(task, run_state={"codex_model_access": "posthog-gateway"})

    assert "withhold_scopes" not in mock_create.call_args.kwargs


@pytest.mark.django_db
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_workflow_run_fails_closed_when_owner_is_not_a_current_org_member(mock_create: MagicMock) -> None:
    from posthog.models.organization import OrganizationMembership

    organization = Organization.objects.create(name="wf-cred-org")
    team = Team.objects.create(organization=organization, name="wf-cred-team")
    owner = User.objects.create(email="wf-owner-cred@example.com")
    task = Task.objects.create(
        team=team, title="Workflow run", created_by=owner, origin_product=Task.OriginProduct.WORKFLOW
    )

    # An owner offboarded after task creation must not mint credentials for a later run of it.
    with pytest.raises(TaskInvalidStateError):
        create_oauth_access_token_for_run(task, {})
    mock_create.assert_not_called()

    OrganizationMembership.objects.create(organization=organization, user=owner)
    assert create_oauth_access_token_for_run(task, {}) == "token"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("requested", "snapshot"),
    [
        ("full", "read_only"),
        ("read_only", "full"),
        # A snapshotted scout posture is a dict rather than a preset string. Skipping it would
        # drop the snapshot leg of the intersection and grant the request in full.
        ("full", {"preset": "signals_scout", "extra_write_scopes": ["dashboard:write"]}),
    ],
)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_workflow_run_scopes_never_exceed_request_or_snapshot(
    mock_create: MagicMock, requested: PosthogMcpScopes, snapshot: PosthogMcpScopes
) -> None:
    from posthog.models.organization import OrganizationMembership

    organization = Organization.objects.create(name="wf-scope-org")
    team = Team.objects.create(organization=organization, name="wf-scope-team")
    owner = User.objects.create(email="wf-scope-owner@example.com")
    OrganizationMembership.objects.create(organization=organization, user=owner)
    task = Task.objects.create(
        team=team, title="Workflow run", created_by=owner, origin_product=Task.OriginProduct.WORKFLOW
    )
    state = {"config_snapshot": {"connectors": {"posthog_mcp_scopes": snapshot}}}

    create_oauth_access_token_for_run(task, state, scopes=requested)

    granted = set(mock_create.call_args.kwargs["scopes"])
    # Whichever side is narrower wins: a teammate rerun requesting full cannot exceed the
    # workflow's snapshot, and a narrow request is never widened to the snapshot.
    assert granted <= set(resolve_scopes(requested, include_internal_scopes=True))
    assert granted <= set(resolve_scopes(snapshot, include_internal_scopes=True))


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("origin_product", "dispatched", "requested", "run_bound_write"),
    [
        (Task.OriginProduct.SIGNAL_REPORT, "signals_assessment", None, True),
        (Task.OriginProduct.SIGNAL_REPORT, "signals_assessment", "signals_assessment", False),
        (Task.OriginProduct.AUTORESEARCH, AUTORESEARCH_TRAINING_SCOPES, None, True),
        (Task.OriginProduct.AUTORESEARCH, AUTORESEARCH_TRAINING_SCOPES, AUTORESEARCH_TRAINING_SCOPES, True),
    ],
)
def test_runtime_token_cannot_regain_general_writes(
    test_task: Task,
    origin_product: str,
    dispatched: PosthogMcpScopes,
    requested: PosthogMcpScopes | None,
    run_bound_write: bool,
) -> None:
    test_task.origin_product = origin_product
    test_task.internal = True
    test_task.save(update_fields=["origin_product", "internal"])
    run = TaskRun.objects.create(
        task=test_task,
        team=test_task.team,
        state={"pending_dispatch": {"posthog_mcp_scopes": dispatched}},
    )

    raw = create_oauth_access_token_for_run(test_task, run.state, scopes=requested, run_id=run.id)

    token = OAuthAccessToken.objects.get(token=raw)
    scopes = set(token.scope.split())
    assert not scopes & RESEARCH_WITHHELD_SCOPES
    assert ("internal_run:write" in scopes) is run_bound_write
    assert "task:read" in scopes
    assert "query:read" in scopes
    assert token.sandbox_task_id == test_task.id
    run.refresh_from_db()
    assert str(token.id) in run.state["sandbox_oauth_token_ids"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("origin_product", "state", "requested", "granted"),
    [
        (Task.OriginProduct.SIGNALS_SCOUT_SUGGESTIONS, {"pending_dispatch": {"posthog_mcp_scopes": []}}, None, []),
        (Task.OriginProduct.SPACE_SETUP, {"pending_dispatch": {"posthog_mcp_scopes": "full"}}, None, "full"),
        (
            Task.OriginProduct.SPACE_SETUP,
            {"pending_dispatch": {"posthog_mcp_scopes": ["canvas:write", "task:read"]}},
            None,
            ["canvas:write", "task:read"],
        ),
        (
            Task.OriginProduct.SPACE_SETUP,
            {"pending_dispatch": {"posthog_mcp_scopes": "not-a-preset"}},
            None,
            "read_only",
        ),
        (
            Task.OriginProduct.SPACE_SETUP,
            {"pending_dispatch": {"posthog_mcp_scopes": ["canvas:write", None]}},
            None,
            "read_only",
        ),
        (
            Task.OriginProduct.SPACE_SETUP,
            {"pending_dispatch": {"posthog_mcp_scopes": "full"}},
            "read_only",
            "read_only",
        ),
        # No recorded dispatch: the run-source policy dispatch itself applies.
        (Task.OriginProduct.USER_CREATED, {}, None, "full"),
        (Task.OriginProduct.USER_CREATED, {"run_source": "agent"}, None, "read_only"),
        (Task.OriginProduct.LOOP, {}, None, "read_only"),
        (Task.OriginProduct.SIGNALS_SCOUT, {}, None, "signals_scout_reports"),
        (
            Task.OriginProduct.SIGNAL_REPORT,
            {"pending_dispatch": {"posthog_mcp_scopes": "signals_research"}},
            None,
            [*resolve_scopes("signals_research"), *RESEARCH_WITHHELD_SCOPES],
        ),
        (
            Task.OriginProduct.SIGNAL_REPORT,
            {"pending_dispatch": {"posthog_mcp_scopes": "signals_research"}},
            "signals_research",
            "signals_research",
        ),
        (
            Task.OriginProduct.SIGNAL_REPORT,
            {"pending_dispatch": {"posthog_mcp_scopes": "signals_assessment"}},
            None,
            [*resolve_scopes("signals_assessment"), "internal_run:write"],
        ),
        (
            Task.OriginProduct.SIGNAL_REPORT,
            {"pending_dispatch": {"posthog_mcp_scopes": "signals_assessment"}},
            "signals_assessment",
            "signals_assessment",
        ),
    ],
)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_run_token_defaults_to_the_dispatched_scopes(
    mock_create: MagicMock,
    origin_product: str,
    state: dict,
    requested: PosthogMcpScopes | None,
    granted: PosthogMcpScopes,
) -> None:
    organization = Organization.objects.create(name="dispatch-scope-org")
    team = Team.objects.create(organization=organization, name="dispatch-scope-team")
    owner = User.objects.create(email="dispatch-scope-owner@example.com")
    OrganizationMembership.objects.create(organization=organization, user=owner)
    task = Task.objects.create(team=team, title="Run", created_by=owner, origin_product=origin_product)

    if requested is None:
        create_oauth_access_token_for_run(task, state)
    else:
        create_oauth_access_token_for_run(task, state, scopes=requested)

    assert mock_create.call_args.kwargs["scopes"] == granted


@pytest.mark.parametrize(
    ("profile_key", "allowed"),
    [
        (None, False),
        ("business_knowledge", False),
        ("hogs", True),
    ],
)
@patch("products.tasks.backend.temporal.oauth._create_oauth_access_token_for_user", return_value="token")
def test_only_hogs_profile_receives_reserved_scout_scopes(
    mock_create: MagicMock, profile_key: str | None, allowed: bool
) -> None:
    task = MagicMock(
        id="task-id",
        team_id=123,
        origin_product="hogs",
        stored_profile=get_task_profile(profile_key) if profile_key else None,
    )
    grants = ["hogs_scout:read", "hogs_scout:write", "hogs_task:write"]
    create_oauth_access_token(task, scopes=grants)
    withheld = mock_create.call_args.kwargs.get("withhold_scopes", [])
    assert set(grants).intersection(withheld) == (set() if allowed else set(grants))
