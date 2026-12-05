import json
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid5

from django.db import transaction
from django.utils import timezone

from rest_framework.exceptions import ValidationError
from rest_framework.request import Request

from posthog.event_usage import report_user_action
from posthog.models import User

from products.hogs.backend.board import apply_board_action
from products.hogs.backend.budget import BudgetUsed, chat_budget_reply
from products.hogs.backend.chat import start_turn
from products.hogs.backend.domain import transition
from products.hogs.backend.files import choose_revision
from products.hogs.backend.github import selected_repositories
from products.hogs.backend.knowledge import require_insight, resolve_source
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import ChatTurn, CommandReceipt, Topic
from products.hogs.backend.scouts import create_approved_scouts, pause_scouts, validate_scout_creator
from products.hogs.backend.setup import topic_scout_names
from products.hogs.backend.topic_domain import commands
from products.hogs.backend.topic_domain.common import error_text
from products.hogs.backend.topic_domain.setup import new_setup_items, selected_setup
from products.tasks.backend.facade.api import personal_repository_available


def snapshot(topic: Topic) -> dict[str, Any]:
    state = topic.state or transition(
        "topic",
        None,
        {
            "id": topic.pk,
            "topic": topic.pk,
            "issued_at": topic.created_at,
            "command": {"kind": "CreateTopicWithoutSort", "name": topic.title, "mission": topic.mission},
        },
    )
    if not topic.state:
        state["topic"]["budget"] = {"weekly_usd": None}
    return {"revision": topic.revision, "state": state}


def _reply_without_run(state: dict, message_id: UUID, text: str) -> None:
    thread = next(t for t in state["threads"] if t["id"] == str(message_id))
    now = commands.timestamp(timezone.now())
    thread.update(state="Handled", updated_at=now, unseen=True)
    thread["outcomes"].append({"Reply": {"to": "User", "text": text, "at": now, "system": True}})


def _start_chat(topic: Topic, owner: User, state: dict, message_id: UUID, text: str, *, steer: bool = False) -> bool:
    try:
        return start_turn(topic, owner, message_id, text, steer=steer, state=state)
    except BudgetUsed:
        _reply_without_run(state, message_id, chat_budget_reply(topic))
        return True


