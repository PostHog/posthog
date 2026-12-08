from dataclasses import replace
from typing import Any, Literal
from uuid import UUID

from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import F, QuerySet
from django.db.models.lookups import LessThanOrEqual
from django.utils import timezone

import psycopg.errors
import posthoganalytics
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog import redis
from posthog.event_usage import groups
from posthog.models.organization import OrganizationMembership

from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.core.metrics import record_scanner_limit_reached
from products.replay_vision.backend.distinct_ids import replay_vision_distinct_id
from products.replay_vision.backend.enqueue_claims import release_enqueue_claim
from products.replay_vision.backend.learned_rules import current_ruleset_ids
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_observation_feed_dismissal import ReplayObservationFeedDismissal
from products.replay_vision.backend.models.replay_observation_feed_impression import ReplayObservationFeedImpression
from products.replay_vision.backend.models.replay_observation_label import ReplayObservationLabel
from products.replay_vision.backend.models.replay_observation_media import ReplayObservationMedia
from products.replay_vision.backend.models.replay_observation_rank import ReplayObservationRank
from products.replay_vision.backend.models.replay_observation_view import ReplayObservationView
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.models.replay_scanner_backfill import BackfillStatus, ReplayScannerBackfill
from products.replay_vision.backend.models.replay_vision_admission_budget import (
    ReplayVisionAdmissionBudget,
    org_admission_budget_row,
    write_scanner_admission_budget,
)
from products.replay_vision.backend.models.vision_alert import VisionAlertMatch
from products.replay_vision.backend.quota import (
    BillingPeriod,
    OrgCreditCap,
    QuotaState,
    ScannerBudget,
    compute_scanner_budget,
    free_credits_ceiling,
    org_credit_cap_for,
    quota_state_for_cap,
)
from products.replay_vision.backend.scope.load import experiment_id_of
from products.replay_vision.backend.temporal.constants import ADMISSION_BUDGET_TTL, CREATE_OBSERVATION_TIMEOUT
from products.replay_vision.backend.temporal.decorators import track_activity
from products.replay_vision.backend.temporal.errors import (
    BILLING_SYNC_PENDING_ERROR_TYPE,
    SCANNER_ADMISSION_BUSY_ERROR_TYPE,
)
from products.replay_vision.backend.temporal.metrics import (
    record_consent_skip,
    record_quota_exhausted_skip,
    record_scanner_admission_busy,
)
from products.replay_vision.backend.temporal.query_budget import bounded_queries
from products.replay_vision.backend.temporal.snapshots import BackfillScannerSnapshot, ScannerSnapshot
from products.replay_vision.backend.temporal.state import clear_observation_state
from products.replay_vision.backend.temporal.types import CreateObservationInputs, CreateObservationOutput

# One event per scanner and reason per hour. Without a gate, an org past its limit emits one event
# for every session it refuses, which is its entire scan volume.
_SCAN_BLOCKED_DEDUP_TTL_SECONDS = 60 * 60


def _build_scanner_snapshot(
    scanner: ReplayScanner, *, variant_sampling_rates: dict[str, float] | None = None
) -> dict[str, Any]:
    snapshot = ScannerSnapshot.from_scanner(scanner)
    if variant_sampling_rates is not None:
        snapshot = snapshot.model_copy(update={"variant_sampling_rates": variant_sampling_rates})
    return snapshot.model_dump(mode="json")


