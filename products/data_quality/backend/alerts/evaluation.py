"""Evaluation of due data quality alerts on the shared alerts platform."""

import time
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from django.db.models import QuerySet

import structlog

from posthog.dataclasses import frozen
from posthog.models import Team, User

from products.alerts_platform.backend.facade.api import due_checks, has_incident_destination, slot_of
from products.alerts_platform.backend.facade.contracts import (
    AlertDeliveryRequest,
    IncidentAction,
    InstanceCheckState,
    PlatformAlertCheckInput,
    PlatformAlertOutcome,
    SourceBatchEvaluation,
    SourceKind,
)
from products.alerts_platform.backend.facade.grouping import (
    GroupDecision,
    GroupObservation,
    decide_groups,
    delivery_parts,
    muted_value,
)
from products.alerts_platform.backend.facade.lifecycle import (
    NOTIFICATION_EVENT_KINDS,
    PLATFORM_WAREHOUSE_ALERT_POLICY,
    AlertSnapshot,
    AlertState,
    CheckInput,
    NotificationAction,
    decide_firing_episode,
    decide_incident_action,
    evaluate_alert_check,
)
from products.alerts_platform.backend.facade.payload import MAX_BATCH_PAYLOAD_BYTES, payload_bytes
from products.alerts_platform.backend.facade.platform_metrics import (
    increment_checks,
    increment_checks_deferred,
    increment_state_transition,
    record_batch_duration,
    safe_record,
)
from products.alerts_platform.backend.facade.scheduling import is_utc_datetime_blocked, parse_blocked_windows_tuples
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action

from ..facade.enums import CheckRunStatus, SubjectStatus
from ..logic.checks import live_subject_checks
from ..models import DataQualityCheck
from .source_config import EVENT_IDS_BY_INCIDENT_ACTION, EVENT_IDS_BY_KIND, visible_checks_for_creator, watches
from .wording import CHECK_ID_LABEL, CHECK_LABEL, NOT_WATCHED_STATUS, SEVERITY_LABEL, STATUS_LABEL, alert_url

logger = structlog.get_logger(__name__)

SOURCE: Final = SourceKind.DATA_QUALITY
POLICY: Final = PLATFORM_WAREHOUSE_ALERT_POLICY
FIRING_STATUSES: Final = frozenset({CheckRunStatus.FAILED.value, CheckRunStatus.ERRORED.value})
MAX_FAILING_ROWS: Final = 1000
CREATOR_GONE_MESSAGE: Final = (
    "The alert's creator no longer has access to this project. Edit the alert to take it over."
)
_READ_FIELDS: Final = (
    "id",
    "team_id",
    "name",
    "check_type",
    "subject_type",
    "subject_name",
    "column_name",
    "table_id",
    "saved_query_id",
    "metric_id",
    "posthog_table",
    "config",
    "severity",
    "enabled",
    "deleted",
    "subject_status",
    "tags",
    "last_status",
)

Decision = tuple[PlatformAlertOutcome, AlertDeliveryRequest | None]


@frozen
class _Reading:
    """The failing checks, the checks behind open groups, and which of them can still fire."""

    checks: Mapping[str, DataQualityCheck]
    live_ids: frozenset[str]
    truncated: bool


def evaluate_data_quality_alert_batch(team_id: int, slot: str, cutoff: datetime) -> SourceBatchEvaluation:
    """Evaluates one batch key of data quality alerts against the tick's cutoff."""
    started_at = time.monotonic()
    checks = due_checks(team_id, SOURCE.value, slot, cutoff)
    if not checks:
        return SourceBatchEvaluation(outcomes=(), deliveries=())
    team = Team.objects.filter(id=team_id).first()
    if team is None:
        return SourceBatchEvaluation(outcomes=(), deliveries=())

    reading = _read(team_id, checks)
    visible_by_creator = _visible_by_creator(team, {check.created_by_id for check in checks}, reading)
    decided = []
    for check in checks:
        muted = _in_quiet_hours(check, cutoff, team.timezone)
        visible = visible_by_creator.get(check.created_by_id) if check.created_by_id is not None else None
        decided.append(
            _creator_gone(check, now=cutoff, muted=muted)
            if visible is None
            else _decide(check, reading, visible, now=cutoff, muted=muted)
        )
    evaluation = _collect(decided, team_id=team_id, slot=slot)
    safe_record(record_batch_duration, SOURCE.value, int((time.monotonic() - started_at) * 1000))
    return evaluation


def _in_quiet_hours(check: PlatformAlertCheckInput, now: datetime, tz_name: str) -> bool:
    try:
        return is_utc_datetime_blocked(now, tz_name, parse_blocked_windows_tuples(check.schedule_restriction))
    except Exception:
        logger.exception("Unparseable schedule restriction on a data quality alert", check_id=str(check.id))
        return False


