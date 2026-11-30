import os
import time
import signal
import typing
import asyncio
import datetime as dt
import threading
import faulthandler
import collections.abc
from collections import defaultdict
from enum import StrEnum

import structlog
from temporalio import workflow

from posthog.temporal.common.open_telemetry import initialize_otel

with workflow.unsafe.imports_passed_through():
    from django.conf import settings
    from django.core.management.base import BaseCommand, CommandError
    from django.db import Error as DjangoDatabaseError

from posthog.hogql import parser as hogql_parser

from posthog.clickhouse.query_tagging import tag_queries
from posthog.temporal.ai import AI_ACTIVITIES, AI_WORKFLOWS
from posthog.temporal.ai_observability import (
    ACTIVITIES as LLM_ANALYTICS_ACTIVITIES,
    EVAL_ACTIVITIES as LLM_ANALYTICS_EVAL_ACTIVITIES,
    EVAL_WORKFLOWS as LLM_ANALYTICS_EVAL_WORKFLOWS,
    WORKFLOWS as LLM_ANALYTICS_WORKFLOWS,
)
from posthog.temporal.alerts import (
    ACTIVITIES as ALERT_ACTIVITIES,
    AI_QUEUE_ACTIVITIES as ALERT_AI_QUEUE_ACTIVITIES,
    WORKFLOWS as ALERT_WORKFLOWS,
)
from posthog.temporal.backfill_group_type_created_at import (
    ACTIVITIES as BACKFILL_GROUP_TYPE_CREATED_AT_ACTIVITIES,
    WORKFLOWS as BACKFILL_GROUP_TYPE_CREATED_AT_WORKFLOWS,
)
from posthog.temporal.backfill_materialized_property import (
    ACTIVITIES as BACKFILL_MATERIALIZED_PROPERTY_ACTIVITIES,
    BackfillMaterializedPropertiesBatchWorkflow,
)
from posthog.temporal.billing_active_sync import (
    ACTIVITIES as BILLING_ACTIVE_SYNC_ACTIVITIES,
    WORKFLOWS as BILLING_ACTIVE_SYNC_WORKFLOWS,
)
from posthog.temporal.cimd_provisioning_review import (
    CIMD_PROVISIONING_REVIEW_ACTIVITIES,
    CIMD_PROVISIONING_REVIEW_WORKFLOWS,
)
from posthog.temporal.cleanup_property_definitions import (
    ACTIVITIES as CLEANUP_PROPDEFS_ACTIVITIES,
    WORKFLOWS as CLEANUP_PROPDEFS_WORKFLOWS,
)
from posthog.temporal.common.health_server import HealthCheckServer
from posthog.temporal.common.interceptor import is_task_queue_supported
from posthog.temporal.common.internal_logs import InternalLogsSink
from posthog.temporal.common.liveness_tracker import LivenessInterceptor, get_liveness_tracker
from posthog.temporal.common.logger import configure_logger, get_logger
from posthog.temporal.common.registration import combined_registration
from posthog.temporal.common.shutdown import ShutdownSignalListener
from posthog.temporal.common.worker import ManagedWorker, create_worker
from posthog.temporal.common.zombie_exit import ZombieActivityExit
from posthog.temporal.delete_persons import (
    ACTIVITIES as DELETE_PERSONS_ACTIVITIES,
    WORKFLOWS as DELETE_PERSONS_WORKFLOWS,
)
from posthog.temporal.delete_teams import (
    ACTIVITIES as DELETE_TEAMS_ACTIVITIES,
    WORKFLOWS as DELETE_TEAMS_WORKFLOWS,
)
from posthog.temporal.dlq_replay import (
    ACTIVITIES as DLQ_REPLAY_ACTIVITIES,
    WORKFLOWS as DLQ_REPLAY_WORKFLOWS,
)
from posthog.temporal.entitlement_reactions.registration import (
    ACTIVITIES as ENTITLEMENT_REACTIONS_ACTIVITIES,
    WORKFLOWS as ENTITLEMENT_REACTIONS_WORKFLOWS,
)
from posthog.temporal.event_screenshots import (
    ACTIVITIES as EVENT_SCREENSHOTS_ACTIVITIES,
    WORKFLOWS as EVENT_SCREENSHOTS_WORKFLOWS,
)
from posthog.temporal.exports import (
    ACTIVITIES as EXPORT_ACTIVITIES,
    WORKFLOWS as EXPORT_WORKFLOWS,
)
from posthog.temporal.health_checks import (
    ACTIVITIES as HEALTH_CHECK_ACTIVITIES,
    WORKFLOWS as HEALTH_CHECK_WORKFLOWS,
)
from posthog.temporal.ingestion_acceptance_test import (
    ACTIVITIES as INGESTION_ACCEPTANCE_TEST_ACTIVITIES,
    WORKFLOWS as INGESTION_ACCEPTANCE_TEST_WORKFLOWS,
)
from posthog.temporal.mcp_analytics.intent_clustering import (
    MCP_ANALYTICS_INTENT_CLUSTERING_ACTIVITIES,
    MCP_ANALYTICS_INTENT_CLUSTERING_WORKFLOWS,
)
from posthog.temporal.proxy_service import (
    ACTIVITIES as PROXY_SERVICE_ACTIVITIES,
    WORKFLOWS as PROXY_SERVICE_WORKFLOWS,
)
from posthog.temporal.quota_limiting import (
    ACTIVITIES as QUOTA_LIMITING_ACTIVITIES,
    WORKFLOWS as QUOTA_LIMITING_WORKFLOWS,
)
from posthog.temporal.salesforce_enrichment import (
    ACTIVITIES as SALESFORCE_ENRICHMENT_ACTIVITIES,
    WORKFLOWS as SALESFORCE_ENRICHMENT_WORKFLOWS,
)
from posthog.temporal.session_replay.count_playlist_items import (
    COUNT_PLAYLIST_ITEMS_ACTIVITIES,
    COUNT_PLAYLIST_ITEMS_WORKFLOWS,
)
from posthog.temporal.session_replay.delete_recordings import DELETE_RECORDINGS_ACTIVITIES, DELETE_RECORDINGS_WORKFLOWS
from posthog.temporal.session_replay.enforce_max_replay_retention import (
    ENFORCE_MAX_REPLAY_RETENTION_ACTIVITIES,
    ENFORCE_MAX_REPLAY_RETENTION_WORKFLOWS,
)
from posthog.temporal.session_replay.rasterize_recording import (
    RASTERIZE_RECORDING_ACTIVITIES,
    RASTERIZE_RECORDING_WORKFLOWS,
)
from posthog.temporal.session_replay.replay_count_metrics import (
    REPLAY_COUNT_METRICS_ACTIVITIES,
    REPLAY_COUNT_METRICS_WORKFLOWS,
)
from posthog.temporal.sync_events_retention import SYNC_EVENTS_RETENTION_ACTIVITIES, SYNC_EVENTS_RETENTION_WORKFLOWS
from posthog.temporal.tests.utils.workflow import (
    ACTIVITIES as TEST_ACTIVITIES,
    WORKFLOWS as TEST_WORKFLOWS,
)
from posthog.temporal.usage_report import (
    ACTIVITIES as USAGE_REPORTS_ACTIVITIES,
    AGGREGATION_ACTIVITIES as USAGE_REPORTS_AGGREGATION_ACTIVITIES,
    WORKFLOWS as USAGE_REPORTS_WORKFLOWS,
)
from posthog.temporal.warehouse_sources_queue_partition_management import (
    ACTIVITIES as WAREHOUSE_SOURCES_QUEUE_PARTITION_ACTIVITIES,
    WORKFLOWS as WAREHOUSE_SOURCES_QUEUE_PARTITION_WORKFLOWS,
)
from posthog.temporal.weekly_digest import (
    ACTIVITIES as WEEKLY_DIGEST_ACTIVITIES,
    WORKFLOWS as WEEKLY_DIGEST_WORKFLOWS,
)

