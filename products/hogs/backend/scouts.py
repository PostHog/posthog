import re
import json
import hashlib
from calendar import day_name
from collections import defaultdict
from importlib import import_module
from typing import Any
from uuid import UUID, uuid4, uuid5

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request

from posthog.models import Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.hogs.backend.budget import check_budget, invalidate_spend, week_spend, weekly_limit
from products.hogs.backend.chat import notice_thread
from products.hogs.backend.connectors import watch_server_ids
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import CommandReceipt, Topic
from products.hogs.backend.scout_registry import SOURCE, is_goal_scout, owned_scouts, scout_team_id, sync_registry
from products.hogs.backend.topic_domain.commands import timestamp
from products.hogs.backend.topic_domain.inbox import conversation_notice
from products.hogs.backend.topic_domain.threads import expect_thread
from products.signals.backend.facade import api as signals
from products.tasks.backend.facade.api import task_control_runtime_and_origin


def linked_scouts(topic: Topic, rows: list[signals.SourceScout] | None = None) -> list[dict[str, Any]]:
    team_id = scout_team_id(topic)
    if rows is None:
        rows = owned_scouts(topic)
    if not rows:
        return []
    reports: defaultdict[str, list[dict[str, str]]] = defaultdict(list)
    # Signals excludes deleted and suppressed reports, and only accepts runs that actually authored the report.
    for report in signals.scout_reports_for_source(team_id, SOURCE, str(topic.pk)):
        reports[report.skill_name].append(
            {
                "id": report.report_id,
                "title": report.title,
                "summary": report.summary,
                "filed_at": report.filed_at.isoformat(),
            }
        )
    return [
        {
            "id": row.config_id,
            "skill_name": row.skill_name,
            "name": row.display_name or row.skill_name,
            "enabled": row.enabled,
            "reports": reports[row.skill_name],
        }
        for row in rows
    ]


def _announce(topic: Topic, rows: list[dict[str, Any]]) -> None:
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest() if rows else None
    if topic.scout_digest == digest:
        return
    topic.scout_digest = digest
    topic.revision += 1
    topic.save(update_fields=["scout_digest", "revision"])
    CommandReceipt.objects.for_team(topic.team_id).create(
        team_id=topic.team_id, topic=topic, revision=topic.revision, command_id=uuid4()
    )


@transaction.atomic
def reconcile_scouts(team_id: int, owner_id: int) -> None:
    # Only topics that have created scouts need to inspect Signals. The caller already limits polling frequency.
    topics = (
        Topic.objects.for_team(team_id)
        .filter(owner_id=owner_id, archived=False, deleted=False)
        .filter(Q(scout_digest__isnull=False) | Q(state__has_key="scout_registry"))
    )
    if not topics.exists():
        return
    # Every producer assigns receipts under the same owner lock. Otherwise a device can pass a still-uncommitted
    # receipt while consuming a newer one from another topic.
    lock_owner(owner_id)
    for topic in topics.select_for_update(of=("self",)).select_related("team").order_by("pk"):
        _reconcile_reports(topic, owned_scouts(topic))


@transaction.atomic
def reconcile_watch_reports(team_id: int, topic_id: UUID) -> None:
    topic = Topic.objects.for_team(team_id).filter(pk=topic_id, archived=False, deleted=False).first()
    if topic is None:
        return
    lock_owner(topic.owner_id)
    topic.refresh_from_db()
    if topic.archived or topic.deleted:
        return
    owned = owned_scouts(topic)
    if any(not is_goal_scout(row.skill_name) for row in owned):
        _reconcile_reports(topic, owned)
        import_module("products.hogs.backend.report_turns").drain(topic)


def _reconcile_reports(topic: Topic, owned: list[signals.SourceScout]) -> None:
    _sync_ownership(topic, owned)
    rows = linked_scouts(topic, owned)
    _announce(topic, rows)
    _open_reports(topic, rows)


