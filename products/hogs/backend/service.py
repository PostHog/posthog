from uuid import UUID, uuid4

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Max, Q, QuerySet
from django.shortcuts import get_object_or_404

from pydantic import JsonValue
from rest_framework.exceptions import NotFound, ValidationError

from posthog.models import Team, User

from products.hogs.backend import replication, scouts
from products.hogs.backend.board import finish_board
from products.hogs.backend.chat import finish_turn
from products.hogs.backend.facade.contracts import FileData, TopicDetails
from products.hogs.backend.files import write_file
from products.hogs.backend.github import repository_catalog
from products.hogs.backend.models import BoardRun, ChatTurn, CommandReceipt, DeletionReceipt, FileRevision, Topic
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


def list_topics(team_id: int, owner_id: int, conversation: UUID | None) -> list[TopicDetails]:
    topics = _topics(team_id, owner_id).filter(archived=False, deleted=False)
    if conversation is not None:
        topics = topics.filter(Q(conversation_id=conversation) | Q(board_runs__task_id=conversation)).distinct()
    return [_details(t) for t in topics]


def read_topic(team_id: int, owner_id: int, topic_id: UUID, conversation: UUID | None) -> TopicDetails:
    topics = _topics(team_id, owner_id).filter(archived=False, deleted=False)
    if conversation is not None:
        topics = topics.filter(Q(conversation_id=conversation) | Q(board_runs__task_id=conversation)).distinct()
    return _details(get_object_or_404(topics, pk=topic_id))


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
) -> dict[str, JsonValue]:
    return replication.apply_command(team_id, User.objects.get(pk=owner_id), command_id, topic_id, body, steer=steer)


def changes(team_id: int, owner_id: int, after: int, include_scouts: bool = False) -> dict[str, JsonValue]:
    topics = _topics(team_id, owner_id)
    if include_scouts and cache.add(f"hogs:scouts:{team_id}:{owner_id}", 1, timeout=60):
        scouts.reconcile_scouts(team_id, owner_id)
    if cache.add(f"hogs:reconcile:{team_id}:{owner_id}", 1, timeout=60):
        for run_id in BoardRun.objects.filter(topic__in=topics, finished=False).values_list("run_id", flat=True):
            finish_board(run_id, team_id)
        for run_id in ChatTurn.objects.filter(topic__in=topics, finished_at=None).values_list("run_id", flat=True):
            finish_turn(run_id, team_id)
    entries = list(
        CommandReceipt.objects.filter(topic__in=topics, pk__gt=after).order_by("pk").values_list("pk", "topic_id")[:65]
    )
    page = entries[:64]
    return {
        "topics": [
            _snapshot(t, include_scouts) for t in topics.filter(pk__in=[i for _, i in page]).select_related("team")
        ],
        "cursor": page[-1][0] if page else after,
        "more": len(entries) > 64,
    }


def _snapshot(topic: Topic, include_scouts: bool) -> dict[str, JsonValue]:
    snapshot = replication.snapshot(topic)
    if topic.scout_digest:
        # The Signals projection is read-only; it never enters the replicated command state.
        snapshot["state"] = {**snapshot["state"], "scouts": scouts.linked_scouts(topic) if include_scouts else []}
    return snapshot


def topic_snapshot(team_id: int, owner_id: int, topic_id: UUID, include_scouts: bool = False) -> dict[str, JsonValue]:
    return _snapshot(get_object_or_404(_topics(team_id, owner_id).select_related("team"), pk=topic_id), include_scouts)


def grants(team_id: int, owner_id: int) -> list[str]:
    return [str(pk) for pk in _topics(team_id, owner_id).filter(deleted=False).values_list("pk", flat=True)]


@transaction.atomic
def acknowledge(team_id: int, owner_id: int, replica: UUID, revisions: dict[UUID, int]) -> None:
    for pk, revision in revisions.items():
        topic = get_object_or_404(_topics(team_id, owner_id), pk=pk, deleted=True, revision=revision)
        DeletionReceipt.objects.get_or_create(topic=topic, replica=replica, defaults={"revision": revision})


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
    User.objects.select_for_update().only("pk").get(pk=owner_id)
    topic = get_object_or_404(_topics(team_id, owner_id), pk=topic_id, deleted=False, archived=False)
    file = write_file(topic, replication.snapshot(topic)["state"], path, contents, key, base)
    return FileData(contents=bytes(file.contents), revision=file.revision, competing_with=file.competing_with)


def chat_models(
    team_id: int,
    owner_id: int,
    topic_id: UUID,
    update: bool,
    selected: str | None,
    billing: str | None,
    effort: str | None = None,
    *,
    protocol_name: str = "hogs",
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
                f"{protocol_name}_tools": True,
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
    context["scouts"] = state.get("scouts", [])
    if conversation and conversation == topic.conversation_id:
        context["github"] = repository_catalog(owner_id)
    return context
