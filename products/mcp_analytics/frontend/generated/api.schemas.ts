/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface MCPCustomHarnessApi {
    readonly id: string
    /**
     * Name to show for calls from this harness.
     * @maxLength 100
     * @pattern ^[\w .+&()/-]+$
     */
    name: string
    /**
     * Text to look for in the client name or User-Agent product that the harness reports. Matching ignores case and finds the text anywhere in the name, so `acme-agent` matches `Acme-Agent/1.2`.
     * @maxLength 100
     */
    match_pattern: string
    /** Optional icon shown next to the harness name. A base64 data URI of a PNG, GIF or WebP image with a transparent background, 16 KB or smaller and at most 256 by 256 pixels. The icon shows in one color, like the built-in harness logos. An empty string means no icon. */
    icon?: string
    readonly created_at: string
    readonly updated_at: string
}

export interface PatchedMCPCustomHarnessApi {
    readonly id?: string
    /**
     * Name to show for calls from this harness.
     * @maxLength 100
     * @pattern ^[\w .+&()/-]+$
     */
    name?: string
    /**
     * Text to look for in the client name or User-Agent product that the harness reports. Matching ignores case and finds the text anywhere in the name, so `acme-agent` matches `Acme-Agent/1.2`.
     * @maxLength 100
     */
    match_pattern?: string
    /** Optional icon shown next to the harness name. A base64 data URI of a PNG, GIF or WebP image with a transparent background, 16 KB or smaller and at most 256 by 256 pixels. The icon shows in one color, like the built-in harness logos. An empty string means no icon. */
    icon?: string
    readonly created_at?: string
    readonly updated_at?: string
}

/**
 * * `feedback` - Feedback
 * * `missing_capability` - Missing capability
 */
export type MCPAnalyticsSubmissionKindEnumApi =
    (typeof MCPAnalyticsSubmissionKindEnumApi)[keyof typeof MCPAnalyticsSubmissionKindEnumApi]

export const MCPAnalyticsSubmissionKindEnumApi = {
    Feedback: 'feedback',
    MissingCapability: 'missing_capability',
} as const

export interface MCPAnalyticsSubmissionApi {
    /** Unique identifier for this submission. */
    readonly id: string
    /** Whether this submission is general feedback or a missing capability report.
     *
     * * `feedback` - Feedback
     * * `missing_capability` - Missing capability */
    readonly kind: MCPAnalyticsSubmissionKindEnumApi
    /** The user's goal in plain language. */
    goal: string
    /** The core feedback or missing capability request. */
    summary: string
    /** Feedback category when present. Empty for submissions that do not use categories. */
    readonly category: string
    /**
     * Whether the missing capability blocked progress. Null when not provided.
     * @nullable
     */
    readonly blocked: boolean | null
    /** The tool the user tried before submitting this feedback, if known. */
    readonly attempted_tool: string
    /** MCP client name captured alongside the submission when available. */
    readonly mcp_client_name: string
    /** MCP client version captured alongside the submission when available. */
    readonly mcp_client_version: string
    /** MCP protocol version captured alongside the submission when available. */
    readonly mcp_protocol_version: string
    /** MCP transport captured alongside the submission when available. */
    readonly mcp_transport: string
    /** MCP session identifier captured alongside the submission when available. */
    readonly mcp_session_id: string
    /** MCP trace identifier captured alongside the submission when available. */
    readonly mcp_trace_id: string
    /** When this submission was created. */
    readonly created_at: string
    /** When this submission was last updated. */
    readonly updated_at: string
}

export interface PaginatedMCPAnalyticsSubmissionListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MCPAnalyticsSubmissionApi[]
}

/**
 * * `results` - Results
 * * `usability` - Usability
 * * `bug` - Bug
 * * `docs` - Docs
 * * `other` - Other
 */
export type MCPAnalyticsSubmissionFeedbackCategoryEnumApi =
    (typeof MCPAnalyticsSubmissionFeedbackCategoryEnumApi)[keyof typeof MCPAnalyticsSubmissionFeedbackCategoryEnumApi]

export const MCPAnalyticsSubmissionFeedbackCategoryEnumApi = {
    Results: 'results',
    Usability: 'usability',
    Bug: 'bug',
    Docs: 'docs',
    Other: 'other',
} as const

export interface MCPFeedbackCreateApi {
    /**
     * The tool the user tried before leaving feedback, if known.
     * @maxLength 200
     */
    attempted_tool?: string
    /**
     * MCP client name, for example Claude Desktop or Cursor.
     * @maxLength 200
     */
    mcp_client_name?: string
    /**
     * Version string for the MCP client when available.
     * @maxLength 100
     */
    mcp_client_version?: string
    /**
     * MCP protocol version negotiated for the session when available.
     * @maxLength 50
     */
    mcp_protocol_version?: string
    /**
     * Transport used for the MCP session, for example streamable_http or sse.
     * @maxLength 50
     */
    mcp_transport?: string
    /**
     * Stable MCP session identifier when available.
     * @maxLength 200
     */
    mcp_session_id?: string
    /**
     * Trace identifier for the surrounding MCP workflow when available.
     * @maxLength 200
     */
    mcp_trace_id?: string
    /**
     * The user's intended outcome when using MCP.
     * @maxLength 500
     */
    goal: string
    /**
     * Concrete feedback about the MCP experience, tool result, or workflow friction.
     * @maxLength 5000
     */
    feedback: string
    /** High-level category for the feedback.
     *
     * * `results` - Results
     * * `usability` - Usability
     * * `bug` - Bug
     * * `docs` - Docs
     * * `other` - Other */
    category?: MCPAnalyticsSubmissionFeedbackCategoryEnumApi
}

