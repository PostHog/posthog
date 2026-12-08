import {
    KAFKA_APP_METRICS_2,
    KAFKA_CDP_EVENTS_DLQ,
    KAFKA_CDP_INTAKE_DLQ,
    KAFKA_CDP_INTAKE_TRANSACTIONAL_EMAIL,
    KAFKA_CDP_INTAKE_WORKFLOW_WEBHOOK,
    KAFKA_CDP_SES_WEBHOOKS,
    KAFKA_EMAIL_STATUS,
    KAFKA_EVENTS_JSON,
    KAFKA_HOG_INVOCATION_RESULTS,
    KAFKA_LOG_ENTRIES,
    KAFKA_MESSAGE_ASSETS,
    KAFKA_WAREHOUSE_SOURCE_WEBHOOKS,
} from '~/common/config/kafka-topics'
import { isDevEnv, isHostedCloud, isProdEnv, isTestEnv } from '~/common/utils/env-utils'

import { ClickhouseConfig, getDefaultClickhouseConfig } from '../common/clickhouse-config'
import {
    CdpProducerName,
    MSK_CDP_INTAKE_PRODUCER,
    WAREHOUSE_PRODUCER,
    WARPSTREAM_CYCLOTRON_PRODUCER,
    WARPSTREAM_INGESTION_PRODUCER,
} from './outputs/producers'
import { CyclotronJobQueueKind, CyclotronJobQueueSource } from './types'