def capture_scan_blocked(
    *,
    scanner: ReplayScanner,
    reason: Literal["quota", "free_credits", "consent"],
    triggered_by: ObservationTrigger,
    quota: QuotaState | None = None,
) -> None:
    """Internal cross-customer telemetry for a scan refused before it created a row.

    The Prometheus skip counters carry no team label, so this event is the only per-team record of a
    refused scan.
    """
    dedup_key = f"@posthog/replay-vision/scan-blocked/{reason}/{scanner.pk}"
    try:
        # Also the retry gate: an activity retry re-enters this branch and the key is already held.
        if not redis.get_client().set(dedup_key, b"1", nx=True, ex=_SCAN_BLOCKED_DEDUP_TTL_SECONDS):
            return
        posthoganalytics.capture(
            distinct_id=replay_vision_distinct_id(scanner.team_id),
            event="replay_vision_scan_blocked",
            properties={
                "reason": reason,
                "scanner_id": str(scanner.pk),
                "scanner_type": scanner.scanner_type,
                "triggered_by": str(triggered_by),
                # None for a reason that has no cap behind it, such as missing consent.
                "credit_limit": quota.credit_limit if quota else None,
                "credits_used": quota.credits_used if quota else None,
                "team_id": scanner.team_id,
                "organization_id": str(scanner.team.organization_id),
            },
            groups=groups(scanner.team.organization, scanner.team),
        )
    except Exception:
        # Fail-soft: the scan is already refused and the caller returns next, so raising here would
        # retry an activity whose decision cannot change.
        activity.logger.exception(
            "replay_vision.scan_blocked_capture_failed",
            extra={"scanner_id": str(scanner.pk), "reason": reason},
        )


@activity.defn
@track_activity()
def create_observation_activity(inputs: CreateObservationInputs) -> CreateObservationOutput:
    """Snapshot the full scanner state and INSERT the row in `pending`; UNIQUE conflicts return `was_created=False` unless the row is this workflow's own lost-result insert, which is reclaimed."""
    release_claim = True
    try:
        return _create_observation(inputs)
    except BaseException as e:
        # A busy admission keeps its claim: the retry lands in seconds, and decaying the claim here
        # would let dispatchers admit more applies into the very contention being backed off from.
        release_claim = not (isinstance(e, ApplicationError) and e.type == SCANNER_ADMISSION_BUSY_ERROR_TYPE)
        raise
    finally:
        # Every non-busy exit resolves the row's existence, so the claim is done; TTL covers a crash.
        if release_claim:
            release_enqueue_claim(
                team_id=inputs.team_id,
                scanner_id=inputs.scanner_id,
                workflow_id=inputs.workflow_id,
                backfill_id=inputs.backfill_id,
            )


def _try_cached_admission(
    budget_row: QuerySet[ReplayVisionAdmissionBudget],
    cost: int,
    period: BillingPeriod,
    credit_limit: int | None,
    ceiling: int | None,
) -> bool:
    """One conditional UPDATE admits `cost` against a cached budget row, with no aggregates.

    `credit_limit` is the live limit the row must have been refreshed under, so a limit a person or billing
    changes misses at once rather than at the next refresh. False means the row is missing or stale, the
    period rolled, the limit changed, or the headroom under `ceiling` ran out; the locked refresh resolves which.
    """
    fresh_after = timezone.now() - ADMISSION_BUDGET_TTL
    budget = budget_row.filter(period_start=period.start, refreshed_at__gte=fresh_after, credit_limit=credit_limit)
    if ceiling is not None:
        budget = budget.filter(LessThanOrEqual(F("credits_used") + F("credits_since_refresh") + cost, ceiling))
    return bool(budget.update(credits_since_refresh=F("credits_since_refresh") + cost))


