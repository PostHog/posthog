from typing import Any
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Q
from django.db.models.query import QuerySet
from django.utils import timezone

import structlog
from rest_framework.exceptions import ValidationError

from posthog.models import Team, User

from products.hogs.backend.budget import BUDGET_USED, BudgetUsed, check_budget
from products.hogs.backend.github import GITHUB_INSTRUCTIONS, repository_suggestion
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.model_selection import resolve_run_model
from products.hogs.backend.models import ChatTurn, CommandReceipt, Topic
from products.hogs.backend.setup import (
    CHAT_OUTPUT_SCHEMA,
    SETUP_INSTRUCTIONS,
    SETUP_ON_REQUEST,
    finish_setup,
    setup_status,
)
from products.hogs.backend.task_profiles import HOGS, HOGS_MCP_SCOPES, agent_instructions, rule_instructions
from products.hogs.backend.tasks import schedule_topic_reconciliation
from products.hogs.backend.topic_domain.commands import timestamp
from products.hogs.backend.topic_domain.setup import SETUP_REASON, open_setup_thread
from products.tasks.backend.facade import access, api, usage
from products.tasks.backend.facade.contracts import TaskRunDTO
from products.tasks.backend.facade.profiles import TaskProfile, TaskRunOptions

logger = structlog.get_logger(__name__)


def check_access(team: Team, owner: User) -> None:
    if not team.organization.is_ai_data_processing_approved:
        raise ValidationError("Enable AI data processing to use topic chat.")
    if not access.get_desktop_access_decision(owner, team.organization).allowed:
        raise ValidationError("PostHog Code access is required for topic chat.")
    if usage.task_run_usage_limited(owner, team.pk):
        raise ValidationError("The project has reached its PostHog Code usage limit.")


def environment(team_id: int, profile: TaskProfile = HOGS) -> UUID:
    return api.upsert_internal_sandbox_env(
        team_id,
        profile.key.upper(),
        api.SandboxNetworkAccessLevel(profile.network.levels[0]),
        allowed_domains=list(profile.network.allowed_domains),
        include_default_domains=profile.network.include_default_domains,
    )


