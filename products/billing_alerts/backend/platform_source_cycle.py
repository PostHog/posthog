"""Evaluation of due billing alerts on the shared alerts platform.

Each check reads the organization's running spend total for the current billing period and
compares it with the alert's threshold. The platform's default lifecycle decides what the result
means, and the platform's interval schedule decides when the next check runs. A failed check needs
no retry of its own, because the next check reads the same running total.

The platform delivers what a check announced to the alert's own destinations, worded by
`platform_wording`.

The platform row holds everything a check reads: the metric in `source_config`, the threshold in
its condition, and `enabled` and the mute on the row itself.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache, partial
from typing import Any

import structlog
from pydantic import ValidationError

from posthog.dataclasses import frozen
from posthog.models import Organization

from products.alerts_platform.backend.facade.api import due_checks, slot_of
from products.alerts_platform.backend.facade.contracts import (
    AlertDeliveryRequest,
    PlatformAlertCheckInput,
    PlatformAlertOutcome,
    SkipReason,
    SourceBatchEvaluation,
    SourceKind,
)
from products.alerts_platform.backend.facade.grouping import delivery_parts
from products.alerts_platform.backend.facade.lifecycle import (
    NOTIFICATION_EVENT_KINDS,
    PLATFORM_DEFAULT_ALERT_POLICY,
    AlertSnapshot,
    AlertState,
    CheckInput,
    NotificationAction,
    Outcome,
    decide_firing_episode,
    evaluate_alert_check,
)
from products.alerts_platform.backend.facade.payload import MAX_BATCH_PAYLOAD_BYTES, payload_bytes
from products.alerts_platform.backend.facade.platform_metrics import (
    increment_checks,
    increment_checks_deferred,
    increment_checks_skipped,
    increment_state_transition,
    record_scheduler_lag,
    safe_record,
)
from products.billing_alerts.backend.facade.contracts import BillingAlertCheck
from products.billing_alerts.backend.logic.evaluator import (
    BillingAlertEvaluationError,
    current_period_amount,
    fetch_billing_status,
)
from products.billing_alerts.backend.platform_source_config import BillingPlatformAlertConfig
from products.billing_alerts.backend.platform_wording import EVENT_IDS_BY_KIND, alert_url

logger = structlog.get_logger(__name__)

SOURCE = SourceKind.BILLING.value

FETCH_FAILED = "Billing alert data fetch failed."


@frozen
class _BillingStatus:
    """One organization's billing status, fetched once per batch, or None when the call failed."""

    response: dict[str, Any] | None
    duration_ms: int | None = None


def _fetch(team_id: int) -> _BillingStatus:
    # Outside the try, so a broken lookup fails the batch instead of reading as a billing outage.
    organization = Organization.objects.get(team__id=team_id)
    try:
        response, duration_ms = fetch_billing_status(organization)
        return _BillingStatus(response=response, duration_ms=duration_ms)
    except Exception as error:
        logger.warning("Platform billing data fetch failed", team_id=team_id, error=str(error))
        return _BillingStatus(response=None)


def check_alert_now(team_id: int, source_config: dict[str, Any]) -> BillingAlertCheck:
    """Reads the organization's billing status and compares it with the alert's threshold, as a
    scheduled check does. Records nothing and sends nothing.

    Raises `BillingAlertEvaluationError` when billing has no usable amount, and
    `pydantic.ValidationError` for a stored config the alert can no longer run.
    """
    config = BillingPlatformAlertConfig.model_validate(source_config)
    billing = _fetch(team_id)
    if billing.response is None:
        raise BillingAlertEvaluationError(FETCH_FAILED)
    amount = current_period_amount(config.metric, billing.response)
    return BillingAlertCheck(current_value=amount, threshold_breached=_breaches(config, amount))


def _breaches(config: BillingPlatformAlertConfig, amount: Decimal | None) -> bool:
    return amount is not None and amount >= config.condition.threshold_value


