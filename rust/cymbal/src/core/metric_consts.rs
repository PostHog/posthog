pub const ERRORS: &str = "cymbal_errors";
pub const SOURCEMAP_HEADER_FOUND: &str = "cymbal_sourcemap_header_found";
pub const SOURCEMAP_BODY_REF_FOUND: &str = "cymbal_sourcemap_body_ref_found";
pub const SOURCEMAP_NOT_FOUND: &str = "cymbal_sourcemap_not_found";
pub const SOURCEMAP_BODY_FETCHES: &str = "cymbal_sourcemap_body_fetches";
pub const STORE_CACHE_HITS: &str = "cymbal_store_cache_hits";
pub const STORE_CACHE_MISSES: &str = "cymbal_store_cache_misses";
pub const STORE_CACHED_BYTES: &str = "cymbal_store_cached_bytes";
pub const STORE_CACHE_EVICTIONS: &str = "cymbal_store_cache_evictions";
pub const STORE_CACHE_EVICTION_RUNS: &str = "cymbal_store_cache_eviction_runs";
pub const PER_FRAME_TIME: &str = "cymbal_per_frame_time";
pub const SYMBOL_SET_DB_FETCHES: &str = "cymbal_symbol_set_db_fetches";
pub const SYMBOL_SET_DB_HITS: &str = "cymbal_symbol_set_db_hits";
pub const SYMBOL_SET_DB_MISSES: &str = "cymbal_symbol_set_db_misses";
pub const SYMBOL_SET_SAVED: &str = "cymbal_symbol_set_saved";
// Purpose and outcome labels are fixed enums in `write_attribution` so these
// counters can be safely grouped in Grafana and reconciled with Postgres table stats.
pub const POSTGRES_WRITE_ATTEMPTS: &str = "cymbal_postgres_write_attempts";
pub const POSTGRES_ROWS_AFFECTED: &str = "cymbal_postgres_rows_affected";
pub const SAVED_SYMBOL_SET_LOADED: &str = "cymbal_saved_symbol_set_loaded";
pub const SAVED_SYMBOL_SET_ERROR_RETURNED: &str = "cymbal_saved_symbol_set_error_returned";
pub const SYMBOL_SET_NEGATIVE_CACHE_HIT: &str = "cymbal_symbol_set_negative_cache_hit";
pub const SYMBOL_SET_FETCH_RETRY: &str = "cymbal_symbol_set_fetch_retry";
pub const FRAME_RESOLVED: &str = "cymbal_frame_resolved";
// Source-map ignore-list matches, labelled by `runtime` (`browser` / `node`).
pub const SOURCEMAP_IGNORED_FRAME: &str = "cymbal_sourcemap_ignored_frame";
pub const SOURCEMAP_NAMES_FROM_SOURCES: &str = "cymbal_sourcemap_names_from_sources";
pub const MAPPED_FRAME_CONTEXT: &str = "cymbal_mapped_frame_context";
pub const DART2JS_LOOKBACK: &str = "cymbal_dart2js_lookback";
pub const FRAME_CACHE_HITS: &str = "cymbal_frame_cache_hits";
pub const FRAME_CACHE_MISSES: &str = "cymbal_frame_cache_misses";
pub const FRAME_DB_HITS: &str = "cymbal_frame_db_hits";
pub const FRAME_DB_MISSES: &str = "cymbal_frame_db_misses";
// Labelled by `commit` (`async` / `sync`), pool wait included.
pub const FRAME_SAVE_TIME: &str = "cymbal_frame_save_ms";
// Labelled by `mode` and `team_id`. It counts opens only, so few teams get a series.
pub const FRAME_MISS_BREAKER_OPENED: &str = "cymbal_frame_miss_breaker_opened";
// Misses while a breaker is open, by `mode`. In `log` they still use Postgres.
pub const FRAME_MISS_BREAKER_SKIPPED: &str = "cymbal_frame_miss_breaker_skipped";
pub const FRAME_NOT_RESOLVED: &str = "cymbal_frame_not_resolved";
pub const RELEASE_ID_CACHE_HITS: &str = "cymbal_release_id_cache_hits";
pub const RELEASE_ID_CACHE_MISSES: &str = "cymbal_release_id_cache_misses";
// Which source produced an event's release, labeled by `source`:
// "release_id" / "mobile_hash" / "symbol_set" / "none".
pub const EVENT_RELEASE_RESOLUTION: &str = "cymbal_event_release_resolution";
// Client-expanded native inline groups, labeled by outcome: "replaced" when the
// server expansion of the group's address superseded the client frames, "kept"
// when resolution failed and the client expansion passed through.
pub const NATIVE_INLINE_GROUPS: &str = "cymbal_native_inline_groups";
pub const S3_FETCH: &str = "cymbal_s3_fetch";
// S3 GET body size, in bytes, taken from the `Content-Length` header on the GET response
// (so it's recorded before we collect the body — sets us up to enforce a size cap here later).
pub const S3_FETCHED_BYTES: &str = "cymbal_s3_fetched_bytes";
pub const S3_PUT: &str = "cymbal_s3_put";
// S3 PUT body size, in bytes, observed at the call site.
pub const S3_PUT_BYTES: &str = "cymbal_s3_put_bytes";
pub const SOURCEMAP_FETCH: &str = "cymbal_sourcemap_fetch";
// Size of an external (non-S3) sourcemap or minified source fetch, in bytes after decoding
// the HTTP response body. Labelled by `kind` (`source` / `sourcemap`).
pub const SOURCEMAP_EXTERNAL_BYTES: &str = "cymbal_sourcemap_external_bytes";
pub const SAVE_SYMBOL_SET: &str = "cymbal_save_symbol_set";
pub const SOURCEMAP_PARSE: &str = "cymbal_sourcemap_parse";
// Decompressed size of a parsed symbol set, in bytes. Labelled by `kind`
// (`sourcemap` / `hermes` / `proguard` / `apple`).
pub const SYMBOL_SET_DECOMPRESSED_BYTES: &str = "cymbal_symbol_set_decompressed_bytes";
// Time a large symbol set parse waits for a `ParseLimiter` permit, in milliseconds.
pub const SYMBOL_SET_LARGE_PARSE_WAIT_MS: &str = "cymbal_symbol_set_large_parse_wait_ms";
pub const SYMBOL_SET_PARSE_INPUT_BYTES: &str = "cymbal_symbol_set_parse_input_bytes";
// Parses that failed on a size limit, by `kind` and `limit`: `container` is
// `SYMBOL_SET_MAX_DECOMPRESSED_BYTES`, `extracted` is `SYMBOL_SET_MAX_EXTRACTED_BYTES`.
pub const SYMBOL_SET_SIZE_LIMIT_EXCEEDED: &str = "cymbal_symbol_set_size_limit_exceeded";

