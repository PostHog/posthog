"""Send a scout run's queued messages when the run ends.

Called from every terminal path of a run: success, failure and cancellation in `runner.py`, and a
run reaped by `_self_heal_stale_runs` after a worker or sandbox loss. Queued messages are sent in all
four because the report each one points at already exists. The send runs after the run's report
deliveries were enqueued, so a message can link to a report Slack already shows.

Each queued row is claimed with a compare-and-set on its status, so two terminal paths that reach the
same run (a cancelled activity and a later reap) cannot send one message twice. Before sending, the
feature flag and the route are read again from the live config: a route removed during the run is
not sent to.

Every message passes those checks on its own. Only then, unless the scout turned `combine_messages`
off, are the run's deliveries to one Slack recipient grouped into one post, across routes, so a run
that finds three things for one channel interrupts it once.
"""

from __future__ import annotations

import math
import uuid
import logging
from collections import defaultdict
from datetime import timedelta
from functools import partial
from typing import Any

from django.db import transaction
from django.utils import timezone

from posthog.api.capture import capture_batch_internal
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models import Team

from products.signals.backend.models import (
    SignalScoutConfig,
    SignalScoutMessage,
    SignalScoutMessageDelivery,
    SignalScoutRun,
)
from products.signals.backend.scout_harness.message_routes import (
    DEDUPE_WINDOW,
    MESSAGE_CAP_WINDOW,
    MESSAGE_RECOVERY_WINDOW,
    MESSAGE_TARGET_SLACK_DM,
    UNSENDABLE_REPORT_STATUSES,
    MessageRoute,
    find_message_route,
    lock_scout_message_lane,
    resolve_scout_message_cap,
    scout_send_message_enabled,
)
from products.signals.backend.scout_harness.team_limits import team_config_layers_for_team
from products.signals.backend.tasks import enqueue_scout_slack_delivery
from products.tasks.backend.facade import api as tasks_facade

logger = logging.getLogger(__name__)

CUSTOMER_MESSAGE_EVENT = "$scout_message"
_MESSAGE_EVENT_SOURCE = "signals_scout_message"
# Longer than the delivery task's whole retry schedule, so a delivery still retrying is never published twice.
DELIVERY_REPUBLISH_AFTER = timedelta(hours=6)
_ACTIVE_TASK_RUN_STATUSES = (
    tasks_facade.TaskRunStatus.NOT_STARTED,
    tasks_facade.TaskRunStatus.QUEUED,
    tasks_facade.TaskRunStatus.IN_PROGRESS,
)
_MAX_RECOVERED_RUNS = 5
_MAX_REPUBLISHED_DELIVERIES = 20
# Messages per combined post. More go out as several posts of even size. Each item is at most a
# title and `MAX_MESSAGE_BODY_LENGTH` of body, so five stay well inside Slack's block and text limits.
MAX_MESSAGES_PER_COMBINED_POST = 5


@frozen
class _SentMessage:
    message: SignalScoutMessage
    deliveries: list[SignalScoutMessageDelivery]


def send_queued_scout_messages(*, team_id: int, run_id: uuid.UUID | str) -> int:
    """Send this run's queued messages and return how many were accepted for sending.

    Then recover what earlier runs of the same scout left behind, so a failed send or a lost broker
    publish goes out at the scout's next run end at the latest.
    """
    run = SignalScoutRun.all_teams.select_related("team", "scout_config").filter(team_id=team_id, pk=run_id).first()
    if run is None:
        return 0
    sent = _send_run_messages(run)
    try:
        _recover_lane(run)
    except Exception as exc:
        capture_exception(exc, {"team_id": team_id, "run_id": str(run_id)})
        logger.exception("signals_scout.message_recovery_failed", extra={"team_id": team_id, "run_id": str(run_id)})
    return sent