/**
 * * `idle` - Idle
 * * `computing` - Computing
 * * `error` - Error
 */
export type MCPIntentClusterSnapshotStatusEnumApi =
    (typeof MCPIntentClusterSnapshotStatusEnumApi)[keyof typeof MCPIntentClusterSnapshotStatusEnumApi]

export const MCPIntentClusterSnapshotStatusEnumApi = {
    Idle: 'idle',
    Computing: 'computing',
    Error: 'error',
} as const

export interface MCPIntentClusterToolEntryApi {
    /** MCP tool name that received calls for this cluster. */
    readonly tool: string
    /** Number of tool calls routed to this tool across the cluster. */
    readonly count: number
    /** Percentage of the cluster's calls that went to this tool, 0–100. */
    readonly pct: number
    /** Number of error responses observed for this tool within the cluster. */
    readonly errors: number
    /** Error rate for this tool within the cluster, 0–100. */
    readonly error_rate_pct: number
}

/**
 * * `completed` - Completed
 * * `error` - Error
 */
export type MCPIntentClusterJourneyPathOutcomeEnumApi =
    (typeof MCPIntentClusterJourneyPathOutcomeEnumApi)[keyof typeof MCPIntentClusterJourneyPathOutcomeEnumApi]

export const MCPIntentClusterJourneyPathOutcomeEnumApi = {
    Completed: 'completed',
    Error: 'error',
} as const

export interface MCPIntentClusterJourneyPathApi {
    /** Ordered tool names called during the path. Length is fixed; null entries indicate the session ended before this step. */
    readonly steps: readonly (string | null)[]
    /** Terminal outcome of the sessions following this path.
     *
     * * `completed` - Completed
     * * `error` - Error */
    readonly outcome: MCPIntentClusterJourneyPathOutcomeEnumApi
    /** Number of sessions in this cluster that followed this exact path. */
    readonly count: number
}

export interface MCPIntentClusterJourneyApi {
    /** Top paths by session count, capped at MAX_JOURNEY_PATHS_PER_CLUSTER. */
    readonly paths: readonly MCPIntentClusterJourneyPathApi[]
    /** Total session count represented across all paths in this cluster. */
    readonly total_sessions: number
    /** Highest-volume non-completed path. Null when every path completed successfully. */
    readonly leak: MCPIntentClusterJourneyPathApi | null
}

export interface MCPClusterSwitchApi {
    /** Tool whose errored call the agent abandoned. */
    readonly from_tool: string
    /** Different tool the agent tried immediately after. */
    readonly to_tool: string
    /** How many times this exact error-then-switch happened within the cluster. */
    readonly count: number
}

export interface MCPClusterSelfRetryApi {
    /** Tool the agent retried immediately after its own error. */
    readonly tool: string
    /** Number of immediate same-tool retries after an error. */
    readonly count: number
}

export interface MCPIntentClusterApi {
    /** Stable cluster identifier within this snapshot. */
    readonly id: number
    /** Representative intent text for the cluster (the medoid intent closest to the cluster centroid). */
    readonly label: string
    /** Number of distinct intent texts that belong to this cluster. */
    readonly intent_count: number
    /** Number of MCP sessions whose summarised intent belongs to this cluster. */
    readonly session_count: number
    /** Total number of $mcp_tool_call events represented by this cluster. */
    readonly call_count: number
    /** Total number of error responses observed across the cluster. */
    readonly error_count: number
    /** Aggregate error rate across all tool calls in the cluster, 0–100. */
    readonly error_rate_pct: number
    /** Normalised Shannon entropy of the tool distribution. 0 means perfectly consistent routing (one tool dominates); 1 means uniformly spread across all tools called for this intent cluster. */
    readonly routing_entropy: number
    /** Per-tool breakdown of calls and errors within the cluster. */
    readonly tool_distribution: readonly MCPIntentClusterToolEntryApi[]
    /** Up to three representative intent strings from the cluster, ordered by frequency desc. */
    readonly sample_intents: readonly string[]
    /** Top Sankey-shaped paths the agents took within this cluster. Each path is up to four ordered tool calls plus a completed/error outcome. Null when journey data is unavailable. */
    readonly journey: MCPIntentClusterJourneyApi | null
    /** Errored call immediately followed by a different tool for the same intent: the strongest evidence agents mix the tools up. Top 10 by count. */
    readonly switches: readonly MCPClusterSwitchApi[]
    /** Errored call immediately retried with the same tool. Top 5 by count. */
    readonly self_retries: readonly MCPClusterSelfRetryApi[]
}

