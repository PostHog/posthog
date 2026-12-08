"""Evaluation of due materialization failure alerts on the shared alerts platform.

A check reads each materialized view's latest conclusive ClickHouse job and its node's suspension
from Postgres. A view that fails is a breaching group, and an open group that stops failing
resolves. The lifecycle decision comes from the shared machine under `PLATFORM_WAREHOUSE_ALERT_POLICY`.

This reads and decides. It writes nothing, so a retried attempt reads the same due checks and makes
the same decisions. Each batch is one team's due checks, so every read is one query for the batch.
"""

import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from django.db.models import OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Left

import structlog

from posthog.dataclasses import frozen
from posthog.models import Team, User

from products.alerts_platform.backend.facade.api import due_checks, has_incident_destination, slot_of
from products.alerts_platform.backend.facade.contracts import (
    AlertDeliveryRequest,
    InstanceCheckState,
    PlatformAlertCheckInput,
    PlatformAlertOutcome,
    SourceBatchEvaluation,
    SourceKind,
)
from products.alerts_platform.backend.facade.grouping import (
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
from products.authorization.backend.facade.contracts import Subject
from products.data_modeling.backend.alerts.destinations import EVENT_IDS_BY_INCIDENT_ACTION, EVENT_IDS_BY_KIND
from products.data_modeling.backend.alerts.source_config import matches_scope
from products.data_modeling.backend.alerts.wording import (
    REASON_LABEL,
    SAVED_QUERY_ID_LABEL,
    VIEW_LABEL,
    FailureReason,
    alert_url,
)
from products.data_modeling.backend.logic.node_suspension import is_node_suspended
from products.data_modeling.backend.logic.saved_query_reads import allowed_saved_query_ids_for
from products.data_modeling.backend.logic.tier_run_report import MATERIALIZING_TYPES
from products.data_modeling.backend.models import (
    DataModelingJob,
    DataModelingJobEngine,
    DataModelingJobStatus,
    DataWarehouseSavedQuery,
    Node,
)
from products.data_modeling.backend.temporal.activities.utils import (
    QUALITY_BLOCKED_ERROR_PREFIX,
    is_quality_blocked_error,
)

logger = structlog.get_logger(__name__)

SOURCE: Final = SourceKind.DATA_MODELING
ENGINE: Final = DataModelingJobEngine.CLICKHOUSE
POLICY: Final = PLATFORM_WAREHOUSE_ALERT_POLICY
MAX_FAILING_ROWS: Final = 1000
CREATOR_GONE_MESSAGE: Final = (
    "The alert's creator no longer has access to this project. Edit the alert to take it over."
)
_INCONCLUSIVE_STATUSES: Final = (
    DataModelingJobStatus.RUNNING,
    DataModelingJobStatus.CANCELLED,
    DataModelingJobStatus.SKIPPED,
)

Decision = tuple[PlatformAlertOutcome, AlertDeliveryRequest | None]


@frozen
class _View:
    saved_query_id: str
    name: str
    deleted: bool
    materializing: bool
    tags: frozenset[str]


@frozen
class _Reading:
    failing: Mapping[str, FailureReason]
    truncated: bool
    views: Mapping[str, _View]
    viewable_by_creator: Mapping[int, frozenset[str]]


def evaluate_data_modeling_alert_batch(team_id: int, slot: str, cutoff: datetime) -> SourceBatchEvaluation:
    """Evaluates one batch key of materialization failure alerts against the tick's cutoff."""
    started_at = time.monotonic()
    checks = due_checks(team_id, SOURCE.value, slot, cutoff)
    team = Team.objects.filter(id=team_id).first()
    if not checks or team is None:
        return SourceBatchEvaluation(outcomes=(), deliveries=())

    active_creators = _active_creators(team, checks)
    reading = _read(team, checks, active_creators)
    decided = [_decide_check(check, reading, now=cutoff, tz_name=team.timezone) for check in checks]
    evaluation = _collect(decided, team_id=team_id, slot=slot)
    safe_record(record_batch_duration, SOURCE.value, int((time.monotonic() - started_at) * 1000))
    return evaluation


def _decide_check(check: PlatformAlertCheckInput, reading: _Reading, *, now: datetime, tz_name: str) -> Decision:
    muted = _in_quiet_hours(check, now, tz_name)
    viewable = reading.viewable_by_creator.get(check.created_by_id) if check.created_by_id is not None else None
    if viewable is None:
        return _failed(check, now=now, muted=muted)
    return _decide(check, reading, viewable, now=now, muted=muted)


def _in_quiet_hours(check: PlatformAlertCheckInput, now: datetime, tz_name: str) -> bool:
    try:
        return is_utc_datetime_blocked(now, tz_name, parse_blocked_windows_tuples(check.schedule_restriction))
    except Exception:
        logger.exception("Unparseable schedule restriction on a data modeling alert", check_id=str(check.id))
        return False


def _active_creators(team: Team, checks: Sequence[PlatformAlertCheckInput]) -> frozenset[int]:
    creator_ids = {check.created_by_id for check in checks if check.created_by_id is not None}
    return frozenset(
        User.objects.filter(
            id__in=creator_ids,
            is_active=True,
            organization_membership__organization_id=team.organization_id,
        ).values_list("id", flat=True)
    )


def _read(team: Team, checks: Sequence[PlatformAlertCheckInput], creators: Collection[int]) -> _Reading:
    failing, truncated = _failing_views(team.id)
    open_keys = {key for check in checks for key in check.open_keys()}
    views = _views(team.id, set(failing) | open_keys)
    with authorization.authorization_session():
        viewable_by_creator = {creator_id: _viewable(team.id, creator_id, views.keys()) for creator_id in creators}
    return _Reading(failing=failing, truncated=truncated, views=views, viewable_by_creator=viewable_by_creator)


def _materializing_saved_query_ids(team_id: int) -> QuerySet:
    return Node.objects.filter(team_id=team_id, type__in=MATERIALIZING_TYPES, saved_query__isnull=False).values(
        "saved_query_id"
    )


def _failing_views(team_id: int) -> tuple[dict[str, FailureReason], bool]:
    latest_job = (
        DataModelingJob.objects.filter(saved_query_id=OuterRef("pk"), engine=ENGINE, last_run_at__isnull=False)
        .exclude(status__in=_INCONCLUSIVE_STATUSES)
        .order_by("-last_run_at")
    )
    suspended = _suspended_saved_query_ids(team_id)
    rows = list(
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, id__in=_materializing_saved_query_ids(team_id))
        .exclude(deleted=True)
        .annotate(
            latest_status=Subquery(latest_job.values("status")[:1]),
            latest_error_head=Subquery(
                latest_job.annotate(head=Left("error", len(QUALITY_BLOCKED_ERROR_PREFIX))).values("head")[:1]
            ),
        )
        .filter(Q(latest_status=DataModelingJobStatus.FAILED) | Q(id__in=_uuids(suspended)))
        .order_by("id")
        .values_list("id", "latest_error_head")[: MAX_FAILING_ROWS + 1]
    )
    failing = {
        str(saved_query_id): _reason(str(saved_query_id) in suspended, error_head)
        for saved_query_id, error_head in rows[:MAX_FAILING_ROWS]
    }
    return failing, len(rows) > MAX_FAILING_ROWS


