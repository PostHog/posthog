"""Archive a broadcast once it has finished sending, so the CDP workers stop loading it.

A broadcast stays active after its send, and every worker loads every active workflow. Archived is the
broadcast's terminal state in the product. Archiving must never stop a send that is still going: the
workflow worker cancels a run that wakes while its workflow is not active, and the email worker skips a
send for a workflow that is not active. A completed batch run does not mean every message went out,
because sends can still wait in the email queue behind a rate limit or a frequency cap. So a broadcast
is archived only when the job queue holds no run of it, and every check fails closed: when one is
unsure, the broadcast stays active.
"""

from collections import Counter as TallyCounter
from collections.abc import Collection
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID

from django.utils import timezone

import structlog
import posthoganalytics
from prometheus_client import Counter

from posthog.models.scoping import team_scope
from posthog.models.team.team import Team
from posthog.plugins.plugin_server_api import get_hog_flow_in_flight_count

from products.workflows.backend.facade.contracts import WorkflowActor, WorkflowEditState
from products.workflows.backend.facade.enums import HogFlowBatchJobState, HogFlowScheduleStatus
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow, defer_hog_flow_reloads
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.models.hog_flow_schedule import HogFlowSchedule
from products.workflows.backend.services.hog_flow_activity import log_workflow_activity
from products.workflows.backend.services.hog_flow_schedules import BATCH_DISPATCH_RETRY_WINDOW
from products.workflows.backend.services.hog_flow_writes import field_values, save_validated_workflow_row

logger = structlog.get_logger(__name__)

ARCHIVE_FINISHED_BROADCASTS_FLAG = "workflows-archive-finished-broadcasts"
# An edit or a batch run can start runs the job queue does not hold yet. A change inside this window keeps
# the broadcast active until the next check. The first check runs after it, so a normal send needs no retry.
QUIET_PERIOD = timedelta(minutes=10)
# The scheduler marks a schedule's last occurrence claimed before it creates the batch run, and it returns a
# claim whose dispatch failed to due for this long. A broadcast archived in that window loses its last send.
SCHEDULE_QUIET_PERIOD = max(QUIET_PERIOD, BATCH_DISPATCH_RETRY_WINDOW)

SEND_STEP_TYPES = frozenset({"function_email", "function_push"})
SENT_BATCH_JOB_STATES = (HogFlowBatchJobState.COMPLETED, HogFlowBatchJobState.PARTIALLY_FAILED)
UNFINISHED_BATCH_JOB_STATES = (
    HogFlowBatchJobState.WAITING,
    HogFlowBatchJobState.QUEUED,
    HogFlowBatchJobState.ACTIVE,
)
# A paused schedule can be resumed, so it still has sends to come.
OPEN_SCHEDULE_STATES = (HogFlowScheduleStatus.ACTIVE, HogFlowScheduleStatus.PAUSED)


class BroadcastCheck(StrEnum):
    ARCHIVED = "archived"
    # Check again later: messages may still be queued, or something changed a moment ago.
    STILL_SENDING = "still_sending"
    COUNT_UNAVAILABLE = "count_unavailable"
    RECENTLY_CHANGED = "recently_changed"
    # Stop checking. A batch run that is still to come triggers a new check when it completes.
    NOT_A_BROADCAST = "not_a_broadcast"
    NOT_ACTIVE = "not_active"
    NEVER_SENT = "never_sent"
    # The sender sees a failed or stopped send and may send it again.
    LAST_SEND_FAILED = "last_send_failed"
    MORE_TO_SEND = "more_to_send"
    # A newer send started after the one this check is for. That send queues its own check once it settles.
    NEWER_SEND = "newer_send"
    NOT_ROLLED_OUT = "not_rolled_out"
    # The backfill hit an error on this broadcast.
    FAILED = "failed"

    @property
    def check_again(self) -> bool:
        return self in (BroadcastCheck.STILL_SENDING, BroadcastCheck.COUNT_UNAVAILABLE, BroadcastCheck.RECENTLY_CHANGED)


BROADCAST_CHECKS = Counter(
    "workflows_finished_broadcast_checks_total",
    "Checks of whether a broadcast finished sending and can be archived, by result.",
    labelnames=["result"],
)


def is_plain_broadcast(actions: Any) -> bool:
    """A broadcast as the broadcasts product builds it: a batch trigger, one email or push step, and an exit.

    A workflow tagged as a broadcast with any other graph, such as a split, a condition or more steps, is a
    batch workflow, and it is never archived here.
    """
    if not isinstance(actions, list) or len(actions) != 3 or not all(isinstance(a, dict) for a in actions):
        return False
    types = sorted(str(action.get("type")) for action in actions)
    trigger = next((action for action in actions if action.get("type") == "trigger"), None)
    return (
        trigger is not None
        and (trigger.get("config") or {}).get("type") == "batch"
        and types[0] == "exit"
        and types[2] == "trigger"
        and types[1] in SEND_STEP_TYPES
    )