// Histogram buckets for the byte-shaped metrics above. The default
// `common_metrics` buckets are tuned for milliseconds of latency and saturate
// at 10_000 — every multi-KB fetch would land in the `+Inf` bucket. These
// cover 1 KiB → 1 GiB with extra granularity in the multi-MB range where any
// reasonable size cap would live.
pub const BYTE_HISTOGRAM_BUCKETS: &[f64] = &[
    1_024.0,         // 1 KiB
    10_240.0,        // 10 KiB
    102_400.0,       // 100 KiB
    524_288.0,       // 512 KiB
    1_048_576.0,     // 1 MiB
    5_242_880.0,     // 5 MiB
    10_485_760.0,    // 10 MiB
    26_214_400.0,    // 25 MiB
    52_428_800.0,    // 50 MiB
    104_857_600.0,   // 100 MiB
    268_435_456.0,   // 256 MiB
    536_870_912.0,   // 512 MiB
    1_073_741_824.0, // 1 GiB
];

// A healthy frame save takes under 1 ms, below the lowest default bucket.
pub const FRAME_SAVE_TIME_BUCKETS: &[f64] = &[
    0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 25.0, 50.0, 100.0, 250.0, 1000.0, 5000.0,
];
pub const ISSUE_CREATED: &str = "cymbal_issue_created";
pub const ISSUE_CREATED_EVENT_PROPERTIES_STORED: &str =
    "cymbal_issue_created_event_properties_stored";
