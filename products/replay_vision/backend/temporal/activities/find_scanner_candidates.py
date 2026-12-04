import time
import datetime as dt

from django.utils import timezone

from pydantic import ValidationError
from rest_framework.exceptions import (
    PermissionDenied,
    ValidationError as DRFValidationError,
)
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.schema import RecordingsQuery

from posthog.dataclasses import frozen

from products.replay_vision.backend.enqueue_claims import pending_enqueue_claims_for_scanner
from products.replay_vision.backend.models.replay_observation import ReplayObservation
from products.replay_vision.backend.models.replay_scanner import (
    ReplayScanner,
    ScannerDisabledReason,
    SweepPauseReason,
    initial_watermark,
)
from products.replay_vision.backend.models.replay_scanner_sweep_state import ReplayScannerSweepState
from products.replay_vision.backend.queries import excluded_sessions
from products.replay_vision.backend.queries.filter_errors import (
    FILTER_ERROR_RECHECK,
    clear_filter_error,
    filter_error_message,
    filter_error_pending,
    record_filter_error,
)
from products.replay_vision.backend.queries.scanner_candidate_query import (
    DEEP_SWEEP_CANDIDATE_QUERY_TYPE,
    DEFAULT_CANDIDATE_LIMIT,
    EXCLUDED_SESSIONS_QUERY_TYPE,
    SWEEP_EVENTS_LOOKBACK,
    CandidateSession,
    ScannerCandidateQuery,
    WindowedCandidateQuery,
    build_candidate_batch,
)
from products.replay_vision.backend.queries.variant_sampling import variant_sampling_plan_for_scope
from products.replay_vision.backend.scanner_access import unrunnable_reason
from products.replay_vision.backend.scope.load import experiment_id_of, scope_for
from products.replay_vision.backend.scout_pause import pause_scanner_scouts
from products.replay_vision.backend.temporal.constants import (
    DEEP_SWEEP_INTERVAL,
    DEEP_SWEEP_MAX_EXECUTION_SECONDS,
    DEEP_SWEEP_MAX_WINDOW,
    FIND_SCANNER_CANDIDATES_TIMEOUT,
    PRIMING_LOOKBACK,
    PRIMING_MAX_EXECUTION_SECONDS,
    PRIMING_SCAN_SESSIONS,
)
from products.replay_vision.backend.temporal.metrics import (
    record_candidate_page_full,
    record_deep_candidates,
    record_deep_sweep_failure,
    record_sweep_outcome,
)
from products.replay_vision.backend.temporal.read_meter_types import (
    buckets_or_pre_split,
    deep_spend_bytes_per_day,
    deep_sweep_throttle_factor,
)
from products.replay_vision.backend.temporal.sweep_cadence import (
    SWEEP_PAUSE_RECHECK,
    SWEEP_PAUSE_RECHECK_EXPERIMENT_PAUSED,
    SWEEP_PAUSE_RECHECK_SOON,
)
from products.replay_vision.backend.temporal.sweep_pause import pause_sweep, resume_after_pause
from products.replay_vision.backend.temporal.sweep_types import (
    CandidateSessionPayload,
    FindScannerCandidatesInputs,
    FindScannerCandidatesOutput,
)
from products.replay_vision.backend.variant_analysis import VARIANT_ANALYSIS_TAG
from products.session_replay.backend.facade.api import read_stuck_session_ids


@frozen
class _DeepProgress:
    """How far the deep pass got; the two fields are one keyset, moved together or not at all."""

    swept_through: dt.datetime
    seen_session_id: str = ""


@frozen
class _LifecycleBlock:
    kind: str
    # Set for an ended experiment: the sweep still covers its run up to here before it stops.
    end_date: dt.datetime | None = None


