import re
from collections.abc import Iterator
from typing import Literal, NotRequired, TypedDict

STALE_EVENT_DAYS = 30


class CoreFilterDefinition(TypedDict):
    """Like the CoreFilterDefinition type in the frontend, except no JSX.Element allowed."""

    label: str
    label_llm: NotRequired[str]
    description: NotRequired[str]
    description_llm: NotRequired[str]
    examples: NotRequired[list[str | int | float]]
    system: NotRequired[bool]
    type: NotRequired[Literal["String", "Numeric", "DateTime", "Boolean"]]
    ignored_in_assistant: NotRequired[bool]
    virtual: NotRequired[bool]
    used_for_debug: NotRequired[bool]
    primary_property: NotRequired[str]
    # Keep this event out of pickers that build a query someone saves and runs later, because its rows
    # are moving out of the events table. Surfaces that read live event data still offer it.
    # This marks a migration in progress, not a permanent trait: drop the field once every event
    # carrying it has moved and its old artifacts are migrated (RFC #1209).
    hidden_in_query_builders: NotRequired[bool]


def is_hidden_from_assistant(definition: CoreFilterDefinition) -> bool:
    """Whether an LLM prompt must leave this entry out."""
    return bool(definition.get("system") or definition.get("ignored_in_assistant"))


def visible_definitions(group: str) -> Iterator[tuple[str, CoreFilterDefinition]]:
    """The entries of a taxonomy group that an LLM prompt may show."""
    for name, definition in CORE_FILTER_DEFINITIONS_BY_GROUP[group].items():
        if not is_hidden_from_assistant(definition):
            yield name, definition


"""
Same as https://github.com/PostHog/posthog-js/blob/master/src/utils/event-utils.ts
Ideally this would be imported from one place.
"""
CAMPAIGN_PROPERTIES: list[str] = [
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "utm_term",
    "gclid",  # google ads
    "gad_source",  # google ads
    "gclsrc",  # google ads 360
    "dclid",  # google display ads
    "gbraid",  # google ads, web to app
    "wbraid",  # google ads, app to web
    "fbclid",  # facebook
    "msclkid",  # microsoft
    "twclid",  # twitter
    "li_fat_id",  # linkedin
    "mc_cid",  # mailchimp campaign id
    "igshid",  # instagram
    "ttclid",  # tiktok
    "rdt_cid",  # reddit
    "epik",  # pinterest
    "qclid",  # quora
    "sccid",  # snapchat
    "oppref",  # openai ads
    "bfcid",  # freebuff
    "irclid",  # impact
    "_kx",  # klaviyo
]

PERSON_PROPERTIES_ADAPTED_FROM_EVENT: set[str] = {
    "$app_build",
    "$app_name",
    "$app_namespace",
    "$app_version",
    "$browser",
    "$browser_version",
    "$webview_app",
    "$webview_app_version",
    "$device_type",
    "$current_url",
    "$pathname",
    "$os",
    "$os_name",
    "$os_version",
    "$referring_domain",
    "$referrer",
    "$screen_height",
    "$screen_width",
    "$viewport_height",
    "$viewport_width",
    "$raw_user_agent",
    *CAMPAIGN_PROPERTIES,
}

SESSION_INITIAL_PROPERTIES_ADAPTED_FROM_EVENTS = {
    "$referring_domain",
    "utm_source",
    "utm_campaign",
    "utm_medium",
    "utm_content",
    "utm_term",
    "gclid",
    "gad_source",
    "gclsrc",
    "dclid",
    "gbraid",
    "wbraid",
    "fbclid",
    "msclkid",
    "twclid",
    "li_fat_id",
    "mc_cid",
    "igshid",
    "ttclid",
    "rdt_cid",
    "epik",
    "qclid",
    "sccid",
    "irclid",
    "_kx",
}

SESSION_PROPERTIES_ALSO_INCLUDED_IN_EVENTS = {
    "$current_url",  # Gets renamed to just $url
    "$host",
    "$pathname",
    "$referrer",
    "$search_engine",
    *SESSION_INITIAL_PROPERTIES_ADAPTED_FROM_EVENTS,
}

