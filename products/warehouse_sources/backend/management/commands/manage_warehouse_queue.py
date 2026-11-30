"""Ops tooling for the v3 warehouse sources load queue.

Inspect queue state, count batches whose state disagrees with their job's,
manually fail wedged runs, and force-release stuck coordination state (group
leases, the v3 Redis pipeline lock) from a toolbox pod. Mutating actions are
dry-run by default and mirror the consumer's own fail/reconcile semantics.
"""

import sys
import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

import psycopg
import structlog

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.sync_teardown import teardown_run
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.queues import (
    active_queue_url,
    draining_queue_url,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.sync_lock import (
    get_v3_pipeline_lock_holder,
    release_v3_pipeline_lock,
)
from products.warehouse_sources_queue.backend.core.queue_migration import get_drain_status
from products.warehouse_sources_queue.backend.sdk import (
    PARTITION_PRUNING_INTERVAL,
    RECOVERY_GRACE_SECONDS,
    TAKEOVER_STALE_THRESHOLD_SECONDS,
    ActiveRunRef,
    BatchQueue,
)

logger = structlog.get_logger(__name__)

DEFAULT_FAIL_REASON = "manually failed via manage_warehouse_queue"
DEFAULT_MISMATCH_REASON = "reconciled via manage_warehouse_queue check-mismatches"
MAX_RUNS_DEFAULT = 20
PRINT_LIMIT = 50
DRY_RUN_MESSAGE = "Dry run - no changes written. Re-run with --live-run to apply."

QueueType = type[BatchQueue]


@dataclass(frozen=True)
class Scope:
    """Resolved targeting: which slice of the queue an action applies to."""

    team_id: int | None = None
    schema_ids: list[str] | None = None
    source_type: str | None = None  # set only for source-type-only targeting (resolved queue-first)
    run_uuid: str | None = None


@dataclass(frozen=True)
class FailTarget:
    """A run (or queue-less Running job) selected for fail-run."""

    run_uuid: str | None
    job_id: str
    team_id: int
    schema_id: str | None
    source_id: str | None
    workflow_run_id: str | None
    pending_batches: int
    total_batches: int
    # Newest queue activity for queue-visible runs; job creation time for
    # job-only targets (there is no queue activity to measure).
    last_activity_at: datetime


class Command(BaseCommand):
    help = (
        "Manage the v3 warehouse sources load queue: inspect state (status), count batches "
        "whose state disagrees with their job's (check-mismatches), manually fail wedged runs "
        "(fail-run/cancel), or force-release stuck group leases and v3 Redis "
        "pipeline locks (release-locks). Mutating actions are dry-run unless --live-run is given."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--queue",
            choices=["active", "draining"],
            default="active",
            help=(
                "Which queue to act on. 'draining' is the old queue of a queue migration "
                "(WAREHOUSE_SOURCES_DRAINING_DATABASE_URL). Default: active"
            ),
        )
        subparsers = parser.add_subparsers(dest="action", required=True)

        subparsers.add_parser(
            "migration-status",
            help="During a queue migration, show how much work each queue still holds (read-only)",
        )

        status = subparsers.add_parser("status", help="Show queue state (read-only)")
        self._add_target_args(status)
        status.add_argument(
            "--stale-grace-seconds",
            type=int,
            default=RECOVERY_GRACE_SECONDS,
            help="Age threshold for reporting stale 'executing' batches",
        )

        fail_run = subparsers.add_parser(
            "fail-run",
            aliases=["cancel"],
            help="Fail wedged runs: mark pending batches failed, mark the job Failed, release locks",
        )
        self._add_target_args(fail_run)
        fail_run.add_argument("--reason", type=str, default=DEFAULT_FAIL_REASON, help="Recorded as the job's error")
        fail_run.add_argument("--live-run", action="store_true", help="Apply changes (default is dry-run)")
        fail_run.add_argument("--yes", action="store_true", help="Skip interactive confirmation")
        fail_run.add_argument(
            "--max-runs",
            type=int,
            default=MAX_RUNS_DEFAULT,
            help=f"Abort if more than this many runs match (default {MAX_RUNS_DEFAULT})",
        )
        fail_run.add_argument(
            "--only-stuck",
            action="store_true",
            help="Only target runs that look wedged: no queue activity for --stuck-grace-seconds "
            "(job-only targets qualify by how long the job has been Running). May be used without "
            "other targeting flags to sweep everything in the queue.",
        )
        fail_run.add_argument(
            "--stuck-grace-seconds",
            type=int,
            default=TAKEOVER_STALE_THRESHOLD_SECONDS,
            help="Quiet time before --only-stuck treats a run as wedged "
            f"(default {TAKEOVER_STALE_THRESHOLD_SECONDS}s, the lock-takeover staleness threshold)",
        )
        fail_run.add_argument(
            "--cancel-workflow",
            action="store_true",
            help="Also request cancellation of each run's Temporal workflow",
        )
        # Temporal connection overrides (same flags as start_temporal_workflow): ops pods
        # often lack the worker pods' TEMPORAL_* env, so settings-based sync_connect
        # fails DNS there and the operator must point at the cluster explicitly.
        fail_run.add_argument(
            "--temporal-host",
            default=settings.TEMPORAL_HOST,
            help="Hostname for Temporal scheduler (with --cancel-workflow)",
        )
        fail_run.add_argument(
            "--temporal-port",
            default=settings.TEMPORAL_PORT,
            help="Port for Temporal scheduler (with --cancel-workflow)",
        )
        fail_run.add_argument(
            "--namespace",
            default=settings.TEMPORAL_NAMESPACE,
            help="Temporal namespace to connect to (with --cancel-workflow)",
        )
        fail_run.add_argument("--server-root-ca-cert", default=None, help="Optional root server CA cert")
        fail_run.add_argument("--client-cert", default=settings.TEMPORAL_CLIENT_CERT, help="Optional client cert")
        fail_run.add_argument("--client-key", default=settings.TEMPORAL_CLIENT_KEY, help="Optional client key")
        fail_run.add_argument(
            "--force",
            action="store_true",
            help="Also delete LIVE group leases (skipped by default - a healthy pod may hold them)",
        )

        mismatches = subparsers.add_parser(
            "check-mismatches",
            help="Count batches whose queue state disagrees with their ExternalDataJob's status",
        )
        self._add_target_args(mismatches)
        mismatches.add_argument(
            "--grace-seconds",
            type=int,
            default=RECOVERY_GRACE_SECONDS,
            help="Ignore mismatches younger than this - a job can go terminal moments before the "
            f"consumer writes its last batch status (default {RECOVERY_GRACE_SECONDS}s)",
        )
        mismatches.add_argument(
            "--reason", type=str, default=DEFAULT_MISMATCH_REASON, help="Recorded as the job's error when repairing"
        )
        mismatches.add_argument("--live-run", action="store_true", help="Repair what was found (default is dry-run)")
        mismatches.add_argument("--yes", action="store_true", help="Skip interactive confirmation")
        mismatches.add_argument(
            "--max-runs",
            type=int,
            default=MAX_RUNS_DEFAULT,
            help=f"Abort the repair if more than this many mismatches were found (default {MAX_RUNS_DEFAULT})",
        )
        mismatches.add_argument(
            "--force",
            action="store_true",
            help="Also delete LIVE group leases while repairing (skipped by default)",
        )

        release = subparsers.add_parser(
            "release-locks",
            help="Force-release group leases and/or v3 Redis pipeline locks left behind by dead pods",
        )
        self._add_target_args(release)
        release.add_argument("--leases-only", action="store_true", help="Only release Postgres group leases")
        release.add_argument("--redis-only", action="store_true", help="Only release v3 Redis pipeline locks")
        release.add_argument("--live-run", action="store_true", help="Apply changes (default is dry-run)")
        release.add_argument("--yes", action="store_true", help="Skip interactive confirmation")
        release.add_argument(
            "--force",
            action="store_true",
            help="Also release live leases / locks that look owned by a Running job (may abort healthy work)",
        )

    @staticmethod
    def _add_target_args(parser: CommandParser) -> None:
        parser.add_argument("--team-id", type=int, help="Scope by team")
        parser.add_argument("--schema-id", type=str, help="Scope by schema (requires --team-id)")
        parser.add_argument("--source-id", type=str, help="Scope by source (requires --team-id)")
        parser.add_argument(
            "--source-type", type=str, help="Scope by source type, e.g. Stripe (alone or with --team-id)"
        )
        parser.add_argument("--run-uuid", type=str, help="Target one queue run directly (no other targeting flags)")

    def handle(self, *args: Any, **options: Any) -> None:
        action = options["action"]
        if action == "cancel":
            action = "fail-run"

        if action == "migration-status":
            self._handle_migration_status()
            return

        queue_url = active_queue_url()
        if options.get("queue") == "draining":
            draining = draining_queue_url()
            if draining is None:
                raise CommandError("--queue draining needs WAREHOUSE_SOURCES_DRAINING_DATABASE_URL")
            queue_url = draining

        with psycopg.connect(queue_url, autocommit=True) as conn:
            if action == "status":
                self._handle_status(conn, options, queue=BatchQueue)
            elif action == "fail-run":
                self._handle_fail_run(conn, options, queue=BatchQueue)
            elif action == "check-mismatches":
                self._handle_check_mismatches(conn, options, queue=BatchQueue)
            elif action == "release-locks":
                self._handle_release_locks(conn, options, queue=BatchQueue)

    def _handle_migration_status(self) -> None:
        draining = draining_queue_url()
        if draining is None:
            self.stdout.write("No queue migration is running: WAREHOUSE_SOURCES_DRAINING_DATABASE_URL is not set.")
            return
        for name, queue_url in (("draining", draining), ("active", active_queue_url())):
            with psycopg.connect(queue_url, autocommit=True) as conn:
                status = get_drain_status(conn)
            last_insert = (
                "never" if status.seconds_since_last_insert is None else f"{status.seconds_since_last_insert:.0f}s ago"
            )
            self.stdout.write(
                f"{name}: live_batches={status.live_batches} open_runs={status.open_runs} last_insert={last_insert}"
            )
            if name == "draining":
                if not status.drained:
                    self.stdout.write("draining queue still holds work: keep its loaders running")
                elif not status.quiet:
                    self.stdout.write(
                        "draining queue is empty, but a batch arrived in the last hour: "
                        "a producer may still write to it, so check again later"
                    )
                else:
                    self.stdout.write("draining queue is empty: the migration can finish")

    # -- targeting --------------------------------------------------------------

    def _resolve_scope(self, options: dict[str, Any], *, allow_empty: bool) -> Scope:
        team_id = options.get("team_id")
        schema_id = options.get("schema_id")
        source_id = options.get("source_id")
        source_type = options.get("source_type")
        run_uuid = options.get("run_uuid")

        if run_uuid:
            if any([team_id, schema_id, source_id, source_type]):
                raise CommandError("--run-uuid targets one run directly; don't combine it with other targeting flags")
            return Scope(run_uuid=run_uuid)

        if (schema_id or source_id) and not team_id:
            raise CommandError("--schema-id and --source-id require --team-id")

        if team_id is None and source_type is None:
            if not allow_empty:
                raise CommandError(
                    "Provide targeting flags: --team-id (optionally with --schema-id/--source-id/--source-type), "
                    "--source-type alone, or --run-uuid (fail-run may instead sweep unscoped with --only-stuck)"
                )
            return Scope()

        if team_id is not None:
            schema_ids = self._resolve_schema_ids(
                team_id=team_id, schema_id=schema_id, source_id=source_id, source_type=source_type
            )
            return Scope(team_id=team_id, schema_ids=schema_ids)

        return Scope(source_type=source_type)

    def _resolve_schema_ids(
        self, *, team_id: int, schema_id: str | None, source_id: str | None, source_type: str | None
    ) -> list[str] | None:
        """Resolve team-scoped targeting flags to queue schema_ids via the main DB. None = whole team."""
        if schema_id:
            if not ExternalDataSchema.objects.filter(team_id=team_id, id=schema_id).exists():
                raise CommandError(f"No schema {schema_id!r} for team {team_id}")
            return [schema_id]
        if source_id:
            ids = list(
                ExternalDataSchema.objects.filter(team_id=team_id, source_id=source_id).values_list("id", flat=True)
            )
            if not ids:
                raise CommandError(f"No schemas for source {source_id!r} in team {team_id}")
            return [str(i) for i in ids]
        if source_type:
            ids = list(
                ExternalDataSchema.objects.filter(team_id=team_id, source__source_type__iexact=source_type).values_list(
                    "id", flat=True
                )
            )
            if not ids:
                raise CommandError(f"No schemas with source type {source_type!r} in team {team_id}")
            return [str(i) for i in ids]
        return None

    def _filter_runs_by_source_type(self, runs: list[ActiveRunRef], source_type: str) -> list[ActiveRunRef]:
        """Post-filter queue runs for source-type-only targeting (queue-first, then one main-DB lookup)."""
        source_ids = {r.source_id for r in runs if r.source_id}
        if not source_ids:
            return []
        matching = {
            str(pk)
            for pk in ExternalDataSource.objects.filter(id__in=source_ids, source_type__iexact=source_type).values_list(
                "id", flat=True
            )
        }
        return [r for r in runs if r.source_id in matching]

    def _running_v3_jobs(self, scope: Scope) -> list[ExternalDataJob]:
        """Main-DB branch of "active": Running V3 jobs in scope (some may have nothing in the queue)."""
        jobs = ExternalDataJob.objects.filter(
            status=ExternalDataJob.Status.RUNNING,
            pipeline_version=ExternalDataJob.PipelineVersion.V3,
        )
        if scope.team_id is not None:
            jobs = jobs.filter(team_id=scope.team_id)
        if scope.schema_ids is not None:
            jobs = jobs.filter(schema_id__in=scope.schema_ids)
        if scope.source_type is not None:
            jobs = jobs.filter(pipeline__source_type__iexact=scope.source_type)
        return list(jobs)

    def _collect_fail_targets(
        self, conn: psycopg.Connection[Any], scope: Scope, *, queue: QueueType
    ) -> list[FailTarget]:
        runs = queue.get_active_runs(
            conn,
            team_id=scope.team_id,
            schema_ids=scope.schema_ids,
            run_uuid=scope.run_uuid,
            only_pending=scope.run_uuid is None,
        )
        if scope.source_type:
            runs = self._filter_runs_by_source_type(runs, scope.source_type)

        targets = [
            FailTarget(
                run_uuid=r.run_uuid,
                job_id=r.job_id,
                team_id=r.team_id,
                schema_id=r.schema_id,
                source_id=r.source_id,
                workflow_run_id=r.workflow_run_id,
                pending_batches=r.pending_batches,
                total_batches=r.total_batches,
                last_activity_at=r.latest_activity_at,
            )
            for r in runs
        ]

        if scope.run_uuid:
            if not targets:
                message = (
                    f"Run {scope.run_uuid!r} has no batches inside the queue retention window "
                    f"({PARTITION_PRUNING_INTERVAL}) - nothing to fail."
                )
                message += " If its ExternalDataJob is stuck in Running, target it via --team-id/--schema-id instead."
                raise CommandError(message)
            return targets

        # Running jobs the queue knows nothing about (producer died before enqueueing,
        # or the job-status write never landed after the batches went terminal).
        known_job_ids = {t.job_id for t in targets}
        for job in self._running_v3_jobs(scope):
            if str(job.id) in known_job_ids:
                continue
            targets.append(
                FailTarget(
                    run_uuid=None,
                    job_id=str(job.id),
                    team_id=job.team_id,
                    schema_id=str(job.schema_id) if job.schema_id else None,
                    source_id=str(job.pipeline_id) if job.pipeline_id else None,
                    workflow_run_id=job.workflow_run_id,
                    pending_batches=0,
                    total_batches=0,
                    last_activity_at=job.created_at,
                )
            )
        return targets

    # -- fail-run ---------------------------------------------------------------

    def _handle_fail_run(self, conn: psycopg.Connection[Any], options: dict[str, Any], *, queue: QueueType) -> None:
        cancel_workflow: bool = options["cancel_workflow"]

        scope = self._resolve_scope(options, allow_empty=options["only_stuck"])
        reason: str = options["reason"]
        live_run: bool = options["live_run"]
        force: bool = options["force"]

        targets = self._collect_fail_targets(conn, scope, queue=queue)
        if options["only_stuck"]:
            targets, skipped_active = self._filter_stuck(targets, grace_seconds=options["stuck_grace_seconds"])
            if skipped_active:
                self.stdout.write(
                    f"--only-stuck: skipped {skipped_active} run(s) with queue activity within "
                    f"the last {options['stuck_grace_seconds']}s."
                )
        if not targets:
            self.stdout.write("No active runs match - nothing to fail.")
            return

        max_runs: int = options["max_runs"]
        if len(targets) > max_runs:
            raise CommandError(
                f"{len(targets)} runs match, above the --max-runs cap of {max_runs}. "
                "Narrow the targeting or raise --max-runs explicitly."
            )

        jobs_by_id = {str(j.id): j for j in ExternalDataJob.objects.filter(id__in=[t.job_id for t in targets])}

        # Read-only lock/lease state so the dry-run preview is honest about what release will do.
        leases_by_pair = {
            (lease.team_id, lease.schema_id): lease
            for lease in queue.get_leases(conn, schema_ids=sorted({t.schema_id for t in targets if t.schema_id}))
        }

        verb = "Would fail" if not live_run else "Failing"
        self.stdout.write(f"{verb} {len(targets)} run(s):")
        for t in targets:
            job = jobs_by_id.get(t.job_id)
            job_status = job.status if job else "<job not found>"
            queue_note = (
                f"pending_batches={t.pending_batches}/{t.total_batches}"
                if t.run_uuid
                else "no queue batches in retention window (job-only)"
            )
            activity = self._age(t.last_activity_at) + " ago"
            self.stdout.write(
                f"  run={t.run_uuid or '-'} job={t.job_id} (status={job_status}) team={t.team_id} "
                f"schema={t.schema_id or '-'} {queue_note} last_activity={activity} "
                f"workflow_run_id={t.workflow_run_id or '-'}"
            )
            if t.schema_id:
                notes = []
                if t.workflow_run_id:
                    holder = get_v3_pipeline_lock_holder(t.team_id, t.schema_id)
                    if holder is None:
                        notes.append("redis lock unheld")
                    elif holder == t.workflow_run_id:
                        notes.append("redis lock held by this run (will release)")
                    else:
                        notes.append(f"redis lock held by a different token ({holder!r}) - will not release")
                lease = leases_by_pair.get((t.team_id, t.schema_id))
                if lease is not None:
                    if lease.is_live and not force:
                        notes.append("lease LIVE - will skip; a healthy pod may hold it (use --force to delete)")
                    else:
                        liveness = "LIVE (forced)" if lease.is_live else f"expired {self._age(lease.expires_at)} ago"
                        notes.append(f"lease {liveness} (will delete)")
                if notes:
                    self.stdout.write(f"    -> {'; '.join(notes)}")

        if not live_run:
            self.stdout.write(DRY_RUN_MESSAGE)
            return

        self._confirm(f"Fail {len(targets)} run(s)? Type 'fail' to continue: ", "fail", yes=options["yes"])

        for t in targets:
            self.stdout.write(f"run={t.run_uuid or '-'} job={t.job_id}:")
            self._fail_target(conn, t, reason=reason, queue=queue)
            logger.info(
                "manage_warehouse_queue_fail_run",
                run_uuid=t.run_uuid,
                job_id=t.job_id,
                team_id=t.team_id,
                external_data_schema_id=t.schema_id,
                reason=reason,
            )

        if cancel_workflow:
            self._cancel_workflows(options, [jobs_by_id.get(t.job_id) for t in targets])

        released, skipped_live = self._release_leases_for(conn, targets, queue=queue, force=force)
        summary = f"Done. Released {released} group lease(s)."
        if skipped_live:
            summary += f" Skipped {skipped_live} LIVE lease(s)."
        self.stdout.write(self.style.SUCCESS(summary))

    def _release_leases_for(
        self, conn: psycopg.Connection[Any], targets: list[FailTarget], *, queue: QueueType, force: bool
    ) -> tuple[int, int]:
        """Drop the group leases the just-failed targets held. Returns (released, skipped_live)."""
        pair_set = {(t.team_id, t.schema_id) for t in targets if t.schema_id}
        # Re-read lease state after the fail writes: gate liveness on what holds now,
        # not on the preview snapshot, so a lease acquired mid-operation counts as live.
        leases_to_delete: list[tuple[int, str]] = []
        skipped_live = 0
        for lease in queue.get_leases(conn, schema_ids=sorted({schema_id for _, schema_id in pair_set})):
            if (lease.team_id, lease.schema_id) not in pair_set:
                continue
            if lease.is_live and not force:
                skipped_live += 1
                self.stdout.write(
                    self.style.WARNING(
                        f"  lease team={lease.team_id} schema={lease.schema_id} is LIVE "
                        f"(expires {lease.expires_at.isoformat()}, owner {lease.owner_token}) - "
                        "skipped; a healthy pod may hold it. Use --force to release anyway."
                    )
                )
                continue
            leases_to_delete.append((lease.team_id, lease.schema_id))
        return queue.force_release_leases(conn, pairs=leases_to_delete), skipped_live

    @staticmethod
    def _filter_stuck(targets: list[FailTarget], *, grace_seconds: int) -> tuple[list[FailTarget], int]:
        """Keep targets whose last queue activity (or job creation, for job-only
        targets) is older than ``grace_seconds``. Returns (stuck, skipped_count)."""
        cutoff = datetime.now(UTC) - timedelta(seconds=grace_seconds)
        stuck = [t for t in targets if t.last_activity_at <= cutoff]
        return stuck, len(targets) - len(stuck)

    def _fail_target(
        self,
        conn: psycopg.Connection[Any],
        target: FailTarget,
        *,
        reason: str,
        queue: QueueType,
    ) -> None:
        """Run the shared teardown core (also used by the disable-sync Celery task) and report each step."""
        outcome = teardown_run(
            conn,
            run_uuid=target.run_uuid,
            job_id=target.job_id,
            team_id=target.team_id,
            schema_id=target.schema_id,
            workflow_run_id=target.workflow_run_id,
            reason=reason,
            queue=queue,
        )

        if target.run_uuid:
            if outcome.queue_write_failed:
                self.stdout.write(self.style.ERROR("  queue: FAILED to write failed statuses (see logs)"))
            else:
                self.stdout.write(f"  queue: marked {outcome.batches_failed} pending batch(es) failed")

        if outcome.job_transitioned is None:
            self.stdout.write(self.style.ERROR("  job: FAILED to update status (see logs)"))
        elif outcome.job_transitioned:
            self.stdout.write("  job: marked Failed")
        else:
            self.stdout.write("  job: already terminal - left unchanged")

        if target.workflow_run_id and target.schema_id:
            if outcome.lock_released:
                self.stdout.write("  redis lock: released")
            elif outcome.lock_holder is None:
                self.stdout.write("  redis lock: not held")
            else:
                self.stdout.write(
                    self.style.WARNING(
                        f"  redis lock: held by a different token ({outcome.lock_holder!r}) - a newer run may own it; "
                        "use release-locks if it is genuinely stale"
                    )
                )

    def _cancel_workflows(self, options: dict[str, Any], jobs: list[ExternalDataJob | None]) -> None:
        """Cancel each job's Temporal workflow over a single client connection.

        Connects with the command's --temporal-host/--temporal-port/--namespace/cert
        options rather than sync_connect(), and once for the whole batch rather than
        per workflow.
        """
        # Deferred: pulls in the Temporal client stack, only needed with --cancel-workflow.
        from temporalio.service import RPCError  # noqa: PLC0415

        from posthog.temporal.common.client import connect  # noqa: PLC0415

        workflow_ids: list[str] = []
        for job in jobs:
            if job is None or not job.workflow_id:
                self.stdout.write(self.style.WARNING("temporal: a job has no workflow_id - skipped"))
            elif job.workflow_id not in workflow_ids:
                workflow_ids.append(job.workflow_id)
        if not workflow_ids:
            return

        async def _cancel_all() -> None:
            client = await connect(
                options["temporal_host"],
                options["temporal_port"],
                options["namespace"],
                server_root_ca_cert=options["server_root_ca_cert"],
                client_cert=options["client_cert"],
                client_key=options["client_key"],
            )
            for workflow_id in workflow_ids:
                try:
                    await client.get_workflow_handle(workflow_id).cancel()
                    self.stdout.write(f"temporal: cancellation requested for {workflow_id}")
                except RPCError as e:
                    self.stdout.write(
                        self.style.WARNING(f"temporal: cancellation failed for {workflow_id} ({e.message})")
                    )
                except Exception:
                    logger.exception("manage_warehouse_queue_temporal_cancel_failed", workflow_id=workflow_id)
                    self.stdout.write(self.style.ERROR(f"temporal: cancellation failed for {workflow_id} (see logs)"))

        try:
            asyncio.run(_cancel_all())
        except Exception:
            logger.exception("manage_warehouse_queue_temporal_connect_failed", host=options["temporal_host"])
            self.stdout.write(
                self.style.ERROR(
                    f"temporal: could not connect to {options['temporal_host']}:{options['temporal_port']} - "
                    f"no workflows cancelled. If this pod's TEMPORAL_* env doesn't point at the cluster, pass "
                    "--temporal-host/--temporal-port/--namespace (and certs) explicitly, as with "
                    "start_temporal_workflow."
                )
            )

    # -- check-mismatches -------------------------------------------------------

    def _handle_check_mismatches(
        self, conn: psycopg.Connection[Any], options: dict[str, Any], *, queue: QueueType
    ) -> None:
        """Report (and optionally repair) runs whose queue state disagrees with their job's status.

        The queue and the ExternalDataJob live in different databases with no FK
        between them, so nothing enforces agreement. Three ways they can diverge:

          A. the job went terminal but the queue still holds non-terminal batches
          B. the job is still Running with nothing left pending in the queue
          C. batches reference a job_id that has no row in the main DB

        A and B are the two halves of the consumers' own reconcile loop, so
        repair reuses ``_fail_target`` rather than a second code path. C is
        reported only: the job may have been hard-deleted or the id may be
        corrupt, and guessing is worse than surfacing it.
        """
        scope = self._resolve_scope(options, allow_empty=True)
        grace: int = options["grace_seconds"]
        live_run: bool = options["live_run"]

        targets = self._collect_fail_targets(conn, scope, queue=queue)
        jobs_by_id = {str(j.id): j for j in ExternalDataJob.objects.filter(id__in=[t.job_id for t in targets])}

        class_a: list[FailTarget] = []
        class_b: list[FailTarget] = []
        class_c: list[FailTarget] = []
        for t in targets:
            if t.run_uuid is None:
                class_b.append(t)
                continue
            if t.pending_batches == 0:
                # Only reachable under --run-uuid, which reads terminal runs too.
                continue
            job = jobs_by_id.get(t.job_id)
            if job is None:
                class_c.append(t)
            elif job.status != ExternalDataJob.Status.RUNNING:
                class_a.append(t)

        class_a, skipped_a = self._filter_stuck(class_a, grace_seconds=grace)
        class_b, skipped_b = self._filter_stuck(class_b, grace_seconds=grace)
        class_c, skipped_c = self._filter_stuck(class_c, grace_seconds=grace)
        skipped = skipped_a + skipped_b + skipped_c

        self.stdout.write(self.style.MIGRATE_HEADING(f"Mismatches (grace {grace}s)"))
        a_batches = sum(t.pending_batches for t in class_a)
        c_batches = sum(t.pending_batches for t in class_c)
        self.stdout.write(f"  A: terminal job, non-terminal batches   {len(class_a)} run(s), {a_batches} batch(es)")
        by_status: dict[str, list[FailTarget]] = {}
        for t in class_a:
            job = jobs_by_id.get(t.job_id)
            by_status.setdefault(job.status if job else "?", []).append(t)
        for status in sorted(by_status):
            group = by_status[status]
            self.stdout.write(f"       {status}: {len(group)} runs / {sum(t.pending_batches for t in group)} batches")
        self.stdout.write(f"  B: Running job, nothing pending         {len(class_b)} job(s)")
        self.stdout.write(f"  C: batches referencing a missing job    {len(class_c)} run(s), {c_batches} batch(es)")
        if skipped:
            self.stdout.write(f"  skipped (within grace): {skipped}")

        for label, group in (("A", class_a), ("B", class_b), ("C", class_c)):
            if not group:
                continue
            self.stdout.write(self.style.MIGRATE_HEADING(f"Class {label} detail ({len(group)})"))
            for t in group[:PRINT_LIMIT]:
                job = jobs_by_id.get(t.job_id)
                job_status = job.status if job else "<job not found>"
                queue_note = (
                    f"pending={t.pending_batches}/{t.total_batches}"
                    if t.run_uuid
                    else "no queue batches in retention window"
                )
                self.stdout.write(
                    f"  run={t.run_uuid or '-'} job={t.job_id} (status={job_status}) team={t.team_id} "
                    f"schema={t.schema_id or '-'} {queue_note} last_activity={self._age(t.last_activity_at)} ago "
                    f"workflow_run_id={t.workflow_run_id or '-'}"
                )
            if len(group) > PRINT_LIMIT:
                self.stdout.write(f"  ... and {len(group) - PRINT_LIMIT} more")

        repairable = class_a + class_b
        if not repairable:
            if not class_c:
                self.stdout.write(self.style.SUCCESS("No mismatches in scope."))
            else:
                self.stdout.write("Class C is reported only - resolve the missing jobs by hand.")
            return

        if not live_run:
            self.stdout.write(f"Would repair {len(repairable)} mismatch(es) (class A and B). {DRY_RUN_MESSAGE}")
            return

        max_runs: int = options["max_runs"]
        if len(repairable) > max_runs:
            raise CommandError(
                f"{len(repairable)} repairable mismatches, above the --max-runs cap of {max_runs}. "
                "Narrow the targeting or raise --max-runs explicitly."
            )

        reason: str = options["reason"]
        self._confirm(f"Repair {len(repairable)} mismatch(es)? Type 'fail' to continue: ", "fail", yes=options["yes"])

        repaired: list[FailTarget] = []
        raced = 0
        for t in repairable:
            # Class B is a job-only snapshot taken during collection. Re-check that
            # the queue still holds nothing pending for this job before failing it:
            # a consumer that enqueued batches since then has turned it back into a
            # healthy Running job, and failing it now would create the class A
            # mismatch this command exists to fix.
            if t.run_uuid is None and self._job_has_pending_batches(conn, t, queue=queue):
                self.stdout.write(
                    self.style.WARNING(
                        f"job={t.job_id}: batches enqueued since detection - no longer a class B mismatch, skipped"
                    )
                )
                raced += 1
                continue
            self.stdout.write(f"run={t.run_uuid or '-'} job={t.job_id}:")
            self._fail_target(conn, t, reason=reason, queue=queue)
            repaired.append(t)
            logger.info(
                "manage_warehouse_queue_check_mismatches",
                run_uuid=t.run_uuid,
                job_id=t.job_id,
                team_id=t.team_id,
                external_data_schema_id=t.schema_id,
                mismatch_class="B" if t.run_uuid is None else "A",
                reason=reason,
            )

        # Only release leases for jobs we actually failed - a raced-back class B job
        # is live work whose lease must stay put.
        released, skipped_live = self._release_leases_for(conn, repaired, queue=queue, force=options["force"])
        summary = f"Done. Repaired {len(repaired)} mismatch(es), released {released} group lease(s)."
        if raced:
            summary += f" Skipped {raced} that raced back to healthy."
        if skipped_live:
            summary += f" Skipped {skipped_live} LIVE lease(s)."
        self.stdout.write(self.style.SUCCESS(summary))

    def _job_has_pending_batches(self, conn: psycopg.Connection[Any], target: FailTarget, *, queue: QueueType) -> bool:
        """True if the queue now holds non-terminal batches for this job's schema.

        Used to re-check a class B (job-only) target at repair time so a job that
        enqueued work between detection and now is not failed out from under a live
        consumer.
        """
        if target.schema_id is None:
            return False
        runs = queue.get_active_runs(conn, team_id=target.team_id, schema_ids=[target.schema_id], only_pending=True)
        return any(str(r.job_id) == target.job_id for r in runs)

    # -- release-locks ----------------------------------------------------------

    def _handle_release_locks(
        self, conn: psycopg.Connection[Any], options: dict[str, Any], *, queue: QueueType
    ) -> None:
        if options["leases_only"] and options["redis_only"]:
            raise CommandError("--leases-only and --redis-only are mutually exclusive")
        scope = self._resolve_scope(options, allow_empty=False)
        if scope.run_uuid:
            raise CommandError("release-locks targets (team, schema) pairs; --run-uuid is not supported here")

        pairs = self._resolve_lock_pairs(conn, scope, queue=queue)
        if not pairs:
            self.stdout.write("No (team, schema) pairs in scope - nothing to release.")
            return

        live_run: bool = options["live_run"]
        force: bool = options["force"]
        check_leases = not options["redis_only"]
        check_redis = not options["leases_only"]

        # workflow_run_ids of Running jobs, per schema: a redis lock held by one of
        # these tokens belongs to live work and needs --force.
        running_tokens: dict[str, set[str]] = {}
        if check_redis:
            for job in self._running_v3_jobs(scope):
                if job.schema_id and job.workflow_run_id:
                    running_tokens.setdefault(str(job.schema_id), set()).add(job.workflow_run_id)

        leases_to_delete: list[tuple[int, str]] = []
        if check_leases:
            leases = queue.get_leases(conn, schema_ids=[schema_id for _, schema_id in pairs])
            for lease in leases:
                if lease.is_live and not force:
                    self.stdout.write(
                        self.style.WARNING(
                            f"  lease team={lease.team_id} schema={lease.schema_id} is LIVE "
                            f"(expires {lease.expires_at.isoformat()}, owner {lease.owner_token}) - "
                            "skipped; a healthy pod may hold it. Use --force to release anyway."
                        )
                    )
                    continue
                liveness = "LIVE (forced)" if lease.is_live else f"expired {self._age(lease.expires_at)} ago"
                self.stdout.write(f"  lease team={lease.team_id} schema={lease.schema_id}: {liveness} - release")
                leases_to_delete.append((lease.team_id, lease.schema_id))

        redis_to_release: list[tuple[int, str, str]] = []
        if check_redis:
            for team_id, schema_id in pairs:
                holder = get_v3_pipeline_lock_holder(team_id, schema_id)
                if holder is None:
                    continue
                if holder in running_tokens.get(schema_id, set()) and not force:
                    self.stdout.write(
                        self.style.WARNING(
                            f"  redis lock team={team_id} schema={schema_id} is held by a Running job "
                            f"({holder!r}) - skipped. Use --force to release anyway."
                        )
                    )
                    continue
                self.stdout.write(f"  redis lock team={team_id} schema={schema_id}: held by {holder!r} - release")
                redis_to_release.append((team_id, schema_id, holder))

        if not leases_to_delete and not redis_to_release:
            self.stdout.write("Nothing releasable in scope.")
            return

        if not live_run:
            self.stdout.write(DRY_RUN_MESSAGE)
            return

        self._confirm(
            f"Release {len(leases_to_delete)} lease(s) and {len(redis_to_release)} redis lock(s)? "
            "Type 'release' to continue: ",
            "release",
            yes=options["yes"],
        )

        released_leases = queue.force_release_leases(conn, pairs=leases_to_delete)
        released_locks = 0
        for team_id, schema_id, holder in redis_to_release:
            # Token-compared delete: if a new run grabbed the lock since we read the
            # holder, the release is a no-op rather than breaking the new run.
            if release_v3_pipeline_lock(team_id, schema_id, token=holder):
                released_locks += 1
            else:
                self.stdout.write(
                    self.style.WARNING(f"  redis lock team={team_id} schema={schema_id}: holder changed - skipped")
                )
        logger.info(
            "manage_warehouse_queue_release_locks",
            released_leases=released_leases,
            released_locks=released_locks,
            team_id=scope.team_id,
            source_type=scope.source_type,
        )
        self.stdout.write(
            self.style.SUCCESS(f"Released {released_leases} group lease(s) and {released_locks} redis lock(s).")
        )

    def _resolve_lock_pairs(
        self, conn: psycopg.Connection[Any], scope: Scope, *, queue: QueueType
    ) -> list[tuple[int, str]]:
        """(team_id, schema_id) pairs to check for stuck coordination state."""
        if scope.team_id is not None:
            schema_ids = scope.schema_ids
            if schema_ids is None:
                schema_ids = [
                    str(i)
                    for i in ExternalDataSchema.objects.filter(team_id=scope.team_id, deleted=False).values_list(
                        "id", flat=True
                    )
                ]
            return [(scope.team_id, schema_id) for schema_id in schema_ids]

        # source-type only: bound the sweep to pairs with actual queue presence
        # (leases or active runs). Fully idle schemas' redis locks need --team-id scoping.
        runs = self._filter_runs_by_source_type(queue.get_active_runs(conn), scope.source_type or "")
        pairs = {(r.team_id, r.schema_id) for r in runs}
        lease_schema_ids = {lease.schema_id for lease in queue.get_leases(conn)}
        if lease_schema_ids:
            matching = {
                str(schema_pk): team_pk
                for schema_pk, team_pk in ExternalDataSchema.objects.filter(
                    id__in=lease_schema_ids, source__source_type__iexact=scope.source_type or ""
                ).values_list("id", "team_id")
            }
            pairs.update((team_pk, schema_id) for schema_id, team_pk in matching.items())
        self.stdout.write(
            "Note: with --source-type alone, only schemas with queue activity (batches or leases) are "
            "checked - scope with --team-id to sweep idle schemas' redis locks."
        )
        return sorted(pairs)

    # -- status -----------------------------------------------------------------

    def _handle_status(self, conn: psycopg.Connection[Any], options: dict[str, Any], *, queue: QueueType) -> None:
        scope = self._resolve_scope(options, allow_empty=True)

        runs = queue.get_active_runs(
            conn,
            team_id=scope.team_id,
            schema_ids=scope.schema_ids,
            run_uuid=scope.run_uuid,
            only_pending=scope.run_uuid is None,
        )
        if scope.source_type:
            runs = self._filter_runs_by_source_type(runs, scope.source_type)

        # For source-type-only and run-uuid scoping, narrow the remaining sections
        # to the schemas the filtered runs actually touch (the summary query can't
        # join source_type, and a run-uuid lookup must not report fleet-wide state).
        summary_schema_ids = scope.schema_ids
        if summary_schema_ids is None and (scope.source_type or scope.run_uuid):
            summary_schema_ids = sorted({r.schema_id for r in runs})

        self.stdout.write(self.style.MIGRATE_HEADING("Queue summary (within retention window)"))
        summary = queue.get_state_summary(conn, team_id=scope.team_id, schema_ids=summary_schema_ids)
        if not summary:
            self.stdout.write("  no batches in scope")
        for row in summary:
            line = f"  {row['state']}: {row['batch_count']}"
            if row["state"] == "unclaimed" and row["oldest_created_at"] is not None:
                line += f" (oldest {self._age(row['oldest_created_at'])} old)"
            self.stdout.write(line)

        self.stdout.write(self.style.MIGRATE_HEADING(f"Active runs ({len(runs)})"))
        jobs_by_id = {
            str(j.id): j for j in ExternalDataJob.objects.filter(id__in=[r.job_id for r in runs[:PRINT_LIMIT]])
        }
        for r in runs[:PRINT_LIMIT]:
            job = jobs_by_id.get(r.job_id)
            job_status = job.status if job else "<job not found>"
            activity = self._age(r.latest_activity_at) + " ago" if r.latest_activity_at else "-"
            self.stdout.write(
                f"  run={r.run_uuid} job={r.job_id} (status={job_status}) team={r.team_id} schema={r.schema_id} "
                f"pending={r.pending_batches}/{r.total_batches} last_activity={activity} "
                f"workflow_run_id={r.workflow_run_id or '-'}"
            )
        if len(runs) > PRINT_LIMIT:
            self.stdout.write(f"  ... and {len(runs) - PRINT_LIMIT} more")

        known_job_ids = {r.job_id for r in runs}
        # A run-uuid scope carries no team/schema constraint, so skip the fleet-wide job query.
        orphan_jobs = (
            [] if scope.run_uuid else [j for j in self._running_v3_jobs(scope) if str(j.id) not in known_job_ids]
        )
        if orphan_jobs:
            self.stdout.write(
                self.style.MIGRATE_HEADING(
                    f"Running V3 jobs with nothing pending in the queue ({len(orphan_jobs)}) - fail-run candidates"
                )
            )
            for job in orphan_jobs[:PRINT_LIMIT]:
                self.stdout.write(
                    f"  job={job.id} team={job.team_id} schema={job.schema_id or '-'} "
                    f"workflow_run_id={job.workflow_run_id or '-'}"
                )

        self.stdout.write(self.style.MIGRATE_HEADING("Group leases"))
        leases = queue.get_leases(conn, team_id=scope.team_id, schema_ids=summary_schema_ids)
        if not leases:
            self.stdout.write("  none in scope")
        for lease in leases[:PRINT_LIMIT]:
            liveness = "LIVE" if lease.is_live else f"EXPIRED {self._age(lease.expires_at)} ago"
            self.stdout.write(
                f"  team={lease.team_id} schema={lease.schema_id} owner={lease.owner_token} {liveness} "
                f"(expires {lease.expires_at.isoformat()})"
            )

        self.stdout.write(self.style.MIGRATE_HEADING("Redis pipeline locks"))
        workflow_tokens: dict[tuple[int, str], set[str]] = {}
        for r in runs:
            if r.workflow_run_id:
                workflow_tokens.setdefault((r.team_id, r.schema_id), set()).add(r.workflow_run_id)
        for job in orphan_jobs:
            if job.schema_id and job.workflow_run_id:
                workflow_tokens.setdefault((job.team_id, str(job.schema_id)), set()).add(job.workflow_run_id)
        lock_pairs = sorted(
            {(r.team_id, r.schema_id) for r in runs}
            | {(lease.team_id, lease.schema_id) for lease in leases}
            | {(job.team_id, str(job.schema_id)) for job in orphan_jobs if job.schema_id}
        )[:PRINT_LIMIT]
        held_any = False
        for team_id, schema_id in lock_pairs:
            holder = get_v3_pipeline_lock_holder(team_id, schema_id)
            if holder is None:
                continue
            held_any = True
            known = holder in workflow_tokens.get((team_id, schema_id), set())
            note = "" if known else " - token matches no known active workflow_run_id (stale-lock smell)"
            self.stdout.write(f"  team={team_id} schema={schema_id} holder={holder!r}{note}")
        if not held_any:
            self.stdout.write("  none held for in-scope pairs")

        grace: int = options["stale_grace_seconds"]
        stale = queue.get_stale_executing_sync(
            conn, grace_seconds=grace, team_id=scope.team_id, schema_ids=summary_schema_ids
        )
        self.stdout.write(
            self.style.MIGRATE_HEADING(f"Stale executing batches (>{grace}s, no live lease): {len(stale)}")
        )
        for batch in stale[:PRINT_LIMIT]:
            self.stdout.write(
                f"  batch={batch.id} run={batch.run_uuid} team={batch.team_id} schema={batch.schema_id} "
                f"batch_index={batch.batch_index}"
            )

    # -- shared -----------------------------------------------------------------

    def _confirm(self, prompt: str, keyword: str, *, yes: bool) -> None:
        if yes:
            return
        if not sys.stdin.isatty():
            raise CommandError("Refusing to apply changes non-interactively without --yes")
        if input(prompt).strip() != keyword:
            raise CommandError("Aborted.")

    @staticmethod
    def _age(moment: datetime) -> str:
        seconds = abs((datetime.now(UTC) - moment).total_seconds())
        if seconds < 120:
            return f"{int(seconds)}s"
        if seconds < 2 * 3600:
            return f"{int(seconds // 60)}m"
        return f"{seconds / 3600:.1f}h"