def _send_run_messages(run: SignalScoutRun) -> int:
    message_ids = list(
        SignalScoutMessage.all_teams.filter(team_id=run.team_id, run_id=run.pk, status=SignalScoutMessage.Status.QUEUED)
        .order_by("created_at", "id")
        .values_list("id", flat=True)
    )
    if not message_ids:
        return 0
    team = run.team
    config = run.scout_config
    enabled = scout_send_message_enabled(team)
    integration_id = _integration_id(config)
    # The queue-time check can go stale: the cap can drop mid-run and overlapping runs share the lane.
    message_cap = resolve_scout_message_cap(
        config.max_messages_per_day if config else None, team_config_layers_for_team(team.parent_team_id or team.id)
    ).limit
    sent: list[_SentMessage] = []
    for message_id in message_ids:
        try:
            sent_message = _send_one(
                team=team,
                run=run,
                message_id=message_id,
                config=config,
                enabled=enabled,
                message_cap=message_cap,
                integration_id=integration_id,
            )
        except Exception as exc:
            capture_exception(exc, {"team_id": run.team_id, "run_id": str(run.pk), "message_id": str(message_id)})
            logger.exception(
                "signals_scout.message_send_failed",
                extra={"team_id": run.team_id, "run_id": str(run.pk), "message_id": str(message_id)},
            )
            continue
        if sent_message is not None:
            sent.append(sent_message)
    if sent and integration_id is not None:
        try:
            _publish(team=team, run=run, sent=sent, combine=_combines_messages(config), integration_id=integration_id)
        except Exception as exc:
            capture_exception(exc, {"team_id": run.team_id, "run_id": str(run.pk)})
            logger.exception(
                "signals_scout.message_publish_failed", extra={"team_id": run.team_id, "run_id": str(run.pk)}
            )
    return len(sent)


def _combines_messages(config: SignalScoutConfig | None) -> bool:
    return config is None or config.combine_messages is not False


def _split_evenly(deliveries: list[SignalScoutMessageDelivery]) -> list[list[SignalScoutMessageDelivery]]:
    """Split one recipient's deliveries into posts of at most `MAX_MESSAGES_PER_COMBINED_POST`, in queue
    order and of even size, so six messages go out as three and three rather than five and one."""
    size = math.ceil(len(deliveries) / math.ceil(len(deliveries) / MAX_MESSAGES_PER_COMBINED_POST))
    return [deliveries[start : start + size] for start in range(0, len(deliveries), size)]


def _publish(*, team: Team, run: SignalScoutRun, sent: list[_SentMessage], combine: bool, integration_id: int) -> None:
    """Publish one delivery task per Slack post, and one `$scout_message` event per message.

    The deliveries are already committed, so a broker failure here leaves them pending and
    `_recover_lane` publishes them again, grouped as they were stamped."""
    by_recipient: dict[str, list[SignalScoutMessageDelivery]] = defaultdict(list)
    for sent_message in sent:
        for delivery in sent_message.deliveries:
            by_recipient[delivery.target_id].append(delivery)
    posts = [
        post
        for deliveries in by_recipient.values()
        for post in (_split_evenly(deliveries) if combine else [[delivery] for delivery in deliveries])
    ]
    post_size_by_message: dict[uuid.UUID, int] = {}
    with transaction.atomic():
        for post in posts:
            if len(post) > 1:
                SignalScoutMessageDelivery.all_teams.filter(
                    team_id=team.id, pk__in=[delivery.pk for delivery in post]
                ).update(post_group=uuid.uuid4())
            for delivery in post:
                post_size_by_message[delivery.message_id] = max(
                    post_size_by_message.get(delivery.message_id, 1), len(post)
                )
            # The task loads the rest of the group from the first delivery.
            lead = post[0]
            transaction.on_commit(
                partial(
                    enqueue_scout_slack_delivery,
                    team_id=team.id,
                    output_type="message",
                    output_id=str(lead.id),
                    run_id=str(run.id),
                    delivery_id=str(lead.id),
                    integration_id=integration_id,
                    channel=lead.target_id,
                ),
                robust=True,
            )
        for sent_message in sent:
            transaction.on_commit(
                partial(
                    _capture_message_event,
                    team=team,
                    run=run,
                    message=sent_message.message,
                    target_count=len(sent_message.deliveries),
                    combined_post_size=post_size_by_message.get(sent_message.message.id, 1),
                ),
                robust=True,
            )