from products.replay_vision.backend.temporal.logs import build_vision_log_mirror
from products.warehouse_sources.backend.facade.temporal import (
    WORKFLOWS as DATA_SYNC_WORKFLOWS,
    load_all_sources,
    load_sources_in_use,
)

# When adding modules to a queue, also add their paths to that fleet's filter: the
# check_temporal_worker_changes step of .github/workflows/container-images-cd.yml, or
# .github/shared-image-releases.yaml for fleets published through their own channel
# Core's lists mix workflow and activity types that mypy cannot join, so each side stays loosely typed here.
_task_queue_specs: list[tuple[str, typing.Any, typing.Any]] = [
    (
        settings.GENERAL_PURPOSE_TASK_QUEUE,
        PROXY_SERVICE_WORKFLOWS
        + DELETE_PERSONS_WORKFLOWS
        + DELETE_TEAMS_WORKFLOWS
        + SALESFORCE_ENRICHMENT_WORKFLOWS
        + LLM_ANALYTICS_WORKFLOWS
        + DLQ_REPLAY_WORKFLOWS
        + CLEANUP_PROPDEFS_WORKFLOWS
        + [BackfillMaterializedPropertiesBatchWorkflow]
        + BACKFILL_GROUP_TYPE_CREATED_AT_WORKFLOWS
        + INGESTION_ACCEPTANCE_TEST_WORKFLOWS
        + WAREHOUSE_SOURCES_QUEUE_PARTITION_WORKFLOWS
        + SYNC_EVENTS_RETENTION_WORKFLOWS
        + CIMD_PROVISIONING_REVIEW_WORKFLOWS,
        PROXY_SERVICE_ACTIVITIES
        + DELETE_PERSONS_ACTIVITIES
        + DELETE_TEAMS_ACTIVITIES
        + QUOTA_LIMITING_ACTIVITIES
        + SALESFORCE_ENRICHMENT_ACTIVITIES
        + LLM_ANALYTICS_ACTIVITIES
        + DLQ_REPLAY_ACTIVITIES
        + CLEANUP_PROPDEFS_ACTIVITIES
        + BACKFILL_MATERIALIZED_PROPERTY_ACTIVITIES
        + BACKFILL_GROUP_TYPE_CREATED_AT_ACTIVITIES
        + INGESTION_ACCEPTANCE_TEST_ACTIVITIES
        + WAREHOUSE_SOURCES_QUEUE_PARTITION_ACTIVITIES
        + SYNC_EVENTS_RETENTION_ACTIVITIES
        + CIMD_PROVISIONING_REVIEW_ACTIVITIES,
    ),
    (
        settings.HEALTH_CHECK_TASK_QUEUE,
        HEALTH_CHECK_WORKFLOWS,
        HEALTH_CHECK_ACTIVITIES,
    ),
    (
        settings.ANALYTICS_PLATFORM_TASK_QUEUE,
        EXPORT_WORKFLOWS + ALERT_WORKFLOWS + SYNC_EVENTS_RETENTION_WORKFLOWS,
        EXPORT_ACTIVITIES + ALERT_ACTIVITIES + SYNC_EVENTS_RETENTION_ACTIVITIES,
    ),
    (settings.MAX_AI_TASK_QUEUE, AI_WORKFLOWS, AI_ACTIVITIES + ALERT_AI_QUEUE_ACTIVITIES),
    (
        settings.TEST_TASK_QUEUE,
        TEST_WORKFLOWS,
        TEST_ACTIVITIES,
    ),
    (
        settings.BILLING_TASK_QUEUE,
        QUOTA_LIMITING_WORKFLOWS
        + SALESFORCE_ENRICHMENT_WORKFLOWS
        + USAGE_REPORTS_WORKFLOWS
        + BILLING_ACTIVE_SYNC_WORKFLOWS
        + ENTITLEMENT_REACTIONS_WORKFLOWS,
        QUOTA_LIMITING_ACTIVITIES
        + SALESFORCE_ENRICHMENT_ACTIVITIES
        + USAGE_REPORTS_ACTIVITIES
        + BILLING_ACTIVE_SYNC_ACTIVITIES
        + ENTITLEMENT_REACTIONS_ACTIVITIES,
    ),
    (settings.USAGE_REPORT_AGGREGATION_TASK_QUEUE, [], USAGE_REPORTS_AGGREGATION_ACTIVITIES),
    (
        settings.SESSION_REPLAY_TASK_QUEUE,
        COUNT_PLAYLIST_ITEMS_WORKFLOWS
        + DELETE_RECORDINGS_WORKFLOWS
        + ENFORCE_MAX_REPLAY_RETENTION_WORKFLOWS
        + RASTERIZE_RECORDING_WORKFLOWS
        + REPLAY_COUNT_METRICS_WORKFLOWS,
        COUNT_PLAYLIST_ITEMS_ACTIVITIES
        + DELETE_RECORDINGS_ACTIVITIES
        + ENFORCE_MAX_REPLAY_RETENTION_ACTIVITIES
        + RASTERIZE_RECORDING_ACTIVITIES
        + REPLAY_COUNT_METRICS_ACTIVITIES,
    ),
    (settings.WEEKLY_DIGEST_TASK_QUEUE, WEEKLY_DIGEST_WORKFLOWS, WEEKLY_DIGEST_ACTIVITIES),
    (
        settings.LLMA_EVALS_TASK_QUEUE,
        LLM_ANALYTICS_EVAL_WORKFLOWS,
        LLM_ANALYTICS_EVAL_ACTIVITIES,
    ),
    (settings.LLMA_TASK_QUEUE, LLM_ANALYTICS_WORKFLOWS, LLM_ANALYTICS_ACTIVITIES),
    (
        # MCP analytics clustering. MCPA_TASK_QUEUE defaults to the
        # general-purpose queue (no dedicated worker deployed yet), so the
        # defaultdict merge below folds these into the general-purpose
        # registration; the env override routes them to a dedicated worker.
        settings.MCPA_TASK_QUEUE,
        MCP_ANALYTICS_INTENT_CLUSTERING_WORKFLOWS,
        MCP_ANALYTICS_INTENT_CLUSTERING_ACTIVITIES,
    ),
    (
        settings.EVENT_SCREENSHOTS_TASK_QUEUE,
        EVENT_SCREENSHOTS_WORKFLOWS,
        EVENT_SCREENSHOTS_ACTIVITIES,
    ),
]