export interface MCPIntentClusterLongTailApi {
    /** Number of intents whose clusters fell below the minimum cluster size. */
    readonly intent_count: number
    /** Sessions represented by the long-tail intents. */
    readonly session_count: number
    /** Tool calls across all long-tail intents. */
    readonly call_count: number
    /** Error responses across all long-tail intents. */
    readonly error_count: number
    /** Error rate across long-tail tool calls, from 0 to 100. */
    readonly error_rate_pct: number
    /** Up to ten long-tail intent strings, by call volume desc. Empty when intent text is redacted. */
    readonly sample_intents: readonly string[]
}

export interface MCPRecurringIntentApi {
    /** The most common wording of this automation step. Empty when intent text is redacted. */
    readonly intent_text: string
    /** Sessions in the window that opened with this intent. */
    readonly session_count: number
    /** Tool calls across those sessions. */
    readonly call_count: number
    /** Error responses across those sessions. */
    readonly error_count: number
    /** Error rate across those sessions' tool calls, from 0 to 100. */
    readonly error_rate_pct: number
    /** How many different wordings of this automation step were merged into the entry. 1 when none were. */
    readonly variant_count: number
    /** Up to five merged wordings, most common first. Empty when nothing was merged or intent text is redacted. */
    readonly sample_variants: readonly string[]
}

export interface MCPToolPivotCompetitorApi {
    /** The other tool with the largest share of this cluster's calls. */
    readonly tool: string
    /** That competitor's share of the cluster's calls, 0-100. */
    readonly pct: number
}

export interface MCPToolPivotClusterEntryApi {
    /** Cluster this entry refers to, within the snapshot. The cluster's own label, totals, and entropy live on that cluster — join on this id rather than expecting them here. */
    readonly cluster_id: number
    /** Calls routed to this tool for this intent cluster. */
    readonly calls: number
    /** Share of the cluster's calls this tool captured, 0-100. Low capture on a well-fitting description suggests agents are not finding the tool for this intent. */
    readonly capture_pct: number
    /** This tool's position in the cluster's tool distribution; 1 is the cluster's top tool. */
    readonly rank: number
    /**
     * Cosine similarity between the tool's description embedding and the cluster centroid, -1 to 1. Null when no description has been captured for the tool.
     * @nullable
     */
    readonly description_fit: number | null
    /** The strongest other tool in this cluster. Null when this tool is the only one. */
    readonly top_competitor: MCPToolPivotCompetitorApi | null
}

export interface MCPToolPivotApi {
    /** Effective MCP tool name. */
    readonly tool: string
    /** Intent-attributed calls to this tool across the sampled corpus, counting every cluster the run produced — including clusters the snapshot's cluster cap left out. */
    readonly call_count: number
    /** Errored attributed calls across the corpus. */
    readonly error_count: number
    /** Sampled sessions with at least one intent-attributed call to this tool. Same population as call_count. */
    readonly session_count: number
    /**
     * Call-weighted mean routing entropy of the clusters this tool serves, 0-1. High means the tool's intents are regularly split with other tools. Null when the tool has no attributed calls.
     * @nullable
     */
    readonly contested_score: number | null
    /** Sampled sessions whose tools-list catalog included this tool. Only sessions with an observed $mcp_tools_list event count. */
    readonly advertised_sessions: number
    /** Of the advertised sessions, how many actually called the tool. */
    readonly called_when_advertised: number
    /**
     * called_when_advertised / advertised_sessions as a percentage. Null when the tool was advertised in fewer than 5 sampled sessions, which is not enough signal to compute a rate.
     * @nullable
     */
    readonly discovery_rate_pct: number | null
    /**
     * Latest description observed for the tool (clipped to 512 characters). Null when calls never carried one.
     * @nullable
     */
    readonly description: string | null
    /** How many intent clusters this tool serves in total, before the per-tool entry cap. Compare against len(clusters) to tell whether the entry list below is complete. */
    readonly n_clusters_served: number
    /** Intent clusters this tool serves, by call volume desc, capped at 20 and limited to clusters the snapshot carries. Use n_clusters_served for the true count. */
    readonly clusters: readonly MCPToolPivotClusterEntryApi[]
}

export interface MCPToolOverlapApi {
    /** First tool of the pair (lexicographic order). */
    readonly tool_a: string
    /** Second tool of the pair. */
    readonly tool_b: string
    /** Sum over shared clusters of the smaller tool's calls: the volume both tools plausibly compete for. */
    readonly contested_calls: number
    /** Sampled sessions that called both tools. High relative to sessions_with_either suggests the pair is a workflow, not confusion. */
    readonly sessions_with_both: number
    /** Sampled sessions that called at least one of the pair. */
    readonly sessions_with_either: number
    /** The cluster contributing the most contested calls for this pair. */
    readonly top_cluster_id: number
}

