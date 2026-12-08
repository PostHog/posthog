from dataclasses import replace
from json import dumps
from pathlib import Path

from posthog.temporal.oauth import resolve_scopes

from products.hogs.backend.budget import task_budget_refusal
from products.hogs.backend.github import linked_repositories, proposal_repository
from products.hogs.backend.topic_domain.rules import (
    POSTHOG_ACCESS_PREFIX,
    POSTHOG_WRITE_AREAS,
    allows_all_posthog_changes,
    compatible_rules,
    effective_permission_value,
    enforced_action,
)
from products.tasks.backend.facade.profiles import (
    DrivePolicy,
    GithubAccess,
    GithubResolution,
    NetworkAccess,
    NetworkPolicy,
    OAuthApp,
    PrAuthorship,
    Read,
    TaskProfile,
    register_profile_repositories,
    register_task_profiles,
)
from products.tasks.backend.facade.task_run_signals import register_task_run_start_guard


def agent_instructions() -> str:
    # Use the product skill as the source of instructions for every Hogs task.
    skill = Path(__file__).resolve().parents[1] / "skills/working-with-hogs/SKILL.md"
    return skill.read_text().split("---", 2)[2].strip()


RULE_DECISIONS = {"Allow": "Allow", "Ask": "Ask the person first", "Deny": "Deny"}
START_ASK_DECISION = "Call hogs-task-start at once without asking; Hogs holds the task for the person's approval"


def rule_instructions(state: dict, *, include_posthog: bool = True, allow_once: str | None = None) -> str:
    effective = {}
    for rule in compatible_rules(state):
        kind = next(iter(rule["effect"].values()))
        if enforced_action(kind) and not kind.startswith(POSTHOG_ACCESS_PREFIX):
            effective[kind] = rule["text"]
    lines = []
    for kind, text in effective.items():
        effect = effective_permission_value(state, kind)
        decision = START_ASK_DECISION if (effect, kind) == ("Ask", "start-follow-up") else RULE_DECISIONS[effect]
        lines.append(f"- {decision}, action kind `{kind}`: {text}")
    if include_posthog:
        lines += [
            f"- {label}: {_run_permission(state, area, allow_once)}" for area, (label, _) in POSTHOG_WRITE_AREAS.items()
        ]
        lines.append(
            (
                f"The person allowed {POSTHOG_WRITE_AREAS[allow_once][0].lower()} for this run only. "
                if allow_once
                else "Use effective_value when reading PostHog permissions. "
            )
            + "For Allow, continue the requested change. For Ask, use the access request tool and say you asked "
            "only if it confirms the request. For Deny, leave the change alone."
        )
    return (
        "Current permissions for this Hog:\n" + "\n".join(lines) if lines else "This Hog uses the default permissions."
    )


def routine_model_instructions(model: str, effort: str | None) -> str:
    choice = {"model": model, **({"reasoning_effort": effort} if effort else {})}
    return f"For each Create AI task step you set up in a routine, save inputs.model.value as {dumps(choice)}."


HOGS_READ_SCOPES = [
    "user:read",
    "query:read",
    "insight:read",
    "hogs:read",
    "inbox:read",
    "signal_scout:read",
    "hogs_scout:read",
    "feature_flag:read",
]

HOGS_MCP_SCOPES = list(
    dict.fromkeys(
        [
            *(scope for scope in resolve_scopes("full") if scope != "project:write"),
            *HOGS_READ_SCOPES,
            "hogs_scout:write",
            "hogs_task:write",
        ]
    )
)

OWN_WORK_SCOPES = frozenset({"insight:write", "hog_flow:write", "hogs_scout:write", "hogs_task:write"})


def _run_permission(state: dict, area: str, allow_once: str | None) -> str:
    value = effective_permission_value(state, f"{POSTHOG_ACCESS_PREFIX}{area}")
    return "Allow" if area == allow_once and value == "Ask" else value