def _reason(suspended: bool, error_head: str | None) -> FailureReason:
    if suspended:
        return FailureReason.SUSPENDED
    if is_quality_blocked_error(error_head):
        return FailureReason.QUALITY_BLOCKED
    return FailureReason.FAILED


def _suspended_saved_query_ids(team_id: int) -> set[str]:
    nodes = (
        Node.objects.filter(team_id=team_id, type__in=MATERIALIZING_TYPES, saved_query__isnull=False)
        .filter(properties__system__suspended__has_key=ENGINE.value)
        .only("id", "saved_query_id", "properties")
    )
    return {str(node.saved_query_id) for node in nodes if is_node_suspended(node, ENGINE.value)}


def _views(team_id: int, keys: set[str]) -> dict[str, _View]:
    """Every failing or open view, deleted ones included, so a resolve still names what it was."""
    ids = _uuids(keys)
    if not ids:
        return {}
    materializing = {
        str(saved_query_id)
        for saved_query_id in _materializing_saved_query_ids(team_id)
        .filter(saved_query_id__in=ids)
        .values_list("saved_query_id", flat=True)
    }
    tags: dict[str, set[str]] = defaultdict(set)
    names: dict[str, tuple[str, bool]] = {}
    for saved_query_id, name, deleted, tag in DataWarehouseSavedQuery.objects.filter(
        team_id=team_id, id__in=ids
    ).values_list("id", "name", "deleted", "tagged_items__tag__name"):
        names[str(saved_query_id)] = (name, bool(deleted))
        if tag:
            tags[str(saved_query_id)].add(tag)
    return {
        key: _View(
            saved_query_id=key,
            name=name,
            deleted=deleted,
            materializing=key in materializing,
            tags=frozenset(tags[key]),
        )
        for key, (name, deleted) in names.items()
    }