export interface MCPIntentClusterSnapshotMetaApi {
    /** Cosine distance threshold used by the clustering algorithm. */
    readonly distance_threshold: number
    /** Embedding model used to vectorise intents. */
    readonly embedding_model: string
    /** Number of distinct intents that fed into the clustering run. */
    readonly n_intents: number
    /** Number of clusters produced by the run. */
    readonly n_clusters: number
    /**
     * Corpus granularity. 'per_call' when each call was attributed to its own intent; null on snapshots computed before the per-call pipeline.
     * @nullable
     */
    readonly corpus: string | null
    /**
     * Sessions sampled into the corpus. Null on pre-v2 snapshots.
     * @nullable
     */
    readonly sampled_sessions: number | null
    /**
     * Total sessions with tool calls in the lookback window (unsampled).
     * @nullable
     */
    readonly window_sessions: number | null
    /**
     * sampled_sessions / window_sessions as a percentage: how much of the window the corpus represents.
     * @nullable
     */
    readonly session_coverage_pct: number | null
    /**
     * Share of the window's calls that carried an $mcp_intent. Low coverage makes capture rates less reliable.
     * @nullable
     */
    readonly intent_coverage_pct: number | null
    /**
     * Share of attributed calls whose intent was carried forward from an earlier call in the session rather than stated on the call itself.
     * @nullable
     */
    readonly imputed_call_pct: number | null
    /**
     * Share of sampled calls with no attributable intent (before the session's first stated intent). These calls are excluded from clusters.
     * @nullable
     */
    readonly unattributed_call_pct: number | null
    /**
     * Share of attributed calls whose intent made the top-N cut that feeds clustering.
     * @nullable
     */
    readonly corpus_call_coverage_pct: number | null
    /**
     * Share of sampled sessions with an observed $mcp_tools_list catalog. Discovery rates only draw on those sessions.
     * @nullable
     */
    readonly advertisement_coverage_pct: number | null
    /**
     * Tools included in the tool pivot.
     * @nullable
     */
    readonly n_tools: number | null
    /**
     * Tools dropped from the pivot by the volume cap. Zero means the pivot is complete.
     * @nullable
     */
    readonly dropped_tools: number | null
    /**
     * Overlap pairs dropped by the pair cap.
     * @nullable
     */
    readonly dropped_overlap_pairs: number | null
    /**
     * Share of pivot tools with a captured description. Description fit is only available for those.
     * @nullable
     */
    readonly description_coverage_pct: number | null
}

export interface MCPIntentClusterSnapshotApi {
    /** Whether a snapshot is current (idle), being recomputed (computing), or failed (error).
     *
     * * `idle` - Idle
     * * `computing` - Computing
     * * `error` - Error */
    readonly status: MCPIntentClusterSnapshotStatusEnumApi
    /** Error message from the most recent failed run, otherwise empty. */
    readonly error_message: string
    /**
     * When the latest snapshot finished computing.
     * @nullable
     */
    readonly last_computed_at: string | null
    /** Email of the user who triggered the latest recompute, empty for system-triggered runs. */
    readonly last_computed_by_email: string
    /** Clusters that met the minimum member count, by call volume desc. */
    readonly clusters: readonly MCPIntentClusterApi[]
    /** Aggregate of intents whose clusters fell below the minimum member count. Null when every cluster met it, on older snapshots, and on tool-scoped responses. */
    readonly long_tail: MCPIntentClusterLongTailApi | null
    /** Intent texts that open three or more sessions verbatim, which is automated traffic such as scheduled agents and cron runs. Kept out of the clusters and ranked by session count desc. Empty on older snapshots and on tool-scoped responses. */
    readonly recurring: readonly MCPRecurringIntentApi[]
    /** True when property access control hides $mcp_intent from the requesting user. Every intent string in the response is then empty. */
    readonly intent_text_redacted: boolean
    /** Tool-centric pivot of the clusters: per tool, the intents it serves, capture per cluster, contested score, discovery rate, and description fit. Empty on snapshots computed before the per-call pipeline; recompute to populate. */
    readonly tools: readonly MCPToolPivotApi[]
    /** Tool pairs competing for the same intent clusters, by contested call volume desc, capped at 50. */
    readonly tool_overlaps: readonly MCPToolOverlapApi[]
    /** Settings and coverage of the snapshot's corpus. Null when no snapshot has been computed yet. */
    readonly computed_with: MCPIntentClusterSnapshotMetaApi | null
}

export interface MCPMissingCapabilityCreateApi {
    /**
     * The tool the user tried before leaving feedback, if known.
     * @maxLength 200
     */
    attempted_tool?: string
    /**
     * MCP client name, for example Claude Desktop or Cursor.
     * @maxLength 200
     */
    mcp_client_name?: string
    /**
     * Version string for the MCP client when available.
     * @maxLength 100
     */
    mcp_client_version?: string
    /**
     * MCP protocol version negotiated for the session when available.
     * @maxLength 50
     */
    mcp_protocol_version?: string
    /**
     * Transport used for the MCP session, for example streamable_http or sse.
     * @maxLength 50
     */
    mcp_transport?: string
    /**
     * Stable MCP session identifier when available.
     * @maxLength 200
     */
    mcp_session_id?: string
    /**
     * Trace identifier for the surrounding MCP workflow when available.
     * @maxLength 200
     */
    mcp_trace_id?: string
    /**
     * The user's intended outcome when using MCP.
     * @maxLength 500
     */
    goal: string
    /**
     * Capability, tool, or workflow support that is currently missing.
     * @maxLength 5000
     */
    missing_capability: string
    /** Whether the missing capability blocked the user's progress. */
    blocked?: boolean
}

