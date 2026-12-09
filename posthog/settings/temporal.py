import os
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from posthog.settings.access import SECRET_KEY
from posthog.settings.base_variables import CLOUD_DEPLOYMENT, DEBUG, IN_EVAL_TESTING, TEST
from posthog.settings.utils import get_from_env, get_list, str_to_bool


def _get_from_env_unless_test(key: str, default: Any, **kwargs: Any) -> Any:
    if TEST and not IN_EVAL_TESTING:
        return default
    return get_from_env(key, default, **kwargs)


TEMPORAL_NAMESPACE: str = os.getenv("TEMPORAL_NAMESPACE", "default")
TEMPORAL_HOST: str = os.getenv("TEMPORAL_HOST", "temporal")
TEMPORAL_UI_HOST: str = os.getenv("TEMPORAL_UI_HOST", "http://localhost:8081" if DEBUG else "https://cloud.temporal.io")
TEMPORAL_PORT: str = os.getenv("TEMPORAL_PORT", "7233")
TEMPORAL_CLIENT_ROOT_CA: str | None = os.getenv("TEMPORAL_CLIENT_ROOT_CA", None)
TEMPORAL_CLIENT_CERT: str | None = os.getenv("TEMPORAL_CLIENT_CERT", None)
TEMPORAL_CLIENT_KEY: str | None = os.getenv("TEMPORAL_CLIENT_KEY", None)
TEMPORAL_WORKFLOW_MAX_ATTEMPTS: str = os.getenv("TEMPORAL_WORKFLOW_MAX_ATTEMPTS", "3")
TEMPORAL_USE_PYDANTIC_CONVERTER: bool = get_from_env("TEMPORAL_USE_PYDANTIC_CONVERTER", False, type_cast=str_to_bool)
# Each heartbeat that reaches Temporal Cloud is a billed action.
TEMPORAL_MAX_HEARTBEAT_THROTTLE_SECONDS: float = get_from_env(
    "TEMPORAL_MAX_HEARTBEAT_THROTTLE_SECONDS", 5.0, type_cast=float
)

TEMPORAL_SECRET_KEY: str = os.getenv("TEMPORAL_SECRET_KEY", SECRET_KEY)
TEMPORAL_FALLBACK_SECRET_KEYS: list[str] = get_list(os.getenv("TEMPORAL_FALLBACK_SECRET_KEYS", "")) or [SECRET_KEY]


GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS: int | None = get_from_env(
    "GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS", None, optional=True, type_cast=int
)
# After SIGTERM plus the grace, the worker exits when every activity that still runs is one the
# Temporal server already closed (timed out, and retried on another worker if attempts remain).
# Off by default: without it, such an activity holds the worker for the full graceful shutdown timeout.
TEMPORAL_WORKER_ZOMBIE_EXIT_ENABLED: bool = get_from_env(
    "TEMPORAL_WORKER_ZOMBIE_EXIT_ENABLED", False, type_cast=str_to_bool
)
TEMPORAL_WORKER_ZOMBIE_EXIT_GRACE_SECONDS: float = get_from_env(
    "TEMPORAL_WORKER_ZOMBIE_EXIT_GRACE_SECONDS", 180.0, type_cast=float
)
TEMPORAL_ORGANIZATION_ADMISSION_MODE: str = get_from_env("TEMPORAL_ORGANIZATION_ADMISSION_MODE", "off")
MAX_CONCURRENT_WORKFLOW_TASKS: int | None = get_from_env(
    "MAX_CONCURRENT_WORKFLOW_TASKS", None, optional=True, type_cast=int
)
MAX_CONCURRENT_ACTIVITIES: int | None = get_from_env("MAX_CONCURRENT_ACTIVITIES", None, optional=True, type_cast=int)
# "workflows" or "activities" makes the worker poll only that half of its task queue, so that a second
# deployment on the same queue can serve the other half. Workflow tasks then do not compete with
# CPU-heavy activities for the GIL. "all", the default, polls both.
TEMPORAL_WORKER_ROLE: str = get_from_env("TEMPORAL_WORKER_ROLE", "all")
# Caps the @asyncify pool. An asyncify thread can hold a Django connection for its whole call, so the
# pool is a pgbouncer client-connection multiplier: worker replicas x pool size must stay under the
# pooler's max_client_conn at its minimum replica count. Raise only with that arithmetic redone.
ASYNCIFY_MAX_WORKERS: int = get_from_env("ASYNCIFY_MAX_WORKERS", 32, type_cast=int)
TEMPORAL_TARGET_MEMORY_USAGE: float | None = get_from_env(
    "TEMPORAL_TARGET_MEMORY_USAGE", None, optional=True, type_cast=float
)
TEMPORAL_TARGET_CPU_USAGE: float | None = get_from_env(
    "TEMPORAL_TARGET_CPU_USAGE", None, optional=True, type_cast=float
)
TEMPORAL_ACTIVITY_RAMP_THROTTLE_MS: int | None = get_from_env(
    "TEMPORAL_ACTIVITY_RAMP_THROTTLE_MS", None, optional=True, type_cast=int
)

# Opt-in task poller autoscaling. A MAX turns it on for that task type, and the SDK default
# (5 pollers) applies when unset. Fixed poller counts leave a small worker fleet short of pollers.
TEMPORAL_ACTIVITY_POLLER_AUTOSCALING_MIN: int | None = get_from_env(
    "TEMPORAL_ACTIVITY_POLLER_AUTOSCALING_MIN", None, optional=True, type_cast=int
)
TEMPORAL_ACTIVITY_POLLER_AUTOSCALING_MAX: int | None = get_from_env(
    "TEMPORAL_ACTIVITY_POLLER_AUTOSCALING_MAX", None, optional=True, type_cast=int
)
TEMPORAL_WORKFLOW_POLLER_AUTOSCALING_MIN: int | None = get_from_env(
    "TEMPORAL_WORKFLOW_POLLER_AUTOSCALING_MIN", None, optional=True, type_cast=int
)
TEMPORAL_WORKFLOW_POLLER_AUTOSCALING_MAX: int | None = get_from_env(
    "TEMPORAL_WORKFLOW_POLLER_AUTOSCALING_MAX", None, optional=True, type_cast=int
)