def run_scopes(
    state: dict,
    profile: TaskProfile,
    *,
    excluded: frozenset[str] | set[str] = frozenset(),
    allow_once: str | None = None,
) -> list[str]:
    available = [scope for scope in resolve_scopes(profile.mcp_scopes) if scope not in excluded]
    write_permissions = {
        scope: _run_permission(state, area, allow_once)
        for area, (_, scopes) in POSTHOG_WRITE_AREAS.items()
        for scope in scopes
    }
    if allows_all_posthog_changes(state):
        return [scope for scope in available if write_permissions.get(scope) != "Deny"]
    return [
        scope
        for scope in available
        if scope.endswith(":read") or scope in OWN_WORK_SCOPES or write_permissions.get(scope) == "Allow"
    ]


GITHUB_DOMAINS = ("github.com", "api.github.com")

HOGS = TaskProfile(
    key="hogs",
    origin_product="hogs",
    public=False,
    public_options=frozenset(),
    source_kind=None,
    listed=False,
    read_without_channel=Read.CREATOR,
    api_visible=True,
    drive=DrivePolicy.OWNER,
    max_live_per_user=5,
    warm=None,
    runtimes=("acp",),
    sandbox_templates=("default_base",),
    network=NetworkPolicy(levels=(NetworkAccess.CUSTOM,), allowed_domains=GITHUB_DOMAINS),
    inherit_user_defaults=False,
    personal_mcp=False,
    mcp_agent=None,
    mcp_scopes=HOGS_MCP_SCOPES,
    mcp_store_servers=False,
    mcp_exclude_tools=(),
    oauth_app=OAuthApp.ARRAY,
    github_resolution=GithubResolution.ALWAYS,
    github_access=GithubAccess.READ,
    user_authorable_prs=False,
    default_pr_authorship=PrAuthorship.BOT,
    create_pr=False,
    finish_tool=False,
    done_on_turn_close=False,
    done_when_pull_requests_close=False,
    idle_minutes=30,
    inactivity_minutes=10,
    tool_call_minutes=None,
    max_wake_minutes=180,
    billing_product="posthog_code",
    bills_compute=True,
    max_cost_usd=None,
    task_budget_usd=None,
    finish_in_flight=True,
    require_mcp_installation_selection=True,
)

HOGS_CHAT = replace(
    HOGS,
    key="hogs.chat",
    network=NetworkPolicy(levels=(NetworkAccess.CUSTOM,)),
    github_resolution=GithubResolution.NEVER,
    github_access=GithubAccess.NONE,
)

CONNECTED_CHAT_SCOPES = [
    *(scope for scope in HOGS_MCP_SCOPES if scope.endswith(":read")),
    "insight:write",
    "hog_flow:write",
    "hogs_scout:write",
    "hogs_task:write",
]

HOGS_CONNECTED_CHAT = replace(
    HOGS_CHAT,
    key="hogs.connected-chat",
    personal_mcp=True,
    mcp_store_servers=True,
    default_mcp_scopes=CONNECTED_CHAT_SCOPES,
)
HOGS_PERSON_BOARD = replace(HOGS, key="hogs.person-board", personal_mcp=True, mcp_store_servers=True)

HOGS_BUILD = replace(
    HOGS,
    key="hogs.build",
    network=NetworkPolicy(levels=(NetworkAccess.FULL,)),
    github_resolution=GithubResolution.WITH_REPOSITORY,
    github_access=GithubAccess.WRITE,
    create_pr=True,
    restrict_github_workflow_changes=True,
)

PROFILES = (HOGS, HOGS_CHAT, HOGS_CONNECTED_CHAT, HOGS_PERSON_BOARD, HOGS_BUILD)


def register() -> None:
    register_task_profiles(PROFILES)
    register_task_run_start_guard(task_budget_refusal, name="hogs_weekly_budget")
    register_profile_repositories(HOGS.key, linked_repositories)
    register_profile_repositories(HOGS_PERSON_BOARD.key, linked_repositories)
    register_profile_repositories(HOGS_BUILD.key, proposal_repository)
