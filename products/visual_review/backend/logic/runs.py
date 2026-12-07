"""Run lifecycle: create, ingest snapshots, classify on completion, finish, recompute."""

from __future__ import annotations

from uuid import UUID

from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef
from django.utils import timezone

import structlog

from posthog.ph_client import ph_scoped_capture
from posthog.utils import safe_cache_add

from ..classifier import SnapshotClassifier
from ..db import WRITER_DB
from ..facade.contracts import CreateRunInput
from ..facade.enums import AutoQuarantineMode, BaselineMode, RunGate, RunPurpose, RunStatus, SnapshotResult
from ..models import Repo, Run, RunSnapshot
from ..storage import ArtifactStorage
from . import (
    artifact_store,
    auto_lift,
    auto_quarantine,
    baseline_approvals,
    baseline_record,
    baseline_resolution,
    baselines,
    ci_status,
    commit_status,
    errors,
    gating,
    github_api,
    quarantine_lifts,
    repos,
    run_queries,
    toleration,
    uploads,
)

logger = structlog.get_logger(__name__)


def create_run(input: CreateRunInput, team_id: int) -> tuple[Run, list[dict]]:
    """
    Create a new run with its snapshots.

    Returns the run and list of upload targets for missing artifacts.
    Each upload target has: content_hash, url, fields

    input.baseline_hashes, input.unchanged_count and input.removed_identifiers
    are deprecated and ignored: the backend fetches baselines from GitHub and
    computes everything. The fields are kept for backward compat with older
    CLI versions.

    input.is_partial tags the run as a subset; the classifier then leaves baseline
    identifiers we didn't touch alone instead of marking them as removed.
    """
    repo = repos.get_repo(input.repo_id, team_id)

    return _create_run_inner(repo, team_id, input)


@transaction.atomic(using=WRITER_DB)
def _create_run_inner(repo: Repo, team_id: int, input: CreateRunInput) -> tuple[Run, list[dict]]:
    # Supersede ALL old runs before inserting the new one. The unique
    # partial index on (repo, branch, run_type) WHERE superseded_by IS NULL
    # requires the slot to be free before the insert. A new CI push always
    # replaces the previous run — approved and clean runs still show up in
    # their respective UI filters via REVIEW_STATE_FILTERS.
    supersede_filter = Run.objects.using(WRITER_DB).filter(
        repo_id=repo.id,
        branch=input.branch,
        run_type=input.run_type,
        superseded_by__isnull=True,
    )
    # Collect IDs before mutating, then self-reference to clear the slot
    superseded_ids = list(supersede_filter.values_list("id", flat=True))
    if superseded_ids:
        from django.db.models import F

        Run.objects.using(WRITER_DB).filter(id__in=superseded_ids, team_id=team_id).update(superseded_by=F("id"))

    run = Run.objects.create(
        repo=repo,
        team_id=repo.team_id,
        run_type=input.run_type,
        commit_sha=input.commit_sha,
        branch=input.branch,
        pr_number=input.pr_number,
        purpose=input.purpose,
        total_snapshots=len(input.snapshots),
        metadata=input.metadata or {},
        is_partial=input.is_partial,
        gate=RunGate.COMMIT_STATUS if repo.baseline_mode == BaselineMode.LEDGER else RunGate.CI_JOB,
    )

    # Fix up the sentinel pointers to reference the actual new run
    if superseded_ids:
        Run.objects.using(WRITER_DB).filter(id__in=superseded_ids, team_id=team_id).update(superseded_by=run)

    snapshots = [
        {
            "identifier": s.identifier,
            "content_hash": s.content_hash,
            "width": s.width,
            "height": s.height,
            "metadata": dict(s.metadata) if s.metadata else {},
        }
        for s in input.snapshots
    ]
    _added, uploads = _register_snapshots(run, repo, snapshots)
    _update_run_counts(run, using=WRITER_DB)

    if commit_status.publishes_by_commit(repo):
        commit_status.publish_for_run(run)
    else:
        transaction.on_commit(
            lambda: ci_status._post_commit_status(run, repo, "pending", "Visual review in progress"), using=WRITER_DB
        )

    return run, uploads


