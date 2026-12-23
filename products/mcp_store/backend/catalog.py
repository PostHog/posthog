"""The curated MCP server catalog, as code.

Each entry here becomes (or updates) an ``MCPServerTemplate`` row via the
``sync_mcp_server_templates`` management command, which runs on app startup in every
environment — adding a server to the store is a PR to this file, not a data migration.

The catalog owns a template's *content* (name, description, category, icon_domain,
docs_url, auth_type, and any existing instance credential source). Operational
state — ``is_active`` after creation, and the ``oauth_credentials`` an operator
provisions for other servers without Dynamic Client Registration — lives on the row. See
``catalog_sync.py`` for the exact semantics, including the probe-gated activation
of newly created entries.

REVIEWERS: merging an entry here is a vendor-trust decision, not data entry. Once
merged, the sync runs in every environment on the next deploy and — if the probe
passes — activates the server, making it installable by every tenant and reachable
by their LLM agents. The probe only verifies the server is alive, speaks MCP, and
matches the declared auth model; it CANNOT verify that the url belongs to the named
vendor — a malicious endpoint passes it trivially. PR review of this file is the
vendor-identity check: confirm the url is the vendor's officially documented MCP
endpoint before approving. This file is CODEOWNERS-gated for that reason.
"""

from posthog.dataclasses import frozen

from .oauth_credentials import OAuthCredentialsSource


@frozen
class CatalogEntry:
    name: str
    url: str
    description: str
    auth_type: str  # "oauth" | "api_key" — must match AUTH_TYPE_CHOICES on the model
    category: str  # one of CATEGORY_CHOICES on the model
    icon_domain: str  # the vendor's brand domain, rendered via the logo.dev proxy
    docs_url: str = ""
    oauth_scope_allowlist: tuple[str, ...] | None = None
    oauth_credentials_source: OAuthCredentialsSource | None = None
    disabled: bool = False