# Note: When running locally, many task queues resolve to the same queue name.
# If we used plain dict literals, later entries would overwrite earlier ones for
# the same queue. We aggregate with defaultdict(set) so all workflows/activities
# registered for a shared queue name are combined, ensuring the worker registers
# everything it should.
_workflows: defaultdict[str, set[type]] = defaultdict(set)
_activities: defaultdict[str, set[typing.Callable[..., typing.Any]]] = defaultdict(set)
for task_queue_name, workflows_for_queue, activities_for_queue in _task_queue_specs:
    _workflows[task_queue_name].update(workflows_for_queue)
    _activities[task_queue_name].update(activities_for_queue)
# A product that declares `TEMPORAL` in its facade binds its code to queues there, not in the list above.
for binding in combined_registration().queues:
    _workflows[binding.task_queue].update(binding.workflows)
    _activities[binding.task_queue].update(binding.activities)

WORKFLOWS_DICT = _workflows
ACTIVITIES_DICT = _activities


def workflows_include_data_import_syncs(workflows: collections.abc.Iterable[type]) -> bool:
    """True when this worker runs data-warehouse source syncs and must eagerly load the sources."""
    return any(wf in DATA_SYNC_WORKFLOWS for wf in workflows)


def preload_data_import_sources() -> None:
    if settings.TEMPORAL_PRELOAD_ALL_DATA_IMPORT_SOURCES:
        load_all_sources()
        return
    try:
        load_sources_in_use()
    except DjangoDatabaseError:
        # Importing a source late can register its vendor SDK twice, so a worker that cannot read the
        # source types imports every source, as it does by default, instead of importing none.
        LOGGER.warning("Could not read the source types in use, so importing every data import source", exc_info=True)
        load_all_sources()