def _viewable(team_id: int, user_id: int, keys: Collection[str]) -> frozenset[str]:
    allowed = allowed_saved_query_ids_for(team_id, Subject(user_id=user_id), ids=[UUID(key) for key in keys])
    return frozenset(str(saved_query_id) for saved_query_id in allowed)


def _watches(check: PlatformAlertCheckInput, view: _View | None) -> bool:
    return (
        view is not None
        and view.materializing
        and not view.deleted
        and matches_scope(check.source_config, view.saved_query_id, view.tags)
    )


def _labels(key: str, view: _View | None, reason: FailureReason | None) -> dict[str, str]:
    labels = {SAVED_QUERY_ID_LABEL: key}
    if view is not None:
        labels[VIEW_LABEL] = view.name
    if reason is not None:
        labels[REASON_LABEL] = reason.value
    return labels


def _decide(
    check: PlatformAlertCheckInput, reading: _Reading, viewable: frozenset[str], *, now: datetime, muted: bool
) -> Decision:
    observations = [
        GroupObservation(grouping_key=key, current_breached=True, labels=_labels(key, reading.views.get(key), reason))
        for key, reason in reading.failing.items()
        if key in viewable and _watches(check, reading.views.get(key))
    ]

    def absent(key: str) -> GroupObservation | None:
        view = reading.views.get(key)
        hidden = view is not None and not view.deleted and key not in viewable
        if reading.truncated or hidden:
            return None
        reason = None if _watches(check, view) else FailureReason.NO_LONGER_WATCHED
        return GroupObservation(grouping_key=key, current_breached=False, labels=_labels(key, view, reason))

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
    moves = {
        verdict.group.grouping_key: (verdict.snapshot.state, verdict.outcome.new_state) for verdict in decision.verdicts
    }
    sends_messages = any(verdict.outcome.notification != NotificationAction.NONE for verdict in decision.verdicts)
    return recorded, _request(check, recorded, moves, sends_messages=sends_messages)


def _failed(check: PlatformAlertCheckInput, *, now: datetime, muted: bool) -> Decision:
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
        {"": (snapshot.state, outcome.new_state)},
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


def _request(
    check: PlatformAlertCheckInput,
    recorded: PlatformAlertOutcome,
    moves: dict[str, tuple[AlertState, AlertState]],
    *,
    sends_messages: bool,
) -> AlertDeliveryRequest | None:
    actions = {
        key: action
        for key, (before, after) in moves.items()
        if (action := decide_incident_action(before, after, policy=POLICY)) is not None
    }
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
        source_alert_url=alert_url(check.team_id, check.id),
        owned_by_platform=check.owned_by_platform,
        overflowed=recorded.overflowed,
        overflow_is_lower_bound=recorded.overflow_is_lower_bound,
        parts=delivery_parts(recorded, actions),
    )


def _collect(decided: Sequence[Decision], *, team_id: int, slot: str) -> SourceBatchEvaluation:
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
        logger.warning("Deferred data modeling alert checks over the batch payload budget", team_id=team_id, slot=slot)
        safe_record(increment_checks_deferred, SOURCE.value, deferred)
    return SourceBatchEvaluation(outcomes=tuple(outcomes), deliveries=tuple(deliveries), omitted=deferred)


def _uuids(keys: set[str]) -> list[str]:
    return [key for key in keys if _is_uuid(key)]


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True
