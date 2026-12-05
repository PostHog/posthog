from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

from django.db import transaction
from django.shortcuts import get_object_or_404

from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from posthog.models import Team, User

from products.hogs.backend.budget import budget_blocked
from products.hogs.backend.facade.contracts import RoutineDetails
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import CommandReceipt, Topic
from products.hogs.backend.replication import apply_command
from products.hogs.backend.scouts import bound_topic
from products.hogs.backend.source_links import normalize_source_url
from products.hogs.backend.topic_domain.tasks import decide
from products.workflows.backend.facade import api as workflows


@transaction.atomic
def bind_topic_routine(
    *, team: Team, user: User, task_id: UUID, topic_id: UUID, workflow_id: UUID, name: str, trigger: str
) -> dict[str, str]:
    canonical_team = team.parent_team or team
    topic = bound_topic(team, user, task_id, topic_id)
    if not workflows.workflow_exists(team_id=canonical_team.pk, workflow_id=workflow_id):
        raise NotFound("Workflow not found in this project.")
    if not workflows.can_edit_workflows(team_id=canonical_team.pk, user_id=user.pk, workflow_id=workflow_id):
        raise PermissionDenied("Linking a routine requires workflow editor access.")
    summary = workflows.get_workflow_summary(team_id=canonical_team.pk, workflow_id=str(workflow_id))
    routine = {
        "id": f"workflow-{workflow_id}",
        "name": name,
        "trigger": trigger,
        "backend": "posthog",
        "external_id": str(workflow_id),
        "enabled": summary.status == "active",
    }
    # A retry finds the receipt of the first call, so one workflow binds once.
    apply_command(
        topic.team_id,
        user,
        uuid5(topic.pk, f"routine:{workflow_id}"),
        topic.pk,
        {"kind": "SetRoutine", "routine": routine},
        verify_replay=False,
    )
    workflows.enable_step_results(team_id=canonical_team.pk, workflow_id=workflow_id, owner_id=user.pk)
    return {"id": routine["id"], "name": name, "trigger": trigger, "workflow_id": str(workflow_id)}


def routine_details(
    *, team_id: int, owner_id: int, topic_id: UUID, routine: str, enable_results: bool = False
) -> RoutineDetails:
    topic = get_object_or_404(
        Topic.objects.for_team(team_id).select_related("team"),
        owner_id=owner_id,
        pk=topic_id,
        archived=False,
        deleted=False,
    )
    binding = next(
        (
            r
            for r in (topic.state or {}).get("topic", {}).get("routines", [])
            if r["id"] == routine and r["backend"] == "posthog"
        ),
        None,
    )
    if binding is None:
        raise NotFound("Routine not found in this topic.")
    try:
        workflow_id = UUID(binding["external_id"])
    except (TypeError, ValueError):
        raise NotFound("Workflow not found in this project.")
    project_id = topic.team.parent_team_id or team_id
    if not workflows.can_view_workflow(team_id=project_id, user_id=owner_id, workflow_id=workflow_id):
        raise NotFound("Workflow not found in this project.")
    try:
        summary = workflows.get_workflow_summary(team_id=project_id, workflow_id=str(workflow_id))
    except workflows.WorkflowNotFound:
        raise NotFound("Workflow not found in this project.")
    if enable_results:
        workflows.enable_step_results(team_id=project_id, workflow_id=workflow_id, owner_id=owner_id)
    _store_routine_status(topic, {str(workflow_id): summary.status == "active"})
    return RoutineDetails(
        manual_run_allowed=summary.trigger_type in {"manual", "schedule"} and not budget_blocked(topic),
        enabled=summary.status == "active",
        trigger=binding["trigger"],
    )


def _routines(topic: Topic) -> list[dict]:
    return (topic.state or {}).get("topic", {}).get("routines", [])


def _workflow_id(routine: dict) -> str | None:
    if routine.get("backend") != "posthog":
        return None
    try:
        return str(UUID(routine["external_id"]))
    except (KeyError, TypeError, ValueError):
        return None


def _status_differs(routine: dict, enabled: dict[str, bool]) -> bool:
    workflow_id = _workflow_id(routine)
    return workflow_id in enabled and routine.get("enabled") != enabled[workflow_id]