def _admit_within_cap(scanner: ReplayScanner, cost: int, period: BillingPeriod) -> ScannerBudget | None:
    """Admit `cost` against the scanner's cap; None on admission, the refusing budget otherwise.

    A cache miss recomputes the spend aggregates under the row locks, rewrites the cache, and
    decides from the fresh figure, so the aggregates run once per TTL instead of once per admission.
    The admitting UPDATE and the observation INSERT share the caller's transaction, so a failed
    insert rolls its admission back.
    """
    locked = (
        # Locked before any budget row on every path so a concurrent limit edit lands first, and NO KEY UPDATE so an insert's foreign-key check does not wait.
        ReplayScanner.all_origins.select_for_update(of=("self",), no_key=True)
        .filter(pk=scanner.pk)
        .only("pk", "credit_limit")
        .first()
    )
    if locked is None or locked.credit_limit is None:
        # Uncapped (or deleted) by the time the lock resolved; nothing to enforce.
        return None
    scanner_row = ReplayVisionAdmissionBudget.objects.filter(scanner_id=scanner.pk)
    if _try_cached_admission(scanner_row, cost, period, locked.credit_limit, locked.credit_limit):
        return None
    # The org admission enforces a free-only ceiling, so this cache holds the scanner's own spend only.
    budget = compute_scanner_budget(scanner, period, include_free_credits=False)
    admitted = not budget.would_exceed(cost)
    refreshed_at = timezone.now()
    # The reset supersedes every earlier increment: a fast-path admission holds its row lock to
    # commit, so this refresh either saw its committed in-flight row in the aggregates or timed
    # out against it — no admission can be uncommitted here with its increment surviving.
    credits_since_refresh = cost if admitted else 0
    write_scanner_admission_budget(
        scanner_id=scanner.pk,
        organization_id=scanner.team.organization_id,
        credit_limit=locked.credit_limit,
        period_start=period.start,
        credits_used=budget.credits_used,
        credits_since_refresh=credits_since_refresh,
        refreshed_at=refreshed_at,
    )
    return None if admitted else budget


class _OrgLimitRefused(Exception):
    def __init__(self, quota: QuotaState) -> None:
        super().__init__("org credit limit reached at admission")
        self.quota = quota


def _skip_for_quota(
    scanner: ReplayScanner, inputs: CreateObservationInputs, quota: QuotaState, *, free_credits: bool = False
) -> CreateObservationOutput:
    # Free credits running out pauses one free-only scanner, so it counts as a scanner limit, not an org block.
    if free_credits:
        record_scanner_limit_reached("admission")
    else:
        record_quota_exhausted_skip(scanner.scanner_type)
    activity.logger.info(
        "Skipping observation: free credits used" if free_credits else "Skipping observation: monthly quota exhausted",
        extra={
            "scanner_id": str(inputs.scanner_id),
            "team_id": inputs.team_id,
            "session_id": inputs.session_id,
            "credit_limit": quota.credit_limit,
            "credits_used": quota.credits_used,
        },
    )
    capture_scan_blocked(
        scanner=scanner,
        reason="free_credits" if free_credits else "quota",
        triggered_by=inputs.triggered_by,
        quota=quota,
    )
    return CreateObservationOutput(observation_id=None, was_created=False, scanner_type=scanner.scanner_type)


def _admit_within_org_limit(
    organization_id: UUID, cost: int, cap: OrgCreditCap, ceiling: int | None
) -> QuotaState | None:
    """Admit `cost` against `ceiling`, the org limit or a free-only scanner's free credits; None on admission, else the refusing state.

    One conditional UPDATE on the org's row, so concurrent applies across its scanners cannot overshoot.
    With no ceiling the admission still records its spend here, so a free-only scanner's check sees it.
    """
    org_row = org_admission_budget_row(organization_id)
    if _try_cached_admission(org_row, cost, cap.period, cap.credit_limit, ceiling):
        return None
    locked = org_row.select_for_update()
    if locked.first() is not None:
        # A waiter that queued behind another refresh finds the cache warm again, so skip the aggregates.
        if _try_cached_admission(org_row, cost, cap.period, cap.credit_limit, ceiling):
            return None
    else:
        # A racing creator waits on the unique key and then takes the row lock below.
        ReplayVisionAdmissionBudget.objects.bulk_create(
            [
                ReplayVisionAdmissionBudget(
                    organization_id=organization_id,
                    period_start=cap.period.start,
                    credit_limit=cap.credit_limit,
                    credits_used=0,
                    refreshed_at=timezone.now(),
                )
            ],
            ignore_conflicts=True,
        )
        locked.first()
    quota = replace(quota_state_for_cap(organization_id, cap), credit_limit=ceiling)
    admitted = not quota.would_exceed(cost)
    org_row.update(
        period_start=cap.period.start,
        credit_limit=cap.credit_limit,
        credits_used=quota.credits_used,
        refreshed_at=timezone.now(),
        # Safe to reset: fast-path admissions held this row's lock until commit, so the aggregates include them.
        credits_since_refresh=cost if admitted else 0,
    )
    return None if admitted else quota