def _lock_run(run: Run) -> None:
    Run.objects.using(WRITER_DB).select_for_update().filter(id=run.id, team_id=run.team_id).exists()


def _insert_new_snapshots(run: Run, snapshots: list[dict]) -> int:
    first_snapshot_by_identifier: dict[str, dict] = {}
    for snap in snapshots:
        first_snapshot_by_identifier.setdefault(snap["identifier"], snap)

    _lock_run(run)
    existing_identifiers = set(
        run.snapshots.using(WRITER_DB)
        .filter(identifier__in=first_snapshot_by_identifier.keys())
        .values_list("identifier", flat=True)
    )
    new_snapshots = [
        RunSnapshot(
            run=run,
            team_id=run.team_id,
            identifier=identifier,
            current_hash=snap["content_hash"],
            baseline_hash="",
            result=SnapshotResult.NEW,  # Provisional — reclassified at complete time
            current_width=snap.get("width"),
            current_height=snap.get("height"),
            metadata=snap.get("metadata") or {},
        )
        for identifier, snap in first_snapshot_by_identifier.items()
        if identifier not in existing_identifiers
    ]
    RunSnapshot.objects.using(WRITER_DB).bulk_create(new_snapshots, ignore_conflicts=True)
    return len(new_snapshots)


def _register_snapshots(
    run: Run,
    repo: Repo,
    snapshots: list[dict],
) -> tuple[int, list[dict]]:
    """Store snapshot rows and generate upload URLs.

    Stores raw identifier + hash pairs. Classification (CHANGED/NEW/UNCHANGED/REMOVED)
    happens at complete_run time when the baseline is fetched once.
    Idempotent per (run, identifier) via unique constraint — safe for retries.
    """
    repo_id = repo.id
    all_hashes = {snap["content_hash"] for snap in snapshots}
    added_count = _insert_new_snapshots(run, snapshots)

    # Generate upload URLs for missing artifacts
    artifact_store.lock_artifact_registry(repo_id)
    missing_hashes = artifact_store.find_missing_hashes(repo_id, list(all_hashes))
    storage = ArtifactStorage(str(repo_id))

    uploads = []
    for content_hash in missing_hashes:
        upload_data = storage.get_presigned_upload_url(content_hash)
        if upload_data:
            uploads.append(
                {
                    "content_hash": content_hash,
                    "url": upload_data["url"],
                    "fields": upload_data["fields"],
                }
            )

    return added_count, uploads


def _update_run_counts(run: Run, using: str | None = None) -> None:
    """Recalculate result counts from RunSnapshot rows."""
    db_alias = using or WRITER_DB
    counts = RunSnapshot.objects.using(db_alias).filter(run_id=run.id).values("result").annotate(n=Count("id"))
    by_result = {row["result"]: row["n"] for row in counts}

    run.changed_count = by_result.get(SnapshotResult.CHANGED, 0)
    run.new_count = by_result.get(SnapshotResult.NEW, 0)
    run.removed_count = by_result.get(SnapshotResult.REMOVED, 0)
    run.save(using=db_alias, update_fields=["changed_count", "new_count", "removed_count"])


def add_snapshots_to_run(
    run_id: UUID,
    team_id: int,
    snapshots: list[dict],
    baseline_hashes: dict[str, str] | None = None,
    unchanged_count: int = 0,
) -> tuple[int, list[dict]]:
    """Add a batch of snapshots to an existing run (shard-based flow).

    Returns (added_count, upload_targets). Idempotent — safe for retries.
    baseline_hashes is deprecated — backend fetches from GitHub.
    """
    run = run_queries.get_run(run_id, team_id=team_id)

    if run.status != RunStatus.PENDING:
        raise ValueError(f"Can only add snapshots to pending runs (current status: {run.status})")

    repo = run.repo

    return _add_snapshots_inner(run, run_id, team_id, repo, snapshots)