export interface MCPSessionApi {
    /** $mcp_session_id grouping all $mcp_tool_call events in the session. */
    readonly session_id: string
    /** Total number of $mcp_tool_call events in the session. */
    readonly tool_calls: number
    /** Number of the session's $mcp_tool_call events with $mcp_is_error true, counted over the same properties / filter_test_accounts matches as tool_calls. */
    readonly error_calls: number
    /** Timestamp of the first $mcp_tool_call event in the session. */
    readonly session_start: string
    /** Timestamp of the most recent $mcp_tool_call event in the session. */
    readonly session_end: string
    /** Number of distinct PostHog distinct_ids that produced events in the session. */
    readonly distinct_id_count: number
    /** Distinct $mcp_tool_name values seen in the session. */
    readonly tools_used: readonly string[]
    /** Most recent $mcp_client_name observed in the session. */
    readonly mcp_client_name: string
    /** Most recent distinct_id observed for the session. Stable identifier the SDK tagged the events with. */
    readonly distinct_id: string
    /** email property of the Person resolved from distinct_id; empty when no Person is mapped. */
    readonly person_email: string
    /** name property of the Person resolved from distinct_id; empty when no Person is mapped. */
    readonly person_name: string
    /** LLM-generated summary (at most two sentences) of the agent's overall goal for the session. Empty until generated on demand via the generate_intent endpoint. */
    readonly intent: string
}

export interface PaginatedMCPSessionListApi {
    /**
     * URL of the next page, or null on the last page.
     * @nullable
     */
    next: string | null
    /**
     * URL of the previous page, or null on the first page.
     * @nullable
     */
    previous: string | null
    results: MCPSessionApi[]
    /** Whether more results exist beyond this page; the client fetches the next page with a larger offset. */
    has_next: boolean
}

export interface MCPSessionIntentApi {
    /** $mcp_session_id the intent summary was generated for. */
    readonly session_id: string
    /** LLM-generated summary (at most two sentences) of the agent's overall goal for the session. */
    readonly intent: string
}

export interface MCPToolCallApi {
    /** ClickHouse uuid of the $mcp_tool_call event. */
    readonly event_id: string
    /** When the tool call was captured. */
    readonly timestamp: string
    /** Tool that was invoked ($mcp_tool_name). */
    readonly tool_name: string
    /** Agent intent for this tool call ($mcp_intent). Empty when the SDK did not capture context. */
    readonly intent: string
    /** Whether the tool call resulted in an error. */
    readonly is_error: boolean
    /** Error message when is_error is true, otherwise empty. */
    readonly error_message: string
    /**
     * Duration of the tool call in milliseconds when captured.
     * @nullable
     */
    readonly duration_ms: number | null
    /** Arguments the client passed ($mcp_parameters) as JSON text, exactly as the SDK captured them after its redaction. Empty when not captured. */
    readonly parameters: string
    /** Result the MCP server returned ($mcp_response) as JSON text, exactly as the SDK captured it after its redaction and truncation. Empty when not captured. */
    readonly response: string
    /** Error category ($mcp_error_type) when the SDK classified the failure, otherwise empty. */
    readonly error_type: string
    /** HTTP status ($mcp_error_status) when the failure carried one, otherwise empty. */
    readonly error_status: string
    /** Command an exec-style server ran ($mcp_exec_verb), such as call, info, search or unrecognized. Empty for direct tool calls. */
    readonly exec_verb: string
    /** Tool the exec command named ($mcp_exec_target_tool). Empty when the command named none. */
    readonly exec_target_tool: string
    /** Argument names the client sent ($mcp_input_keys), without values. Empty when not captured. */
    readonly input_keys: readonly string[]
    /** Specific failure code ($mcp_error_code) when the server set one, otherwise empty. */
    readonly error_code: string
    /** Argument the failure points at ($mcp_error_field), otherwise empty. */
    readonly error_field: string
    /** Model that made the call ($mcp_llm_model), otherwise empty. */
    readonly llm_model: string
}

export interface PaginatedMCPToolCallListApi {
    /**
     * URL of the next page, or null on the last page.
     * @nullable
     */
    next: string | null
    /**
     * URL of the previous page, or null on the first page.
     * @nullable
     */
    previous: string | null
    results: MCPToolCallApi[]
    /** Whether more results exist beyond this page; the client fetches the next page with a larger offset. */
    has_next: boolean
}