# A worker that runs data warehouse syncs imports every source's vendor SDK when it starts. When
# false, it imports only the sources that this instance has, which suits a host with little memory.
TEMPORAL_PRELOAD_ALL_DATA_IMPORT_SOURCES: bool = get_from_env(
    "TEMPORAL_PRELOAD_ALL_DATA_IMPORT_SOURCES", True, type_cast=str_to_bool
)

TEMPORAL_HEALTH_PORT: int | None = get_from_env("TEMPORAL_HEALTH_PORT", None, optional=True, type_cast=int)
TEMPORAL_HEALTH_MAX_IDLE_SECONDS: float | None = get_from_env(
    "TEMPORAL_HEALTH_MAX_IDLE_SECONDS", None, optional=True, type_cast=float
)
TEMPORAL_COMBINED_METRICS_SERVER_ENABLED: bool = get_from_env(
    "TEMPORAL_COMBINED_METRICS_SERVER_ENABLED", True, type_cast=str_to_bool
)

# PostHog project where Temporal worker logs are ingested, used to build logs links
# in Temporal UI workflow details. Set to 0 to disable the links.
TEMPORAL_LOGS_PROJECT_ID: int = get_from_env("TEMPORAL_LOGS_PROJECT_ID", 1, type_cast=int)

TEMPORAL_LOG_LEVEL: str = os.getenv("TEMPORAL_LOG_LEVEL", "INFO")
TEMPORAL_OTEL_PLUGIN_ENABLED: bool = get_from_env("TEMPORAL_OTEL_PLUGIN_ENABLED", False, type_cast=str_to_bool)
TEMPORAL_OTEL_LIBRARIES_TO_INSTRUMENT: list[str] = get_list(os.getenv("TEMPORAL_OTEL_LIBRARIES_TO_INSTRUMENT", ""))

TASK_RUN_STREAM_GENERATION_ROTATION_ENABLED: bool = get_from_env(
    "TASK_RUN_STREAM_GENERATION_ROTATION_ENABLED", False, type_cast=str_to_bool
)

SANDBOX_PROVIDER: str | None = _get_from_env_unless_test(
    "SANDBOX_PROVIDER", None, optional=True
)  # When not set: defaults to "modal"
SANDBOX_API_URL: str | None = _get_from_env_unless_test("SANDBOX_API_URL", None, optional=True)
AGENT_EGRESS_PROBE_CONFIG_DIR: str = get_from_env("AGENT_EGRESS_PROBE_CONFIG_DIR", "")
AGENT_EGRESS_STAGING_PROBE_RUN_ID: str = get_from_env("AGENT_EGRESS_STAGING_PROBE_RUN_ID", "")
AGENT_EGRESS_OBSERVATION_CONFIG: str = get_from_env("AGENT_EGRESS_OBSERVATION_CONFIG", "")
AGENT_EGRESS_ENROLLMENT_CONFIG: str = get_from_env("AGENT_EGRESS_ENROLLMENT_CONFIG", "")
# Hogland (Firecracker microVM sandbox service) control plane. Deliberately not
# SANDBOX_*-prefixed: agentsh folds SANDBOX_* URL settings into the in-box egress
# allowlist, and the box never needs to reach the hogland control plane.
HOGLAND_API_URL: str | None = get_from_env("HOGLAND_API_URL", None, optional=True)
HOGLAND_API_TOKEN: str | None = get_from_env("HOGLAND_API_TOKEN", None, optional=True)
# Projected ServiceAccount token file (rotating JWT). When set and readable it wins
# over the static HOGLAND_API_TOKEN, which stays as a local-dev/bake-only fallback.
HOGLAND_API_TOKEN_FILE: str | None = get_from_env("HOGLAND_API_TOKEN_FILE", None, optional=True)
# SANDBOX_AI_GATEWAY_PRODUCTS names the ai_product values the worker mints tokens for. A gateway-billed
# run whose product is unlisted, or with either setting unset, fails with gateway_token_unavailable.
SANDBOX_AI_GATEWAY_URL: str | None = _get_from_env_unless_test("SANDBOX_AI_GATEWAY_URL", None, optional=True)
SANDBOX_AI_GATEWAY_WORKER_URL: str | None = _get_from_env_unless_test(
    "SANDBOX_AI_GATEWAY_WORKER_URL", None, optional=True
)
SANDBOX_AI_GATEWAY_PRODUCTS: str | None = _get_from_env_unless_test("SANDBOX_AI_GATEWAY_PRODUCTS", None, optional=True)
# Gateway credential (phs_) the worker uses to mint per-run phe_ scoped tokens for
# gateway-routed sandbox runs. Unset: runs fail at provisioning like an unset URL above.
SANDBOX_AI_GATEWAY_MINT_KEY: str | None = _get_from_env_unless_test("SANDBOX_AI_GATEWAY_MINT_KEY", None, optional=True)
# Per-run spend cap and token lifetime for minted scoped tokens. The cap bounds one
# runaway run; the daily bound per team is cap x the scheduler's runs-per-day limit.
# The cap must fit a run's real spend plus its in-flight admission holds: a cap near
# typical spend ends runs after the work is written and before it is committed.
# TTL 0 (the default) derives the run-duration cap that applies to the token's own product,
# plus 1h, so a capped run never outlives its token; a positive value overrides.
SANDBOX_AI_GATEWAY_TOKEN_CAP_USD: str = _get_from_env_unless_test("SANDBOX_AI_GATEWAY_TOKEN_CAP_USD", "10")
# Per-team per-run cap overrides as a JSON object of team id to dollars, e.g. {"2": "10"}.
SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES: str = _get_from_env_unless_test(
    "SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES", ""
)
# Per-product per-run cap overrides as a JSON object of ai_product to dollars. A product
# entry beats the team override and the default: run cost tracks the kind of work, and
# implementation runs regularly outspend every other stage. Each interactive cap and the
# workflows cap clear their observed ceiling with room for the holds, because nothing
# retries behind a cap that binds mid-run. Suggestion runs stay on the default. A PostHog
# Desktop cloud run has no duration cap, so its cap only bounds a runaway run.
SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_DEFAULTS: dict[str, str] = {
    "background_agents": "50",
    "autoresearch": "50",
    "signals_scout": "30",
    "signals_implementation": "20",
    "signals_inbox": "75",
    "signals_chat": "30",
    "slack_app": "75",
    "workflows": "75",
    "posthog_ai": "75",
    "posthog_code": "500",
}
# A JSON object merged onto the defaults per product. Malformed JSON is captured at mint and
# leaves the defaults in force.
SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES: str = _get_from_env_unless_test(
    "SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES", ""
)
SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS: int = _get_from_env_unless_test(
    "SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS", 0, type_cast=int
)
GATEWAY_COMPUTE_DEBIT_ENABLED: bool = get_from_env("GATEWAY_COMPUTE_DEBIT_ENABLED", False, type_cast=str_to_bool)
GATEWAY_COMPUTE_SETTLE_SINCE: str | None = get_from_env("GATEWAY_COMPUTE_SETTLE_SINCE", None, optional=True)
GATEWAY_COMPUTE_BILLABLE_SINCE: str | None = get_from_env("GATEWAY_COMPUTE_BILLABLE_SINCE", None, optional=True)
SANDBOX_MCP_URL: str | None = _get_from_env_unless_test("SANDBOX_MCP_URL", None, optional=True)