@transaction.atomic(using=WRITER_DB)
def _add_snapshots_inner(run, run_id, team_id, repo, snapshots):
    added, uploads = _register_snapshots(run, repo, snapshots)

    # Atomically increment total (safe for concurrent shards)
    Run.objects.using(WRITER_DB).filter(id=run_id, team_id=team_id).update(total_snapshots=F("total_snapshots") + added)
    _update_run_counts(run, using=WRITER_DB)

    return added, uploads


def may_classify(run_id: UUID) -> bool:
    """Whether the diff task may still classify the run: it has not completed or failed yet.

    A redelivered task must leave a finished run alone, because a review decision names the pair of
    pictures the run showed when it completed, and a second classification can change that pair.
    """
    return Run.objects.using(WRITER_DB).filter(id=run_id, status__in=(RunStatus.PENDING, RunStatus.PROCESSING)).exists()


def republish_verdict(run_id: UUID) -> None:
    """Post a finished run's status again, for a diff task that was delivered again.

    The worker can stop after `finish_processing` saved the run as finished and before it posted the
    status. The task that is delivered again must not classify the run again, so it only posts.
    """
    run = Run.objects.using(WRITER_DB).select_related("repo").filter(id=run_id).first()
    if run is None or run.status not in (RunStatus.COMPLETED, RunStatus.FAILED):
        return
    gating._update_counts_and_post_status(run)


def mark_run_processing(run_id: UUID) -> Run:
    run = run_queries.get_run(run_id)
    run.status = RunStatus.PROCESSING
    run.save(update_fields=["status"])
    return run


def record_completing_job(run_id: UUID, check_run_id: str) -> None:
    """Point recompute's CI rerun at the job that completes the run.

    `run create` records the job that captures the snapshots. GitHub re-runs a job
    together with every job that depends on it, so a rerun of that job captures every
    snapshot again and creates a new run. The completing job only reads the server
    verdict, and the required check depends on it. It runs on every complete call, also
    on a completed run, because a re-run of the completing job has a new job ID.
    """
    with transaction.atomic(using=WRITER_DB):
        run = Run.objects.using(WRITER_DB).select_for_update().get(id=run_id)
        run.metadata["github_check_run_id"] = check_run_id
        run.save(using=WRITER_DB, update_fields=["metadata"])


def _fail_unresolved_baseline(run: Run, message: str, outcome: str) -> Run:
    from ..tasks.tasks import emit_run_processing_metrics  # noqa: PLC0415 — avoids the logic/tasks circular import

    finish_processing(run.id, error_message=message)
    emit_run_processing_metrics.delay(run.team_id, str(run.id), outcome, 0)
    return run_queries.get_run(run.id)