def _reclaim_own_pending_insert(inputs: CreateObservationInputs) -> CreateObservationOutput | None:
    """A still-PENDING row stamped with our own workflow id is our earlier lost-result insert."""
    existing = ReplayObservation.objects.filter(scanner_id=inputs.scanner_id, session_id=inputs.session_id).first()
    if existing is None or existing.workflow_id != inputs.workflow_id or existing.status != ObservationStatus.PENDING:
        return None
    # Route through the validator so a malformed legacy snapshot surfaces as a tagged non-retryable error.
    existing_snapshot = ScannerSnapshot.load_for(existing.id, existing.scanner_snapshot)
    return CreateObservationOutput(
        observation_id=existing.id,
        was_created=True,
        scanner_type=existing_snapshot.scanner_type,
        watches_experiment=experiment_id_of(existing_snapshot) is not None,
        attempt_created_at=existing.created_at,
    )


def _retakeable_statuses(inputs: CreateObservationInputs, backfill: ReplayScannerBackfill | None) -> tuple[str, ...]:
    """The finished statuses this run re-scans in place: a person's retry also takes back an ineligible session."""
    if inputs.triggered_by == ObservationTrigger.RETRY:
        return (ObservationStatus.FAILED, ObservationStatus.INELIGIBLE)
    if backfill is not None:
        return (ObservationStatus.FAILED,)
    return ()


def _clear_prior_attempt(observation: ReplayObservation) -> None:
    """Delete what hangs off the row's earlier attempt, as the CASCADE did when a retry replaced the row.

    A model that gains a foreign key to ReplayObservation belongs here too, or it carries over to the new result."""
    ReplayObservationLabel.objects.filter(observation_id=observation.id, team_id=observation.team_id).delete()
    # Loaded rather than bulk-deleted so the post_delete receiver expires the exported assets.
    ReplayObservationMedia.objects.unscoped().filter(observation_id=observation.id).delete()
    for model in (
        ReplayObservationRank,
        ReplayObservationView,
        ReplayObservationFeedImpression,
        ReplayObservationFeedDismissal,
        VisionAlertMatch,
    ):
        model.objects.unscoped().filter(observation_id=observation.id).delete()
    # The fetch activities skip a stashed key, so the earlier attempt's events would be scanned again.
    transaction.on_commit(lambda: clear_observation_state(str(observation.id)))


_RETAKE_KEEPS = frozenset({"id", "scanner", "team", "session_id"})


def _fresh_attempt_defaults(row_fields: dict[str, Any]) -> dict[str, Any]:
    """Model defaults for every column `row_fields` leaves out, so a retake starts from what an insert would.

    Without it the failed attempt's error_reason, started_at and session metadata would survive onto the new run."""
    return {
        field.attname: field.get_default()
        for field in ReplayObservation._meta.concrete_fields
        if field.name not in _RETAKE_KEEPS and field.name not in row_fields and field.attname not in row_fields
    }


def _retake_finished_row(
    inputs: CreateObservationInputs, row_fields: dict[str, Any], statuses: tuple[str, ...]
) -> CreateObservationOutput | None:
    """Retake the session's finished row in place, so the scan re-runs without freeing the UNIQUE slot.

    Filtered on `statuses` so a concurrent success wins and this no-ops."""
    retaken = ReplayObservation.objects.filter(
        scanner_id=inputs.scanner_id, session_id=inputs.session_id, status__in=statuses
    ).update(**_fresh_attempt_defaults(row_fields), **row_fields)
    if not retaken:
        return None
    existing = ReplayObservation.objects.get(scanner_id=inputs.scanner_id, session_id=inputs.session_id)
    _clear_prior_attempt(existing)
    # Route through the validator so a malformed snapshot surfaces as a tagged non-retryable error.
    existing_snapshot = ScannerSnapshot.load_for(existing.id, existing.scanner_snapshot)
    return CreateObservationOutput(
        observation_id=existing.id,
        was_created=True,
        scanner_type=existing_snapshot.scanner_type,
        watches_experiment=experiment_id_of(existing_snapshot) is not None,
        attempt_created_at=existing.created_at,
    )