# OTLP destinations for agent-server run telemetry (PostHog Logs/APM).
# Full ingest URLs (e.g. https://us.i.posthog.com/i/v1/logs and .../i/v1/traces)
# plus the project API key of the telemetry project. Telemetry stays off unless
# URL + token are set; the traces URL additionally enables APM spans.
SANDBOX_AGENT_OTEL_LOGS_URL: str | None = _get_from_env_unless_test("SANDBOX_AGENT_OTEL_LOGS_URL", None, optional=True)
SANDBOX_AGENT_OTEL_LOGS_TOKEN: str | None = _get_from_env_unless_test(
    "SANDBOX_AGENT_OTEL_LOGS_TOKEN", None, optional=True
)
SANDBOX_AGENT_OTEL_TRACES_URL: str | None = _get_from_env_unless_test(
    "SANDBOX_AGENT_OTEL_TRACES_URL", None, optional=True
)

# client_id of the OAuthApplication used to mint the access token the PostHog setup wizard
# uses when it runs inside a task sandbox (the "run the wizard in the cloud" onboarding path).
# It must be the wizard's own app so the LLM gateway authorizes the token like a normal wizard
# run and the token carries the wizard's scope ceiling. Empty disables cloud wizard runs.
WIZARD_CLOUD_RUN_OAUTH_CLIENT_ID: str = get_from_env("WIZARD_CLOUD_RUN_OAUTH_CLIENT_ID", "")
LOCAL_WIZARD_ROOT: str | None = get_from_env("LOCAL_WIZARD_ROOT", None, optional=True)

# When True, cloud-to-cloud resume can create legacy Modal filesystem snapshots
# at end-of-run. Modal filesystem image storage is not EU-compliant, so this is
# forced off in EU. Directory snapshots are controlled separately by feature flag
# and may still be created when this setting is False.
TASKS_USE_MODAL_RESUME_SNAPSHOTS: bool = get_from_env(
    "TASKS_USE_MODAL_RESUME_SNAPSHOTS",
    CLOUD_DEPLOYMENT != "EU",
    type_cast=str_to_bool,
)

TASKS_COMPUTE_QUOTA_ENFORCEMENT_ENABLED: bool = get_from_env(
    "TASKS_COMPUTE_QUOTA_ENFORCEMENT_ENABLED",
    False,
    type_cast=str_to_bool,
)

# Task origins whose sandbox compute bills into `ai_credits`, e.g. "posthog_ai,slack". PostHog Desktop's are ignored.
AI_CREDITS_COMPUTE_BILLED_ORIGINS: list[str] = get_list(os.getenv("AI_CREDITS_COMPUTE_BILLED_ORIGINS", ""))

TASKS_SANDBOX_MEMORY_WATCHDOG_ENABLED: bool = get_from_env(
    "TASKS_SANDBOX_MEMORY_WATCHDOG_ENABLED",
    True,
    type_cast=str_to_bool,
)

TASKS_SANDBOX_PERSISTENT_FILESYSTEM_ENABLED: bool = get_from_env(
    "TASKS_SANDBOX_PERSISTENT_FILESYSTEM_ENABLED",
    False,
    type_cast=str_to_bool,
)

# process_task continue_as_new history threshold; 0 relies on Temporal's is_continue_as_new_suggested().
TASKS_CONTINUE_AS_NEW_HISTORY_THRESHOLD: int = get_from_env(
    "TASKS_CONTINUE_AS_NEW_HISTORY_THRESHOLD", 4000, type_cast=int
)

# Override the process_task workflow's inactivity timeout (default 2 hours).
# Set this to e.g. 30 for local testing of the shutdown / resume flow. When
# set, the CI-follow-up floor is also bypassed so the timer actually fires
# fast.
TASKS_INACTIVITY_TIMEOUT_SECONDS: int = get_from_env("TASKS_INACTIVITY_TIMEOUT_SECONDS", 0, type_cast=int)

# Hard wall-clock cap on a process_task run, measured from the start of the
# continue_as_new chain and never reset by heartbeats, so it bounds total run time even
# while a wedged agent keeps heartbeating. Interactive sessions are exempt at the call
# site. Set low (e.g. 60) for local testing; 0 or negative disables the cap entirely,
# matching TASKS_INACTIVITY_TIMEOUT_SECONDS above.
TASKS_MAX_RUN_DURATION_SECONDS: int = get_from_env("TASKS_MAX_RUN_DURATION_SECONDS", 3 * 60 * 60, type_cast=int)

# Wall-clock cap for *interactive* signals-origin runs (Inbox "Create PR" / "Discuss", scout
# chat), which are exempt from TASKS_MAX_RUN_DURATION_SECONDS above. Their inference is unbilled,
# so without this their only time bound is the heartbeat-reset inactivity timer. Defaults to the
# sandbox TTL: it never ends a conversation the sandbox wouldn't have ended anyway, but it does
# bound snapshot-resume chains and wedged-but-heartbeating agents. 0 or negative disables.
TASKS_INTERACTIVE_SIGNALS_MAX_RUN_DURATION_SECONDS: int = get_from_env(
    "TASKS_INTERACTIVE_SIGNALS_MAX_RUN_DURATION_SECONDS", 6 * 60 * 60, type_cast=int
)