if settings.DEBUG or settings.TEMPORAL_USE_SINGLE_TASK_QUEUE:
    TASK_QUEUE_METRIC_PREFIXES = {}
else:
    TASK_QUEUE_METRIC_PREFIXES = {
        settings.BATCH_EXPORTS_TASK_QUEUE: "batch_exports_",
    }

LOGGER = get_logger(__name__)


class WorkerRole(StrEnum):
    ALL = "all"
    WORKFLOWS = "workflows"
    ACTIVITIES = "activities"


def apply_hogql_shadow_sample_rate_override() -> None:
    """Sets HogQL's cpp shadow parse rate for this worker from `HOGQL_PARSER_SHADOW_SAMPLE_RATE`.

    The cpp shadow parse holds the GIL for the whole parse, and on a large expression that stalls
    workflow tasks past Temporal's 2s deadlock detector. Remove this once the parser reads the
    variable itself.
    """
    raw = os.environ.get("HOGQL_PARSER_SHADOW_SAMPLE_RATE")
    if raw is None:
        return
    try:
        rate = float(raw)
    except ValueError:
        LOGGER.warning("Ignoring invalid HOGQL_PARSER_SHADOW_SAMPLE_RATE", value=raw)
        return
    if not 0.0 <= rate <= 1.0:
        LOGGER.warning("Ignoring invalid HOGQL_PARSER_SHADOW_SAMPLE_RATE", value=raw)
        return
    hogql_parser._SHADOW_SAMPLE_RATE = rate