def _open_reports(topic: Topic, rows: list[dict[str, Any]]) -> None:
    from products.hogs.backend.replication import apply_command  # noqa: PLC0415

    watch_reports = []
    for row in rows:
        for report in row["reports"]:
            thread_id = str(uuid5(topic.pk, f"report-thread:{report['id']}"))
            url = f"{settings.SITE_URL}/project/{topic.team_id}/inbox/{report['id']}"
            free_form = not is_goal_scout(row["skill_name"])
            # The same finding always gets the same command ID, so a repeat is a replay and opens nothing.
            apply_command(
                topic.team_id,
                topic.owner,
                uuid5(topic.pk, f"report-command:{report['id']}"),
                topic.pk,
                {
                    "kind": "ReceiveReport",
                    "thread": thread_id,
                    "message": str(uuid5(topic.pk, f"report-message:{report['id']}")),
                    "report_id": str(report["id"]),
                    "title": report["title"],
                    "summary": report["summary"] or report["title"],
                    "url": url,
                    "at": report["filed_at"],
                    "chat": free_form,
                },
                verify_replay=False,
            )
            if free_form:
                watch_reports.append((thread_id, report, url))
    if any(not is_goal_scout(row["skill_name"]) for row in rows):
        topic.refresh_from_db()
        import_module("products.hogs.backend.report_turns").admit(topic, watch_reports)


def _sync_ownership(topic: Topic, scouts: list[signals.SourceScout]) -> None:
    if sync_registry(topic, scouts):
        topic.save_internal_state()
        invalidate_spend(topic)


@transaction.atomic
def enforce_scout_budget(topic: Topic) -> None:
    lock_owner(topic.owner_id)
    topic.refresh_from_db()
    scouts = owned_scouts(topic)
    _sync_ownership(topic, scouts)
    if topic.archived or topic.deleted:
        return
    free_form = [scout for scout in scouts if not is_goal_scout(scout.skill_name)]
    if not free_form:
        return
    limit = weekly_limit(topic)
    registry = topic.state["scout_registry"]
    if limit is None and not any(registry[scout.skill_name]["budget_paused"] for scout in free_form):
        return
    spend = week_spend(topic)
    used = limit is not None and spend.spent_usd >= limit
    week = spend.week_start.isoformat()
    changed = False
    for scout in free_form:
        entry = registry[scout.skill_name]
        pause = entry["budget_paused"]
        if used and scout.enabled:
            if signals.update_scout_for_source(scout_team_id(topic), SOURCE, scout.config_id, enabled=False):
                entry["budget_paused"] = {"week": week, "limit": limit}
                changed = True
        elif pause and (
            scout.enabled or (not used and (pause["week"] != week or limit is None or limit > pause["limit"]))
        ):
            if scout.enabled or signals.update_scout_for_source(
                scout_team_id(topic), SOURCE, scout.config_id, enabled=True
            ):
                entry["budget_paused"] = None
                changed = True
    if changed:
        topic.save_internal_state()
        _announce(topic, linked_scouts(topic))


def pause_scouts(topic: Topic, state: dict) -> None:
    for entry in state.get("scout_registry", {}).values():
        entry["budget_paused"] = None
    for row in owned_scouts(topic):
        if row.enabled:
            signals.update_scout_for_source(scout_team_id(topic), SOURCE, row.config_id, enabled=False)


def _scout_topic(team: Team, user: User, task_id: UUID | None, topic_id: UUID) -> Topic:
    if not authorization.check(
        resource=Resource(type=ResourceType.SIGNAL_SCOUT, project_id=team.parent_team_id or team.pk),
        action=Action.EDIT,
        subject=Subject(user_id=user.pk),
    ):
        raise PermissionDenied("You need scout editor access to manage this check.")
    if task_id is not None:
        return bound_topic(team, user, task_id, topic_id)
    lock_owner(user.pk)
    return get_object_or_404(
        Topic.objects.for_team(team.pk), owner_id=user.pk, pk=topic_id, archived=False, deleted=False
    )


def bound_topic(team: Team, user: User, task_id: UUID, topic_id: UUID) -> Topic:
    task = task_control_runtime_and_origin(task_id, team.pk, user.pk)
    if task is None or task.origin_product != SOURCE:
        raise PermissionDenied("Start a task in this Hog to make this change.")
    lock_owner(user.pk)
    topic = get_object_or_404(
        Topic.objects.for_team(team.pk).select_for_update(),
        owner_id=user.pk,
        pk=topic_id,
        archived=False,
        deleted=False,
    )
    if not (
        (topic.conversation_id == task_id and topic.turns.exists()) or topic.board_runs.filter(task_id=task_id).exists()
    ):
        raise PermissionDenied("This task can't make changes here.")
    return topic