def complete_run(run_id: UUID) -> Run:
    """
    Complete a run: detect removals, classify snapshots, hand off to the diff task.

    1. Fetches baseline from GitHub, diffs against RunSnapshot rows to find removed
    2. Creates REMOVED RunSnapshot rows
    3. Classifies snapshots and updates run counts
    4. Either verifies uploads + finishes synchronously (no-change fast path) or
       enqueues process_run_diffs which verifies + diffs + finishes

    Idempotent: returns immediately if already processing or completed.
    """
    run = run_queries.get_run(run_id)
    if run.status in (RunStatus.COMPLETED, RunStatus.PROCESSING):
        return run

    # Transition to PROCESSING early so late add_snapshots calls are rejected.
    # Atomic update with condition prevents race with concurrent complete calls.
    updated = Run.objects.filter(id=run_id, team_id=run.repo.team_id, status=RunStatus.PENDING).update(
        status=RunStatus.PROCESSING
    )
    if not updated:
        # Another complete_run got here first, or status changed
        return run_queries.get_run(run_id)

    repo = run.repo

    # What this run rendered. Read before the baseline so healing can be limited
    # to it — an entry missing from both the branch baseline and the build is a
    # deliberate deletion, and healing it back only manufactures a REMOVED.
    rendered = dict(run.snapshots.using(WRITER_DB).values_list("identifier", "current_hash"))
    run_identifiers = set(rendered)

    # is_partial is client-supplied and only suppresses removed-baseline
    # detection. Never honor it on the default branch (authoritative full
    # baseline), so a token can't hide deleted snapshots from the gate. Persist
    # the correction so every downstream reader (status posting, UI) sees the
    # effective value rather than the raw client claim.
    #
    # On PR branches honoring the client is deliberate, but a partial run must
    # never satisfy the gating status context: _post_commit_status routes it to
    # a separate non-gating "(partial)" context (see there). Branch protection
    # keys off context + state, not the human-facing description, so a separate
    # context is what actually keeps a one-flag subset run from turning the gate
    # green — the description annotation alone does not.
    #
    # Corrected before the baseline is resolved, because the ledger side of a shadow run records
    # which identifiers it would report removed, and only a full run reports any.
    if run.is_partial and baselines._run_is_on_default_branch(repo, run.branch):
        logger.warning(
            "visual_review.is_partial_ignored_on_default_branch",
            run_id=str(run.id),
            branch=run.branch,
        )
        run.is_partial = False
        run.save(using=WRITER_DB, update_fields=["is_partial"])

    # In yaml mode: the branch baseline merged with the merge-base baseline, to heal
    # rebase-induced drift. The branch baseline tracks approvals; the merge-base fills
    # entries lost when git rebase replays a full-file bot commit destructively. The
    # baseline is read at the exact commit being tested, not at a branch tip that may
    # have moved or been deleted.
    try:
        resolved = baseline_resolution.resolve(run, rendered)
    except github_api.GITHUB_READ_REFUSED:
        # Roll back to PENDING so the caller can retry after the limit resets
        Run.objects.filter(id=run_id).update(status=RunStatus.PENDING)
        raise
    except errors.BaselineEntriesLostError as e:
        logger.warning("visual_review.baseline_entries_lost", run_id=str(run_id), count=len(e.identifiers))
        return _fail_unresolved_baseline(run, str(e), "baseline_entries_lost")
    except errors.BaselineResolutionError as e:
        logger.warning("visual_review.baseline_resolution_failed", run_id=str(run_id), error=str(e))
        return _fail_unresolved_baseline(run, str(e), "baseline_resolution_failed")
    baseline = resolved.baseline
    if resolved.healed_count:
        run.metadata["baseline_healed_from_merge_base"] = resolved.healed_count
    if resolved.record is not None:
        run.metadata[baseline_record.METADATA_KEY] = resolved.record.to_json()
    if resolved.healed_count or resolved.record is not None:
        run.save(using=WRITER_DB, update_fields=["metadata"])

    # Pre-load tolerated hashes scoped to this run's identifiers and baseline hashes
    tolerated_lookup = resolved.tolerated_lookup
    if tolerated_lookup is None:
        tolerated_lookup = toleration.build_tolerated_lookup(
            repo.id, run_identifiers, set(baseline.values()), now=timezone.now()
        )

    classifier = SnapshotClassifier(run, baseline, tolerated_lookup, is_partial=run.is_partial)
    classifier.classify()

    # Update total and counts from actual RunSnapshot rows
    run.total_snapshots = run.snapshots.using(WRITER_DB).count()
    run.save(using=WRITER_DB, update_fields=["total_snapshots"])
    _update_run_counts(run, using=WRITER_DB)

    run = run_queries.get_run(run_id)

    # No-changes fast path: verify any pending uploads synchronously, then
    # finish. Skipping verify here would silently drop uploads whenever an
    # Artifact row is missing for a hash that the baseline still points at
    # (e.g. DB cleanup removed the row but the GitHub-side baseline file
    # wasn't updated). The CLI re-uploads via find_missing_hashes, the
    # snapshot classifies as UNCHANGED, and the bytes never get checked or
    # recorded — leaving every future run requesting the same upload while
    # CI posts green.
    if run.changed_count == 0 and run.new_count == 0:
        from ..tasks.tasks import emit_run_processing_metrics  # noqa: PLC0415 — avoids the logic/tasks circular import

        try:
            uploads.verify_uploads_and_create_artifacts(run_id)
        except errors.HashIntegrityError as e:
            logger.warning("visual_review.hash_integrity_failed", run_id=str(run_id), error=str(e))
            finish_processing(run_id, error_message=str(e))
            emit_run_processing_metrics.delay(run.team_id, str(run_id), "hash_integrity_failed", 0)
            return run_queries.get_run(run_id)
        finish_processing(run_id)
        emit_run_processing_metrics.delay(run.team_id, str(run_id), "completed", 0)
        return run_queries.get_run(run_id)

    mark_run_processing(run_id)
    from ..tasks.tasks import process_run_diffs

    process_run_diffs.delay(run.team_id, str(run_id))
    return run_queries.get_run(run_id)