def _database_check(team_id: int, hog_flow_id: UUID, now: datetime, batch_job_id: UUID | None) -> BroadcastCheck | None:
    """The checks that read Postgres. None means the broadcast passed them. With a batch job id, the
    broadcast passes only while that job is still its latest send."""
    flow = (
        HogFlow.objects.filter(team_id=team_id, pk=hog_flow_id)
        .values("status", "origin_product", "actions", "updated_at")
        .first()
    )
    if flow is None or flow["status"] != HogFlow.State.ACTIVE:
        return BroadcastCheck.NOT_ACTIVE
    if flow["origin_product"] != HogFlow.OriginProduct.BROADCASTS or not is_plain_broadcast(flow["actions"]):
        return BroadcastCheck.NOT_A_BROADCAST
    schedules = HogFlowSchedule.objects.filter(team_id=team_id, hog_flow_id=hog_flow_id)
    if schedules.filter(status__in=OPEN_SCHEDULE_STATES).exists():
        return BroadcastCheck.MORE_TO_SEND
    batch_jobs = HogFlowBatchJob.objects.filter(team_id=team_id, hog_flow_id=hog_flow_id)
    latest = batch_jobs.order_by("-created_at").values_list("id", "status").first()
    if latest is None:
        return BroadcastCheck.NEVER_SENT
    latest_id, latest_status = latest
    if batch_job_id is not None and latest_id != batch_job_id:
        return BroadcastCheck.NEWER_SEND
    if batch_jobs.filter(status__in=UNFINISHED_BATCH_JOB_STATES).exists():
        # When only an older run is unfinished, the check for the latest send must keep checking. The older
        # run's own check stops at NEWER_SEND, so no other check would archive the broadcast.
        if batch_job_id is not None and latest_status not in UNFINISHED_BATCH_JOB_STATES:
            return BroadcastCheck.STILL_SENDING
        return BroadcastCheck.MORE_TO_SEND
    if latest_status not in SENT_BATCH_JOB_STATES:
        return BroadcastCheck.LAST_SEND_FAILED
    quiet_since = now - QUIET_PERIOD
    if (
        flow["updated_at"] >= quiet_since
        or batch_jobs.filter(updated_at__gte=quiet_since).exists()
        or schedules.filter(updated_at__gte=now - SCHEDULE_QUIET_PERIOD).exists()
    ):
        return BroadcastCheck.RECENTLY_CHANGED
    return None


def _queue_check(team_id: int, hog_flow_id: UUID) -> BroadcastCheck | None:
    try:
        response = get_hog_flow_in_flight_count(team_id=team_id, hog_flow_id=str(hog_flow_id))
        response.raise_for_status()
        count = response.json().get("count")
    except Exception:
        logger.warning("finished_broadcast_in_flight_count_failed", team_id=team_id, hog_flow_id=str(hog_flow_id))
        return BroadcastCheck.COUNT_UNAVAILABLE
    # bool is an int in Python, and a malformed `false` must not read as an empty queue.
    if type(count) is not int or count < 0:
        return BroadcastCheck.COUNT_UNAVAILABLE
    return None if count == 0 else BroadcastCheck.STILL_SENDING


def _archive(team: Team, hog_flow_id: UUID, batch_job_id: UUID | None) -> BroadcastCheck:
    result = BroadcastCheck.ARCHIVED
    before: dict[str, object] = {}

    def archive_under_lock(locked: WorkflowEditState) -> dict[str, Any] | None:
        nonlocal result, before
        # The queue count ran outside the lock. A run that started since then needs a new batch run or an
        # edit, which this re-check sees.
        recheck = _database_check(team.id, locked.id, timezone.now(), batch_job_id)
        if recheck is not None:
            result = recheck
            return None
        before = field_values(HogFlow.objects.get(team_id=team.id, pk=locked.id))
        return {"status": HogFlow.State.ARCHIVED, "archived_as_sent": True}

    after = save_validated_workflow_row(team_id=team.id, hog_flow_id=hog_flow_id, validate=archive_under_lock)
    if after is not None:
        log_workflow_activity(
            actor=WorkflowActor(
                organization_id=team.organization_id, team_id=team.id, user=None, was_impersonated=False
            ),
            workflow_id=hog_flow_id,
            name=after.name,
            activity="updated",
            previous=before,
            current=field_values(after),
        )
        logger.info("finished_broadcast_archived", team_id=team.id, hog_flow_id=str(hog_flow_id))
    return result


def _check_and_archive(
    team: Team, hog_flow_id: UUID, *, apply: bool, batch_job_id: UUID | None = None
) -> BroadcastCheck:
    result = _database_check(team.id, hog_flow_id, timezone.now(), batch_job_id) or _queue_check(team.id, hog_flow_id)
    if result is None:
        result = _archive(team, hog_flow_id, batch_job_id) if apply else BroadcastCheck.ARCHIVED
    BROADCAST_CHECKS.labels(result=result.value).inc()
    return result


def _rolled_out(team: Team) -> bool:
    organization_id = str(team.organization_id)
    return bool(
        posthoganalytics.feature_enabled(
            ARCHIVE_FINISHED_BROADCASTS_FLAG,
            str(team.uuid),
            # The app registers a project group under its uuid, as posthog.utils.flag_identity does.
            groups={"organization": organization_id, "project": str(team.uuid)},
            group_properties={
                "organization": {"id": organization_id},
                "project": {"id": team.id, "uuid": str(team.uuid)},
            },
            send_feature_flag_events=False,
        )
    )