pub const ISSUE_CREATED_EVENT_PROPERTIES_STORE_FAILED: &str =
    "cymbal_issue_created_event_properties_store_failed";
pub const ISSUE_CREATED_EVENT_PROPERTIES_STORE_SKIPPED: &str =
    "cymbal_issue_created_event_properties_store_skipped";
pub const ISSUE_CREATED_EVENT_PROPERTIES_BYTES: &str =
    "cymbal_issue_created_event_properties_bytes";
pub const ISSUE_REOPENED: &str = "cymbal_issue_reopened";
pub const ISSUE_RECEIPT_CHECKS: &str = "cymbal_issue_receipt_checks";
pub const ISSUE_RECEIPT_CONNECTION_WAIT: &str = "cymbal_issue_receipt_connection_wait_seconds";
pub const ISSUE_RECEIPT_CONNECTION_WAIT_BUCKETS: &[f64] =
    &[0.001, 0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 5.0, 10.0];
pub const ISSUE_REOPEN_SKIPPED: &str = "cymbal_issue_reopen_skipped";
pub const INGESTION_NOTIFICATION_SKIPPED: &str = "cymbal_ingestion_notification_skipped";
pub const FRAME_RESOLUTION_RESULTS_DELETED: &str = "cymbal_frame_resolution_results_deleted";
pub const CHUNK_ID_NOT_FOUND: &str = "cymbal_chunk_id_not_found";
pub const CHUNK_ID_FAILURE_FETCHED: &str = "cymbal_chunk_id_failure_fetched";
pub const CHUNK_ID_RESCUED_FROM_BODY: &str = "cymbal_chunk_id_rescued_from_body";
pub const SUPPRESSED_ISSUE_DROPPED_EVENTS: &str = "cymbal_suppressed_issue_drop";
pub const ASSIGNMENT_RULES_PROCESSING_TIME: &str = "cymbal_assignment_rules_processing_time";
pub const ANCILLARY_CACHE: &str = "cymbal_ancillary_cache";
pub const ASSIGNMENT_RULES_FOUND: &str = "cymbal_assignment_rules_found";
pub const ASSIGNMENT_RULES_TRIED: &str = "cymbal_assignment_rules_tried";
pub const AUTO_ASSIGNMENTS: &str = "cymbal_auto_assignments";
pub const ASSIGNMENT_RULES_DISABLED: &str = "cymbal_assignment_rules_disabled";
pub const SEVERITY_RULES_PROCESSING_TIME: &str = "cymbal_severity_rules_processing_time";
pub const SEVERITY_RULES_FOUND: &str = "cymbal_severity_rules_found";
pub const SEVERITY_RULES_TRIED: &str = "cymbal_severity_rules_tried";
pub const SEVERITY_RULES_MATCHED: &str = "cymbal_severity_rules_matched";
pub const SEVERITY_RULES_DISABLED: &str = "cymbal_severity_rules_disabled";
pub const GROUPING_RULES_DISABLED: &str = "cymbal_grouping_rules_disabled";
pub const GROUPING_RULES_PROCESSING_TIME: &str = "cymbal_grouping_rules_processing_time";
pub const GROUPING_RULES_FOUND: &str = "cymbal_grouping_rules_found";
pub const GROUPING_RULES_TRIED: &str = "cymbal_grouping_rules_tried";
pub const CUSTOM_GROUPED_EVENTS: &str = "cymbal_custom_grouped_events";
pub const POSTHOG_SDK_EXCEPTION_RESOLVED: &str = "cymbal_posthog_sdk_exception_resolved";
pub const SUSPICIOUS_FRAMES_DETECTED: &str = "cymbal_suspicious_frames_detected";
pub const LEGACY_JS_FRAME_RESOLVED: &str = "cymbal_legacy_js_frame_resolved";
pub const JAVA_EXCEPTION_REMAP_FAILED: &str = "cymbal_java_exception_remap_failed";