def _recover_lane(run: SignalScoutRun) -> None:
    """Send the queued messages of this scout's finished runs, and publish deliveries that never ran.

    A queued message stays queued when its run's terminal send failed, or when the worker died after
    the run's task finished and before the send. A delivery stays pending when the broker refused
    its task after the message was marked sent. Neither path is revisited otherwise.
    """
    now = timezone.now()
    lane = SignalScoutMessage.all_teams.filter(team_id=run.team_id, skill_name=run.skill_name)
    stranded_runs = (
        lane.filter(status=SignalScoutMessage.Status.QUEUED)
        .exclude(run_id=run.pk)
        .exclude(run__task_run__status__in=_ACTIVE_TASK_RUN_STATUSES)
        .values_list("run_id", flat=True)
        .distinct()
    )
    for stranded_run_id in list(stranded_runs[:_MAX_RECOVERED_RUNS]):
        expired = lane.filter(
            run_id=stranded_run_id,
            status=SignalScoutMessage.Status.QUEUED,
            created_at__lt=now - MESSAGE_RECOVERY_WINDOW,
        ).update(
            status=SignalScoutMessage.Status.DROPPED,
            drop_reason=SignalScoutMessage.DropReason.EXPIRED,
            updated_at=now,
        )
        if expired:
            logger.info(
                "signals_scout.message_dropped",
                extra={"team_id": run.team_id, "run_id": str(stranded_run_id), "reason": "expired", "count": expired},
            )
        stranded_run = (
            SignalScoutRun.all_teams.select_related("team", "scout_config")
            .filter(team_id=run.team_id, pk=stranded_run_id)
            .first()
        )
        if stranded_run is not None:
            _send_run_messages(stranded_run)

    unpublished = SignalScoutMessageDelivery.all_teams.filter(
        team_id=run.team_id,
        message__skill_name=run.skill_name,
        status=SignalScoutMessageDelivery.Status.PENDING,
        created_at__gte=now - MESSAGE_RECOVERY_WINDOW,
        updated_at__lt=now - DELIVERY_REPUBLISH_AFTER,
    ).select_related("message")
    for delivery in list(unpublished[:_MAX_REPUBLISHED_DELIVERIES]):
        # Claimed by moving `updated_at`, so two run ends that recover at once publish it once. A
        # combined post is claimed whole, since its task posts every delivery in the group.
        if delivery.post_group is not None:
            claimed = SignalScoutMessageDelivery.all_teams.filter(
                team_id=run.team_id,
                post_group=delivery.post_group,
                status=SignalScoutMessageDelivery.Status.PENDING,
                updated_at__lt=now - DELIVERY_REPUBLISH_AFTER,
            ).update(updated_at=now)
        else:
            claimed = SignalScoutMessageDelivery.all_teams.filter(
                pk=delivery.pk, status=SignalScoutMessageDelivery.Status.PENDING, updated_at=delivery.updated_at
            ).update(updated_at=now)
        if not claimed:
            continue
        logger.info(
            "signals_scout.message_delivery_republished",
            extra={"team_id": run.team_id, "run_id": str(delivery.message.run_id), "delivery_id": str(delivery.pk)},
        )
        enqueue_scout_slack_delivery(
            team_id=run.team_id,
            output_type="message",
            output_id=str(delivery.pk),
            run_id=str(delivery.message.run_id),
            delivery_id=str(delivery.pk),
            integration_id=delivery.integration_id,
            channel=delivery.target_id,
        )


def send_queued_scout_messages_safely(*, team_id: int, run_id: uuid.UUID | str) -> None:
    """The runner's entry point: a failed send must never change how the run ends."""
    try:
        send_queued_scout_messages(team_id=team_id, run_id=run_id)
    except Exception as exc:
        capture_exception(exc, {"team_id": team_id, "run_id": str(run_id)})
        logger.exception("signals_scout.message_send_failed", extra={"team_id": team_id, "run_id": str(run_id)})


def _integration_id(config: SignalScoutConfig | None) -> int | None:
    slack = (config.output_destinations or {}).get("slack") if config else None
    integration_id = slack.get("integration_id") if isinstance(slack, dict) else None
    if isinstance(integration_id, int) and not isinstance(integration_id, bool) and integration_id > 0:
        return integration_id
    return None


def _send_one(
    *,
    team: Team,
    run: SignalScoutRun,
    message_id: Any,
    config: SignalScoutConfig | None,
    enabled: bool,
    message_cap: int,
    integration_id: int | None,
) -> _SentMessage | None:
    with transaction.atomic():
        # The same lane lock the tool takes, so a message queued by an overlapping run and this send
        # cannot both pass the dedupe check.
        lock_scout_message_lane(team_id=team.id, skill_name=run.skill_name)
        message = (
            SignalScoutMessage.all_teams.select_for_update(of=("self",))
            .select_related("report")
            .filter(pk=message_id, status=SignalScoutMessage.Status.QUEUED)
            .first()
        )
        if message is None:
            return None
        route = find_message_route(config.output_destinations, message.route_key) if config else None
        drop_reason = _drop_reason(
            message=message, config=config, route=route, enabled=enabled, integration_id=integration_id
        )
        if drop_reason is None and _sent_recently(message):
            drop_reason = SignalScoutMessage.DropReason.DUPLICATE
        if drop_reason is None and _sent_in_cap_window(message) >= message_cap:
            drop_reason = SignalScoutMessage.DropReason.OVER_CAP
        if drop_reason is not None or route is None or integration_id is None:
            message.status = SignalScoutMessage.Status.DROPPED
            message.drop_reason = drop_reason or SignalScoutMessage.DropReason.ROUTE_REMOVED
            message.save(update_fields=["status", "drop_reason", "updated_at"])
            logger.info(
                "signals_scout.message_dropped",
                extra={"team_id": team.id, "run_id": str(run.id), "reason": message.drop_reason},
            )
            return None
        message.status = SignalScoutMessage.Status.SENT
        message.sent_at = timezone.now()
        message.save(update_fields=["status", "sent_at", "updated_at"])
        deliveries = _create_deliveries(message=message, route=route, integration_id=integration_id)
    return _SentMessage(message=message, deliveries=deliveries)