# Override the delay before the first in-sandbox credential refresh (default 20
# minutes). Set this low (e.g. 30) for local testing so the refresh loop fires
# quickly instead of waiting out the GitHub token's lifetime.
TASKS_CREDENTIAL_REFRESH_INITIAL_DELAY_SECONDS: int = get_from_env(
    "TASKS_CREDENTIAL_REFRESH_INITIAL_DELAY_SECONDS", 0, type_cast=int
)

# Mirror persisted task-run logs into the PostHog Logs product (dogfooding).
# Entries appended to a run's S3 JSONL log are also emitted as structured stdout log lines;
# the per-cluster OTel collector already ships container stdout into the region's internal
# PostHog project's Logs, so no transport or credentials are needed here. Only runs whose
# task origin_product is in this list are mirrored. Set it empty to disable.
TASK_RUN_LOGS_MIRROR_ORIGIN_PRODUCTS: list[str] = get_list(
    os.getenv("TASK_RUN_LOGS_MIRROR_ORIGIN_PRODUCTS", "signals_scout,user_created")
)

# Direct OTLP delivery for the mirror above. The token pins the destination: scout runs
# execute for customer teams, but their mirrored logs must only ever land in (and bill)
# PostHog's own internal logs project — so this is the internal project's API key, never
# derived from the run's team. Point locally at the dev logs ingest to see mirrored runs
# in /logs. Unset disables the direct leg (stdout emission for the collector remains).
TASK_RUN_LOGS_MIRROR_OTLP_URL: str | None = get_from_env("TASK_RUN_LOGS_MIRROR_OTLP_URL", None, optional=True)
TASK_RUN_LOGS_MIRROR_OTLP_TOKEN: str | None = get_from_env("TASK_RUN_LOGS_MIRROR_OTLP_TOKEN", None, optional=True)

TASK_RUN_STREAM_PRESENCE_GATED_ORIGINS: list[str] = get_list(os.getenv("TASK_RUN_STREAM_PRESENCE_GATED_ORIGINS", ""))
TASK_RUN_STREAM_THIN_TAIL_ORIGINS: list[str] = get_list(os.getenv("TASK_RUN_STREAM_THIN_TAIL_ORIGINS", ""))
# Connect-time backlog replay parses the whole run log in worker memory; past this
# byte cap the connection degrades to the plain Redis window instead.
TASK_RUN_STREAM_BACKLOG_MAX_BYTES: int = get_from_env(
    "TASK_RUN_STREAM_BACKLOG_MAX_BYTES", 50 * 1024 * 1024, type_cast=int
)
# Total log bytes one worker process replays concurrently across connections; a
# connection past the budget gets a retryable error frame instead of a replay.
# Must exceed TASK_RUN_STREAM_BACKLOG_MAX_BYTES or a single large log can never replay.
TASK_RUN_STREAM_BACKLOG_INFLIGHT_MAX_BYTES: int = get_from_env(
    "TASK_RUN_STREAM_BACKLOG_INFLIGHT_MAX_BYTES", 256 * 1024 * 1024, type_cast=int
)

TEMPORAL_LOG_LEVEL_PRODUCE: str = os.getenv("TEMPORAL_LOG_LEVEL_PRODUCE", "DEBUG")
TEMPORAL_EXTERNAL_LOGS_QUEUE_SIZE: int = get_from_env("TEMPORAL_EXTERNAL_LOGS_QUEUE_SIZE", 0, type_cast=int)

CLICKHOUSE_MAX_EXECUTION_TIME: int = get_from_env("CLICKHOUSE_MAX_EXECUTION_TIME", 86400, type_cast=int)  # 1 day
CLICKHOUSE_MAX_MEMORY_USAGE: int = get_from_env(
    "CLICKHOUSE_MAX_MEMORY_USAGE", 150 * 1000 * 1000 * 1000, type_cast=int
)  # 150GB
CLICKHOUSE_MAX_BLOCK_SIZE_DEFAULT: int = get_from_env("CLICKHOUSE_MAX_BLOCK_SIZE_DEFAULT", 10000, type_cast=int)
# Comma separated list of overrides in the format "team_id:block_size"
CLICKHOUSE_MAX_BLOCK_SIZE_OVERRIDES: dict[int, int] = dict(
    [map(int, o.split(":")) for o in os.getenv("CLICKHOUSE_MAX_BLOCK_SIZE_OVERRIDES", "").split(",") if o]  # type: ignore
)


# Temporal task queues
# Temporal has a limitation where a worker can only listen to a single queue.
# To avoid running multiple workers, when running locally (DEBUG=True), we use a single queue for all tasks.
# In production (DEBUG=False), we use separate queues for each worker type.
# Self-hosted stacks that run one temporal-django-worker (hobby) opt into the same collapse with
# TEMPORAL_USE_SINGLE_TASK_QUEUE, so every workflow is scheduled on the queue that worker polls
# instead of on queues nothing services.
TEMPORAL_USE_SINGLE_TASK_QUEUE: bool = get_from_env("TEMPORAL_USE_SINGLE_TASK_QUEUE", False, type_cast=str_to_bool)
default_task_queue = os.getenv("TEMPORAL_TASK_QUEUE", "general-purpose-task-queue")


# Use for queues that stay separate even in local development. A single-worker stack has no
# second worker to poll them, so it still collapses them.
def _set_isolated_temporal_task_queue(task_queue: str) -> str:
    if TEMPORAL_USE_SINGLE_TASK_QUEUE and not DEBUG:
        return default_task_queue
    return task_queue


def _set_temporal_task_queue(task_queue: str) -> str:
    if DEBUG:
        return "development-task-queue"
    return _set_isolated_temporal_task_queue(task_queue)