def _experiment_lifecycle_block(scanner: ReplayScanner) -> _LifecycleBlock | None:
    """Why this scanner's experiment can't be watched now: 'deleted', 'ended', 'archived', or 'paused'.

    None when the scanner watches no experiment or the experiment is running. A pause turns the
    flag off, so an exposed user's sessions from then on show no variant, and attributing them to
    one would mislabel the readout. An archived experiment with no end date has no known end to
    sweep up to, so it stops like a pause.

    Judged on the scope rather than the scanner type, so a scanner narrowed only by the `scope`
    column stops with its experiment. That also ends the carve-out legacy column-targeted scanners
    had: they now stop when their experiment ends, where before they swept on.
    """
    experiment_id = experiment_id_of(scanner)
    if experiment_id is None:
        return None
    # Deferred: the experiments replay facade pulls in the recordings query modules, which circle
    # back into this package's importers.
    from products.experiments.backend.facade.replay import experiment_status  # noqa: PLC0415

    status = experiment_status(scanner.team, experiment_id=experiment_id)
    if status is None:
        return _LifecycleBlock(kind="deleted")
    if status.end_date is not None:
        return _LifecycleBlock(kind="ended", end_date=status.end_date)
    if status.archived:
        return _LifecycleBlock(kind="archived")
    if status.status == "paused":
        return _LifecycleBlock(kind="paused")
    return None


def stop_scanner_scouts(scanner: ReplayScanner, *, tag: str | None = None) -> bool:
    """Pause the scanner's scouts, or only those with `tag`, and return whether that worked.

    A failure here leaves the scouts running one more day, which must never fail the tick.
    """
    try:
        pause_scanner_scouts(scanner, tag=tag)
    except Exception:
        activity.logger.exception("replay_vision.sweep.scout_pause_failed", extra={"scanner_id": str(scanner.id)})
        return False
    return True


def stop_variant_analysis(scanner: ReplayScanner) -> bool:
    """Pause the scanner's variant analysis scouts and return whether that worked."""
    return stop_scanner_scouts(scanner, tag=VARIANT_ANALYSIS_TAG)


def _swept_past(scanner: ReplayScanner, end: dt.datetime) -> bool:
    """Whether both passes have covered everything up to `end`."""
    state = scanner.sweep_state
    deep_done = state.deep_swept_through is None or state.deep_swept_through >= end
    return state.last_swept_at >= end and deep_done


def _seconds_left(started_at: float) -> float:
    """What the activity has left of its own timeout, which both ClickHouse budgets are carved from."""
    return FIND_SCANNER_CANDIDATES_TIMEOUT.total_seconds() - (time.monotonic() - started_at)


def _fail_on_filter_error(scanner: ReplayScanner, error: Exception) -> None:
    """Record a filter that cannot run and fail without retries, which only repeat the rejected query."""
    message = filter_error_message(error)
    if message is None:
        return
    record_filter_error(scanner, message)
    record_sweep_outcome("filter_error")
    raise ApplicationError(
        f"ReplayScanner {scanner.id} has a filter that cannot run: {message}", non_retryable=True
    ) from error


def _turn_off_unrunnable_scanner(scanner: ReplayScanner, reason: ScannerDisabledReason) -> FindScannerCandidatesOutput:
    """Turn the scanner off so the reconciler drops its schedule and the owner sees it off, not silently idle.

    Its scouts are paused first: a disabled scanner has no schedule left to retry a failed pause, so a
    failure keeps the scanner on and the next tick tries again.
    """
    if not stop_scanner_scouts(scanner):
        record_sweep_outcome(f"{reason}_pause_failed")
        return FindScannerCandidatesOutput(candidates=[], saturated=False)
    scanner.turn_off(reason)
    record_sweep_outcome(reason)
    activity.logger.info("replay_vision.sweep.disabled_unrunnable_scanner scanner_id=%s reason=%s", scanner.id, reason)
    return FindScannerCandidatesOutput(candidates=[], saturated=False)