// HTTP /process observability metrics
pub const PROCESS_REQUESTS_TOTAL: &str = "cymbal_process_requests_total";
pub const PROCESS_REQUEST_DURATION_MS: &str = "cymbal_process_request_duration_ms";
pub const PROCESS_BATCH_EVENTS: &str = "cymbal_process_batch_events";
pub const PROCESS_IN_FLIGHT: &str = "cymbal_process_in_flight";
pub const EVENT_PROCESSING_FAILURES: &str = "cymbal_event_processing_failures";

// Per-team database slots (see `team_db_slots`)
pub const TEAM_DB_SLOTS_CALLS: &str = "cymbal_team_db_slots_calls_total";
pub const TEAM_DB_SLOTS_IN_FLIGHT: &str = "cymbal_team_db_slots_in_flight";
pub const TEAM_DB_SLOTS_HOT_EVENTS: &str = "cymbal_team_db_slots_hot_events_total";
pub const TEAM_DB_SLOTS_TEAMS: &str = "cymbal_team_db_slots_teams";
// The default `common_metrics` buckets go 1, 5, 10, 50, which is too coarse to compare an
// in-flight count with a limit of a few slots.
pub const TEAM_DB_SLOTS_IN_FLIGHT_BUCKETS: &[f64] = &[
    1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 12.0, 16.0, 24.0, 32.0, 48.0, 64.0, 128.0,
];

// Time budget per /process batch (see `batch_budget`)
pub const MAIN_LANE_BUDGET_EXCEEDED: &str = "cymbal_main_lane_budget_exceeded_total";
pub const MAIN_LANE_BUDGET_UNFINISHED_EVENTS: &str =
    "cymbal_main_lane_budget_unfinished_events_total";
pub const SHED_EVENTS: &str = "cymbal_shed_events_total";

// Spike detection metrics
pub const SPIKE_INCREMENT_ISSUE_BUCKETS_TIME: &str = "cymbal_spike_increment_issue_buckets_time";
pub const SPIKE_INCREMENT_TEAM_BUCKETS_TIME: &str = "cymbal_spike_increment_team_buckets_time";
pub const SPIKE_GET_SPIKING_ISSUES_TIME: &str = "cymbal_spike_get_spiking_issues_time";
pub const SPIKE_FETCH_BUCKETS_ERRORS: &str = "cymbal_spike_fetch_buckets_errors";
pub const SPIKE_ACQUIRE_LOCKS_TIME: &str = "cymbal_spike_acquire_locks_time";
pub const SPIKE_ISSUES_CHECKED: &str = "cymbal_spike_issues_checked";
pub const SPIKE_ISSUES_SPIKING: &str = "cymbal_spike_issues_spiking";
pub const SPIKE_ISSUES_BLOCKED_BY_COOLDOWN: &str = "cymbal_spike_issues_blocked_by_cooldown";

// Stages Name.
// We want to keep previous value for comparison, can be changed later on
pub const HTTP_EXCEPTION_PIPELINE: &str = "cymbal_http_exception_pipeline";
pub const EXCEPTION_PROCESSING_PIPELINE: &str = "cymbal_exception_processing_time";
pub const PRE_PROCESSING_STAGE: &str = "cymbal_exception_pre_processing_stage";
pub const POST_PROCESSING_STAGE: &str = "cymbal_exception_post_processing_stage";
pub const RESOLUTION_STAGE: &str = "cymbal_stack_processing_time";
pub const LINKING_STAGE: &str = "cymbal_issue_processing_time";
pub const GROUPING_STAGE: &str = "cymbal_exception_grouping_stage";
pub const ALERTING_STAGE: &str = "cymbal_exception_alerting_stage";
pub const RATE_LIMITING_STAGE: &str = "cymbal_rate_limiting_stage";
pub const RATE_LIMIT_OUTCOMES: &str = "cymbal_error_tracking_rate_limiter_outcomes";
pub const ADAPTIVE_INGESTION_STAGE: &str = "cymbal_adaptive_ingestion_stage";
pub const ADAPTIVE_INGESTION_EVENTS: &str = "cymbal_adaptive_ingestion_events_total";
pub const RATE_LIMIT_FAIL_OPEN: &str = "cymbal_error_tracking_rate_limiter_fail_open";
pub const RATE_LIMIT_METRIC_EMIT: &str = "cymbal_error_tracking_rate_limiter_metric_emit";
pub const SPIKE_ALERT_STAGE: &str = "cymbal_spike_detection_time";