TEMPORAL_TASK_QUEUE: str = _set_temporal_task_queue(default_task_queue)
DATA_WAREHOUSE_TASK_QUEUE = _set_temporal_task_queue("data-warehouse-task-queue")
DATA_WAREHOUSE_CDP_PRODUCER_TASK_QUEUE = _set_temporal_task_queue("data-warehouse-cdp-producer-task-queue")
# Post-sync table metadata (semantic enrichment + column statistics) runs on its own worker so this
# best-effort work can't starve the import pipeline.
DATA_WAREHOUSE_METADATA_TASK_QUEUE = _set_temporal_task_queue("data-warehouse-metadata-task-queue")
# A data import that leaves a worker which is shutting down runs again without using a retry
# attempt. Turn this on only when every worker on the queue has the code that reads the hand-off
# fields of the import activity: an older worker ignores them and reuses the first attempt's run id.
DATA_WAREHOUSE_IMPORT_FREE_HANDOFFS_ENABLED: bool = get_from_env(
    "DATA_WAREHOUSE_IMPORT_FREE_HANDOFFS_ENABLED", False, type_cast=str_to_bool
)
# An incremental import that was interrupted continues after the last batch it queued, instead of
# after the watermark the job started with.
DATA_WAREHOUSE_IMPORT_WATERMARK_CARRY_OVER_ENABLED: bool = get_from_env(
    "DATA_WAREHOUSE_IMPORT_WATERMARK_CARRY_OVER_ENABLED", False, type_cast=str_to_bool
)
# An incremental merge import moves its watermark each time a contiguous prefix of its batches is
# loaded, so a run that fails keeps the progress of the batches that loaded. The import pods record
# the per-batch values and the load pods promote them, so set it on both. Enable it only when every
# source that says sort_mode="asc" reads its rows in that order, because the next run reads only
# the rows above the promoted value.
DATA_WAREHOUSE_IMPORT_PREFIX_WATERMARK_ENABLED: bool = get_from_env(
    "DATA_WAREHOUSE_IMPORT_PREFIX_WATERMARK_ENABLED", False, type_cast=str_to_bool
)
# At a worker shutdown the import pipeline stops waiting for a source that neither yields an item
# nor reaches a safe point, and hands the run to another worker. It applies only to runs whose
# hand-offs are free (DATA_WAREHOUSE_IMPORT_FREE_HANDOFFS_ENABLED), because preemption makes
# hand-offs frequent and they must not use the retry attempts.
DATA_WAREHOUSE_IMPORT_PREEMPTION_ENABLED: bool = get_from_env(
    "DATA_WAREHOUSE_IMPORT_PREEMPTION_ENABLED", False, type_cast=str_to_bool
)
# How long a source has, after the shutdown starts, to hand off by itself before the pipeline preempts it.
# Keep it above the read timeout of a source request, so a healthy source hands off first and
# preemption is only the backstop.
DATA_WAREHOUSE_IMPORT_PREEMPTION_QUIET_PERIOD_SECONDS: float = get_from_env(
    "DATA_WAREHOUSE_IMPORT_PREEMPTION_QUIET_PERIOD_SECONDS", 300.0, type_cast=float
)
# At a worker shutdown an import that has not yet committed a resume cursor or staged a carry-over
# value keeps the worker, up to a deadline below the graceful shutdown timeout. This is the longest such an import holds
# the worker when it could have handed off sooner; a run that restarts from scratch either way keeps
# the grace period minus a margin instead. The gate reads GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS, so set the grace through this
# variable rather than the worker's command-line flag.
DATA_WAREHOUSE_IMPORT_RIDE_OUT_MAX_SECONDS: float = get_from_env(
    "DATA_WAREHOUSE_IMPORT_RIDE_OUT_MAX_SECONDS", 3600.0, type_cast=float
)
# At a worker shutdown an import keeps running this long before any hand-off check sees the shutdown.
# Many imports that run at the signal finish in this time, and a hand-off would restart them on
# another worker. 0 hands off at once. The import uses at most half the graceful shutdown timeout.
DATA_WAREHOUSE_IMPORT_SHUTDOWN_GRACE_SECONDS: float = get_from_env(
    "DATA_WAREHOUSE_IMPORT_SHUTDOWN_GRACE_SECONDS", 60.0, type_cast=float
)
# Restore unfinished append runs only after all extract and load workers have this implementation.
DATA_WAREHOUSE_APPEND_ROLLBACK_ENABLED: bool = get_from_env(
    "DATA_WAREHOUSE_APPEND_ROLLBACK_ENABLED", False, type_cast=str_to_bool
)
DATA_MODELING_MAX_CONCURRENT_CLICKHOUSE_QUERIES: int = get_from_env(
    "DATA_MODELING_MAX_CONCURRENT_CLICKHOUSE_QUERIES", 7, type_cast=int
)
if DATA_MODELING_MAX_CONCURRENT_CLICKHOUSE_QUERIES <= 0:
    raise ImproperlyConfigured(
        "DATA_MODELING_MAX_CONCURRENT_CLICKHOUSE_QUERIES must be a positive integer, or no materialization can query ClickHouse"
    )