def _live(checks: QuerySet[DataQualityCheck]) -> QuerySet[DataQualityCheck]:
    return live_subject_checks(checks.filter(deleted=False, enabled=True, subject_status=SubjectStatus.ACTIVE))


def _read(team_id: int, checks: Sequence[PlatformAlertCheckInput]) -> _Reading:
    team_checks = DataQualityCheck.objects.for_team(team_id).only(*_READ_FIELDS)
    failing = list(_live(team_checks).filter(last_status__in=FIRING_STATUSES).order_by("id")[: MAX_FAILING_ROWS + 1])
    truncated = len(failing) > MAX_FAILING_ROWS
    read = {str(row.id): row for row in failing[:MAX_FAILING_ROWS]}
    open_ids = _uuids({key for check in checks for key in check.open_keys()} - set(read))
    read.update({str(row.id): row for row in team_checks.filter(id__in=open_ids)})
    live_open = _live(team_checks).filter(id__in=open_ids).values_list("id", flat=True)
    live_ids = {str(row.id) for row in failing[:MAX_FAILING_ROWS]} | {str(check_id) for check_id in live_open}
    return _Reading(checks=read, live_ids=frozenset(live_ids), truncated=truncated)


def _visible_by_creator(
    team: Team, creator_ids: Collection[int | None], reading: _Reading
) -> dict[int, frozenset[str]]:
    """The check ids each creator may see. A creator who is gone, or has lost the project, is left out."""
    creators = User.objects.filter(id__in=[creator for creator in creator_ids if creator is not None], is_active=True)
    rows = list(reading.checks.values())
    return {
        creator.id: frozenset(str(row.id) for row in visible_checks_for_creator(team, creator, rows))
        for creator in creators
        if authorization.check(
            resource=Resource.project(team.pk), action=Action.VIEW, subject=Subject(user_id=creator.id)
        )
    }


def _decide(
    check: PlatformAlertCheckInput, reading: _Reading, visible: frozenset[str], *, now: datetime, muted: bool
) -> Decision:
    config = check.source_config

    def watched(key: str) -> bool:
        row = reading.checks[key]
        return key in reading.live_ids and watches(config, check_id=key, tags=row.tags or [], severity=row.severity)

    observations = [
        GroupObservation(grouping_key=key, current_breached=True, labels=_labels(row, row.last_status))
        for key, row in reading.checks.items()
        if key in visible and row.last_status in FIRING_STATUSES and watched(key)
    ]

    def absent(key: str) -> GroupObservation | None:
        row = reading.checks.get(key)
        if row is None:
            return _resolved(key, {CHECK_ID_LABEL: key, STATUS_LABEL: NOT_WATCHED_STATUS})
        if key not in visible:
            return None
        if not watched(key):
            return _resolved(key, _labels(row, NOT_WATCHED_STATUS))
        if row.last_status != CheckRunStatus.PASSED:
            return None
        return _resolved(key, _labels(row, row.last_status))

    decision = decide_groups(
        check,
        observations,
        snapshot_of=lambda instance, _prior: _snapshot(check, instance),
        policy=POLICY,
        now=now,
        muted=muted,
        absent=absent,
    )
    for verdict in decision.verdicts:
        safe_record(increment_checks, SOURCE.value, verdict.outcome.notification.value)
        if verdict.snapshot.state != verdict.outcome.new_state:
            safe_record(
                increment_state_transition, SOURCE.value, verdict.snapshot.state.value, verdict.outcome.new_state.value
            )
    recorded = decision.as_outcome(
        configuration_id=check.id,
        evaluation_key=_evaluation_key(check, now),
        grouping=check.grouping,
        query_duration_ms=None,
        results_cut=reading.truncated,
    )
    return recorded, _request(check, recorded, _incident_actions(decision), sends_messages=_sends_messages(decision))


def _resolved(key: str, labels: dict[str, str]) -> GroupObservation:
    return GroupObservation(grouping_key=key, current_breached=False, labels=labels)


def _labels(row: DataQualityCheck, status: str) -> dict[str, str]:
    return {
        CHECK_ID_LABEL: str(row.id),
        CHECK_LABEL: _display_name(row),
        STATUS_LABEL: status,
        SEVERITY_LABEL: row.severity,
    }


def _display_name(row: DataQualityCheck) -> str:
    if row.name:
        return row.name
    subject = f"{row.subject_name}.{row.column_name}" if row.column_name else row.subject_name
    return f"{row.check_type} check on {subject}"


