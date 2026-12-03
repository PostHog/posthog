from typing import Any
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from rest_framework.exceptions import ValidationError

from posthog.models import Team, User

from products.hogs.backend.github import GITHUB_INSTRUCTIONS, repository_suggestion
from products.hogs.backend.models import ChatTurn, CommandReceipt, Topic
from products.hogs.backend.task_profiles import HOGS, HOGS_MCP_SCOPES, agent_instructions
from products.tasks.backend.facade import access, api, usage
from products.tasks.backend.facade.profiles import TaskProfile, TaskRunOptions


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
) -> bool:
    check_access(topic.team, owner)
    previous = topic.turns.last()
    if previous and not previous.finished_at:
        return steer and steer_turn(topic, owner, previous, message_id, text)
    prompt = text
    upgrade = topic.conversation_id is not None and api.task_has_legacy_hogs_output(
        topic.team_id, owner.pk, topic.conversation_id
    )
    if upgrade:
        history = list(topic.turns.order_by("-id").values_list("text", "reply")[:20])
        transcript = "\n".join(f"User: {question}\nAssistant: {answer}" for question, answer in reversed(history))
        prompt = f"Earlier topic conversation:\n{transcript[-32000:]}\n\n{prompt}"
    if topic.conversation_id is None or upgrade:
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
                f"Mission: {topic.mission}\n\n{prompt}"
            ),
            options=TaskRunOptions(
                model=topic.chat_model or None,
                reasoning_effort=topic.chat_effort or None,
                mcp_scopes=HOGS_MCP_SCOPES,
                output_schema={
                    "type": "object",
                    "properties": {"reply": {"type": "string"}, "suggested_repository": {"type": ["string", "null"]}},
                    "required": ["reply", "suggested_repository"],
                    "additionalProperties": False,
                },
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
        resume_id = previous.run_id
        result = api.run_task(
            topic.conversation_id,
            topic.team_id,
            owner.pk,
            validated_data={
                **({"model": topic.chat_model} if topic.chat_model else {}),
                **({"reasoning_effort": topic.chat_effort} if topic.chat_effort else {}),
                **chat_model_access(topic),
                "resume_from_run_id": str(resume_id),
                "pending_user_message": (
                    f"{agent_instructions()}\n\nYour private topic in project {topic.team_id} is {topic.pk}."
                    f"\n\n{prompt}"
                ),
                "mode": "background",
            },
        )
        if result is None or result.run_id is None:
            raise ValidationError("PostHog Tasks could not resume the conversation.")
        run_id = result.run_id
    ChatTurn.objects.create(
        topic=topic,
        message_id=message_id,
        target_message_id=target_message_id,
        text="" if target_message_id else text,
        run_id=run_id,
    )
    return True


def chat_model_access(topic: Topic) -> dict[str, str]:
    return {"codex_model_access": topic.chat_billing or "posthog-gateway"}


def steer_turn(topic: Topic, owner: User, current: ChatTurn, message_id: UUID, text: str) -> bool:
    if topic.conversation_id is None or current.target_message_id:
        return False
    try:
        delivered = api.signal_task_run_user_message(
            current.run_id,
            topic.conversation_id,
            topic.team_id,
            content=text,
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


def finish_turn(run_id: UUID, team_id: int) -> None:
    turns = list(
        ChatTurn.objects.select_related("topic")
        .filter(run_id=run_id, topic__team_id=team_id, finished_at=None)
        .order_by("id")
    )
    if not turns:
        return
    turn = turns[-1]
    steered = turns[:-1]
    run = api.get_task_run(run_id, team_id)
    if run is None or not run.is_terminal or run.task_id != turn.topic.conversation_id:
        return
    output = run.output if isinstance(run.output, dict) else {}
    reply = output.get("reply") or run.error_message or f"Run {run.status} without a reply."
    with transaction.atomic():
        User.objects.select_for_update().only("pk").get(pk=turn.topic.owner_id)
        if ChatTurn.objects.filter(pk=turn.pk, finished_at=None).update(reply=str(reply), finished_at=timezone.now()):
            ChatTurn.objects.filter(pk__in=[earlier.pk for earlier in steered], finished_at=None).update(
                finished_at=timezone.now()
            )
            topic = Topic.objects.for_team(team_id).select_for_update().get(pk=turn.topic_id)
            answered_elsewhere = {str(earlier.message_id) for earlier in steered}
            for thread in topic.state.get("threads", []):
                if thread["id"] in answered_elsewhere and not isinstance(thread.get("state"), dict):
                    thread["state"] = "Handled"
            if run.status == "cancelled":
                origin = turn.target_message_id or turn.message_id
                related = topic.turns.filter(Q(message_id=origin) | Q(target_message_id=origin))
                topic.board_runs.filter(parent_turn__in=related).update(notified=True)
                topic.child_waits.filter(turn__in=related, status="waiting").update(status="cancelled")
            topic.revision += 1
            for thread in topic.state.get("threads", []):
                if thread["id"] == str(turn.target_message_id or turn.message_id):
                    if not turn.target_message_id or not thread.get("review_version"):
                        thread["state"] = (
                            repository_suggestion(output.get("suggested_repository"), topic.state)
                            if run.status == "completed"
                            else "Handled"
                        )
                        if isinstance(thread["state"], dict):
                            thread["review_version"] = thread.get("review_version", 0) + 1
                    thread.setdefault("outcomes", []).append({"Reply": {"to": "User", "text": str(reply)}})
                    break
            topic.save(update_fields=["revision", "state"])
            CommandReceipt.objects.create(command_id=uuid4(), topic=topic, revision=topic.revision)
            if topic.board_runs.filter(parent_turn__isnull=False, notified=False).exists():
                from products.hogs.backend.tasks import reconcile_topic_tasks  # noqa: PLC0415

                transaction.on_commit(lambda: reconcile_topic_tasks.delay(team_id, str(topic.pk)), robust=True)


def run_saved(sender: Any, instance: Any, created: bool, **kwargs: Any) -> None:
    if created or not instance.is_terminal:
        return
    state = instance.state if isinstance(instance.state, dict) else {}
    if state.get("hogs_board_item") or state.get("meep_board_item"):
        from products.hogs.backend.board import finish_board  # noqa: PLC0415

        transaction.on_commit(lambda: finish_board(instance.id, instance.team_id), robust=True)
        return
    if state.get("hogs_view_id") or state.get("meep_view_id"):
        from products.hogs.backend.authoring import finish_view  # noqa: PLC0415

        transaction.on_commit(lambda: finish_view(instance.id, instance.team_id), robust=True)
        return
    # Check the durable run binding in finish_turn. The sandbox can edit run state.
    if state.get("hogs_topic_id") or state.get("meep_topic_id") or state.get("resume_from_run_id"):
        if state.get("resume_from_run_id") and instance.origin_product in (HOGS.origin_product, "meep"):
            from products.hogs.backend.board import finish_board  # noqa: PLC0415

            transaction.on_commit(lambda: finish_board(instance.id, instance.team_id), robust=True)
        transaction.on_commit(lambda: finish_turn(instance.id, instance.team_id), robust=True)