MAX_AI_TASK_QUEUE = _set_temporal_task_queue("max-ai-task-queue")
BATCH_EXPORTS_TASK_QUEUE = _set_temporal_task_queue("batch-exports-task-queue")
DATA_MODELING_TASK_QUEUE = _set_temporal_task_queue("data-modeling-task-queue")
SYNC_BATCH_EXPORTS_TASK_QUEUE = _set_temporal_task_queue("no-sandbox-python-django")
GENERAL_PURPOSE_TASK_QUEUE = _set_temporal_task_queue("general-purpose-task-queue")
# Defaults to the general-purpose fleet so dispatch always has a live worker; set the env to
# "signup-enrichment-task-queue" to route unauthenticated signup enrichment to a dedicated,
# separately-scalable worker once one is deployed.
SIGNUP_ENRICHMENT_TASK_QUEUE = _set_temporal_task_queue(
    os.getenv("SIGNUP_ENRICHMENT_TASK_QUEUE", "general-purpose-task-queue")
)
# Defaults to the general-purpose fleet so dispatch always has a live worker. Routing canvas
# builds to a dedicated, separately-scalable worker takes two steps in order: deploy a worker
# fleet polling "canvas-build-task-queue" (a charts change), then set this env on the
# dispatching services. Setting it first strands builds on a pollerless queue until the
# workflow execution timeout closes them.
CANVAS_BUILD_TASK_QUEUE = _set_temporal_task_queue(os.getenv("CANVAS_BUILD_TASK_QUEUE", "general-purpose-task-queue"))
# Messaging provider imports (for example Customer.io suppressions) share the general-purpose fleet. To move them to a
# dedicated worker, deploy a worker polling the new queue before setting this env on the dispatching services.
MESSAGING_IMPORT_TASK_QUEUE = _set_temporal_task_queue(
    os.getenv("MESSAGING_IMPORT_TASK_QUEUE", "general-purpose-task-queue")
)
EXPERIMENTS_RECALCULATION_TASK_QUEUE = _set_temporal_task_queue("experiments-recalculation-task-queue")
EXPERIMENTS_RECALCULATION_ACTIVITY_TASK_QUEUE = _set_temporal_task_queue(
    "experiments-recalculation-activity-task-queue"
)
EXPERIMENTS_RECALCULATION_PRECOMPUTE_TASK_QUEUE = _set_temporal_task_queue(
    "experiments-recalculation-precompute-task-queue"
)
# The build and direct-heavy queues have workers but get no calcs yet; the routing changes send calcs to them later.
EXPERIMENTS_RECALCULATION_BUILD_TASK_QUEUE = _set_temporal_task_queue("experiments-recalculation-build-task-queue")
EXPERIMENTS_RECALCULATION_DIRECT_HEAVY_TASK_QUEUE = _set_temporal_task_queue(
    "experiments-recalculation-direct-heavy-task-queue"
)
# Each activity on this queue holds a worker slot until its scheduled recalculation run closes, so the worker's slot
# count caps how many scheduled runs are in flight.
EXPERIMENTS_SCHEDULED_RECALCULATION_TASK_QUEUE = _set_temporal_task_queue(
    "experiments-scheduled-recalculation-task-queue"
)
HEALTH_CHECK_TASK_QUEUE = _set_temporal_task_queue("health-check-task-queue")
DUCKLAKE_TASK_QUEUE = _set_temporal_task_queue("ducklake-task-queue")
# Dedicated control-plane and stateless Gigahog data-plane queues. Both default to ducklake-task-queue
# until the new worker deployments poll them and dispatching services set the queue env overrides.
WAREHOUSE_CONTROL_TASK_QUEUE = _set_temporal_task_queue(
    os.getenv("WAREHOUSE_CONTROL_TASK_QUEUE", "ducklake-task-queue")
)
GIGAHOG_IMPORTS_TASK_QUEUE = _set_temporal_task_queue(os.getenv("GIGAHOG_IMPORTS_TASK_QUEUE", "ducklake-task-queue"))
TASKS_TASK_QUEUE = _set_temporal_task_queue("tasks-task-queue")
# Defaults to the general-purpose fleet so dispatch always has a live worker. Routing Wizard runs
# to a dedicated, separately-scalable worker takes two steps in order: deploy a worker fleet
# polling "wizard-task-queue", then set this env on the dispatching services. Setting it first
# strands runs on a pollerless queue until the workflow execution timeout closes them.
WIZARD_TASK_QUEUE = _set_temporal_task_queue(os.getenv("WIZARD_TASK_QUEUE", "general-purpose-task-queue"))
WIZARD_RUN_ARTIFACTS_S3_BUCKET = os.getenv("WIZARD_RUN_ARTIFACTS_S3_BUCKET", "")
TASKS_DISPATCHER_BATCH_SIZE = get_from_env("TASKS_DISPATCHER_BATCH_SIZE", 50, type_cast=int)
TASKS_DISPATCHER_CONCURRENCY = get_from_env("TASKS_DISPATCHER_CONCURRENCY", 20, type_cast=int)
TASKS_DISPATCHER_LEASE_SECONDS = get_from_env("TASKS_DISPATCHER_LEASE_SECONDS", 60, type_cast=int)
TASKS_DISPATCHER_POLL_INTERVAL_SECONDS = get_from_env("TASKS_DISPATCHER_POLL_INTERVAL_SECONDS", 1.0, type_cast=float)
TASKS_DISPATCHER_RPC_TIMEOUT_SECONDS = get_from_env("TASKS_DISPATCHER_RPC_TIMEOUT_SECONDS", 10, type_cast=int)
TASKS_DISPATCHER_MAX_DISPATCH_AGE_SECONDS = get_from_env(
    "TASKS_DISPATCHER_MAX_DISPATCH_AGE_SECONDS", 6 * 60 * 60, type_cast=int
)
TASKS_WORKFLOW_DISPATCH_OUTBOX_ENABLED: bool = get_from_env(
    "TASKS_WORKFLOW_DISPATCH_OUTBOX_ENABLED",
    CLOUD_DEPLOYMENT in ("US", "EU"),
    type_cast=str_to_bool,
)
STAMPHOG_TASK_QUEUE = _set_temporal_task_queue("stamphog-task-queue")
TEST_TASK_QUEUE = _set_temporal_task_queue("test-task-queue")
BILLING_TASK_QUEUE = _set_temporal_task_queue("billing-task-queue")
# A dedicated worker deployment polls this queue, so aggregation does not share a process with quota limiting.
USAGE_REPORT_AGGREGATION_TASK_QUEUE = _set_temporal_task_queue("billing-task-queue-usage-report-aggregation")
VIDEO_EXPORT_TASK_QUEUE = _set_temporal_task_queue("video-export-task-queue")
ANALYTICS_PLATFORM_TASK_QUEUE = _set_temporal_task_queue("analytics-platform-task-queue")
# Keep the smoke fleets separate in local development as well as deployed environments.
ALERTS_PLATFORM_SHARED_ORCHESTRATION_TASK_QUEUE = _set_isolated_temporal_task_queue(
    "alerts-platform-shared-orchestration-task-queue"
)
ALERTS_PLATFORM_EVALUATION_TASK_QUEUE = _set_isolated_temporal_task_queue("alerts-platform-evaluation-task-queue")
ALERTS_PLATFORM_DELIVERY_TASK_QUEUE = _set_isolated_temporal_task_queue("alerts-platform-delivery-task-queue")
# The registrar reads source feeds from ClickHouse on a worker of its own, so a slow read never takes an evaluation slot.
ALERTS_PLATFORM_REGISTRAR_TASK_QUEUE = _set_isolated_temporal_task_queue("alerts-platform-registrar-task-queue")
# The platform's insight queries allowed to run in ClickHouse at once, across every team. A pool of
# its own, so the parallel run never takes a slot from `ALERTS_MAX_INFLIGHT_EVALUATIONS`.
ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_EVALUATIONS: int = get_from_env(
    "ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_EVALUATIONS", 10, type_cast=int
)
if ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_EVALUATIONS <= 0:
    raise ImproperlyConfigured(
        "ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_EVALUATIONS must be a positive integer, or no platform insight check starts"
    )