export interface MCPActivityStatsApi {
    /** $mcp_tool_call events captured in the last 30 days. */
    readonly total_calls: number
    /** Distinct tools ($mcp_tool_name) called in the window. */
    readonly distinct_tools: number
    /** Distinct $session_ids seen on tool calls in the window. */
    readonly distinct_sessions: number
    /** Distinct agent clients ($mcp_client_name) seen in the window. */
    readonly distinct_clients: number
    /** Tool calls that carried an $mcp_intent, for intent-coverage checks. */
    readonly calls_with_intent: number
    /** Tool calls flagged as errors ($mcp_is_error) in the window. */
    readonly error_calls: number
    /** Missing-capability reports captured in the window: $mcp_missing_capability events and $mcp_feedback events of type missing_capability. */
    readonly missing_capability_reports: number
}

export interface MCPActivityToolRowApi {
    /** MCP tool name ($mcp_tool_name). */
    readonly tool: string
    /** Tool calls in the window. */
    readonly calls: number
    /** Of those calls, how many errored. */
    readonly errors: number
}

export interface MCPActivityClientRowApi {
    /** Agent client name ($mcp_client_name). Empty when the SDK did not capture it. */
    readonly client: string
    /** Tool calls from this client in the window. */
    readonly calls: number
}

export interface MCPActivityRecentCallApi {
    /** When the tool call was captured. */
    readonly timestamp: string
    /** Tool that was invoked ($mcp_tool_name). */
    readonly tool: string
    /**
     * Agent intent for this tool call ($mcp_intent). Null when the SDK did not capture context.
     * @nullable
     */
    readonly intent: string | null
    /** Whether the tool call resulted in an error. */
    readonly is_error: boolean
    /**
     * Human-readable error extracted from the tool's response when is_error is true, otherwise null.
     * @nullable
     */
    readonly error_message: string | null
    /**
     * Duration of the tool call in milliseconds when captured.
     * @nullable
     */
    readonly duration_ms: number | null
    /**
     * Agent client name ($mcp_client_name) when captured.
     * @nullable
     */
    readonly client_name: string | null
}

export interface MCPActivityOverviewApi {
    /** Aggregate counters over the last 30 days. */
    readonly stats: MCPActivityStatsApi
    /** Most-called tools in the window, top 5 by call count. */
    readonly top_tools: readonly MCPActivityToolRowApi[]
    /** Agent clients in the window, top 6 by call count. */
    readonly clients: readonly MCPActivityClientRowApi[]
    /** The 20 most recent tool calls, newest first. */
    readonly recent_calls: readonly MCPActivityRecentCallApi[]
}

export interface MCPIntentThemeApi {
    /** Short sentence-case name for this group of intents. */
    readonly name: string
    /** One concrete sentence describing what agents in this theme are doing. */
    readonly description: string
    /** How many of the analysed intents the LLM assigned to this theme, counted from the corpus rather than reported by the LLM. Each intent belongs to at most one theme, so these never sum to more than the digest's intent_count. */
    readonly intent_count: number
    /** One of this theme's intents, verbatim from the corpus. */
    readonly example_intent: string
    /** The MCP tool names recorded alongside this theme's intents, sorted, taken from the corpus. */
    readonly tools: readonly string[]
}

export interface MCPIntentDigestApi {
    /**
     * LLM-generated one-sentence summary of what agents are trying to do with this MCP server, derived from the most recent recorded $mcp_intents across all sessions. Null when the project has no recorded intents yet.
     * @nullable
     */
    readonly digest: string | null
    /** How many recorded intents (the most recent, capped at 100) the digest was derived from. */
    readonly intent_count: number
    /** Up to 5 semantic groupings of the analysed intents, largest first. May be empty when the digest is null, or when none of the LLM's groupings resolved to recorded intents. */
    readonly themes: readonly MCPIntentThemeApi[]
}

export interface MCPWrappedIntroCardApi {
    /** First month with 100+ tool calls, as YYYY-MM. MCP analytics started tracking then. */
    readonly tracked_since: string
    /** MCP servers that each sent at least 1% of the project's tool calls. */
    readonly server_count: number
}

export interface MCPWrappedMonthApi {
    /** Month as YYYY-MM. */
    readonly month: string
    /** Tool calls in the month. */
    readonly calls: number
}

export interface MCPWrappedToolCallsCardApi {
    /** Tool calls in the period. */
    readonly total_calls: number
    /** Calls per month from the tracked-since month on, oldest first. */
    readonly months: readonly MCPWrappedMonthApi[]
    /**
     * The last month's calls over the first full month's, set only when it is 1.5 or more.
     * @nullable
     */
    readonly growth_multiple: number | null
}

export interface MCPWrappedToolCountApi {
    /** Tool name. */
    readonly tool: string
    /** Tool calls in the period. */
    readonly calls: number
}

export interface MCPWrappedTopToolsCardApi {
    /** Up to five tools, busiest first. */
    readonly tools: readonly MCPWrappedToolCountApi[]
}

export interface MCPWrappedShareApi {
    /** Name of the app, AI lab or model family, or "Other". */
    readonly name: string
    /** Share of the calls the bar covers, from 0 to 1. */
    readonly share: number
}

export interface MCPWrappedSharesCardApi {
    /** Largest first, with the remainder as a final Other entry. */
    readonly shares: readonly MCPWrappedShareApi[]
}