def _compare_shadow(run: Run) -> None:
    """Compare a shadow run with the ledger, after the status is posted. A failure is logged and never fails the run."""
    if run.repo.baseline_mode != BaselineMode.SHADOW:
        return
    try:
        baseline_resolution.compare_shadow(run)
    except Exception:
        logger.warning("visual_review.shadow_comparison_failed", run_id=str(run.id), exc_info=True)


REOPENED_APPROVAL_MESSAGE = (
    "A pull request in this merge-queue test was reopened for review after the test started, "
    "so the merge would leave out its approved pictures. Queue the pull request again once it is finalized."
)


def _mark_failed(run: Run, message: str) -> None:
    run.status = RunStatus.FAILED
    run.error_message = message
    run.completed_at = timezone.now()
    run.save(update_fields=["status", "error_message", "completed_at"])


def _record_ledger_writes(run: Run) -> None:
    """Record the run's evidence and carried commits on the approvals before the run shows as completed.

    Landing reads both, so a merge right after a green run must find them. In ledger mode a failure
    fails the run, because without them a merge after this run lands or voids its approvals on
    wrong facts. In shadow mode the failure is logged and the run completes.
    """
    mode = run.repo.baseline_mode
    if mode == BaselineMode.YAML:
        return
    try:
        baseline_approvals.record_evidence(run)
        baseline_approvals.record_carried_commits(run)
    except Exception as exc:
        if mode != BaselineMode.LEDGER:
            logger.warning("visual_review.ledger_writes_failed", run_id=str(run.id), exc_info=True)
            return
        logger.exception("visual_review.ledger_writes_failed", run_id=str(run.id))
        _mark_failed(run, f"Recording the run on the baseline approvals failed: {exc}")
        # Nothing publishes after the raise on the synchronous path of `complete_run`.
        commit_status.publish_for_run(run)
        raise


def finish_processing(run_id: UUID, error_message: str = "") -> Run:
    run = run_queries.get_run_with_snapshots(run_id)

    if error_message:
        # A failing run has to reach FAILED even when the recount is what failed. The diff
        # task calls this from its exception handler, so recounting first would hit the same
        # failure again and leave the run in PROCESSING while clients poll it.
        _mark_failed(run, error_message)
        gating._update_counts_and_post_status(run)
        return run

    # Recount first, so one write publishes the status and the settled counts together.
    # The counts `complete_run` saved come from the hash classification, and the diff task
    # then reclassifies every snapshot whose diff came in under the threshold. A reader
    # that sees COMPLETED before the recount therefore gets counts that still report drift
    # the run no longer has, and the CLI fails CI on them.
    # Before the recount, so a quarantine this run proves is stamped on this run and the run passes.
    # A failure here must never fail the run or make it retry, because the gate works without it.
    try:
        auto_quarantine.quarantine_proven_flakes(run)
    except Exception:
        logger.exception("visual_review.auto_quarantine_failed", run_id=str(run_id))

    try:
        snapshots = gating._recount(run)
    except Exception as exc:
        # Terminalize before the exception leaves. `complete_run` runs its no-change path
        # synchronously with no exception handler behind it, and it returns early on a run
        # that is already PROCESSING, so every later retry would be a no-op. Report the
        # failure rather than publish counts the recount did not settle.
        logger.exception("visual_review.recount_failed", run_id=str(run_id))
        _mark_failed(run, f"Recount failed: {exc}")
        commit_status.publish_for_run(run)
        raise

    try:
        applies_reopened = (
            run.repo.baseline_mode == BaselineMode.LEDGER and baseline_approvals.applies_reopened_approval(run)
        )
    except Exception:
        # Terminalize before the exception leaves, for the same reason as the recount above.
        logger.exception("visual_review.reopened_approval_check_failed", run_id=str(run_id))
        _mark_failed(run, "Checking for reopened approvals failed. Re-run the CI job to try again.")
        commit_status.publish_for_run(run)
        raise
    if applies_reopened:
        _mark_failed(run, REOPENED_APPROVAL_MESSAGE)
        run.save(update_fields=gating.COUNT_FIELDS)
        gating._post_status(run, snapshots)
        return run

    _record_ledger_writes(run)

    run.status = RunStatus.COMPLETED
    run.error_message = ""
    run.completed_at = timezone.now()
    run.save(update_fields=["status", "error_message", "completed_at", *gating.COUNT_FIELDS])

    gating._post_status(run, snapshots)
    _enqueue_quarantine_lift_check(run)
    _enqueue_clean_quarantine_release(run)
    _compare_shadow(run)

    return run