def _drop_reason(
    *,
    message: SignalScoutMessage,
    config: SignalScoutConfig | None,
    route: MessageRoute | None,
    enabled: bool,
    integration_id: int | None,
) -> SignalScoutMessage.DropReason | None:
    if not enabled:
        return SignalScoutMessage.DropReason.FLAG_OFF
    if config is not None and not config.emit:
        return SignalScoutMessage.DropReason.EMIT_OFF
    if route is None:
        return SignalScoutMessage.DropReason.ROUTE_REMOVED
    if integration_id is None:
        return SignalScoutMessage.DropReason.NO_SLACK_INTEGRATION
    if message.report is None:
        return SignalScoutMessage.DropReason.REPORT_MISSING
    if message.report.status in UNSENDABLE_REPORT_STATUSES:
        return SignalScoutMessage.DropReason.REPORT_HIDDEN
    return None


def _sent_in_cap_window(message: SignalScoutMessage) -> int:
    return SignalScoutMessage.all_teams.filter(
        team_id=message.team_id,
        skill_name=message.skill_name,
        status=SignalScoutMessage.Status.SENT,
        sent_at__gte=timezone.now() - MESSAGE_CAP_WINDOW,
    ).count()


def _sent_recently(message: SignalScoutMessage) -> bool:
    """Whether another run sent this route and key inside the dedupe window. The tool checks this when the
    message is queued; an overlapping run's message can have been sent since."""
    return (
        SignalScoutMessage.all_teams.filter(
            team_id=message.team_id,
            skill_name=message.skill_name,
            route_key=message.route_key,
            dedupe_key=message.dedupe_key,
            status=SignalScoutMessage.Status.SENT,
            sent_at__gte=timezone.now() - DEDUPE_WINDOW,
        )
        .exclude(pk=message.pk)
        .exists()
    )


def _create_deliveries(
    *, message: SignalScoutMessage, route: MessageRoute, integration_id: int
) -> list[SignalScoutMessageDelivery]:
    # Two targets that resolve to one Slack id (the same member listed twice, or `U1|@a` and `U1`) get one post.
    unique_targets = {target.target_id: target for target in route.targets}
    return [
        SignalScoutMessageDelivery.all_teams.create(
            team_id=message.team_id,
            message=message,
            target_type=(
                SignalScoutMessageDelivery.TargetType.SLACK_DM
                if target.type == MESSAGE_TARGET_SLACK_DM
                else SignalScoutMessageDelivery.TargetType.SLACK_CHANNEL
            ),
            target_id=target.target_id,
            integration_id=integration_id,
        )
        for target in unique_targets.values()
    ]


def _capture_message_event(
    *, team: Team, run: SignalScoutRun, message: SignalScoutMessage, target_count: int, combined_post_size: int
) -> None:
    """One `$scout_message` event per message, not per target, in the team's own project, so a workflow
    can trigger on it. The message id is the event uuid, so a retried capture collapses at ingestion.

    `combined_post_size` is how many messages shared the largest post that carried this one, and 1 when
    it went out alone."""
    try:
        capture_batch_internal(
            events=[
                {
                    "event": CUSTOMER_MESSAGE_EVENT,
                    "distinct_id": f"signals_scout:{run.skill_name}",
                    "event_uuid": str(message.id),
                    "timestamp": (message.sent_at or timezone.now()).isoformat(),
                    "properties": {
                        "skill_name": run.skill_name,
                        "run_id": str(run.id),
                        "task_run_id": str(run.task_run_id) if run.task_run_id else None,
                        "message_id": str(message.id),
                        "route_key": message.route_key,
                        "dedupe_key": message.dedupe_key,
                        "report_id": str(message.report_id) if message.report_id else None,
                        "title": message.title,
                        "body": message.body,
                        "target_count": target_count,
                        "combined": combined_post_size > 1,
                        "combined_post_size": combined_post_size,
                    },
                }
            ],
            token=team.api_token,
            event_source=_MESSAGE_EVENT_SOURCE,
            process_person_profile=False,
        ).raise_for_status()
    except Exception:
        logger.warning(
            "signals_scout: failed to capture $scout_message event",
            extra={"team_id": team.id, "run_id": str(run.id), "message_id": str(message.id)},
        )
