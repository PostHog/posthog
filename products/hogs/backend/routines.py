import re
from datetime import UTC, datetime
from uuid import UUID, uuid5

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_datetime

from pydantic import JsonValue
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request

from posthog.models import Team, User

from products.hogs.backend.budget import budget_blocked, weekly_limit
from products.hogs.backend.chat import notice_thread
from products.hogs.backend.connectors import request_connection
from products.hogs.backend.facade.contracts import CommandOutcome, HogChatEditKind, RoutineDetails
from products.hogs.backend.github import repository_suggestion
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import CommandReceipt, Topic
from products.hogs.backend.replication import apply_command
from products.hogs.backend.routine_results import enable_bound_step_results
from products.hogs.backend.scouts import bound_topic
from products.hogs.backend.source_links import normalize_source_url
from products.hogs.backend.topic_domain.commands import weekly_budget
from products.hogs.backend.topic_domain.context import owner_fact
from products.hogs.backend.topic_domain.needs import repository_request_exists
from products.hogs.backend.topic_domain.rules import (
    POSTHOG_ACCESS_PREFIX,
    POSTHOG_WRITE_AREAS,
    REPOSITORY_PREFIX,
    REPOSITORY_SCOPE,
    REPOSITORY_SUFFIX,
    valid_repository,
)
from products.hogs.backend.topic_domain.tasks import decide
from products.hogs.backend.topic_domain.threads import expect_thread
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
        agent_task_id=task_id,
    )
    enable_bound_step_results(canonical_team.pk, topic.pk, workflow_id, user.pk)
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
        raise NotFound("I couldn't find this routine.")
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
        enable_bound_step_results(project_id, topic.pk, workflow_id, owner_id)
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
        locked.save_and_publish()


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


def validate_mission(text: str) -> None:
    if not text.strip() or len(text.strip()) > 120 or re.search(r'[\r\n]|[.!?]["”\')]*\s+\S', text.strip()):
        raise ValidationError(
            "Write the mission as one sentence of at most 120 characters. Save standing limits as rules."
        )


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
    better_when: str | None = None,
    role: str | None = None,
    period: str | None = None,
    effect: str,
    action: str,
    source_url: str = "",
    source_label: str = "",
    origin: str = "data",
    fact_only: bool = False,
    connector_server_id: str | None = None,
    connector_for: str = "chat",
    requesting_run_id: UUID | None = None,
    scout_request: Request | None = None,
) -> dict[str, str]:
    topic = bound_topic(team, user, task_id, topic_id)
    if kind in {"connector", "repository_access", "posthog_access"}:
        return _request_access(topic, task_id, kind, text, connector_server_id, connector_for, requesting_run_id)
    job = topic.board_runs.filter(task_id=task_id).order_by("-pk").first()
    item = next((row for row in topic.state["tasks"] if row["id"] == str(job.item_id)), None) if job else None
    if job is not None and item is None:
        raise PermissionDenied("This task is no longer available.")
    key = uuid5(topic.pk, f"context:{kind}:{text}:{effect}:{action}")
    now = datetime.now(UTC).isoformat()
    if kind == "mission":
        validate_mission(text)
        key = uuid5(topic.pk, f"context:mission:{text}:{now}")
        command = {"kind": "SetMission", "mission": text}
    elif kind == "goal":
        if not insight_short_id:
            raise ValidationError("Choose a saved insight in this project.")
        if better_when is None or role is None:
            raise ValidationError("Choose a goal role and which direction is better.")
        key = uuid5(topic.pk, f"goal:{text}:{insight_short_id}:{role}:{better_when}")
        command = {
            "kind": "AddGoal",
            "text": text,
            "insight_short_id": insight_short_id,
            "better_when": better_when,
            "role": role,
            **({"period": period} if period else {}),
        }
    elif kind == "fact":
        thread = notice_thread(topic, task_id)
        if origin == "owner_said":
            turn = topic.turns.filter(finished_at=None, target_message_id=None).last() if thread else None
            if not turn or str(turn.message_id) != thread:
                raise ValidationError("Save what the person said from their active chat message.")
            key = uuid5(turn.message_id, f"owner-fact:{text}")
            fact = owner_fact(str(key), text, now, thread, str(turn.message_id))
        else:
            source_url = normalize_source_url(source_url)
            fact = {
                "id": str(key),
                "text": text,
                "provenance": {
                    "author": "Topic agent",
                    "via": "chat",
                    "at": now,
                    "thread": thread,
                    "fact_origin": "data",
                    **(
                        {"source": {"url": source_url, "label": source_label or source_url}}
                        if source_url or source_label
                        else {}
                    ),
                },
                "superseded_by": None,
            }
        command = {"kind": "AddFact", "fact": fact}
    elif kind == "rule":
        if action == REPOSITORY_SCOPE:
            if effect != "deny":
                raise ValidationError("Use deny for a limit on repositories.")
            if not valid_repository(text):
                raise ValidationError("For this rule, give only the GitHub repository as owner/repository.")
            text = f"{REPOSITORY_PREFIX}{text}{REPOSITORY_SUFFIX}"
        verdict, _ = decide(topic.state["topic"]["rules"], {"kind": action})
        restrictions = {"Allow": 0, "Ask": 1, "Deny": 2}
        if restrictions[effect.capitalize()] < restrictions[verdict]:
            raise PermissionDenied("Change this rule in settings.")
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
    apply_command(
        topic.team_id,
        user,
        key,
        topic.pk,
        command,
        verify_replay=False,
        agent_task_id=task_id,
        scout_request=scout_request,
        fact_only=kind == "fact" and origin == "owner_said" and fact_only,
    )
    return {"kind": kind, "id": str(key), "text": text}