def start_turn(
    topic: Topic,
    owner: User,
    message_id: UUID,
    text: str,
    *,
    target_message_id: UUID | None = None,
    steer: bool = False,
    state: dict | None = None,
) -> bool:
    previous = topic.turns.last()
    if previous and not previous.finished_at:
        if str(previous.run_id) in topic.state.get("pending_chat_stops", []):
            return False
        check_access(topic.team, owner)
        return steer and steer_turn(topic, owner, previous, message_id, text)
    check_budget(topic)
    check_access(topic.team, owner)
    open_proposal = open_setup_thread(topic.state)
    first_turn = previous is None and topic.conversation_id is None
    setup_pending = topic.state.get("setup_pending", first_turn)
    setup_mode = target_message_id is None and (setup_pending or open_proposal is not None)
    setup_prompt = "".join(
        f"{part}\n\n"
        for part in (setup_status(topic.state), SETUP_INSTRUCTIONS if setup_mode else SETUP_ON_REQUEST)
        if part
    )
    if stopped := stopped_children_context(topic, previous):
        text_for_agent = f"{stopped}\n\nCurrent request:\n{text}"
    else:
        text_for_agent = text
    model, adapter, effort = resolve_run_model(topic)
    if topic.conversation_id is None:
        created = api.create_and_run_task(
            team=topic.team,
            user_id=owner.pk,
            profile=HOGS,
            title=topic.title,
            create_pr=False,
            sandbox_environment_id=str(environment(topic.team_id)),
            description=(
                f"{agent_instructions()}\n\n{GITHUB_INSTRUCTIONS}\n\nYour private topic in project {topic.team_id} is {topic.pk}. "
                "Use PostHog MCP to read the topic and research its mission. Return the answer in the reply field.\n\n"
                f"Mission: {topic.mission}\n\n{rule_instructions(topic.state)}\n\n{setup_prompt}{text_for_agent}"
            ),
            options=TaskRunOptions(
                adapter=adapter,
                model=model,
                reasoning_effort=effort,
                mcp_scopes=HOGS_MCP_SCOPES,
                output_schema=CHAT_OUTPUT_SCHEMA,
            ),
            extra_run_state={"hogs_topic_id": str(topic.pk), **chat_model_access(topic)},
        )
        if created.latest_run is None:
            raise ValidationError("PostHog Tasks did not create a run.")
        topic.conversation_id = created.task_id
        topic.save(update_fields=["conversation_id"])
        run_id = created.latest_run.id
    else:
        if previous is None:
            raise ValidationError("Start a Hogs conversation to continue chatting in this topic.")
        options = {
            "model": model,
            "runtime_adapter": adapter,
            "reasoning_effort": effort,
            **chat_model_access(topic),
            "resume_from_run_id": str(previous.run_id),
            "pending_user_message": (
                f"{agent_instructions()}\n\nYour private topic in project {topic.team_id} is {topic.pk}.\n\n"
                f"{rule_instructions(topic.state)}\n\n{setup_prompt}{text_for_agent}"
            ),
            "mode": "background",
        }
        result = api.run_task(topic.conversation_id, topic.team_id, owner.pk, validated_data=options)
        if (
            result is not None
            and result.run_id is None
            and result.error
            and result.error.detail == "Invalid resume_from_run_id"
        ):
            earlier = topic.turns.exclude(run_id=previous.run_id).order_by("-id").values_list("run_id", flat=True)
            available = set(api.list_task_run_ids(topic.conversation_id, topic.team_id))
            if resume_id := next((run_id for run_id in earlier.iterator() if run_id in available), None):
                result = api.run_task(
                    topic.conversation_id,
                    topic.team_id,
                    owner.pk,
                    validated_data={**options, "resume_from_run_id": str(resume_id)},
                )
        if result is None or result.run_id is None:
            if result is not None and result.error and result.error.detail == BUDGET_USED:
                raise BudgetUsed(BUDGET_USED)
            raise ValidationError("PostHog Tasks could not resume the conversation.")
        run_id = result.run_id
    ChatTurn.objects.create(
        topic=topic,
        message_id=message_id,
        target_message_id=target_message_id,
        text="" if target_message_id else text,
        run_id=run_id,
    )
    if setup_mode:
        active = {"run_id": str(run_id), "replaces": open_proposal["id"] if open_proposal else None}
        if state is not None:
            state["setup_run"] = active
            state.pop("setup_pending", None)
        else:
            topic.state["setup_run"] = active
            topic.state.pop("setup_pending", None)
            topic.save(update_fields=["state"])
    return True


def stopped_children_context(topic: Topic, previous: ChatTurn | None) -> str:
    if previous is None:
        return ""
    if previous.target_message_id:
        previous = topic.turns.filter(target_message_id__isnull=True).last() or previous
    tasks = {item["id"]: item["title"] for item in topic.state.get("tasks", [])}
    runs = (
        topic.board_runs.filter(parent_turn__isnull=False, cancel_requested_at__gte=previous.created_at)
        .order_by("-id")
        .values_list("item_id", flat=True)
    )
    titles = [tasks[item_id] for item_id in dict.fromkeys(map(str, runs[:20])) if item_id in tasks]
    if not titles:
        return ""
    return "The person stopped these child tasks:\n" + "\n".join(f"- {title}" for title in titles)


LEGACY_FAILURE_PREFIXES = (
    "agent_error: API Error: 402",
    "agent_error: API Error: 401",
    "LOCAL_POSTHOG_CODE_MONOREPO_ROOT is invalid",
    "Couldn't get a PostHog AI token for this run (reason: ",
    "Agent server crashed: ",
)


def run_answer(run: TaskRunDTO | None) -> str | None:
    output = run.output if run is not None and isinstance(run.output, dict) else {}
    reply = output.get("reply")
    if isinstance(reply, str) and reply.strip():
        return reply
    final = output.get("final_message")
    if run is not None and run.status == "completed" and isinstance(final, str) and final.strip():
        return final
    return None


