from posthog.temporal.oauth import CONTEXT_LAYER_INTERNAL_SCOPE, MCP_READ_SCOPES

from products.tasks.backend.facade.profiles import (
    AgentPolicy,
    DrivePolicy,
    GithubAccess,
    GithubResolution,
    NetworkAccess,
    NetworkPolicy,
    OAuthApp,
    PrAuthorship,
    Read,
    TaskProfile,
    register_task_profiles,
)

# A token holding internal_run:write is minted without task:write and inbox:write, so a dream
# cannot start or steer other tasks. The agent server's run-bound log and status writes need
# only task:read and internal_run:write, and the dream's wiki tools need the context layer scope.
DREAM_MCP_SCOPES = [*MCP_READ_SCOPES, "internal_run:write", CONTEXT_LAYER_INTERNAL_SCOPE]

DREAM = TaskProfile(
    key="context_layer.dream",
    origin_product="context_layer",
    public=False,
    public_options=frozenset(),
    source_kind=None,
    listed=False,
    read_without_channel=Read.CREATOR,
    api_visible=True,
    drive=DrivePolicy.OWNER,
    max_live_per_user=None,
    warm=None,
    runtimes=("acp",),
    sandbox_templates=("default_base",),
    # The dream reads activity anyone can write into, so it reaches only its own API, MCP, gateway and event
    # stream hosts. The API host still accepts any personal key, which a hostname allowlist cannot stop.
    network=NetworkPolicy(levels=(NetworkAccess.CUSTOM,), shared_infrastructure=False),
    inherit_user_defaults=False,
    personal_mcp=False,
    mcp_agent=None,
    mcp_scopes=DREAM_MCP_SCOPES,
    # The dream reads activity anyone can write into, so it gets no third-party tools.
    mcp_store_servers=False,
    mcp_exclude_tools=(),
    oauth_app=OAuthApp.ARRAY,
    github_resolution=GithubResolution.WITH_REPOSITORY,
    github_access=GithubAccess.WRITE,
    user_authorable_prs=False,
    default_pr_authorship=PrAuthorship.BOT,
    create_pr=True,
    finish_tool=False,
    done_on_turn_close=False,
    done_when_pull_requests_close=True,
    idle_minutes=30,
    inactivity_minutes=10,
    tool_call_minutes=None,
    max_wake_minutes=180,
    billing_product="background_agents",
    bills_compute=False,
    max_cost_usd=None,
    task_budget_usd=None,
    finish_in_flight=True,
    agent_policy=AgentPolicy(tool_only=True),
)

PROFILES = (DREAM,)


def register() -> None:
    register_task_profiles(PROFILES)