def evaluate_billing_batch(team_id: int, slot: str, cutoff: datetime) -> SourceBatchEvaluation:
    """Decides every due billing check in one batch key. Writes nothing."""
    checks = due_checks(team_id, SOURCE, slot, cutoff)
    if not checks:
        return SourceBatchEvaluation(outcomes=(), deliveries=())
    billing_status = cache(partial(_fetch, team_id))

    # Read before any billing call, so the fetches do not count as scheduler lag.
    started_at = datetime.now(UTC)
    for check in checks:
        if check.next_check_at is not None:
            lag_ms = int((started_at - check.next_check_at).total_seconds() * 1000)
            if lag_ms > 0:
                safe_record(record_scheduler_lag, SOURCE, lag_ms)

    decided = []
    for check in checks:
        outcome = _decide(check, cutoff, billing_status)
        decided.append((outcome, _request(check, outcome)))
    return _within_payload_bound(decided, team_id)


def _request(check: PlatformAlertCheckInput, recorded: PlatformAlertOutcome) -> AlertDeliveryRequest | None:
    """The delivery for an outcome that announced a kind a billing destination can hear, else None.

    No incident actions: billing destinations are chat and webhook only.
    """
    announced = recorded.failure or recorded.groups[0]
    if announced.kind.value not in EVENT_IDS_BY_KIND:
        return None
    return AlertDeliveryRequest(
        source=SourceKind.BILLING,
        team_id=check.team_id,
        configuration_id=str(check.id),
        evaluation_key=recorded.evaluation_key,
        destination_alert_id=str(check.destination_alert_id),
        event_ids_by_kind=EVENT_IDS_BY_KIND,
        source_alert_url=alert_url(),
        owned_by_platform=check.owned_by_platform,
        parts=delivery_parts(recorded),
    )


def _within_payload_bound(
    decided: list[tuple[PlatformAlertOutcome, AlertDeliveryRequest | None]], team_id: int
) -> SourceBatchEvaluation:
    """The outcomes and deliveries that fit the platform's batch payload bound. A check left out keeps
    its due time, so a later tick evaluates it again. Billing fetches once per organization, so
    evaluating the whole batch before trimming costs no extra billing call."""
    kept: list[PlatformAlertOutcome] = []
    deliveries: list[AlertDeliveryRequest] = []
    spent = 0
    for outcome, delivery in decided:
        size = payload_bytes(outcome) + (payload_bytes(delivery) if delivery is not None else 0)
        if size > MAX_BATCH_PAYLOAD_BYTES:
            # It never fits, so it would stay due forever without anyone seeing why.
            logger.error(
                "Billing alert outcome exceeds the whole batch payload budget",
                team_id=team_id,
                configuration_id=str(outcome.configuration_id),
                size_bytes=size,
                budget_bytes=MAX_BATCH_PAYLOAD_BYTES,
            )
        if spent + size > MAX_BATCH_PAYLOAD_BYTES:
            # Skip rather than stop, so one oversized outcome cannot hold back every check after it.
            continue
        spent += size
        kept.append(outcome)
        if delivery is not None:
            deliveries.append(delivery)
    deferred = len(decided) - len(kept)
    if deferred:
        logger.warning(
            "Deferred billing alert checks over the batch payload byte budget",
            team_id=team_id,
            recorded=len(kept),
            deferred=deferred,
            budget_bytes=MAX_BATCH_PAYLOAD_BYTES,
        )
        safe_record(increment_checks_deferred, SOURCE, deferred)
    return SourceBatchEvaluation(outcomes=tuple(kept), deliveries=tuple(deliveries), omitted=deferred)


def _decide(
    check: PlatformAlertCheckInput, now: datetime, billing_status: Callable[[], _BillingStatus]
) -> PlatformAlertOutcome:
    snapshot = _snapshot(check)
    try:
        config = BillingPlatformAlertConfig.model_validate(check.source_config)
    except ValidationError as error:
        logger.warning(
            "Billing alert source config is invalid",
            configuration_id=str(check.id),
            fields=[".".join(map(str, e["loc"])) for e in error.errors()],
        )
        unreadable = CheckInput(threshold_breached=False, error_message="Billing alert settings are invalid.")
        return _verdict(check, snapshot, unreadable, now=now, skip=SkipReason.BROKEN_CONFIG)

    billing = billing_status()
    if billing.response is None:
        failed = CheckInput(threshold_breached=False, error_message=FETCH_FAILED, is_transient_error=True)
        return _verdict(check, snapshot, failed, now=now, skip=SkipReason.QUERY_FAILED)

    try:
        amount = current_period_amount(config.metric, billing.response)
    except BillingAlertEvaluationError as error:
        # Billing's response, not the alert, is at fault, so it must not count toward breaking the alert:
        # a broken alert stays out of discovery after billing recovers.
        failed = CheckInput(threshold_breached=False, error_message=str(error), is_transient_error=True)
        return _verdict(check, snapshot, failed, now=now, skip=SkipReason.QUERY_FAILED)

    if amount is None:
        inconclusive = CheckInput(threshold_breached=False, is_inconclusive=True)
        return _verdict(check, snapshot, inconclusive, now=now, query_duration_ms=billing.duration_ms)
    return _verdict(
        check,
        snapshot,
        CheckInput(threshold_breached=_breaches(config, amount)),
        now=now,
        value=float(amount),
        query_duration_ms=billing.duration_ms,
    )


