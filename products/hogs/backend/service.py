from collections import defaultdict
from typing import Any
from uuid import UUID, uuid4, uuid5

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Max, Q, QuerySet
from django.shortcuts import get_object_or_404

from pydantic import JsonValue
from rest_framework.exceptions import NotFound, ValidationError

from posthog.models import Team, User

from products.hogs.backend import replication, scouts
from products.hogs.backend.board import finish_board
from products.hogs.backend.chat import finish_turn, plain_reply, stop_turn
from products.hogs.backend.facade.contracts import FileData, TopicDetails
from products.hogs.backend.files import write_file
from products.hogs.backend.github import repository_catalog
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import BoardRun, ChatTurn, CommandReceipt, FileRevision, Topic
from products.hogs.backend.routines import sync_routine_status
from products.hogs.backend.topic_domain.commands import timestamp
from products.hogs.backend.topic_domain.common import error_text
from products.tasks.backend.facade.api import task_owned_by_user
from products.tasks.backend.facade.desktop_gateway import posthog_code_plan
from products.tasks.backend.facade.model_catalogue import (
    FREE_TIER_PIN_KEY,
    TASK_RUN_GATEWAY_PRODUCT,
    plan_model_choices,
)


def _topics(team_id: int, owner_id: int) -> QuerySet[Topic]:
    return Topic.objects.for_team(team_id).filter(owner_id=owner_id)


def _details(topic: Topic) -> TopicDetails:
    return TopicDetails(
        id=topic.pk,
        title=topic.title,
        mission=topic.mission,
        conversation_id=topic.conversation_id,
        created_at=topic.created_at,
    )


def _active_topics(team_id: int, owner_id: int, conversation: UUID | None) -> QuerySet[Topic]:
    topics = _topics(team_id, owner_id).filter(archived=False, deleted=False)
    if conversation is not None:
        topics = topics.filter(Q(conversation_id=conversation) | Q(board_runs__task_id=conversation)).distinct()
    return topics


def list_topics(team_id: int, owner_id: int, conversation: UUID | None) -> list[TopicDetails]:
    return [_details(topic) for topic in _active_topics(team_id, owner_id, conversation)]


def read_topic(team_id: int, owner_id: int, topic_id: UUID, conversation: UUID | None) -> TopicDetails:
    return _details(get_object_or_404(_active_topics(team_id, owner_id, conversation), pk=topic_id))


@transaction.atomic
def create_topic(team_id: int, owner_id: int, title: str, mission: str) -> TopicDetails:
    owner = User.objects.get(pk=owner_id)
    topic_id = uuid4()
    replication.apply_command(
        team_id, owner, uuid4(), topic_id, {"kind": "CreateTopicWithoutSort", "name": title, "mission": mission}
    )
    topic = _topics(team_id, owner_id).get(pk=topic_id)
    return _details(topic)


@transaction.atomic
def bind_conversation(team_id: int, owner_id: int, topic_id: UUID, task_id: UUID) -> TopicDetails:
    topic = get_object_or_404(
        _topics(team_id, owner_id).select_for_update(), pk=topic_id, deleted=False, archived=False
    )
    if topic.conversation_id == task_id:
        return _details(topic)
    if topic.conversation_id or not task_owned_by_user(task_id, team_id, owner_id):
        raise ValidationError("This task cannot be bound to the topic.")
    try:
        with transaction.atomic():
            topic.conversation_id = task_id
            topic.save(update_fields=["conversation_id"])
    except IntegrityError as error:
        raise ValidationError("This task is already bound to a topic.") from error
    return _details(topic)


def cursor(team_id: int, owner_id: int) -> int:
    return (
        CommandReceipt.objects.filter(topic__in=_topics(team_id, owner_id)).aggregate(latest=Max("id"))["latest"] or 0
    )


def command(
    team_id: int,
    owner_id: int,
    command_id: UUID,
    topic_id: UUID,
    body: dict[str, JsonValue],
    *,
    steer: bool = False,
) -> dict[str, Any]:
    try:
        return replication.apply_command(
            team_id, User.objects.get(pk=owner_id), command_id, topic_id, body, steer=steer
        )
    except ValidationError as error:
        return {"status": "rejected", "id": command_id, "reason": error_text(error)}