def _enqueue_quarantine_lift_check(run: Run) -> None:
    """Hand a completed full run to the task that applies pending lift requests.

    Only a run without a pull request can prove a merge landed, and only a full run renders every
    story. The task decides whether the run is on the default branch, because that needs GitHub.
    A failure here must never fail the run: the next default-branch run checks again.
    """
    if run.is_partial or run.pr_number is not None:
        return
    try:
        if not quarantine_lifts.has_pending_lift_requests(run.repo_id, run.team_id, run.run_type):
            return
        from ..tasks.tasks import reconcile_quarantine_lifts  # noqa: PLC0415 — avoids the logic/tasks circular import

        reconcile_quarantine_lifts.delay(run.team_id, str(run.id))
    except Exception:
        logger.warning("visual_review.quarantine_lift_enqueue_failed", run_id=str(run.id), exc_info=True)


# A clean window does not end within an hour, and an extension has a window of days before the expiry,
# so a busy default branch skips the grouped reads on most runs.
_CLEAN_RELEASE_THROTTLE_SECONDS = 60 * 60


def _enqueue_clean_quarantine_release(run: Run) -> None:
    """Hand a completed full default-branch run to the task that lifts quarantines gone clean.

    A failure here must never fail the run: a later default-branch run checks again.
    """
    if not auto_lift.may_release(run):
        return
    try:
        if run.repo.auto_quarantine_mode == AutoQuarantineMode.OFF:
            return
        # Before the hourly slot, so a full run without a pull request on another branch cannot take it.
        if github_api.default_branch_name(run.repo) != run.branch:
            return
        if not safe_cache_add(
            f"visual_review:release_clean_quarantines:{run.repo_id}:{run.run_type}",
            True,
            timeout=_CLEAN_RELEASE_THROTTLE_SECONDS,
        ):
            return
        from ..tasks.tasks import release_clean_quarantines  # noqa: PLC0415 — avoids the logic/tasks circular import

        release_clean_quarantines.delay(run.team_id, str(run.id))
    except Exception:
        logger.warning("visual_review.clean_quarantine_release_enqueue_failed", run_id=str(run.id), exc_info=True)


def capture_run_processing_metrics(run_id: UUID, *, outcome: str, diffed_count: int) -> None:
    """Emit a product-analytics event for a finished diff-processing run.

    Records run volume and how many snapshots actually needed a pixel
    comparison (changed / new / removed vs. unchanged / tolerated). That's the
    signal to tell a snapshot-determinism regression — where the changed rate
    climbs because images stop being byte-stable, so the content-hash dedup and
    tolerance cache stop absorbing work — apart from plain run-volume growth.
    Where the time goes is captured separately as OTel spans in the task.

    Best-effort: instrumentation must never fail or slow the task, so every
    error is swallowed — including so it can't mask a real exception when
    called from the task's ``finally``.
    """
    try:
        try:
            run = Run.objects.using(WRITER_DB).select_related("repo").get(id=run_id)
        except Run.DoesNotExist:
            return

        properties = {
            "run_id": str(run.id),
            "run_type": run.run_type,
            "outcome": outcome,
            "status": run.status,
            "repo": run.repo.repo_full_name,
            "branch": run.branch,
            "pr_number": run.pr_number,
            "team_id": run.team_id,
            "is_partial": run.is_partial,
            "total_snapshots": run.total_snapshots,
            "changed_count": run.changed_count,
            "new_count": run.new_count,
            "removed_count": run.removed_count,
            "tolerated_match_count": run.tolerated_match_count,
            "diffed_count": diffed_count,
            "reviewable_count": run.changed_count + run.new_count + run.removed_count,
        }

        with ph_scoped_capture() as capture_ph_event:
            capture_ph_event(
                distinct_id=run.repo.repo_full_name or str(run.repo_id),
                event="vr_run_processed",
                properties=properties,
                uuid=run.id,
            )
    except Exception:
        logger.warning("visual_review.metrics_capture_failed", run_id=str(run_id), exc_info=True)


