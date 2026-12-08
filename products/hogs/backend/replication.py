import re
import json
from hashlib import sha256
from importlib import import_module
from typing import Any
from uuid import UUID, uuid5

from django.db import transaction
from django.utils import timezone

from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request

from posthog.event_usage import report_user_action
from posthog.models import User

from products.hogs.backend.board import apply_board_action
from products.hogs.backend.budget import BudgetUsed, chat_budget_reply, weekly_limit
from products.hogs.backend.chat import notice_thread, start_turn
from products.hogs.backend.connectors import permission_connector
from products.hogs.backend.domain import transition
from products.hogs.backend.files import choose_revision
from products.hogs.backend.github import selected_repositories
from products.hogs.backend.goal_queries import goal_rhythm
from products.hogs.backend.goal_scout_runs import provision_missing_goal_scouts
from products.hogs.backend.knowledge import require_insight
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import ChatTurn, CommandReceipt, Topic
from products.hogs.backend.scouts import enforce_scout_budget, pause_scouts, remove_goal_scout
from products.hogs.backend.tasks import schedule_topic_reconciliation
from products.hogs.backend.tasks.tasks import check_topic_goals, purge_deleted_topic
from products.hogs.backend.topic_domain import commands, needs
from products.hogs.backend.topic_domain.common import error_text
from products.hogs.backend.topic_domain.inbox import conversation_notice
from products.hogs.backend.topic_domain.needs import hold_for_budget
from products.hogs.backend.topic_domain.research import MULTIPLE_PROPOSALS, open_proposals
from products.hogs.backend.topic_domain.rules import POSTHOG_ACCESS_PREFIX
from products.hogs.backend.topic_domain.threads import expect_thread, find_thread
from products.tasks.backend.facade.api import personal_repository_available


def snapshot(topic: Topic) -> dict[str, Any]:
    state = topic.state
    if "topic" not in state:
        initial = transition(
            "topic",
            None,
            {
                "id": topic.pk,
                "topic": topic.pk,
                "issued_at": topic.created_at,
                "command": {"kind": "CreateTopicWithoutSort", "name": topic.title, "mission": topic.mission},
            },
        )
        initial["topic"]["mission"] = topic.mission
        state = {**initial, **state}
    return {"revision": topic.revision, "state": state}


def _workflow_ids(state: dict[str, Any] | None) -> set[UUID]:
    ids = set()
    for routine in (state or {}).get("topic", {}).get("routines", []):
        if routine.get("backend") == "posthog":
            try:
                ids.add(UUID(routine["external_id"]))
            except (KeyError, TypeError, ValueError):
                continue
    return ids


def _reply_without_run(state: dict, message_id: UUID, text: str) -> None:
    thread = expect_thread(state, str(message_id))
    now = commands.timestamp(timezone.now())
    thread.update(state="Handled", updated_at=now, unseen=True)
    thread["outcomes"].append({"Reply": {"to": "User", "text": text, "at": now, "system": True}})


