from dataclasses import replace

from products.tasks.backend.facade.profiles import (
    AgentPolicy,
    DrivePolicy,
    EndsRun,
    GithubAccess,
    GithubResolution,
    NetworkAccess,
    NetworkPolicy,
    OAuthApp,
    PrAuthorship,
    Read,
    SourceKind,
    TaskProfile,
    WarmPolicy,
    WarmQuota,
    register_task_profiles,
)

PUBLIC_RUN_OPTIONS = frozenset(
    {
        "runtime",
        "adapter",
        "model",
        "reasoning_effort",
        "repositories",
        "output_schema",
        "permission_mode",
        "auto_publish",
    }
)
PREWARM_SANDBOX_FLAG = "tasks-prewarm-sandbox"

_BASE = TaskProfile(
    key="tasks.base",
    origin_product="",
    public=False,
    public_options=frozenset(),
    source_kind=None,
    listed=True,
    read_without_channel=Read.CREATOR,
    api_visible=True,
    drive=DrivePolicy.OWNER,
    max_live_per_user=None,
    warm=None,
    runtimes=("acp",),
    sandbox_templates=("default_base",),
    network=NetworkPolicy(levels=(NetworkAccess.FULL,)),
    inherit_user_defaults=True,
    personal_mcp=True,
    mcp_agent=None,
    mcp_scopes="full",
    mcp_store_servers=True,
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
    billing_product="posthog_code",
    bills_compute=False,
    max_cost_usd=None,
    task_budget_usd=None,
    finish_in_flight=True,
)

_PUBLIC = replace(_BASE, public=True, public_options=PUBLIC_RUN_OPTIONS)

USER = replace(
    _PUBLIC,
    key="user",
    origin_product="user_created",
    runtimes=("acp", "pi"),
    network=NetworkPolicy(levels=(NetworkAccess.FULL, NetworkAccess.TRUSTED, NetworkAccess.CUSTOM)),
    warm=WarmPolicy(quota=WarmQuota.NONE, per_user_cap=10, per_org_cap=100, feature_flag=PREWARM_SANDBOX_FLAG),
    github_resolution=GithubResolution.ALWAYS,
    user_authorable_prs=True,
    default_pr_authorship=PrAuthorship.USER,
    idle_minutes=60,
    max_wake_minutes=None,
    bills_compute=True,
    done_when_pull_requests_close=False,
    agent_policy=AgentPolicy(pr_thread_link=True),
)

TRUSTED_NETWORK = NetworkPolicy(levels=(NetworkAccess.TRUSTED,))

WIZARD_ALLOWED_DOMAINS = (
    "repo.maven.apache.org",
    "dl.google.com",
    "maven.google.com",
    "plugins.gradle.org",
    "plugins-artifacts.gradle.org",
    "downloads.gradle.org",
    "index.crates.io",
    "repo.hex.pm",
    "builds.hex.pm",
    "mcp.svelte.dev",
    "release-assets.githubusercontent.com",
)

MCP_ANALYTICS = replace(_PUBLIC, key="mcp_analytics", origin_product="mcp_analytics", network=TRUSTED_NETWORK)
LOOP = replace(_BASE, key="loop", origin_product="loop", mcp_scopes="read_only")

HOGDESK = replace(
    _PUBLIC,
    key="hogdesk",
    origin_product="hogdesk",
    read_without_channel=Read.TEAM,
    drive=DrivePolicy.AUDIENCE,
    network=NetworkPolicy(levels=(NetworkAccess.FULL,)),
)

WIZARD = replace(
    _BASE,
    key="wizard",
    origin_product="onboarding",
    read_without_channel=Read.TEAM,
    drive=DrivePolicy.AUDIENCE,
    mcp_scopes="read_only",
    billing_product="onboarding",
    network=NetworkPolicy(
        levels=(NetworkAccess.CUSTOM,), allowed_domains=WIZARD_ALLOWED_DOMAINS, include_default_domains=True
    ),
)

SPACE_SETUP = replace(
    _BASE,
    key="space_setup",
    origin_product="space_setup",
    network=TRUSTED_NETWORK,
    idle_minutes=60,
    max_wake_minutes=None,
    bills_compute=True,
)

IMAGE_BUILDER = replace(
    _BASE,
    key="image_builder",
    origin_product="image_builder",
    network=NetworkPolicy(levels=(NetworkAccess.FULL,)),
    github_resolution=GithubResolution.ALWAYS,
    idle_minutes=60,
    max_wake_minutes=None,
)

TASK_ANALYSIS = replace(
    _BASE,
    key="task_analysis",
    origin_product="task_analysis",
    network=TRUSTED_NETWORK,
    listed=False,
    inherit_user_defaults=False,
    personal_mcp=False,
    mcp_scopes="read_only",
    billing_product="background_agents",
    agent_policy=AgentPolicy(report_activity_tool=True),
)

WORKFLOW = replace(
    _BASE,
    key="workflow",
    origin_product="workflow",
    source_kind=SourceKind.HOG_FLOW,
    read_without_channel=Read.TEAM,
    drive=DrivePolicy.AUDIENCE,
    mcp_agent="workflow",
    # Trusted unless the step picks a cloud environment, which can widen it as far as full.
    network=NetworkPolicy(
        levels=(NetworkAccess.TRUSTED, NetworkAccess.CUSTOM, NetworkAccess.FULL),
        picked_environment_network_only=True,
    ),
    billing_product="workflows",
    agent_policy=AgentPolicy(ends_run=EndsRun.ON_REQUEST, finish_report_required=True),
)

PROFILES = (
    USER,
    MCP_ANALYTICS,
    LOOP,
    HOGDESK,
    WIZARD,
    SPACE_SETUP,
    IMAGE_BUILDER,
    TASK_ANALYSIS,
    WORKFLOW,
)


def register() -> None:
    register_task_profiles(PROFILES)