def _request_access(
    topic: Topic, task_id: UUID, kind: str, name: str, server_id: str | None, use: str, requesting_run_id: UUID | None
) -> dict[str, str]:
    lock_owner(topic.owner_id)
    topic.refresh_from_db()
    if task_id == topic.conversation_id:
        turn = topic.turns.filter(finished_at=None).last()
        if not turn or not (thread_id := notice_thread(topic, task_id)):
            raise ValidationError("Ask for access from an active chat turn.")
        if kind == "connector" and use == "tasks":
            raise ValidationError("Use chat, watches or routines from this conversation.")
        anchor = expect_thread(topic.state, thread_id)
        run_id = turn.run_id
        person_at = parse_datetime(anchor["created_at"]) if kind == "posthog_access" else None
    else:
        job = topic.board_runs.filter(task_id=task_id, finished=False, cancel_requested_at__isnull=True).last()
        anchor = next((row for row in topic.state["tasks"] if job and row["id"] == str(job.item_id)), None)
        if not job or not anchor or anchor["column"] != "InProgress":
            raise ValidationError("Ask for access from a running task.")
        if kind == "connector" and (not anchor.get("mcp_person_started") or use != "tasks"):
            raise ValidationError("This task cannot use external connections.")
        if anchor.get("proposal_id"):
            raise ValidationError("Use the linked repository for the approved change.")
        run_id = job.run_id
        person_at = (
            parse_datetime(anchor.get("posthog_person_requested_at") or anchor["created_at"])
            if kind == "posthog_access"
            else None
        )
    if kind == "posthog_access":
        if requesting_run_id != run_id or (task_id != topic.conversation_id and not anchor.get("mcp_person_started")):
            raise PermissionDenied("Ask for PostHog access from the active Hog chat or a task started by the person.")
        if name not in POSTHOG_WRITE_AREAS:
            raise ValidationError("Choose a supported PostHog write area.")
        topic_data = topic.state["topic"]
        if decide(topic_data["rules"], {"kind": f"{POSTHOG_ACCESS_PREFIX}{name}"})[0] == "Allow":
            raise ValidationError("This area is already allowed for the Hog.")
        denied = topic.state.get("posthog_denials", {}).get(name)
        if denied and (person_at is None or person_at <= datetime.fromisoformat(denied)):
            raise PermissionDenied("The person declined this area. Wait for a new request from them.")
        if existing := anchor.get("posthog_access_request"):
            if existing["area"] == name:
                return {"kind": kind, "id": existing["id"], "text": "The person already has this request."}
            raise ValidationError("Wait for the person to answer the current PostHog access request.")
        key = uuid5(run_id, f"posthog-access:{name}")
        anchor["posthog_access_request"] = {"id": str(key), "area": name}
        anchor["access_request_run"] = str(run_id)
        topic.save_and_publish(command_id=key)
        return {"kind": kind, "id": str(key), "text": "Asked the person to allow this PostHog area."}
    key = uuid5(run_id, f"access:{kind}:{server_id or name.strip().casefold()}:{use}")
    response = {"kind": kind, "id": str(key), "text": "Access request saved for this turn."}
    if CommandReceipt.objects.for_team(topic.team_id).filter(topic=topic, command_id=key).exists():
        return response
    if kind == "connector":
        request = request_connection(topic, server_id, name.strip(), use)
        if request is None:
            return {**response, "text": "The connection is already available here."}
        if request["mode"] == "grant" and request["gateway_server_id"] in topic.state.get(
            "mcp_declined_grants", {}
        ).get(use, []):
            raise ValidationError("The person declined background access for this service.")
        if anchor.get("connector_request") and anchor["connector_request"] != request:
            raise ValidationError("Wait for the person to answer the current connection request.")
    else:
        if repository_request_exists(topic.state, name):
            return {**response, "text": "No new repository request was needed."}
        request = repository_suggestion(name, topic.state)
        if not isinstance(request, dict):
            raise ValidationError("Enter a GitHub repository as owner/repository.")
    if kind == "connector":
        anchor["connector_request"] = request
    elif task_id == topic.conversation_id:
        anchor["state"] = request
        anchor["review_version"] = anchor.get("review_version", 0) + 1
    else:
        anchor["repository_request"] = request["NeedsYou"]["suggestions"][0]["LinkRepository"]["repository"]
    anchor["access_request_run"] = str(run_id)
    topic.save_and_publish(command_id=key)
    return response


@transaction.atomic
def edit_topic_from_chat(
    *,
    team: Team,
    user: User,
    task_id: UUID,
    topic_id: UUID,
    request_id: UUID,
    command: dict[str, JsonValue],
    scout_request: Request | None = None,
) -> CommandOutcome:
    topic = bound_topic(team, user, task_id, topic_id)
    if topic.conversation_id != task_id or notice_thread(topic, task_id) is None:
        raise PermissionDenied("Use this tool from an active Hog conversation.")
    if command.get("kind") not in HogChatEditKind.values:
        raise ValidationError("This change is not available in chat.")
    if command["kind"] == "SetMission" and isinstance(mission := command.get("mission"), str):
        validate_mission(mission)
    if command["kind"] == "SetBudget":
        current = weekly_limit(topic)
        amount = weekly_budget(command.get("weekly_usd"))
        if amount is None or (current is not None and amount > current):
            raise PermissionDenied("Raise or remove the weekly budget in settings.")
    result = apply_command(
        team.pk,
        user,
        uuid5(topic.pk, f"chat-edit:{request_id}"),
        topic.pk,
        command,
        agent_task_id=task_id,
        scout_request=scout_request,
    )
    return CommandOutcome(**result)