# A check holds a worker slot while it waits for a query slot, so keep this inside the evaluation
# workers' activity slots. A value below the query pool is raised to it rather than refused, because
# every process loads these settings and a platform value must not stop other workers from starting.
ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_CHECKS: int = max(
    get_from_env(
        "ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_CHECKS", ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_EVALUATIONS, type_cast=int
    ),
    ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_EVALUATIONS,
)
# Insight batch keys the platform starts per tick, across every team. A key is one team's checks due
# in one slot. With a tick a minute, 60 times this must cover the keys due per hour, or hourly alerts
# fall behind their cadence. The pool above bounds concurrent queries, not this. A key that finds the
# pool full polls for a slot within its tick, so a high value costs waiting runs rather than load.
# The default is never below the pool size, so a larger pool is never left idle. Discovery returns
# every key in one activity result. At the cap of 2000 the insight group is about 110 KB, which keeps
# it under the 256 KB limit for one Temporal payload field.
ALERTS_PLATFORM_INSIGHT_KEYS_PER_TICK: int = get_from_env(
    "ALERTS_PLATFORM_INSIGHT_KEYS_PER_TICK", max(200, ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_EVALUATIONS), type_cast=int
)
if not 0 < ALERTS_PLATFORM_INSIGHT_KEYS_PER_TICK <= 2000:
    raise ImproperlyConfigured("ALERTS_PLATFORM_INSIGHT_KEYS_PER_TICK must be between 1 and 2000")
# Chart renders for platform insight firings allowed to run at once, across every worker. A render
# blocks a worker thread for up to 90 seconds, so this keeps renders from taking the slots that
# planning and recording need.
ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_CHART_RENDERS: int = get_from_env(
    "ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_CHART_RENDERS", 3, type_cast=int
)
if ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_CHART_RENDERS <= 0:
    raise ImproperlyConfigured(
        "ALERTS_PLATFORM_INSIGHT_MAX_INFLIGHT_CHART_RENDERS must be a positive integer, or no platform insight chart renders"
    )
# Billing batch keys the platform starts per tick, across every team. A key is one team's due alerts
# and makes one billing service call, so this bounds the platform's load on that service. With a tick
# a minute, 60 times this must cover the keys due per hour, or hourly alerts fall behind their cadence.
ALERTS_PLATFORM_BILLING_KEYS_PER_TICK: int = get_from_env("ALERTS_PLATFORM_BILLING_KEYS_PER_TICK", 5, type_cast=int)
if ALERTS_PLATFORM_BILLING_KEYS_PER_TICK <= 0:
    raise ImproperlyConfigured(
        "ALERTS_PLATFORM_BILLING_KEYS_PER_TICK must be a positive integer, or no platform billing check starts"
    )
# The platform's parallel logs batches allowed to run at once, across every team. A batch runs its
# cohort queries one after another, so this bounds the parallel run's concurrent logs queries.
ALERTS_PLATFORM_LOGS_MAX_INFLIGHT_BATCHES: int = get_from_env(
    "ALERTS_PLATFORM_LOGS_MAX_INFLIGHT_BATCHES", 5, type_cast=int
)
if ALERTS_PLATFORM_LOGS_MAX_INFLIGHT_BATCHES <= 0:
    raise ImproperlyConfigured(
        "ALERTS_PLATFORM_LOGS_MAX_INFLIGHT_BATCHES must be a positive integer, or no platform logs check starts"
    )
# The platform's metrics batches allowed to run at once, across every team. A batch holds an
# evaluation worker slot while it runs, so this keeps metrics inside its share of the evaluation fleet.
ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_BATCHES: int = get_from_env(
    "ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_BATCHES", 5, type_cast=int
)
if ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_BATCHES <= 0:
    raise ImproperlyConfigured(
        "ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_BATCHES must be a positive integer, or no platform metrics check starts"
    )
# The platform's metrics alert queries allowed to run at once, across every team.
ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_QUERIES: int = get_from_env(
    "ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_QUERIES", 5, type_cast=int
)
if ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_QUERIES <= 0:
    raise ImproperlyConfigured(
        "ALERTS_PLATFORM_METRICS_MAX_INFLIGHT_QUERIES must be a positive integer, or no platform metrics check starts"
    )
# The queries one metrics batch runs at once. Each is a thread inside the batch's activity.
ALERTS_PLATFORM_METRICS_QUERIES_PER_BATCH: int = get_from_env(
    "ALERTS_PLATFORM_METRICS_QUERIES_PER_BATCH", 16, type_cast=int
)
if ALERTS_PLATFORM_METRICS_QUERIES_PER_BATCH <= 0:
    raise ImproperlyConfigured(
        "ALERTS_PLATFORM_METRICS_QUERIES_PER_BATCH must be a positive integer, or no platform metrics check starts"
    )
# The due metrics checks one batch key aims to hold. A team with more in one minute gets several keys,
# each with its own start offset and its own query budget.
ALERTS_PLATFORM_METRICS_CHECKS_PER_KEY: int = get_from_env("ALERTS_PLATFORM_METRICS_CHECKS_PER_KEY", 250, type_cast=int)
if ALERTS_PLATFORM_METRICS_CHECKS_PER_KEY <= 0:
    raise ImproperlyConfigured(
        "ALERTS_PLATFORM_METRICS_CHECKS_PER_KEY must be a positive integer, or discovery cannot split a metrics key"
    )
# The platform's traces batches allowed to run at once, across every team. A batch runs its
# `trace_spans` queries one after another, so this bounds the concurrent traces alert queries.
ALERTS_PLATFORM_TRACES_MAX_INFLIGHT_BATCHES: int = get_from_env(
    "ALERTS_PLATFORM_TRACES_MAX_INFLIGHT_BATCHES", 5, type_cast=int
)
if ALERTS_PLATFORM_TRACES_MAX_INFLIGHT_BATCHES <= 0:
    raise ImproperlyConfigured(
        "ALERTS_PLATFORM_TRACES_MAX_INFLIGHT_BATCHES must be a positive integer, or no platform traces check starts"
    )
# Insight alert checks allowed to run against ClickHouse at once, across every team.
ALERTS_MAX_INFLIGHT_EVALUATIONS: int = get_from_env("ALERTS_MAX_INFLIGHT_EVALUATIONS", 40, type_cast=int)
if ALERTS_MAX_INFLIGHT_EVALUATIONS <= 0:
    raise ImproperlyConfigured(
        "ALERTS_MAX_INFLIGHT_EVALUATIONS must be a positive integer, or no alert check ever starts"
    )