MCP_SERVER_CATALOG: list[CatalogEntry] = [
    CatalogEntry(
        name="Atlassian",
        url="https://mcp.atlassian.com/v1/mcp",
        description="Integrate with Atlassian products like Jira and Confluence.",
        auth_type="oauth",
        category="productivity",
        icon_domain="atlassian.com",
    ),
    CatalogEntry(
        name="Box",
        url="https://mcp.box.com",
        description="Search and manage Box content with Box AI-powered Q&A and extraction.",
        auth_type="oauth",
        category="data",
        icon_domain="box.com",
    ),
    CatalogEntry(
        name="Browserbase",
        url="https://mcp.browserbase.com/mcp",
        description="Run cloud browser automation, screenshots, and page extraction.",
        auth_type="api_key",
        category="dev",
        icon_domain="browserbase.com",
    ),
    CatalogEntry(
        name="Browserless",
        url="https://mcp.browserless.io/mcp",
        description="Run cloud headless browsers for automation, scraping, screenshots, PDFs, and interactive sessions.",
        auth_type="oauth",
        category="dev",
        icon_domain="browserless.io",
        docs_url="https://docs.browserless.io/mcp/browserless-mcp-server/setup",
    ),
    CatalogEntry(
        name="Calendly",
        url="https://mcp.calendly.com",
        description="Schedule meetings, manage availability, and share booking links.",
        auth_type="oauth",
        category="productivity",
        icon_domain="calendly.com",
        docs_url="https://developer.calendly.com/calendly-mcp-server",
    ),
    CatalogEntry(
        name="Circle",
        url="https://api.circle.com/v1/codegen/mcp",
        description="Build on Circle stablecoin, wallet, and payment infrastructure.",
        auth_type="api_key",
        category="dev",
        icon_domain="circle.com",
    ),
    CatalogEntry(
        name="Clerk",
        url="https://mcp.clerk.com/mcp",
        description="Retrieve Clerk authentication setup guides and SDK context.",
        auth_type="api_key",
        category="dev",
        icon_domain="clerk.com",
    ),
    CatalogEntry(
        name="ClickHouse",
        url="https://mcp.clickhouse.cloud/mcp",
        description="Query ClickHouse Cloud databases, schemas, and analytics.",
        auth_type="oauth",
        category="infra",
        icon_domain="clickhouse.com",
    ),
    CatalogEntry(
        name="Cloudflare",
        url="https://mcp.cloudflare.com/mcp",
        description="Manage Cloudflare Workers, Durable Objects, and platform resources.",
        auth_type="oauth",
        category="infra",
        icon_domain="cloudflare.com",
    ),
    CatalogEntry(
        name="Context7",
        url="https://mcp.context7.com/mcp",
        description="Retrieve up-to-date developer documentation for libraries and frameworks.",
        auth_type="api_key",
        category="productivity",
        icon_domain="context7.com",
    ),
    CatalogEntry(
        name="Datadog (EU)",
        url="https://mcp.datadoghq.eu/v1/mcp",
        description="Query Datadog logs, metrics, traces, and dashboards in the EU region.",
        auth_type="oauth",
        category="data",
        icon_domain="datadoghq.com",
        docs_url="https://docs.datadoghq.com/mcp_server/setup/?site=eu",
    ),
    CatalogEntry(
        name="Datadog (US)",
        url="https://mcp.datadoghq.com/api/unstable/mcp-server/mcp",
        description="Query Datadog logs, metrics, traces, and dashboards in the US region.",
        auth_type="oauth",
        category="data",
        icon_domain="datadoghq.com",
        docs_url="https://docs.datadoghq.com/mcp_server/setup/?site=us",
    ),
    CatalogEntry(
        name="dbt Labs",
        url="https://cloud.getdbt.com/api/ai/v1/mcp/",
        description="Work with dbt data modeling, transformations, and project workflows.",
        auth_type="oauth",
        category="data",
        icon_domain="getdbt.com",
    ),
    CatalogEntry(
        name="Figma",
        url="https://mcp.figma.com/mcp",
        description="Work with Figma design files, dev handoff, and design-to-code context.",
        auth_type="oauth",
        category="design",
        icon_domain="figma.com",
        # Figma accepts OAuth clients only from its own MCP catalog allowlist, and PostHog
        # is not on it. The registration endpoint answers 403, so no install reaches
        # Figma's consent screen. https://www.figma.com/mcp-catalog/
        disabled=True,
    ),
    CatalogEntry(
        name="Firetiger",
        url="https://api.cloud.firetiger.com/mcp/v1",
        description="Run Firetiger telemetry queries, investigations, and observability automation.",
        auth_type="oauth",
        category="dev",
        icon_domain="firetiger.com",
        # As of November 2026, the MCP host does not resolve in DNS, so no install can reach the server.
        disabled=True,
    ),
    CatalogEntry(
        name="GitLab",
        url="https://gitlab.com/api/v4/mcp",
        description="Manage GitLab issues, merge requests, pipelines, and repos.",
        auth_type="oauth",
        category="dev",
        icon_domain="gitlab.com",
    ),
    CatalogEntry(
        name="Granola",
        url="https://mcp.granola.ai/mcp",
        description="Search Granola meeting notes, transcripts, and meeting insights.",
        auth_type="oauth",
        category="dev",
        icon_domain="granola.ai",
    ),
    CatalogEntry(
        name="Hex",
        url="https://app.hex.tech/mcp",
        description="Search Hex workspaces, notebooks, and data analysis collaboration.",
        auth_type="oauth",
        category="data",
        icon_domain="hex.tech",
    ),
    CatalogEntry(
        name="HubSpot",
        url="https://mcp.hubspot.com",
        description="Manage HubSpot contacts, companies, and deals.",
        auth_type="oauth",
        category="business",
        icon_domain="hubspot.com",
    ),
    CatalogEntry(
        name="LaunchDarkly AI Configs",
        url="https://mcp.launchdarkly.com/mcp/aiconfigs",
        description="Manage LaunchDarkly AI Configs for prompts, models, and runtime AI settings.",
        auth_type="oauth",
        category="dev",
        icon_domain="launchdarkly.com",
    ),
    CatalogEntry(
        name="LaunchDarkly Feature Management",
        url="https://mcp.launchdarkly.com/mcp/fm",
        description="Manage LaunchDarkly feature flags and release controls.",
        auth_type="oauth",
        category="data",
        icon_domain="launchdarkly.com",
    ),
    CatalogEntry(
        name="LaunchDarkly Observability",
        url="https://mcp.launchdarkly.com/mcp/observability",
        description="Explore LaunchDarkly observability errors, sessions, logs, and traces.",
        auth_type="oauth",
        category="dev",
        icon_domain="launchdarkly.com",
    ),
    CatalogEntry(
        name="Linear",
        url="https://mcp.linear.app/mcp",
        description="Manage Linear issues, projects, teams, and workflows.",
        auth_type="oauth",
        category="productivity",
        icon_domain="linear.app",
    ),
    CatalogEntry(
        name="Mem0",
        url="https://mcp.mem0.ai/mcp/",
        description="Save, search, and update AI agent memories with Mem0.",
        auth_type="oauth",
        category="dev",
        icon_domain="mem0.ai",
    ),
    CatalogEntry(
        name="Neon",
        url="https://mcp.neon.tech/mcp",
        description="Manage Neon serverless Postgres projects, branches, and databases.",
        auth_type="oauth",
        category="infra",
        icon_domain="neon.tech",
    ),
    CatalogEntry(
        name="Notion",
        url="https://mcp.notion.com/mcp",
        description="Search and manage Notion pages, databases, and knowledge base content.",
        auth_type="oauth",
        category="productivity",
        icon_domain="notion.com",
    ),
    CatalogEntry(
        name="PagerDuty (EU)",
        url="https://mcp.eu.pagerduty.com/mcp",
        description="Manage PagerDuty incidents, services, schedules, and on-call rotations in the EU region.",
        auth_type="oauth",
        category="productivity",
        icon_domain="pagerduty.com",
    ),
    CatalogEntry(
        name="PagerDuty (US)",
        url="https://mcp.pagerduty.com/mcp",
        description="Manage PagerDuty incidents, services, schedules, and on-call rotations in the US region.",
        auth_type="oauth",
        category="productivity",
        icon_domain="pagerduty.com",
    ),
    CatalogEntry(
        name="PlanetScale",
        url="https://mcp.pscale.dev/mcp/planetscale",
        description="Manage PlanetScale databases, branches, schemas, and insights.",
        auth_type="oauth",
        category="infra",
        icon_domain="planetscale.com",
    ),
    CatalogEntry(
        name="Prisma",
        url="https://mcp.prisma.io/mcp",
        description="Manage Prisma Postgres databases and ORM workflows.",
        auth_type="oauth",
        category="infra",
        icon_domain="prisma.io",
    ),
    CatalogEntry(
        name="Render",
        url="https://mcp.render.com/mcp",
        description="Deploy, debug, and monitor applications on Render.",
        auth_type="api_key",
        category="dev",
        icon_domain="render.com",
    ),
    CatalogEntry(
        name="Sanity",
        url="https://mcp.sanity.io",
        description="Work with Sanity content studio, schemas, and structured content.",
        auth_type="oauth",
        category="dev",
        icon_domain="sanity.io",
    ),
    CatalogEntry(
        name="Semgrep",
        url="https://mcp.semgrep.ai/mcp",
        description="Run Semgrep static analysis and security scans.",
        auth_type="oauth",
        category="dev",
        icon_domain="semgrep.dev",
    ),
    CatalogEntry(
        name="Sentry",
        url="https://mcp.sentry.dev/mcp",
        description="Inspect Sentry errors, traces, issues, and release context.",
        auth_type="oauth",
        category="dev",
        icon_domain="sentry.io",
    ),
    CatalogEntry(
        name="Slack",
        url="https://mcp.slack.com/mcp",
        description="Search Slack channels, direct messages, and group messages, and read messages, user profiles, and canvases you can access.",
        auth_type="oauth",
        category="productivity",
        icon_domain="slack.com",
        docs_url="https://docs.slack.dev/ai/slack-mcp-server/",
        oauth_credentials_source="slack_app",
        # Email and write scopes require separate security approval. Every scope here must be declared in the
        # production Slack app manifest, because Slack refuses an authorize request for an undeclared scope. A Slack
        # account link requests exactly this list. Its token connects the server
        # only while it holds nothing outside this list and every scope here except the three private search scopes,
        # which the manifest marks user_optional. Slack's MCP server offers `slack_search_public_and_private` only
        # when the token holds the private search scopes, and reads private channels, DMs, and group DMs only with the
        # matching history scopes.
        oauth_scope_allowlist=(
            "channels:read",
            "channels:history",
            "search:read.public",
            "users:read",
            "search:read.users",
            "canvases:read",
            "search:read.private",
            "search:read.im",
            "search:read.mpim",
            "groups:history",
            "groups:read",
            "im:history",
            "im:read",
            "mpim:history",
            "mpim:read",
        ),
    ),
    CatalogEntry(
        name="Sourcegraph",
        url="https://sourcegraph.com/.api/mcp/v1",
        description="Search code and retrieve code intelligence across repos.",
        auth_type="oauth",
        category="dev",
        icon_domain="sourcegraph.com",
    ),
    CatalogEntry(
        name="Stripe",
        url="https://mcp.stripe.com",
        description="Manage Stripe payments, billing, and API integration context.",
        auth_type="oauth",
        category="business",
        icon_domain="stripe.com",
    ),
    CatalogEntry(
        name="Supabase",
        url="https://mcp.supabase.com/mcp",
        description="Manage Supabase projects, databases, and branches.",
        auth_type="oauth",
        category="infra",
        icon_domain="supabase.com",
    ),
    CatalogEntry(
        name="Svelte",
        url="https://mcp.svelte.dev/mcp",
        description="Access Svelte docs and framework development workflows.",
        auth_type="oauth",
        category="dev",
        icon_domain="svelte.dev",
    ),
    CatalogEntry(
        name="ThoughtSpot",
        url="https://agent.thoughtspot.app/mcp",
        description="Search ThoughtSpot developer docs and embedded analytics APIs.",
        auth_type="oauth",
        category="dev",
        icon_domain="thoughtspot.com",
    ),
    CatalogEntry(
        name="Wix",
        url="https://mcp.wix.com/mcp",
        description="Manage Wix sites, apps, and dashboard extensions.",
        auth_type="oauth",
        category="business",
        icon_domain="wix.com",
    ),
]
