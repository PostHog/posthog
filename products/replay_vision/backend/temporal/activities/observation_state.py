import datetime as dt
from collections.abc import Callable, Container
from functools import partial
from typing import Any
from uuid import UUID, uuid5

from django.db import transaction
from django.utils import timezone

import structlog
import posthoganalytics
from temporalio import activity

from posthog.settings import SITE_URL
from posthog.usage_ingestion.client import UsageRecord, report_usage

from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.core.scanners.monitor import MonitorOutput
from products.replay_vision.backend.distinct_ids import replay_vision_distinct_id
from products.replay_vision.backend.error_kinds import INELIGIBLE_KINDS, ErrorKind, FailureKind, parse_error_reason
from products.replay_vision.backend.models.replay_observation import (
    GROUP_KEY_MAX_LENGTH,
    ObservationStatus,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_observation_usage import ReplayObservationUsage
from products.replay_vision.backend.temporal.decorators import track_activity
from products.replay_vision.backend.temporal.metrics import (
    record_credits_consumed,
    record_failure_kind,
    record_ineligible_kind,
    record_observation,
    record_observation_e2e,
)
from products.replay_vision.backend.temporal.types import (
    MarkObservationFailedInputs,
    MarkObservationIneligibleInputs,
    MarkObservationRunningInputs,
    MarkObservationSucceededInputs,
)
from products.replay_vision.backend.temporal.vision_alerts.match_hook import record_alert_matches_guarded

logger = structlog.get_logger(__name__)

_FAILURE_KINDS: frozenset[ErrorKind] = frozenset(FailureKind)


def _terminal_event_uuid(observation_id: UUID, attempt_created_at: dt.datetime) -> str:
    """One dedup key per attempt: a retry re-runs the same row, and each attempt has one terminal transition.

    `created_at` is reset on every retake, so it tells the attempts apart."""
    return str(uuid5(observation_id, attempt_created_at.isoformat()))


def _kind_from_error_reason(error_reason: str, valid_kinds: Container[ErrorKind]) -> str:
    """The kind as a metric label, or `"unknown"` when it is missing or not valid for this status."""
    kind = parse_error_reason(error_reason).kind
    return kind.value if kind is not None and kind in valid_kinds else "unknown"


# One event per terminal status, so a scan that produced nothing is countable next to
# `replay_vision_scan_completed` instead of only reaching Prometheus.
_TERMINAL_SCAN_EVENTS: dict[str, str] = {
    ObservationStatus.FAILED: "replay_vision_scan_failed",
    ObservationStatus.INELIGIBLE: "replay_vision_scan_ineligible",
}


_TERMINAL_SCAN_FIELDS = (
    "team_id",
    "team__organization_id",
    "team__uuid",
    "scanner_id",
    "triggered_by",
    "created_at",
    "scanner_snapshot__model",
    "scanner_snapshot__scanner_version",
)


def _capture_terminal_scan(
    *, observation_id: UUID, obs: dict[str, Any], status: ObservationStatus, scanner_type: str, kind: str
) -> None:
    """Internal cross-customer telemetry for a scan that ended with no result.

    `replay_vision_scan_completed` fires only on success, so on its own it is a numerator with no
    denominator: no failure rate is computable for any team, model, or scanner type. The
    human-readable half of `error_reason` stays out, because a provider message can quote session
    content, and `kind` is the enum a rate would be segmented by anyway.
    """
    event = _TERMINAL_SCAN_EVENTS.get(status)
    if event is None:
        return
    posthoganalytics.capture(
        distinct_id=replay_vision_distinct_id(obs["team_id"]),
        event=event,
        # Sharing the key with `replay_vision_scan_completed` also stops one attempt being counted as
        # both a success and a failure.
        uuid=_terminal_event_uuid(observation_id, obs["created_at"]),
        properties={
            "observation_id": str(observation_id),
            "scanner_id": str(obs["scanner_id"]),
            "scanner_type": str(scanner_type),
            "model": obs["scanner_snapshot__model"] or "",
            "triggered_by": obs["triggered_by"],
            "kind": kind,
            # The version that produced this scan, from the snapshot rather than the live scanner, so a
            # later edit cannot retro-attribute a failure to the config that replaced it.
            "scanner_version": obs["scanner_snapshot__scanner_version"],
            "team_id": obs["team_id"],
            "organization_id": str(obs["team__organization_id"]),
        },
        # Mirrors posthog.event_usage.groups() without fetching the Team row.
        groups={
            "instance": SITE_URL,
            "organization": str(obs["team__organization_id"]),
            "project": str(obs["team__uuid"]),
        },
    )


def _this_attempt(attempt_created_at: dt.datetime | None) -> dict[str, dt.datetime]:
    """Narrow a transition to the attempt that owns it; unfenced when the caller predates the field."""
    return {} if attempt_created_at is None else {"created_at": attempt_created_at}


def attempt_can_publish(observation_id: UUID, attempt_created_at: dt.datetime | None) -> bool:
    """False once the row settled without this attempt's result, whether failed by its workflow or retaken by a retry."""
    return ReplayObservation.objects.filter(
        pk=observation_id,
        status__in=[ObservationStatus.PENDING, ObservationStatus.RUNNING, ObservationStatus.SUCCEEDED],
        **_this_attempt(attempt_created_at),
    ).exists()


def mark_observation_running(inputs: MarkObservationRunningInputs) -> None:
    """Flip pending → running. Idempotent: an at-least-once retry against the now-RUNNING row is a no-op."""
    ReplayObservation.objects.filter(
        pk=inputs.observation_id,
        status=ObservationStatus.PENDING,
        **_this_attempt(inputs.attempt_created_at),
    ).update(
        status=ObservationStatus.RUNNING,
        started_at=timezone.now(),
    )


def mark_observation_terminal(
    *,
    observation_id: UUID,
    status: ObservationStatus,
    error_reason: str,
    scanner_type: str,
    valid_kinds: Container[ErrorKind],
    count_kind: Callable[[str], None],
    attempt_created_at: dt.datetime | None = None,
) -> bool:
    """Flip pending/running → `status` and record metrics/logs; idempotent no-op against already-terminal rows."""
    settling = ReplayObservation.objects.filter(
        pk=observation_id,
        status__in=[ObservationStatus.PENDING, ObservationStatus.RUNNING],
        **_this_attempt(attempt_created_at),
    )
    # Read under the row lock with the update, so a retry retaking the row after commit can't swap in its own attempt.
    with transaction.atomic():
        obs = settling.select_for_update(of=("self",)).values(*_TERMINAL_SCAN_FIELDS).first()
        if obs is None:
            return False  # No state transition — retry against an already-terminal row.
        settling.update(status=status, error_reason=error_reason, completed_at=timezone.now())
    kind = _kind_from_error_reason(error_reason, valid_kinds)
    record_observation(status.value, scanner_type)
    count_kind(kind)
    logger.info(
        f"replay_vision.observation.{status.value}",
        observation_id=str(observation_id),
        scanner_type=scanner_type,
        kind=kind,
        error_reason=error_reason,
    )
    try:
        _capture_terminal_scan(
            observation_id=observation_id, obs=obs, status=status, scanner_type=scanner_type, kind=kind
        )
    except Exception:
        # Fail-soft: the row is already settled, and the transition is sticky, so raising here would
        # retry an activity that has nothing left to do.
        logger.exception("replay_vision.observation.terminal_capture_failed", observation_id=str(observation_id))
    return True


@activity.defn
@track_activity()
def mark_observation_failed_activity(inputs: MarkObservationFailedInputs) -> None:
    """Flip pending/running → failed. Idempotent: FAILED is not in the source filter."""
    mark_observation_terminal(
        observation_id=inputs.observation_id,
        status=ObservationStatus.FAILED,
        error_reason=inputs.error_reason,
        scanner_type=inputs.scanner_type,
        valid_kinds=_FAILURE_KINDS,
        count_kind=lambda kind: record_failure_kind(kind, inputs.scanner_type),
        attempt_created_at=inputs.attempt_created_at,
    )


@activity.defn
@track_activity()
def mark_observation_ineligible_activity(inputs: MarkObservationIneligibleInputs) -> None:
    """Flip pending/running → ineligible. Idempotent: INELIGIBLE is not in the source filter."""
    mark_observation_terminal(
        observation_id=inputs.observation_id,
        status=ObservationStatus.INELIGIBLE,
        error_reason=inputs.error_reason,
        scanner_type=inputs.scanner_type,
        valid_kinds=INELIGIBLE_KINDS,
        count_kind=lambda kind: record_ineligible_kind(kind),
        attempt_created_at=inputs.attempt_created_at,
    )


def _fits_group_key(variant: str | None) -> str | None:
    """The label, or None when it cannot be stored.

    Variant keys live in a flag's JSONB filters, so nothing bounds their length, while `group_key`
    is a varchar. An oversized one would raise inside the transaction below and roll back the
    result and its usage receipt, failing a scan that otherwise succeeded. The result still carries
    the full key, so the readout reads it through the fallback instead.
    """
    if variant is None:
        return None
    return variant if len(variant) <= GROUP_KEY_MAX_LENGTH else None


def mark_observation_succeeded(inputs: MarkObservationSucceededInputs) -> bool:
    """Flip pending/running → succeeded and persist the scanner result. Idempotent: SUCCEEDED is not in the source filter.

    Returns False when the row did not settle as this attempt's success, so the caller must not publish its result."""
    with transaction.atomic():
        updated = ReplayObservation.objects.filter(
            pk=inputs.observation_id,
            status__in=[ObservationStatus.PENDING, ObservationStatus.RUNNING],
            **_this_attempt(inputs.attempt_created_at),
        ).update(
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
            scanner_result=inputs.scanner_result.model_dump(mode="json"),
            # Written in the same update as the result it labels, so the indexed column and the
            # frozen result can never disagree about which group a session fell in.
            group_key=_fits_group_key(inputs.scanner_result.experiment_variant),
        )
        if not updated:
            # Only this attempt's own earlier success makes this a retry; a row failed or retaken since means the
            # result belongs to no one, and publishing it would dedup the next attempt's deliveries away.
            if not ReplayObservation.objects.filter(
                pk=inputs.observation_id,
                status=ObservationStatus.SUCCEEDED,
                **_this_attempt(inputs.attempt_created_at),
            ).exists():
                return False
            # A retry of a scan that already succeeded resends its usage, because a worker lost after the commit never sent it.
            receipt = ReplayObservationUsage.objects.filter(observation_id=inputs.observation_id).first()
            if receipt is not None:
                transaction.on_commit(partial(_report_credits, receipt))
            return True
        # Write the usage receipt in the same transaction as the transition so a crash can't undercount.
        obs = ReplayObservation.objects.values(
            "team_id",
            "team__organization_id",
            "team__uuid",
            "scanner_id",
            "triggered_by",
            "created_at",
            "recording_subject_email",
            "scanner_snapshot__model",
            "scanner_snapshot__scanner_version",
        ).get(pk=inputs.observation_id)
        model = obs["scanner_snapshot__model"] or ""
        credits = observation_credits_for_model(model)
        receipt, receipt_created = ReplayObservationUsage.objects.get_or_create(
            observation_id=inputs.observation_id,
            defaults={
                "organization_id": obs["team__organization_id"],
                "team_id": obs["team_id"],
                "scanner_id": obs["scanner_id"],
                "observation_created_at": obs["created_at"],
                "model": model,
                "credits": credits,
            },
        )
        record_alert_matches_guarded(
            observation_id=inputs.observation_id,
            team_id=obs["team_id"],
            scanner_id=obs["scanner_id"],
            model_output=inputs.scanner_result.model_output.model_dump(mode="json"),
        )
    record_observation("succeeded", inputs.scanner_type)
    record_observation_e2e(inputs.scanner_type, (timezone.now() - obs["created_at"]).total_seconds())
    if receipt_created:
        # Gate on the receipt so a lost-result retry can't double count the burn rate.
        record_credits_consumed(inputs.scanner_type, model, credits)
    logger.info(
        "replay_vision.observation.succeeded",
        observation_id=str(inputs.observation_id),
        scanner_type=inputs.scanner_type,
    )
    model_output = inputs.scanner_result.model_output
    verdict_properties = (
        {"scanner_output_verdict": model_output.verdict} if isinstance(model_output, MonitorOutput) else {}
    )
    # Internal cross-customer telemetry: one event per succeeded scan, for adoption/volume dashboards.
    # Gated on the transition above so an at-least-once retry can't double-count a scan.
    posthoganalytics.capture(
        distinct_id=replay_vision_distinct_id(obs["team_id"]),
        event="replay_vision_scan_completed",
        # Deterministic event uuid (dedup key) so an ingestion-side retry can't produce a duplicate row.
        uuid=_terminal_event_uuid(inputs.observation_id, obs["created_at"]),
        properties={
            "observation_id": str(inputs.observation_id),
            "scanner_id": str(obs["scanner_id"]),
            "scanner_type": inputs.scanner_type.value,
            "model": model,
            "credits": credits,
            "triggered_by": obs["triggered_by"],
            # Pairs with the same property on the failure events, so a failure rate splits by the
            # config that produced it and a prompt edit's effect on quality becomes measurable.
            "scanner_version": obs["scanner_snapshot__scanner_version"],
            "team_id": obs["team_id"],
            "organization_id": str(obs["team__organization_id"]),
            "has_subject_email": bool(obs["recording_subject_email"]),
            **verdict_properties,
        },
        # Mirrors posthog.event_usage.groups() without fetching the Team row.
        groups={
            "instance": SITE_URL,
            "organization": str(obs["team__organization_id"]),
            "project": str(obs["team__uuid"]),
        },
    )
    # Last, and off the receipt rather than the receipt being new, so everything a scan needs happens before it.
    _report_credits(receipt)
    return True


def _report_credits(receipt: ReplayObservationUsage) -> None:
    if receipt.team_id is None or receipt.credits is None:
        return
    # Every field of the record, the timestamp too, comes from the receipt, so a resend collapses onto the first send.
    report_usage(
        [
            UsageRecord(
                record_id=str(receipt.observation_id),
                producer_id="replay-vision",
                team_id=receipt.team_id,
                usage_key="replay_vision_credits",
                unit="credits",
                quantity=receipt.credits,
                timestamp_ms=int(receipt.created_at.timestamp() * 1000),
            )
        ],
        site="replay_vision",
    )