// CdpConfig intersects ClickhouseConfig so any consumer reading
// `this.config.CLICKHOUSE_HOST` etc. gets typed, defaulted values — fixes the
// case where `CdpRerunWorkerConsumer` silently fell back to `default` DB.
export type CdpConfig = ClickhouseConfig & {
    CDP_WATCHER_COST_ERROR: number
    CDP_WATCHER_HOG_COST_TIMING: number
    CDP_WATCHER_HOG_COST_TIMING_LOWER_MS: number
    CDP_WATCHER_HOG_COST_TIMING_UPPER_MS: number
    CDP_WATCHER_ASYNC_COST_TIMING: number
    CDP_WATCHER_ASYNC_COST_TIMING_LOWER_MS: number
    CDP_WATCHER_ASYNC_COST_TIMING_UPPER_MS: number
    CDP_WATCHER_THRESHOLD_DEGRADED: number
    CDP_WATCHER_BUCKET_SIZE: number
    CDP_WATCHER_TTL: number
    CDP_WATCHER_STATE_LOCK_TTL: number
    CDP_WATCHER_REFILL_RATE: number
    CDP_WATCHER_DISABLED_TEMPORARY_TTL: number
    CDP_WATCHER_DISABLED_TEMPORARY_MAX_COUNT: number
    CDP_WATCHER_AUTOMATICALLY_DISABLE_FUNCTIONS: boolean
    CDP_WATCHER_SEND_EVENTS: boolean
    CDP_WATCHER_OBSERVE_RESULTS_BUFFER_TIME_MS: number
    CDP_WATCHER_OBSERVE_RESULTS_BUFFER_MAX_RESULTS: number
    CDP_RATE_LIMITER_BUCKET_SIZE: number
    CDP_RATE_LIMITER_REFILL_RATE: number
    CDP_RATE_LIMITER_TTL: number
    CDP_HOG_FILTERS_TELEMETRY_TEAMS: string
    // 'true' requires the MMDB, 'false' disables it, empty uses the default of the CDP mode.
    CDP_MMDB_ENABLED: string
    DISABLE_OPENTELEMETRY_TRACING: boolean
    CDP_CYCLOTRON_JOB_QUEUE_CONSUMER_KIND: CyclotronJobQueueKind
    CDP_CYCLOTRON_JOB_QUEUE_CONSUMER_MODE: CyclotronJobQueueSource
    CDP_CYCLOTRON_STRIP_PERSON_FROM_STATE_TEAMS: string
    // Keys for sealed job state only, kept apart from ENCRYPTION_SALT_KEYS. Comma-separated, newest first. Whenever a key
    // is set, transactional sends are sealed, and so is a webhook run with a sensitive step while it is on the intake topic.
    CDP_SEALED_STATE_KEYS: string
    // Keys for email tracking and preferences links only, kept apart from ENCRYPTION_SALT_KEYS because links in sent
    // emails outlive a salt key rotation. Comma-separated, newest first. Empty signs with ENCRYPTION_SALT_KEYS.
    // Every pod must verify links any pod signed: seed it as a copy of ENCRYPTION_SALT_KEYS, and change neither setting
    // until every CDP pod reads it. Then add each new key last, deploy, and only then move it first. Keep a retired key
    // for 60 days after it stops signing, because preferences links stay valid that long.
    CDP_LINK_SIGNING_KEYS: string

    CDP_LEGACY_EVENT_CONSUMER_GROUP_ID: string
    CDP_LEGACY_EVENT_CONSUMER_TOPIC: string
    CDP_LEGACY_EVENT_CONSUMER_INCLUDE_WEBHOOKS: boolean
    CDP_LEGACY_EVENT_CONSUMER_PLUGINS_SKIP_BY_TEAM_HEADER: boolean
    CDP_LEGACY_EVENT_CONSUMER_WEBHOOKS_SKIP_BY_TEAM_HEADER: boolean

    CDP_EVENTS_CONSUMER_TOPIC: string
    CDP_EVENTS_CONSUMER_GROUP_ID: string
    // Off until every produced event carries the event name header and
    // cdp_events_unmatched_event_name_invoked stays at zero.
    CDP_EVENTS_SKIP_UNMATCHED_EVENT_NAMES: boolean
    CDP_EVENTS_ENQUEUE_RETRY_BUDGET_MS: number
    // Off loads every active workflow of a team, on loads only those whose trigger type the consumer runs.
    CDP_HOGFLOW_LOAD_ONLY_RUNNABLE: boolean
    CDP_HOGFLOW_LOAD_WITHOUT_EMAIL_DESIGN: boolean
    // Never on for a deployment that runs workflow steps (the hogflow, email and email sandbox workers, cdp-api): they send these bodies.
    CDP_HOGFLOW_LOAD_WITHOUT_EMAIL_BODIES: boolean
    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_REALTIME_ONLY_EVENTS_TOPIC: string
    CDP_SUBSCRIPTION_MATCHER_LOAD_ONLY_NEEDED: boolean
    // How long the matcher holds an event batch to look it up together with the batches after it.
    // 0 looks up every batch alone. It can only merge as many batches as CONSUMER_MAX_BACKGROUND_TASKS.
    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_EVENTS_COALESCE_MS: number
    // Sends the conversion watcher and waiting run lookups of a batch as one statement instead of two.
    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_COMBINED_LOOKUP: boolean
    // Sends the lookups as named prepared statements, so each connection plans them once. Through PgBouncer this
    // needs max_prepared_statements above 0.
    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PREPARED_LOOKUPS: boolean

    CDP_CYCLOTRON_BATCH_DELAY_MS: number
    CDP_CYCLOTRON_BATCH_DELAY_MAX_MS: number
    CDP_CYCLOTRON_BOUNDED_POLLS: boolean
    CDP_CYCLOTRON_BOUNDED_FAIR_DEQUEUE: boolean
    CDP_CYCLOTRON_HEARTBEAT_INTERVAL_MS: number
    CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE: number
    CDP_CYCLOTRON_INSERT_PARALLEL_BATCHES: boolean
    CDP_CYCLOTRON_COMPRESS_VM_STATE: boolean
    CDP_CYCLOTRON_USE_BULK_COPY_JOB: boolean
    CDP_CYCLOTRON_COMPRESS_KAFKA_DATA: boolean
    CDP_CYCLOTRON_BACKGROUND_DEPTH_CHECK: boolean
    CDP_CYCLOTRON_RELEASE_WRITE_RETRY: boolean
    CDP_CYCLOTRON_RELEASE_WRITE_RETRY_UNTIL_LIMIT_TEAMS: string
    // Off until Django emits `$workflow_step_resume`, or parked steps never wake.
    CDP_HOGFLOW_AWAITED_STEPS_ENABLED: boolean
    // Where ab_test steps ask for a person's variant. Same service and setting as Django's.
    FEATURE_FLAGS_SERVICE_URL: string
    WORKFLOWS_SANDBOX_SENDER_ENABLED: boolean
    SES_SANDBOX_CONFIGURATION_SET: string
    SES_SANDBOX_TENANT_NAME: string
    WORKFLOWS_SANDBOX_DAILY_TEAM_CAP: number
    WORKFLOWS_SANDBOX_DAILY_RECIPIENT_CAP: number
    WORKFLOWS_SANDBOX_CAPS_VALKEY_HOST: string
    WORKFLOWS_SANDBOX_CAPS_VALKEY_PORT: number
    WORKFLOWS_SANDBOX_CAPS_VALKEY_PASSWORD: string
    WORKFLOWS_SANDBOX_CAPS_VALKEY_TLS: boolean
    WORKFLOWS_SANDBOX_EMAIL_TEST_URL: string
    WORKFLOWS_SANDBOX_EMAIL_TEST_JWT_SECRET: string
    // Comma-separated log sources, such as `hog_flow`, that also send their logs to the logs product. Empty sends none.
    CDP_INTERNAL_LOGS_SOURCES: string
    // Django produces cdp_internal_events to the cyclotron cluster; empty inherits the consumer default.
    CDP_INTERNAL_EVENTS_CONSUMER_METADATA_BROKER_LIST: string
    CDP_REDIS_HOST: string
    CDP_REDIS_PORT: number
    CDP_REDIS_PASSWORD: string
    // Reuses CDP_REDIS_PASSWORD; falls back to the writer when host is unset.
    CDP_REDIS_READER_HOST: string
    CDP_REDIS_READER_PORT: number

    // Valkey pool for dual-write/read. CDP_VALKEY_HOST is required: every CDP Redis call
    // also runs against this pool, and a process without it is misconfigured rather than
    // degraded.
    CDP_VALKEY_HOST: string
    CDP_VALKEY_PORT: number
    CDP_VALKEY_PASSWORD: string
    CDP_VALKEY_READER_HOST: string
    CDP_VALKEY_READER_PORT: number
    // AWS ElastiCache Valkey Serverless requires TLS; toggle off only for local non-TLS test setups.
    CDP_VALKEY_TLS: boolean
    // Comma-separated list of features (see MIRROR_FEATURES in utils/dual-store.ts) whose reads
    // are served from Valkey rather than Redis. `*` selects every feature. Writes always go to
    // both stores regardless, so a feature can be flipped back by removing it from this list.
    // Check the cdp_valkey_mirror_operations_total mismatch/failed counts for a feature before
    // flipping it: hog-watcher reads a missing key as healthy with a full token bucket.
    CDP_VALKEY_READ_FEATURES: string
    CDP_DEACTIVATED_ORGANIZATIONS_MODE: string
    CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS: string
    // Counts crashed attempts of each Kafka cyclotron batch in CDP Valkey.
    //   "off"     - no counting.
    //   "shadow"  - a batch that crashed the worker MAX_ATTEMPTS times is logged and counted, then processed.
    //   "enforce" - a batch that crashed the worker MAX_ATTEMPTS times goes unprocessed to cdp_cyclotron_hogdlq.
    // The hogdlq worker quarantines such a message in both shadow and enforce: it records a terminal failure and skips it.
    CDP_BATCH_QUARANTINE_MODE: string
    // A batch that crashed the worker this many times is poisoned.
    CDP_BATCH_QUARANTINE_MAX_ATTEMPTS: number
    // Must outlive a crash loop with restart backoff, so a key that no success clears still goes away.
    CDP_BATCH_QUARANTINE_KEY_TTL_SECONDS: number
    // Every batch waits for the count, so a slow Valkey must not stall the consumer.
    CDP_BATCH_QUARANTINE_VALKEY_TIMEOUT_MS: number
    // A poisoned message flags only the partitions fetched with it, while a bad deploy or an outage that kills
    // the worker flags nearly all of them. Past this many flagged partitions within the key TTL, the guard
    // stops setting aside and the worker stalls, so the lag alerts page instead of the DLQ filling.
    CDP_BATCH_QUARANTINE_MAX_FLAGGED_PARTITIONS: number
    // A function with this many distinct invocations quarantined within the window shows up in the
    // cdp_quarantined_functions gauge, which the on-call alert reads.
    CDP_QUARANTINE_ESCALATION_THRESHOLD: number
    CDP_QUARANTINE_ESCALATION_WINDOW_SECONDS: number

    SES_RATE_LIMITER_VALKEY_HOST: string
    SES_RATE_LIMITER_VALKEY_PORT: number
    SES_RATE_LIMITER_VALKEY_PASSWORD: string
    SES_RATE_LIMITER_VALKEY_TLS: boolean

    // Dedicated Valkey for the marketing frequency cap. It holds one sorted set per capped person,
    // so it stays off the shared CDP Valkey and the SES Valkey. Unset turns the cap off.
    CDP_FREQUENCY_CAP_VALKEY_HOST: string
    CDP_FREQUENCY_CAP_VALKEY_PORT: number
    CDP_FREQUENCY_CAP_VALKEY_PASSWORD: string
    CDP_FREQUENCY_CAP_VALKEY_TLS: boolean

    // Valkey for the daily per-team byte budget of email attachment uploads. When it is unset, the upload route
    // answers 503.
    CDP_EMAIL_ATTACHMENTS_VALKEY_HOST: string
    CDP_EMAIL_ATTACHMENTS_VALKEY_PORT: number
    CDP_EMAIL_ATTACHMENTS_VALKEY_PASSWORD: string
    CDP_EMAIL_ATTACHMENTS_VALKEY_TLS: boolean

    CDP_SES_RATE_LIMIT_REFILL_PER_SECOND: number
    CDP_SES_RATE_LIMIT_CAPACITY: number
    CDP_SES_RATE_LIMIT_THROTTLED_POLL_DELAY_MS: number
    CDP_SES_RATE_LIMIT_CHARGE_COPIES: boolean
    CDP_SES_RATE_LIMIT_METER_TEST_SENDS: boolean

    CDP_EVENT_PROCESSOR_EXECUTE_FIRST_STEP: boolean
    CDP_GOOGLE_ADWORDS_DEVELOPER_TOKEN: string
    CDP_FETCH_RETRIES: number
    CDP_FETCH_BACKOFF_BASE_MS: number
    CDP_FETCH_BACKOFF_MAX_MS: number
    CDP_OVERFLOW_QUEUE_ENABLED: boolean
    HOG_FUNCTION_MONITORING_APP_METRICS_TOPIC: string
    HOG_FUNCTION_MONITORING_APP_METRICS_PRODUCER: CdpProducerName
    HOG_FUNCTION_MONITORING_LOG_ENTRIES_TOPIC: string
    HOG_FUNCTION_MONITORING_LOG_ENTRIES_PRODUCER: CdpProducerName
    HOG_INVOCATION_RESULTS_TOPIC: string
    HOG_INVOCATION_RESULTS_PRODUCER: CdpProducerName
    HOG_INVOCATION_RESULTS_ENABLED: boolean
    // Message assets: rendered emails snapshotted to object storage + a metadata
    // row in the message_assets ClickHouse table, surfaced in the workflow
    // "Assets" tab.
    MESSAGE_ASSETS_TOPIC: string
    MESSAGE_ASSETS_PRODUCER: CdpProducerName
    // One row per status change of a transactional email, for the email_status ClickHouse table.
    EMAIL_STATUS_TOPIC: string
    EMAIL_STATUS_PRODUCER: CdpProducerName
    EMAIL_STATUS_ENABLED: boolean
    HOG_INVOCATION_RERUN_MAX_COUNT: number
    // Stops test runs started from the app. Saved functions and workflows keep running.
    CDP_API_TEST_INVOCATIONS_DISABLED: boolean
    // Comma-separated team ids, or "*", whose new rerun jobs page by run start. Enable it only once every
    // cdp-rerun-worker runs a release that reads the job's paging mode.
    CDP_RERUN_RUN_START_PAGING_TEAMS: string
    // How many rerun wrapper jobs the worker dequeues per cyclotron-v2 poll.
    // Kept small by default — each job runs a full ClickHouse query per page.
    CDP_RERUN_WORKER_BATCH_SIZE: number
    CDP_WAREHOUSE_SOURCE_WEBHOOKS_TOPIC: string
    CDP_WAREHOUSE_SOURCE_WEBHOOKS_PRODUCER: CdpProducerName
    // What to do with Hog bytecode that has no valid signature from Django: 'off', 'metric' (count and run it)
    // or 'enforce' (refuse to run it).
    CDP_HOG_BYTECODE_SIGNATURE_MODE: string
    // Comma-separated, newest first. Django signs with the first key, and every key verifies. Must match
    // Django's HOG_BYTECODE_SIGNING_KEYS.
    HOG_BYTECODE_SIGNING_KEYS: string
    // Dead-letter queue for events that matched a function but produced no invocation.
    // Off until the topics exist on the cluster — a missing topic would fail every batch.
    CDP_DLQ_ENABLED: boolean
    // Above this share of a batch failing unexpectedly, the batch fails instead of being parked.
    // Low on purpose: a deploy that breaks the builder shows up in a small slice of a batch long
    // before it reaches half of one, and stalling early costs less than draining the stream.
    CDP_DLQ_BATCH_FAIL_RATIO: number
    CDP_EVENTS_DLQ_TOPIC: string
    CDP_EVENTS_DLQ_PRODUCER: CdpProducerName
    CDP_SES_WEBHOOKS_TOPIC: string
    CDP_SES_WEBHOOKS_PRODUCER: CdpProducerName
    CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC: string
    CDP_INTAKE_WORKFLOW_WEBHOOK_TOPIC: string
    CDP_INTAKE_DLQ_TOPIC: string
    CDP_INTAKE_DLQ_DRAIN: boolean
    CDP_INTAKE_PREFER_LEADER_READS: boolean
    // An intake consumer's dead letters, on the cluster it reads from.
    CDP_INTAKE_DLQ_PRODUCER: CdpProducerName
    // Per pod: batch email requests in flight. A batch over the cap gets 503 over_capacity.
    CDP_TRANSACTIONAL_EMAIL_BATCH_MAX_REQUESTS: number
    CDP_INTAKE_MSK_PRODUCER: CdpProducerName
    // Replay worker. Scaled to zero replicas; an operator scales it up to drain the topic.
    CDP_DLQ_REPLAY_TOPIC: string

    CDP_EMAIL_TRACKING_URL: string

    // Cyclotron (CDP job queue)
    CYCLOTRON_SHARD_DEPTH_LIMIT: number
    CYCLOTRON_NODE_DATABASE_URL?: string
    // SES (Workflows email sending)
    SES_ENDPOINT: string
    SES_ACCESS_KEY_ID: string
    SES_SECRET_ACCESS_KEY: string
    SES_REGION: string
    // Configuration set with ESP-level open/click tracking enabled, used for sends with engagement tracking on.
    SES_TRACKED_CONFIGURATION_SET: string
    // Configuration set without open/click tracking (same delivery/bounce/complaint event destination).
    SES_UNTRACKED_CONFIGURATION_SET: string
    // Comma-separated allowlist of SNS Topic ARNs the SES webhook accepts events from. Empty string
    // means no restriction (dev/test); production should set this to the workflow SES topic ARN(s).
    SES_ALLOWED_SNS_TOPIC_ARNS: string
    SES_SANDBOX_ALLOWED_SNS_TOPIC_ARNS: string
    SES_SANDBOX_FROM_ADDRESS: string

    // Consecutive soft bounces before an address is auto-suppressed. Tunable without a deploy.
    EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD: number

    // When false, the global hard-bounce list only counts the sends it would block.
    EMAIL_SUPPRESSION_GLOBAL_HARD_BOUNCE_ENFORCE: boolean

    // Trust-tiered per-team workflow email caps ("team warming"). A team's tier, stored by the
    // Django side, picks a daily cap from this table. See WORKFLOWS_EMAIL_TIER_* in
    // posthog/settings/web.py, which must stay in step with it.
    //   "off"     - the caps are not consulted.
    //   "shadow"  - the caps are evaluated and every send they would delay is logged and counted,
    //               but nothing is delayed.
    //   "enforce" - a reached cap reschedules the send.
    EMAIL_TEAM_SENDING_CAP_MODE: string
    // Comma-separated caps indexed by tier.
    EMAIL_TEAM_SENDING_CAP_DAILY_BY_TIER: string
    // Comma-separated team ids, or "*", whose UTM link tagging runs the scanner in helpers/utm.ts.
    // Every other team runs the previous scanner in helpers/utm-legacy.ts.
    CDP_EMAIL_UTM_LINK_SCANNER_TEAMS: string
    // Comma-separated team ids, or "*", whose tracked sends add ph_workflow_run=<invocation id> to links
    // on the sender's own domain, so a landing page visit can be joined to the email that led to it.
    CDP_EMAIL_WORKFLOW_RUN_LINK_TAG_TEAMS: string
    CDP_EMAIL_TEMPLATE_TAGS_TEAMS: string
    // Comma-separated team ids, or "*", whose sends without text get a text/plain part made from their html.
    CDP_EMAIL_TEXT_PART_TEAMS: string
    // Comma-separated team ids, or "*", whose sends get Unlayer columns that shrink to the screen without a media query.
    CDP_EMAIL_FLUID_COLUMNS_TEAMS: string
    CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS: string
    CDP_EMAIL_ATTACHMENTS_S3_BUCKET: string
    CDP_EMAIL_ATTACHMENTS_S3_REGION: string
    CDP_EMAIL_ATTACHMENTS_S3_PREFIX: string
    CDP_EMAIL_ATTACHMENTS_S3_ENDPOINT: string
    CDP_EMAIL_ATTACHMENTS_S3_PUBLIC_ENDPOINT: string
    CDP_EMAIL_ATTACHMENTS_S3_ACCESS_KEY_ID: string
    CDP_EMAIL_ATTACHMENTS_S3_SECRET_ACCESS_KEY: string
    CDP_EMAIL_ATTACHMENTS_S3_TIMEOUT_MS: number
    CDP_EMAIL_ATTACHMENTS_MAX_IN_FLIGHT: number
    CDP_EMAIL_ATTACHMENTS_MEMORY_BUDGET_FRACTION: number
    CDP_EMAIL_ATTACHMENTS_TEAMS: string
    // Comma-separated team ids, or "*", whose code sends may set headers and tags. Every other team's send with them answers
    // as an older pipeline would, so Django refuses the field instead of an old worker dropping it mid-deploy.
    CDP_EMAIL_CALLER_FIELDS_TEAMS: string
    CDP_EMAIL_ATTACHMENTS_UPLOAD_MAX_BYTES_PER_TEAM_DAY: number
    CDP_EMAIL_SOFT_BOUNCE_EVENT_TIME_TEAMS: string

    // Destination migration diffing
    DESTINATION_MIGRATION_DIFFING_ENABLED: boolean

    CDP_BATCH_WORKFLOW_MAX_AUDIENCE_SIZE: number

    // Cyclotron Node (node postgres job queue)
    CYCLOTRON_NODE_MAX_CONNECTIONS: number
    CYCLOTRON_NODE_IDLE_TIMEOUT_MS: number
    CYCLOTRON_NODE_JANITOR_CLEANUP_BATCH_SIZE: number
    CYCLOTRON_NODE_JANITOR_CLEANUP_INTERVAL_MS: number
    CYCLOTRON_NODE_JANITOR_STALL_TIMEOUT_MS: number
    CYCLOTRON_NODE_JANITOR_MAX_TOUCH_COUNT: number
    CYCLOTRON_NODE_JANITOR_CLEANUP_GRACE_MS: number
    // Kill-switch for poison-pill recovery. When false the janitor reverts to
    // master's pre-recovery behavior — mark poison pills failed with no replay
    // record (a give-up is lost, exactly as before this change). Flip to false to
    // roll back the recovery machinery instantly without a redeploy. Default true.
    CYCLOTRON_NODE_POISON_PILL_RECOVERY_ENABLED: boolean
    // Backoff on a stalled job's next scheduled time per janitor reset, keyed on
    // janitor_touch_count. The first stall retries within seconds (so a transient
    // stall / worker restart recovers fast); repeat stalls back off exponentially —
    // at the defaults roughly ~30-60s, then ~1.5-3min, before give-up. Jittered
    // throughout to de-sync a fleet-wide herd. Base 0 disables it (immediate retry);
    // max caps the per-strike wait.
    CYCLOTRON_NODE_JANITOR_STALL_BACKOFF_BASE_MS: number
    CYCLOTRON_NODE_JANITOR_STALL_BACKOFF_MAX_MS: number
    // Timing-edit reschedule sweep (CyclotronV2Manager.rescheduleParkedJobs)
    // Scoped JWT keys authenticating Django's calls to the reschedule_parked route — comma-separated,
    // newest first (first signs, all verify). Deliberately NOT the fleet-wide INTERNAL_API_SECRET
    // (see .agents/security.md): empty in prod means the route fails closed until provisioned.
    WORKFLOWS_RESCHEDULE_JWT_SECRET: string
    CONVERSATIONS_TICKETS_JWT_SECRET: string
    CUSTOMER_ANALYTICS_ACCOUNTS_JWT_SECRET: string
    // Scoped JWT keys verifying Django's calls to the cancel routes (invocations/cancel and
    // batch_jobs/:id/cancel). A dedicated key, separate from the reschedule sweep's above: the
    // web tier mints cancels while the worker mints reschedules, so neither tier's key can forge
    // the other's calls. Same comma-separated rotation and fail-closed-when-empty semantics.
    WORKFLOWS_CANCEL_JWT_SECRET: string
    // Scoped JWT keys verifying Django's step_resume calls (a finished task waking its parked
    // workflow step). Its own key: the Celery and Temporal workers mint it, no other tier does.
    // Same comma-separated rotation and fail-closed-when-empty semantics.
    WORKFLOWS_STEP_RESUME_JWT_SECRET: string
    CDP_LIQUID_VALIDATE_JWT_SECRET: string
    // Scoped JWT keys verifying Django's transactional email sends. Its own key: only Django
    // mints it. Same comma-separated rotation and fail-closed-when-empty semantics.
    WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: string
    // Scoped JWT keys signing the workflow engine's task-create calls to Django, with the same
    // comma-separated rotation and fail-closed-when-empty semantics as the secret above.
    TASKS_CREATE_JWT_SECRET: string
    // Scoped JWT keys signing the workflow engine's run-scout calls to Django. Its own key, not
    // TASKS_CREATE_JWT_SECRET — see products/workflows/backend/service_jwt.py. Same
    // comma-separated rotation and fail-closed-when-empty semantics.
    WORKFLOW_SCOUT_RUN_JWT_SECRET: string
    // Scoped JWT keys signing the workflow engine's classify calls to Django. Its own key, for the same reason.
    WORKFLOW_CLASSIFY_JWT_SECRET: string
    // Scoped JWT keys signing the workflow engine's Replay Vision scan calls to Django. Its own key for the
    // same reason as the run-scout one, with the same rotation and fail-closed-when-empty semantics.
    WORKFLOW_VISION_REQUEST_JWT_SECRET: string
    // Scoped JWT keys signing the workflow engine's "Add to static cohort" calls to Django. Its own key, for the same reason.
    WORKFLOW_ADD_TO_STATIC_COHORT_JWT_SECRET: string
    // Scoped JWT keys signing the workflow engine's "Opt out of messages" calls to Django. Its own key, for the same reason.
    WORKFLOW_MESSAGE_OPT_OUT_JWT_SECRET: string
    WORKFLOW_SLACK_DM_TEAM_MEMBER_JWT_SECRET: string
    CYCLOTRON_NODE_RESCHEDULE_FLOOR_SECONDS: number
    CYCLOTRON_NODE_RESCHEDULE_WAKE_RATE_PER_SECOND: number
    CYCLOTRON_NODE_RESCHEDULE_MIN_WINDOW_SECONDS: number
    CYCLOTRON_NODE_RESCHEDULE_MAX_WINDOW_SECONDS: number
    CYCLOTRON_NODE_RESCHEDULE_CHUNK_SIZE: number
    CYCLOTRON_NODE_RESCHEDULE_MAX_CHUNKS_PER_CALL: number
    CYCLOTRON_NODE_RESCHEDULE_CHUNK_SLEEP_MS: number

    // Mark-and-sweep deletion of cohort_membership rows a completed reconcile run did not re-assert.
    // Two flags so a rolling restart never mixes sweeping pods with pods that write no versions:
    // version writes turn on first and off last, sweeping turns on last and off first. A pod that
    // writes without versions preserves a row's old stamp, which a sweeping pod then reads as stale.
    COHORT_MEMBERSHIP_VERSION_WRITES_ENABLED: boolean
    COHORT_MEMBERSHIP_SWEEP_ENABLED: boolean
    COHORT_MEMBERSHIP_SWEEP_INTERVAL_MS: number
    COHORT_MEMBERSHIP_SWEEP_BATCH_SIZE: number
    COHORT_MEMBERSHIP_SWEEP_CLAIM_TIMEOUT_MS: number
    COHORT_MEMBERSHIP_SWEEP_ABANDON_AFTER_DAYS: number

    // Email reputation evaluator (daily Temporal-scheduled bounce/complaint snapshots for workflows email)
}