class Command(BaseCommand):
    help = "Start Temporal Python Django-aware Worker"

    def add_arguments(self, parser):
        parser.add_argument(
            "--temporal-host",
            default=settings.TEMPORAL_HOST,
            help="Hostname for Temporal Scheduler",
        )
        parser.add_argument(
            "--temporal-port",
            default=settings.TEMPORAL_PORT,
            help="Port for Temporal Scheduler",
        )
        parser.add_argument(
            "--namespace",
            default=settings.TEMPORAL_NAMESPACE,
            help="Namespace to connect to",
        )
        parser.add_argument(
            "--task-queue",
            default=settings.TEMPORAL_TASK_QUEUE,
            help="Task queue to service",
        )
        parser.add_argument(
            "--server-root-ca-cert",
            default=None,
            help="Optional root server CA cert",
        )
        parser.add_argument(
            "--client-cert",
            default=settings.TEMPORAL_CLIENT_CERT,
            help="Optional client cert",
        )
        parser.add_argument(
            "--client-key",
            default=settings.TEMPORAL_CLIENT_KEY,
            help="Optional client key",
        )
        parser.add_argument(
            "--metrics-port",
            default=settings.PROMETHEUS_METRICS_EXPORT_PORT,
            help="Port to export Prometheus metrics on",
        )
        parser.add_argument(
            "--graceful-shutdown-timeout-seconds",
            type=int,
            default=settings.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS,
            help="Time that the worker will wait after shutdown before canceling activities, in seconds",
        )
        parser.add_argument(
            "--max-concurrent-workflow-tasks",
            type=int,
            default=settings.MAX_CONCURRENT_WORKFLOW_TASKS,
            help="Maximum number of concurrent workflow tasks for this worker",
        )
        parser.add_argument(
            "--max-concurrent-activities",
            type=int,
            default=settings.MAX_CONCURRENT_ACTIVITIES,
            help="Maximum number of concurrent activity tasks for this worker",
        )
        parser.add_argument(
            "--worker-role",
            choices=[role.value for role in WorkerRole],
            default=settings.TEMPORAL_WORKER_ROLE,
            help="Poll only the workflow tasks or only the activity tasks of the task queue, or both",
        )
        parser.add_argument(
            "--use-pydantic-converter",
            action="store_true",
            default=settings.TEMPORAL_USE_PYDANTIC_CONVERTER,
            help="Use Pydantic data converter for this worker",
        )
        parser.add_argument(
            "--target-memory-usage",
            type=float,
            default=settings.TEMPORAL_TARGET_MEMORY_USAGE,
            help="Fraction of available memory to use",
        )
        parser.add_argument(
            "--target-cpu-usage",
            type=float,
            default=settings.TEMPORAL_TARGET_CPU_USAGE,
            help="Fraction of available CPU to use",
        )
        parser.add_argument(
            "--activity-ramp-throttle-ms",
            type=int,
            default=settings.TEMPORAL_ACTIVITY_RAMP_THROTTLE_MS,
            help="Minimum milliseconds between two activity slot issues when the resource-based tuner is on",
        )
        parser.add_argument(
            "--health-port",
            type=int,
            default=settings.TEMPORAL_HEALTH_PORT,
            help="Port for health check endpoints (/healthz, /readyz)",
        )
        parser.add_argument(
            "--health-max-idle-seconds",
            type=float,
            default=settings.TEMPORAL_HEALTH_MAX_IDLE_SECONDS,
            help="Maximum seconds without workflow/activity execution before unhealthy",
        )
        parser.add_argument(
            "--disable-combined-metrics-server",
            action="store_true",
            default=not settings.TEMPORAL_COMBINED_METRICS_SERVER_ENABLED,
            help="Disable the combined metrics server (useful for workers with GIL contention issues)",
        )

    def handle(self, *args, **options):
        temporal_host = options["temporal_host"]
        temporal_port = options["temporal_port"]
        namespace = options["namespace"]
        task_queue = options["task_queue"]
        server_root_ca_cert = options.get("server_root_ca_cert", None)
        client_cert = options.get("client_cert", None)
        client_key = options.get("client_key", None)
        graceful_shutdown_timeout_seconds = options.get("graceful_shutdown_timeout_seconds", None)
        max_concurrent_workflow_tasks = options.get("max_concurrent_workflow_tasks", None)
        max_concurrent_activities = options.get("max_concurrent_activities", None)
        use_pydantic_converter = options["use_pydantic_converter"]
        target_memory_usage = options.get("target_memory_usage", None)
        target_cpu_usage = options.get("target_cpu_usage", None)
        activity_ramp_throttle_ms = options.get("activity_ramp_throttle_ms", None)
        health_port = options.get("health_port", None)
        health_max_idle_seconds = options.get("health_max_idle_seconds", None)
        disable_combined_metrics_server = options.get("disable_combined_metrics_server", False)

        try:
            workflows = list(WORKFLOWS_DICT[task_queue])
            activities = list(ACTIVITIES_DICT[task_queue])
        except KeyError:
            raise ValueError(f'Task queue "{task_queue}" not found in WORKFLOWS_DICT or ACTIVITIES_DICT')

        # Data-import source modules import vendor SDKs (google-ads, etc.) at module scope, and those
        # SDKs register protobuf descriptors into a process-global pool that rejects a second
        # registration of the same symbol. They must be imported exactly once per process. Do it here
        # — synchronously, at worker boot, on the main thread — for any queue that runs data syncs.
        # Deferring to the first SourceRegistry.get_source() at runtime (the lazy path) let the
        # registration recur and broke unrelated syncs with "duplicate symbol". Other workers never
        # import the vendor SDKs, so they keep their fast startup.
        if workflows_include_data_import_syncs(workflows):
            preload_data_import_sources()
            LOGGER.info(
                "warehouse_sources_reader_database_url",
                task_queue=task_queue,
                separate_reader_configured=(
                    settings.WAREHOUSE_SOURCES_READER_DATABASE_URL != settings.WAREHOUSE_SOURCES_DATABASE_URL
                ),
            )

        # Temporal keeps workflow tasks and activity tasks apart even on one queue name, so a workflows
        # worker and an activities worker on the same queue split its work between them. This runs after
        # the source preload, because an activities-only data-sync worker still runs the syncs.
        worker_role = WorkerRole(options["worker_role"])
        if worker_role == WorkerRole.WORKFLOWS:
            activities = []
        elif worker_role == WorkerRole.ACTIVITIES:
            workflows = []

        if options["client_key"]:
            options["client_key"] = "--SECRET--"

        structlog.reset_defaults()

        # enable faulthandler to print stack traces on segfaults
        faulthandler.enable()
        # `kill -USR1 <pid>` dumps every thread's stack to stderr and leaves the worker running. It
        # works while a thread holds the GIL, and in containers where py-spy cannot ptrace.
        faulthandler.register(signal.SIGUSR1)
        apply_hogql_shadow_sample_rate_override()

        metrics_port = int(options["metrics_port"])

        shutdown_task = None
        health_server: HealthCheckServer | None = None

        tag_queries(kind="temporal")

        # Max AI, tasks-agent, and wizard traces span the Django request and the Temporal activity that runs
        # the agent loop. Without the OTel plugin on the worker, every span emitted from an activity
        # is a root span and the conversation trace splits across disconnected pieces. Force-enable
        # for these queues so investigations don't depend on an operator flipping
        # TEMPORAL_OTEL_PLUGIN_ENABLED.
        enable_otel = (
            settings.TEMPORAL_OTEL_PLUGIN_ENABLED is True
            or task_queue
            in (
                settings.MAX_AI_TASK_QUEUE,
                settings.TASKS_TASK_QUEUE,
                settings.WIZARD_TASK_QUEUE,
                settings.DATA_MODELING_TASK_QUEUE,
            )
        ) and settings.OTEL_SERVICE_NAME is not None
        if enable_otel is True:
            # Mypy doesn't understand we have already checked settings.OTEL_SERVICE_NAME
            initialize_otel(settings.OTEL_SERVICE_NAME, settings.TEMPORAL_OTEL_LIBRARIES_TO_INSTRUMENT)  # type: ignore

        async def shutdown_all(
            worker: ManagedWorker, health_srv: HealthCheckServer | None, sig: signal.Signals
        ) -> None:
            """Shutdown worker and health server."""
            nonlocal shutdown_task

            logger.info("Signal %s received", sig)

            if worker.is_shutdown():
                logger.info("Temporal worker already shut down")
                return

            logger.info("Initiating shutdown")

            # Each activity that runs now holds this pod until it returns or the graceful shutdown
            # timeout ends, so this list shows what a slow shutdown waits on.
            running_activities = get_liveness_tracker().get_running_activities()
            now = time.time()
            logger.info("Activities running at shutdown", count=len(running_activities))
            for running in running_activities:
                logger.info(
                    "Activity running at shutdown",
                    activity_type=running.activity_type,
                    workflow_type=running.workflow_type,
                    workflow_id=running.workflow_id,
                    attempt=running.attempt,
                    running_seconds=round(now - running.started_at),
                )

            # Shutdown health server first so k8s stops sending traffic
            if health_srv:
                await health_srv.stop()

            zombie_exit: ZombieActivityExit | None = None
            if settings.TEMPORAL_WORKER_ZOMBIE_EXIT_ENABLED:
                zombie_exit = ZombieActivityExit(
                    tracker=get_liveness_tracker(),
                    grace_seconds=settings.TEMPORAL_WORKER_ZOMBIE_EXIT_GRACE_SECONDS,
                    task_queue=task_queue,
                )
                zombie_exit.start()

            # Then shutdown the worker
            try:
                await worker.shutdown()
            finally:
                if zombie_exit is not None:
                    zombie_exit.stop()

        def shutdown_on_signal(
            worker: ManagedWorker,
            health_srv: HealthCheckServer | None,
            sig: signal.Signals,
            loop: asyncio.AbstractEventLoop,
        ):
            """Signal handler that initiates shutdown."""
            nonlocal shutdown_task

            if shutdown_task is None:
                shutdown_task = loop.create_task(shutdown_all(worker, health_srv, sig))

        with asyncio.Runner() as runner:
            loop = runner.get_loop()
            otel_log_mirror = build_vision_log_mirror() if task_queue == settings.REPLAY_VISION_TASK_QUEUE else None
            internal_logs = InternalLogsSink.from_settings()
            stop_log_producer = configure_logger(
                loop=loop,
                otel_log_mirror=otel_log_mirror,
                internal_logs=internal_logs,
                log_sources=combined_registration().log_sources,
            )

            logger = LOGGER.bind(
                host=temporal_host,
                port=temporal_port,
                namespace=namespace,
                task_queue=task_queue,
                worker_role=worker_role,
                graceful_shutdown_timeout_seconds=graceful_shutdown_timeout_seconds,
                max_concurrent_workflow_tasks=max_concurrent_workflow_tasks,
                max_concurrent_activities=max_concurrent_activities,
                target_memory_usage=target_memory_usage,
                target_cpu_usage=target_cpu_usage,
                activity_ramp_throttle_ms=activity_ramp_throttle_ms,
                health_port=health_port,
                health_max_idle_seconds=health_max_idle_seconds,
                combined_metrics_server_enabled=not disable_combined_metrics_server,
                zombie_exit_enabled=settings.TEMPORAL_WORKER_ZOMBIE_EXIT_ENABLED,
                zombie_exit_grace_seconds=settings.TEMPORAL_WORKER_ZOMBIE_EXIT_GRACE_SECONDS,
            )
            logger.info("Starting Temporal Worker")

            worker = runner.run(
                create_worker(
                    temporal_host,
                    temporal_port,
                    metrics_port=metrics_port,
                    namespace=namespace,
                    task_queue=task_queue,
                    server_root_ca_cert=server_root_ca_cert,
                    client_cert=client_cert,
                    client_key=client_key,
                    workflows=workflows,
                    activities=activities,
                    graceful_shutdown_timeout=(
                        dt.timedelta(seconds=graceful_shutdown_timeout_seconds)
                        if graceful_shutdown_timeout_seconds is not None
                        else None
                    ),
                    max_concurrent_workflow_tasks=max_concurrent_workflow_tasks,
                    max_concurrent_activities=max_concurrent_activities,
                    metric_prefix=TASK_QUEUE_METRIC_PREFIXES.get(task_queue, None),
                    use_pydantic_converter=use_pydantic_converter,
                    target_memory_usage=target_memory_usage,
                    target_cpu_usage=target_cpu_usage,
                    activity_ramp_throttle=(
                        dt.timedelta(milliseconds=activity_ramp_throttle_ms)
                        if activity_ramp_throttle_ms is not None
                        else None
                    ),
                    enable_combined_metrics_server=not disable_combined_metrics_server,
                    enable_open_telemetry_plugin=enable_otel,
                )
            )

            # Create and start health check server
            if health_port and health_max_idle_seconds:
                # Without the liveness interceptor nothing ever feeds the tracker, so `idle_seconds`
                # is just process uptime and the probe 503s at `max_idle_seconds` on a perfectly
                # healthy worker — k8s then reaps every replica on a fixed cycle. Refuse to serve a
                # probe that can only ever fail; a worker that won't start is far louder than one
                # that restarts forever.
                if not is_task_queue_supported(task_queue, LivenessInterceptor):
                    raise CommandError(
                        f"Refusing to start the health server: task queue '{task_queue}' is not covered by "
                        f"LivenessInterceptor, so /healthz would report process uptime as idle time and fail "
                        f"after {health_max_idle_seconds}s regardless of worker health. Add the queue to "
                        f"LivenessInterceptor.task_queue, or unset TEMPORAL_HEALTH_PORT / "
                        f"TEMPORAL_HEALTH_MAX_IDLE_SECONDS for this deployment."
                    )

                health_server = HealthCheckServer(
                    port=health_port,
                    liveness_tracker=get_liveness_tracker(),
                    max_idle_seconds=health_max_idle_seconds,
                )
                runner.run(health_server.start())
            else:
                logger.warning(
                    f"No healthcheck server due to health_port={health_port} and health_max_idle_seconds={health_max_idle_seconds}"
                )

            signal_listener = ShutdownSignalListener()
            signal_listener.install()

            async def run_until_worker_stops() -> None:
                async def shut_down_on_first_signal() -> None:
                    sig = await signal_listener.wait()
                    shutdown_on_signal(worker=worker, health_srv=health_server, sig=sig, loop=loop)

                signal_watcher = asyncio.create_task(shut_down_on_first_signal())
                try:
                    await worker.run()
                finally:
                    _ = signal_watcher.cancel()

            runner.run(run_until_worker_stops())

            if shutdown_task:
                logger.info("Waiting on shutdown_task")
                _ = runner.run(asyncio.wait([shutdown_task]))
                logger.info("Finished Temporal worker shutdown")

                # The logger's own shutdown hook waits on an activity context, which this loop never has.
                # Only workers that send internal logs run this, so other workers shut down as before.
                if internal_logs is not None and stop_log_producer is not None:
                    runner.run(stop_log_producer())

                logger.info("Listing active threads at shutdown:")
                for t in threading.enumerate():
                    logger.info(
                        "Thread still alive at shutdown",
                        thread_name=t.name,
                        daemon=t.daemon,
                        ident=t.ident,
                    )

                # _something_ is preventing clean exit after worker shutdown
                logger.info("Temporal Worker has shut down, starting hard exit timer of 5 mins")

                def hard_exit():
                    logger.info("Hard exiting")
                    os._exit(0)

                timer = threading.Timer(60 * 5, hard_exit)
                timer.daemon = True
                timer.start()