@transaction.atomic(using=WRITER_DB)
def recompute_run(run_id: UUID, team_id: int | None = None) -> dict:
    """Re-evaluate quarantine and counts, update commit status, and rerun the CI job of a `ci_job` run.

    A `commit_status` run is gated by the status, so nothing in CI runs again.

    Returns a dict with counts_changed, ci_rerun_triggered, and ci_rerun_error.
    """
    run = run_queries._get_run_for_update(run_id, team_id=team_id)

    if run.status != RunStatus.COMPLETED:
        raise ValueError(f"Can only recompute completed runs (current status: {run.status})")

    if run.approved:
        raise ValueError("Run is already approved")

    old_counts = (run.changed_count, run.new_count, run.removed_count)
    unresolved = gating._update_counts_and_post_status(run)
    new_counts = (run.changed_count, run.new_count, run.removed_count)
    counts_changed = old_counts != new_counts

    ci_rerun_triggered = False
    ci_rerun_error: str | None = None
    if run.gate == RunGate.CI_JOB:
        check_run_id = (run.metadata or {}).get("github_check_run_id")
        if not check_run_id:
            ci_rerun_error = "CI job ID not available (set JOB_CHECK_RUN_ID=${{ job.check_run_id }} in workflow)"
        else:
            # Stored as a string, but coerce defensively — `_rerun_github_job` calls `.isdigit()`.
            ci_rerun_triggered, ci_rerun_error = ci_status._rerun_github_job(run, str(check_run_id))

    return {
        "counts_changed": counts_changed,
        "unresolved": unresolved,
        "ci_rerun_triggered": ci_rerun_triggered,
        "ci_rerun_error": ci_rerun_error,
    }


# Enough for the open pull requests of a busy repo. An older run's status is repaired by its next push or a recompute.
QUARANTINE_RECOUNT_RUN_LIMIT = 100


def recount_runs_for_quarantine(repo_id: UUID, team_id: int, run_type: str, identifier: str) -> None:
    """Recount and publish the current, completed review runs that show a new quarantine's identifier as a change.

    The quarantine can resolve the last unresolved snapshot of such a run, and its status turns green then.
    """
    run_ids = list(
        Run.objects.using(WRITER_DB)
        .filter(
            repo_id=repo_id,
            team_id=team_id,
            run_type=run_type,
            purpose=RunPurpose.REVIEW,
            status=RunStatus.COMPLETED,
            superseded_by__isnull=True,
            approved=False,
        )
        .filter(
            Exists(
                RunSnapshot.objects.using(WRITER_DB)
                .filter(run_id=OuterRef("id"), identifier=identifier)
                .exclude(result=SnapshotResult.UNCHANGED)
            )
        )
        .order_by("-created_at")
        .values_list("id", flat=True)[:QUARANTINE_RECOUNT_RUN_LIMIT]
    )
    for run_id in run_ids:
        try:
            with transaction.atomic(using=WRITER_DB):
                run = run_queries._get_run_for_update(run_id, team_id=team_id)
                gating._update_counts_and_post_status(run)
        except Exception:
            logger.warning("visual_review.quarantine_recount_failed", run_id=str(run_id), exc_info=True)