export function getDefaultCdpConfig(): CdpConfig {
    return {
        ...getDefaultClickhouseConfig(),
        CDP_WATCHER_COST_ERROR: 100,
        CDP_WATCHER_HOG_COST_TIMING: 100,
        CDP_WATCHER_HOG_COST_TIMING_LOWER_MS: 50,
        CDP_WATCHER_HOG_COST_TIMING_UPPER_MS: 550,
        CDP_WATCHER_ASYNC_COST_TIMING: 20,
        CDP_WATCHER_ASYNC_COST_TIMING_LOWER_MS: 100,
        CDP_WATCHER_ASYNC_COST_TIMING_UPPER_MS: 5000,
        CDP_WATCHER_THRESHOLD_DEGRADED: 0.8,
        CDP_WATCHER_BUCKET_SIZE: 10000,
        CDP_WATCHER_TTL: 60 * 60 * 24,
        CDP_WATCHER_STATE_LOCK_TTL: 60,
        CDP_WATCHER_REFILL_RATE: 10,
        CDP_WATCHER_DISABLED_TEMPORARY_TTL: 60 * 10,
        CDP_WATCHER_DISABLED_TEMPORARY_MAX_COUNT: 3,
        CDP_WATCHER_AUTOMATICALLY_DISABLE_FUNCTIONS: isProdEnv() ? false : true,
        CDP_WATCHER_SEND_EVENTS: isProdEnv() ? false : true,
        CDP_WATCHER_OBSERVE_RESULTS_BUFFER_TIME_MS: 500,
        CDP_WATCHER_OBSERVE_RESULTS_BUFFER_MAX_RESULTS: 500,
        CDP_RATE_LIMITER_BUCKET_SIZE: 10_000,
        CDP_RATE_LIMITER_REFILL_RATE: 100,
        CDP_RATE_LIMITER_TTL: 60 * 60 * 24,
        CDP_HOG_FILTERS_TELEMETRY_TEAMS: '',
        CDP_MMDB_ENABLED: '',
        DISABLE_OPENTELEMETRY_TRACING: false,
        CDP_CYCLOTRON_JOB_QUEUE_CONSUMER_KIND: 'hog',
        CDP_CYCLOTRON_JOB_QUEUE_CONSUMER_MODE: 'kafka',
        CDP_CYCLOTRON_STRIP_PERSON_FROM_STATE_TEAMS: '',
        CDP_SEALED_STATE_KEYS: isDevEnv() || isTestEnv() ? '00feed0000feed0000feed0000feed00' : '',
        CDP_LINK_SIGNING_KEYS: '',

        CDP_LEGACY_EVENT_CONSUMER_GROUP_ID: 'clickhouse-plugin-server-async-onevent',
        CDP_LEGACY_EVENT_CONSUMER_TOPIC: KAFKA_EVENTS_JSON,
        CDP_LEGACY_EVENT_CONSUMER_INCLUDE_WEBHOOKS: false,
        CDP_LEGACY_EVENT_CONSUMER_PLUGINS_SKIP_BY_TEAM_HEADER: false,
        CDP_LEGACY_EVENT_CONSUMER_WEBHOOKS_SKIP_BY_TEAM_HEADER: false,

        CDP_EVENTS_CONSUMER_TOPIC: KAFKA_EVENTS_JSON,
        CDP_EVENTS_CONSUMER_GROUP_ID: 'cdp-processed-events-consumer',
        CDP_EVENTS_SKIP_UNMATCHED_EVENT_NAMES: false,
        CDP_EVENTS_ENQUEUE_RETRY_BUDGET_MS: 0,
        CDP_HOGFLOW_LOAD_ONLY_RUNNABLE: false,
        CDP_HOGFLOW_LOAD_WITHOUT_EMAIL_DESIGN: false,
        CDP_HOGFLOW_LOAD_WITHOUT_EMAIL_BODIES: false,
        CDP_HOGFLOW_SUBSCRIPTION_MATCHER_REALTIME_ONLY_EVENTS_TOPIC: '',
        CDP_SUBSCRIPTION_MATCHER_LOAD_ONLY_NEEDED: false,
        CDP_HOGFLOW_SUBSCRIPTION_MATCHER_EVENTS_COALESCE_MS: 0,
        CDP_HOGFLOW_SUBSCRIPTION_MATCHER_COMBINED_LOOKUP: false,
        CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PREPARED_LOOKUPS: false,

        CDP_CYCLOTRON_BATCH_DELAY_MS: 50,
        CDP_CYCLOTRON_BATCH_DELAY_MAX_MS: 0,
        CDP_CYCLOTRON_BOUNDED_POLLS: false,
        CDP_CYCLOTRON_BOUNDED_FAIR_DEQUEUE: false,
        CDP_CYCLOTRON_HEARTBEAT_INTERVAL_MS: 10000,
        CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE: 100,
        CDP_CYCLOTRON_INSERT_PARALLEL_BATCHES: true,
        CDP_CYCLOTRON_COMPRESS_VM_STATE: isProdEnv() ? false : true,
        CDP_CYCLOTRON_USE_BULK_COPY_JOB: isProdEnv() ? false : true,
        CDP_CYCLOTRON_COMPRESS_KAFKA_DATA: true,
        CDP_CYCLOTRON_BACKGROUND_DEPTH_CHECK: false,
        CDP_CYCLOTRON_RELEASE_WRITE_RETRY: false,
        CDP_CYCLOTRON_RELEASE_WRITE_RETRY_UNTIL_LIMIT_TEAMS: '',
        CDP_HOGFLOW_AWAITED_STEPS_ENABLED: isProdEnv() ? false : true,
        FEATURE_FLAGS_SERVICE_URL: 'http://localhost:3001',
        WORKFLOWS_SANDBOX_SENDER_ENABLED: false,
        SES_SANDBOX_CONFIGURATION_SET: '',
        SES_SANDBOX_TENANT_NAME: '',
        WORKFLOWS_SANDBOX_DAILY_TEAM_CAP: 0,
        WORKFLOWS_SANDBOX_DAILY_RECIPIENT_CAP: 0,
        WORKFLOWS_SANDBOX_CAPS_VALKEY_HOST: '',
        WORKFLOWS_SANDBOX_CAPS_VALKEY_PORT: 6379,
        WORKFLOWS_SANDBOX_CAPS_VALKEY_PASSWORD: '',
        WORKFLOWS_SANDBOX_CAPS_VALKEY_TLS: false,
        WORKFLOWS_SANDBOX_EMAIL_TEST_URL: '',
        WORKFLOWS_SANDBOX_EMAIL_TEST_JWT_SECRET: '',
        CDP_INTERNAL_LOGS_SOURCES: '',
        CDP_INTERNAL_EVENTS_CONSUMER_METADATA_BROKER_LIST: '',
        CDP_REDIS_HOST: '127.0.0.1',
        CDP_REDIS_PORT: 6379,
        CDP_REDIS_PASSWORD: '',
        CDP_REDIS_READER_HOST: '',
        CDP_REDIS_READER_PORT: 6379,

        // Points at the `valkey-cluster` compose service, which publishes on 6390 to stay
        // clear of the 6379 the primary CDP Redis already uses.
        CDP_VALKEY_HOST: isTestEnv() || isDevEnv() ? '127.0.0.1' : '',
        CDP_VALKEY_PORT: isTestEnv() || isDevEnv() ? 6390 : 6379,
        CDP_VALKEY_PASSWORD: '',
        CDP_VALKEY_READER_HOST: '',
        CDP_VALKEY_READER_PORT: 6379,
        CDP_VALKEY_TLS: false,
        CDP_VALKEY_READ_FEATURES: '',
        CDP_DEACTIVATED_ORGANIZATIONS_MODE: 'off',
        CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS: '5000',
        CDP_BATCH_QUARANTINE_MODE: 'off',
        CDP_BATCH_QUARANTINE_MAX_ATTEMPTS: 3,
        CDP_BATCH_QUARANTINE_KEY_TTL_SECONDS: 60 * 60,
        CDP_BATCH_QUARANTINE_VALKEY_TIMEOUT_MS: 500,
        CDP_BATCH_QUARANTINE_MAX_FLAGGED_PARTITIONS: 32,
        CDP_QUARANTINE_ESCALATION_THRESHOLD: 3,
        CDP_QUARANTINE_ESCALATION_WINDOW_SECONDS: 60 * 60,

        // Dev points at the compose stack's Valkey (same instance as CDP_VALKEY) so the SES gate,
        // per-workflow email rate limits, and the MX-validation cache are exercisable locally.
        SES_RATE_LIMITER_VALKEY_HOST: isDevEnv() ? '127.0.0.1' : '',
        SES_RATE_LIMITER_VALKEY_PORT: isDevEnv() ? 6390 : 6379,
        SES_RATE_LIMITER_VALKEY_PASSWORD: '',
        SES_RATE_LIMITER_VALKEY_TLS: false,

        CDP_FREQUENCY_CAP_VALKEY_HOST: isTestEnv() || isDevEnv() ? '127.0.0.1' : '',
        CDP_FREQUENCY_CAP_VALKEY_PORT: isTestEnv() || isDevEnv() ? 6390 : 6379,
        CDP_FREQUENCY_CAP_VALKEY_PASSWORD: '',
        CDP_FREQUENCY_CAP_VALKEY_TLS: false,

        CDP_EMAIL_ATTACHMENTS_VALKEY_HOST: isTestEnv() || isDevEnv() ? '127.0.0.1' : '',
        CDP_EMAIL_ATTACHMENTS_VALKEY_PORT: isTestEnv() || isDevEnv() ? 6390 : 6379,
        CDP_EMAIL_ATTACHMENTS_VALKEY_PASSWORD: '',
        CDP_EMAIL_ATTACHMENTS_VALKEY_TLS: false,

        CDP_SES_RATE_LIMIT_REFILL_PER_SECOND: 100,
        CDP_SES_RATE_LIMIT_CAPACITY: 50,
        CDP_SES_RATE_LIMIT_THROTTLED_POLL_DELAY_MS: 250,
        CDP_SES_RATE_LIMIT_CHARGE_COPIES: false,
        CDP_SES_RATE_LIMIT_METER_TEST_SENDS: false,

        CDP_EVENT_PROCESSOR_EXECUTE_FIRST_STEP: true,
        CDP_GOOGLE_ADWORDS_DEVELOPER_TOKEN: '',
        CDP_FETCH_RETRIES: 3,
        CDP_FETCH_BACKOFF_BASE_MS: 1000,
        CDP_FETCH_BACKOFF_MAX_MS: 30000,
        CDP_OVERFLOW_QUEUE_ENABLED: false,
        HOG_FUNCTION_MONITORING_APP_METRICS_TOPIC: KAFKA_APP_METRICS_2,
        HOG_FUNCTION_MONITORING_APP_METRICS_PRODUCER: WARPSTREAM_INGESTION_PRODUCER,
        HOG_FUNCTION_MONITORING_LOG_ENTRIES_TOPIC: KAFKA_LOG_ENTRIES,
        HOG_FUNCTION_MONITORING_LOG_ENTRIES_PRODUCER: WARPSTREAM_INGESTION_PRODUCER,
        HOG_INVOCATION_RESULTS_TOPIC: KAFKA_HOG_INVOCATION_RESULTS,
        // Cyclotron Warpstream cluster — ClickHouse consumes hog_invocation_results
        // from the warpstream_cyclotron named collection, so the producer must
        // target the same cluster.
        HOG_INVOCATION_RESULTS_PRODUCER: WARPSTREAM_CYCLOTRON_PRODUCER,
        // Off by default — flip to true once the table is migrated and we want to start writing.
        // Per-team rollout still happens at the call site.
        HOG_INVOCATION_RESULTS_ENABLED: isDevEnv() ? true : false,
        MESSAGE_ASSETS_TOPIC: KAFKA_MESSAGE_ASSETS,
        // Same cyclotron Warpstream cluster as hog_invocation_results — ClickHouse
        // consumes message_assets from the warpstream_cyclotron named collection.
        MESSAGE_ASSETS_PRODUCER: WARPSTREAM_CYCLOTRON_PRODUCER,
        EMAIL_STATUS_TOPIC: KAFKA_EMAIL_STATUS,
        // ClickHouse consumes email_status from the warpstream_cyclotron named collection.
        EMAIL_STATUS_PRODUCER: WARPSTREAM_CYCLOTRON_PRODUCER,
        // Off by default in production, so that writes start only once the email_status table exists.
        EMAIL_STATUS_ENABLED: isDevEnv() || isTestEnv(),
        // Hard cap on rows a single rerun wrapper job will drain. Mirrors the
        // Django serializer's HOG_INVOCATION_RERUN_MAX_COUNT (same env var).
        HOG_INVOCATION_RERUN_MAX_COUNT: 10000,
        CDP_API_TEST_INVOCATIONS_DISABLED: false,
        CDP_RERUN_RUN_START_PAGING_TEAMS: '',
        // Small by default — rerun jobs are heavy (a full ClickHouse query per
        // page), so a replica drains one wrapper job at a time unless tuned up.
        CDP_RERUN_WORKER_BATCH_SIZE: 1,
        CDP_WAREHOUSE_SOURCE_WEBHOOKS_TOPIC: KAFKA_WAREHOUSE_SOURCE_WEBHOOKS,
        CDP_WAREHOUSE_SOURCE_WEBHOOKS_PRODUCER: WAREHOUSE_PRODUCER,
        CDP_HOG_BYTECODE_SIGNATURE_MODE: 'metric',
        // The dev/test value must match Django's default (posthog/settings/data_stores.py).
        HOG_BYTECODE_SIGNING_KEYS: isDevEnv() || isTestEnv() ? 'local-dev-hog-bytecode-signing-key' : '',
        CDP_DLQ_ENABLED: false,
        CDP_DLQ_BATCH_FAIL_RATIO: 0.1,
        CDP_EVENTS_DLQ_TOPIC: KAFKA_CDP_EVENTS_DLQ,
        // Same cyclotron Warpstream cluster as every other CDP topic — the replay worker
        // consumes from there, and no ClickHouse table reads these topics.
        CDP_EVENTS_DLQ_PRODUCER: WARPSTREAM_CYCLOTRON_PRODUCER,
        CDP_SES_WEBHOOKS_TOPIC: KAFKA_CDP_SES_WEBHOOKS,
        CDP_SES_WEBHOOKS_PRODUCER: WARPSTREAM_CYCLOTRON_PRODUCER,
        CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC: KAFKA_CDP_INTAKE_TRANSACTIONAL_EMAIL,
        CDP_INTAKE_WORKFLOW_WEBHOOK_TOPIC: KAFKA_CDP_INTAKE_WORKFLOW_WEBHOOK,
        CDP_INTAKE_DLQ_TOPIC: KAFKA_CDP_INTAKE_DLQ,
        CDP_INTAKE_DLQ_DRAIN: false,
        CDP_INTAKE_PREFER_LEADER_READS: false,
        CDP_INTAKE_DLQ_PRODUCER: MSK_CDP_INTAKE_PRODUCER,
        CDP_TRANSACTIONAL_EMAIL_BATCH_MAX_REQUESTS: 8,
        CDP_INTAKE_MSK_PRODUCER: MSK_CDP_INTAKE_PRODUCER,
        CDP_DLQ_REPLAY_TOPIC: KAFKA_CDP_EVENTS_DLQ,

        CDP_EMAIL_TRACKING_URL: 'http://localhost:8010',

        // Cyclotron
        CYCLOTRON_SHARD_DEPTH_LIMIT: 1000000,
        CYCLOTRON_NODE_DATABASE_URL: isTestEnv()
            ? 'postgres://posthog:posthog@localhost:5432/test_cyclotron_node'
            : isDevEnv()
              ? 'postgres://posthog:posthog@localhost:5432/cyclotron_node'
              : undefined,

        // SES
        SES_ENDPOINT: isTestEnv() || isDevEnv() ? 'http://localhost:4566' : '',
        SES_ACCESS_KEY_ID: isTestEnv() || isDevEnv() ? 'test' : '',
        SES_SECRET_ACCESS_KEY: isTestEnv() || isDevEnv() ? 'test' : '',
        SES_REGION: isTestEnv() || isDevEnv() ? 'us-east-1' : '',
        SES_TRACKED_CONFIGURATION_SET: 'posthog-messaging',
        SES_UNTRACKED_CONFIGURATION_SET: 'posthog-messaging-untracked',
        SES_ALLOWED_SNS_TOPIC_ARNS: '',
        SES_SANDBOX_ALLOWED_SNS_TOPIC_ARNS: '',
        SES_SANDBOX_FROM_ADDRESS: '',
        EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD: 5,
        EMAIL_SUPPRESSION_GLOBAL_HARD_BOUNCE_ENFORCE: false,

        // Ships dark: tiers are computed and stored first, then observed in shadow mode, and only
        // then enforced. Match the defaults in posthog/settings/web.py.
        EMAIL_TEAM_SENDING_CAP_MODE: 'off',
        EMAIL_TEAM_SENDING_CAP_DAILY_BY_TIER: '100,1000,3000,10000,30000,100000,300000,1000000',
        CDP_EMAIL_UTM_LINK_SCANNER_TEAMS: '',
        CDP_EMAIL_WORKFLOW_RUN_LINK_TAG_TEAMS: '',
        CDP_EMAIL_TEMPLATE_TAGS_TEAMS: '',
        CDP_EMAIL_TEXT_PART_TEAMS: '',
        CDP_EMAIL_FLUID_COLUMNS_TEAMS: '*',
        CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS: '',
        CDP_EMAIL_ATTACHMENTS_S3_BUCKET: isDevEnv() || isTestEnv() ? 'email-attachments' : '',
        CDP_EMAIL_ATTACHMENTS_S3_REGION: 'us-east-1',
        CDP_EMAIL_ATTACHMENTS_S3_PREFIX: 'attachments',
        CDP_EMAIL_ATTACHMENTS_S3_ENDPOINT: isDevEnv() || isTestEnv() ? 'http://localhost:19000' : '',
        CDP_EMAIL_ATTACHMENTS_S3_PUBLIC_ENDPOINT: '',
        CDP_EMAIL_ATTACHMENTS_S3_ACCESS_KEY_ID: isDevEnv() || isTestEnv() ? 'object_storage_root_user' : '',
        CDP_EMAIL_ATTACHMENTS_S3_SECRET_ACCESS_KEY: isDevEnv() || isTestEnv() ? 'object_storage_root_password' : '',
        CDP_EMAIL_ATTACHMENTS_S3_TIMEOUT_MS: 10_000,
        CDP_EMAIL_ATTACHMENTS_MAX_IN_FLIGHT: 4,
        CDP_EMAIL_ATTACHMENTS_MEMORY_BUDGET_FRACTION: 0.5,
        CDP_EMAIL_ATTACHMENTS_TEAMS: '',
        CDP_EMAIL_CALLER_FIELDS_TEAMS: '',
        CDP_EMAIL_ATTACHMENTS_UPLOAD_MAX_BYTES_PER_TEAM_DAY: 50_000_000_000,
        CDP_EMAIL_SOFT_BOUNCE_EVENT_TIME_TEAMS: '',

        // Destination migration diffing
        DESTINATION_MIGRATION_DIFFING_ENABLED: false,

        // Fallback cap used only when a batch-resolve API caller does not pass max_audience_size.
        // Django's batch-job model always passes get_hogflow_batch_trigger_limit(team_id), so
        // production batches use the per-team value from settings; this is only a safety net for
        // direct callers (tests, admin tools). Match the fleet-wide default in settings.web.py.
        CDP_BATCH_WORKFLOW_MAX_AUDIENCE_SIZE: 500000,

        // Cyclotron Node
        CYCLOTRON_NODE_MAX_CONNECTIONS: 10,
        CYCLOTRON_NODE_IDLE_TIMEOUT_MS: 30000,
        CYCLOTRON_NODE_JANITOR_CLEANUP_BATCH_SIZE: 10000,
        CYCLOTRON_NODE_JANITOR_CLEANUP_INTERVAL_MS: 10000,
        CYCLOTRON_NODE_JANITOR_STALL_TIMEOUT_MS: 30000,
        CYCLOTRON_NODE_JANITOR_MAX_TOUCH_COUNT: 3,
        CYCLOTRON_NODE_JANITOR_CLEANUP_GRACE_MS: 10000,
        CYCLOTRON_NODE_POISON_PILL_RECOVERY_ENABLED: true,
        CYCLOTRON_NODE_JANITOR_STALL_BACKOFF_BASE_MS: 60000,
        CYCLOTRON_NODE_JANITOR_STALL_BACKOFF_MAX_MS: 600000,
        // Floor > the hog flow cache's worst-case staleness (~6 min), so swept jobs
        // always wake against post-edit config. Rate sized well under hogflow worker
        // steady-state throughput: the past incident class here is an instantaneous
        // mass wake, so wakes are trickled (500k parked @ 200/s ≈ 42 min spread).
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        WORKFLOWS_RESCHEDULE_JWT_SECRET: isTestEnv() || isDevEnv() ? 'local-dev-workflows-reschedule-jwt' : '',
        // Dev default must equal Django's CONVERSATIONS_TICKETS_JWT_SECRETS default so local
        // end-to-end works; empty in prod until provisioned (worker then stays on legacy auth).
        CONVERSATIONS_TICKETS_JWT_SECRET: isTestEnv() || isDevEnv() ? 'local-dev-conversations-tickets-jwt' : '',
        // Dev/test default must match Django's CUSTOMER_ANALYTICS_ACCOUNTS_JWT_SECRETS so local calls work.
        // When empty, account actions use legacy auth. Customer task creation fails closed without a fallback.
        CUSTOMER_ANALYTICS_ACCOUNTS_JWT_SECRET:
            isTestEnv() || isDevEnv() ? 'local-dev-customer-analytics-accounts-jwt' : '',
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        WORKFLOWS_CANCEL_JWT_SECRET: isTestEnv() || isDevEnv() ? 'local-dev-workflows-cancel-jwt' : '',
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        WORKFLOWS_STEP_RESUME_JWT_SECRET: isTestEnv() || isDevEnv() ? 'local-dev-workflows-step-resume-jwt' : '',
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        CDP_LIQUID_VALIDATE_JWT_SECRET:
            (isTestEnv() || isDevEnv()) && !isHostedCloud() ? 'local-dev-cdp-liquid-validate-jwt' : '',
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET:
            isTestEnv() || isDevEnv() ? 'local-dev-workflows-transactional-email-jwt' : '',
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        TASKS_CREATE_JWT_SECRET: isTestEnv() || isDevEnv() ? 'local-dev-tasks-create-jwt' : '',
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        WORKFLOW_SCOUT_RUN_JWT_SECRET: isTestEnv() || isDevEnv() ? 'local-dev-workflow-scout-run-jwt' : '',
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        WORKFLOW_CLASSIFY_JWT_SECRET: isTestEnv() || isDevEnv() ? 'local-dev-workflow-classify-jwt' : '',
        WORKFLOW_VISION_REQUEST_JWT_SECRET: isTestEnv() || isDevEnv() ? 'local-dev-workflow-vision-request-jwt' : '',
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        WORKFLOW_ADD_TO_STATIC_COHORT_JWT_SECRET:
            isTestEnv() || isDevEnv() ? 'local-dev-workflow-add-to-static-cohort-jwt' : '',
        // Dev/test default must match Django's (posthog/settings/data_stores.py).
        WORKFLOW_MESSAGE_OPT_OUT_JWT_SECRET: isTestEnv() || isDevEnv() ? 'local-dev-workflow-message-opt-out-jwt' : '',
        WORKFLOW_SLACK_DM_TEAM_MEMBER_JWT_SECRET:
            isTestEnv() || isDevEnv() ? 'local-dev-workflow-slack-dm-team-member-jwt' : '',
        CYCLOTRON_NODE_RESCHEDULE_FLOOR_SECONDS: 600,
        CYCLOTRON_NODE_RESCHEDULE_WAKE_RATE_PER_SECOND: 200,
        CYCLOTRON_NODE_RESCHEDULE_MIN_WINDOW_SECONDS: 300,
        CYCLOTRON_NODE_RESCHEDULE_MAX_WINDOW_SECONDS: 14400,
        CYCLOTRON_NODE_RESCHEDULE_CHUNK_SIZE: 5000,
        CYCLOTRON_NODE_RESCHEDULE_MAX_CHUNKS_PER_CALL: 20,
        CYCLOTRON_NODE_RESCHEDULE_CHUNK_SLEEP_MS: 100,

        // Stays off until the schema migrations have applied; a pod reaching an unmigrated
        // database must degrade to the pre-sweep write shape, not crash on a missing column.
        COHORT_MEMBERSHIP_VERSION_WRITES_ENABLED: false,
        // Stays off until the processor writes membership to the live topic and the whole fleet
        // persists row versions. Sweeping before either would delete rows nothing re-asserts.
        //
        // The cohort stream pipeline (cohort-stream-processor and its topics, including the
        // marker topic) is deployed US-only, like the rest of the cohort streaming system. This
        // flag follows that scoping: environments without the pipeline keep it off, and the
        // marker topic must never be created just to let the flag turn on — with no processor
        // producing markers there, the sweeper would idle forever. start() fails fast when the
        // flag is set and the marker topic does not exist.
        COHORT_MEMBERSHIP_SWEEP_ENABLED: false,
        COHORT_MEMBERSHIP_SWEEP_INTERVAL_MS: 60000,
        COHORT_MEMBERSHIP_SWEEP_BATCH_SIZE: 1000,
        COHORT_MEMBERSHIP_SWEEP_CLAIM_TIMEOUT_MS: 300000,
        COHORT_MEMBERSHIP_SWEEP_ABANDON_AFTER_DAYS: 3,
    }
}