@transaction.atomic
def apply_command(
    team_id: int,
    owner: User,
    command_id: UUID,
    topic_id: UUID,
    command: dict[str, Any],
    *,
    delegated_parent: ChatTurn | None = None,
    clone: tuple[str, ...] = (),
    steer: bool = False,
    verify_replay: bool = True,
    setup_request: Request | None = None,
) -> dict[str, Any]:
    lock_owner(owner.pk)
    topic = Topic.objects.for_team(team_id).filter(owner=owner, pk=topic_id).first()
    command = commands.command(command)
    fingerprint = "internal"
    if verify_replay:
        fingerprint = sha256(
            json.dumps(
                [command, str(delegated_parent.run_id) if delegated_parent else None, clone, steer],
                sort_keys=True,
            ).encode()
        ).hexdigest()
    receipt = CommandReceipt.objects.filter(topic=topic, command_id=command_id).first() if topic else None
    if receipt:
        if receipt.fingerprint not in (None, fingerprint):
            raise ValidationError("This request ID already names a different change. Use a new request ID.")
        return {"status": "applied", "id": command_id, "topic": topic_id, "revision": receipt.revision}

    previous_state = snapshot(topic)["state"] if topic else None
    insight = None
    scouts = []
    scout_names: set[str] = set()
    if topic and not topic.deleted and not topic.archived:
        assert previous_state is not None
        if command["kind"] in {"AddGoal", "SetGoalInsight"}:
            insight = require_insight(topic.team, owner, command["insight_short_id"])
        if command["kind"] == "ApproveSetup":
            selected = selected_setup(previous_state, command)
            if selected["scouts"]:
                scout_names = topic_scout_names(topic)
            items = new_setup_items(previous_state["topic"], selected, scout_names)
            for goal in items["goals"]:
                require_insight(topic.team, owner, goal["insight"]["short_id"])
            for source in items["sources"]:
                if resolve_source(topic.team, owner, source["kind"], source["key"]) is None:
                    raise ValidationError("A source is no longer available. Ask the Hog to update the setup.")
            scouts = items["scouts"]
            if scouts:
                if setup_request is None:
                    raise ValidationError("You need permission to create scouts. Uncheck the scouts to continue.")
                validate_scout_creator(topic)
    state = transition(
        "topic",
        previous_state,
        {
            "id": command_id,
            "topic": topic_id,
            "issued_at": timezone.now(),
            "command": command,
        },
        goal_insight=insight,
        setup_scout_names=scout_names,
    )
    title = state["topic"]["name"]
    if not state["deleted"] and (not title.strip() or len(title) > 255):
        raise ValidationError("Enter a Hog name of up to 255 characters.")
    created = topic is None
    previous_repositories = set(selected_repositories(topic.state)) if topic else set()
    if topic is None:
        if Topic.objects.unscoped().filter(pk=topic_id).exists():
            raise ValidationError("Topic unavailable.")
        topic = Topic(id=topic_id, team_id=team_id, owner=owner)
    else:
        for repository in set(selected_repositories(state)) - previous_repositories:
            if not personal_repository_available(owner.pk, repository):
                raise ValidationError("Reconnect GitHub or choose a repository you can access.")
        if command["kind"] in {"DeleteTopic", "ArchiveTopic"}:
            pause_scouts(topic)
        state = apply_board_action(topic, state, command, delegated_parent=delegated_parent, clone=clone)
        if command.get("kind") == "Answer":
            choose_revision(topic, state, command, command_id)
        if command.get("kind") == "Chat":
            text = command["text"]
            if not text.strip() or len(text) > 32000:
                raise ValidationError("Send a message between 1 and 32000 characters.")
            if not _start_chat(topic, owner, state, UUID(command["message_id"]), text, steer=steer):
                return {"status": "retry", "id": command_id, "reason": "Waiting for the current turn."}
        topic.revision += 1
    repositories = set(selected_repositories(state))
    if repositories != previous_repositories:
        transaction.on_commit(
            lambda: report_user_action(
                owner,
                "hogs topic repository changed",
                {"automatic": created, "attached": bool(repositories), "repositories": len(repositories)},
                team=topic.team,
            ),
            robust=True,
        )
    topic.title = title
    topic.mission = state["topic"]["mission"]
    topic.archived = state["archived"]
    topic.deleted = state["deleted"]
    topic.state = state
    topic.save(force_insert=topic._state.adding)
    if created and command["kind"] == "CreateTopic" and topic.mission.strip():
        # Provisioning is part of the accepted command and therefore shares its replay identity.
        message_id = uuid5(command_id, "mission")
        initial = {
            "kind": "Chat",
            "message_id": str(message_id),
            "task_id": str(uuid5(command_id, "setup-task")),
            "text": topic.mission,
        }
        state = transition(
            "topic", state, {"topic": topic_id, "id": message_id, "issued_at": timezone.now(), "command": initial}
        )
        try:
            with transaction.atomic():
                _start_chat(topic, owner, state, message_id, topic.mission)
        except ValidationError as error:
            _reply_without_run(state, message_id, error_text(error))
        topic.state = state
        topic.save(update_fields=["state"])
    CommandReceipt.objects.create(command_id=command_id, topic=topic, revision=topic.revision, fingerprint=fingerprint)
    if scouts and setup_request is not None:
        transaction.on_commit(
            lambda: create_approved_scouts(team_id, owner.pk, topic_id, command["thread"], scouts, setup_request),
            robust=True,
        )
    return {"status": "applied", "id": command_id, "topic": topic_id, "revision": topic.revision}