def _creator_gone(check: PlatformAlertCheckInput, *, now: datetime, muted: bool) -> Decision:
    snapshot = _snapshot(check, check.instance())
    outcome = evaluate_alert_check(
        snapshot,
        CheckInput(threshold_breached=False, error_message=CREATOR_GONE_MESSAGE, is_transient_error=False, muted=muted),
        now,
        policy=POLICY,
    )
    safe_record(increment_checks, SOURCE.value, outcome.notification.value)
    recorded = PlatformAlertOutcome.ungrouped(
        configuration_id=check.id,
        evaluation_key=_evaluation_key(check, now),
        consecutive_failures=outcome.consecutive_failures,
        kind=NOTIFICATION_EVENT_KINDS[outcome.notification],
        new_state=outcome.new_state.value,
        notified=outcome.update_last_notified_at,
        failed=True,
        firing_episode=decide_firing_episode(snapshot, outcome, now, policy=POLICY),
        muted_notification=muted_value(outcome),
        error_message=outcome.error_message,
        disable=outcome.disable,
    )
    return recorded, _request(
        check,
        recorded,
        _taken({"": decide_incident_action(snapshot.state, outcome.new_state, policy=POLICY)}),
        sends_messages=outcome.notification != NotificationAction.NONE,
    )


def _evaluation_key(check: PlatformAlertCheckInput, now: datetime) -> str:
    return f"slot:{slot_of(check.next_check_at, now)}"


def _snapshot(check: PlatformAlertCheckInput, instance: InstanceCheckState) -> AlertSnapshot:
    return AlertSnapshot(
        state=AlertState(instance.state),
        cooldown=timedelta(minutes=check.cooldown_minutes),
        last_notified_at=instance.last_notified_at,
        snooze_until=instance.snooze_until,
        consecutive_failures=check.consecutive_failures,
        firing_started_at=instance.firing_started_at,
    )


def _incident_actions(decision: GroupDecision) -> dict[str, IncidentAction]:
    return _taken(
        {
            verdict.group.grouping_key: decide_incident_action(
                verdict.snapshot.state, verdict.outcome.new_state, policy=POLICY
            )
            for verdict in decision.verdicts
        }
    )


def _taken(actions: Mapping[str, IncidentAction | None]) -> dict[str, IncidentAction]:
    return {key: action for key, action in actions.items() if action is not None}


def _sends_messages(decision: GroupDecision) -> bool:
    return any(verdict.outcome.notification != NotificationAction.NONE for verdict in decision.verdicts)


def _request(
    check: PlatformAlertCheckInput,
    recorded: PlatformAlertOutcome,
    actions: dict[str, IncidentAction],
    *,
    sends_messages: bool,
) -> AlertDeliveryRequest | None:
    """The delivery for a recorded outcome, or None when it neither announces nor moves a firing."""
    if actions and not has_incident_destination(team_id=check.team_id, configuration_id=check.id):
        actions = {}
    if not sends_messages and not actions:
        return None
    return AlertDeliveryRequest(
        source=SOURCE,
        team_id=check.team_id,
        configuration_id=str(check.id),
        evaluation_key=recorded.evaluation_key,
        destination_alert_id=str(check.destination_alert_id),
        event_ids_by_kind=EVENT_IDS_BY_KIND,
        event_ids_by_incident_action=EVENT_IDS_BY_INCIDENT_ACTION,
        incident_actions=actions,
        sends_messages=sends_messages,
        source_alert_url=alert_url(check.team_id, check.destination_alert_id),
        owned_by_platform=check.owned_by_platform,
        overflowed=recorded.overflowed,
        overflow_is_lower_bound=recorded.overflow_is_lower_bound,
        parts=delivery_parts(recorded, actions),
    )


def _collect(decided: Sequence[Decision], *, team_id: int, slot: str) -> SourceBatchEvaluation:
    """The batch, held to one payload. A check that does not fit keeps its due time for a later tick."""
    outcomes: list[PlatformAlertOutcome] = []
    deliveries: list[AlertDeliveryRequest] = []
    deferred = 0
    spent = 0
    for outcome, delivery in decided:
        size = payload_bytes(outcome) + (payload_bytes(delivery) if delivery is not None else 0)
        if spent + size > MAX_BATCH_PAYLOAD_BYTES:
            deferred += 1
            continue
        spent += size
        outcomes.append(outcome)
        if delivery is not None:
            deliveries.append(delivery)
    if deferred:
        logger.warning("Deferred data quality alert checks over the batch payload budget", team_id=team_id, slot=slot)
        safe_record(increment_checks_deferred, SOURCE.value, deferred)
    return SourceBatchEvaluation(outcomes=tuple(outcomes), deliveries=tuple(deliveries), omitted=deferred)


def _uuids(keys: Collection[str]) -> list[str]:
    return [key for key in keys if _is_uuid(key)]


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True