def find_scanner_candidates(inputs: FindScannerCandidatesInputs) -> FindScannerCandidatesOutput:
    # `enabled=True` short-circuits sweeps the instant a scanner is disabled.
    scanner = (
        ReplayScanner.objects.filter(pk=inputs.scanner_id, team_id=inputs.team_id, enabled=True)
        .select_related("team__organization", "created_by", "sweep_state")
        .first()
    )
    if scanner is None:
        return FindScannerCandidatesOutput(candidates=[], saturated=False)

    # Without AI consent or the creator's recording access a scanner can never spend, so turn it off instead of leaving it silently idle.
    if reason := unrunnable_reason(scanner):
        return _turn_off_unrunnable_scanner(scanner, reason)

    resume_after_pause(scanner)

    lifecycle_block = _experiment_lifecycle_block(scanner)
    sweep_until: dt.datetime | None = None
    if lifecycle_block is not None and lifecycle_block.kind == "deleted":
        # A deleted experiment can't resolve a population again.
        return _turn_off_unrunnable_scanner(scanner, ScannerDisabledReason.EXPERIMENT_DELETED)
    if lifecycle_block is not None:
        end = lifecycle_block.end_date
        if end is None or _swept_past(scanner, end):
            # A pause resumes, and an ended or archived experiment comes back through reset and
            # relaunch, but a disabled scanner has no schedule left to notice either. So skip the
            # tick instead, before any ClickHouse read. Both watermarks move to now, as a re-enable
            # does, so the sweep picks up from the resume or relaunch and never bills the gap.
            if lifecycle_block.kind == "paused":
                # A pause resumes, and the scout can sit it out.
                recheck = SWEEP_PAUSE_RECHECK_EXPERIMENT_PAUSED
            else:
                # An ended or archived experiment's data stops changing, so its scout would only re-read
                # the same summaries on the customer's bill. A failed shutdown is retried by the next
                # recheck, so that comes sooner.
                recheck = SWEEP_PAUSE_RECHECK if stop_variant_analysis(scanner) else SWEEP_PAUSE_RECHECK_SOON
            record_sweep_outcome("experiment_over")
            pause_sweep(scanner, SweepPauseReason.EXPERIMENT_NOT_RUNNING, timezone.now() + recheck)
            horizon = initial_watermark()
            return FindScannerCandidatesOutput(
                candidates=[], saturated=False, swept_through=horizon, deep_swept_through=horizon
            )
        # Ended, but its last sessions and the deep pass's late arrivals are not swept yet. Keep
        # sweeping with the horizon capped at the end, so the readout gets the whole run.
        sweep_until = end

    if experiment_id_of(scanner) is not None and scanner.created_by is None:
        # The exposure filter runs as the creator and refuses a userless caller, as each scan's
        # variant lookup does. Skip before any read instead of building a query that can only be
        # refused. The watermark holds, like any other skipped tick. Judged on the scope, because a
        # scanner narrowed only by the `scope` column now carries an exposure filter too.
        record_sweep_outcome("no_principal")
        pause_sweep(scanner, SweepPauseReason.NO_PRINCIPAL, timezone.now() + SWEEP_PAUSE_RECHECK)
        return FindScannerCandidatesOutput(candidates=[], saturated=False)

    if filter_error_pending(scanner):
        # The filter failed recently and fails the same way until someone edits it, so skip the
        # query. The watermark holds, like any other skipped tick.
        record_sweep_outcome("filter_error")
        assert scanner.sweep_state.filter_error_at is not None
        pause_sweep(scanner, SweepPauseReason.FILTER_ERROR, scanner.sweep_state.filter_error_at + FILTER_ERROR_RECHECK)
        return FindScannerCandidatesOutput(candidates=[], saturated=False)

    try:
        query = scanner.targeted_recordings_query()
    except ValidationError as exc:
        record_filter_error(scanner, "The filter is malformed and cannot be read.")
        raise ApplicationError(
            f"ReplayScanner {inputs.scanner_id} has malformed query: {exc}", non_retryable=True
        ) from exc

    started_at = time.monotonic()
    limit = inputs.candidate_limit if inputs.candidate_limit is not None else DEFAULT_CANDIDATE_LIMIT
    variant_plan = variant_sampling_plan_for_scope(
        scanner.team,
        scope=scope_for(scanner),
        scanner_config=scanner.scanner_config,
        sampling_rate=scanner.sampling_rate,
        user=scanner.created_by,
        scanner_id=str(scanner.id),
    )
    variant_rates = variant_plan.rates if variant_plan is not None else None
    candidate_query = ScannerCandidateQuery(
        team=scanner.team,
        query=query,
        # The exposure filter's access check runs as the creator, matching the defence-in-depth check above.
        user=scanner.created_by,
        last_swept_at=scanner.sweep_state.last_swept_at,
        sampling_rate=scanner.sampling_rate,
        sampling_salt=str(scanner.id),
        last_seen_session_id=scanner.sweep_state.last_seen_session_id or None,
        candidate_limit=limit,
        events_lookback=SWEEP_EVENTS_LOOKBACK,
        # Exclusion is applied below against the fetched batch instead.
        skip_negative_blocklists=True,
        scanner_id=str(scanner.id),
        until=sweep_until,
        variant_sampling_rates=variant_rates,
    )
    # The fast walk has reached the end; only the deep pass is still behind it.
    fast_done = sweep_until is not None and scanner.sweep_state.last_swept_at >= sweep_until
    try:
        batch = build_candidate_batch([], [], limit, limit) if fast_done else candidate_query.run_batch(limit)
    except (DRFValidationError, PermissionDenied):
        # The exposure filter (run as the creator) can't resolve the targeted experiment: the creator
        # lost experiment access, or the experiment can't answer for its exposed population — most
        # often a draft that hasn't launched, but also deleted, group-aggregated, or renamed-variant.
        # A draft heals itself at launch and none of the rest are the sweep's to repair, so skip the
        # tick (no watermark advance) instead of failing it on every fire.
        record_sweep_outcome("experiment_linkage_unresolved")
        return FindScannerCandidatesOutput(candidates=[], saturated=False)
    except Exception as exc:
        _fail_on_filter_error(scanner, exc)
        raise
    fetched = batch.matched
    if batch.saturated:
        record_candidate_page_full()

    # Deliberately not wrapped: the in-query blocklists are off, so a swallowed failure here would
    # dispatch the batch unfiltered. Returns empty when the scanner excludes nothing.
    try:
        excluded = excluded_sessions.excluded_session_ids(
            query_type=EXCLUDED_SESSIONS_QUERY_TYPE,
            team=scanner.team,
            candidate_query=candidate_query,
            candidates=fetched,
            scanner_id=str(scanner.id),
            seconds_remaining=_seconds_left(started_at),
        )
    except Exception as exc:
        # A broken negative filter only fails here, since the fast query leaves the blocklists out.
        _fail_on_filter_error(scanner, exc)
        raise
    clear_filter_error(scanner)
    candidates = _drop_observed(scanner, [c for c in fetched if c.session_id not in excluded])

    # Deep candidates dispatch alongside fast ones, so the two share one in-flight budget: the deep
    # pass gets whatever headroom the fast pass left. At zero there is nothing left to dispatch, which
    # also covers the case where the fast batch used the budget on its own.
    deep_candidates: list[CandidateSession] = []
    deep_progress: _DeepProgress | None = None
    deep_limit = limit - len(candidates)
    if scanner.sweep_state.deep_swept_through is None:
        # Seed the deep clock at the fast watermark; everything before this deploy was swept
        # full-width. This happens whatever the headroom, because the fast watermark advances on every
        # tick: seeding only once headroom frees up would leave the range in between with no deep pass.
        deep_progress = _DeepProgress(swept_through=scanner.sweep_state.last_swept_at)
    elif deep_limit > 0:
        try:
            deep_candidates, deep_progress = _deep_sweep(
                scanner,
                query,
                candidate_query,
                deep_limit,
                seconds_remaining=_seconds_left(started_at),
                variant_sampling_rates=variant_rates,
            )
        except Exception:
            # Best-effort catch-up must never fail the tick: the fast pass has already found and
            # filtered its candidates, and losing them to a retry costs their reads again.
            activity.logger.exception("replay_vision.deep_sweep_failed", extra={"scanner_id": str(scanner.id)})
            record_deep_sweep_failure()

    # A never-swept scanner gets a one-off priming pass over the recordings that already exist, so
    # its page has observations without waiting for new sessions to land and settle. Strictly behind
    # the fast walk's range (bounded by the pre-advance watermark), so the two can't overlap.
    priming_candidates: list[CandidateSession] = []
    priming_headroom = limit - len(candidates) - len(deep_candidates)
    if scanner.sweep_state.primed_at is None and priming_headroom > 0:
        priming_candidates = _priming_pass(scanner, query, priming_headroom)
        # Marked on the first tick that had headroom to try, whatever the outcome: priming is
        # one-shot, and an empty or failed pass just means the regular sweep takes it from here.
        # A tick whose batches spent the whole in-flight budget defers priming to a later tick.
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk, primed_at__isnull=True).update(
            primed_at=timezone.now()
        )

    # Sessions that repeatedly exhausted the rasterizer's whole retry envelope (the Class B
    # compositor wedge) get quarantined for the counter's TTL window; each dispatch would otherwise
    # burn up to an hour of shared rasterizer capacity on a render that cannot finish. The watermark
    # still advances past them, so they are skipped, not retried forever.
    stuck = read_stuck_session_ids(
        inputs.team_id, [c.session_id for c in [*candidates, *deep_candidates, *priming_candidates]]
    )
    if stuck:
        activity.logger.warning("replay_vision.stuck_sessions_skipped %d", len(stuck))
        record_sweep_outcome("stuck_sessions_skipped")
        candidates = [c for c in candidates if c.session_id not in stuck]
        deep_candidates = [c for c in deep_candidates if c.session_id not in stuck]
        priming_candidates = [c for c in priming_candidates if c.session_id not in stuck]

    if deep_candidates:
        record_deep_candidates(len(deep_candidates))
    # A full page counts even when every row was filtered out, because more matching recordings are waiting.
    found = bool(candidates or deep_candidates or priming_candidates or batch.saturated)
    if found:
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(last_found_candidates_at=timezone.now())
    record_sweep_outcome(
        "candidates_found" if found else "no_candidates",
        candidates=len(candidates) + len(deep_candidates) + len(priming_candidates),
    )
    return FindScannerCandidatesOutput(
        candidates=[CandidateSessionPayload(session_id=c.session_id, session_end=c.session_end) for c in candidates],
        saturated=batch.saturated,
        # Held at the fast watermark once the walk reached the end, so the advance never moves it back.
        swept_through=scanner.sweep_state.last_swept_at if fast_done else candidate_query.settle_cutoff,
        keyset_end=batch.keyset_end,
        keyset_session_id=batch.keyset_session_id,
        deep_candidates=[
            CandidateSessionPayload(session_id=c.session_id, session_end=c.session_end) for c in deep_candidates
        ],
        deep_swept_through=deep_progress.swept_through if deep_progress else None,
        deep_keyset_session_id=deep_progress.seen_session_id if deep_progress else "",
        priming_candidates=[
            CandidateSessionPayload(session_id=c.session_id, session_end=c.session_end) for c in priming_candidates
        ],
        variant_sampling_rates=variant_rates,
        started_from_last_swept_at=scanner.sweep_state.last_swept_at,
        started_from_last_seen_session_id=scanner.sweep_state.last_seen_session_id,
    )