def failed_run_text(run: TaskRunDTO | None, *, task: bool = False) -> str:
    again = "start the task again" if task else "send the message again"
    if run is None:
        return f"This run is no longer available. {again.capitalize()}."
    if run.status == "cancelled":
        return "Stopped."
    return _failure_text(run.error_message or "", (run.state or {}).get("failure_error_type"), run.status, task=task)


def plain_reply(text: str, *, task: bool = False) -> str:
    if text.startswith(LEGACY_FAILURE_PREFIXES):
        return _failure_text(text, None, "failed", task=task)
    return text


def _failure_text(error: str, kind: str | None, status: str, *, task: bool) -> str:
    again = "start the task again" if task else "send the message again"
    if "API Error: 402" in error or (kind == "GatewayTokenUnavailableError" and "model" in error):
        return f"This model is not available on your plan. Choose another model and {again}."
    if kind == "GatewayTokenUnavailableError" and "credits" in error:
        return (
            "This project has used its AI credits for this period. "
            "Raise the limit in billing settings or wait for the next period."
        )
    if "API Error: 401" in error:
        return f"The AI provider did not accept the sign-in for this run. Check your AI provider access and {again}."
    if status == "completed":
        return f"The {'task' if task else 'run'} finished without a reply. {again.capitalize()}."
    return f"The {'task' if task else 'run'} failed before it finished. {again.capitalize()}."


def chat_model_access(topic: Topic) -> dict[str, str]:
    return {"codex_model_access": topic.chat_billing or "posthog-gateway"}


def steer_turn(topic: Topic, owner: User, current: ChatTurn, message_id: UUID, text: str) -> bool:
    if topic.conversation_id is None or current.target_message_id:
        return False
    status = setup_status(topic.state)
    try:
        delivered = api.signal_task_run_user_message(
            current.run_id,
            topic.conversation_id,
            topic.team_id,
            content=f"{status}\n\nCurrent request:\n{text}" if status else text,
            artifact_ids=[],
            actor_user_id=owner.pk,
            message_id=str(message_id),
            steer=True,
        )
    except RuntimeError:
        return False
    if not delivered:
        return False
    ChatTurn.objects.create(topic=topic, message_id=message_id, text=text, run_id=current.run_id)
    return True


def _open_turns(run_id: UUID, team_id: int) -> list[ChatTurn]:
    return list(
        ChatTurn.objects.select_related("topic")
        .filter(run_id=run_id, topic__team_id=team_id, finished_at=None)
        .order_by("id")
    )


def related_turns(topic: Topic, thread_ids: set[UUID]) -> QuerySet[ChatTurn]:
    direct = Q(message_id__in=thread_ids) | Q(target_message_id__in=thread_ids)
    runs = topic.turns.filter(direct).order_by().values("run_id")
    shared = topic.turns.filter(run_id__in=runs).order_by().values("message_id")
    return topic.turns.filter(direct | Q(run_id__in=runs) | Q(target_message_id__in=shared))


def finish_turn(run_id: UUID, team_id: int) -> None:
    turns = _open_turns(run_id, team_id)
    if not turns:
        return
    run = api.get_task_run(run_id, team_id)
    if run is not None and (not run.is_terminal or run.task_id != turns[-1].topic.conversation_id):
        return
    output = run.output if run and isinstance(run.output, dict) else {}
    _close_turns(turns, team_id, run.status if run else "failed", output, run_answer(run) or failed_run_text(run))


def stop_turn(run_id: UUID, team_id: int, user: User) -> bool:
    turns = _open_turns(run_id, team_id)
    if not turns:
        return True
    from products.tasks.backend.facade import cancellation  # noqa: PLC0415

    try:
        outcome, _ = cancellation.cancel_task_run(
            run_id,
            turns[-1].topic.conversation_id,
            team_id,
            source="hogs",
            requested_by_user_id=user.pk,
            requested_by_distinct_id=user.distinct_id,
        )
    except Exception:
        logger.exception("hogs_chat_stop_delivery_failed", run_id=str(run_id), team_id=team_id)
        return False
    if outcome not in ("accepted", "not_found", "already_terminal"):
        return False
    if outcome == "already_terminal":
        finish_turn(run_id, team_id)
    if turns := _open_turns(run_id, team_id):
        _close_turns(turns, team_id, "cancelled", {}, "Stopped.")
    return True