@transaction.atomic
def create_topic_scout(
    *,
    team: Team,
    user: User,
    task_id: UUID,
    topic_id: UUID,
    name: str,
    instructions: str,
    cron: str | None,
    request: Request,
    insight_short_id: str | None = None,
    connector_server_ids: tuple[str, ...] = (),
) -> tuple[dict[str, str | bool], bool]:
    topic = _scout_topic(team, user, task_id, topic_id)
    references = f"{name}\n{instructions}"
    for goal in topic.state.get("topic", {}).get("goals", []):
        insight = goal["insight"]
        short_id = insight["short_id"]
        title = insight["name"]
        if (
            insight_short_id == short_id
            or re.search(rf"\b{re.escape(short_id)}\b", references)
            or (title and re.search(rf"(?<!\w){re.escape(title)}(?!\w)", references, re.I))
        ):
            raise ValidationError("This Hog already checks that insight as a goal.")
    servers = watch_server_ids(topic, connector_server_ids)
    revision = topic.revision
    scout, created, interval = _create_scout(topic, name, instructions, cron, request, servers)
    turn = topic.turns.filter(finished_at=None).last() if task_id == topic.conversation_id else None
    if scout["enabled"] and turn and (thread_id := notice_thread(topic, task_id)):
        thread = expect_thread(topic.state, thread_id)
        cadence = _watch_cadence(cron, interval)
        subject = " ".join(name.split()).rstrip(".")
        confirmation = {
            "watch_created_run": str(turn.run_id),
            "watch_subject": subject,
            "watch_confirmation": f"I've set it up.\nWhat I'll cover: {subject}\n{cadence}",
        }
        changed = any(thread.get(key) != value for key, value in confirmation.items())
        thread.update(confirmation)
        if changed and topic.revision == revision:
            topic.save_and_publish()
        else:
            topic.save_internal_state()
    elif created:
        _scout_notice(topic, task_id, "I've set it up.")
    return scout, created


def _watch_cadence(cron: str | None, interval: int) -> str:
    if not cron:
        if interval == 1440:
            return "I'll check every day."
        if interval % 1440 == 0:
            return f"I'll check every {interval // 1440} days."
        if interval % 60 == 0:
            hours = interval // 60
            return "I'll check every hour." if hours == 1 else f"I'll check every {hours} hours."
        return f"I'll check every {interval} minutes."
    minute, hour, day, month, weekday = cron.split()
    if minute.isdigit() and hour.isdigit() and day == month == "*":
        hour_number = int(hour)
        clock = f"{hour_number % 12 or 12}:{int(minute):02d} {'am' if hour_number < 12 else 'pm'}"
        if weekday == "*":
            return f"I'll check every day at {clock}."
        if weekday == "1-5":
            return f"I'll check every weekday at {clock}."
        if weekday.isdigit():
            return f"I'll check every {day_name[(int(weekday) - 1) % 7]} at {clock}."
    return "I'll check on the schedule you asked for."


def _scout_notice(topic: Topic, task_id: UUID, text: str) -> None:
    key = uuid4()
    conversation_notice(topic.state, str(key), notice_thread(topic, task_id), text, timestamp(timezone.now()))
    topic.save_and_publish(command_id=key)