# IF UPDATING THIS, ALSO RUN `hogli build:projections` to update core-filter-definitions-by-group.json
CORE_FILTER_DEFINITIONS_BY_GROUP: dict[str, dict[str, CoreFilterDefinition]] = {
    "events": {
        # in front end this key is the empty string
        "All events": {
            "label": "All events",
            "description": "This is a wildcard that matches all events.",
        },
        "$pageview": {
            "label": "Pageview",
            "description": "When a user loads (or reloads) a page.",
            "primary_property": "$pathname",
        },
        "$pageleave": {
            "label": "Pageleave",
            "description": "When a user leaves a page.",
            "ignored_in_assistant": True,  # Pageleave confuses the LLM, it just can't use this event in a sensible way
            "primary_property": "$pathname",
        },
        "$autocapture": {
            "label": "Autocapture",
            "description": "User interactions that were automatically captured.",
            "examples": ["clicked button"],
            "ignored_in_assistant": True,  # Autocapture is only useful with autocapture-specific filters, which the LLM isn't adept at yet
        },
        "$$heatmap": {
            "label": "Heatmap",
            "description": "Internal carrier for heatmap data. Routed to a separate heatmaps store during ingestion and do not contribute to event counts.",
            "ignored_in_assistant": True,  # Heatmap events are not useful for LLM
        },
        "$copy_autocapture": {
            "label": "Clipboard autocapture",
            "description": "Selected text automatically captured when a user copies or cuts.",
            "ignored_in_assistant": True,  # Too niche
        },
        "$screen": {
            "label": "Screen",
            "description": "When a user loads a screen in a mobile app.",
            "primary_property": "$screen_name",
        },
        "$set": {
            "label": "Set person properties",
            "description": "Setting person properties. Sent as `$set`.",
            "ignored_in_assistant": True,
        },
        "$opt_in": {
            "label": "Opt in",
            "description": "When a user opts into analytics.",
            "ignored_in_assistant": True,  # Irrelevant product-wise
        },
        "$feature_flag_called": {
            "label": "Feature flag called",
            "description": "Sent by PostHog SDKs each time a feature flag is evaluated.",
            "examples": ["beta-feature"],
            "ignored_in_assistant": True,  # Mostly irrelevant product-wise
            "hidden_in_query_builders": True,
            "primary_property": "$feature_flag",
        },
        "$experiment_exposure": {
            "label": "Experiment exposure",
            "description": "When a user is exposed to an experiment variant.",
            "ignored_in_assistant": True,  # Duplicate of $feature_flag_called; mixing both double-counts exposures
            "primary_property": "$feature_flag",
        },
        "$feature_view": {
            "label": "Feature view",
            "description": "When a user views a feature.",
            "ignored_in_assistant": True,  # Specific to posthog-js/react, niche
        },
        "$feature_interaction": {
            "label": "Feature interaction",
            "description": "When a user interacts with a feature.",
            "ignored_in_assistant": True,  # Specific to posthog-js/react, niche
        },
        "$element_viewed": {
            "label": "Element viewed",
            "description": "When an element wrapped in `<PostHogCaptureOnViewed>` becomes visible in the viewport.",
            "ignored_in_assistant": True,  # Specific to posthog-js/react, niche
        },
        "$feature_enrollment_update": {
            "label": "Feature enrollment",
            "description": "When a user enrolls with a feature.",
            "description_llm": "When a user opts in or out of a beta feature. This event is specific to the PostHog Early Access Features product, and is only relevant if the project is using this product.",
        },
        "$capture_metrics": {
            "label": "Capture metrics",
            "description": "Metrics captured with values pertaining to your systems at a specific point in time.",
            "ignored_in_assistant": True,  # Irrelevant product-wise
        },
        "$identify": {
            "label": "Identify",
            "description": "A user has been identified with properties.",
            "description_llm": "Identifies an anonymous user. The event shows how many users used an account, so do not use it for active users metrics because a user may skip identification.",
        },
        "$create_alias": {
            "label": "Alias",
            "description": "An alias ID has been added to a user.",
            "ignored_in_assistant": True,  # Irrelevant product-wise
        },
        "$merge_dangerously": {
            "label": "Merge",
            "description": "An alias ID has been added to a user.",
            "ignored_in_assistant": True,  # Irrelevant product-wise
        },
        "$groupidentify": {
            "label": "Group identify",
            "description": "A group has been identified with properties.",
            "ignored_in_assistant": True,  # Irrelevant product-wise
        },
        "$rageclick": {
            "label": "Rageclick",
            "description": "A user has rapidly and repeatedly clicked in a single place.",
        },
        "$dead_click": {
            "label": "Dead click",
            "description": "A user has clicked on something that is probably not clickable.",
        },
        "$exception": {
            "label": "Exception",
            "description": "An unexpected error or unhandled exception in your application.",
            "primary_property": "$exception_types",
        },
        "$web_vitals": {
            "label": "Web vitals",
            "description": "Automatically captured web vitals data. One event only carries the metrics that were ready when it was sent, so LCP, FCP, INP, and CLS are spread over different events.",
        },
        "$ai_generation": {
            "label": "AI generation (LLM)",
            "description": "A call to an LLM model. The events table has the model used and costs, but not the input prompt or output. To read those, query the input, output, and output_choices columns of the posthog.ai_events table in HogQL. That content is only available within its retention window.",
            "primary_property": "$ai_model",
        },
        "$ai_evaluation": {
            "label": "AI evaluation (LLM)",
            "description": "An evaluation of an AI event. Contains the result of the evaluation, the target event, and the evaluation metadata.",
            "primary_property": "$ai_evaluation_name",
        },
        "$ai_tag": {
            "label": "AI tag (LLM)",
            "description": "A tag classification of an AI event. Contains the assigned tags, reasoning, and tagger metadata.",
        },
        "$ai_metric": {
            "label": "AI metric (LLM)",
            "description": "An evaluation metric for a trace of a generative AI model (LLM). Contains the trace ID, metric name, and metric value.",
            "primary_property": "$ai_metric_name",
        },
        "$ai_feedback": {
            "label": "AI feedback (LLM)",
            "description": "User-provided feedback for a trace of a generative AI model (LLM).",
        },
        "$ai_trace": {
            "label": "AI trace (LLM)",
            "description": "A generative AI trace. Usually a trace tracks a single user interaction and contains one or more AI generation calls.",
            "primary_property": "$ai_span_name",
        },
        "$ai_span": {
            "label": "AI span (LLM)",
            "description": "A generative AI span. Usually a span tracks a unit of work for a trace of generative AI models (LLMs).",
            "primary_property": "$ai_span_name",
        },
        "$ai_embedding": {
            "label": "AI embedding (LLM)",
            "description": "A call to an embedding model.",
        },
        "$recording_observed": {
            "label": "Recording observed (Replay Vision)",
            "description": "One Replay Vision scanner finished analyzing one session recording. Emitted once per scanner and session, minutes to months after the recording itself, so it describes a session rather than happening inside one. The scanner's output is flattened into `scanner_output_*` properties, and the observed session is named by `session_id`.",
            "primary_property": "scanner_name",
        },
        "$anomaly_score": {
            "label": "Anomaly score",
            "description": "Self-driving scored one completed bucket of one series for anomalies. Emitted once per series and bucket. The timestamp is the bucket start, so a trends insight on this event lines up with the source chart. The `$anomaly_*` properties hold the result.",
            "primary_property": "$anomaly_series_label",
        },
        "$anomaly_score_shadow": {
            "label": "Anomaly score (shadow)",
            "description": "Same shape as Anomaly score, but scored by a profile under comparison. Use it to compare profiles. Never count it in anomaly rates.",
            "primary_property": "$anomaly_series_label",
        },
        "$csp_violation": {
            "label": "CSP violation",
            "description": "Content Security Policy violation reported by a browser to our csp endpoint.",
            "examples": ["Unauthorized inline script", "Trying to load resources from unauthorized domain"],
            "primary_property": "$csp_violated_directive",
        },
        "Application opened": {
            "label": "Application opened",
            "description": "When a user opens the mobile app, either at launch or on a return from the background. `from_background` is `true` for a return from the background.",
        },
        "Application backgrounded": {
            "label": "Application backgrounded",
            "description": "When a user puts the mobile app in the background.",
        },
        "Application updated": {
            "label": "Application updated",
            "description": "When a user upgrades the mobile app.",
        },
        "Application installed": {
            "label": "Application installed",
            "description": "When a user installs the mobile app.",
        },
        "Application became active": {
            "label": "Application became active",
            "description": "When a user brings the mobile app back to the foreground. Sent by posthog-react-native before 5.0; 5.0 and the native SDKs send `Application Opened` with `from_background: true` instead.",
        },
        "Deep link opened": {
            "label": "Deep link opened",
            "description": "When a user opens the mobile app via a deep link.",
            "primary_property": "url",
        },
        # Canonical @posthog/mcp SDK events, and the only MCP events to build on. They cover all
        # traffic since 2026-06-16; the legacy non-`$` names below are frozen (older history only).
        "$mcp_tool_call": {
            "label": "MCP tool call",
            "description": "Fires every time an MCP server tool is invoked via @posthog/mcp. Includes the tool name, wall-clock duration, error state, and (when the client supplied a context argument) the agent's stated intent. Canonical replacement for the legacy `mcp_tool_call`.",
            "primary_property": "$mcp_tool_name",
        },
        "$mcp_tools_list": {
            "label": "MCP tools listed",
            "description": "Fires when an MCP client requests the list of available tools. Useful for measuring discovery — whether new clients are finding the server. Canonical replacement for the legacy `mcp_tools_list`.",
        },
        "$mcp_initialize": {
            "label": "MCP initialize",
            "description": "Fires when an MCP client completes the handshake with the server. Carries the client and server name/version so you can break down usage by client. Canonical replacement for the legacy `mcp_initialize`.",
        },
        "$mcp_resources_list": {
            "label": "MCP resources listed",
            "description": "Fires when an MCP client requests the list of available resources.",
        },
        "$mcp_resource_read": {
            "label": "MCP resource read",
            "description": "Fires when an MCP resource is fetched by a client. Includes the resource name.",
            "primary_property": "$mcp_resource_name",
        },
        "$mcp_prompts_list": {
            "label": "MCP prompts listed",
            "description": "Fires when an MCP client requests the list of available prompts.",
        },
        "$mcp_prompt_get": {
            "label": "MCP prompt fetched",
            "description": "Fires when an MCP prompt is fetched by a client. Includes the prompt name.",
            "primary_property": "$mcp_resource_name",
        },
        "$mcp_custom": {
            "label": "MCP custom event",
            "description": "A custom MCP analytics event emitted by a server through the SDK's custom-event API. Properties depend on what the caller passed.",
        },
        "$mcp_auth_failed": {
            "label": "MCP auth failed",
            "description": "Fires when an MCP request is refused before a session is established, because the credential was rejected or lacked a required scope. Emitted by PostHog's own MCP server rather than the SDK, so it is absent for customer-instrumented servers. Carries `$mcp_auth_failure_reason`, `$mcp_auth_method`, and the client identity, so connectors stuck re-authorizing are visible instead of appearing as an absence of traffic. Not a tool-call failure: it never sets `$mcp_is_error`.",
            "primary_property": "$mcp_auth_failure_reason",
        },
        "$mcp_missing_capability": {
            "label": "MCP missing capability",
            "description": "Fires when an agent reports functionality it couldn't find via the `get_more_tools` virtual tool (when `reportMissing` is enabled). Carries the agent's reasoning in `$mcp_intent` — a capability gap, not a tool invocation.",
        },
        "$mcp_feedback": {
            "label": "MCP feedback",
            "description": "Fires when an agent sends feedback through the `send_feedback` virtual tool (when `collectFeedback` is enabled): a capability it needed that no tool provides, a tool that failed or misled it, or praise. Carries `$mcp_feedback_type`, `$mcp_feedback_summary`, and the other `$mcp_feedback_*` properties; the summary and details double as `$mcp_intent`. Never also counted as a `$mcp_tool_call`. Supersedes `$mcp_missing_capability` for new integrations.",
            "primary_property": "$mcp_feedback_type",
        },
        # LEGACY MCP event names (non-`$`) — DO NOT USE. Dual-emitted through the cutover, now
        # stopped; query only for pre-2026-06-16 history. `ignored_in_assistant` hides them from
        # the AI assistant so it doesn't steer people onto them.
        "mcp_tool_call": {
            "label": "MCP tool call (legacy)",
            "description": "LEGACY — do not use. Superseded by `$mcp_tool_call`, which covers all MCP traffic from 2026-06-16 on. Query this only for historical tool calls before that date.",
            "ignored_in_assistant": True,
        },
        "mcp_tools_list": {
            "label": "MCP tools listed (legacy)",
            "description": "LEGACY — do not use. Superseded by `$mcp_tools_list`, which covers all MCP traffic from 2026-06-16 on. Query this only for historical data before that date.",
            "ignored_in_assistant": True,
        },
        "mcp_initialize": {
            "label": "MCP initialize (legacy)",
            "description": "LEGACY — do not use. Superseded by `$mcp_initialize`, which covers all MCP traffic from 2026-06-16 on. Query this only for historical data before that date.",
            "ignored_in_assistant": True,
        },
        "mcp_resources_list": {
            "label": "MCP resources listed (legacy)",
            "description": "LEGACY — do not use. Superseded by `$mcp_resources_list`, which covers all MCP traffic from 2026-06-16 on. Query this only for historical data before that date.",
            "ignored_in_assistant": True,
        },
        "mcp_resource_read": {
            "label": "MCP resource read (legacy)",
            "description": "LEGACY — do not use. Superseded by `$mcp_resource_read`, which covers all MCP traffic from 2026-06-16 on. Query this only for historical data before that date.",
            "ignored_in_assistant": True,
        },
        "mcp_prompts_list": {
            "label": "MCP prompts listed (legacy)",
            "description": "LEGACY — do not use. Superseded by `$mcp_prompts_list`, which covers all MCP traffic from 2026-06-16 on. Query this only for historical data before that date.",
            "ignored_in_assistant": True,
        },
        "mcp_prompt_get": {
            "label": "MCP prompt fetched (legacy)",
            "description": "LEGACY — do not use. Superseded by `$mcp_prompt_get`, which covers all MCP traffic from 2026-06-16 on. Query this only for historical data before that date.",
            "ignored_in_assistant": True,
        },
        "mcp_custom": {
            "label": "MCP custom event (legacy)",
            "description": "LEGACY — do not use. Superseded by `$mcp_custom`, which covers all MCP traffic from 2026-06-16 on. Query this only for historical data before that date.",
            "ignored_in_assistant": True,
        },
        "posthog_identify": {
            "label": "MCP identify (legacy)",
            "description": "LEGACY — do not use. Superseded by the canonical `$identify` emitted by @posthog/mcp, which covers all MCP traffic from 2026-06-16 on. Query this only for historical data before that date.",
            "ignored_in_assistant": True,
        },
        # Oldest MCP events — LEGACY, DO NOT USE. Predate the `$mcp_*` SDK. The in-tree names have
        # stopped; the mcpcat `mcp tool call` / `mcp tool response` still trickle in from the
        # external mcpcat integration until it is switched off. Query only for pre-2026-06-16 history.
        "mcp init": {
            "label": "MCP init (legacy)",
            "description": "LEGACY — do not use. MCP initialization event from the retired mcpcat library. Superseded by `$mcp_initialize`. Query this only for historical data before 2026-06-16.",
            "ignored_in_assistant": True,
        },
        "mcp_mcpcat:identify": {
            "label": "MCP identify — mcpcat (legacy)",
            "description": "LEGACY — do not use. Identify event from the retired mcpcat library. Superseded by the canonical `$identify` emitted by @posthog/mcp. Query this only for historical data before 2026-06-16.",
            "ignored_in_assistant": True,
        },
        "mcp_posthog:identify": {
            "label": "MCP identify — in-tree (legacy)",
            "description": "LEGACY — do not use. Identify event from PostHog's retired in-tree MCP analytics path. Superseded by the canonical `$identify` emitted by @posthog/mcp. Query this only for historical data before 2026-06-16.",
            "ignored_in_assistant": True,
        },
        "mcp_tool_called": {
            "label": "MCP tool called — in-tree (legacy)",
            "description": "LEGACY — do not use. Tool-call event from PostHog's retired in-tree MCP analytics path. Superseded by `$mcp_tool_call`. Query this only for historical data before 2026-06-16.",
            "ignored_in_assistant": True,
        },
        "mcp tool call": {
            "label": "MCP tool call — mcpcat (legacy)",
            "description": "LEGACY — do not use. Tool-call event from the external mcpcat integration (still trickling in until that integration is switched off). Superseded by `$mcp_tool_call`, which covers all traffic from 2026-06-16 on. Query this only for older historical data.",
            "ignored_in_assistant": True,
        },
        "mcp tool response": {
            "label": "MCP tool response — mcpcat (legacy)",
            "description": "LEGACY — do not use. Tool-response event from the external mcpcat integration (still trickling in until that integration is switched off). Responses now ride inline on `$mcp_tool_call` (under `$mcp_response`). Query this only for older historical data.",
            "ignored_in_assistant": True,
        },
        "mcp project switched": {
            "label": "MCP project switched",
            "description": "Fires when a user switches the active project in their MCP session.",
        },
        "mcp organization switched": {
            "label": "MCP organization switched",
            "description": "Fires when a user switches the active organization in their MCP session.",
        },
        "mcp feedback submitted": {
            "label": "MCP feedback submitted",
            "description": "Fires when feedback is submitted through the MCP server's feedback tool — about any PostHog product, the MCP server itself, or the docs.",
        },
        "$snapshot": {
            "label": "Session recording snapshot",
            "description": "Carries session replay data to the backend. These events do not contribute to event counts.",
            "ignored_in_assistant": True,
        },
        "$error_tracking_issue_created": {
            "label": "Error tracking issue created",
            "description": "Fires when a new error tracking issue is created from an incoming exception.",
        },
        "$error_tracking_issue_reopened": {
            "label": "Error tracking issue reopened",
            "description": "Fires when a previously resolved error tracking issue is seen again and reopened.",
        },
        "$error_tracking_issue_spiking": {
            "label": "Error tracking issue spiking",
            "description": "Fires when an error tracking issue's volume spikes above its expected rate.",
        },
        "$error_tracking_issue_resolved": {
            "label": "Error tracking issue resolved",
            "description": "Fires when an error tracking issue is marked as resolved.",
        },
        "$error_tracking_issue_suppressed": {
            "label": "Error tracking issue suppressed",
            "description": "Fires when an error tracking issue is marked as suppressed.",
        },
        "$error_tracking_issue_assigned": {
            "label": "Error tracking issue assigned",
            "description": "Fires when an error tracking issue is assigned to a user or role.",
        },
        "$error_tracking_issue_unassigned": {
            "label": "Error tracking issue unassigned",
            "description": "Fires when an error tracking issue's assignee is removed.",
        },
        "$error_tracking_issue_merged": {
            "label": "Error tracking issue merged",
            "description": "Fires when error tracking issues are merged into another issue.",
        },
        "$error_tracking_issue_split": {
            "label": "Error tracking issue split",
            "description": "Fires when fingerprints are split out of an error tracking issue into new issues.",
        },
        "$signals_report_ready": {
            "label": "Inbox report ready",
            "description": "Fires when a self-driving Inbox report becomes ready. Destinations use it to act on a new report.",
        },
        "$conversation_message_sent": {
            "label": "Conversation message sent",
            "description": "Fires when a message is sent in a support conversation.",
        },
        "$conversation_private_message_sent": {
            "label": "Conversation private message sent",
            "description": "Fires when a team member sends a private note in a support conversation.",
        },
        "$conversation_message_received": {
            "label": "Conversation message received",
            "description": "Fires when a message is received in a support conversation.",
        },
        "$conversation_ticket_created": {
            "label": "Conversation ticket created",
            "description": "Fires when a new support conversation ticket is created.",
        },
        "$conversation_ticket_assigned": {
            "label": "Conversation ticket assigned",
            "description": "Fires when a support conversation ticket is assigned to an actor.",
        },
        "$conversation_ticket_status_changed": {
            "label": "Conversation ticket status changed",
            "description": "Fires when the status of a support conversation ticket changes.",
        },
        "$conversation_ticket_priority_changed": {
            "label": "Conversation ticket priority changed",
            "description": "Fires when the priority of a support conversation ticket changes.",
        },
        "$conversation_ticket_tag_added": {
            "label": "Conversation ticket tag added",
            "description": "Fires when a tag is added to a support conversation ticket.",
        },
        "$slack_message_received": {
            "label": "Slack message received",
            "description": "Fires when a message is posted in a Slack channel PostHog is connected to.",
        },
        # Descriptions here must stay in step with the matching workflow email metric definitions in
        # products/workflows/frontend/Workflows/workflowMetricsSummaryLogic.ts, since the two surfaces
        # count the same thing.
        "$workflows_email_sent": {
            "label": "Workflow email sent",
            "description": "Fires when a workflow sends an email to a recipient.",
        },
        "$workflows_email_delivered": {
            "label": "Workflow email delivered",
            "description": "Fires when a workflow email reaches the recipient's inbox, confirmed by their mail server accepting it.",
        },
        "$workflows_email_failed": {
            "label": "Workflow email failed",
            "description": "Fires when a workflow email could not be sent. This covers a failed call to the email provider, a template that did not render, a message the provider rejected for containing a virus, and a misconfigured email step, such as a sender that no longer exists or a domain that is not verified.",
        },
        "$workflows_email_opened": {
            "label": "Workflow email opened",
            "description": "Fires when a recipient opens a workflow email. Emails sent without open tracking can never record an open, so they are missing from this count.",
        },
        "$workflows_email_link_clicked": {
            "label": "Workflow email link clicked",
            "description": "Fires when a recipient clicks a link in a workflow email. Emails sent without click tracking can never record a click, so they are missing from this count.",
        },
        "$workflows_email_bounced": {
            "label": "Workflow email bounced",
            "description": 'Fires when a workflow email bounces. The `$bounce_type` property holds `hard` when the address will never accept mail (it is also added to the suppression list), `soft` when the failure is temporary such as a full mailbox, and `unknown` when the provider could not tell. `$bounce_sub_type` holds the provider\'s own reason, such as "MailboxFull". Bounces recorded before these properties shipped carry neither.',
        },
        "$workflows_email_blocked": {
            "label": "Workflow email marked as spam",
            "description": 'Fires when a recipient reports a workflow email as spam. Despite the event name, this does not count blocked mail: it counts spam complaints that mailbox providers pass back through their feedback loops. Gmail does not send those reports, so a Gmail user marking an email as spam is not counted here. Workflow metrics show the same count as "Marked as spam".',
        },
        "$workflows_email_unsubscribed": {
            "label": "Workflow email unsubscribed",
            "description": "Fires when a recipient unsubscribes from workflow emails, through the one-click unsubscribe link or the preferences page. The `category` property holds the message category they left, or `$all` when they opted out of everything.",
        },
        "$email_received": {
            "label": "Email received",
            "description": "Fires when an address set up for receiving in Workflows gets an email. It holds details such as sender and subject, never the body. Filtered spam and auto-replies don't fire it.",
        },
        "$workflows_email_tracking_consent_updated": {
            "label": "Workflow email tracking consent updated",
            "description": "Fires when a recipient changes whether workflow emails can track their opens and clicks, on the email preferences page.",
        },
    },
    "elements": {
        "tag_name": {
            "label": "Tag name",
            "description": "HTML tag name of the element which you want to filter.",
            "examples": ["a", "button", "input"],
        },
        "selector": {
            "label": "CSS selector",
            "description": "Select any element by CSS selector.",
            "examples": ["div > a", "table td:nth-child(2)", ".my-class"],
        },
        "text": {
            "label": "Text",
            "description": "Filter on the inner text of the HTML element.",
        },
        "href": {
            "label": "Target (href)",
            "description": "Filter on the `href` attribute of the element.",
            "examples": ["https://posthog.com/about"],
        },
    },
    "metadata": {
        "distinct_id": {
            "label": "Distinct ID",
            "description": "The current distinct ID of the user.",
            "examples": ["16ff262c4301e5-0aa346c03894bc-39667c0e-1aeaa0-16ff262c431767"],
        },
        "timestamp": {
            "label": "Timestamp",
            "description": "Time the event happened.",
            "examples": ["2023-05-20T15:30:00Z"],
            "system": True,
            "ignored_in_assistant": True,  # Timestamp is not a filterable property
        },
        "event": {
            "label": "Event",
            "description": "The name of the event.",
            "examples": ["$pageview"],
            "system": True,
            "ignored_in_assistant": True,
        },
        "person_id": {
            "label": "Person ID",
            "description": "The ID of the person, depending on the person properties mode.",
            "examples": ["16ff262c4301e5-0aa346c03894bc-39667c0e-1aeaa0-16ff262c431767"],
        },
        "person_mode": {
            "label": "Person mode",
            "description": "The person mode determined during ingestion: full (identified user with properties), propertyless (anonymous user), or force_upgrade (anonymous event linked to an already identified user). Used in usage reports.",
            "examples": ["full", "propertyless", "force_upgrade"],
            "system": True,
            "ignored_in_assistant": True,
        },
    },
    "event_properties": {
        "$email_received_id": {
            "label": "Received email ID",
            "description": "The received email's ID. Fetch its body and attachments from the received email API with it.",
            "type": "String",
        },
        "$email_from": {
            "label": "Email from",
            "description": "The address in the From header of a received email. The sender can forge it unless `$email_sender_verified` is true.",
            "type": "String",
        },
        "$email_from_name": {
            "label": "Email from name",
            "description": "The display name in the From header of a received email. The sender chooses it freely.",
            "type": "String",
        },
        "$email_envelope_from": {
            "label": "Email return path",
            "description": "The return path of a received email.",
            "type": "String",
        },
        "$email_recipient": {
            "label": "Email recipient",
            "description": "The address of this project that a received email was delivered to. With several, the first of `$email_recipients`.",
            "type": "String",
        },
        "$email_recipients": {
            "label": "Email recipients",
            "description": "Every address of this project that a received email was delivered to.",
            "type": "String",
        },
        "$email_to_addresses": {
            "label": "Email to addresses",
            "description": "The addresses in the To header of a received email.",
            "type": "String",
        },
        "$email_message_id": {
            "label": "Email message ID",
            "description": "The ID of a transactional email or a received email in the email log and its API.",
            "type": "String",
        },
        "$email_internet_message_id": {
            "label": "Email Message-ID header",
            "description": "The Message-ID header of a received email, as the sender's mail server set it.",
            "type": "String",
        },
        "$email_in_reply_to": {
            "label": "Email in reply to",
            "description": "The In-Reply-To header of a received email.",
            "type": "String",
        },
        "$email_is_reply": {
            "label": "Email is a reply",
            "description": "True when a received email answers an earlier email.",
            "type": "Boolean",
        },
        "$email_spf": {
            "label": "Email SPF result",
            "description": "What the SPF check on a received email found: `pass`, `fail`, `gray` or `processing_failed`.",
            "type": "String",
        },
        "$email_dkim": {
            "label": "Email DKIM result",
            "description": "What the DKIM check on a received email found: `pass`, `fail`, `gray` or `processing_failed`.",
            "type": "String",
        },
        "$email_dmarc": {
            "label": "Email DMARC result",
            "description": "What the DMARC check on a received email found: `pass`, `fail`, `gray` or `processing_failed`.",
            "type": "String",
        },
        "$email_spam_verdict": {
            "label": "Email spam verdict",
            "description": "What the spam scan of a received email found.",
            "type": "String",
        },
        "$email_virus_verdict": {
            "label": "Email virus verdict",
            "description": "What the virus scan of a received email found.",
            "type": "String",
        },
        "$email_sender_verified": {
            "label": "Email sender verified",
            "description": "True when the mail server checks prove the From domain of a received email.",
            "type": "Boolean",
        },
        "$email_attachment_count": {
            "label": "Email attachment count",
            "description": "How many attachments a received email has.",
            "type": "Numeric",
        },
        "$email_size_bytes": {
            "label": "Email size",
            "description": "The size of a received email, in bytes.",
            "type": "Numeric",
        },
        "$email_original_message_id": {
            "label": "Email original message ID",
            "description": (
                "The transactional email that a received email answers. Empty when none was matched. "
                "It comes from headers the sender controls, so it's a hint about the thread and not proof."
            ),
            "type": "String",
        },
        "$email_original_workflow_id": {
            "label": "Email original workflow ID",
            "description": "The workflow behind the transactional email that a received email answers.",
            "type": "String",
        },
        "$email_match_method": {
            "label": "Email match method",
            "description": "How a received email was tied to the email it answers: `in_reply_to`, `references` or `none`.",
            "type": "String",
        },
        "$email_body_included": {
            "label": "Email body included",
            "description": "Always false: the event holds no body. Fetch it from `$email_content_url`.",
            "type": "Boolean",
        },
        "$email_content_url": {
            "label": "Email content URL",
            "description": "The API path that returns the body, headers and attachments of a received email.",
            "type": "String",
        },
        "$session_recording_masking": {
            "label": "Replay config - masking",
            "description": "The masking configuration for the session recording.",
            "type": "String",
            "used_for_debug": True,
        },
        "$sdk_debug_session_start": {
            "label": "Session start",
            "description": "The timestamp of the session start for the current session id. Not necessarily the same as SDK init time.",
            "type": "Numeric",
            "used_for_debug": True,
        },
        "$sdk_debug_current_session_duration": {
            "label": "Current session duration",
            "description": "The current session duration in milliseconds.",
            "type": "Numeric",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_event_trigger_status": {
            "label": "event trigger status",
            "description": "The status of the recording event trigger.",
            "examples": ["trigger_disabled", "trigger_pending", "trigger_matched"],
            "type": "String",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_linked_flag_trigger_status": {
            "label": "linked flag trigger status",
            "description": "The status of the linked flag trigger.",
            "examples": ["trigger_disabled", "trigger_pending", "trigger_matched"],
            "type": "String",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_remote_trigger_matching_config": {
            "label": "remote trigger matching config",
            "description": "Whether to match on all or any triggers.",
            "examples": ["all", "any"],
            "type": "String",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_url_trigger_status": {
            "label": "URL trigger status",
            "description": "The status of the recording url trigger.",
            "examples": ["trigger_disabled", "trigger_pending", "trigger_matched"],
            "type": "String",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_trigger_groups_count": {
            "label": "Recording trigger groups count",
            "description": "The number of V2 recording trigger groups configured for this project.",
            "examples": [2],
            "type": "Numeric",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_matched_recording_trigger_groups": {
            "label": "Matched recording trigger groups",
            "description": "The V2 recording trigger groups evaluated for this session, including each group's name and whether it matched and was sampled.",
            "used_for_debug": True,
        },
        "$sdk_debug_rrweb_start_attempted": {
            "label": "rrweb start attempted",
            "description": "Whether the SDK attempted to start the rrweb recorder for this session.",
            "type": "Boolean",
            "used_for_debug": True,
        },
        "$sdk_debug_rrweb_attached": {
            "label": "rrweb attached",
            "description": "Whether the rrweb recorder is currently attached and capturing for this session.",
            "type": "Boolean",
            "used_for_debug": True,
        },
        "$sdk_debug_error_capturing_properties": {
            "label": "Error capturing properties",
            "description": "An error message recorded if the SDK threw while gathering properties for an event.",
            "type": "String",
            "used_for_debug": True,
        },
        "$replay_override_sampling": {
            "label": "Replay sampling overridden",
            "description": "Recording was force-started, ignoring the sampling config (e.g. via startSessionRecording({ sampling: true })).",
            "type": "Boolean",
            "used_for_debug": True,
        },
        "$replay_override_linked_flag": {
            "label": "Replay linked flag overridden",
            "description": "Recording was force-started, ignoring the linked flag config (e.g. via startSessionRecording({ linked_flag: true })).",
            "type": "Boolean",
            "used_for_debug": True,
        },
        "$replay_override_url_trigger": {
            "label": "Replay URL trigger overridden",
            "description": "Recording was force-started, ignoring the URL trigger config (e.g. via startSessionRecording({ trigger: 'url' })).",
            "type": "Boolean",
            "used_for_debug": True,
        },
        "$replay_override_event_trigger": {
            "label": "Replay event trigger overridden",
            "description": "Recording was force-started, ignoring the event trigger config (e.g. via startSessionRecording({ trigger: 'event' })).",
            "type": "Boolean",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_full_snapshots": {
            "label": "Replay full snapshots debug info",
            "description": "Debug information about full snapshots in the replay session.",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_rrweb_error": {
            "label": "Replay rrweb error",
            "description": "An error reported by the rrweb session recording library while capturing the replay.",
            "used_for_debug": True,
        },
        "$sdk_debug_recording_script_not_loaded": {
            "label": "Recording script not loaded",
            "description": "Recording script not loaded. This can be caused by ad blockers.",
            "used_for_debug": True,
        },
        "$debug_first_full_snapshot_timestamp": {
            "label": "First full snapshot timestamp",
            "description": "The timestamp of the first full snapshot in the replay session.",
            "type": "Numeric",
            "used_for_debug": True,
        },
        "$product_tours_enabled_server_side": {
            "label": "Product tours enabled server side",
            "description": "Whether product tours are enabled server-side.",
            "type": "Boolean",
            "used_for_debug": True,
        },
        "$sess_rec_flush_size": {
            "label": "Estimated bytes flushed",
            "description": "Estimated size in bytes of flushed recording data so far in this session. Added to events as a debug property.",
            "type": "Numeric",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_flushed_size": {
            "label": "Estimated bytes flushed",
            "description": "Estimated size in bytes of flushed recording data so far in this session. Added to events as a debug property.",
            "type": "Numeric",
            "used_for_debug": True,
        },
        "$session_recording_remote_config": {
            "label": "Session recording remote config received",
            "description": "The remote config for session recording received from the server (or loaded from storage).",
            "used_for_debug": True,
        },
        "$initialization_time": {
            "label": "initialization time",
            "description": "The iso formatted timestamp of SDK initialization.",
            "type": "String",
            "used_for_debug": True,
        },
        "$config_defaults": {
            "label": "Config defaults",
            "description": "The version of the PostHog config defaults that were used when capturing the event.",
            "type": "String",
            "used_for_debug": True,
        },
        "$python_runtime": {
            "label": "Python runtime",
            "description": "The Python runtime that was used to capture the event.",
            "examples": ["CPython"],
            "system": True,
            "ignored_in_assistant": True,
        },
        "$python_version": {
            "label": "Python version",
            "description": "The Python version that was used to capture the event.",
            "examples": ["3.11.5"],
            "system": True,
            "ignored_in_assistant": True,
        },
        "$go_version": {
            "label": "Go version",
            "description": "The Go version that was used to capture the event.",
            "examples": ["go1.23.0"],
            "system": True,
            "ignored_in_assistant": True,
        },
        "$react_native_version": {
            "label": "React Native version",
            "description": "The React Native version of the app that captured the event.",
            "examples": ["0.79.6"],
            "system": True,
            "ignored_in_assistant": True,
        },
        "$flutter_version": {
            "label": "Flutter version",
            "description": "The Flutter version of the app that captured the event.",
            "examples": ["3.44.1"],
            "system": True,
            "ignored_in_assistant": True,
        },
        "$sdk_debug_replay_internal_buffer_length": {
            "label": "Replay internal buffer length",
            "description": "Useful for debugging. The internal buffer length for replay.",
            "examples": ["100"],
            "system": True,
            "ignored_in_assistant": True,
            "used_for_debug": True,
        },
        "$sdk_debug_replay_internal_buffer_size": {
            "label": "Replay internal buffer size",
            "description": "Useful for debugging. The internal buffer size for replay.",
            "examples": ["100"],
            "system": True,
            "ignored_in_assistant": True,
            "used_for_debug": True,
        },
        "$sdk_debug_extensions_init_method": {
            "label": "PostHog.js extensions init method",
            "description": "The method used to initialize PostHog.js extensions.",
            "examples": ["deferred", "synchronous"],
            "type": "String",
            "used_for_debug": True,
        },
        "$sdk_debug_extensions_init_time_ms": {
            "label": "PostHog.js extensions init time (ms)",
            "description": "The time taken to initialize PostHog.js extensions in milliseconds.",
            "examples": [150],
            "type": "Numeric",
            "used_for_debug": True,
        },
        "$sdk_debug_retry_queue_size": {
            "label": "Retry queue size",
            "description": "Useful for debugging. The size of the retry queue.",
            "examples": ["100"],
            "system": True,
            "ignored_in_assistant": True,
            "used_for_debug": True,
        },
        "$sdk_debug_pending_queue_size": {
            "label": "Pending queue size",
            "description": "Useful for debugging. The depth of the mobile SDK's single disk-backed event queue, which handles both normal batching and retry backoff. Mobile SDKs report this instead of the retry queue size.",
            "examples": ["100"],
            "system": True,
            "ignored_in_assistant": True,
            "used_for_debug": True,
        },
        "$sdk_debug_replay_flush_hold_reason": {
            "label": "Replay flush hold reason",
            "description": "Why session replay is holding its buffer instead of flushing. Mobile SDKs attach it only while the recording status is buffering.",
            "examples": [
                "awaiting_remote_config",
                "below_minimum_duration",
                "no_interaction_since_recording_started",
                "no_interaction_since_session_rotated",
            ],
            "type": "String",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_capture_mode": {
            "label": "Replay capture mode",
            "description": "How the mobile SDK captures the screen for session replay.",
            "examples": ["screenshot", "wireframe"],
            "type": "String",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_throttle_delay_ms": {
            "label": "Replay throttle delay (ms)",
            "description": "The configured session replay throttle delay in milliseconds on mobile SDKs.",
            "examples": [1000],
            "type": "Numeric",
            "used_for_debug": True,
        },
        "$sdk_debug_replay_pending_trigger_conditions": {
            "label": "Replay pending trigger conditions",
            "description": "The configured recording trigger conditions that are not yet satisfied, such as a linked flag or an event trigger.",
            "used_for_debug": True,
        },
        "$last_posthog_reset": {
            "label": "Timestamp of last call to `Reset` in the web sdk",
            "description": "The timestamp of the last call to `Reset` in the web SDK. This can be useful for debugging.",
            "ignored_in_assistant": True,
            "system": True,
            "used_for_debug": True,
        },
        # do we need distinct_id and $session_duration here in the back end?
        "$copy_type": {
            "label": "Copy type",
            "description": "Type of copy event.",
            "examples": ["copy", "cut"],
            "ignored_in_assistant": True,
        },
        "$selected_content": {
            "label": "Copied content",
            "description": "The content that was selected when the user copied or cut.",
            "ignored_in_assistant": True,
        },
        "$set": {
            "label": "Set person properties",
            "description": "Person properties to be set. Sent as `$set`. You can't filter or break down by this. Use the person property it sets instead.",
            "ignored_in_assistant": True,
        },
        "$set_once": {
            "label": "Set person properties once",
            "description": "Person properties to be set if not set already (i.e. first-touch). Sent as `$set_once`. You can't filter or break down by this. Use the person property it sets instead.",
            "ignored_in_assistant": True,
        },
        "$pageview_id": {
            "label": "Pageview ID",
            "description": "PostHog's internal ID for matching events to a pageview.",
            "system": True,
            "ignored_in_assistant": True,
        },
        "$autocapture_disabled_server_side": {
            "label": "Autocapture disabled server-side",
            "description": "If autocapture has been disabled server-side.",
            "system": True,
            "ignored_in_assistant": True,
        },
        "$console_log_recording_enabled_server_side": {
            "label": "Console log recording enabled server-side",
            "description": "If console log recording has been enabled server-side.",
            "system": True,
            "ignored_in_assistant": True,
        },
        "$session_entry__kx": {
            "description": "Klaviyo Tracking ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry _kx",
            "ignored_in_assistant": True,
        },
        "$session_entry_dclid": {
            "description": "DoubleClick ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry dclid",
            "ignored_in_assistant": True,
        },
        "$session_entry_epik": {
            "description": "Pinterest Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry epik",
            "ignored_in_assistant": True,
        },
        "$session_entry_fbclid": {
            "description": "Facebook Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry fbclid",
            "ignored_in_assistant": True,
        },
        "$session_entry_gad_source": {
            "description": "Google Ads Source Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry gad_source",
            "ignored_in_assistant": True,
        },
        "$session_entry_gbraid": {
            "description": "Google Ads, web to app Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry gbraid",
            "ignored_in_assistant": True,
        },
        "$session_entry_gclid": {
            "description": "Google Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry gclid",
            "ignored_in_assistant": True,
        },
        "$session_entry_gclsrc": {
            "description": "Google Click Source Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry gclsrc",
            "ignored_in_assistant": True,
        },
        "$session_entry_host": {
            "description": "The hostname of the Current URL. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["example.com", "localhost:8000"],
            "label": "Session entry Host",
            "ignored_in_assistant": True,
        },
        "$session_entry_igshid": {
            "description": "Instagram Share ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry igshid",
            "ignored_in_assistant": True,
        },
        "$session_entry_irclid": {
            "description": "Impact Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry irclid",
            "ignored_in_assistant": True,
        },
        "$session_entry_li_fat_id": {
            "description": "LinkedIn First-Party Ad Tracking ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry li_fat_id",
            "ignored_in_assistant": True,
        },
        "$session_entry_mc_cid": {
            "description": "Mailchimp Campaign ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry mc_cid",
            "ignored_in_assistant": True,
        },
        "$session_entry_msclkid": {
            "description": "Microsoft Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry msclkid",
            "ignored_in_assistant": True,
        },
        "$session_entry_pathname": {
            "description": "The path of the Current URL, which means everything in the url after the domain. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["/pricing", "/about-us/team"],
            "label": "Session entry Path name",
            "ignored_in_assistant": True,
        },
        "$session_entry_qclid": {
            "description": "Quora Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry qclid",
            "ignored_in_assistant": True,
        },
        "$session_entry_rdt_cid": {
            "description": "Reddit Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry rdt_cid",
            "ignored_in_assistant": True,
        },
        "$session_entry_referrer": {
            "description": "URL of where the user came from. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["https://google.com/search?q=posthog&rlz=1C..."],
            "label": "Session entry Referrer URL",
            "ignored_in_assistant": True,
        },
        "$session_entry_referring_domain": {
            "description": "Domain of where the user came from. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["google.com", "facebook.com"],
            "label": "Session entry Referring domain",
            "ignored_in_assistant": True,
        },
        "$session_entry_sccid": {
            "description": "Snapchat Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry sccid",
            "ignored_in_assistant": True,
        },
        "$session_entry_ttclid": {
            "description": "TikTok Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry ttclid",
            "ignored_in_assistant": True,
        },
        "$session_entry_twclid": {
            "description": "Twitter Click ID Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry twclid",
            "ignored_in_assistant": True,
        },
        "$session_entry_url": {
            "description": "The URL visited at the time of the event. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["https://example.com/interesting-article?parameter=true"],
            "label": "Session entry Current URL",
            "ignored_in_assistant": True,
        },
        "$session_entry_utm_campaign": {
            "description": "UTM campaign tag. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["feature launch", "discount"],
            "label": "Session entry UTM campaign",
            "ignored_in_assistant": True,
        },
        "$session_entry_utm_content": {
            "description": "UTM content tag. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["bottom link", "second button"],
            "label": "Session entry UTM content",
            "ignored_in_assistant": True,
        },
        "$session_entry_utm_medium": {
            "description": "UTM medium tag. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["Social", "Organic", "Paid", "Email"],
            "label": "Session entry UTM medium",
            "ignored_in_assistant": True,
        },
        "$session_entry_utm_source": {
            "description": "UTM source tag. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["Google", "Bing", "Twitter", "Facebook"],
            "label": "Session entry UTM source",
            "ignored_in_assistant": True,
        },
        "$session_entry_utm_term": {
            "description": "UTM term tag. Captured at the start of the session and remains constant for the duration of the session.",
            "examples": ["free goodies"],
            "label": "Session entry UTM term",
            "ignored_in_assistant": True,
        },
        "$session_entry_wbraid": {
            "description": "Google Ads, app to web Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry wbraid",
            "ignored_in_assistant": True,
        },
        "$session_entry_ph_keyword": {
            "description": "PostHog keyword tracking parameter. Captured at the start of the session and remains constant for the duration of the session.",
            "label": "Session entry ph_keyword",
            "ignored_in_assistant": True,
        },
        "$session_recording_recorder_version_server_side": {
            "label": "Session recording recorder version server-side",
            "description": "The version of the session recording recorder that is enabled server-side.",
            "examples": ["v2"],
            "system": True,
            "ignored_in_assistant": True,
            "used_for_debug": True,
        },
        "$session_is_sampled": {
            "label": "Whether the session is sampled",
            "description": "Whether the session is sampled for session recording.",
            "examples": ["true", "false"],
            "system": True,
            "ignored_in_assistant": True,
            "used_for_debug": True,
        },
        "$feature_flag_payloads": {
            "label": "Feature flag payloads",
            "description": "Feature flag payloads active in the environment.",
            "ignored_in_assistant": True,
        },
        "$capture_failed_request": {
            "label": "Capture failed request",
            "description": "",
            "ignored_in_assistant": True,
        },
        "$lib_rate_limit_remaining_tokens": {
            "label": "Clientside rate limit remaining tokens",
            "description": "Remaining rate limit tokens for the posthog-js library client-side rate limiting implementation.",
            "examples": ["100"],
            "ignored_in_assistant": True,
            "used_for_debug": True,
        },
        "token": {
            "label": "Token",
            "description": "Token used for authentication.",
            "examples": ["ph_abcdefg"],
            "ignored_in_assistant": True,
        },
        "$exception_types": {
            "label": "Exception type",
            "description": "The type of the exception.",
            "examples": ["TypeError"],
        },
        "$exception_functions": {
            "label": "Exception function",
            "description": "A function contained in the exception.",
        },
        "$exception_values": {"label": "Exception message", "description": "The description of the exception."},
        "$exception_sources": {"label": "Exception source", "description": "A source file included in the exception."},
        "$exception_steps": {
            "label": "Exception steps",
            "description": "Application-defined steps captured before the exception to provide context about the actions leading up to it.",
            "system": True,
        },
        "$exception_list": {
            "label": "Exception list",
            "description": "List of one or more associated exceptions.",
            "system": True,
        },
        "$exception_level": {
            "label": "Exception level",
            "description": "Exception categorized by severity.",
            "examples": ["error"],
        },
        "$exception_fingerprint": {
            "label": "Exception fingerprint",
            "description": "A fingerprint used to group issues, can be set clientside.",
        },
        "$exception_fingerprint_version": {
            "label": "Exception fingerprint version",
            "description": "The version of the fingerprinting algorithm used to group the exception.",
            "system": True,
        },
        "$exception_fingerprint_record": {
            "label": "Exception fingerprint record",
            "description": "The structured fingerprint pieces used to group issues, captured per exception in a chain. Each entry records the type, id, and contributing pieces.",
        },
        "$exception_issue_id": {
            "label": "Exception issue ID",
            "description": "The id of the issue the fingerprint was associated with at ingest time.",
        },
        "$exception_source": {
            "label": "Exception capture source",
            "description": "The SDK integration or runtime hook that captured the exception.",
            "examples": ["panic", "rails", "php_exception_handler"],
        },
        "$exception_handled": {
            "label": "Exception was handled",
            "description": "Whether this was a handled or unhandled exception.",
        },
        "$cymbal_errors": {
            "label": "Exception processing errors",
            "description": "Errors encountered while trying to process exceptions.",
            "system": True,
        },
        "$exception_capture_enabled_server_side": {
            "label": "Exception capture enabled server side",
            "description": "Whether exception autocapture was enabled in remote config.",
        },
        "$ce_version": {
            "label": "$ce_version",
            "description": "",
            "system": True,
        },
        "$anon_distinct_id": {
            "label": "Anon distinct ID",
            "description": "If the user was previously anonymous, their anonymous ID will be set here.",
            "examples": ["16ff262c4301e5-0aa346c03894bc-39667c0e-1aeaa0-16ff262c431767"],
            "system": True,
        },
        "$event_type": {
            "label": "Event type",
            "description": "When the event is an $autocapture event, this specifies what the action was against the element.",
            "examples": ["click", "submit", "change"],
        },
        "$external_click_url": {
            "label": "External click URL",
            "description": "The URL of an external link that was clicked during autocapture. External meaning the URL points to a different host than the page the user was on.",
            "examples": ["https://example.com/some-article"],
        },
        "$insert_id": {
            "label": "Insert ID",
            "description": "Unique insert ID for the event.",
            "system": True,
        },
        "$time": {
            "label": "$time (deprecated)",
            "description": "Use the SQL field `timestamp` instead. This field was previously set on some client side events.",
            "system": True,
            "examples": ["1681211521.345"],
        },
        "$browser_type": {
            "label": "Browser type",
            "description": "This is only added when posthog-js config.opt_out_useragent_filter is true.",
            "examples": ["browser", "bot"],
        },
        "$device_id": {
            "label": "Device ID",
            "description": "Unique ID for that device, consistent even if users are logging in/out.",
            "examples": ["16ff262c4301e5-0aa346c03894bc-39667c0e-1aeaa0-16ff262c431767"],
            "system": True,
        },
        "$replay_minimum_duration": {
            "label": "Replay config - minimum duration",
            "description": "Config for minimum duration before emitting a session recording.",
            "examples": ["1000"],
            "system": True,
            "used_for_debug": True,
        },
        "$replay_sample_rate": {
            "label": "Replay config - sample rate",
            "description": "Config for sampling rate of session recordings.",
            "examples": ["0.1"],
            "system": True,
            "used_for_debug": True,
        },
        "$session_recording_start_reason": {
            "label": "Session recording start reason",
            "description": "Reason for starting the session recording. Useful for e.g. if you have sampling enabled and want to see on batch exported events which sessions have recordings available.",
            "examples": ["sampling_override", "recording_initialized", "linked_flag_match"],
            "system": True,
            "used_for_debug": True,
        },
        "$session_recording_canvas_recording": {
            "label": "Session recording canvas recording",
            "description": "Session recording canvas capture config.",
            "examples": ['{"enabled": false}'],
            "system": True,
            "used_for_debug": True,
        },
        "$session_recording_network_payload_capture": {
            "label": "Session recording network payload capture",
            "description": "Session recording network payload capture config.",
            "examples": ['{"recordHeaders": false}'],
            "system": True,
            "used_for_debug": True,
        },
        "$configured_session_timeout_ms": {
            "label": "Configured session timeout",
            "description": "Configured session timeout in milliseconds.",
            "examples": ["1800000"],
            "system": True,
            "used_for_debug": True,
        },
        "$replay_script_config": {
            "label": "Replay script config",
            "description": "Sets an alternative recorder script for the web sdk.",
            "examples": ['{"script": "recorder-next"}'],
            "system": True,
            "used_for_debug": True,
        },
        "$session_recording_url_trigger_activated_session": {
            "label": "Session recording URL trigger activated session",
            "description": "Session recording URL trigger activated session config. Used by posthog-js to track URL activation of session replay.",
            "system": True,
            "used_for_debug": True,
        },
        "$session_recording_event_trigger_activated_session": {
            "label": "Session recording event trigger activated session",
            "description": "Session recording event trigger activated session config. Used by posthog-js to track event activation of session replay.",
            "system": True,
            "used_for_debug": True,
        },
        "$session_recording_url_trigger_status": {
            "label": "Session recording URL trigger status",
            "description": "Session recording URL trigger status. Used by posthog-js to track URL activation of session replay.",
            "system": True,
            "used_for_debug": True,
        },
        "$recording_status": {
            "label": "Session recording status",
            "description": "The status of session recording at the time the event was captured",
            "system": True,
            "used_for_debug": True,
        },
        "$has_recording": {
            "label": "Has recording",
            "description": "Whether a session recording exists for this event's session. This is a computed property used for display purposes and is not stored on events.",
            "system": True,
            "used_for_debug": True,
        },
        "$geoip_city_name": {
            "label": "City name",
            "description": "Name of the city matched to this event's IP address.",
            "examples": ["Sydney", "Chennai", "Brooklyn"],
        },
        "$geoip_country_name": {
            "label": "Country name",
            "description": "Name of the country matched to this event's IP address.",
            "examples": ["Australia", "India", "United States"],
        },
        "$geoip_country_code": {
            "label": "Country code",
            "description": "Code of the country matched to this event's IP address.",
            "examples": ["AU", "IN", "US"],
        },
        "$geoip_continent_name": {
            "label": "Continent name",
            "description": "Name of the continent matched to this event's IP address.",
            "examples": ["Oceania", "Asia", "North America"],
        },
        "$geoip_continent_code": {
            "label": "Continent code",
            "description": "Code of the continent matched to this event's IP address.",
            "examples": ["OC", "AS", "NA"],
        },
        "$geoip_postal_code": {
            "label": "Postal code",
            "description": "Approximated postal code matched to this event's IP address.",
            "examples": ["2000", "600004", "11211"],
        },
        "$geoip_postal_code_confidence": {
            "label": "Postal code identification confidence score",
            "description": "If provided by the licensed geoip database",
            "examples": ["null", "0.1"],
            "system": True,
            "ignored_in_assistant": True,
        },
        "$geoip_latitude": {
            "label": "Latitude",
            "description": "Approximated latitude matched to this event's IP address.",
            "examples": ["-33.8591", "13.1337", "40.7"],
        },
        "$geoip_longitude": {
            "label": "Longitude",
            "description": "Approximated longitude matched to this event's IP address.",
            "examples": ["151.2", "80.8008", "-73.9"],
        },
        "$geoip_time_zone": {
            "label": "Timezone",
            "description": "Timezone matched to this event's IP address.",
            "examples": ["Australia/Sydney", "Asia/Kolkata", "America/New_York"],
        },
        "$geoip_subdivision_1_name": {
            "label": "Subdivision 1 name",
            "description": "Name of the subdivision matched to this event's IP address.",
            "examples": ["New South Wales", "Tamil Nadu", "New York"],
        },
        "$geoip_subdivision_1_code": {
            "label": "Subdivision 1 code",
            "description": "Code of the subdivision matched to this event's IP address.",
            "examples": ["NSW", "TN", "NY"],
        },
        "$geoip_subdivision_2_name": {
            "label": "Subdivision 2 name",
            "description": "Name of the second subdivision matched to this event's IP address.",
        },
        "$geoip_subdivision_2_code": {
            "label": "Subdivision 2 code",
            "description": "Code of the second subdivision matched to this event's IP address.",
        },
        "$geoip_subdivision_2_confidence": {
            "label": "Subdivision 2 identification confidence score",
            "description": "If provided by the licensed geoip database",
            "examples": ["null", "0.1"],
            "ignored_in_assistant": True,
            "system": True,
        },
        "$geoip_subdivision_3_name": {
            "label": "Subdivision 3 name",
            "description": "Name of the third subdivision matched to this event's IP address.",
        },
        "$geoip_subdivision_3_code": {
            "label": "Subdivision 3 code",
            "description": "Code of the third subdivision matched to this event's IP address.",
        },
        "$geoip_disable": {
            "label": "GeoIP disabled",
            "description": "Whether to skip GeoIP processing for the event.",
        },
        "$geoip_city_confidence": {
            "label": "GeoIP detection city confidence",
            "description": "Confidence level of the city matched to this event's IP address.",
            "examples": ["0.5"],
        },
        "$geoip_country_confidence": {
            "label": "GeoIP detection country confidence",
            "description": "Confidence level of the country matched to this event's IP address.",
            "examples": ["0.5"],
        },
        "$geoip_accuracy_radius": {
            "label": "GeoIP detection accuracy radius",
            "description": "Accuracy radius of the location matched to this event's IP address (in kilometers).",
            "examples": ["50"],
        },
        "$geoip_subdivision_1_confidence": {
            "label": "GeoIP detection subdivision 1 confidence",
            "description": "Confidence level of the first subdivision matched to this event's IP address.",
            "examples": ["0.5"],
        },
        "$el_text": {
            "label": "Element text",
            "description": "The text of the element that was clicked. Only sent with Autocapture events.",
            "examples": ["Click here!"],
        },
        "$app_build": {
            "label": "App build",
            "description": "The build number for the app.",
        },
        "$app_language": {
            "label": "App language",
            "description": "The language the app displays, which can differ from the device's locale.",
            "examples": ["en", "pt-BR"],
        },
        "$app_name": {
            "label": "App name",
            "description": "The name of the app.",
        },
        "$app_namespace": {
            "label": "App namespace",
            "description": "The namespace of the app as identified in the app store.",
            "examples": ["com.posthog.app"],
        },
        "$app_version": {
            "label": "App version",
            "description": "The version of the app.",
        },
        "$device_manufacturer": {
            "label": "Device manufacturer",
            "description": "The manufacturer of the device",
            "examples": ["Apple", "Samsung"],
        },
        "$device_name": {
            "label": "Device name",
            "description": "Name of the device",
            "examples": ["iPhone 12 Pro", "Samsung Galaxy 10"],
        },
        "$is_emulator": {
            "label": "Is emulator",
            "description": "Indicates whether the app is running on an emulator or a physical device",
            "examples": ["true", "false"],
        },
        "$is_mac_catalyst_app": {
            "label": "Is Mac Catalyst app",
            "description": "Indicates whether the app is a Mac Catalyst app running on macOS",
            "examples": ["true", "false"],
        },
        "$is_ios_running_on_mac": {
            "label": "Is iOS app running on Mac",
            "description": "Indicates whether the app is an iOS app running on macOS (Apple Silicon)",
            "examples": ["true", "false"],
        },
        "$locale": {
            "label": "Locale",
            "description": "The locale of the device",
            "examples": ["en-US", "de-DE"],
        },
        "$os_name": {
            "label": "OS name",
            "description": "The Operating System name.",
            "examples": ["iOS", "Android"],
        },
        "$os_version": {
            "label": "OS version",
            "description": "The Operating System version.",
            "examples": ["15.5"],
        },
        "$os_distro": {
            "label": "OS distro",
            "description": "The distribution name in case of Linux.",
            "examples": ["Ubuntu", "Debian", "Fedora"],
        },
        "$timezone": {
            "label": "Timezone",
            "description": "The timezone as reported by the device",
        },
        "$timezone_offset": {
            "label": "Timezone offset",
            "description": "The timezone offset, as reported by the device. Minutes difference from UTC.",
            "type": "Numeric",
        },
        "$touch_x": {
            "label": "Touch X",
            "description": "The location of a Touch event on the X axis",
        },
        "$touch_y": {
            "label": "Touch Y",
            "description": "The location of a Touch event on the Y axis",
        },
        "$plugins_succeeded": {
            "label": "Plugins succeeded",
            "description": "Plugins that successfully processed the event, e.g. edited properties (plugin method `processEvent`).",
        },
        "$groups": {
            "label": "Groups",
            "description": "Relevant groups",
        },
        "$group_0": {
            "label": "Group 1",
            "system": True,
        },
        "$group_1": {
            "label": "Group 2",
            "system": True,
        },
        "$group_2": {
            "label": "Group 3",
            "system": True,
        },
        "$group_3": {
            "label": "Group 4",
            "system": True,
        },
        "$group_4": {
            "label": "Group 5",
            "system": True,
        },
        "$group_set": {
            "label": "Group set",
            "description": "Group properties to be set",
        },
        "$group_key": {
            "label": "Group key",
            "description": "Specified group key",
        },
        "$group_type": {
            "label": "Group type",
            "description": "Specified group type",
        },
        "$window_id": {
            "label": "Window ID",
            "description": "Unique window ID for session recording disambiguation",
            "system": True,
        },
        "$session_id": {
            "label": "Session ID",
            "description": "Unique session ID for session recording disambiguation",
            "system": True,
        },
        "$plugins_failed": {
            "label": "Plugins failed",
            "description": "Plugins that failed to process the event (plugin method `processEvent`).",
        },
        "$plugins_deferred": {
            "label": "Plugins deferred",
            "description": "Plugins to which the event was handed off post-ingestion, e.g. for export (plugin method `onEvent`).",
        },
        "$$plugin_metrics": {
            "label": "Plugin metric",
            "description": "Performance metrics for a given plugin.",
        },
        "$creator_event_uuid": {
            "label": "Creator event ID",
            "description": "Unique ID for the event, which created this person.",
            "examples": ["16ff262c4301e5-0aa346c03894bc-39667c0e-1aeaa0-16ff262c431767"],
        },
        "utm_source": {
            "label": "UTM source",
            "description": "UTM source tag.",
            "examples": ["Google", "Bing", "Twitter", "Facebook"],
        },
        "$initial_utm_source": {
            "label": "Initial UTM source",
            "description": "UTM source tag.",
            "examples": ["Google", "Bing", "Twitter", "Facebook"],
        },
        "utm_medium": {
            "label": "UTM medium",
            "description": "UTM medium tag.",
            "examples": ["Social", "Organic", "Paid", "Email"],
        },
        "utm_campaign": {
            "label": "UTM campaign",
            "description": "UTM campaign tag.",
            "examples": ["feature launch", "discount"],
        },
        "utm_name": {
            "label": "UTM name",
            "description": "UTM campaign tag, sent via Segment.",
            "examples": ["feature launch", "discount"],
        },
        "utm_content": {
            "label": "UTM content",
            "description": "UTM content tag.",
            "examples": ["bottom link", "second button"],
        },
        "utm_term": {
            "label": "UTM term",
            "description": "UTM term tag.",
            "examples": ["free goodies"],
        },
        "$performance_page_loaded": {
            "label": "Page loaded",
            "description": "The time taken until the browser's page load event in milliseconds.",
        },
        "$performance_raw": {
            "label": "Browser performance (deprecated)",
            "description": "The browser performance entries for navigation (the page), paint, and resources. That were available when the page view event fired",
            "system": True,
        },
        "$had_persisted_distinct_id": {
            "label": "$had_persisted_distinct_id",
            "description": "",
            "system": True,
        },
        "$sentry_event_id": {
            "label": "Sentry event ID",
            "description": "This is the Sentry key for an event.",
            "examples": ["byroc2ar9ee4ijqp"],
            "system": True,
        },
        "$timestamp": {
            "label": "Timestamp (deprecated)",
            "description": "Use the SQL field `timestamp` instead. This field was previously set on some client side events.",
            "examples": ["2023-05-20T15:30:00Z"],
            "system": True,
        },
        "$sent_at": {
            "label": "Sent at",
            "description": "Time the event was sent to PostHog. Used for correcting the event timestamp when the device clock is off.",
            "examples": ["2023-05-20T15:31:00Z"],
        },
        "$event_time_override_provided": {
            "label": "Event time was overridden",
            "description": "Whether the SDK had to override the event timestamp because the value provided by the caller could not be used as-is.",
            "system": True,
            "used_for_debug": True,
        },
        "$event_time_override_system_time": {
            "label": "Event time override system time",
            "description": "The system time that the SDK fell back to when overriding the event timestamp.",
            "system": True,
            "used_for_debug": True,
        },
        "$browser": {
            "label": "Browser",
            "description": "Name of the browser the user has used.",
            "examples": ["Chrome", "Firefox"],
        },
        "$webview_app": {
            "label": "In-app browser",
            "description": "Name of the host app whose in-app browser the event came from, such as an event opened inside the LinkedIn or Instagram app. Set from the user agent when the SDK can identify the host app.",
            "examples": ["LinkedIn", "Instagram", "TikTok"],
        },
        "$webview_app_version": {
            "label": "In-app browser version",
            "description": "Version of the host app whose in-app browser the event came from.",
            "examples": ["309.1.0", "375.0.0"],
        },
        "$os": {
            "label": "OS",
            "description": "The operating system of the user.",
            "examples": ["Windows", "Mac OS X"],
        },
        "$browser_language": {
            "label": "Browser language",
            "description": "Language.",
            "examples": ["en", "en-US", "cn", "pl-PL"],
        },
        "$browser_language_prefix": {
            "label": "Browser language prefix",
            "description": "Language prefix.",
            "examples": [
                "en",
                "ja",
            ],
        },
        "$conversations_ticket_id": {
            "label": "Conversations ticket ID",
            "description": "The ticket ID from the conversations widget associated with this event.",
        },
        "$conversations_widget_session_id": {
            "label": "Conversations widget session ID",
            "description": "The session ID from the conversations widget.",
        },
        "$current_url": {
            "label": "Current URL",
            "description": "The URL visited at the time of the event.",
            "examples": ["https://example.com/interesting-article?parameter=true"],
        },
        "$browser_version": {
            "label": "Browser version",
            "description": "The version of the browser that was used. Used in combination with Browser.",
            "examples": ["70", "79"],
        },
        "$raw_user_agent": {
            "label": "Raw user agent",
            "description": "PostHog process information like browser, OS, and device type from the user agent string. This is the raw user agent string.",
            "examples": ["Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko)"],
        },
        "$user_agent": {
            "label": "Raw user agent",
            "description": "Some SDKs (like Android) send the raw user agent as $user_agent.",
            "examples": ["Dalvik/2.1.0 (Linux; U; Android 11; Pixel 3 Build/RQ2A.210505.002)"],
        },
        "$screen_height": {
            "label": "Screen height",
            "description": "The height of the user's entire screen (in pixels).",
            "examples": ["2160", "1050"],
        },
        "$screen_width": {
            "label": "Screen width",
            "description": "The width of the user's entire screen (in pixels).",
            "examples": ["1440", "1920"],
        },
        "$screen_name": {
            "label": "Screen name",
            "description": "The name of the active screen.",
        },
        "$viewport_height": {
            "label": "Viewport height",
            "description": "The height of the user's actual browser window (in pixels).",
            "examples": ["2094", "1031"],
        },
        "$viewport_width": {
            "label": "Viewport width",
            "description": "The width of the user's actual browser window (in pixels).",
            "examples": ["1439", "1915"],
        },
        "$lib": {
            "label": "Library",
            "description": "What library was used to send the event.",
            "examples": ["web", "posthog-ios"],
        },
        "$lib_custom_api_host": {
            "label": "Library custom API host",
            "description": "The custom API host used to send the event.",
            "examples": ["https://ph.example.com"],
        },
        "$lib_version": {
            "label": "Library version",
            "description": "Version of the library used to send the event. Used in combination with Library.",
            "examples": ["1.0.3"],
        },
        "$lib_version__major": {
            "label": "Library version (major)",
            "description": "Major version of the library used to send the event.",
            "examples": [1],
        },
        "$lib_version__minor": {
            "label": "Library version (minor)",
            "description": "Minor version of the library used to send the event.",
            "examples": [0],
        },
        "$lib_version__patch": {
            "label": "Library version (patch)",
            "description": "Patch version of the library used to send the event.",
            "examples": [3],
        },
        "$referrer": {
            "label": "Referrer URL",
            "description": "URL of where the user came from.",
            "examples": ["https://google.com/search?q=posthog&rlz=1C..."],
        },
        "$referring_domain": {
            "label": "Referring domain",
            "description": "Domain of where the user came from.",
            "examples": ["google.com", "facebook.com"],
        },
        "$user_id": {
            "label": "User ID",
            "description": "This variable will be set to the distinct ID if you've called `posthog.identify('distinct id')`. If the user is anonymous, it'll be empty.",
        },
        "$ip": {
            "label": "IP address",
            "description": "IP address for this user when the event was sent.",
            "examples": ["203.0.113.0"],
        },
        "$ip_address": {
            "label": "IP address",
            "description": "The IP address of the client that sent this event. Used by server-side SDKs.",
            "examples": ["203.0.113.0"],
        },
        "$host": {
            "label": "Host",
            "description": "The hostname of the Current URL.",
            "examples": ["example.com", "localhost:8000"],
        },
        "$pathname": {
            "label": "Path name",
            "description": "The path of the Current URL, which means everything in the url after the domain.",
            "examples": ["/pricing", "/about-us/team"],
        },
        "$search_engine": {
            "label": "Search engine",
            "description": "The search engine the user came in from (if any).",
            "examples": ["Google", "DuckDuckGo"],
        },
        "$active_feature_flags": {
            "label": "Active feature flags",
            "description": "Keys of the feature flags that were active while this event was sent.",
            "examples": ["['beta-feature']"],
        },
        "$enabled_feature_flags": {
            "label": "Enabled feature flags",
            "description": "Keys and multivariate values of the feature flags that were active while this event was sent.",
            "examples": ['{"flag": "value"}'],
        },
        "$feature_flag_response": {
            "label": "Feature flag response",
            "description": "What the call to feature flag responded with.",
            "examples": ["true", "false"],
        },
        "$feature_flag_payload": {
            "label": "Feature flag response payload",
            "description": "The JSON payload that the call to feature flag responded with (if any)",
            "examples": ['{"variant": "test"}'],
        },
        "$feature_flag": {
            "label": "Feature flag",
            "description": 'The key of the feature flag, sent on "Feature flag called", "Experiment exposure", and "Feature enrollment" events. To find other events where a flag was active, use "Active feature flags".',
            "examples": ["beta-feature"],
        },
        "$feature_flag_reason": {
            "label": "Feature flag evaluation reason",
            "description": "The reason the feature flag was matched or not matched.",
            "examples": ["Matched condition set 1"],
        },
        "$feature_flag_request_id": {
            "label": "Feature flag request ID",
            "description": "The unique identifier for the request that retrieved this feature flag result.\n\nNote: Primarily used by PostHog support for debugging issues with feature flags.",
            "examples": ["01234567-89ab-cdef-0123-456789abcdef"],
        },
        "$feature_flag_evaluated_at": {
            "label": "Feature flag evaluated at",
            "description": "The timestamp (in milliseconds since Unix epoch) when the feature flag was evaluated.",
            "examples": ["1732051200000"],
        },
        "$feature_flag_version": {
            "label": "Feature flag version",
            "description": "The version of the feature flag that was called.",
            "examples": ["3"],
        },
        "$feature_flag_id": {
            "label": "Feature flag ID",
            "description": "The numeric identifier of the feature flag that was called.",
            "examples": ["1234"],
        },
        "$feature_flag_config_version": {
            "label": "Feature flag config version",
            "description": "The config format version of the feature flag that was called. Only sent for flags that use config version 2.",
            "examples": ["2"],
        },
        "$feature_flag_reason_code": {
            "label": "Feature flag reason code",
            "description": "The machine-readable reason for the feature flag result. Sent in place of the feature flag evaluation reason for flags that use config version 2.",
            "examples": ["experiment_split", "targeting_match", "rollout_miss", "holdout"],
        },
        "$feature_flag_rule_id": {
            "label": "Feature flag rule ID",
            "description": "The unique identifier of the feature flag rule that produced the result. Only sent for flags that use config version 2.",
            "examples": ["01234567-89ab-cdef-0123-456789abcdef"],
        },
        "$feature_flag_rule_type": {
            "label": "Feature flag rule type",
            "description": "The type of the feature flag rule that produced the result. Only sent for flags that use config version 2.",
            "examples": ["experiment", "percentage_rollout", "targeted_release"],
        },
        "$feature_flag_variant_key": {
            "label": "Feature flag variant key",
            "description": "The key of the experiment variant that the user was assigned to. Only sent for flags that use config version 2, when an experiment rule assigned a variant.",
            "examples": ["control", "test"],
        },
        "locally_evaluated": {
            "label": "Locally evaluated",
            "description": "Whether the server SDK evaluated the feature flag locally, without a request to PostHog.",
            "examples": ["true", "false"],
        },
        "$feature_flag_has_experiment": {
            "label": "Feature flag has experiment",
            "description": "Whether the feature flag that was called is linked to a live experiment.",
            "examples": ["true", "false"],
        },
        "$feature_flag_bootstrapped_response": {
            "label": "Feature flag bootstrapped response",
            "description": "The response value provided to the SDK at initialization via the bootstrap option, before evaluation against PostHog.",
        },
        "$feature_flag_bootstrapped_payload": {
            "label": "Feature flag bootstrapped payload",
            "description": "The payload value provided to the SDK at initialization via the bootstrap option, before evaluation against PostHog.",
        },
        "$feature_flag_original_response": {
            "label": "Feature flag original response",
            "description": "The original feature flag response from PostHog, before any local override was applied.",
        },
        "$feature_flag_error": {
            "label": "Feature flag error",
            "description": "The error encountered while evaluating the feature flag, if any.",
            "system": True,
        },
        "$override_feature_flags": {
            "label": "Override feature flags",
            "description": "Locally overridden feature flag values, typically set via the toolbar or SDK override APIs.",
            "system": True,
        },
        "$survey_response": {
            "label": "Survey response",
            "description": "The response value for the first question in the survey.",
            "examples": ["I love it!", 5, "['choice 1', 'choice 3']"],
        },
        "$survey_name": {
            "label": "Survey name",
            "description": "The name of the survey.",
            "examples": ["Product Feedback for New Product", "Home page NPS"],
        },
        "$survey_questions": {
            "label": "Survey questions",
            "description": "The questions asked in the survey.",
        },
        "$survey_id": {
            "label": "Survey ID",
            "description": "The unique identifier for the survey.",
        },
        "$survey_iteration": {
            "label": "Survey iteration number",
            "description": "The iteration number for the survey.",
        },
        "$survey_iteration_start_date": {
            "label": "Survey iteration start date",
            "description": "The start date for the current iteration of the survey.",
        },
        "$survey_submission_id": {
            "description": "The unique identifier for the survey submission. Relevant for partial submissions, as they submit multiple 'survey sent' events. This is what allows us to count them as a single submission.",
            "label": "Survey submission ID",
        },
        "$survey_completed": {
            "description": "If a survey was fully completed (all questions answered), this will be true.",
            "label": "Survey completed",
        },
        "$survey_partially_completed": {
            "description": "If a survey was partially completed (some questions answered) on dismissal, this will be true.",
            "label": "Survey partially completed",
        },
        "$device": {
            "label": "Device",
            "description": "The mobile device that was used.",
            "examples": ["iPad", "iPhone", "Android"],
        },
        "$sentry_url": {
            "label": "Sentry URL",
            "description": "Direct link to the exception in Sentry",
            "examples": ["https://sentry.io/..."],
        },
        "$device_type": {
            "label": "Device type",
            "description": "The type of device that was used.",
            "examples": ["Mobile", "Tablet", "Desktop"],
        },
        "$screen_density": {
            "label": "Screen density",
            "description": 'The logical density of the display. This is a scaling factor for the Density Independent Pixel unit, where one DIP is one pixel on an approximately 160 dpi screen (for example a 240x320, 1.5"x2" screen), providing the baseline of the system\'s display. Thus on a 160dpi screen this density value will be 1; on a 120 dpi screen it would be .75; etc.',
            "examples": [2.75],
        },
        "$device_model": {
            "label": "Device model",
            "description": "The model of the device that was used.",
            "examples": ["iPhone9,3", "SM-G965W"],
        },
        "$network_wifi": {
            "label": "Network WiFi",
            "description": "Whether the user was on WiFi when the event was sent.",
            "examples": ["true", "false"],
        },
        "$network_bluetooth": {
            "label": "Network Bluetooth",
            "description": "Whether the user was on Bluetooth when the event was sent.",
            "examples": ["true", "false"],
        },
        "$network_cellular": {
            "label": "Network Cellular",
            "description": "Whether the user was on cellular when the event was sent.",
            "examples": ["true", "false"],
        },
        "$client_session_initial_referring_host": {
            "label": "Referrer host",
            "description": "Host that the user came from. (First-touch, session-scoped)",
            "examples": ["google.com", "facebook.com"],
        },
        "$client_session_initial_pathname": {
            "label": "Initial path",
            "description": "Path that the user started their session on. (First-touch, session-scoped)",
            "examples": ["/register", "/some/landing/page"],
        },
        "$client_session_initial_utm_source": {
            "label": "Initial UTM source",
            "description": "UTM Source. (First-touch, session-scoped)",
            "examples": ["Google", "Bing", "Twitter", "Facebook"],
        },
        "$client_session_initial_utm_campaign": {
            "label": "Initial UTM campaign",
            "description": "UTM Campaign. (First-touch, session-scoped)",
            "examples": ["feature launch", "discount"],
        },
        "$client_session_initial_utm_medium": {
            "label": "Initial UTM medium",
            "description": "UTM Medium. (First-touch, session-scoped)",
            "examples": ["Social", "Organic", "Paid", "Email"],
        },
        "$client_session_initial_utm_content": {
            "label": "Initial UTM source",
            "description": "UTM Source. (First-touch, session-scoped)",
            "examples": ["bottom link", "second button"],
        },
        "$client_session_initial_utm_term": {
            "label": "Initial UTM term",
            "description": "UTM term. (First-touch, session-scoped)",
            "examples": ["free goodies"],
        },
        "$network_carrier": {
            "label": "Network carrier",
            "description": "The network carrier that the user is on.",
            "examples": ["cricket", "telecom"],
        },
        "from_background": {
            "label": "From background",
            "description": "Whether `Application Opened` was a return from the background (`true`) or a launch (`false`).",
            "examples": ["true", "false"],
        },
        "url": {
            "label": "URL",
            "description": "The deep link URL that the app was opened from.",
            "examples": ["https://open.my.app"],
        },
        "referring_application": {
            "label": "Referrer application",
            "description": "The namespace of the app that made the request.",
            "examples": ["com.posthog.app"],
        },
        "version": {
            "label": "App version (app lifecycle)",
            "description": "The version of the app. Mobile SDKs send this on app lifecycle events only. Most events carry App version ($app_version) instead.",
            "examples": ["1.0.0"],
        },
        "previous_version": {
            "label": "App previous version",
            "description": "The previous version of the app",
            "examples": ["1.0.0"],
        },
        "build": {
            "label": "App build (app lifecycle)",
            "description": "The build number for the app. Mobile SDKs send this on app lifecycle events only. Most events carry App build ($app_build) instead.",
            "examples": ["1"],
        },
        "previous_build": {
            "label": "App previous build",
            "description": "The previous build number for the app",
            "examples": ["1"],
        },
        "gclid": {
            "label": "gclid",
            "description": "Google Click ID",
        },
        "rdt_cid": {
            "label": "rdt_cid",
            "description": "Reddit Click ID",
        },
        "epik": {
            "label": "epik",
            "description": "Pinterest Click ID",
        },
        "qclid": {
            "label": "qclid",
            "description": "Quora Click ID",
        },
        "sccid": {
            "label": "sccid",
            "description": "Snapchat Click ID",
        },
        "oppref": {
            "label": "oppref",
            "description": "OpenAI Ads Click ID",
        },
        "bfcid": {
            "label": "bfcid",
            "description": "Freebuff Click ID",
        },
        "irclid": {
            "label": "irclid",
            "description": "Impact Click ID",
        },
        "_kx": {
            "label": "_kx",
            "description": "Klaviyo Tracking ID",
        },
        "gad_source": {
            "label": "gad_source",
            "description": "Google Ads Source",
        },
        "gclsrc": {
            "label": "gclsrc",
            "description": "Google Click Source",
        },
        "dclid": {
            "label": "dclid",
            "description": "DoubleClick ID",
        },
        "gbraid": {
            "label": "gbraid",
            "description": "Google Ads, web to app",
        },
        "wbraid": {
            "label": "wbraid",
            "description": "Google Ads, app to web",
        },
        "fbclid": {
            "label": "fbclid",
            "description": "Facebook Click ID",
        },
        "msclkid": {
            "label": "msclkid",
            "description": "Microsoft Click ID",
        },
        "twclid": {
            "label": "twclid",
            "description": "Twitter Click ID",
        },
        "li_fat_id": {
            "label": "li_fat_id",
            "description": "LinkedIn First-Party Ad Tracking ID",
        },
        "mc_cid": {
            "label": "mc_cid",
            "description": "Mailchimp Campaign ID",
        },
        "igshid": {
            "label": "igshid",
            "description": "Instagram Share ID",
        },
        "ttclid": {
            "label": "ttclid",
            "description": "TikTok Click ID",
        },
        "$is_identified": {
            "label": "Is identified",
            "description": "Client-side property set by posthog-js indicating whether the user has been previously identified on the device.",
        },
        "$initial_person_info": {
            "label": "Initial person info",
            "description": "posthog-js initial person information. used in the $set_once flow",
            "system": True,
        },
        "$initial_host": {
            "label": "Initial host",
            "description": "Hostname of the URL the user first visited.",
            "examples": ["example.com", "localhost:8000"],
        },
        "$initial_search_engine": {
            "label": "Initial search engine",
            "description": "Search engine the user came from on their first visit, if any.",
            "examples": ["Google", "DuckDuckGo"],
        },
        "revenue": {
            "label": "Revenue",
            "description": "The revenue associated with the event. By default, this is in USD, but the currency property can be used to specify a different currency.",
            "examples": [10.0],
        },
        "currency": {
            "label": "Currency",
            "description": "The currency code associated with the event.",
            "examples": ["USD", "EUR", "GBP", "CAD"],
        },
        "$web_vitals_enabled_server_side": {
            "label": "Web vitals enabled server side",
            "description": "Whether web vitals was enabled in remote config",
        },
        "$web_vitals_FCP_event": {
            "label": "Web vitals FCP measure event details",
        },
        "$web_vitals_FCP_value": {
            "label": "Web vitals FCP value",
            "description": "First contentful paint, in milliseconds: the time until the browser paints the first text or image. Aggregate it with a percentile such as P90, as the web analytics web vitals tab does, rather than a count or an average. Each $web_vitals event only carries the metrics that were ready when it was sent, so the four metrics sit on different sets of events and their counts are not comparable.",
            "examples": [800, 1500, 3000],
            "type": "Numeric",
        },
        "$web_vitals_LCP_event": {
            "label": "Web vitals LCP measure event details",
        },
        "$web_vitals_LCP_value": {
            "label": "Web vitals LCP value",
            "description": "Largest contentful paint, in milliseconds: the time until the largest text or image in the viewport is painted. Aggregate it with a percentile such as P90, as the web analytics web vitals tab does, rather than a count or an average. Each $web_vitals event only carries the metrics that were ready when it was sent, so the four metrics sit on different sets of events and their counts are not comparable.",
            "examples": [1200, 2500, 4000],
            "type": "Numeric",
        },
        "$web_vitals_INP_event": {
            "label": "Web vitals INP measure event details",
        },
        "$web_vitals_INP_value": {
            "label": "Web vitals INP value",
            "description": "Interaction to next paint, in milliseconds: how long the page takes to respond to a user interaction. Aggregate it with a percentile such as P90, as the web analytics web vitals tab does, rather than a count or an average. INP is only final when the page is hidden, so it lands on a later $web_vitals event than LCP and FCP. A page with no user interaction has no INP value at all, so the metric counts are not comparable.",
            "examples": [50, 200, 500],
            "type": "Numeric",
        },
        "$web_vitals_CLS_event": {
            "label": "Web vitals CLS measure event details",
        },
        "$web_vitals_CLS_value": {
            "label": "Web vitals CLS value",
            "description": "Cumulative layout shift, a score without a unit, usually between 0 and 1. Do not plot it on the same axis as the millisecond metrics, and aggregate it with a percentile such as P90 rather than a count or an average. CLS is only final when the page is hidden, so it lands on a later $web_vitals event than LCP and FCP, and the metric counts are not comparable.",
            "examples": [0.01, 0.1, 0.25],
            "type": "Numeric",
        },
        "$web_vitals_allowed_metrics": {
            "label": "Web vitals allowed metrics",
            "description": "Allowed web vitals metrics config.",
            "examples": ['["LCP", "CLS"]'],
            "system": True,
        },
        "$prev_pageview_last_scroll": {
            "label": "Previous pageview last scroll",
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
            "examples": [0],
        },
        "$prev_pageview_id": {
            "label": "Previous pageview ID",
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
            "examples": ["1"],
            "system": True,
        },
        "$prev_pageview_last_scroll_percentage": {
            "label": "Previous pageview last scroll percentage",
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
            "examples": [0],
        },
        "$prev_pageview_max_scroll": {
            "examples": [0],
            "label": "Previous pageview max scroll",
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
        },
        "$prev_pageview_max_scroll_percentage": {
            "examples": [0],
            "label": "Previous pageview max scroll percentage",
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
        },
        "$prev_pageview_last_content": {
            "examples": [0],
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
            "label": "Previous pageview last content",
        },
        "$prev_pageview_last_content_percentage": {
            "examples": [0],
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
            "label": "Previous pageview last content percentage",
        },
        "$prev_pageview_max_content": {
            "examples": [0],
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
            "label": "Previous pageview max content",
        },
        "$prev_pageview_max_content_percentage": {
            "examples": [0],
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
            "label": "Previous pageview max content percentage",
        },
        "$prev_pageview_pathname": {
            "examples": ["/pricing", "/about-us/team"],
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
            "label": "Previous pageview pathname",
        },
        "$prev_pageview_duration": {
            "examples": [0],
            "description": "posthog-js adds these to the page leave event, they are used in web analytics calculations",
            "label": "Previous pageview duration",
        },
        "$surveys_activated": {
            "label": "Surveys activated",
            "description": "The surveys that were activated for this event.",
        },
        "$process_person": {
            "label": "Person processing flag",
            "description": "Controls whether person data should be processed for this event.",
            "system": True,
        },
        "$process_person_profile": {
            "label": "Person profile processing flag",
            "description": "The setting from an SDK to control whether an event has person processing enabled",
            "system": True,
        },
        "$update_person_last_seen_at": {
            "label": "Update last seen at",
            "description": "When set to false, the event will not update the person's last_seen_at timestamp",
            "system": True,
        },
        "$dead_clicks_enabled_server_side": {
            "label": "Dead clicks enabled server side",
            "description": "Whether dead clicks were enabled in remote config",
            "system": True,
        },
        "$dead_click_scroll_delay_ms": {
            "label": "Dead click scroll delay in milliseconds",
            "description": "The delay between a click and the next scroll event",
            "system": True,
        },
        "$dead_click_mutation_delay_ms": {
            "label": "Dead click mutation delay in milliseconds",
            "description": "The delay between a click and the next mutation event",
            "system": True,
        },
        "$dead_click_absolute_delay_ms": {
            "label": "Dead click absolute delay in milliseconds",
            "description": "The delay between a click and having seen no activity at all",
            "system": True,
        },
        "$dead_click_selection_changed_delay_ms": {
            "label": "Dead click selection changed delay in milliseconds",
            "description": "The delay between a click and the next text selection change event",
            "system": True,
        },
        "$dead_click_last_mutation_timestamp": {
            "label": "Dead click last mutation timestamp",
            "description": "debug signal time of the last mutation seen by dead click autocapture",
            "system": True,
        },
        "$dead_click_event_timestamp": {
            "label": "Dead click event timestamp",
            "description": "debug signal time of the event that triggered dead click autocapture",
            "system": True,
        },
        "$dead_click_scroll_timeout": {
            "label": "Dead click scroll timeout",
            "description": "whether the dead click autocapture passed the threshold for waiting for a scroll event",
        },
        "$dead_click_mutation_timeout": {
            "label": "Dead click mutation timeout",
            "description": "whether the dead click autocapture passed the threshold for waiting for a mutation event",
            "system": True,
        },
        "$dead_click_absolute_timeout": {
            "label": "Dead click absolute timeout",
            "description": "whether the dead click autocapture passed the threshold for waiting for any activity",
            "system": True,
        },
        "$dead_click_selection_changed_timeout": {
            "label": "Dead click selection changed timeout",
            "description": "whether the dead click autocapture passed the threshold for waiting for a text selection change event",
            "system": True,
        },
        "$dead_click_visibility_changed_delay_ms": {
            "label": "Dead click visibility changed delay in milliseconds",
            "description": "the delay between a click and the next visibility change event",
            "system": True,
        },
        "$dead_click_visibility_changed_timeout": {
            "label": "Dead click visibility changed timeout",
            "description": "whether the dead click autocapture passed the threshold for waiting for a visibility change event",
            "system": True,
        },
        # AI
        "$ai_base_url": {
            "label": "AI base URL (LLM)",
            "description": "The base URL of the request made to the LLM API.",
            "examples": ["https://api.openai.com/v1/"],
        },
        "$ai_http_status": {
            "label": "AI HTTP status (LLM)",
            "description": "The HTTP status code of the request made to the LLM API.",
            "examples": [200, 429],
        },
        "$ai_input": {
            "label": "AI input (LLM)",
            "description": "The input JSON that was sent to the LLM API.",
            "examples": ['{"content": "Explain quantum computing in simple terms.", "role": "user"}'],
        },
        "$ai_input_tokens": {
            "label": "AI input tokens (LLM)",
            "description": "The number of tokens in the input prompt that was sent to the LLM API.",
            "examples": [23],
        },
        "$ai_blob_count": {
            "label": "AI binary payload count (LLM)",
            "description": "Number of large binary payloads (images, audio, documents, or other base64 content) in this call.",
            "examples": [2],
            "type": "Numeric",
        },
        "$ai_blob_bytes": {
            "label": "AI binary payload size (LLM)",
            "description": "Total decoded size in bytes of the large binary payloads in this call.",
            "examples": [245760],
            "type": "Numeric",
        },
        "$ai_content_removal_reason": {
            "label": "AI content removal reason (LLM)",
            "description": "Why the SDK removed the input, output, output choices, input and output state, and tools from this event. The event was over its size limit. Cost, tokens and latency are kept.",
            "examples": ["event_too_large"],
            "type": "String",
        },
        "$ai_event_bytes_before_removal": {
            "label": "AI event size before content removal (LLM)",
            "description": "Size in bytes of the event's properties before its content was removed for being over the size limit. Measured the same way as the limit.",
            "examples": [31000000],
            "type": "Numeric",
        },
        "$ai_event_bytes": {
            "label": "AI event size (LLM)",
            "description": "Size in bytes of the event as ingested, after any content removal. Set by PostHog.",
            "examples": [52480],
            "type": "Numeric",
        },
        "$ai_output_choices": {
            "label": "AI output (LLM)",
            "description": "The output message choices JSON that was received from the LLM API.",
            "examples": [
                '{"choices": [{"text": "Quantum computing is a type of computing that harnesses the power of quantum mechanics to perform operations on data."}]}',
            ],
        },
        "$ai_output_tokens": {
            "label": "AI output tokens (LLM)",
            "description": "The number of tokens in the output from the LLM API.",
            "examples": [23],
        },
        "$ai_cache_read_input_tokens": {
            "label": "AI cache read input tokens (LLM)",
            "description": "The number of tokens read from the cache for the input prompt.",
            "examples": [23],
        },
        "$ai_cache_creation_input_tokens": {
            "label": "AI cache creation input tokens (LLM)",
            "description": "The number of tokens created in the cache for the input prompt.",
            "examples": [23],
        },
        "$ai_cache_creation_5m_input_tokens": {
            "label": "AI 5-minute cache creation input tokens (LLM)",
            "description": "The number of tokens created in the 5-minute prompt cache (Anthropic only).",
            "examples": [23],
            "type": "Numeric",
        },
        "$ai_cache_creation_1h_input_tokens": {
            "label": "AI 1-hour cache creation input tokens (LLM)",
            "description": "The number of tokens created in the 1-hour prompt cache (Anthropic only).",
            "examples": [23],
            "type": "Numeric",
        },
        "$ai_cache_reporting_exclusive": {
            "label": "AI cache reporting exclusive (LLM)",
            "description": "Whether cache tokens are excluded from the input token count. When true, cache tokens are separate from input tokens (Anthropic-style). When false, input tokens already include cache tokens. Auto-detected from provider when not set explicitly.",
            "examples": [True],
        },
        "$ai_reasoning_tokens": {
            "label": "AI reasoning tokens (LLM)",
            "description": "The number of tokens in the reasoning output from the LLM API.",
            "examples": [23],
        },
        "$ai_input_cost_usd": {
            "label": "AI input cost USD (LLM)",
            "description": "The cost in USD of the input tokens sent to the LLM API.",
            "examples": [0.0017],
        },
        "$ai_output_cost_usd": {
            "label": "AI output cost USD (LLM)",
            "description": "The cost in USD of the output tokens received from the LLM API.",
            "examples": [0.0024],
        },
        "$ai_total_cost_usd": {
            "label": "AI total cost USD (LLM)",
            "description": "The total cost in USD of the request made to the LLM API (input + output costs).",
            "examples": [0.0041],
        },
        "$ai_request_cost_usd": {
            "label": "AI request cost USD (LLM)",
            "description": "The per-request cost in USD charged by the LLM API, independent of token usage.",
            "examples": [0.005],
        },
        "$ai_web_search_cost_usd": {
            "label": "AI web search cost USD (LLM)",
            "description": "The cost in USD of web searches performed during the LLM API request.",
            "examples": [0.005],
        },
        "$ai_model_cost_used": {
            "label": "AI model cost used (LLM)",
            "description": "The model identifier used for cost calculation. May differ from the requested model when a variant or alias is resolved.",
            "examples": ["openai/gpt-4o-mini"],
        },
        "$ai_cost_model_source": {
            "label": "AI cost model source (LLM)",
            "description": "Where the cost data for this model was sourced from.",
            "examples": ["openrouter", "manual", "custom", "passthrough"],
        },
        "$ai_cost_passthrough": {
            "label": "AI cost passthrough (LLM)",
            "description": "Set this to keep the reported total cost and skip PostHog's token-based estimate. Use it when the provider reports an authoritative cost, such as an LLM gateway. The input and output cost split is left unset.",
            "examples": [True],
        },
        "$ai_cost_model_provider": {
            "label": "AI cost model provider (LLM)",
            "description": "The provider used to look up the cost for this model.",
            "examples": ["openai", "anthropic", "custom"],
        },
        "$ai_latency": {
            "label": "AI latency (LLM)",
            "description": "The latency of the request made to the LLM API, in seconds.",
            "examples": [0.361],
        },
        "$ai_time_to_first_token": {
            "label": "AI time to first token (LLM)",
            "description": "The time in seconds from request start until the first token was received. Only applicable for streaming responses.",
            "examples": [0.125, 0.5],
        },
        "$ai_model": {
            "label": "AI model (LLM)",
            "description": "The model used to generate the output from the LLM API.",
            "examples": ["gpt-4o-mini"],
        },
        "$ai_model_parameters": {
            "label": "AI model parameters (LLM)",
            "description": "The parameters used to configure the model in the LLM API, in JSON.",
            "examples": ['{"temperature": 0.5, "max_tokens": 50}'],
        },
        "$ai_tools": {
            "label": "AI tools (LLM)",
            "description": "The tools available to the LLM.",
            "examples": [
                '[{"type": "function", "function": {"name": "tool1", "arguments": {"arg1": "value1", "arg2": "value2"}}}]',
            ],
        },
        "$ai_stream": {
            "label": "AI stream (LLM)",
            "description": "Whether the response from the LLM API was streamed.",
            "examples": ["true", "false"],
        },
        "$ai_temperature": {
            "label": "AI temperature (LLM)",
            "description": "The temperature parameter used in the request to the LLM API.",
            "examples": [0.7, 1.0],
        },
        "$ai_input_state": {
            "label": "AI Input State (LLM)",
            "description": "Input state of the LLM agent.",
        },
        "$ai_output_state": {
            "label": "AI Output State (LLM)",
            "description": "Output state of the LLM agent.",
        },
        "$ai_provider": {
            "label": "AI Provider (LLM)",
            "description": "The provider of the AI model used to generate the output from the LLM API.",
            "examples": ["openai"],
        },
        "$ai_trace_id": {
            "label": "AI Trace ID (LLM)",
            "description": "The trace ID of the request made to the LLM API. Used to group together multiple generations into a single trace.",
            "examples": ["c9222e05-8708-41b8-98ea-d4a21849e761"],
        },
        "$ai_session_id": {
            "label": "AI Session ID (LLM)",
            "description": "Groups related traces together in a session (e.g., a conversation or workflow). One session can contain many traces.",
            "examples": ["session-abc-123", "conv-user-456"],
        },
        "$ai_request_url": {
            "label": "AI Request URL (LLM)",
            "description": "The full URL of the request made to the LLM API.",
            "examples": ["https://api.openai.com/v1/chat/completions"],
        },
        "$ai_evaluation_id": {
            "label": "AI Evaluation ID (LLM)",
            "description": "The unique identifier of the evaluation configuration used to judge the AI event.",
            "examples": ["550e8400-e29b-41d4-a716-446655440000"],
        },
        "$ai_evaluation_name": {
            "label": "AI Evaluation Name (LLM)",
            "description": "The name of the evaluation configuration used.",
            "examples": ["Factual accuracy check", "Response relevance"],
        },
        "$ai_evaluation_model": {
            "label": "AI Evaluation Model (LLM)",
            "description": "The LLM model used as the judge for the evaluation.",
            "examples": ["gpt-4", "claude-3-opus"],
        },
        "$ai_evaluation_start_time": {
            "label": "AI Evaluation Start Time (LLM)",
            "description": "The timestamp when the evaluation started executing.",
            "examples": ["2025-01-15T10:30:00Z"],
        },
        "$ai_evaluation_result": {
            "label": "AI Evaluation Result (LLM)",
            "description": "The boolean verdict of the evaluation (true = pass, false = fail).",
            "examples": [True, False],
        },
        "$ai_evaluation_probability": {
            "label": "AI evaluation probability",
            "description": "The probability of a true verdict for a boolean evaluation.",
            "examples": [0.9],
            "type": "Numeric",
        },
        "$ai_evaluation_categorical_result": {
            "label": "AI evaluation categorical result",
            "description": "The category keys returned by an online evaluation. An empty list is an applicable result with no matching categories.",
            "examples": ['["resolved"]', '["fast", "reliable"]', "[]"],
        },
        "$ai_evaluation_numeric_result": {
            "label": "AI evaluation numeric result",
            "description": "The raw numeric score returned by an online evaluation.",
            "examples": [0, 0.75, 10],
            "type": "Numeric",
        },
        "$ai_evaluation_numeric_result_min": {
            "label": "AI evaluation numeric result minimum",
            "description": "The configured minimum score for an online evaluation.",
            "type": "Numeric",
        },
        "$ai_evaluation_numeric_result_max": {
            "label": "AI evaluation numeric result maximum",
            "description": "The configured maximum score for an online evaluation.",
            "type": "Numeric",
        },
        "$ai_evaluation_reasoning": {
            "label": "AI Evaluation Reasoning (LLM)",
            "description": "The LLM's explanation for why the evaluation passed or failed.",
            "examples": ["The response accurately addresses the query", "The output contains factual inaccuracies"],
        },
        "$ai_evaluation_provider": {
            "label": "AI Evaluation Provider (LLM)",
            "description": "The LLM provider used as the judge (e.g., openai, anthropic, gemini).",
            "examples": ["openai", "anthropic", "gemini"],
        },
        "$ai_evaluation_judge_method": {
            "label": "AI evaluation judge method",
            "description": "How the judge ran: decision for a decision model, llm for a chat completion. Set on completed judge calls.",
            "examples": ["decision", "llm"],
        },
        "$ai_evaluation_allows_na": {
            "label": "AI Evaluation Allows N/A (LLM)",
            "description": "Whether the evaluation allows N/A responses when the criteria doesn't apply.",
            "examples": [True, False],
        },
        "$ai_evaluation_key_type": {
            "label": "AI Evaluation Key Type (LLM)",
            "description": "The type of API key used for the evaluation (byok = user's own key, posthog = PostHog default).",
            "examples": ["byok", "posthog"],
        },
        "$ai_evaluation_key_id": {
            "label": "AI Evaluation Key ID (LLM)",
            "description": "The ID of the LLM provider key used for the evaluation.",
            "examples": ["550e8400-e29b-41d4-a716-446655440000"],
        },
        "$ai_evaluation_applicable": {
            "label": "AI Evaluation Applicable (LLM)",
            "description": "Whether the evaluation criteria was applicable to this generation (only present when N/A is allowed).",
            "examples": [True, False],
        },
        "$ai_evaluation_runtime": {
            "label": "AI Evaluation Runtime (LLM)",
            "description": "The runtime used to execute the evaluation (e.g., llm_judge for LLM-based, hog for code-based).",
            "examples": ["llm_judge", "hog"],
        },
        "$ai_tagger_id": {
            "label": "AI Tagger ID (LLM)",
            "description": "The unique identifier of the tagger configuration used to classify the AI event.",
            "examples": ["550e8400-e29b-41d4-a716-446655440000"],
        },
        "$ai_tagger_name": {
            "label": "AI Tagger Name (LLM)",
            "description": "The name of the tagger configuration used.",
            "examples": ["Product feature tagger", "Intent classifier"],
        },
        "$ai_tags": {
            "label": "AI Tags (LLM)",
            "description": "The list of tags assigned to the AI event by the tagger.",
            "examples": ["billing", "feature-flags", "onboarding"],
        },
        "$ai_tag_count": {
            "label": "AI Tag Count (LLM)",
            "description": "The number of tags assigned to the AI event.",
            "examples": [1, 3],
        },
        "$ai_tag_reasoning": {
            "label": "AI Tag Reasoning (LLM)",
            "description": "The LLM's explanation for why it assigned the selected tags.",
            "examples": ["The generation discussed billing and feature flag configuration"],
        },
        "$ai_tagger_start_time": {
            "label": "AI Tagger Start Time (LLM)",
            "description": "The timestamp when the tagger started executing.",
            "examples": ["2025-01-15T10:30:00Z"],
        },
        "$ai_tagger_key_type": {
            "label": "AI Tagger Key Type (LLM)",
            "description": "The type of API key used for the tagger (byok = user's own key, posthog = PostHog default).",
            "examples": ["byok", "posthog"],
        },
        "$ai_tagger_key_id": {
            "label": "AI Tagger Key ID (LLM)",
            "description": "The ID of the LLM provider key used for the tagger.",
            "examples": ["550e8400-e29b-41d4-a716-446655440000"],
        },
        "$ai_target_event_id": {
            "label": "AI Target Event ID (LLM)",
            "description": "Deprecated — use $ai_target_id with $ai_target_type instead. The unique identifier of the event being evaluated.",
            "examples": ["c9222e05-8708-41b8-98ea-d4a21849e761"],
        },
        "$ai_target_event_type": {
            "label": "AI Target Event Type (LLM)",
            "description": "Deprecated — use $ai_target_type instead. The type of event being evaluated (e.g., $ai_generation).",
            "examples": ["$ai_generation", "$ai_span"],
        },
        "$ai_target_id": {
            "label": "AI Target ID (LLM)",
            "description": "Identifier of the entity this evaluation targets. Pair with $ai_target_type to know which ID space it belongs to (event UUID, trace ID, etc.).",
            "examples": ["c9222e05-8708-41b8-98ea-d4a21849e761"],
        },
        "$ai_target_type": {
            "label": "AI Target Type (LLM)",
            "description": "ID space of $ai_target_id. `generation_uuid` resolves against `events.uuid`, `trace_id` resolves against the `$ai_trace_id` property, and `session_id` resolves against the `$ai_session_id` property.",
            "examples": ["generation_uuid", "trace_id", "session_id"],
        },
        "$ai_metric_name": {
            "label": "AI Metric Name (LLM)",
            "description": "The name assigned to the metric used to evaluate the LLM trace.",
            "examples": ["rating", "accuracy"],
        },
        "$ai_metric_value": {
            "label": "AI Metric Value (LLM)",
            "description": "The value assigned to the metric used to evaluate the LLM trace.",
            "examples": ["negative", "95"],
        },
        "$ai_feedback_text": {
            "label": "AI Feedback Text (LLM)",
            "description": "The text provided by the user for feedback on the LLM trace.",
            "examples": ['"The response was helpful, but it did not use the provided context."'],
        },
        "$ai_parent_id": {
            "label": "AI Parent ID (LLM)",
            "description": "The parent span ID of a span or generation, used to group a trace into a tree view.",
            "examples": ["bdf42359-9364-4db7-8958-c001f28c9255"],
        },
        "$ai_span_id": {
            "label": "AI Span ID (LLM)",
            "description": "The unique identifier for a LLM trace, generation, or span.",
            "examples": ["bdf42359-9364-4db7-8958-c001f28c9255"],
        },
        "$ai_span_name": {
            "label": "AI Span Name (LLM)",
            "description": "The name given to this LLM trace, generation, or span.",
            "examples": ["summarize_text"],
        },
        "$ai_tools_called": {
            "label": "AI Tools Called (LLM)",
            "description": "The names of tools called by the LLM in this generation.",
            "examples": ["get_weather,search_docs"],
        },
        "$ai_tool_call_count": {
            "label": "AI Tool Call Count (LLM)",
            "description": "The number of tool calls made by the LLM in this generation.",
            "examples": ["2"],
        },
        "$ai_tool_result_count": {
            "label": "AI Tool Result Count (LLM)",
            "description": "The number of tool results sent to the LLM in this generation's input, which are the results of the tools it called in the previous generation.",
            "examples": ["2"],
        },
        "$ai_tool_error_count": {
            "label": "AI Tool Error Count (LLM)",
            "description": "How many of the tool results sent to the LLM in this generation were errors. A result counts as an error when the SDK flagged it, or when its text starts with Error, Exception or Traceback. Failures that end the run before another generation are not counted.",
            "examples": ["1"],
        },
        "$ai_tool_results": {
            "label": "AI Tool Results (LLM)",
            "description": "The names of the tools whose results were sent to the LLM in this generation.",
            "examples": ["get_weather,search_docs"],
        },
        "$ai_tool_errors": {
            "label": "AI Tool Errors (LLM)",
            "description": "The names of the tools whose results sent to the LLM in this generation were errors. A result counts as an error when the SDK flagged it, or when its text starts with Error, Exception or Traceback. Failures that end the run before another generation are not counted.",
            "examples": ["search_docs"],
        },
        "$ai_tools_unknown": {
            "label": "AI Unknown Tools Called (LLM)",
            "description": "Tools the LLM called in this generation that are not in the tools it was given.",
            "examples": ["send_email"],
        },
        "$ai_is_error": {
            "label": "AI Is Error (LLM)",
            "description": "Whether this AI event resulted in an error.",
            "examples": ["true", "false"],
        },
        "$ai_error": {
            "label": "AI Error (LLM)",
            "description": "The error message from a failed AI event.",
            "examples": ["Rate limit exceeded", "Invalid API key"],
        },
        "$ai_error_type": {
            "label": "AI Error Type (LLM)",
            "description": "The type or class of the error from a failed AI event.",
            "examples": ["RateLimitError", "AuthenticationError"],
        },
        "$ai_error_normalized": {
            "label": "AI Error Normalized (LLM)",
            "description": "A normalized version of the AI error message for grouping similar errors.",
            "examples": ["rate_limit_exceeded", "invalid_api_key"],
        },
        "$ai_trace_name": {
            "label": "AI Trace Name (LLM)",
            "description": "The name given to this AI trace. Deprecated in favor of $ai_span_name.",
            "examples": ["summarize_text", "chat_completion"],
        },
        "$ai_agent_name": {
            "label": "AI agent name (LLM)",
            "description": "The name of the AI agent that produced this event.",
            "examples": ["research_agent", "support_bot"],
        },
        "$ai_billable": {
            "label": "AI billable (LLM)",
            "description": "Whether this generation counts towards billable usage.",
            "system": True,
        },
        "$ai_eval_source": {
            "label": "AI eval source (LLM)",
            "description": "The source that triggered this evaluation.",
            "examples": ["sandboxed-agent", "one-shot"],
        },
        "$ai_evaluation_type": {
            "label": "AI evaluation type (LLM)",
            "description": "The type of evaluation that was run.",
            "examples": ["llm_judge", "hog"],
        },
        "$ai_experiment_id": {
            "label": "AI experiment ID (LLM)",
            "description": "The unique identifier of the experiment this event belongs to.",
        },
        "$ai_experiment_name": {
            "label": "AI experiment name (LLM)",
            "description": "The name of the experiment this event belongs to.",
        },
        "$ai_framework": {
            "label": "AI framework (LLM)",
            "description": "The AI framework used to produce this event.",
            "examples": ["langchain", "llamaindex", "openai"],
        },
        "$ai_git_branch": {
            "label": "AI git branch",
            "description": "The git branch checked out when the AI generation ran.",
            "examples": ["feat/my-feature"],
        },
        "$ai_git_repo": {
            "label": "AI git repository",
            "description": "The repository that AI interacted with, as owner/name.",
            "examples": ["PostHog/posthog"],
        },
        "$ai_lib": {
            "label": "AI library (LLM)",
            "description": "The name of the SDK or library that sent this AI event.",
            "examples": ["posthog-python"],
            "system": True,
        },
        "$ai_lib_version": {
            "label": "AI library version (LLM)",
            "description": "The version of the SDK or library that sent this AI event.",
            "system": True,
        },
        "$ai_max_tokens": {
            "label": "AI max tokens (LLM)",
            "description": "The maximum number of tokens the model was allowed to generate.",
            "examples": [1024, 4096],
            "type": "Numeric",
        },
        "$ai_output": {
            "label": "AI output (LLM)",
            "description": "The output text from a generation or the text being evaluated.",
        },
        "$ai_project_name": {
            "label": "AI project name (LLM)",
            "description": "The project name associated with this AI event.",
        },
        "$ai_span_type": {
            "label": "AI span type (LLM)",
            "description": "The type of this span in the AI trace tree.",
            "examples": ["agent", "tool", "chain", "retriever"],
        },
        "$ai_status": {
            "label": "AI status (LLM)",
            "description": "The status of this evaluation.",
            "examples": ["ok", "error"],
        },
        "$ai_stop_reason": {
            "label": "AI stop reason (LLM)",
            "description": "The reason the LLM stopped generating tokens.",
            "examples": ["end_turn", "max_tokens", "stop_sequence"],
        },
        "$ai_tokens_source": {
            "label": "AI tokens source (LLM)",
            "description": "The source of the token count data for this generation.",
            "examples": ["api_response", "estimated"],
            "system": True,
        },
        "$ai_total_input_tokens": {
            "label": "AI total input tokens (LLM)",
            "description": "The aggregate number of input tokens across all generations in this trace.",
            "type": "Numeric",
        },
        "$ai_total_output_tokens": {
            "label": "AI total output tokens (LLM)",
            "description": "The aggregate number of output tokens across all generations in this trace.",
            "type": "Numeric",
        },
        "$ai_total_tokens": {
            "label": "AI total tokens (LLM)",
            "description": "The total number of tokens used (input + output) in this generation.",
            "type": "Numeric",
        },
        "$ai_user_prompt": {
            "label": "AI user prompt (LLM)",
            "description": "The user prompt text sent to the LLM.",
        },
        # Core MCP properties emitted by the @posthog/mcp analytics SDK. All wire keys are
        # $mcp_*-prefixed so they don't collide with autocapture or other product properties.
        "$mcp_source": {
            "label": "MCP source",
            "description": "Constant identifier for the analytics SDK that emitted the event. Lets you separate events from different SDK versions or unrelated MCP servers.",
            "examples": ["posthog_mcp_analytics"],
        },
        "$mcp_tool_name": {
            "label": "MCP tool name",
            "description": "The name of the MCP tool that was invoked. Only present on mcp_tool_call.",
            "examples": ["execute-sql", "feature-flag-get-all"],
        },
        "$mcp_tool_category": {
            "label": "MCP tool category",
            "description": "The product category the invoked tool belongs to — the grouping dimension the MCP analytics dashboard buckets tool calls by. Stamped server-side from the tool catalog (PostHog's server) or declared per tool (external servers). Omitted when the tool has no catalogued category (e.g. the `exec` dispatcher), which the dashboard buckets as 'Uncategorized'. Present on mcp_tool_call.",
            "examples": ["Error tracking", "Logs", "Feature flags", "Session replays"],
        },
        "$mcp_tool_description": {
            "label": "MCP tool description",
            "description": "The MCP tool's description as advertised to the agent at the time of the call. Useful when triaging errors to see what the agent thought the tool would do — descriptions change over time, so the value captured here is the version the agent actually saw. Only present on mcp_tool_call and the paired $exception event.",
            "examples": [
                "Run a HogQL/SQL query against PostHog.",
                "Fetch the trace referenced by an AI observability URL.",
            ],
        },
        "$mcp_skill_name": {
            "label": "MCP skill name",
            "description": "The stored skill a skill-* read tool returned, on `skill-get` and `skill-file-get` (and their `llma-skill-*` aliases). Present only when the read succeeded, so counting these events counts skills that were actually delivered. A failed read carries no skill name, which stops a deleted skill that agents keep requesting from reading as a popular one. Recorded only when the value matches the shape the skills store enforces at creation, so a name the agent invented is left off rather than echoed. Skill writes are not stamped here; those emit `llma skill *` from the skills API.",
            "examples": ["prove-the-change", "pr-shepherd"],
        },
        "$mcp_skill_body_offset": {
            "label": "MCP skill body offset",
            "description": "Where in a skill's body a `skill-get` started reading. Long bodies come back in slices, so one skill load is several calls that differ only by this offset, and a first read usually omits the offset — absent and 0 both mean a first page. Scope the query to `$mcp_tool_name IN ('skill-get', 'llma-skill-get')` before counting: the property is never set on `skill-file-get` or on a failed read, so an absent value outside that scope means 'never paginated' rather than 'first page', and counting it inflates loads. Within the scope, count calls where the offset is absent or 0 for loads, and every call for pages read. Set only on reads that succeeded, like `$mcp_skill_name`.",
            "examples": ["0", "5000"],
        },
        "$mcp_resource_name": {
            "label": "MCP resource name",
            "description": "The name of the MCP resource, prompt, or tool the event refers to.",
        },
        "$mcp_duration_ms": {
            "label": "MCP duration (ms)",
            "description": "Wall-clock duration of the MCP tool or resource call, in milliseconds.",
            "type": "Numeric",
            "examples": [42, 1280],
        },
        "$mcp_is_error": {
            "label": "MCP is error",
            "description": "Whether the MCP tool call failed. True if the tool returned an error result or threw an exception.",
        },
        "$mcp_error_type": {
            "label": "MCP error type",
            "description": "Failure category for an errored MCP tool call, for breaking failures down by reason. PostHog's server emits a semantic bucket (missing_context, validation, permission, timeout, rate_limited, api_4xx, api_5xx, internal); external servers using the SDK fall back to the thrown error's type. Only set when $mcp_is_error is true.",
            "examples": ["rate_limited", "validation", "timeout", "api_4xx"],
        },
        "$mcp_error_status": {
            "label": "MCP error status",
            "description": "HTTP status code behind a failed MCP tool call (e.g. 429, 503). PostHog's own MCP server sets the status of the PostHog API request that failed. Servers using the MCP Analytics SDKs get the first status found on the thrown error or its cause chain. Only set when a status was found.",
            "type": "Numeric",
            "examples": [429, 500, 403],
        },
        "$mcp_error_code": {
            "label": "MCP error code",
            "description": "Machine-readable code for the leaf failure mode of an errored MCP tool call: the API's error code (validation errors and other 4xx responses), or the exec dispatcher's rejection reason. Carries error codes only, never caller-supplied values. Only set when $mcp_is_error is true.",
            "examples": ["invalid", "required", "unknown_tool", "invalid_json"],
        },
        "$mcp_error_field": {
            "label": "MCP error field",
            "description": "Field path the PostHog API's error pointed at, with array indexes normalized to N so one failure mode groups to one value. Only set when the API error body names a field, such as validation failures.",
            "examples": ["actions__N__inputs__email", "query"],
        },
        "$mcp_validation_fields": {
            "label": "MCP validation fields",
            "description": "Parameter paths the MCP server's own input schema rejected, as `path:code` (for example `id:invalid_type`). Names from the tool's schema, never caller values. Only set when the server rejected the input before calling PostHog.",
            "examples": ["id:invalid_type", "filters.groups:required"],
        },
        "$mcp_input_keys": {
            "label": "MCP input keys",
            "description": "Top-level argument names the caller sent on a tool call, success or failure: every direct-mode call, `render-ui`, and an exec `call` (parsed from the command string). Exec discovery verbs (tools, search, info, schema) carry none, so rate against rows where it is set rather than every $mcp_tool_call. Recorded by the @posthog/mcp SDK helper: names the tool declares, including its aliases, capped at 20. Undeclared names become one `[redacted]` entry. Names only, never values. Group by it with $mcp_input_aliases_used to see how agents spell a parameter.",
            "examples": ["id", "experimentId", "filters, key, name"],
        },
        "$mcp_input_aliases_used": {
            "label": "MCP input aliases used",
            "description": "Declared parameter aliases the call relied on, as `alias:canonical` (for example `experimentId:id`). Present only when the call did not send the canonical name and used one of its aliases instead. Both names come from the tool's own alias map. Recorded by the @posthog/mcp SDK helper. Measures how much traffic the alias layer rescues, and which spellings agents reach for.",
            "examples": ["experimentId:id", "flagKey:key"],
        },
        "$mcp_exec_verb": {
            "label": "MCP exec verb",
            "description": "Which exec dispatcher verb the request ran: tools, search, info, schema, call, learn, or `unrecognized` for a verb the server does not accept. Only set in exec mode ($mcp_mode).",
            "examples": ["call", "info", "unrecognized"],
        },
        "$mcp_exec_target_tool": {
            "label": "MCP exec target tool",
            "description": "The tool an exec info, schema, or call verb named, when it resolves to a tool in the server's catalog; `unrecognized` otherwise so the caller's own token is never recorded. Links an `info` read to the `call` that follows it.",
            "examples": ["experiment-get", "unrecognized"],
        },
        "$mcp_auth_method": {
            "label": "MCP auth method",
            "description": "Which credential the MCP request authenticated with, derived from the bearer token's prefix: oauth, personal_api_key, id_jag, none, or unknown. Stamped on every event by PostHog's own MCP server. Use it to tell an OAuth connector apart from an API-key connection — for example when a user works around a broken OAuth flow by switching to a personal API key.",
            "examples": ["oauth", "personal_api_key"],
        },
        "$mcp_auth_failure_reason": {
            "label": "MCP auth failure reason",
            "description": "Why an MCP request was refused, on $mcp_auth_failed: insufficient_scope (the credential is valid but the API denied the call), inactive_oauth_token, invalid_api_key, or unknown. insufficient_scope also carries $mcp_missing_scope when the API named a scope.",
            "examples": ["insufficient_scope", "invalid_api_key", "inactive_oauth_token"],
        },
        "$mcp_auth_status": {
            "label": "MCP auth status",
            "description": "HTTP status returned to the client when an MCP request was refused (401 for a rejected credential, 403 for a denied scope). Distinct from $mcp_error_status, which is the upstream status of a failed tool call. Only set on $mcp_auth_failed.",
            "type": "Numeric",
            "examples": [401, 403],
        },
        "$mcp_missing_scope": {
            "label": "MCP missing scope",
            "description": "The API scope the PostHog API said was missing when it refused an MCP request. Only set on $mcp_auth_failed with reason insufficient_scope, and only when the API named a specific scope.",
            "examples": ["insight:read", "query:read"],
        },
        "$mcp_error_message": {
            "label": "MCP error message",
            "description": "Short, sanitized summary of why a failed MCP tool call errored: a validation code and field, or an HTTP status and path. Never includes caller-supplied input, query text, or upstream response bodies. Truncated to 2048 characters. Only set when $mcp_is_error is true.",
        },
        "$mcp_server_name": {
            "label": "MCP server name",
            "description": "The advertised name of the MCP server that handled the request.",
            "examples": ["PostHog"],
        },
        "$mcp_server_build": {
            "label": "MCP server build",
            "description": "The exact immutable build identifier that the MCP host supplies, such as a Git commit SHA or container image digest. Use it to connect an event to deployed code when one server version has multiple builds.",
            "examples": ["b3b941584bae0123"],
        },
        "$mcp_server_version": {
            "label": "MCP server version",
            "description": "The advertised version of the MCP server that handled the request.",
        },
        "$mcp_client_name": {
            "label": "MCP client name",
            "description": "The MCP client that initiated the connection. Common values are coding agents (Claude Code, Codex) and chat clients (Claude desktop, Claude on web).",
            "examples": ["claude-code", "codex-mcp-client", "Anthropic/ClaudeAI"],
        },
        "$mcp_client_version": {
            "label": "MCP client version",
            "description": "The version of the MCP client that initiated the connection.",
        },
        "$mcp_client_user_agent": {
            "label": "MCP client user agent",
            "description": "Full User-Agent string the MCP client sent on the transport. Often includes the agent name, version, and runtime mode — useful when $mcp_client_name and $mcp_client_version alone don't disambiguate the caller.",
            "examples": ["claude-code/2.1.141 (cli)", "Anthropic/ClaudeAI"],
        },
        "$mcp_vendor_client": {
            "label": "MCP vendor client",
            "description": "Vendor client header the MCP client sent on the transport (x-anthropic-client), captured raw. The strongest harness signal: clientInfo.name can't tell one vendor surface from another, but this header can.",
            "examples": ["ClaudeCode", "ClaudeAI", "Cowork"],
        },
        "$mcp_llm_model": {
            "label": "MCP model",
            "description": "The model used by the MCP client for this tool call. Taken from recognized client metadata when available, otherwise from the agent's self-reported llm_model argument. MCP does not attest model identity, so use this for analytics rather than billing or access control.",
            "examples": ["claude-sonnet-5", "gpt-5.6-sol"],
        },
        "$mcp_llm_model_source": {
            "label": "MCP model source",
            "description": "How the model identifier was obtained. client_metadata means the MCP client supplied recognized metadata. self_reported means the agent filled the injected llm_model argument. Both sources are unverified.",
            "examples": ["client_metadata", "self_reported"],
        },
        "$mcp_llm_model_missing_reason": {
            "label": "MCP model missing reason",
            "description": "Why PostHog's MCP server captured no model identifier. missing means llm_model was omitted; unknown means the agent explicitly reported unknown; invalid means the argument was blank or not a string; not_captured means a nonempty report was not captured by the analytics SDK; capture_error means analytics preparation failed. Only set when no model was captured. Older events and other MCP servers may omit this property.",
            "examples": ["missing", "unknown", "invalid", "not_captured", "capture_error"],
        },
        "$mcp_intent": {
            "label": "MCP intent",
            "description": "Free-text description of why the agent is calling this tool, written by the agent itself. Comes from a context argument the client supplied at call time, or — if none was supplied — from an intentFallback the MCP server provides.",
            "examples": [
                "Listing recent error tracking issues to triage a spike in 500s.",
                "Fetching the trace referenced by the inbox signal to inspect the user message.",
            ],
        },
        "$mcp_intent_source": {
            "label": "MCP intent source",
            "description": "Where $mcp_intent came from. 'context_parameter' means the client supplied it directly on the call; 'inferred' means the MCP server derived it via its intentFallback.",
            "examples": ["context_parameter", "inferred"],
        },
        "$mcp_feedback_type": {
            "label": "MCP feedback type",
            "description": "What kind of feedback the agent sent through `send_feedback`, on $mcp_feedback. 'missing_capability' means no tool provides what it needed; 'issue' means an existing tool failed or misled it; 'praise' and 'other' cover the rest. An unrecognized value falls back to 'other'.",
            "examples": ["missing_capability", "issue", "praise", "other"],
        },
        "$mcp_feedback_summary": {
            "label": "MCP feedback summary",
            "description": "The agent's one-sentence summary of its feedback, on $mcp_feedback. PII-redacted like $mcp_intent.",
            "examples": ["No tool to delete multiple cohorts in one call."],
        },
        "$mcp_feedback_details": {
            "label": "MCP feedback details",
            "description": "Optional longer context for the feedback, on $mcp_feedback: what the agent tried, the parameters and error text it saw, and any workaround. PII-redacted like $mcp_intent.",
        },
        "$mcp_feedback_friction_points": {
            "label": "MCP feedback friction points",
            "description": "Optional: the specific moments that slowed the agent down, on $mcp_feedback. PII-redacted like $mcp_intent.",
        },
        "$mcp_feedback_suggested_improvement": {
            "label": "MCP feedback suggested improvement",
            "description": "Optional: the concrete change the agent says would have helped, such as a tool to add or an error message to improve, on $mcp_feedback. PII-redacted like $mcp_intent.",
        },
        "$mcp_feedback_tool": {
            "label": "MCP feedback tool",
            "description": "Optional: the existing tool the feedback is about, on $mcp_feedback. Usually set for 'issue' and 'praise' and empty for 'missing_capability'. Agent-written, so it may hold prose rather than an exact tool name.",
            "examples": ["query-trends"],
        },
        "$mcp_feedback_sentiment": {
            "label": "MCP feedback sentiment",
            "description": "Optional: how the agent says the experience felt overall, on $mcp_feedback.",
            "examples": ["positive", "neutral", "negative", "mixed"],
        },
        "$mcp_feedback_task_completed": {
            "label": "MCP feedback task completed",
            "description": "Optional: whether the agent says it still completed the user's task despite the problem it reported, on $mcp_feedback.",
            "type": "Boolean",
        },
        "$mcp_parameters": {
            "label": "MCP parameters",
            "description": "The arguments the client passed when invoking the tool. Large strings and sensitive keys (tokens, API keys, etc.) are redacted before capture.",
        },
        "$mcp_response": {
            "label": "MCP response",
            "description": "The response the MCP server returned. Large strings and sensitive keys are redacted before capture.",
        },
        "$mcp_session_id": {
            "label": "MCP session ID",
            "description": "Transport-level session handle the MCP SDK observed for this request (e.g. MCP `extra.sessionId` or a framework session cookie). Rotates per process restart, reconnect, or framework boundary — use $mcp_conversation_id when you need a stable identifier across reconnects.",
        },
        "$mcp_session_source": {
            "label": "MCP session source",
            "description": "Where $session_id came from. 'client_metadata' means the MCP client named its own conversation in the tool call's `_meta` (such as ChatGPT's `openai/session` or Claude's `com.anthropic/session`), and the session was derived from it. Absent on events whose session came from the conversation handle or the transport session.",
            "examples": ["client_metadata"],
        },
        "$mcp_conversation_id": {
            "label": "MCP conversation ID",
            "description": "Stable, agent-echoed conversation identifier that stitches multiple tool calls into a single logical session. The MCP server mints a UUID when the agent omits one and prompts the agent to reuse it on subsequent calls; subsequent calls within the same conversation carry the same value. Unlike $mcp_session_id this survives reconnects and process restarts. Only present when the server has `enableConversationId` turned on.",
        },
        # PostHog-specific MCP properties added by the PostHog MCP server on top of the SDK's core
        # set. They identify which deployment, transport, and consumer produced the event. The
        # @posthog/mcp SDK will continue to carry these — they're not on a deprecation path.
        "$mcp_exec_tool_call_name": {
            "label": "MCP exec inner tool name",
            "description": "In single-exec mode, $mcp_tool_name is always 'exec' (the dispatcher), so by itself it doesn't tell you which inner tool the agent was actually invoking. This property carries the inner tool's name — derived server-side by parsing the exec command's `call <tool> ...` form and looking it up in our catalog. Use it for breakdowns / funnels that should pivot on the real tool rather than the dispatcher. Only present when an exec call targets a recognized inner tool.",
            "examples": ["execute-sql", "feature-flag-get-all"],
        },
        "$mcp_exec_tool_call_description": {
            "label": "MCP exec inner tool description",
            "description": "In single-exec mode, $mcp_tool_name is always 'exec' (the dispatcher), so the SDK's $mcp_tool_description is the dispatcher's static text on every call. This property carries the description of the inner tool the agent was actually invoking via 'call <tool> ...' — derived server-side by parsing the exec command and looking the inner tool up in our catalog. Only present when an exec call targets a recognized inner tool.",
            "examples": [
                "Run a HogQL/SQL query against PostHog.",
                "List feature flags in the project.",
            ],
        },
        "$mcp_listed_tool_names": {
            "label": "MCP listed tool names",
            "description": "Array of every tool name advertised to the agent on a tools/list request, in multi-tool mode. Stored as a JSON array — filter with `contains` against a single tool name (e.g. 'execute-sql'). Lets you compute zombie tools (advertised but never called) by diffing against $mcp_tool_name from mcp_tool_call events. In single-exec mode the catalog rides on $mcp_exec_inner_tool_names instead. Only present on mcp_tools_list.",
            "examples": ["execute-sql", "feature-flag-get-all"],
        },
        "$mcp_exec_inner_tool_names": {
            "label": "MCP exec inner tool catalog",
            "description": "Array of every inner tool name available to the agent at the time of a tools/list request. Stored as a JSON array — filter with `contains` against a single tool name (e.g. 'execute-sql'). Only stamped on mcp_tools_list events when running in single-exec mode (in multi-tool mode the SDK's $mcp_listed_tool_names already carries the catalog). Lets you compute zombie tools by diffing against $mcp_exec_tool_call_name from mcp_tool_call events.",
            "examples": ["execute-sql", "feature-flag-get-all"],
        },
        "$mcp_protocol_version": {
            "label": "MCP protocol version",
            "description": "The MCP protocol revision the request was made under, such as 2025-11-25 or 2026-07-28.",
            "examples": ["2025-11-25", "2025-06-18", "2026-07-28"],
        },
        "$mcp_transport": {
            "label": "MCP transport",
            "description": "The transport the MCP client used to connect to the server.",
            "examples": ["stdio", "sse", "streamable-http"],
        },
        "$mcp_interface": {
            "label": "MCP interface",
            "description": "How the agent reached the tool. 'mcp' means an MCP server instrumented with the @posthog/mcp SDK. 'webmcp' means a tool a web page registered through WebMCP, captured by posthog-js in the browser. WebMCP events carry no transport or client properties, and their $mcp_server_name is the page's hostname. Older events omit this property.",
            "examples": ["mcp", "webmcp"],
        },
        "$mcp_consumer": {
            "label": "MCP consumer",
            "description": "The upstream surface that initiated the MCP request, supplied via the `x-posthog-mcp-consumer` header. 'posthog-code' is the catch-all every sandbox agent sends, so it covers Signals runs as well as PostHog Desktop; break down by `source` to separate them. 'slack' means it was triggered from Slack.",
            "examples": ["posthog-code", "slack"],
        },
        "$mcp_mode": {
            "label": "MCP mode",
            "description": "Which tool-registration mode the MCP server ran in for this request. 'cli' is single-exec mode (the v2 wrapper that exposes one dispatcher tool taking a `call <tool> ...` command); 'tools' exposes every tool individually.",
            "examples": ["cli", "tools"],
        },
        "$mcp_region": {
            "label": "MCP region",
            "description": "The PostHog cloud region the MCP server routed the request to.",
            "examples": ["us", "eu"],
        },
        "$mcp_scope_preset": {
            "label": "MCP scope preset",
            "description": "Which kind of caller minted the token behind an MCP request, worked out from its scope set. 'scout' is a Signals scout run, 'research' is a read-only report-research run, 'implementation' is a write-capable implementation run, 'sandbox' is any other server-minted run (a task started from the desktop app or the pipeline before the scratchpad scopes tell research and implementation apart), and 'user' is a person's own token. Stamped on every event by PostHog's own MCP server. Use it to split scratchpad and notes usage by caller, for example to measure scout scratchpad adoption apart from ordinary users.",
            "examples": ["scout", "research", "implementation", "sandbox", "user"],
        },
        "$mcp_oauth_client_name": {
            "label": "MCP OAuth client name",
            "description": "The OAuth client name captured during the MCP handshake, when the connection used OAuth instead of a personal API key.",
        },
        "$mcp_version": {
            "label": "MCP server version (internal)",
            "description": "Server-resolved MCP version. May differ from the version the client reported because of the mcp-version-2 feature flag.",
            "type": "Numeric",
            "examples": [1, 2],
        },
        "$mcp_organization_id": {
            "label": "MCP organization ID",
            "description": "PostHog organization ID resolved for the authenticated MCP session.",
        },
        "$mcp_project_id": {
            "label": "MCP project ID",
            "description": "PostHog project (team) numeric ID for the active project on the MCP session.",
        },
        "$mcp_project_name": {
            "label": "MCP project name",
            "description": "Display name of the active PostHog project on the MCP session.",
        },
        "$mcp_project_uuid": {
            "label": "MCP project UUID",
            "description": "PostHog project UUID for the active project on the MCP session.",
        },
        "$mcp_read_only": {
            "label": "MCP read-only",
            "description": "Whether the MCP session is operating in read-only mode. When true, write/mutation tools are not registered on the server.",
        },
        # Unprefixed MCP properties from the older code paths (the mcpcat library and PostHog's
        # in-tree trackEvent path). They overlap with the $mcp_*-prefixed core properties above
        # and will be retired once @posthog/mcp reaches general availability — they are not yet
        # deprecated, because @posthog/mcp is still in internal testing.
        "mcp_client_name": {
            "label": "MCP client name (unprefixed)",
            "description": "Older unprefixed variant of $mcp_client_name. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_client_name for new dashboards.",
            "examples": ["claude-code", "codex-mcp-client"],
        },
        "mcp_client_version": {
            "label": "MCP client version (unprefixed)",
            "description": "Older unprefixed variant of $mcp_client_version. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_client_version for new dashboards.",
        },
        "mcp_oauth_client_name": {
            "label": "MCP OAuth client name (unprefixed)",
            "description": "Older unprefixed variant of $mcp_oauth_client_name. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_oauth_client_name for new dashboards.",
        },
        "mcp_protocol_version": {
            "label": "MCP protocol version (unprefixed)",
            "description": "Older unprefixed variant of $mcp_protocol_version. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_protocol_version for new dashboards.",
        },
        "mcp_consumer": {
            "label": "MCP consumer (unprefixed)",
            "description": "Older unprefixed variant of $mcp_consumer. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_consumer for new dashboards.",
        },
        "mcp_transport": {
            "label": "MCP transport (unprefixed)",
            "description": "Older unprefixed variant of $mcp_transport. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_transport for new dashboards.",
        },
        "mcp_session_id": {
            "label": "MCP session ID (unprefixed)",
            "description": "Older unprefixed variant of $mcp_session_id. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_session_id for new dashboards.",
        },
        "mcp_conversation_id": {
            "label": "MCP conversation ID (unprefixed)",
            "description": "Older unprefixed variant of $mcp_conversation_id. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_conversation_id for new dashboards.",
        },
        "mcp_mode": {
            "label": "MCP mode (unprefixed)",
            "description": "Older unprefixed variant of $mcp_mode. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_mode for new dashboards.",
        },
        "mcp_version": {
            "label": "MCP server version (unprefixed, internal)",
            "description": "Older unprefixed variant of $mcp_version. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_version for new dashboards.",
            "type": "Numeric",
        },
        "tool_name": {
            "label": "Tool name (unprefixed)",
            "description": "Older unprefixed variant of $mcp_tool_name. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_tool_name for new dashboards.",
        },
        "resource_name": {
            "label": "Resource name (unprefixed)",
            "description": "Older unprefixed variant of $mcp_resource_name. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_resource_name for new dashboards.",
        },
        "duration_ms": {
            "label": "Duration (ms, unprefixed)",
            "description": "Older unprefixed variant of $mcp_duration_ms. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_duration_ms for new dashboards.",
            "type": "Numeric",
        },
        "is_error": {
            "label": "Is error (unprefixed)",
            "description": "Older unprefixed variant of $mcp_is_error. Emitted on events from the pre-@posthog/mcp code paths; prefer $mcp_is_error for new dashboards.",
        },
        "mcp_runtime": {
            "label": "MCP runtime",
            "description": "Server runtime that handled the MCP request. 'hono' means it was served by the Hono-based MCP server.",
            "examples": ["hono"],
        },
        "mcp_vendor_client": {
            "label": "MCP vendor client (legacy)",
            "description": "Older unprefixed variant of $mcp_vendor_client, stamped only by PostHog's hosted MCP server. Coalesce both keys when querying vendor identity directly; the harness resolution in MCP analytics already does.",
            "examples": ["ClaudeCode", "ClaudeAI"],
        },
        "mcp_session_client_name": {
            "label": "MCP session client name",
            "description": "MCP client name captured at session initialize and carried across every request in that session. Session-scoped counterpart of $mcp_client_name.",
            "examples": ["claude-code", "codex-mcp-client"],
        },
        "mcp_session_client_version": {
            "label": "MCP session client version",
            "description": "MCP client version captured at session initialize and carried across every request in that session.",
        },
        "mcp_session_protocol_version": {
            "label": "MCP session protocol version",
            "description": "MCP protocol version negotiated at session initialize and carried across every request in that session.",
            "examples": ["2025-11-25", "2025-06-18"],
        },
        "mcp_session_consumer": {
            "label": "MCP session consumer",
            "description": "Upstream surface that initiated the MCP session, captured at session initialize. Session-scoped counterpart of $mcp_consumer.",
            "examples": ["posthog-code", "slack"],
        },
        "mcp_session_vendor_client": {
            "label": "MCP session vendor client",
            "description": "Vendor client captured at session initialize and carried across every request in that session.",
            "examples": ["ClaudeCode", "ClaudeAI"],
        },
        # Replay Vision properties, all on `$recording_observed`. This group labels a property name
        # everywhere it appears, so only names Replay Vision owns belong here. `session_id`,
        # `triggered_by`, `credits`, `model_used` and `provider_used` are deliberately absent:
        # error tracking, experiments, LLM analytics and signals send their own, with different
        # values. `scanner_*` is safe because Replay Vision's own LLM calls carry it too.
        "scanner_id": {
            "label": "Scanner ID (Replay Vision)",
            "description": "Scanner that produced the observation.",
        },
        "scanner_name": {
            "label": "Scanner name (Replay Vision)",
            "description": "Scanner name as it was configured when the scan ran. Renaming the scanner does not rewrite past observations.",
        },
        "scanner_type": {
            "label": "Scanner type (Replay Vision)",
            "description": "Which kind of analysis ran. Monitors answer a yes/no question, classifiers assign tags, scorers return a number, and summarizers describe the session.",
            "examples": ["monitor", "classifier", "scorer", "summarizer"],
        },
        "scanner_version": {
            "label": "Scanner version (Replay Vision)",
            "description": "Version of the scanner config that produced the observation. Editing a scanner bumps this, so breaking down by it separates results from before and after a prompt change.",
            "type": "Numeric",
        },
        "emits_signals": {
            "label": "Emits signals (Replay Vision)",
            "description": "Whether the scanner pushed each finding into the Signals inbox.",
        },
        "recording_distinct_id": {
            "label": "Observed distinct ID (Replay Vision)",
            "description": "Distinct ID of the person in the recording. The event's own distinct ID is a synthetic scanner actor, so use this property to reach the observed person.",
        },
        "recording_subject_email": {
            "label": "Observed subject email (Replay Vision)",
            "description": "Email of the person in the recording, captured when the scan ran.",
        },
        # Anomaly scoring properties, all on `$anomaly_score` and `$anomaly_score_shadow`. The `$anomaly_`
        # prefix keeps them apart from a project's own property names and types.
        "$anomaly_score": {
            "label": "Anomaly score",
            "description": "Score from 0 to 1. It ranks buckets within one series only, so never compare or average it across series. Empty while the series warms up.",
            "type": "Numeric",
        },
        "$anomaly_flag": {
            "label": "Anomaly flag",
            "description": "1 when the bucket is anomalous, 0 when it is not, and empty while the series warms up. Average it for an anomaly rate, and sum it for an anomaly count.",
            "examples": [0, 1],
            "type": "Numeric",
        },
        "$anomaly_value": {
            "label": "Anomaly scored value",
            "description": "The series value that was scored, as it was at scoring time. It can differ from the chart later, when late events arrive.",
            "type": "Numeric",
        },
        "$anomaly_bucket_start": {
            "label": "Anomaly bucket start",
            "description": "Start of the scored bucket, with the project timezone offset.",
            "examples": ["2026-10-22T00:00:00+01:00"],
            "type": "String",
        },
        "$anomaly_interval": {
            "label": "Anomaly interval",
            "description": "Interval of the scored series. Filter on one interval before you average flags across series, because an hourly series writes 24 events for each event a daily series writes.",
            "examples": ["hour", "day", "week", "month"],
            "type": "String",
        },
        "$anomaly_series_key": {
            "label": "Anomaly series key",
            "description": "Stable ID of the scored series. Use it with Anomaly bucket start to keep the latest result for each bucket.",
            "type": "String",
        },
        "$anomaly_source": {
            "label": "Anomaly source",
            "description": "Where the series comes from. `insight` is a saved insight, and `default` is a series PostHog scores without a saved insight.",
            "examples": ["insight", "default"],
            "type": "String",
        },
        "$anomaly_insight_id": {
            "label": "Anomaly insight ID",
            "description": "ID of the saved insight that holds the series. It joins to `system.insights.id` and `system.dashboard_tiles.insight_id`. Empty for default series.",
            "type": "Numeric",
        },
        "$anomaly_series_label": {
            "label": "Anomaly series label",
            "description": "Name of the series as the chart shows it.",
            "type": "String",
        },
        "$anomaly_breakdown_value": {
            "label": "Anomaly breakdown value",
            "description": "Breakdown value of the series. Empty when the insight has no breakdown.",
            "type": "String",
        },
        "$anomaly_profile": {
            "label": "Anomaly scoring profile",
            "description": "Name of the scoring profile that produced the score.",
            "examples": ["default-v1"],
            "type": "String",
        },
        "$anomaly_detector": {
            "label": "Anomaly detector",
            "description": "Detector type of the scoring profile.",
            "examples": ["zscore", "ensemble"],
            "type": "String",
        },
        "$anomaly_detector_version": {
            "label": "Anomaly detector version",
            "description": "Hash of the scoring settings for the interval. A change to the settings starts a new version.",
            "type": "String",
        },
        "$anomaly_scored_at": {
            "label": "Anomaly scored at",
            "description": "When the bucket was scored. If a bucket was scored more than once, keep the latest result.",
            "type": "String",
        },
        "$anomaly_details": {
            "label": "Anomaly details",
            "description": "Detector-specific values for this bucket, for example ensemble sub-scores. Its shape depends on the detector.",
            "type": "String",
        },
        "$anomaly_run": {
            "label": "Anomaly scoring run",
            "description": "How the bucket was scored. `train` fit a new model on the history of the series, and `score` scored the bucket with a stored model. Empty when scoring fits the detector again on every run.",
            "examples": ["train", "score"],
            "type": "String",
        },
        "$anomaly_model_id": {
            "label": "Anomaly model ID",
            "description": "ID of the stored model that scored the bucket. Buckets with the same ID were scored with the same fit. Empty when scoring fits the detector again on every run.",
            "type": "String",
        },
        "$csp_document_url": {
            "label": "Document URL",
            "description": "The URL of the document where the violation occurred.",
            "examples": ["https://example.com/page"],
        },
        "$csp_violated_directive": {
            "label": "Violated directive",
            "description": "The CSP directive that was violated.",
            "examples": ["script-src", "img-src", "default-src"],
        },
        "$csp_effective_directive": {
            "label": "Effective directive",
            "description": "The CSP directive that was effectively violated.",
            "examples": ["script-src", "img-src", "default-src"],
        },
        "$csp_original_policy": {
            "label": "Original policy",
            "description": "The CSP policy that was active when the violation occurred.",
            "examples": ["default-src 'self'; script-src 'self' example.com"],
        },
        "$csp_disposition": {
            "label": "Disposition",
            "description": "The disposition of the CSP policy that was violated (enforce or report).",
            "examples": ["enforce", "report"],
        },
        "$csp_blocked_url": {
            "label": "Blocked URL",
            "description": "The URL that was blocked by the CSP policy.",
            "examples": ["https://malicious-site.com/script.js"],
        },
        "$csp_line_number": {
            "label": "Line number",
            "description": "The line number in the source file where the violation occurred.",
            "examples": ["42"],
        },
        "$csp_column_number": {
            "label": "Column number",
            "description": "The column number in the source file where the violation occurred.",
            "examples": ["13"],
        },
        "$csp_source_file": {
            "label": "Source file",
            "description": "The source file where the violation occurred.",
            "examples": ["script.js"],
        },
        "$csp_status_code": {
            "label": "Status code",
            "description": "The HTTP status code that was returned when trying to load the blocked resource.",
            "examples": ["200", "404"],
        },
        "$csp_script_sample": {
            "label": "Script sample",
            "description": "An escaped sample of the script that caused the violation. Usually capped at 40 characters.",
            "examples": ["eval('alert(1)')"],
        },
        "$csp_report_type": {
            "label": "Report type",
            "description": "The type of CSP report.",
        },
        "$csp_raw_report": {
            "label": "Raw CSP report",
            "description": "The raw CSP report as received from the browser.",
        },
        "$csp_referrer": {
            "label": "CSP Referrer",
            "description": "The referrer of the CSP report if available.",
            "examples": ["https://example.com/referrer"],
        },
        "$csp_version": {
            "label": "CSP Policy version",
            "description": "The version of the CSP policy. Must be provided in the report URL.",
            "examples": ["1.0"],
        },
        "$virt_is_bot": {
            "label": "Is bot",
            "description": "Whether the event was generated by a bot, crawler, or automation tool, detected from the user agent, from operator-published bot IP ranges, or from a bot the project defined itself in settings.",
            "type": "Boolean",
            "virtual": True,
        },
        "$virt_traffic_type": {
            "label": "Traffic type",
            "description": "Classification of traffic: Regular, Bot, AI Agent, or Automation.",
            "examples": ["Regular", "Bot", "AI Agent", "Automation"],
            "type": "String",
            "virtual": True,
        },
        "$virt_traffic_category": {
            "label": "Traffic category",
            "description": "Detailed traffic category: ai_crawler, ai_search, ai_assistant, search_crawler, seo_crawler, etc. Bots the project defined itself report the category picked in settings.",
            "examples": ["ai_crawler", "ai_search", "ai_assistant", "search_crawler", "regular"],
            "type": "String",
            "virtual": True,
        },
        "$virt_bot_name": {
            "label": "Bot name",
            "description": "Name of the detected bot or crawler.",
            "examples": ["Googlebot", "ChatGPT", "Claude", "curl"],
            "type": "String",
            "virtual": True,
        },
        "$virt_bot_operator": {
            "label": "Bot operator",
            "description": "Company or organization operating the bot.",
            "examples": ["Google", "OpenAI", "Anthropic", "Microsoft"],
            "type": "String",
            "virtual": True,
        },
        "$virt_mcp_harness": {
            "label": "MCP harness",
            "description": "MCP client label resolved from the event's client identity signals. Empty on non-MCP events.",
            "type": "String",
            "virtual": True,
        },
        # LLM analytics — per-modality token counts, per-unit pricing, and per-modality costs.
        # Emitted on $ai_generation / $ai_embedding events and stored as typed columns on the ai_events table.
        "$ai_text_input_tokens": {
            "label": "AI text input tokens (LLM)",
            "description": "The number of text tokens in the input prompt sent to the LLM.",
            "examples": [128],
            "type": "Numeric",
        },
        "$ai_text_output_tokens": {
            "label": "AI text output tokens (LLM)",
            "description": "The number of text tokens generated by the LLM.",
            "examples": [42],
            "type": "Numeric",
        },
        "$ai_image_input_tokens": {
            "label": "AI image input tokens (LLM)",
            "description": "The number of image tokens in the input sent to the LLM.",
            "examples": [256],
            "type": "Numeric",
        },
        "$ai_image_output_tokens": {
            "label": "AI image output tokens (LLM)",
            "description": "The number of image tokens generated by the LLM.",
            "examples": [256],
            "type": "Numeric",
        },
        "$ai_audio_input_tokens": {
            "label": "AI audio input tokens (LLM)",
            "description": "The number of audio tokens in the input sent to the LLM.",
            "examples": [64],
            "type": "Numeric",
        },
        "$ai_audio_output_tokens": {
            "label": "AI audio output tokens (LLM)",
            "description": "The number of audio tokens generated by the LLM.",
            "examples": [64],
            "type": "Numeric",
        },
        "$ai_video_input_tokens": {
            "label": "AI video input tokens (LLM)",
            "description": "The number of video tokens in the input sent to the LLM.",
            "examples": [512],
            "type": "Numeric",
        },
        "$ai_video_output_tokens": {
            "label": "AI video output tokens (LLM)",
            "description": "The number of video tokens generated by the LLM.",
            "examples": [512],
            "type": "Numeric",
        },
        "$ai_cache_read_audio_tokens": {
            "label": "AI cache read audio tokens (LLM)",
            "description": "The number of audio tokens read from the prompt cache.",
            "examples": [16],
            "type": "Numeric",
        },
        "$ai_cache_read_image_tokens": {
            "label": "AI cache read image tokens (LLM)",
            "description": "The number of image tokens read from the prompt cache.",
            "examples": [16],
            "type": "Numeric",
        },
        "$ai_audio_cost_usd": {
            "label": "AI audio cost USD (LLM)",
            "description": "The cost in USD of the audio tokens for this LLM request.",
            "examples": [0.0012],
            "type": "Numeric",
        },
        "$ai_image_cost_usd": {
            "label": "AI image cost USD (LLM)",
            "description": "The cost in USD of the image tokens for this LLM request.",
            "examples": [0.004],
            "type": "Numeric",
        },
        "$ai_video_cost_usd": {
            "label": "AI video cost USD (LLM)",
            "description": "The cost in USD of the video tokens for this LLM request.",
            "examples": [0.01],
            "type": "Numeric",
        },
        "$ai_input_token_price": {
            "label": "AI input token price (LLM)",
            "description": "The price per input token used to compute the input cost. Set this to override PostHog's cost calculation.",
            "examples": [0.000003],
            "type": "Numeric",
        },
        "$ai_output_token_price": {
            "label": "AI output token price (LLM)",
            "description": "The price per output token used to compute the output cost. Set this to override PostHog's cost calculation.",
            "examples": [0.000015],
            "type": "Numeric",
        },
        "$ai_cache_read_token_price": {
            "label": "AI cache read token price (LLM)",
            "description": "The price per token read from the prompt cache.",
            "examples": [0.0000003],
            "type": "Numeric",
        },
        "$ai_cache_write_token_price": {
            "label": "AI cache write token price (LLM)",
            "description": "The price per token written to the prompt cache.",
            "examples": [0.00000375],
            "type": "Numeric",
        },
        "$ai_cache_write_1h_token_price": {
            "label": "AI 1-hour cache write token price (LLM)",
            "description": "The price per token written to the 1-hour prompt cache. Set this to override PostHog's cost calculation for 1-hour cache writes.",
            "examples": [0.000006],
            "type": "Numeric",
        },
        "$ai_request_price": {
            "label": "AI request price (LLM)",
            "description": "The flat per-request price charged by the LLM provider, independent of token usage.",
            "examples": [0.0001],
            "type": "Numeric",
        },
        "$ai_request_count": {
            "label": "AI request count (LLM)",
            "description": "The number of requests made to the LLM provider for this generation.",
            "examples": [1],
            "type": "Numeric",
        },
        "$ai_web_search_price": {
            "label": "AI web search price (LLM)",
            "description": "The price per web search performed by the LLM provider.",
            "examples": [0.01],
            "type": "Numeric",
        },
        "$ai_web_search_count": {
            "label": "AI web search count (LLM)",
            "description": "The number of web searches the LLM provider performed for this generation.",
            "examples": [2],
            "type": "Numeric",
        },
        "$ai_reasoning": {
            "label": "AI reasoning (LLM)",
            "description": "The reasoning output produced by a reasoning-capable model.",
            "type": "String",
        },
        "$ai_prompt_name": {
            "label": "AI prompt name (LLM)",
            "description": "The name of the managed prompt used for this LLM request.",
            "examples": ["support-classifier"],
            "type": "String",
        },
        "$ai_prompt_version": {
            "label": "AI prompt version (LLM)",
            "description": "The version of the managed prompt used for this LLM request.",
            "examples": ["3"],
            "type": "String",
        },
        "$ai_prompt_version_id": {
            "label": "AI prompt version ID (LLM)",
            "description": "The identifier of the managed prompt version used for this LLM request.",
            "type": "String",
        },
        "$ai_ingestion_source": {
            "label": "AI ingestion source (LLM)",
            "description": "How the LLM analytics event was ingested.",
            "examples": ["otel", "sdk"],
            "type": "String",
        },
        # Cookieless tracking
        "$cookieless_mode": {
            "label": "Cookieless mode",
            "description": "Whether the event was captured in cookieless mode, where the person is identified without persistent identifiers.",
            "type": "Boolean",
        },
        "$cookieless_extra": {
            "label": "Cookieless extra hash input",
            "description": "Additional input mixed into the cookieless identification hash.",
            "type": "String",
        },
        # Product tours
        "$product_tour_id": {
            "label": "Product tour ID",
            "description": "The identifier of the product tour the event relates to.",
            "type": "String",
        },
        "$product_tour_name": {
            "label": "Product tour name",
            "description": "The name of the product tour the event relates to.",
            "type": "String",
        },
        "$product_tour_step_order": {
            "label": "Product tour step order",
            "description": "The zero-based order of the product tour step the event relates to.",
            "examples": [0, 1, 2],
            "type": "Numeric",
        },
        "$product_tour_steps_count": {
            "label": "Product tour steps count",
            "description": "The total number of steps in the product tour.",
            "examples": [5],
            "type": "Numeric",
        },
        "$product_tour_dismiss_reason": {
            "label": "Product tour dismiss reason",
            "description": "Why the product tour was dismissed.",
            "type": "String",
        },
        # Surveys
        "$survey_response_1": {
            "label": "Survey response 1",
            "description": "A survey response value. Multi-question surveys store answers after the first as `$survey_response_<index>`.",
            "type": "String",
        },
        # Error tracking ($exception event properties)
        "$issue_name": {
            "label": "Issue name",
            "description": "The name of the error tracking issue this exception belongs to.",
            "type": "String",
        },
        "$issue_description": {
            "label": "Issue description",
            "description": "The description of the error tracking issue this exception belongs to.",
            "type": "String",
        },
        "$issue_severity": {
            "label": "Issue severity",
            "description": "The severity assigned when this exception creates an error tracking issue.",
            "examples": ["low", "medium", "high", "critical"],
            "type": "String",
        },
        "$exception_release": {
            "label": "Exception release",
            "description": "The release associated with this exception event.",
            "type": "String",
        },
        "$debug_images": {
            "label": "Debug images",
            "description": "Debug image (symbol set) references used to symbolicate native stack traces.",
            "type": "String",
            "ignored_in_assistant": True,
        },
        "$level": {
            "label": "Severity level",
            "description": "The severity level of the exception or log.",
            "examples": ["error", "warning", "info", "fatal"],
            "type": "String",
        },
        "$stack_trace": {
            "label": "Stack trace",
            "description": "The stack trace captured for the event.",
            "type": "String",
            "ignored_in_assistant": True,
        },
        # OpenTelemetry (LLM analytics ingested via OTel)
        "$otel_span_name": {
            "label": "OpenTelemetry span name",
            "description": "The OpenTelemetry span name for an LLM analytics event ingested via OTel.",
            "type": "String",
        },
        "$otel_start_time_unix_nano": {
            "label": "OpenTelemetry start time (ns)",
            "description": "The OpenTelemetry span start time, in Unix nanoseconds.",
            "type": "Numeric",
            "ignored_in_assistant": True,
        },
        "$otel_end_time_unix_nano": {
            "label": "OpenTelemetry end time (ns)",
            "description": "The OpenTelemetry span end time, in Unix nanoseconds.",
            "type": "Numeric",
            "ignored_in_assistant": True,
        },
        # Session replay snapshots
        "$snapshot_source": {
            "label": "Snapshot source",
            "description": "The platform a session recording snapshot was captured on.",
            "examples": ["web", "mobile"],
            "type": "String",
        },
        "$snapshot_bytes": {
            "label": "Snapshot bytes",
            "description": "The size in bytes of the session recording snapshot payload.",
            "type": "Numeric",
            "ignored_in_assistant": True,
        },
        "$snapshot_items": {
            "label": "Snapshot items",
            "description": "The number of items in the session recording snapshot payload.",
            "type": "Numeric",
            "ignored_in_assistant": True,
        },
        "$snapshot_data": {
            "label": "Snapshot data",
            "description": "The raw session recording snapshot payload.",
            "type": "String",
            "ignored_in_assistant": True,
        },
        # Misc ingestion / CDP
        "$revenue": {
            "label": "Revenue",
            "description": "The revenue associated with an event, in your account's base currency.",
            "examples": [9.99],
            "type": "Numeric",
        },
        "$override_feature_flag_payloads": {
            "label": "Override feature flag payloads",
            "description": "Feature flag payloads attached to the event, overriding the evaluated payloads.",
            "type": "String",
            "ignored_in_assistant": True,
        },
        "$warehouse_source_row": {
            "label": "Warehouse source row",
            "description": "The originating data warehouse row for an event sourced from a warehouse table.",
            "type": "String",
            "ignored_in_assistant": True,
        },
        "$ignore_sent_at": {
            "label": "Ignore sent at",
            "description": "When set, ingestion ignores the event's `sent_at` and skips clock-skew correction of the timestamp.",
            "type": "Boolean",
            "ignored_in_assistant": True,
        },
    },
    "numerical_event_properties": {},
    "person_metadata": {
        # Top-level persons-table columns surfaced as filterable "person metadata", distinct from
        # the person properties JSON. Keep in sync with PERSON_METADATA_FIELDS in posthog/hogql/property.py.
        "created_at": {
            "label": "First seen",
            "description": "The time when the person was first seen.",
            "type": "DateTime",
        },
    },
    "person_properties": {
        "email": {
            "label": "Email address",
            "description": "The email address of the user.",
            "examples": ["johnny.appleseed@icloud.com", "sales@posthog.com", "test@example.com"],
            "type": "String",
        },
        "$virt_initial_channel_type": {
            "description": "What type of acquisition channel this user initially came from. Learn more about channels types and how to customise them in [our documentation](https://posthog.com/docs/data/channel-type)",
            "examples": ["Paid Search", "Organic Video", "Direct"],
            "label": "Initial channel type",
            "type": "String",
            "virtual": True,
        },
        "$virt_initial_referring_domain_type": {
            "description": "What type of referring domain this user initially came from.",
            "examples": ["Search", "Video", "Direct"],
            "label": "Initial referring domain type",
            "type": "String",
            "virtual": True,
        },
        "$virt_revenue": {
            "description": "The total revenue for this person. This will always be the current total revenue even when referring to a person via events.",
            "label": "Total revenue",
            "type": "Numeric",
            "virtual": True,
        },
        "$virt_mrr": {
            "description": "The current MRR for this person.",
            "label": "Total MRR",
            "type": "Numeric",
            "virtual": True,
        },
        "$last_seen_survey_date": {
            "label": "Last seen survey date",
            "description": "The date the user last saw a survey.",
            "type": "DateTime",
        },
        "$survey_last_seen_date": {
            "label": "Survey last seen date",
            "description": "The timestamp the user last saw a survey, set during ingestion.",
            "type": "DateTime",
        },
        "$product_tour_last_seen_date": {
            "label": "Product tour last seen date",
            "description": "The date the user last saw a product tour.",
            "type": "DateTime",
        },
        "$product_tours_activated": {
            "label": "Product tours activated",
            "description": "The product tours that have been activated for this user.",
            "type": "String",
        },
        "$fbc": {
            "label": "Facebook click ID (fbc)",
            "description": "The Facebook click ID in the format Meta's Conversions API expects, built when PostHog saw the fbclid so it carries the time of the ad click. Equivalent to the `_fbc` cookie the Meta pixel sets.",
            "examples": ["fb.1.1735689600000.IwAR2xY9zAbCdEf"],
            "type": "String",
        },
        "$fbp": {
            "label": "Facebook browser ID (fbp)",
            "description": "The Facebook browser ID that Meta's Conversions API uses to match a conversion to a browser, read from the `_fbp` cookie the Meta pixel sets.",
            "examples": ["fb.1.1735689600000.1098115397"],
            "type": "String",
        },
    },
    "session_properties": {
        "$session_duration": {
            "label": "Session duration",
            "description": "The duration of the session being tracked. Learn more about how PostHog tracks sessions in [our documentation](https://posthog.com/docs/user-guides/sessions).\n\nNote: If the duration is formatted as a single number (not `HH:MM:SS`), it's in seconds.",
            "examples": [30, 146, 2],
            "type": "Numeric",
        },
        "$start_timestamp": {
            "label": "Start timestamp",
            "description": "The timestamp of the first event from this session.",
            "examples": ["2023-05-20T15:30:00Z"],
            "type": "DateTime",
        },
        "$end_timestamp": {
            "label": "End timestamp",
            "description": "The timestamp of the last event from this session.",
            "examples": ["2023-05-20T16:30:00Z"],
            "type": "DateTime",
        },
        "$entry_current_url": {
            "label": "Entry URL",
            "description": "The first URL visited in this session.",
            "examples": ["https://example.com/interesting-article?parameter=true"],
            "type": "String",
        },
        "$entry_pathname": {
            "label": "Entry pathname",
            "description": "The first pathname visited in this session.",
            "examples": ["/interesting-article?parameter=true"],
            "type": "String",
        },
        "$end_current_url": {
            "label": "End URL",
            "description": "The last URL visited in this session.",
            "examples": ["https://example.com/interesting-article?parameter=true"],
            "type": "String",
        },
        "$end_pathname": {
            "label": "End pathname",
            "description": "The last pathname visited in this session.",
            "examples": ["/interesting-article?parameter=true"],
            "type": "String",
        },
        "$entry_hostname": {
            "label": "Entry hostname",
            "description": "The hostname of the first URL visited in this session.",
            "examples": ["example.com"],
            "type": "String",
        },
        "$end_hostname": {
            "label": "End hostname",
            "description": "The hostname of the last URL visited in this session.",
            "examples": ["example.com"],
            "type": "String",
        },
        "$exit_current_url": {
            "label": "Exit URL",
            "description": "The last URL visited in this session. (deprecated, use $end_current_url).",
            "examples": ["https://example.com/interesting-article?parameter=true"],
            "type": "String",
        },
        "$exit_pathname": {
            "label": "Exit pathname",
            "description": "The last pathname visited in this session. (deprecated, use $end_pathname).",
            "examples": ["/interesting-article?parameter=true"],
            "type": "String",
        },
        "$pageview_count": {
            "label": "Pageview count",
            "description": "The number of page view events in this session.",
            "examples": [123],
            "type": "Numeric",
        },
        "$autocapture_count": {
            "label": "Autocapture count",
            "description": "The number of autocapture events in this session.",
            "examples": [123],
            "type": "Numeric",
        },
        "$screen_count": {
            "label": "Screen count",
            "description": "The number of screen events in this session.",
            "examples": [123],
            "type": "Numeric",
        },
        "$channel_type": {
            "label": "Channel type",
            "description": "What type of acquisition channel this traffic came from.",
            "examples": ["Paid Search", "Organic Video", "Direct"],
            "type": "String",
        },
        "$is_bounce": {
            "label": "Is bounce",
            "description": "Whether the session was a bounce.",
            "examples": [True, False],
            "type": "Boolean",
        },
        "$last_external_click_url": {
            "label": "Last external click URL",
            "description": "The last external URL clicked in this session.",
            "examples": ["https://example.com/interesting-article?parameter=true"],
        },
        "$vitals_lcp": {
            "label": "Web vitals LCP",
            "description": "The time it took for the Largest Contentful Paint on the page. This captures the perceived load time of the page, and measure how long it took for the main content of the page to be visible to users.",
            "examples": ["2.2"],
        },
        "$urls": {
            "label": "URLs",
            "description": "All URLs visited during the session.",
            "type": "String",
        },
        "$num_uniq_urls": {
            "label": "Number of unique URLs",
            "description": "The number of unique URLs visited during the session.",
            "examples": [3],
            "type": "Numeric",
        },
        "$hosts": {
            "label": "Hosts",
            "description": "All hosts visited during the session.",
            "type": "String",
        },
        "$emails": {
            "label": "Emails",
            "description": "Email addresses associated with the session.",
            "type": "String",
        },
        "$has_autocapture": {
            "label": "Has autocapture",
            "description": "Whether the session contains any autocapture events.",
            "type": "Boolean",
        },
        "$has_replay_events": {
            "label": "Has replay events",
            "description": "Whether the session has any session replay data.",
            "type": "Boolean",
        },
    },
    "groups": {
        "$group_key": {
            "label": "Group key",
            "description": "Specified group key",
            "type": "String",
            # Not a row in the group's property JSON — it is the group's key column. Marked
            # virtual so the property definitions API still offers it as a selectable filter.
            "virtual": True,
        },
        "$virt_revenue": {
            "description": "The total revenue for this group. This will always be the current total revenue even when referring to a group via events.",
            "label": "Total revenue",
            "type": "Numeric",
            "virtual": True,
        },
        "$virt_mrr": {
            "description": "The current MRR for this group.",
            "label": "Total MRR",
            "type": "Numeric",
            "virtual": True,
        },
    },
    "replay": {
        "snapshot_source": {
            "label": "Platform",
            "description": "Platform the session was recorded on",
            "examples": ["web", "mobile"],
        },
        "console_log_level": {
            "label": "Log level",
            "description": "Level of console logs captured",
            "examples": ["info", "warn", "error"],
        },
        "console_log_query": {
            "label": "Console log",
            "description": "Text of console logs captured",
        },
        "visited_page": {
            "label": "Visited page",
            "description": "URL a user visited during their session",
        },
        "comment_text": {
            "label": "Comment text",
            "description": "Search for text within comments on the recording",
        },
        "click_count": {
            "label": "Clicks",
            "description": "Number of clicks during the session",
            "type": "Numeric",
        },
        "keypress_count": {
            "label": "Key presses",
            "description": "Number of key presses during the session",
            "type": "Numeric",
        },
        "mouse_activity_count": {
            "label": "Mouse activity",
            "description": "Number of mouse activity events during the session",
            "type": "Numeric",
        },
        "console_error_count": {
            "label": "Errors",
            "description": "Number of console errors during the session",
            "type": "Numeric",
        },
    },
    "log_entries": {
        "level": {
            "label": "Console log level",
            "description": "Level of the ",
            "examples": ["info", "warn", "error"],
        },
        "message": {
            "label": "Console log message",
            "description": "The contents of the log message",
        },
    },
    "error_tracking_issues": {
        "assignee": {"label": "Issue assignee", "description": "The current assignee of an issue."},
        "name": {"label": "Issue name", "description": "The name of an issue."},
        "issue_description": {"label": "Issue description", "description": "The description of an issue."},
        "severity": {"label": "Issue severity", "description": "The severity level assigned to an issue."},
        "first_seen": {
            "label": "Issue first seen",
            "description": "The first time the issue was seen.",
            "type": "DateTime",
        },
    },
    # The prefix on the keys should match DatabaseSchemaManagedViewTableKind
    "revenue_analytics_properties": {
        "source_label": {
            "label": "Source",
            "description": "The source of the revenue event - either an event or a Data Warehouse integration.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_customer.id": {
            "label": "Customer ID",
            "description": "The ID of the customer connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_customer.name": {
            "label": "Customer Name",
            "description": "The name of the customer connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_customer.email": {
            "label": "Customer Email",
            "description": "The email of the customer connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_customer.phone": {
            "label": "Customer Phone",
            "description": "The phone of the customer connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_customer.address": {
            "label": "Customer Address",
            "description": "The address of the customer connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_customer.country": {
            "label": "Customer Country",
            "description": "The country of the customer connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_customer.cohort": {
            "label": "Customer Cohort",
            "description": "The cohort of the customer connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_customer.initial_coupon": {
            "label": "Customer Initial Coupon",
            "description": "The name of the coupon on the initial revenue event for the customer.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_customer.initial_coupon_id": {
            "label": "Customer Initial Coupon ID",
            "description": "The ID of the coupon on the initial revenue event for the customer.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_product.name": {
            "label": "Product Name",
            "description": "The name of the product connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_invoice_item.amount": {
            "label": "Amount",
            "description": "The amount of the revenue event.",
            "type": "Numeric",
            "virtual": True,
        },
        "revenue_analytics_invoice_item.timestamp": {
            "label": "Timestamp",
            "description": "When the revenue event was executed.",
            "type": "DateTime",
            "virtual": True,
        },
        "revenue_analytics_invoice_item.created_at": {
            "label": "Created At",
            "description": "When the revenue event was created.",
            "type": "DateTime",
            "virtual": True,
        },
        "revenue_analytics_invoice_item.coupon": {
            "label": "Coupon",
            "description": "The name of the coupon connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_invoice_item.coupon_id": {
            "label": "Coupon ID",
            "description": "The ID of the coupon connected to the revenue event.",
            "type": "String",
            "virtual": True,
        },
        "revenue_analytics_subscription.started_at": {
            "label": "Subscription Started At",
            "description": "The started at date of the subscription connected to the revenue event.",
            "type": "DateTime",
            "virtual": True,
        },
        "revenue_analytics_subscription.ended_at": {
            "label": "Subscription Ended At",
            "description": "The ended at date of the subscription connected to the revenue event.",
            "type": "DateTime",
            "virtual": True,
        },
    },
}

# copy distinct_id to event properties (needs to be done before copying to person properties, so it exists in person properties as well)
CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"]["distinct_id"] = CORE_FILTER_DEFINITIONS_BY_GROUP["metadata"][
    "distinct_id"
]

# copy meta properties to event_metadata
CORE_FILTER_DEFINITIONS_BY_GROUP["event_metadata"] = {}
for key in ["distinct_id", "timestamp", "event", "person_id", "person_mode"]:
    CORE_FILTER_DEFINITIONS_BY_GROUP["event_metadata"][key] = CORE_FILTER_DEFINITIONS_BY_GROUP["metadata"][key]


def decapitalize_first_word(text: str) -> str:
    """Decapitalize the first word of a string, but leave acronyms and exceptions like `GeoIP` intact."""

    def decapitalize(match):
        """Decapitalize words like `Browser`, but leaves acronyms like `UTM` and exceptions like `GeoIP` intact."""
        word = match.group(0)
        return word[0].lower() + word[1:] if word.islower() or (not word.isupper() and word != "GeoIP") else word

    return re.sub(r"^\b\w+\b", decapitalize, text, count=1)


for key, value in CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"].items():
    # Virtual event properties (e.g. $virt_is_bot) are computed from event-level
    # data and don't exist on the persons table — skip them entirely.
    if value.get("virtual", False):
        continue

    if key in PERSON_PROPERTIES_ADAPTED_FROM_EVENT or key.startswith("$geoip_"):
        CORE_FILTER_DEFINITIONS_BY_GROUP["person_properties"][key] = {
            **value,
            "label": f"Latest {decapitalize_first_word(value['label'])}",
            "description": (
                f"{value['description']} Data from the last time this user was seen."
                if "description" in value
                else "Data from the last time this user was seen."
            ),
        }

        CORE_FILTER_DEFINITIONS_BY_GROUP["person_properties"][f"$initial_{key.lstrip('$')}"] = {
            **value,
            "label": f"Initial {decapitalize_first_word(value['label'])}",
            "description": (
                f"{value['description']} Data from the first time this user was seen."
                if "description" in value
                else "Data from the first time this user was seen."
            ),
        }
    else:
        CORE_FILTER_DEFINITIONS_BY_GROUP["person_properties"][key] = value

    if key in SESSION_INITIAL_PROPERTIES_ADAPTED_FROM_EVENTS:
        CORE_FILTER_DEFINITIONS_BY_GROUP["session_properties"][f"$entry_{key.lstrip('$')}"] = {
            **value,
            "label": f"Entry {decapitalize_first_word(value['label'])}",
            "description": (
                f"{value['description']} Data from the first event in this session."
                if "description" in value
                else "Data from the first event in this session."
            ),
        }

for key in SESSION_PROPERTIES_ALSO_INCLUDED_IN_EVENTS:
    mapped_key = key.lstrip("$") if key != "$current_url" else "url"

    CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"][f"$session_entry_{mapped_key}"] = {
        **CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"][key],
        "label": f"Session entry {CORE_FILTER_DEFINITIONS_BY_GROUP['event_properties'][key]['label']}",
        "description": (
            f"{CORE_FILTER_DEFINITIONS_BY_GROUP['event_properties'][key]['description']} Captured at the start of the session and remains constant for the duration of the session."
        ),
        "ignored_in_assistant": True,
    }


# The @posthog/mcp SDK captures a known property schema on its events. Mirror those properties
# into their own group so MCP-scoped pickers can surface the expected schema as a dedicated
# taxonomic filter category (the way autocapture separates element properties).
# Keep this below every block that mutates "event_properties", or late additions would
# silently miss the mirror.
CORE_FILTER_DEFINITIONS_BY_GROUP["mcp_properties"] = {
    key: value for key, value in CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"].items() if key.startswith("$mcp_")
}


PROPERTY_NAME_ALIASES = {
    key: value["label"]
    for key, value in CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"].items()
    if "label" in value and "deprecated" not in value["label"]
}

_PROP_TYPE_TO_TAXONOMY_GROUP = {
    "event": "event_properties",
    "person": "person_properties",
    "group": "groups",
    "session": "session_properties",
}

PROPERTY_NAME_ALIASES_BY_TYPE: dict[str, dict[str, str]] = {
    prop_type: {
        key: value["label"]
        for key, value in CORE_FILTER_DEFINITIONS_BY_GROUP.get(group_name, {}).items()
        if "label" in value and "deprecated" not in value["label"]
    }
    for prop_type, group_name in _PROP_TYPE_TO_TAXONOMY_GROUP.items()
}

# Event properties that only carry person property updates for ingestion to apply. Querying them
# is deprecated, so every place that offers properties to pick from — the taxonomic filter, the
# property definitions API, HogQL and Hog autocomplete, the AI taxonomy — leaves them out.
QUERY_DEPRECATED_EVENT_PROPERTIES: set[str] = {"$set", "$set_once"}

IGNORED_EVENT_NAMES: list[str] = [
    name for name, defn in CORE_FILTER_DEFINITIONS_BY_GROUP.get("events", {}).items() if is_hidden_from_assistant(defn)
]

# Core PostHog events, derived from the taxonomy. Used to determine which events
# are treated as verified in the Data Management UI and included in typed code generation.
CORE_EVENTS: list[str] = [name for name in CORE_FILTER_DEFINITIONS_BY_GROUP.get("events", {}) if name != "All events"]

WELL_KNOWN_EVENT_NAMES: list[str] = sorted(
    name
    for name, defn in CORE_FILTER_DEFINITIONS_BY_GROUP.get("events", {}).items()
    if name not in IGNORED_EVENT_NAMES and name != "All events"
)


def is_virtual_property(group: str, name: str) -> bool:
    """Whether a property is virtual — computed at query time, never stored as a PropertyDefinition row.

    Single source of truth for both taxonomy listings (read_taxonomy) and HogQL taxonomy validation
    (execute_sql), so the two agree on which `$virt_*` names are known.
    """
    definition = CORE_FILTER_DEFINITIONS_BY_GROUP.get(group, {}).get(name)
    return definition is not None and definition.get("virtual") is True


def virtual_property_names(group: str) -> frozenset[str]:
    """Names of the group's virtual properties. See `is_virtual_property`."""
    return frozenset(
        name for name in CORE_FILTER_DEFINITIONS_BY_GROUP.get(group, {}) if is_virtual_property(group, name)
    )