// Operators
pub const LEGACY_ORDER_RESOLVER_OPERATOR: &str = "cymbal_exception_legacy_order_resolver_operator";
pub const EVENT_RELEASE_RESOLVER_OPERATOR: &str =
    "cymbal_exception_event_release_resolver_operator";
pub const LEGACY_ORDER_RESOLVE_FAILED: &str = "cymbal_exception_legacy_order_resolve_failed";
pub const FINGERPRINT_LEGACY_VERSION_USED: &str = "cymbal_fingerprint_legacy_version_used";
pub const ISSUE_LINKER_OPERATOR: &str = "cymbal_exception_issue_linker_operator";
pub const ISSUE_SUPPRESSION_OPERATOR: &str = "cymbal_exception_issue_suppression_operator";
pub const RULE_SUPPRESSION_OPERATOR: &str = "cymbal_exception_rule_suppression_operator";
pub const FINGERPRINT_GENERATOR_OPERATOR: &str = "cymbal_exception_fingerprint_generator_operator";
pub const RULE_SUPPRESSED_EVENTS: &str = "cymbal_rule_suppressed_events";
pub const SUPPRESSION_RULES_TRIED: &str = "cymbal_suppression_rules_tried";
pub const SUPPRESSION_RULES_DISABLED: &str = "cymbal_suppression_rules_disabled";
pub const BYPASS_RULES_TRIED: &str = "cymbal_bypass_rules_tried";
pub const BYPASS_RULES_DISABLED: &str = "cymbal_bypass_rules_disabled";

// Remote resolution observability. Keep labels bounded: endpoint labels are
// limited to the discovered pod set, and protocol failures are classified by
// fixed enums rather than free-form messages.
pub const REMOTE_RESOLUTION_REQUESTS: &str = "cymbal_remote_resolution_requests_total";
pub const REMOTE_RESOLUTION_LATENCY: &str = "cymbal_remote_resolution_latency_ms";
pub const REMOTE_RESOLUTION_POOL_SIZE: &str = "cymbal_remote_resolution_pool_size";
pub const REMOTE_RESOLUTION_ENDPOINTS_BY_STATE: &str =
    "cymbal_remote_resolution_endpoints_by_state";
pub const REMOTE_RESOLUTION_ENDPOINT_IN_FLIGHT: &str =
    "cymbal_remote_resolution_endpoint_in_flight";
pub const REMOTE_RESOLUTION_ENDPOINT_MUX_IN_FLIGHT: &str =
    "cymbal_remote_resolution_endpoint_mux_in_flight";
pub const REMOTE_RESOLUTION_ENDPOINT_ADMISSION_REJECTIONS: &str =
    "cymbal_remote_resolution_endpoint_admission_rejections_total";
pub const REMOTE_RESOLUTION_ERROR_KINDS: &str = "cymbal_remote_resolution_error_kinds_total";
pub const REMOTE_RESOLUTION_OVERLOAD_ESCALATIONS: &str =
    "cymbal_remote_resolution_overload_escalations_total";
pub const REMOTE_RESOLUTION_REROUTE_DEPTH: &str = "cymbal_remote_resolution_reroute_depth";
pub const REMOTE_RESOLUTION_LOAD_SUBSCRIPTIONS: &str =
    "cymbal_remote_resolution_load_subscriptions_total";

// `outcome` is either `admitted` or `limited` and never both, so the two series
// sum to the notifications the limiter judged.
pub const ISSUE_CREATED_RATE_LIMIT_OUTCOMES: &str = "cymbal_issue_created_rate_limit_outcomes";
pub const ISSUE_CREATED_RATE_LIMIT_FAIL_OPEN: &str = "cymbal_issue_created_rate_limit_fail_open";
// Tokens handed back after a charge that started no workflow, labeled `refunded`
// or `error`. Kept off the `outcomes` counter, because a refund is not a
// judgment on a notification and would break that counter's two-series sum.
pub const ISSUE_CREATED_RATE_LIMIT_REFUNDS: &str = "cymbal_issue_created_rate_limit_refunds";