export interface MCPWrappedRushHourCardApi {
    /** Busiest ISO weekday, 1 is Monday. */
    readonly weekday: number
    /** Busiest hour, 0 to 23, in timezone. */
    readonly hour: number
    /** The project's timezone, which weekday and hour use. */
    readonly timezone: string
    /** Intensity from 0 to 100 for each of the 168 weekday-hour slots, index (weekday - 1) * 24 + hour. */
    readonly heat: readonly number[]
    /** Under 15% of calls fell on weekends. */
    readonly quiet_weekends: boolean
    /** Over half of the calls fell between 10 pm and 6 am. */
    readonly night_shift: boolean
}

export interface MCPWrappedToolErrorRateApi {
    /** Tool name. */
    readonly tool: string
    /** Share of the tool's calls that errored, 0 to 1. */
    readonly error_rate: number
    /** The tool's calls this year. */
    readonly calls: number
}

export interface MCPWrappedReliabilityCardApi {
    /** Share of calls without an error, 0 to 1. */
    readonly success_rate: number
    /** The tool with the lowest error rate among tools with 100+ calls, more calls winning a tie, when 3 or more qualify. */
    readonly most_reliable_tool: MCPWrappedToolErrorRateApi | null
    /** The tool with the highest error rate among tools with 100+ calls, when 3 or more qualify and its rate is above the most reliable tool's. */
    readonly struggling_tool: MCPWrappedToolErrorRateApi | null
}

export interface MCPWrappedToolLatencyApi {
    /** Tool name. */
    readonly tool: string
    /** 95th percentile response time in ms. */
    readonly p95_duration_ms: number
}

export interface MCPWrappedSpeedCardApi {
    /** 95th percentile response time across all calls, in ms. */
    readonly p95_duration_ms: number
    /** The quickest of the five busiest tools. */
    readonly quickest_busy_tool: MCPWrappedToolLatencyApi | null
    /** The slowest tool with 100+ calls. */
    readonly slowest_tool: MCPWrappedToolLatencyApi | null
}

/**
 * * `one_hit_wonder` - The One-Hit Wonder
 * * `swiss_army_knife` - The Swiss Army Knife
 * * `night_owl` - The Night Owl
 * * `weekend_warrior` - The Weekend Warrior
 * * `speed_demon` - The Speed Demon
 * * `rocket` - The Rocket
 * * `superhero` - The Superhero
 * * `all_rounder` - The All-Rounder
 */
export type ArchetypeEnumApi = (typeof ArchetypeEnumApi)[keyof typeof ArchetypeEnumApi]

export const ArchetypeEnumApi = {
    OneHitWonder: 'one_hit_wonder',
    SwissArmyKnife: 'swiss_army_knife',
    NightOwl: 'night_owl',
    WeekendWarrior: 'weekend_warrior',
    SpeedDemon: 'speed_demon',
    Rocket: 'rocket',
    Superhero: 'superhero',
    AllRounder: 'all_rounder',
} as const

export interface MCPWrappedArchetypeCardApi {
    /** The server's personality, from the first rule it meets.
     *
     * * `one_hit_wonder` - The One-Hit Wonder
     * * `swiss_army_knife` - The Swiss Army Knife
     * * `night_owl` - The Night Owl
     * * `weekend_warrior` - The Weekend Warrior
     * * `speed_demon` - The Speed Demon
     * * `rocket` - The Rocket
     * * `superhero` - The Superhero
     * * `all_rounder` - The All-Rounder */
    readonly archetype: ArchetypeEnumApi
    /**
     * The number that earned the archetype: a share, a tool count, a p95 in ms or a growth multiple.
     * @nullable
     */
    readonly evidence: number | null
}

export interface MCPWrappedCardsApi {
    /** Opening card. */
    readonly intro: MCPWrappedIntroCardApi
    /** Total and monthly tool calls. */
    readonly tool_calls: MCPWrappedToolCallsCardApi
    /** The busiest tools. */
    readonly top_tools: MCPWrappedTopToolsCardApi
    /** Share of calls by app. Null when too many calls have no client. */
    readonly apps: MCPWrappedSharesCardApi | null
    /** Share of calls by AI lab, as agents report it. Null when too few calls carry a model. */
    readonly labs: MCPWrappedSharesCardApi | null
    /** Share of calls by model family, as agents report it. Null when too few calls carry a model. */
    readonly models: MCPWrappedSharesCardApi | null
    /** Busiest weekday and hour. Null under 1,000 calls. */
    readonly rush_hour: MCPWrappedRushHourCardApi | null
    /** Calls without an error. */
    readonly reliability: MCPWrappedReliabilityCardApi
    /** Response times. Null when most calls have no duration. */
    readonly speed: MCPWrappedSpeedCardApi | null
    /** The server's personality. */
    readonly archetype: MCPWrappedArchetypeCardApi
}

