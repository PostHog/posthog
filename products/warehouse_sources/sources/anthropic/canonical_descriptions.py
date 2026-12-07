from products.warehouse_sources.sources.sdk import CanonicalDescriptions

_ADMIN_API_DOCS = "https://platform.claude.com/docs/en/api/admin-api"
_ANALYTICS_API_DOCS = "https://platform.claude.com/docs/en/api/admin/analytics"
_USER_MANAGEMENT_API_DOCS = "https://platform.claude.com/docs/en/api/admin"

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "users": {
        "description": "Members of your Anthropic organization.",
        "docs_url": f"{_ADMIN_API_DOCS}/users/list-users",
        "columns": {
            "id": "Unique identifier for the user.",
            "type": 'Object type, always "user".',
            "email": "Email address of the user.",
            "name": "Display name of the user.",
            "role": "Organization role: admin, billing, claude_code_user, developer, or user.",
            "added_at": "RFC 3339 timestamp of when the user joined the organization.",
        },
    },
    "invites": {
        "description": "Pending and historical invitations to join your Anthropic organization.",
        "docs_url": f"{_ADMIN_API_DOCS}/invites/list-invites",
        "columns": {
            "id": "Unique identifier for the invite.",
            "type": 'Object type, always "invite".',
            "email": "Email address the invite was sent to.",
            "role": "Organization role the invited user will receive.",
            "invited_at": "RFC 3339 timestamp of when the invite was created.",
            "expires_at": "RFC 3339 timestamp of when the invite expires.",
            "status": "Invite status: accepted, deleted, expired, or pending.",
        },
    },
    "workspaces": {
        "description": "Workspaces in your Anthropic organization (includes archived workspaces).",
        "docs_url": f"{_ADMIN_API_DOCS}/workspaces/list-workspaces",
        "columns": {
            "id": "Unique identifier for the workspace.",
            "type": 'Object type, always "workspace".',
            "name": "Display name of the workspace.",
            "created_at": "RFC 3339 timestamp of when the workspace was created.",
            "archived_at": "RFC 3339 timestamp of when the workspace was archived, or null if active.",
            "display_color": "Hex color code representing the workspace in the Anthropic Console.",
        },
    },
    "api_keys": {
        "description": "API keys provisioned across your Anthropic organization's workspaces.",
        "docs_url": f"{_ADMIN_API_DOCS}/apikeys/list-api-keys",
        "columns": {
            "id": "Unique identifier for the API key.",
            "type": 'Object type, always "api_key".',
            "name": "Display name of the API key.",
            "workspace_id": (
                "ID of the workspace the key belongs to. On API version 2023-06-01 it is null for the default "
                "workspace. From 2026-10-21 it holds the default workspace's real ID, and is null only for a key "
                "scoped to the whole organization."
            ),
            "created_at": "RFC 3339 timestamp of when the API key was created.",
            "created_by_id": "ID of the actor that created the API key.",
            "created_by_type": "Type of the actor that created the API key.",
            "partial_key_hint": "Partially redacted hint for the API key value.",
            "status": "Key status: active, archived, expired, or inactive.",
        },
    },
    "workspace_members": {
        "description": "Membership rows mapping users to the workspaces they belong to, one row per (workspace, user).",
        "docs_url": f"{_ADMIN_API_DOCS}/workspace_members/list-workspace-members",
        "columns": {
            "type": 'Object type, always "workspace_member".',
            "user_id": "ID of the member user.",
            "workspace_id": "ID of the workspace the user is a member of.",
            "workspace_role": "Role within the workspace (workspace_admin, workspace_developer, ...).",
        },
    },
    "usage_report": {
        "description": "Claude Messages API token usage aggregated into daily buckets, broken down by model, workspace, API key, service tier, context window, and inference geo.",
        "docs_url": f"{_ADMIN_API_DOCS}/usage-cost/get-messages-usage-report",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the bucket start and every grouping dimension.",
            "starting_at": "Start of the time bucket (inclusive) in RFC 3339 format.",
            "ending_at": "End of the time bucket (exclusive) in RFC 3339 format.",
            "account_id": "ID of the user account that made the requests, or null.",
            "api_key_id": "ID of the API key used, or null.",
            "service_account_id": "ID of the service account that made the requests, or null.",
            "workspace_id": "ID of the workspace, or null for the default workspace.",
            "model": "Model used, or null.",
            "service_tier": "Service tier used (standard, batch, priority, ...), or null.",
            "context_window": "Context window bucket used (0-200k or 200k-1M), or null.",
            "inference_geo": "Inference geo used (global, us, not_available), or null.",
            "uncached_input_tokens": "Number of uncached input tokens processed.",
            "cache_read_input_tokens": "Number of input tokens read from the cache.",
            "cache_creation_ephemeral_1h_input_tokens": "Input tokens used to create the 1-hour cache entry.",
            "cache_creation_ephemeral_5m_input_tokens": "Input tokens used to create the 5-minute cache entry.",
            "output_tokens": "Number of output tokens generated.",
            "web_search_requests": "Number of server-side web search requests made.",
        },
    },
    "cost_report": {
        "description": "Daily cost in USD for your Anthropic organization, broken down by workspace and cost description.",
        "docs_url": f"{_ADMIN_API_DOCS}/usage-cost/get-cost-report",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the bucket start and every grouping dimension.",
            "starting_at": "Start of the time bucket (inclusive) in RFC 3339 format.",
            "ending_at": "End of the time bucket (exclusive) in RFC 3339 format.",
            "workspace_id": "ID of the workspace the cost is associated with, or null for the default workspace.",
            "description": "Human-readable description of the cost item.",
            "cost_type": "Type of cost: tokens, web_search, code_execution, or session_usage.",
            "model": "Model the cost is attributed to, or null for non-token costs.",
            "service_tier": "Service tier the cost is attributed to (standard or batch), or null.",
            "token_type": "Token type the cost is attributed to (e.g. output_tokens), or null.",
            "context_window": "Input context window the cost is attributed to, or null.",
            "inference_geo": "Data-residency region the cost is attributed to (global, us, not_available), or null.",
            "currency": 'Currency code for the amount, currently always "USD".',
            "amount": 'Cost amount in the lowest currency unit (cents) as a decimal string, e.g. "123.45".',
        },
    },
    "claude_code_analytics": {
        "description": "Claude Code productivity metrics, one row per user per day: sessions, lines of code, commits, pull requests, and tool-action accept/reject counts.",
        "docs_url": f"{_ADMIN_API_DOCS}/usage-cost/get-claude-code-analytics",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and every actor/terminal dimension.",
            "date": "UTC day the metrics are aggregated over, in RFC 3339 format.",
            "organization_id": "ID of the organization the activity belongs to.",
            "actor_type": "Type of actor: user_actor (a person) or api_actor (an API key).",
            "actor_email_address": "Email address of the user actor, or null for API actors.",
            "actor_api_key_name": "Name of the API key for an API actor, or null for user actors.",
            "customer_type": "Billing relationship: api (pay-as-you-go) or subscription (Pro/Team).",
            "terminal_type": "Terminal the sessions ran in (e.g. vscode, iTerm.app, tmux).",
            "num_sessions": "Number of Claude Code sessions that day.",
            "lines_of_code_added": "Lines of code added by Claude Code.",
            "lines_of_code_removed": "Lines of code removed by Claude Code.",
            "commits_by_claude_code": "Number of git commits created by Claude Code.",
            "pull_requests_by_claude_code": "Number of pull requests created by Claude Code.",
            "edit_tool_accepted": "Edit tool actions the user accepted.",
            "edit_tool_rejected": "Edit tool actions the user rejected.",
            "multi_edit_tool_accepted": "Multi-edit tool actions the user accepted.",
            "multi_edit_tool_rejected": "Multi-edit tool actions the user rejected.",
            "write_tool_accepted": "Write tool actions the user accepted.",
            "write_tool_rejected": "Write tool actions the user rejected.",
            "notebook_edit_tool_accepted": "Notebook-edit tool actions the user accepted.",
            "notebook_edit_tool_rejected": "Notebook-edit tool actions the user rejected.",
        },
    },
    "claude_code_model_breakdown": {
        "description": "Per-model token usage and estimated cost for Claude Code, one row per user per day per model.",
        "docs_url": f"{_ADMIN_API_DOCS}/usage-cost/get-claude-code-analytics",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day, actor/terminal dimensions, and model.",
            "date": "UTC day the metrics are aggregated over, in RFC 3339 format.",
            "organization_id": "ID of the organization the activity belongs to.",
            "actor_type": "Type of actor: user_actor (a person) or api_actor (an API key).",
            "actor_email_address": "Email address of the user actor, or null for API actors.",
            "actor_api_key_name": "Name of the API key for an API actor, or null for user actors.",
            "customer_type": "Billing relationship: api (pay-as-you-go) or subscription (Pro/Team).",
            "terminal_type": "Terminal the sessions ran in (e.g. vscode, iTerm.app, tmux).",
            "model": "Model the tokens and cost are attributed to (e.g. claude-opus-4-8).",
            "input_tokens": "Uncached input tokens used against this model.",
            "output_tokens": "Output tokens generated by this model.",
            "cache_read_tokens": "Input tokens read from the prompt cache.",
            "cache_creation_tokens": "Input tokens used to create prompt-cache entries.",
            "estimated_cost_amount": "Estimated cost in the lowest currency unit (cents) as a decimal string.",
            "estimated_cost_currency": 'Currency code for the estimated cost, currently always "USD".',
        },
    },
    "analytics_user_activity": {
        "description": (
            "Per-seat engagement across Claude products, one row per organization member per UTC day. "
            "Metric columns are prefixed by the product surface they measure: chat, claude_code, "
            "cowork, design, office (per Office app) and science."
        ),
        "docs_url": f"{_ANALYTICS_API_DOCS}/users/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and the user id.",
            "date": "UTC day the metrics are aggregated over, in RFC 3339 format.",
            "user_id": "Tagged identifier of the organization member the activity belongs to.",
            "user_email_address": "Email address of the organization member.",
            "last_activity_date": "Most recent UTC day the member had any counted activity, or null if that reporting is off for the organization.",
            "web_search_count": "Web searches the member performed.",
            "distinct_user_count": "Distinct active members represented by the row. Null on per-member rows.",
            "rbac_group_id": "Tagged RBAC group identifier. Null unless the request grouped by group.",
            "rbac_group_name": "Display name of the RBAC group, alongside rbac_group_id when it resolves.",
            "chat_message_count": "Messages the member sent in Claude chat.",
            "chat_distinct_conversation_count": "Distinct chat conversations the member took part in.",
            "chat_thinking_message_count": "Chat messages that used extended thinking.",
            "claude_code_core_metrics_distinct_session_count": "Distinct Claude Code sessions.",
            "claude_code_core_metrics_commit_count": "Commits made through Claude Code.",
            "claude_code_core_metrics_pull_request_count": "Pull requests created through Claude Code.",
            "claude_code_core_metrics_lines_of_code_added_count": "Lines of code added through Claude Code.",
            "claude_code_core_metrics_lines_of_code_removed_count": "Lines of code removed through Claude Code.",
            "cowork_message_count": "Messages the member sent in Cowork sessions.",
            "cowork_distinct_session_count": "Distinct Cowork sessions.",
            "design_message_count": "Messages the member sent in Claude Design sessions.",
            "science_message_count": "Messages the member sent in Claude Science sessions.",
        },
    },
    "analytics_user_cost": {
        "description": (
            "Cost attributed to a seat user, one row per member per UTC day. Covers only cost that "
            "belongs to a seat user; org-wide totals including direct API-key traffic are in cost_report."
        ),
        "docs_url": f"{_ANALYTICS_API_DOCS}/cost/list_by_user",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and the user id.",
            "starting_at": "Start of the day the cost is bucketed into, in RFC 3339 format.",
            "ending_at": "End of the bucket (exclusive), in RFC 3339 format.",
            "user_id": "Tagged identifier of the member the cost is attributed to.",
            "user_email": "Email address of the member, or null once the account is deleted.",
            "user_name": "Full name of the member, or null if unset or hidden for a removed member.",
            "user_deleted": "True when the account is deleted or the member has left the organization.",
            "amount": "Post-discount, pre-credit cost in fractional cents, as a decimal string. Divide by 100 for dollars.",
            "list_amount": "List-price (pre-discount) cost in fractional cents, as a decimal string.",
            "currency": 'Currency code for the cost amounts, currently always "USD".',
            "requests": "API requests in the row's scope. Counts execution spans for code execution.",
        },
    },
    "analytics_user_usage": {
        "description": (
            "Token usage attributed to a seat user, one row per member per UTC day. Covers only usage "
            "that belongs to a seat user; org-wide totals including direct API-key traffic are in usage_report."
        ),
        "docs_url": f"{_ANALYTICS_API_DOCS}/usage/list_by_user",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and the user id.",
            "starting_at": "Start of the day the usage is bucketed into, in RFC 3339 format.",
            "ending_at": "End of the bucket (exclusive), in RFC 3339 format.",
            "user_id": "Tagged identifier of the member the usage is attributed to.",
            "user_email": "Email address of the member, or null once the account is deleted.",
            "user_name": "Full name of the member, or null if unset or hidden for a removed member.",
            "user_deleted": "True when the account is deleted or the member has left the organization.",
            "uncached_input_tokens": "Input tokens processed without a cache hit.",
            "cache_read_input_tokens": "Input tokens read from the prompt cache.",
            "cache_creation_ephemeral_1h_input_tokens": "Input tokens used to create 1-hour prompt-cache entries.",
            "cache_creation_ephemeral_5m_input_tokens": "Input tokens used to create 5-minute prompt-cache entries.",
            "output_tokens": "Output tokens generated.",
            "total_tokens": "Total tokens across every token type.",
            "requests": "API requests in the row's scope. Counts execution spans for code execution.",
            "web_search_requests": "Web search requests made through server-side tool use.",
        },
    },
    "rbac_groups": {
        "description": (
            "Groups in your Claude Enterprise organization, the join between members and the custom "
            "roles that grant their permissions. Groups are owned by the enterprise as a whole, so "
            "this table spans every linked organization."
        ),
        "docs_url": f"{_USER_MANAGEMENT_API_DOCS}/rbac_groups/list",
        "columns": {
            "id": "Unique identifier for the group, prefixed rbac_group_.",
            "type": 'Object type, always "rbac_group".',
            "name": "Display name of the group. Anthropic does not enforce uniqueness.",
            "roles": "IDs of the custom roles attached to the group. Null when role data was temporarily unavailable, rather than empty.",
            "source_type": 'How the group was created: "direct" in claude.ai, or "scim" by your identity provider.',
            "created_at": "RFC 3339 timestamp of when the group was created.",
            "updated_at": "RFC 3339 timestamp of when the group was last updated.",
        },
    },
    "rbac_group_members": {
        "description": (
            "Membership rows mapping users to the Claude Enterprise groups they hold, one row per "
            "(group, user). Joins to users on user_id and to rbac_groups on group_id."
        ),
        "docs_url": f"{_USER_MANAGEMENT_API_DOCS}/rbac_groups/members/list",
        "columns": {
            "type": 'Object type, always "rbac_group_member".',
            "group_id": "ID of the group the user holds.",
            "user_id": "ID of the member user.",
            "email": "Email address of the member user.",
            "created_at": "RFC 3339 timestamp of when the user was added to the group.",
        },
    },
    "rbac_roles": {
        "description": (
            "Custom roles defined in your Claude Enterprise organization, the lookup resolving the "
            "role IDs carried on rbac_groups. The role catalog is per-organization while groups span "
            "the enterprise, so a group can name a role this table does not contain."
        ),
        "docs_url": f"{_USER_MANAGEMENT_API_DOCS}/rbac_roles/list",
        "columns": {
            "id": "Unique identifier for the custom role, prefixed rbac_role_.",
            "type": 'Object type, always "rbac_role".',
            "name": "Display name of the custom role.",
            "created_at": "RFC 3339 timestamp of when the role was created.",
            "updated_at": "RFC 3339 timestamp of when the role was last updated.",
        },
    },
    "rbac_role_permissions": {
        "description": (
            "What each custom role grants, one row per (role, action, resource). Anthropic omits rows "
            "for features your organization has not enabled. A capability_access_all or "
            "capability_access_all_ga action is a blanket grant listed as a single row, so a tally of "
            "a role's access has to treat it as covering every product feature it describes rather "
            "than only the features named in other rows."
        ),
        "docs_url": f"{_USER_MANAGEMENT_API_DOCS}/rbac_roles/permissions/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the role plus the action and resource the row grants.",
            "role_id": "ID of the custom role the permission belongs to.",
            "action": "What the permission grants on the resource: a product-feature or admin-panel entitlement on an organization resource, a tool-access action (use, always_allow) on a connector, an authentication-method action (interactive, managed), or grant on a connector OAuth scope.",
            "resource_type": "What the permission applies to: organization, connector, all_connectors, connector_tool, or connector_scope.",
            "organization_id": "UUID of the organization, on an organization resource. Null otherwise.",
            "connector_id": "ID of the connector, on a connector, connector_tool or connector_scope resource. Null otherwise.",
            "tool_name": "Published name of the connector tool, on a connector_tool resource. Server-encoded to a prefix plus hash when the published name holds characters outside [a-zA-Z0-9_-].",
            "scope": "OAuth scope the role may receive when tokens are minted for the connector, on a connector_scope resource. Usually server-encoded, because OAuth scopes commonly contain : and /.",
        },
    },
    "analytics_connector_usage": {
        "description": (
            "Connector adoption, one row per connector per UTC day. Connector names are normalized "
            'across their sources, so "Atlassian MCP server" and "mcp-atlassian" both appear as '
            '"atlassian". Metric columns are prefixed by the product surface they measure: chat, '
            "claude_code, cowork and office (per Office app)."
        ),
        "docs_url": f"{_ANALYTICS_API_DOCS}/connectors/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and the connector name.",
            "date": "UTC day the metrics are aggregated over, in RFC 3339 format.",
            "connector_name": "Normalized name of the connector, and the row's stable key. Holds an opaque connector ID on some rows.",
            "connector_display_name": "Readable name for rows whose connector_name is an opaque ID. Null when connector_name is already readable or the ID no longer resolves. Not unique.",
            "distinct_user_count": "Distinct users who used the connector that day.",
            "individual_auth_distinct_user_count": "Distinct users whose use of the connector ran on their own credential, connected through their own consent flow.",
            "managed_auth_distinct_user_count": "Distinct users whose use of the connector ran on an organization-managed credential provisioned through your identity provider. Null, never 0, when managed-auth reporting is off or the day predates 2026-07-01.",
            "read_call_count": "Connector tool calls whose read-only annotation marked them read-only. Null, never 0, when the read/write split is off for your organization or the day predates 2026-05-29.",
            "write_call_count": "Connector tool calls whose read-only annotation marked them not read-only.",
            "unclassified_call_count": "Connector tool calls with no trusted read-only annotation. The annotation is optional in the MCP spec, so this bucket is commonly large.",
            "chat_distinct_conversation_connector_used_count": "Distinct Claude chat conversations the connector was used in.",
            "claude_code_distinct_session_connector_used_count": "Distinct Claude Code sessions the connector was used in.",
            "cowork_distinct_session_connector_used_count": "Distinct Cowork sessions the connector was used in.",
            "office_excel_distinct_session_connector_used_count": "Distinct Claude in Excel sessions the connector was used in.",
            "office_outlook_distinct_session_connector_used_count": "Distinct Claude in Outlook sessions the connector was used in.",
            "office_powerpoint_distinct_session_connector_used_count": "Distinct Claude in PowerPoint sessions the connector was used in.",
            "office_word_distinct_session_connector_used_count": "Distinct Claude in Word sessions the connector was used in.",
        },
    },
    "analytics_plugin_usage": {
        "description": (
            "Plugin installs and invocations across Cowork and Claude Code, one row per plugin per "
            'UTC day. The plugin_name value "third-party" is an aggregate bucket rather than a '
            "plugin: it collects activity the reporting client sent no plugin name for."
        ),
        "docs_url": f"{_ANALYTICS_API_DOCS}/plugins/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and the plugin name.",
            "date": "UTC day the metrics are aggregated over, in RFC 3339 format.",
            "plugin_name": "Name of the plugin, and the row's stable key.",
            "plugin_id": "Stable plugin identifier (for example serena@claude-plugins-official). Null for third-party Claude Code plugins and for Cowork slash commands that carry only a hashed ID.",
            "distinct_user_count": "Distinct users with install or invocation activity for the plugin that day. Install-only users count.",
            "install_count": "Distinct users who installed the plugin that day.",
            "invocation_count": "Plugin invocations that day.",
            "claude_code_distinct_session_plugin_used_count": "Distinct Claude Code sessions the plugin was invoked in.",
            "cowork_distinct_session_plugin_used_count": "Distinct Cowork sessions the plugin was invoked in.",
        },
    },
    "analytics_skill_usage": {
        "description": (
            "Skill adoption and the spend attributed to each skill, one row per skill per UTC day. A "
            "skill counts as used only when it is explicitly activated, so a skill that is merely "
            "installed, listed, or read as a plain file is not counted. Metric columns are prefixed "
            "by the product surface they measure: chat, claude_code, cowork and office (per Office app)."
        ),
        "docs_url": f"{_ANALYTICS_API_DOCS}/skills/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and the skill name.",
            "date": "UTC day the metrics are aggregated over, in RFC 3339 format.",
            "skill_name": "Name of the skill, and the row's stable key. Holds an opaque skill ID for user and organization skill types and plugin-delivered skills.",
            "skill_display_name": "Readable name for rows whose skill_name is an opaque ID. Null for private user-defined skills, whose names are not disclosed to analytics keys.",
            "share_status": "Share status on claude.ai: private, organization, or public. Null for skills used only in Claude Code or Office.",
            "distinct_user_count": "Distinct users who activated the skill that day.",
            "invocation_count": "Times the skill was activated that day. Null when invocation reporting is off for your organization.",
            "enable_count": "Distinct accounts that enabled the skill that day, on claude.ai only. Null when enable reporting is off for your organization.",
            "estimated_overage_spend": "Estimated post-discount, pre-credit overage spend attributed to the skill, in fractional cents as a decimal string. An estimate of the cost of the requests the skill took part in, not the skill's incremental cost. Usage covered by seat allowances allocates 0.",
            "attributed_list_price": "List-price value of the member requests attributed to the skill, in fractional cents as a decimal string. Counts seat-covered usage too, so it does not tie to billed spend. Null on chat rows, which carry no request-level attribution.",
            "currency": 'Currency code for the monetary columns, always "USD" when either is populated and null when both are null.',
            "chat_distinct_conversation_skill_used_count": "Distinct Claude chat conversations the skill was activated in.",
            "claude_code_distinct_session_skill_used_count": "Distinct Claude Code sessions the skill was activated in.",
            "cowork_distinct_session_skill_used_count": "Distinct Cowork sessions the skill was activated in.",
            "office_excel_distinct_session_skill_used_count": "Distinct Claude in Excel sessions the skill was activated in.",
            "office_outlook_distinct_session_skill_used_count": "Distinct Claude in Outlook sessions the skill was activated in.",
            "office_powerpoint_distinct_session_skill_used_count": "Distinct Claude in PowerPoint sessions the skill was activated in.",
            "office_word_distinct_session_skill_used_count": "Distinct Claude in Word sessions the skill was activated in.",
        },
    },
    "analytics_summaries": {
        "description": (
            "Organization-wide activity and adoption as Anthropic rolls it up, one row per UTC day. "
            "Active-user counts come in three windows: the day itself, and the 7- and 30-day rolling "
            "windows ending on it. Per-product columns are omitted while the per-product breakdown is "
            "not enabled for your organization."
        ),
        "docs_url": f"{_ANALYTICS_API_DOCS}/retrieve_summaries",
        "columns": {
            "starting_at": "Start of the day the row covers, UTC midnight in RFC 3339 format.",
            "ending_at": "End of the day the row covers (exclusive), UTC midnight in RFC 3339 format.",
            "assigned_seat_count": "Seats assigned to members at the time of the daily snapshot.",
            "pending_invite_count": "Invitations to join the organization still pending.",
            "daily_active_user_count": "Members with token consumption on the day.",
            "weekly_active_user_count": "Members with token consumption in the 7-day rolling window.",
            "monthly_active_user_count": "Members with token consumption in the 30-day rolling window.",
            "daily_adoption_rate": "Percentage of assigned seats active on the day (DAU / assigned_seat_count * 100).",
            "weekly_adoption_rate": "Percentage of assigned seats active in the 7-day rolling window.",
            "monthly_adoption_rate": "Percentage of assigned seats active in the 30-day rolling window.",
            "chat_daily_active_user_count": "Members with claude.ai chat activity on the day.",
            "chat_weekly_active_user_count": "Members with claude.ai chat activity in the 7-day rolling window.",
            "chat_monthly_active_user_count": "Members with claude.ai chat activity in the 30-day rolling window.",
            "claude_code_daily_active_user_count": "Members with Claude Code activity on the day.",
            "claude_code_weekly_active_user_count": "Members with Claude Code activity in the 7-day rolling window.",
            "claude_code_monthly_active_user_count": "Members with Claude Code activity in the 30-day rolling window.",
            "cowork_daily_active_user_count": "Members with Cowork activity on the day.",
            "cowork_weekly_active_user_count": "Members with Cowork activity in the 7-day rolling window.",
            "cowork_monthly_active_user_count": "Members with Cowork activity in the 30-day rolling window.",
            "claude_design_daily_active_user_count": "Members with Claude Design activity on the day.",
            "claude_design_weekly_active_user_count": "Members with Claude Design activity in the 7-day rolling window.",
            "claude_design_monthly_active_user_count": "Members with Claude Design activity in the 30-day rolling window.",
            "office_agent_daily_active_user_count": "Members with Claude in Office activity on the day.",
            "office_agent_weekly_active_user_count": "Members with Claude in Office activity in the 7-day rolling window.",
            "office_agent_monthly_active_user_count": "Members with Claude in Office activity in the 30-day rolling window.",
            "science_daily_active_user_count": "Members with Claude Science activity on the day.",
            "science_weekly_active_user_count": "Members with Claude Science activity in the 7-day rolling window.",
            "science_monthly_active_user_count": "Members with Claude Science activity in the 30-day rolling window.",
            "science_entitled_user_count": "Members holding a Claude Science seat entitlement at the time of the daily snapshot, independent of the organization-level Claude Science toggle.",
        },
    },
    "organization": {
        "description": "The Anthropic organization the configured Admin API key belongs to, as one row.",
        "docs_url": "https://platform.claude.com/docs/en/api/organization/retrieve",
        "columns": {
            "id": "Unique identifier (UUID) of the organization.",
            "type": 'Object type, always "organization".',
            "name": "Name of the organization.",
        },
    },
    "analytics_chat_project_usage": {
        "description": (
            "Claude chat project activity, one row per project per UTC day. Data for a day lands "
            "about a day later and may be revised by a few percent over the following days."
        ),
        "docs_url": "https://platform.claude.com/docs/en/api/organization/analytics/apps/chat/projects/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and the project ID.",
            "date": "UTC day the metrics are aggregated over, in RFC 3339 format.",
            "project_id": "Tagged project identifier (claude_proj_...).",
            "project_name": "Name of the project.",
            "created_at": "RFC 3339 timestamp of when the project was created. Null if the project was deleted before attribution was recorded.",
            "created_by_id": "Tagged ID (user_...) of the user who created the project. Null if unknown or the account no longer exists.",
            "created_by_email_address": "Email address of the user who created the project.",
            "distinct_conversation_count": "Distinct conversations in the project.",
            "distinct_user_count": "Distinct users who used the project that day.",
            "message_count": "Messages sent in the project that day.",
        },
    },
    "analytics_artifact_activity": {
        "description": (
            "Artifact creation, one row per UTC day for each artifact MIME type and shared flag. "
            "Covers artifacts created in Claude chat, Claude Code and Cowork."
        ),
        "docs_url": "https://platform.claude.com/docs/en/api/organization/analytics/artifacts/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day, the artifact type and the shared flag.",
            "date": "UTC day the metrics are aggregated over, in RFC 3339 format.",
            "artifact_type": "Canonical artifact MIME type, such as text/markdown or application/vnd.ant.react, or other. Claude Code and Cowork artifacts report as text/html.",
            "is_shared": "Whether the artifacts in this row have ever been shared beyond their creator.",
            "artifacts_created_count": "Artifacts created that day.",
            "published_artifacts_created_count": "Artifacts created that day that have been published. Never more than artifacts_created_count.",
            "distinct_user_count": "Distinct users who created artifacts that day.",
        },
    },
    "spend_limits": {
        "description": (
            "Spend limits configured in a Claude Enterprise organization, one row per limit. Each limit "
            "applies to one scope (the organization, a seat tier, a group, a service or a member) and period."
        ),
        "docs_url": "https://platform.claude.com/docs/en/api/beta/organization/spend_limits/list",
        "columns": {
            "id": "Unique tagged ID of the spend limit (spl_...).",
            "type": 'Object type, always "spend_limit".',
            "amount": "Limit amount as an integer decimal string in the minor unit of currency (cents for USD). Null when no numeric cap is set at this scope.",
            "currency": "ISO 4217 code of the organization's billing currency.",
            "is_enabled": "False when extra usage is switched off for the organization. Always true for limits other than the organization limit.",
            "period": "Window the limit resets over: daily, weekly or monthly.",
            "scope_type": "What the limit applies to: organization, seat_tier, rbac_group, organization_service, user, workspace or usage_tier.",
            "scope_user_id": "Tagged ID of the member, for a user scope.",
            "scope_seat_tier": "Seat tier, for a seat_tier scope.",
            "scope_rbac_group_id": "Group ID, for an rbac_group scope.",
            "scope_service": "Service, for an organization_service scope.",
            "scope_workspace_id": "Workspace ID, for a workspace scope.",
            "created_at": "RFC 3339 timestamp of when the spend limit was created.",
            "updated_at": "RFC 3339 timestamp of when the spend limit was last modified.",
        },
    },
    "spend_limits_effective": {
        "description": (
            "Each member's effective spend limit and period-to-date spend, one row per member and period. "
            "The source columns show which scope the limit was inherited from."
        ),
        "docs_url": "https://platform.claude.com/docs/en/api/organization/spend_limits/effective/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the actor and the period.",
            "spend_limit_id": "ID of the spend limit that applies to the member.",
            "period": "Period the limit and spend are reported for: daily, weekly or monthly.",
            "amount": "Effective limit as an integer decimal string in the minor unit of currency (cents for USD). Null when no limit applies for this period.",
            "currency": "ISO 4217 code of the organization's billing currency.",
            "period_to_date_spend": "Spend so far in the current period, as a decimal string in the minor unit of currency. May carry fractional cents. Reads 0 when the spend reading is temporarily unavailable.",
            "actor_type": "Kind of actor: user_actor or scoped_api_key_actor.",
            "actor_user_id": "Tagged ID of the member, for a user actor.",
            "actor_email_address": "Email address of the member. Null when the account is unavailable or deleted.",
            "actor_name": "Display name of the member. Null when unavailable, deleted or not set.",
            "actor_deleted": "True only when the member's account has been deleted.",
            "actor_scoped_api_key_id": "ID of the scoped Admin API key, for a scoped_api_key_actor.",
            "scope_type": "Scope type of the limit that applies to the member.",
            "source_type": "Scope type the effective limit was inherited from: user, seat_tier, rbac_group or organization.",
        },
    },
    "analytics_cost": {
        "description": (
            "Cost in USD per UTC day, broken out by actor type, API key, workspace, model, product, cost "
            "component and token type. Includes all cost, whether or not it is attributable to a seat user."
        ),
        "docs_url": "https://platform.claude.com/docs/en/api/beta/organization/analytics/cost/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and every dimension value.",
            "starting_at": "Start of the day the cost is bucketed into, in RFC 3339 format.",
            "ending_at": "End of the bucket (exclusive), in RFC 3339 format.",
            "actor_type": "Kind of identity the row is attributed to: api_actor, federated_actor, service_account_actor or user_actor. Null when no identity is attributable.",
            "api_key_id": "Tagged ID (apikey_...) of the API key that authenticated the requests. Null for usage that no API key authenticated.",
            "workspace_id": "Tagged ID (wrkspc_...) of the workspace the usage occurred in. Null for Claude Enterprise usage.",
            "model": "Model the usage ran on.",
            "product": "Product surface the usage came from, such as messages_api, claude_code or chat.",
            "cost_type": "Cost component: tokens, web search, code execution or session_usage (Claude Managed Agents session time).",
            "token_type": "Token type, for rows with cost_type tokens. Null for other cost components.",
            "amount": "Post-discount, pre-credit cost in fractional cents, as a decimal string. Divide by 100 for dollars.",
            "list_amount": "List-price (pre-discount) cost in fractional cents, as a decimal string.",
            "currency": 'Currency code for the cost amounts, currently always "USD".',
        },
    },
    "analytics_usage": {
        "description": (
            "Token usage per UTC day, broken out by actor type, API key, workspace, model and product. "
            "Includes all usage, whether or not it is attributable to a seat user."
        ),
        "docs_url": "https://platform.claude.com/docs/en/api/beta/organization/analytics/usage/list",
        "columns": {
            "id": "Synthesized surrogate key: a hash of the day and every dimension value.",
            "starting_at": "Start of the day the usage is bucketed into, in RFC 3339 format.",
            "ending_at": "End of the bucket (exclusive), in RFC 3339 format.",
            "actor_type": "Kind of identity the row is attributed to: api_actor, federated_actor, service_account_actor or user_actor. Null when no identity is attributable.",
            "api_key_id": "Tagged ID (apikey_...) of the API key that authenticated the requests. Null for usage that no API key authenticated.",
            "workspace_id": "Tagged ID (wrkspc_...) of the workspace the usage occurred in. Null for Claude Enterprise usage.",
            "model": "Model the usage ran on.",
            "product": "Product surface the usage came from, such as messages_api, claude_code or chat.",
            "uncached_input_tokens": "Input tokens processed without a cache hit.",
            "cache_read_input_tokens": "Input tokens read from the prompt cache.",
            "cache_creation_ephemeral_1h_input_tokens": "Input tokens used to create 1-hour prompt-cache entries.",
            "cache_creation_ephemeral_5m_input_tokens": "Input tokens used to create 5-minute prompt-cache entries.",
            "output_tokens": "Output tokens generated.",
            "total_tokens": "Total tokens across every token type.",
            "requests": "API requests in the row's scope. Counts execution spans for code execution.",
            "web_search_requests": "Web search requests made through server-side tool use.",
        },
    },
    "spend_limit_increase_requests": {
        "description": (
            "Requests members raised in claude.ai for a higher spend limit, newest first, with who resolved "
            "each one. A pending request carries the requester's live effective limit and spend."
        ),
        "docs_url": "https://platform.claude.com/docs/en/api/organization/spend_limits/increase_requests/list",
        "columns": {
            "id": "Unique identifier of the increase request.",
            "status": "Request status: pending, approved or denied. Approved and denied are terminal.",
            "period": "Period of the spend limit the member asked to raise: daily, weekly or monthly.",
            "created_at": "When the member submitted the request, in RFC 3339 format.",
            "resolved_at": "When the request was approved or denied, in RFC 3339 format. Null while pending.",
            "actor_type": "Kind of requester: user_actor or scoped_api_key_actor.",
            "actor_user_id": "Tagged ID of the member who submitted the request.",
            "actor_email_address": "Email address of the requester. Null when the account is unavailable or deleted.",
            "actor_name": "Display name of the requester. Null when unavailable, deleted or not set.",
            "actor_deleted": "True only when the requester's account has been deleted.",
            "resolved_by_type": "Kind of actor that resolved the request: user_actor or scoped_api_key_actor.",
            "resolved_by_user_id": "Tagged ID of the member who approved or denied the request.",
            "resolved_by_scoped_api_key_id": "ID of the scoped Admin API key that approved or denied the request.",
            "spend_summary_amount": "Requester's effective limit at sync time, as an integer decimal string in the minor unit of currency. Only on pending requests; null means no limit applies.",
            "spend_summary_currency": "ISO 4217 code of the organization's billing currency.",
            "spend_summary_period_to_date_spend": "Requester's spend so far in the current period, as a decimal string in the minor unit of currency. Only on pending requests.",
            "spend_summary_spend_limit_id": "ID of the spend limit that applies to the requester. Only on pending requests.",
            "spend_summary_source_type": "Scope type the requester's effective limit was inherited from.",
        },
    },
    "rate_limits": {
        "description": (
            "Messages API rate limits for the organization, one row per rate-limit group: a model family or "
            "an API surface such as the Message Batches API or the web search tool."
        ),
        "docs_url": "https://platform.claude.com/docs/en/api/organization/rate_limits/list",
        "columns": {
            "id": "Identifier of the rate-limit entry. Stable within the organization; differs between organizations.",
            "group_type": "Kind of group: model_group, batch, files, skills, token_count or web_search.",
            "group_id": "Identifier of the rate-limit group. The same in every organization and never changes.",
            "group_display_name": "Human-readable name of a model group, such as Claude Sonnet 4.x. For display only.",
            "limits": "Limiter values for the group: a list of objects with a limiter type (such as requests_per_minute) and its value.",
            "models": "Model names and aliases the limits apply to. Null when the group is not a model group.",
        },
    },
    "plugins": {
        "description": (
            "Plugins created under the organization, in its own plugin marketplaces and in members' personal "
            "ones, with the version claude.ai serves and its content scan."
        ),
        "docs_url": "https://platform.claude.com/docs/en/api/beta/organization/plugins/list",
        "columns": {
            "id": "The plugin's ID.",
            "name": "Lowercase identifier, unique within its plugin marketplace.",
            "display_name": "Display name of the served version.",
            "description": "Description of the served version.",
            "marketplace_id": "ID of the plugin marketplace the plugin lives in.",
            "owner_type": "Who owns the plugin: organization, or user for a member's personal marketplace.",
            "owner_user_id": "User ID of the member who owns a personal plugin.",
            "created_by_type": "Kind of creator: user_actor or api_actor.",
            "created_by_user_id": "User ID of the member who created the plugin.",
            "created_by_email_address": "Email address of the member who created the plugin.",
            "created_by_api_key_id": "ID of the Admin API key that created the plugin.",
            "served_version_id": "ID of the version claude.ai serves to members.",
            "latest_version_id": "ID of the newest version.",
            "served_version_pinned": "True once the served version has been pinned.",
            "manifest_version": "Manifest version of the served version, normalized for display.",
            "components": "What the served version contains: a list of components with their type and name. Null when not enumerated.",
            "reach": "How far the served version reaches: contained, privileged or remote. Null when not classified.",
            "content_scan_status": "Content scan state of the served version: processing, completed or errored.",
            "content_scan_assessment": "Content scan verdict: pass, warn, fail or unknown. Set only when the scan completed.",
            "content_scan_reason": "Main mechanism behind a warn or fail verdict, or why an errored scan has no verdict.",
            "organization_installation_preference": "Organization-wide installation setting of an organization-owned plugin: required, auto_install, available or not_available.",
            "organization_installation_preference_inherited": "True while the plugin has no setting of its own and inherits its marketplace's default.",
            "created_at": "When the plugin was created, in RFC 3339 format.",
            "updated_at": "When the served version last changed, in RFC 3339 format.",
        },
    },
    "plugin_marketplaces": {
        "description": "Plugin marketplaces the organization's plugins live in: the organization's own and members' personal ones.",
        "docs_url": "https://platform.claude.com/docs/en/api/beta/organization/plugin_marketplaces/list",
        "columns": {
            "id": "The plugin marketplace's ID, prefixed marketplace_.",
            "name": "Name of the marketplace. Fixed for its lifetime.",
            "source": "Where its plugins come from: manual for uploads, or github, gitlab or public_git for a synchronized repository.",
            "owner_type": "Who owns the marketplace: organization, or user for a member's personal marketplace.",
            "owner_user_id": "User ID of the member who owns a personal marketplace.",
            "default_installation_preference": "Organization-wide setting every plugin in an organization marketplace gets when it has none of its own.",
            "sync_status": "Outcome of the most recent repository synchronization. Null for a manual marketplace.",
            "last_sync_ended_at": "When the most recent synchronization attempt finished, in RFC 3339 format.",
            "last_sync_read_sha": "Commit the last synchronization attempt read from the repository.",
            "created_at": "When the marketplace was created, in RFC 3339 format.",
        },
    },
}