SESSION_REPLAY_TASK_QUEUE = _set_temporal_task_queue("session-replay-task-queue")
REPLAY_VISION_TASK_QUEUE = _set_temporal_task_queue("replay-vision-task-queue")
WEEKLY_DIGEST_TASK_QUEUE = _set_temporal_task_queue("weekly-digest-task-queue")
# The digest workflow's webhook in the US project, and the Authorization value it requires. Both regions post
# there. Without both, the send sends no digest and fails the run.
WEEKLY_DIGEST_WORKFLOW_WEBHOOK_URL: str = get_from_env("WEEKLY_DIGEST_WORKFLOW_WEBHOOK_URL", "")
WEEKLY_DIGEST_WORKFLOW_WEBHOOK_SECRET: str = get_from_env("WEEKLY_DIGEST_WORKFLOW_WEBHOOK_SECRET", "")
LLMA_EVALS_TASK_QUEUE = _set_temporal_task_queue("llm-analytics-evals-task-queue")
AEO_TASK_QUEUE = _set_temporal_task_queue("aeo-task-queue")
LLMA_TASK_QUEUE = _set_temporal_task_queue("llm-analytics-task-queue")
# Units one evaluation backfill dispatches per tick, one tick per BACKFILL_TICK_INTERVAL.
# evaluation_backfill.py clamps this to 1..1000 where it reads the setting, because the candidate
# page crosses a Temporal activity boundary as one payload, capped at about 2 MiB.
# A tick costs one candidate query whatever it dispatches, so a larger batch means fewer ticks and
# less ClickHouse work for the same backfill.
LLMA_EVAL_BACKFILL_BATCH_SIZE: int = get_from_env("LLMA_EVAL_BACKFILL_BATCH_SIZE", 500, type_cast=int)
# Evaluations one backfill runs at once. A run holds one of the shared CLICKHOUSE_LLM_ANALYTICS_MAX_CONCURRENT_QUERIES
# slots only while it reads its unit, so most runs wait on the judge. Lower this if backfills crowd out live work.
LLMA_EVAL_BACKFILL_MAX_IN_FLIGHT: int = get_from_env("LLMA_EVAL_BACKFILL_MAX_IN_FLIGHT", 16, type_cast=int)
# Character budget for a trace judge's transcript. Every judge runs on the customer's own key, so this sets what
# a long trace costs them. Set it to 150000 to undo the larger budget without a deploy: workers read it at boot.
LLMA_JUDGE_TRACE_MAX_CHARS: int = get_from_env("LLMA_JUDGE_TRACE_MAX_CHARS", 300_000, type_cast=int)
# Defaults to the general-purpose fleet so dispatch always has a live worker; set the env to
# "mcp-analytics-task-queue" to route MCP analytics clustering to a dedicated, separately-scalable
# worker once one is deployed.
MCPA_TASK_QUEUE = _set_temporal_task_queue(os.getenv("MCPA_TASK_QUEUE", "general-purpose-task-queue"))
ERROR_TRACKING_TASK_QUEUE = _set_temporal_task_queue("error-tracking-task-queue")
ERROR_TRACKING_LIFECYCLE_TASK_QUEUE = _set_temporal_task_queue("error-tracking-lifecycle-task-queue")
EVENT_SCREENSHOTS_TASK_QUEUE = _set_temporal_task_queue("event-screenshots-task-queue")
WEB_ANALYTICS_TASK_QUEUE = _set_temporal_task_queue("web-analytics-task-queue")
WEB_ANALYTICS_WARMING_TASK_QUEUE = _set_temporal_task_queue("web-analytics-warming-task-queue")
# Polled by the temporal-worker-self-driving fleet. The default matches it, so a deploy without the
# env var still registers the autoresearch coordinator schedule on the queue that fleet polls.
AUTORESEARCH_TASK_QUEUE = _set_temporal_task_queue(os.getenv("AUTORESEARCH_TASK_QUEUE", "self-driving-task-queue"))
# Polled by the temporal-worker-self-driving fleet. The default matches it, so a deploy without the
# env var still registers the ranking sweep schedule on the queue that fleet polls.
SELF_DRIVING_TASK_QUEUE = _set_temporal_task_queue(os.getenv("SELF_DRIVING_TASK_QUEUE", "self-driving-task-queue"))
# Dedicated queue: the tick becomes the scan-heavy rollup writer, and it must not
# share pods with the latency-sensitive alerting workers.
LOGS_VOLUME_TICK_TASK_QUEUE = _set_temporal_task_queue(
    os.getenv("LOGS_VOLUME_TICK_TASK_QUEUE", "logs-volume-tick-task-queue")
)
RASTERIZATION_TASK_QUEUE = "rasterization-task-queue"  # Not collapsed in dev — separate Node.js worker process

# Error tracking
# Global on/off switch for auto-merging close fingerprints into their nearest issue.
# Off by default; enabled per-deployment (e.g. EU).
ERROR_TRACKING_AUTO_MERGE_ENABLED: bool = get_from_env(
    "ERROR_TRACKING_AUTO_MERGE_ENABLED", False, type_cast=str_to_bool
)

# Signals inbox notification: how long to wait for an auto-started implementation PR before
# notifying anyway, and how often to poll for it.
SIGNALS_INBOX_PR_NOTIFICATION_TIMEOUT_SECONDS: int = get_from_env(
    "SIGNALS_INBOX_PR_NOTIFICATION_TIMEOUT_SECONDS", 1800, type_cast=int
)
SIGNALS_INBOX_PR_NOTIFICATION_POLL_SECONDS: int = get_from_env(
    "SIGNALS_INBOX_PR_NOTIFICATION_POLL_SECONDS", 30, type_cast=int
)

# Incoming webhook for experiment precompute canary divergence alerts. Unset: Slack alerting is skipped.
EXPERIMENT_CANARY_SLACK_WEBHOOK_URL: str = os.getenv("EXPERIMENT_CANARY_SLACK_WEBHOOK_URL", "")

# "report_only": the enrollment census logs candidates and writes nothing (default).
# "enroll": the census also enables precomputation for qualifying teams, capped per run.
EXPERIMENT_PRECOMPUTE_ENROLLMENT_MODE: str = os.getenv("EXPERIMENT_PRECOMPUTE_ENROLLMENT_MODE", "report_only")