# Ceiling on the ids inlined into the deep query; past it the walk re-fetches observed sessions,
# which the post-query filter below then drops.
_DEEP_SWEEP_MAX_EXCLUSIONS = 20_000


def _priming_pass(scanner: ReplayScanner, query: RecordingsQuery, headroom: int) -> list[CandidateSession]:
    """A few of the freshest already-settled recordings from before the fast walk's range.

    Ignores the scanner's sampling rate, since priming exists to produce examples now.
    Never raises: priming is advisory and must not fail the tick that carries the real sweep.
    """
    window_start = timezone.now() - PRIMING_LOOKBACK
    if window_start >= scanner.sweep_state.last_swept_at:
        # The watermark already covers the whole priming window (a scanner that sat throttled or
        # unswept for over a day); there is nothing behind the fast walk to prime from.
        return []
    try:
        # Excluded inside the query so a pass re-armed after a refused claim spends its limit on unscanned sessions, and the slice loses nothing because a pass only runs below the allowance.
        observed = list(
            ReplayObservation.objects.filter(team_id=scanner.team_id, scanner_id=scanner.id).values_list(
                "session_id", flat=True
            )[:PRIMING_SCAN_SESSIONS]
        )
        # Priming only tops a scanner up to PRIMING_SCAN_SESSIONS observations from any source, counting dispatches still in flight, so retries cannot prime past that.
        owed = PRIMING_SCAN_SESSIONS - len(observed) - pending_enqueue_claims_for_scanner(scanner.id)
        if owed <= 0:
            return []
        return WindowedCandidateQuery(
            team=scanner.team,
            query=query,
            window_start=window_start,
            window_end=scanner.sweep_state.last_swept_at,
            query_type="ReplayVisionPrimingCandidateQuery",
            sampling_rate=1.0,
            sampling_salt=str(scanner.id),
            exclude_session_ids=observed,
            candidate_limit=min(owed, headroom),
            max_execution_time_seconds=PRIMING_MAX_EXECUTION_SECONDS,
            scanner_id=str(scanner.id),
        ).run()
    except Exception:
        activity.logger.exception("replay_vision.priming_pass_failed")
        record_sweep_outcome("priming_failed")
        return []