def _snapshot(check: PlatformAlertCheckInput) -> AlertSnapshot:
    # A billing alert does not group, so its state is the one instance on the empty key.
    instance = check.instance()
    return AlertSnapshot(
        state=AlertState(instance.state),
        cooldown=timedelta(minutes=check.cooldown_minutes),
        last_notified_at=instance.last_notified_at,
        snooze_until=instance.snooze_until,
        consecutive_failures=check.consecutive_failures,
        firing_started_at=instance.firing_started_at,
    )


def _verdict(
    check: PlatformAlertCheckInput,
    snapshot: AlertSnapshot,
    check_input: CheckInput,
    *,
    now: datetime,
    value: float | None = None,
    query_duration_ms: int | None = None,
    skip: SkipReason | None = None,
) -> PlatformAlertOutcome:
    outcome = evaluate_alert_check(snapshot, check_input, now, policy=PLATFORM_DEFAULT_ALERT_POLICY)
    return _recorded(
        check,
        snapshot,
        outcome,
        now=now,
        notification=outcome.notification,
        muted_notification=outcome.muted_notification,
        notified=outcome.update_last_notified_at,
        value=value,
        error_message=outcome.error_message,
        query_duration_ms=query_duration_ms,
        skip=skip,
        disable=outcome.disable,
    )


def _recorded(
    check: PlatformAlertCheckInput,
    snapshot: AlertSnapshot,
    outcome: Outcome,
    *,
    now: datetime,
    notification: NotificationAction = NotificationAction.NONE,
    muted_notification: NotificationAction = NotificationAction.NONE,
    notified: bool = False,
    value: float | None = None,
    error_message: str | None = None,
    query_duration_ms: int | None = None,
    skip: SkipReason | None = None,
    disable: bool = False,
) -> PlatformAlertOutcome:
    """The one place an outcome is built. Every path goes through the firing decision, because
    an outcome without an episode clears the start of a firing the alert is still in."""
    safe_record(increment_checks, SOURCE, notification.value)
    if skip is not None:
        safe_record(increment_checks_skipped, SOURCE, skip.value)
    if snapshot.state != outcome.new_state:
        safe_record(increment_state_transition, SOURCE, snapshot.state.value, outcome.new_state.value)
    failed = skip in (SkipReason.QUERY_FAILED, SkipReason.BROKEN_CONFIG)
    return PlatformAlertOutcome.ungrouped(
        configuration_id=check.id,
        evaluation_key=f"slot:{slot_of(check.next_check_at, now)}",
        consecutive_failures=outcome.consecutive_failures,
        kind=NOTIFICATION_EVENT_KINDS[notification],
        new_state=outcome.new_state.value,
        notified=notified,
        failed=failed,
        firing_episode=decide_firing_episode(snapshot, outcome, now, policy=PLATFORM_DEFAULT_ALERT_POLICY),
        value=value,
        muted_notification="" if muted_notification == NotificationAction.NONE else muted_notification.value,
        error_message=error_message,
        query_duration_ms=query_duration_ms,
        disable=disable,
        skipped=skip is not None and not failed,
        # A batch key is one team, and so one organization, so one group keeps a team's alerts in
        # one slot and one billing call. A broken alert is never discovered again.
        schedule_group=None if outcome.new_state == AlertState.BROKEN else SOURCE,
    )