def _create_observation(inputs: CreateObservationInputs) -> CreateObservationOutput:
    # team__organization is prefetched for the AI-consent check below.
    scanner = (
        # `all_origins`: this is the persistence step for every scan, inline ones included.
        ReplayScanner.all_origins.filter(pk=inputs.scanner_id, team_id=inputs.team_id)
        .select_related("team", "team__organization")
        .first()
    )
    if scanner is None:
        raise ValueError(f"ReplayScanner {inputs.scanner_id} not found for team {inputs.team_id}")

    backfill = None
    if inputs.backfill_id is not None:
        backfill = ReplayScannerBackfill.objects.for_team(inputs.team_id).filter(pk=inputs.backfill_id).first()
        if backfill is None or backfill.scanner_id != scanner.id:
            raise ValueError(f"ReplayScannerBackfill {inputs.backfill_id} not found for scanner {inputs.scanner_id}")
        if backfill.status == BackfillStatus.CANCELLED:
            # Cancelled between dispatch and persistence — honor the cancel instead of creating a row.
            activity.logger.info(
                "Skipping observation: backfill cancelled",
                extra={"backfill_id": str(inputs.backfill_id), "session_id": inputs.session_id},
            )
            return CreateObservationOutput(observation_id=None, was_created=False, scanner_type=scanner.scanner_type)

    # No AI processing of recordings without organization consent, even for scanners created earlier.
    if not scanner.team.organization.is_ai_data_processing_approved:
        record_consent_skip(scanner.scanner_type)
        activity.logger.info(
            "Skipping observation: AI data processing not approved for organization",
            extra={"scanner_id": str(inputs.scanner_id), "team_id": inputs.team_id, "session_id": inputs.session_id},
        )
        capture_scan_blocked(scanner=scanner, reason="consent", triggered_by=inputs.triggered_by)
        return CreateObservationOutput(
            observation_id=None,
            was_created=False,
            scanner_type=scanner.scanner_type,
        )

    if inputs.triggered_by_user_id is not None:
        # The activity is the persistence boundary, so re-check team membership rather than trusting the trigger.
        is_member = OrganizationMembership.objects.filter(
            user_id=inputs.triggered_by_user_id,
            organization_id=scanner.team.organization_id,
        ).exists()
        if not is_member:
            raise ValueError(
                f"User {inputs.triggered_by_user_id} is not a member of scanner {inputs.scanner_id}'s organization"
            )

    # Backfill applies run the frozen config, not the scanner's current one.
    if backfill is not None:
        frozen = BackfillScannerSnapshot.load_for_backfill(backfill.id, backfill.scanner_snapshot)
        observation_snapshot = frozen.to_observation_snapshot()
        if inputs.variant_sampling_rates is not None:
            # The rates are the dispatching tick's, computed from live rollout shares, so they
            # ride in on the inputs rather than living in the frozen config.
            observation_snapshot = observation_snapshot.model_copy(
                update={"variant_sampling_rates": inputs.variant_sampling_rates}
            )
        snapshot_dict = observation_snapshot.model_dump(mode="json")
        priced_model = frozen.model
    else:
        snapshot_dict = _build_scanner_snapshot(scanner, variant_sampling_rates=inputs.variant_sampling_rates)
        priced_model = scanner.model

    organization_id = scanner.team.organization_id
    cap = org_credit_cap_for(scanner.team.organization, organization_id)
    if cap.awaiting_billing_sync:
        # A lost-result retry reclaims its own PENDING row first, or the row holds its reserved credits until the reaper.
        reclaimed_output = _reclaim_own_pending_insert(inputs)
        if reclaimed_output is not None:
            return reclaimed_output
        # Its zero credits are a placeholder, so retry until the sync lands rather than drop the session as over quota.
        raise ApplicationError("Billing has not synced this organization yet", type=BILLING_SYNC_PENDING_ERROR_TYPE)
    # A free-only scanner stops at the org's free credits, below any billing limit.
    ceiling = free_credits_ceiling(cap) if scanner.free_only else cap.credit_limit
    # The free credits, not the org's own limit, are what stops the scanner when they sit below that limit.
    free_credits_bound = (
        scanner.free_only and ceiling is not None and (cap.credit_limit is None or ceiling < cap.credit_limit)
    )
    # Unlocked pre-check, so an exhausted org skips the snapshot and admission work.
    if ceiling is not None:
        with bounded_queries(CREATE_OBSERVATION_TIMEOUT):
            quota = quota_state_for_cap(organization_id, cap)
        if scanner.free_only:
            quota = replace(quota, credit_limit=ceiling)
        if quota.would_exceed(observation_credits_for_model(priced_model)):
            # A retry's own lost-result insert counts as spend here, so reclaim it rather than strand it.
            return _reclaim_own_pending_insert(inputs) or _skip_for_quota(
                scanner, inputs, quota, free_credits=free_credits_bound
            )
    # Learned rules are not scanner config, so a backfill runs with the current ones rather than frozen ones.
    snapshot_dict["learned_ruleset_ids"] = current_ruleset_ids(scanner.team_id, scanner.id)

    # Shared by the insert and the retake below, so a column added here can't be set on one path only.
    row_fields: dict[str, Any] = {
        "status": ObservationStatus.PENDING,
        # `replay_observation_completed_at_matches_status` requires a pending row to carry no completion time.
        "completed_at": None,
        # The reservation and the usage receipt both window off this, so a retake that kept the failed
        # attempt's stamp would bill into a period that may already be closed.
        "created_at": timezone.now(),
        "workflow_id": inputs.workflow_id,
        "scanner_snapshot": snapshot_dict,
        "triggered_by": inputs.triggered_by,
        "triggered_by_user_id": inputs.triggered_by_user_id,
        "backfill": backfill,
    }

    # Priced from `priced_model` (the frozen snapshot model for backfills), matching what the
    # observation will actually charge, not the scanner's current model.
    cost = observation_credits_for_model(priced_model)
    try:
        with transaction.atomic(), bounded_queries(CREATE_OBSERVATION_TIMEOUT):
            # SET LOCAL covers the whole admission transaction: the fast-path UPDATEs and the refresh
            # locks give up after 2s and defer to the activity's backoff instead of camping in
            # Postgres's lock queue. The 2s grace absorbs the rows' brief blocking holders (scanner
            # save()), which NOWAIT would turn into instant admission failures.
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '2s'")
            # Capped scanners admit against the cached admission budget so concurrent applies cannot overshoot the cap.
            # Every path locks the scanner row, then its budget row, then the org row, so admissions cannot deadlock.
            if scanner.credit_limit is not None:
                refused_budget = _admit_within_cap(scanner, cost, cap.period)
                if refused_budget is not None:
                    # A retry's own first insert counts as in-flight spend, so reclaim it instead of
                    # stranding it PENDING. Only the own-reclaim case returns here; any other existing
                    # row (including a retakeable FAILED one, which would spend fresh budget) falls
                    # through to the capped skip.
                    reclaimed_output = _reclaim_own_pending_insert(inputs)
                    if reclaimed_output is not None:
                        return reclaimed_output
                    # No blocked event here: this refusal holds the admission row lock, which cannot
                    # wait on a Redis and an analytics round trip.
                    record_scanner_limit_reached("admission")
                    activity.logger.info(
                        "Skipping observation: scanner credit limit reached",
                        extra={
                            "scanner_id": str(inputs.scanner_id),
                            "team_id": inputs.team_id,
                            "session_id": inputs.session_id,
                            "credit_limit": refused_budget.credit_limit,
                            "credits_used": refused_budget.credits_used,
                        },
                    )
                    return CreateObservationOutput(
                        observation_id=None,
                        was_created=False,
                        scanner_type=scanner.scanner_type,
                    )
            refused_quota = _admit_within_org_limit(organization_id, cost, cap, ceiling)
            if refused_quota is not None:
                raise _OrgLimitRefused(refused_quota)
            # A retake spends fresh budget, so it must commit in the same transaction as its admissions:
            # a rolled-back retake then gives the credits back. It cannot wait for the IntegrityError
            # handler, which runs after the transaction aborted.
            if retakeable := _retakeable_statuses(inputs, backfill):
                retaken_output = _retake_finished_row(inputs, row_fields, retakeable)
                if retaken_output is not None:
                    return retaken_output

            observation = ReplayObservation.objects.create(
                scanner=scanner,
                team=scanner.team,
                session_id=inputs.session_id,
                **row_fields,
            )
    except OperationalError as e:
        if not isinstance(e.__cause__, psycopg.errors.LockNotAvailable):
            raise
        record_scanner_admission_busy(scanner.scanner_type)
        activity.logger.info(
            "Scanner admission lock busy; deferring to activity retry",
            extra={
                "scanner_id": str(inputs.scanner_id),
                "team_id": inputs.team_id,
                "session_id": inputs.session_id,
            },
        )
        raise ApplicationError(
            "Scanner admission lock busy; retried with backoff",
            type=SCANNER_ADMISSION_BUSY_ERROR_TYPE,
        ) from e
    except _OrgLimitRefused as refused:
        reclaimed_output = _reclaim_own_pending_insert(inputs)
        if reclaimed_output is not None:
            return reclaimed_output
        return _skip_for_quota(scanner, inputs, refused.quota, free_credits=free_credits_bound)
    except IntegrityError as e:
        # Only swallow the dedup case; FK / CHECK violations should fail the activity.
        if not isinstance(e.__cause__, psycopg.errors.UniqueViolation):
            raise
        existing = ReplayObservation.objects.filter(scanner_id=inputs.scanner_id, session_id=inputs.session_id).first()
        if existing is None:
            # Conflicting row was deleted between INSERT and SELECT; let Temporal retry the INSERT.
            raise ApplicationError(
                f"Observation for ({inputs.scanner_id}, {inputs.session_id}) was deleted mid-create",
                non_retryable=False,
            )
        # Route through the validator so a malformed legacy snapshot surfaces as a tagged non-retryable error.
        existing_snapshot = ScannerSnapshot.load_for(existing.id, existing.scanner_snapshot)
        if existing.status in _retakeable_statuses(inputs, backfill):
            # The row finished after admission looked at it. A retake here would skip admission, so retry
            # the activity, which retakes it under admission.
            raise ApplicationError(
                f"Observation for ({inputs.scanner_id}, {inputs.session_id}) failed mid-create",
                non_retryable=False,
            )
        # A still-PENDING row stamped with our own workflow id is our earlier lost-result insert — reclaim it.
        reclaimed = existing.workflow_id == inputs.workflow_id and existing.status == ObservationStatus.PENDING
        return CreateObservationOutput(
            observation_id=existing.id,
            was_created=reclaimed,
            scanner_type=existing_snapshot.scanner_type,
            watches_experiment=experiment_id_of(existing_snapshot) is not None,
            attempt_created_at=existing.created_at if reclaimed else None,
        )

    # Read off the snapshot this row froze, not the live scanner. A backfill apply runs the frozen
    # config, so a scanner retargeted or cleared mid-backfill still owes its in-flight observations
    # the attribution their snapshot describes. Reading the live row would skip it and leave paid
    # observations unlabeled.
    frozen_snapshot = ScannerSnapshot.load_for(observation.id, snapshot_dict)
    return CreateObservationOutput(
        observation_id=observation.id,
        was_created=True,
        scanner_type=frozen_snapshot.scanner_type,
        watches_experiment=experiment_id_of(frozen_snapshot) is not None,
        attempt_created_at=observation.created_at,
    )