def _store_routine_status(topic: Topic, enabled: dict[str, bool]) -> None:
    if not any(_status_differs(routine, enabled) for routine in _routines(topic)):
        return
    with transaction.atomic():
        lock_owner(topic.owner_id)
        locked = Topic.objects.for_team(topic.team_id).select_for_update().get(pk=topic.pk)
        stale = [routine for routine in _routines(locked) if _status_differs(routine, enabled)]
        if not stale:
            return
        for routine in stale:
            routine["enabled"] = enabled[str(_workflow_id(routine))]
        locked.revision += 1
        locked.save(update_fields=["state", "revision"])
        CommandReceipt.objects.create(command_id=uuid4(), topic=locked, revision=locked.revision)


def sync_routine_status(team_id: int, owner_id: int) -> None:
    topics = list(
        Topic.objects.for_team(team_id)
        .filter(
            owner_id=owner_id,
            deleted=False,
            state__topic__routines__contains=[{"backend": "posthog"}],
        )
        .select_related("team")
    )
    ids = {workflow_id for topic in topics for routine in _routines(topic) if (workflow_id := _workflow_id(routine))}
    if not ids:
        return
    project_id = topics[0].team.parent_team_id or team_id
    active = {
        summary.id
        for summary in workflows.get_workflow_summaries(team_id=project_id, workflow_ids=ids)
        if summary.status == "active"
    }
    for topic in topics:
        _store_routine_status(topic, {workflow_id: workflow_id in active for workflow_id in ids})


def _asking_thread(topic: Topic, task_id: UUID) -> str | None:
    if topic.conversation_id != task_id:
        return None
    turn = topic.turns.filter(finished_at=None).order_by("-id").first()
    if turn is None:
        return None
    thread = str(turn.target_message_id or turn.message_id)
    return thread if any(item["id"] == thread for item in topic.state.get("threads", [])) else None


@transaction.atomic
def add_topic_context(
    *,
    team: Team,
    user: User,
    task_id: UUID,
    topic_id: UUID,
    kind: str,
    text: str,
    insight_short_id: str = "",
    better_when: str = "up",
    effect: str,
    action: str,
    source_url: str = "",
    source_label: str = "",
) -> dict[str, str]:
    topic = bound_topic(team, user, task_id, topic_id)
    key = uuid5(topic.pk, f"context:{kind}:{text}:{effect}:{action}")
    now = datetime.now(UTC).isoformat()
    if kind == "mission":
        key = uuid5(topic.pk, f"context:mission:{text}:{now}")
        command = {"kind": "SetMission", "mission": text}
    elif kind == "goal":
        if not insight_short_id:
            raise ValidationError("Choose a saved insight in this project.")
        key = uuid5(topic.pk, f"goal:{text}:{insight_short_id}")
        command = {"kind": "AddGoal", "text": text, "insight_short_id": insight_short_id, "better_when": better_when}
    elif kind == "fact":
        source_url = normalize_source_url(source_url)
        command = {
            "kind": "AddFact",
            "fact": {
                "id": str(key),
                "text": text,
                "provenance": {
                    "author": "Topic agent",
                    "via": "topic chat",
                    "at": now,
                    "thread": _asking_thread(topic, task_id),
                    **(
                        {"source": {"url": source_url, "label": source_label or source_url}}
                        if source_url or source_label
                        else {}
                    ),
                },
                "superseded_by": None,
            },
        }
    elif kind == "rule":
        verdict, existing = decide(topic.state["topic"]["rules"], {"kind": action})
        restrictions = {"Allow": 0, "Ask": 1, "Deny": 2}
        if existing and restrictions[effect.capitalize()] < restrictions[verdict]:
            raise PermissionDenied("Change this rule from the Hog’s settings.")
        command = {
            "kind": "AddRule",
            "rule": {
                "id": str(key),
                "text": text,
                "effect": {effect.capitalize(): action},
                "from_task": None,
                "created_at": now,
            },
        }
    else:
        raise ValidationError("Choose mission, goal, fact or rule.")
    apply_command(topic.team_id, user, key, topic.pk, command, verify_replay=False)
    return {"kind": kind, "id": str(key), "text": text}