# Kept back for the activity's own wrap-up (exclusion filtering, result serialization).
_DEEP_QUERY_RESERVE_SECONDS = 60
# Below this a deep query over a padded events window has no realistic chance of finishing.
_DEEP_QUERY_MIN_SECONDS = 60


def _deep_execution_budget(seconds_remaining: float) -> int:
    """ClickHouse budget for one deep query, or 0 when too little of the activity is left to try.

    Zero rather than a sliver, because a doomed query still costs a cadence stamp.
    """
    affordable = int(seconds_remaining) - _DEEP_QUERY_RESERVE_SECONDS
    if affordable < _DEEP_QUERY_MIN_SECONDS:
        return 0
    return min(DEEP_SWEEP_MAX_EXECUTION_SECONDS, affordable)


def _deep_sweep(
    scanner: ReplayScanner,
    query: RecordingsQuery,
    fast_query: ScannerCandidateQuery,
    limit: int,
    *,
    seconds_remaining: float,
    variant_sampling_rates: dict[str, float] | None = None,
) -> tuple[list[CandidateSession], _DeepProgress | None]:
    """Catch-up pass behind the fast watermark with the full events lookback.

    The fast sweep's narrow events window can miss a session whose only matching event happened hours
    before it ended; this pass re-walks the already-swept range with full-width windows every
    `DEEP_SWEEP_INTERVAL`, excluding sessions the scanner already observed. Bounded above by
    `last_swept_at` so it never overlaps the fast keyset's territory.
    """
    state = scanner.sweep_state
    assert state.deep_swept_through is not None  # seeded by the caller before the first pass runs
    swept_through = state.deep_swept_through
    now = timezone.now()
    if swept_through >= state.last_swept_at:
        return [], None
    # Cadence runs off the last attempt, not the progress watermark: the watermark deliberately stays
    # put when a pass is cut short, and gating on it would let every such pass re-run on the next tick.
    last_attempt = state.deep_attempted_at or swept_through
    # The factor is >= 1, so the unstretched interval is a sound pre-filter that skips pricing the
    # spend buckets on the ~143 of 144 ticks where the pass is not remotely due.
    if now - last_attempt < DEEP_SWEEP_INTERVAL:
        return [], None
    factor = deep_sweep_throttle_factor(
        deep_spend_bytes_per_day(
            buckets_or_pre_split(state.deep_read_bytes_by_hour, state.sweep_read_bytes_by_hour),
            now,
        )
    )
    if now - last_attempt < DEEP_SWEEP_INTERVAL * factor:
        return [], None

    # Only the fast pass's events window can cost it candidates, so with nothing matching on events
    # this pass would only re-find what the fast pass already dispatched — advance and skip the query.
    # `updated_at` is compared against the attempt stamp (both wall-clock) and is safe to read as
    # "query may have changed" because watermarks advance through queryset updates, which skip it.
    settled_since_last_edit = state.deep_attempted_at is not None and scanner.updated_at <= state.deep_attempted_at
    if settled_since_last_edit and not fast_query.matches_on_events():
        return [], _DeepProgress(swept_through=state.last_swept_at)
    # An edit invalidates the cursor: it points partway into a window the new filters have never walked.
    cursor_session_id = (state.deep_seen_session_id if settled_since_last_edit else None) or None

    window_end = min(state.last_swept_at, swept_through + DEEP_SWEEP_MAX_WINDOW)

    budget = _deep_execution_budget(seconds_remaining)
    if budget == 0:
        return [], None

    # Excluded on observation rows rather than the `$recording_observed` event: that event only lands
    # on the success path, so failed and ineligible sessions would keep matching forever, and it is
    # ingested, so it is not ours to trust.
    observed_session_ids = list(
        ReplayObservation.objects.filter(
            team_id=scanner.team_id,
            scanner_id=scanner.id,
            created_at__gte=swept_through,
        ).values_list("session_id", flat=True)[:_DEEP_SWEEP_MAX_EXCLUSIONS]
    )

    deep_query = WindowedCandidateQuery(
        team=scanner.team,
        query=query,
        user=scanner.created_by,
        window_start=swept_through,
        window_end=window_end,
        ascending=True,
        cursor_end_time=swept_through if cursor_session_id else None,
        cursor_session_id=cursor_session_id,
        query_type=DEEP_SWEEP_CANDIDATE_QUERY_TYPE,
        sampling_rate=scanner.sampling_rate,
        sampling_salt=str(scanner.id),
        exclude_session_ids=observed_session_ids,
        candidate_limit=limit,
        max_execution_time_seconds=budget,
        scanner_id=str(scanner.id),
        variant_sampling_rates=variant_sampling_rates,
    )
    # Stamped before the query, so a pass that times out still counts against the cadence. Queryset
    # update rather than save(): `updated_at` means "the scanner was edited", which the skip above reads.
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.id).update(deep_attempted_at=now)
    deep_candidates = deep_query.run()

    if len(deep_candidates) == limit:
        # Filled up, so resume from the last row rather than re-walking. Oldest-first means everything
        # below it is covered, which is what lets the watermark move at all here.
        last = deep_candidates[-1]
        progress = _DeepProgress(swept_through=last.session_end, seen_session_id=last.session_id)
    else:
        progress = _DeepProgress(swept_through=window_end)
    # The in-query exclusion is a bounded cost optimization; this filter is what guarantees an
    # already-observed session never burns dispatch headroom, however far past the cap the backlog is.
    return _drop_observed(scanner, deep_candidates), progress


def _drop_observed(scanner: ReplayScanner, candidates: list[CandidateSession]) -> list[CandidateSession]:
    """Drop sessions this scanner already has an observation row for.

    A recording that is still growing matches the fast walk again after it was observed, and admission
    refuses it. Filtering here saves starting an apply workflow that exits at its first activity.
    """
    if not candidates:
        return candidates
    observed = set(
        ReplayObservation.objects.filter(
            team_id=scanner.team_id,
            scanner_id=scanner.id,
            session_id__in=[c.session_id for c in candidates],
        ).values_list("session_id", flat=True)
    )
    return [c for c in candidates if c.session_id not in observed]