def changes(
    team_id: int, owner_id: int, after: int, include_scouts: bool = False, compact: bool = False
) -> dict[str, Any]:
    topics = _topics(team_id, owner_id)
    if include_scouts and cache.add(f"hogs:scouts:{team_id}:{owner_id}", 1, timeout=60):
        scouts.reconcile_scouts(team_id, owner_id)
    if cache.add(f"hogs:reconcile:{team_id}:{owner_id}", 1, timeout=60):
        for run_id in BoardRun.objects.filter(topic__in=topics, finished=False).values_list("run_id", flat=True):
            finish_board(run_id, team_id)
        for run_id in ChatTurn.objects.filter(topic__in=topics, finished_at=None).values_list("run_id", flat=True):
            finish_turn(run_id, team_id)
        sync_routine_status(team_id, owner_id)
    receipts = CommandReceipt.objects.filter(topic__in=topics, pk__gt=after)
    if compact:
        latest = receipts.aggregate(latest=Max("id"))["latest"]
        changed = receipts.filter(pk__lte=latest).values("topic_id") if latest else []
        return {
            "topics": _snapshots(list(topics.filter(pk__in=changed).select_related("team")), include_scouts),
            "cursor": latest or after,
            "more": False,
        }
    entries = list(receipts.order_by("pk").values_list("pk", "topic_id")[:65])
    page = entries[:64]
    return {
        "topics": _snapshots(list(topics.filter(pk__in=[i for _, i in page]).select_related("team")), include_scouts),
        "cursor": page[-1][0] if page else after,
        "more": len(entries) > 64,
    }


def _live_runs(topic_ids: list[UUID]) -> dict[UUID, dict[str, list[str]]]:
    live: dict[UUID, dict[str, list[str]]] = {topic_id: {"threads": [], "tasks": []} for topic_id in topic_ids}
    turns = ChatTurn.objects.filter(topic_id__in=topic_ids, finished_at=None).order_by("id")
    for topic_id, message_id, target_message_id in turns.values_list("topic_id", "message_id", "target_message_id"):
        thread = str(target_message_id or message_id)
        if thread not in live[topic_id]["threads"]:
            live[topic_id]["threads"].append(thread)
    runs = BoardRun.objects.filter(topic_id__in=topic_ids, finished=False).order_by("id")
    for topic_id, item_id in runs.values_list("topic_id", "item_id"):
        live[topic_id]["tasks"].append(str(item_id))
    return live


def _is_reply(outcome: object) -> bool:
    return isinstance(outcome, dict) and isinstance((outcome.get("Reply") or {}).get("text"), str)


def _replied_turns(topics: list[Topic]) -> dict[UUID, dict[str, list[tuple[str, str]]]]:
    untimed = [
        topic.pk
        for topic in topics
        if any(
            _is_reply(outcome) and "at" not in outcome["Reply"]
            for thread in (topic.state or {}).get("threads", [])
            for outcome in thread.get("outcomes", [])
        )
    ]
    replied: dict[UUID, dict[str, list[tuple[str, str]]]] = defaultdict(lambda: defaultdict(list))
    turns = ChatTurn.objects.filter(topic_id__in=untimed, finished_at__isnull=False).exclude(reply="").order_by("id")
    for topic_id, message_id, target_id, run_id, finished_at in turns.values_list(
        "topic_id", "message_id", "target_message_id", "run_id", "finished_at"
    ):
        replied[topic_id][str(target_id or message_id)].append((timestamp(finished_at), str(run_id)))
    return replied


def _snapshots(topics: list[Topic], include_scouts: bool) -> list[dict[str, Any]]:
    live = _live_runs([topic.pk for topic in topics])
    replied = _replied_turns(topics)
    return [{**_snapshot(topic, include_scouts, replied.get(topic.pk, {})), "live": live[topic.pk]} for topic in topics]