def _close_turns(turns: list[ChatTurn], team_id: int, status: str, output: dict, reply: str) -> None:
    with transaction.atomic():
        lock_owner(turns[-1].topic.owner_id)
        turns = _open_turns(turns[-1].run_id, team_id)
        if not turns:
            return
        turn = turns[-1]
        steered = turns[:-1]
        now = timezone.now()
        topic = Topic.objects.for_team(team_id).select_for_update().get(pk=turn.topic_id)
        pending_stops = topic.state.get("pending_chat_stops", [])
        if str(turn.run_id) in pending_stops:
            pending_stops.remove(str(turn.run_id))
            if not pending_stops:
                topic.state.pop("pending_chat_stops", None)
            status, output, reply = "cancelled", {}, "Stopped."
        setup, setup_reply = finish_setup(topic, str(turn.run_id), status, output, timestamp(now))
        if setup_reply is not None:
            reply = setup_reply
        if ChatTurn.objects.filter(pk=turn.pk, finished_at=None).update(reply=reply, finished_at=now):
            ChatTurn.objects.filter(pk__in=[earlier.pk for earlier in steered], finished_at=None).update(
                finished_at=now
            )
            answered_elsewhere = {str(earlier.message_id) for earlier in steered}
            for thread in topic.state.get("threads", []):
                if thread["id"] in answered_elsewhere and not isinstance(thread.get("state"), dict):
                    thread["state"] = "Handled"
            if status == "cancelled":
                related = related_turns(topic, {t.target_message_id or t.message_id for t in turns})
                topic.board_runs.filter(parent_turn__in=related).update(notified=True)
                topic.child_waits.filter(turn__in=related, status="waiting").update(status="cancelled")
            topic.revision += 1
            for thread in topic.state.get("threads", []):
                if thread["id"] == str(turn.target_message_id or turn.message_id):
                    if not turn.target_message_id or not thread.get("review_version"):
                        thread["state"] = (
                            repository_suggestion(output.get("suggested_repository"), topic.state)
                            if status == "completed"
                            else "Handled"
                        )
                        if isinstance(thread["state"], dict):
                            thread["review_version"] = thread.get("review_version", 0) + 1
                    if setup:
                        if isinstance(thread["state"], dict) and "NeedsYou" in thread["state"]:
                            thread.setdefault("pending_questions", []).append(
                                {"summary": thread["summary"], "source": None, **thread["state"]["NeedsYou"]}
                            )
                        thread.update(
                            state={"NeedsYou": {"reason": SETUP_REASON, "suggestions": [{"Setup": setup}]}},
                            review_version=thread.get("review_version", 0) + 1,
                            unseen=True,
                        )
                    thread.setdefault("outcomes", []).append(
                        {"Reply": {"to": "User", "text": reply, "at": timestamp(now), "run": str(turn.run_id)}}
                    )
                    break
            topic.save(update_fields=["revision", "state"])
            CommandReceipt.objects.create(command_id=uuid4(), topic=topic, revision=topic.revision)
            if topic.board_runs.filter(parent_turn__isnull=False, notified=False).exists():
                transaction.on_commit(lambda: schedule_topic_reconciliation(team_id, topic.pk), robust=True)


def run_saved(sender: Any, instance: Any, created: bool, **kwargs: Any) -> None:
    if created or not instance.is_terminal:
        return
    state = instance.state if isinstance(instance.state, dict) else {}
    if state.get("hogs_board_item"):
        from products.hogs.backend.board import finish_board  # noqa: PLC0415

        transaction.on_commit(lambda: finish_board(instance.id, instance.team_id), robust=True)
        return
    # Check the durable run binding in finish_turn. The sandbox can edit run state.
    if state.get("hogs_topic_id") or state.get("resume_from_run_id"):
        if state.get("resume_from_run_id") and instance.origin_product == HOGS.origin_product:
            from products.hogs.backend.board import finish_board  # noqa: PLC0415

            transaction.on_commit(lambda: finish_board(instance.id, instance.team_id), robust=True)
        transaction.on_commit(lambda: finish_turn(instance.id, instance.team_id), robust=True)