def _create_scout(
    topic: Topic, name: str, instructions: str, cron: str | None, request: Request, server_ids: list[str]
) -> tuple[dict[str, str | bool], bool, int]:
    team = topic.team
    canonical_team = team.parent_team or team
    if canonical_team.organization.is_ai_data_processing_approved is not True:
        raise PermissionDenied("Enable AI data processing for this project to run scouts.")
    # Tool retries (including a resumed turn) keep one scout, even if the user renamed or paused it in Signals.
    identity = uuid5(
        topic.pk, json.dumps([name, instructions, cron, server_ids] if server_ids else [name, instructions, cron])
    )
    skill_name = f"hogs-scout-{identity.hex}"
    lock_owner(topic.owner_id)
    rows = signals.scouts_for_source(canonical_team.id, SOURCE, str(topic.pk))
    _sync_ownership(topic, rows)
    free_form = [row for row in rows if not is_goal_scout(row.skill_name)]
    existing = next((row for row in free_form if row.skill_name == skill_name), None)
    if existing:
        summary = {
            "id": existing.config_id,
            "skill_name": existing.skill_name,
            "name": existing.display_name or name,
            "enabled": existing.enabled,
        }
        return summary, False, topic.state["scout_registry"][skill_name].get("interval_minutes", 1440)
    if len(free_form) >= 2:
        raise ValidationError("A Hog can have up to two free-form Scouts.")
    check_budget(topic)
    result = signals.create_scout_for_source(
        team=canonical_team,
        user=topic.owner,
        name=skill_name,
        display_name=name,
        description=name,
        body=(
            f"{instructions}\n\nFollow the reporting cadence above. File each report with evidence using the native "
            "Scout report channel so it appears in the conversation. If no reporting cadence is specified, only report "
            "material findings."
        ),
        files=[],
        config_options={
            "emit": True,
            "mcp_gateway_server_ids": server_ids,
            **({"run_cron_schedule": cron} if cron else {}),
        },
        request=request,
        serializer_context={"project_id": team.project_id, "team": canonical_team, "request": request},
        source_product=SOURCE,
        source_id=str(topic.pk),
    )
    rows = owned_scouts(topic)
    _sync_ownership(topic, rows)
    interval = getattr(result.config, "run_interval_minutes", 1440)
    topic.state["scout_registry"][skill_name]["interval_minutes"] = interval
    new_cutoff = "report_reactions_since" not in topic.state
    if new_cutoff:
        topic.state["report_reactions_since"] = timezone.now().isoformat()
    topic.save_internal_state()
    revision = topic.revision
    _announce(topic, linked_scouts(topic, rows))
    if new_cutoff and topic.revision == revision:
        topic.save_and_publish(state_changed=False)
    return (
        {
            "id": str(result.config.id),
            "skill_name": result.config.skill_name,
            "name": result.config.display_name,
            "enabled": result.config.enabled,
        },
        result.created,
        interval,
    )


@transaction.atomic
def set_topic_scout_enabled(
    *,
    team: Team,
    user: User,
    task_id: UUID | None,
    topic_id: UUID,
    scout_id: UUID,
    enabled: bool,
    request: Request,
) -> dict[str, str | bool]:
    topic = _scout_topic(team, user, task_id, topic_id)
    canonical_team = team.parent_team or team
    if enabled and canonical_team.organization.is_ai_data_processing_approved is not True:
        raise PermissionDenied("Enable AI data processing for this project to run scouts.")
    if enabled:
        check_budget(topic)
    previous = next((row for row in owned_scouts(topic) if row.config_id == str(scout_id)), None) if task_id else None
    scout = signals.set_source_scout_enabled(
        team=canonical_team,
        user=user,
        source_product=SOURCE,
        source_id=str(topic.pk),
        config_id=scout_id,
        enabled=enabled,
        request=request,
    )
    if scout is None:
        raise NotFound("I couldn't find this check.")
    _sync_ownership(topic, owned_scouts(topic))
    entry = topic.state.get("scout_registry", {}).get(scout.skill_name)
    budget_paused = bool(entry and entry["budget_paused"])
    if entry and entry["budget_paused"]:
        entry["budget_paused"] = None
        topic.save_internal_state()
    _announce(topic, linked_scouts(topic))
    if task_id and previous and (previous.enabled != scout.enabled or budget_paused):
        action = "Resumed" if scout.enabled else "Paused"
        _scout_notice(topic, task_id, f"{action} Scout “{scout.display_name or scout.skill_name}”.")
    return {
        "id": scout.config_id,
        "skill_name": scout.skill_name,
        "name": scout.display_name or scout.skill_name,
        "enabled": scout.enabled,
    }


@transaction.atomic
def remove_goal_scout(team_id: int, owner_id: int, topic_id: UUID, goal_id: str) -> None:
    lock_owner(owner_id)
    topic = Topic.objects.for_team(team_id).filter(pk=topic_id, owner_id=owner_id).select_related("team").first()
    if topic is None:
        return
    tag = f"hogs-goal-{uuid5(topic.pk, goal_id).hex}"
    team = topic.team.parent_team or topic.team
    rows = owned_scouts(topic)
    _sync_ownership(topic, rows)
    for scout in signals.scouts_for_source(team.pk, SOURCE, str(topic.pk), tag=tag):
        if scout.skill_name == f"scout-{tag}":
            signals.delete_scout_for_source(team=team, source_product=SOURCE, config_id=scout.config_id)
    remaining = owned_scouts(topic)
    _sync_ownership(topic, remaining)
    if rows != remaining:
        revision = topic.revision
        _announce(topic, linked_scouts(topic, remaining))
        if topic.revision == revision:
            topic.save_and_publish(state_changed=False)