def _start_chat(topic: Topic, owner: User, state: dict, message_id: UUID, text: str, *, steer: bool = False) -> bool:
    if re.fullmatch(r"yes[.!]?", text.strip(), re.IGNORECASE) and len(open_proposals(state)) > 1:
        _reply_without_run(state, message_id, MULTIPLE_PROPOSALS)
        return True
    try:
        return start_turn(topic, owner, message_id, text, steer=steer, state=state)
    except BudgetUsed:
        _reply_without_run(state, message_id, chat_budget_reply(topic))
        hold_for_budget(state, "chat", str(message_id), timezone.now())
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
    scout_request: Request | None = None,
    agent_task_id: UUID | None = None,
    answer_message_id: UUID | None = None,
    fact_only: bool = False,
    from_need: bool = False,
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
    receipt = (
        CommandReceipt.objects.for_team(topic.team_id).filter(topic=topic, command_id=command_id).first()
        if topic
        else None
    )
    if receipt:
        if receipt.fingerprint not in (None, fingerprint):
            raise ValidationError("This request ID already names a different change. Use a new request ID.")
        return {"status": "applied", "id": command_id, "topic": topic_id, "revision": receipt.revision}

    kind = command["kind"]
    if kind == "SetPermission":
        command["by_agent"] = agent_task_id is not None
    if agent_task_id is not None:
        rule = (
            command["rule"]
            if kind == "AddRule"
            else (
                (topic.state.get("removed_rules", {}).get(command["rule"]) or [None, None, {}])[2]
                if kind == "RestoreRule" and topic is not None
                else {}
            )
        )
        if kind == "SetPostHogChanges" or any(
            action.startswith(POSTHOG_ACCESS_PREFIX) for action in rule.get("effect", {}).values()
        ):
            raise PermissionDenied("The person decides which PostHog changes to allow.")
    if kind in {"ResolveNeed", "DeferNeed", "WithdrawNeed", "StopWork"} or (kind == "Chat" and command.get("need_id")):
        if topic is None or topic.deleted:
            raise ValidationError("This Hog is unavailable.")
        need_actions = import_module("products.hogs.backend.need_actions")
        if topic.archived:
            if command.get("need_id") and (closed := need_actions.closed_result(topic, command_id, command["need_id"])):
                return closed
            raise ValidationError("This Hog is unavailable.")
        if kind == "StopWork":
            return need_actions.stop_work(topic, command_id, fingerprint, command.get("task"))
        return need_actions.resolve(
            topic,
            command_id,
            fingerprint,
            command,
            agent=agent_task_id is not None,
            request=scout_request,
            answer_message_id=answer_message_id,
        )

    previous_state = snapshot(topic)["state"] if topic else None
    legacy_need_id = legacy_option = None
    if (
        topic
        and previous_state
        and not from_need
        and kind in {"Answer", "Approve", "DeclineFollowUp", "SendBack", "ApproveProposal", "DeclineProposal"}
    ):
        need_actions = import_module("products.hogs.backend.need_actions")
        legacy_need_id, legacy_option = need_actions.legacy_answer(previous_state, command)
        if legacy_need_id and (closed := need_actions.closed_result(topic, command_id, legacy_need_id)):
            return closed
    previous_limit = weekly_limit(topic) if topic else None
    insight = None
    if topic and not topic.deleted and not topic.archived:
        assert previous_state is not None
        if command["kind"] in {"AddGoal", "EditGoal", "SetGoalInsight"}:
            short_id = command["insight_short_id"]
            insight = {
                "insight": require_insight(topic.team, owner, short_id),
                **goal_rhythm(topic.team, owner, short_id),
            }
            if command["kind"] == "AddGoal" and (period := command.get("period")):
                insight.update(rhythm={"period": period, "source": "person"}, rhythm_pending=False)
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
    )
    if legacy_need_id and legacy_option and (thread := find_thread(state, legacy_need_id)):
        message = state["activity"][-1]["text"]
        needs.close(thread, commands.timestamp(timezone.now()), {"option": legacy_option, "message": message})
    if kind == "SetPermission" and command["key"].startswith("connector:"):
        if topic is None:
            raise ValidationError("This Hog is unavailable.")
        service_name = permission_connector(topic, command["key"], command["value"], state)
        state["activity"][-1]["text"] = f"{service_name}: {command['value']}"
    if agent_task_id and topic and previous_state and len(state["activity"]) > len(previous_state["activity"]):
        notice = state["activity"][-1]
        notice["actor"] = "Agent"
        thread_id = notice_thread(topic, agent_task_id)
        conversation_notice(
            state, str(command_id), thread_id, notice["text"], notice["at"], change=notice.get("change")
        )
        if agent_task_id == topic.conversation_id and thread_id:
            turn = topic.turns.filter(finished_at=None).last()
            if turn:
                thread = expect_thread(state, thread_id)
                if kind == "AddRule":
                    thread.setdefault("setup_rules", []).append(command["rule"]["id"])
                if kind == "SetPermission":
                    thread.setdefault("setup_rules", []).append(str(command_id))
                if kind == "AddGoal":
                    thread.setdefault("setup_goals", []).append(state["topic"]["goals"][-1]["id"])
                if kind == "AddFact" and fact_only:
                    thread["fact_ack_run"] = str(turn.run_id)
    title = state["topic"]["name"]
    if not state["deleted"] and (not title.strip() or len(title) > 255):
        raise ValidationError("Enter a Hog name of up to 255 characters.")
    created = topic is None
    previous_repositories = set(selected_repositories(topic.state)) if topic else set()
    if topic is None:
        if Topic.objects.unscoped().filter(pk=topic_id).exists():
            raise ValidationError("This Hog is unavailable.")
        topic = Topic(id=topic_id, team_id=team_id, owner=owner)
    else:
        for repository in set(selected_repositories(state)) - previous_repositories:
            if not personal_repository_available(owner.pk, repository):
                raise ValidationError("Reconnect GitHub or choose a repository you can access.")
        if command["kind"] in {"DeleteTopic", "ArchiveTopic"}:
            pause_scouts(topic, state)
        state = apply_board_action(
            topic, state, command, delegated_parent=delegated_parent, clone=clone, person_started=agent_task_id is None
        )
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
    if kind == "DeleteTopic":
        state["task_purge_pending"] = True
    topic.state = state
    topic.save(force_insert=topic._state.adding)
    if created and command["kind"] == "CreateTopic" and command["mission"].strip():
        first_message = command["mission"]
        # Provisioning is part of the accepted command and therefore shares its replay identity.
        message_id = uuid5(command_id, "mission")
        initial = {
            "kind": "Chat",
            "message_id": str(message_id),
            "task_id": str(uuid5(command_id, "setup-task")),
            "text": first_message,
        }
        state = transition(
            "topic", state, {"topic": topic_id, "id": message_id, "issued_at": timezone.now(), "command": initial}
        )
        try:
            with transaction.atomic():
                _start_chat(topic, owner, state, message_id, first_message)
        except ValidationError as error:
            _reply_without_run(state, message_id, error_text(error))
        topic.state = state
        topic.save(update_fields=["state"])
    CommandReceipt.objects.for_team(topic.team_id).create(
        team_id=topic.team_id, command_id=command_id, topic=topic, revision=topic.revision, fingerprint=fingerprint
    )
    if command["kind"] == "SetBudget" and previous_limit is not None:
        limit = weekly_limit(topic)
        if limit is None or limit > previous_limit:
            transaction.on_commit(lambda: enforce_scout_budget(topic), robust=True)
            if topic.state.get("budget_wait"):
                transaction.on_commit(lambda: schedule_topic_reconciliation(team_id, topic.pk), robust=True)
    if kind == "DeleteTopic":
        transaction.on_commit(lambda: purge_deleted_topic(team_id, topic_id), robust=True)
    if kind in {"SetRoutine", "DeleteTopic"} and (unlinked := _workflow_ids(previous_state) - _workflow_ids(state)):
        routine_results = import_module("products.hogs.backend.routine_results")
        project_id = topic.team.parent_team_id or topic.team_id
        for workflow_id in sorted(unlinked):
            routine_results.disable_unbound_step_results(project_id, workflow_id)
    if command["kind"] == "RemoveGoal":
        transaction.on_commit(lambda: remove_goal_scout(team_id, owner.pk, topic_id, command["goal"]), robust=True)
    if scout_request is not None and kind in {"AddGoal", "EditGoal", "SetGoalRhythm"}:
        transaction.on_commit(lambda: provision_missing_goal_scouts(topic, scout_request), robust=True)
    if kind == "AddGoal":
        transaction.on_commit(lambda: check_topic_goals.delay(team_id, owner.pk, str(topic_id)), robust=True)
    return {"status": "applied", "id": command_id, "topic": topic_id, "revision": topic.revision}