def _plain_outcomes(outcomes: list[Any], turns: list[tuple[str, str]]) -> list[Any]:
    replies = sum(1 for outcome in outcomes if _is_reply(outcome))
    known = iter(turns) if turns and len(turns) == replies else None
    plain = []
    for outcome in outcomes:
        if not _is_reply(outcome):
            plain.append(outcome)
            continue
        reply = {**outcome["Reply"], "text": plain_reply(outcome["Reply"]["text"])}
        if known is not None:
            at, run = next(known)
            reply.setdefault("at", at)
            reply.setdefault("run", run)
        plain.append({"Reply": reply})
    return plain


def _plain_state(state: dict, replied: dict[str, list[tuple[str, str]]]) -> dict:
    threads = [
        {**thread, "outcomes": _plain_outcomes(thread.get("outcomes", []), replied.get(thread["id"], []))}
        for thread in state.get("threads", [])
    ]
    tasks = [
        {**task, "result": plain_reply(task["result"], task=task.get("assignment") != "ChatAnswer")}
        if isinstance(task.get("result"), str)
        else task
        for task in state.get("tasks", [])
    ]
    return {**state, "threads": threads, "tasks": tasks}


def _snapshot(topic: Topic, include_scouts: bool, replied: dict[str, list[tuple[str, str]]]) -> dict[str, JsonValue]:
    snapshot = replication.snapshot(topic)
    snapshot["state"] = _plain_state(snapshot["state"], replied)
    if topic.scout_digest:
        # The Signals projection is read-only; it never enters the replicated command state.
        snapshot["state"] = {**snapshot["state"], "scouts": scouts.linked_scouts(topic) if include_scouts else []}
    return snapshot


def topic_snapshot(team_id: int, owner_id: int, topic_id: UUID, include_scouts: bool = False) -> dict[str, JsonValue]:
    topic = get_object_or_404(_topics(team_id, owner_id).select_related("team"), pk=topic_id)
    return _snapshots([topic], include_scouts)[0]


def stop_chat(team_id: int, owner_id: int, topic_id: UUID, thread_id: UUID) -> dict[str, JsonValue]:
    topic = get_object_or_404(_topics(team_id, owner_id), pk=topic_id, deleted=False)
    owner = User.objects.get(pk=owner_id)
    turns = topic.turns.filter(Q(message_id=thread_id) | Q(target_message_id=thread_id), finished_at=None)
    children = list(
        topic.board_runs.filter(parent_turn__in=turns, finished=False).values_list("item_id", flat=True).distinct()
    )
    for run_id in set(turns.values_list("run_id", flat=True)):
        if not stop_turn(run_id, team_id, owner):
            raise ValidationError("Could not stop this run. Try again.")
    for item_id in children:
        try:
            replication.apply_command(team_id, owner, uuid4(), topic_id, {"kind": "CancelRun", "task": str(item_id)})
        except ValidationError:
            continue
    return {"status": "stopped"}


def grants(team_id: int, owner_id: int) -> list[str]:
    return [str(pk) for pk in _topics(team_id, owner_id).filter(deleted=False).values_list("pk", flat=True)]


def files(team_id: int, owner_id: int, topic_id: UUID) -> list[str]:
    topic = get_object_or_404(_topics(team_id, owner_id), pk=topic_id, deleted=False)
    return list(
        topic.files.exclude(path__in=topic.state.get("deleted_files", {}))
        .order_by("path")
        .values_list("path", flat=True)
        .distinct()
    )


def read_file(team_id: int, owner_id: int, topic_id: UUID, path: str, revision: int | None) -> FileData:
    topic = get_object_or_404(_topics(team_id, owner_id), pk=topic_id, deleted=False)
    versions = topic.files.filter(path=path)
    if revision is not None:
        file = get_object_or_404(versions, revision=revision)
    else:
        file = versions.filter(competing_with=None).order_by("-revision").first()
        if path in topic.state.get("deleted_files", {}) or file is None:
            raise NotFound()
    return FileData(contents=bytes(file.contents), revision=file.revision, competing_with=file.competing_with)


@transaction.atomic
def upload(
    team_id: int, owner_id: int, topic_id: UUID, path: str, contents: bytes, key: UUID, base: int | None
) -> FileData:
    lock_owner(owner_id)
    topic = get_object_or_404(_topics(team_id, owner_id), pk=topic_id, deleted=False, archived=False)
    file = write_file(topic, replication.snapshot(topic)["state"], path, contents, key, base)
    return FileData(contents=bytes(file.contents), revision=file.revision, competing_with=file.competing_with)