def archive_check_rolled_out(team_id: int) -> bool:
    team = Team.objects.only("id", "uuid", "organization_id").filter(id=team_id).first()
    return team is not None and _rolled_out(team)


def archive_broadcast_if_finished(*, team_id: int, hog_flow_id: UUID, batch_job_id: UUID) -> BroadcastCheck:
    """Archive one broadcast when the send of `batch_job_id` finished and is still its latest, for a team the
    flag is on for."""
    team = Team.objects.only("id", "uuid", "organization_id").filter(id=team_id).first()
    if team is None or not _rolled_out(team):
        BROADCAST_CHECKS.labels(result=BroadcastCheck.NOT_ROLLED_OUT.value).inc()
        return BroadcastCheck.NOT_ROLLED_OUT
    with team_scope(team_id):
        return _check_and_archive(team, hog_flow_id, apply=True, batch_job_id=batch_job_id)


def archive_finished_broadcasts(*, team_ids: Collection[int] | None, apply: bool) -> TallyCounter[BroadcastCheck]:
    """Apply the same rule to every active broadcast of the given teams, or of every team. Ignores the flag."""
    # nosemgrep: idor-lookup-without-team (a staff backfill across teams, and each write is scoped to its team)
    flows = HogFlow.objects.filter(
        status=HogFlow.State.ACTIVE, origin_product=HogFlow.OriginProduct.BROADCASTS, trigger__type="batch"
    )
    if team_ids is not None:
        flows = flows.filter(team_id__in=team_ids)
    by_team: dict[int, list[UUID]] = {}
    for team_id, hog_flow_id in flows.order_by("team_id", "id").values_list("team_id", "id"):
        by_team.setdefault(team_id, []).append(hog_flow_id)

    results: TallyCounter[BroadcastCheck] = TallyCounter()
    for team in Team.objects.only("id", "uuid", "organization_id").filter(id__in=by_team):
        # One worker reload per team, because each reload makes every worker drop the team's workflow list.
        with team_scope(team.id), defer_hog_flow_reloads():
            for hog_flow_id in by_team[team.id]:
                try:
                    results[_check_and_archive(team, hog_flow_id, apply=apply)] += 1
                except Exception:
                    logger.exception("finished_broadcast_archive_failed", team_id=team.id, hog_flow_id=str(hog_flow_id))
                    results[BroadcastCheck.FAILED] += 1
    return results


def restore_broadcast_archived_as_sent(*, actor: WorkflowActor, hog_flow_id: UUID) -> bool:
    """Make a broadcast that the system archived after its send active again, so that a retry or a new run
    of it sends. The workers cancel any run of a workflow that is not active. A broadcast that a person
    archived stays archived. Returns True when the broadcast was restored."""
    before: dict[str, object] = {}

    def restore_under_lock(_locked: WorkflowEditState) -> dict[str, Any] | None:
        nonlocal before
        row = HogFlow.objects.get(team_id=actor.team_id, pk=hog_flow_id)
        if row.status != HogFlow.State.ARCHIVED or not row.archived_as_sent:
            return None
        # Only the graph the system archived goes live again without the checks of a normal enable.
        if row.origin_product != HogFlow.OriginProduct.BROADCASTS or not is_plain_broadcast(row.actions):
            return None
        # An open schedule would let the scheduler send to the whole audience once the broadcast is active.
        if HogFlowSchedule.objects.filter(
            team_id=actor.team_id, hog_flow_id=hog_flow_id, status__in=OPEN_SCHEDULE_STATES
        ).exists():
            return None
        before = field_values(row)
        return {"status": HogFlow.State.ACTIVE}

    after = save_validated_workflow_row(team_id=actor.team_id, hog_flow_id=hog_flow_id, validate=restore_under_lock)
    if after is None:
        return False
    log_workflow_activity(
        actor=actor,
        workflow_id=hog_flow_id,
        name=after.name,
        activity="updated",
        previous=before,
        current=field_values(after),
    )
    logger.info("finished_broadcast_restored", team_id=actor.team_id, hog_flow_id=str(hog_flow_id))
    latest_batch_job_id = (
        HogFlowBatchJob.objects.filter(team_id=actor.team_id, hog_flow_id=hog_flow_id)
        .order_by("-created_at")
        .values_list("id", flat=True)
        .first()
    )
    if latest_batch_job_id is not None:
        from products.workflows.backend.tasks.batch_jobs import (  # noqa: PLC0415 — the task module imports this service
            schedule_broadcast_archive_check,
        )

        # The restore moved updated_at, so this check waits out the quiet period, and then it waits while the
        # job queue holds a run of the broadcast. It archives the broadcast again once the retried sends finish,
        # or when the retry never reached the job queue. A new run makes it stop at NEWER_SEND.
        schedule_broadcast_archive_check(
            team_id=actor.team_id, hog_flow_id=str(hog_flow_id), batch_job_id=str(latest_batch_job_id)
        )
    return True