export interface MCPWrappedApi {
    /** Year the wrap covers, Jan 1 to Dec 1. */
    readonly year: number
    /** When the wrap was computed. */
    readonly generated_at: string
    /** When the wrap stops showing: January 15 of the next year, in UTC. */
    readonly expires_at: string
    /** When the pop-up stops opening on its own: January 1 of the next year, in UTC. The header button still opens the wrap until `expires_at`. */
    readonly pop_up_until: string
    /** Values for each story card. */
    readonly cards: MCPWrappedCardsApi
}

export interface MCPWrappedResponseApi {
    /** The project's wrap, or null when none is ready and fresh. */
    readonly wrapped: MCPWrappedApi | null
}

export type McpAnalyticsFeedbackListParams = {
    /**
     * Number of results to return per page.
     * @maximum 500
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type McpAnalyticsIntentClustersRetrieveParams = {
    /**
     * Narrow the response to one tool: its pivot entry, the clusters it serves or switches with, and the overlap pairs it belongs to. Coverage meta stays whole-snapshot. Use this for single-tool views so they don't download every cluster and pivot to render one row. An unknown tool returns empty sections, not a 404.
     */
    tool?: string
}

export type McpAnalyticsMissingCapabilitiesListParams = {
    /**
     * Number of results to return per page.
     * @maximum 500
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type McpAnalyticsSessionsListParams = {
    /**
     * Start of the window to aggregate sessions over. PostHog date string — relative (e.g. '-7d', '-24h') or an absolute ISO timestamp. Defaults to '-7d'.
     */
    date_from?: string
    /**
     * End of the window. PostHog date string or absolute ISO timestamp. Defaults to now.
     */
    date_to?: string
    /**
     * Only sessions where the agent sent feedback or reported a missing capability.
     */
    feedback_only?: boolean
    /**
     * Whether to also apply the project's internal and test user filters (its test_account_filters setting) on top of `properties`.
     */
    filter_test_accounts?: boolean
    /**
     * Filter by session outcome. true keeps sessions with at least one errored tool call ($mcp_is_error), false keeps sessions with none. Omit to list both.
     * @nullable
     */
    has_errors?: boolean | null
    /**
     * Maximum number of sessions to return per page. Defaults to 100; values above 500 are rejected.
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Number of sessions to skip before returning results. Combine with limit to page through sessions; the response's has_next flag indicates whether more remain.
     * @minimum 0
     */
    offset?: number
    /**
     * Sort column. Allowed: session_id, session_start, session_end, duration_seconds, tool_call_count, mcp_client_name, distinct_id. Prefix with '-' for descending. Defaults to '-session_start' (newest sessions first).
     */
    order_by?: string
    /**
     * Property filters that narrow the underlying $mcp_tool_call events, JSON-encoded. A list of event, person, or session property filters, each with key, value, operator, and type. Example: [{"key": "$mcp_tool_name", "value": ["query_run"], "operator": "exact", "type": "event"}]
     */
    properties?: string
    /**
     * Case-insensitive substring filter matched against session_id, distinct_id, mcp_client_name, and tools_used.
     */
    search?: string
}

export type McpAnalyticsSessionsGenerateIntentParams = {
    /**
     * Absolute ISO timestamp lower bound for the intent scan — pass the session's start so older sessions resolve. Defaults to a 7-day lookback when omitted.
     */
    date_from?: string
}

export type McpAnalyticsSessionsToolCallsParams = {
    /**
     * Absolute ISO timestamp lower bound for the event scan — pass the session's start so older sessions resolve. Defaults to a 7-day lookback when omitted or unparseable.
     */
    date_from?: string
    /**
     * Absolute ISO timestamp upper bound for the event scan. Pass the session's end so the scan stops there instead of reading up to now. Unbounded when omitted or unparseable.
     */
    date_to?: string
    /**
     * Whether to also apply the project's internal and test user filters (its test_account_filters setting) on top of `properties`.
     */
    filter_test_accounts?: boolean
    /**
     * Maximum tool calls to return per page (1–500). Defaults to 500 — the whole page — so a session's calls come back in one request; pass a smaller value for a lighter response. Values above the cap are rejected.
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Number of tool calls to skip before returning results. Combine with limit to page through a session's calls; the response's has_next flag indicates whether more remain.
     * @minimum 0
     */
    offset?: number
    /**
     * Property filters that narrow the underlying $mcp_tool_call events, JSON-encoded. A list of event, person, or session property filters, each with key, value, operator, and type. Example: [{"key": "$mcp_tool_name", "value": ["query_run"], "operator": "exact", "type": "event"}]
     */
    properties?: string
}

export type McpAnalyticsSessionsActivityOverviewParams = {
    /**
     * Whether to also apply the project's internal and test user filters (its test_account_filters setting) on top of `properties`.
     */
    filter_test_accounts?: boolean
    /**
     * Property filters that narrow the underlying $mcp_tool_call events, JSON-encoded. A list of event, person, or session property filters, each with key, value, operator, and type. Example: [{"key": "$mcp_tool_name", "value": ["query_run"], "operator": "exact", "type": "event"}]
     */
    properties?: string
    /**
     * Compute the overview again instead of serving the cached result, at most once every 5 seconds. The fresh result replaces the cached one.
     */
    refresh?: boolean
}