@transaction.atomic
def write_topic_file(
    *, team: Team, user: User, task_id: UUID, topic_id: UUID, request_id: str, path: str, text: str
) -> FileData:
    topic = scouts.bound_topic(team, user, task_id, topic_id)
    if path.startswith("Routine results/"):
        raise ValidationError("Routines save files in Routine results. Choose another folder.")
    operation = uuid5(topic.pk, f"file:{request_id}:{path}")
    file = write_file(topic, replication.snapshot(topic)["state"], path, text.encode(), operation, None)
    return FileData(contents=bytes(file.contents), revision=file.revision, competing_with=file.competing_with)


def chat_models(
    team_id: int,
    owner_id: int,
    topic_id: UUID,
    update: bool,
    selected: str | None,
    billing: str | None,
    effort: str | None = None,
) -> dict[str, JsonValue]:
    topic = get_object_or_404(_topics(team_id, owner_id), pk=topic_id, deleted=False)
    plan_pin = (
        FREE_TIER_PIN_KEY
        if posthog_code_plan(Team.objects.select_related("organization").get(id=team_id)) == "free"
        else TASK_RUN_GATEWAY_PRODUCT
    )
    choices = [c for c in plan_model_choices(TASK_RUN_GATEWAY_PRODUCT, plan_pin) if c.allowed]
    if update:
        choice = next((c for c in choices if c.model == selected), None)
        if selected and choice is None:
            raise ValidationError("Select an available model.")
        if effort and (choice is None or effort not in choice.supported_efforts):
            raise ValidationError("Select a reasoning effort this model supports.")
        if billing not in (None, "posthog-gateway", "own-subscription"):
            raise ValidationError("Select PostHog credits or your ChatGPT plan.")
        if billing == "own-subscription" and (choice is None or choice.runtime_adapter != "codex"):
            raise ValidationError("Only Codex models can use your ChatGPT plan.")
        topic.chat_model = selected or ""
        topic.chat_effort = effort or ""
        topic.chat_billing = billing or ""
        topic.save(update_fields=["chat_model", "chat_effort", "chat_billing"])
    return {
        "models": [
            {
                "id": c.model,
                "name": c.label,
                "runtime": c.runtime_adapter,
                "model": c.model,
                "display_name": c.label,
                "runtime_adapter": c.runtime_adapter,
                "supported_efforts": list(c.supported_efforts),
                "cost_multiplier": c.cost_multiplier,
                "context_window": c.context_window,
                "allowed": c.allowed,
                "hogs_tools": True,
            }
            for c in choices
        ],
        "selected": topic.chat_model or None,
        "effort": topic.chat_effort or None,
        "billing": topic.chat_billing or "posthog-gateway",
    }


def topic_context(
    team_id: int, owner_id: int, topic_id: UUID, conversation: UUID | None, include_scouts: bool = False
) -> dict[str, JsonValue]:
    topic = read_topic(team_id, owner_id, topic_id, conversation)
    state = topic_snapshot(team_id, owner_id, topic_id, include_scouts)["state"]
    context = {k: state["topic"][k] for k in ("goals", "facts", "rules", "context_sources")}
    context["routines"] = [
        {key: routine[key] for key in ("id", "name", "backend", "external_id", "trigger")}
        for routine in state["topic"].get("routines", [])
    ]
    result_files = FileRevision.objects.filter(
        topic_id=topic.id, path__startswith="Routine results/", competing_with=None
    )
    deleted = state.get("deleted_files", {})
    context["routine_results"] = list(
        result_files.exclude(path__in=deleted).order_by("-id").values_list("path", flat=True)[:64]
    )
    context["files"] = list(
        FileRevision.objects.filter(topic_id=topic.id, competing_with=None)
        .exclude(path__startswith="Routine results/")
        .exclude(path__in=deleted)
        .order_by("path")
        .values_list("path", flat=True)
        .distinct()[:200]
    )
    context["scouts"] = state.get("scouts", [])
    if conversation and conversation == topic.conversation_id:
        context["github"] = repository_catalog(owner_id)
    return context
