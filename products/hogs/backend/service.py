from collections import defaultdict
from collections.abc import Iterable
from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4, uuid5

from django.core.cache import cache
from django.db import IntegrityError, InterfaceError, OperationalError, transaction
from django.db.models import Max, Q, QuerySet
from django.shortcuts import get_object_or_404
from django.utils import timezone

import structlog
from pydantic import JsonValue
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request

from posthog.models import Team, User
from posthog.models.utils import uuid7
from posthog.paging import Page, PageRequest

from products.hogs.backend import replication, scouts
from products.hogs.backend.board import stop_jobs
from products.hogs.backend.budget import week_spend
from products.hogs.backend.chat import related_turns, stop_turn
from products.hogs.backend.connectors import (
    list_member_connectors,
    status as connector_status,
)
from products.hogs.backend.domain import transition
from products.hogs.backend.facade.contracts import ChangesPage, CommandOutcome, FileData, TopicBudget, TopicDetails
from products.hogs.backend.files import write_file
from products.hogs.backend.github import repository_catalog
from products.hogs.backend.goal_findings import describe_evidence, evidence_label, plain_research_text, proposal_label
from products.hogs.backend.goal_status import goal_status
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.model_selection import available_chat_models, resolve_run_model
from products.hogs.backend.models import BoardRun, ChatTurn, CommandReceipt, FileRevision, Topic
from products.hogs.backend.permissions import permission_groups
from products.hogs.backend.report_access import may_read_report
from products.hogs.backend.routines import sync_routine_status
from products.hogs.backend.scout_registry import scout_team_id
from products.hogs.backend.source_links import normalize_reply_links
from products.hogs.backend.topic_domain import research
from products.hogs.backend.topic_domain.common import error_text
from products.hogs.backend.topic_domain.inbox import notice_line
from products.hogs.backend.topic_domain.needs import project_needs, request_queue
from products.hogs.backend.topic_domain.rules import compatible_rules
from products.hogs.backend.topic_domain.threads import all_threads
from products.hogs.backend.topic_domain.timeline import first_unseen
from products.mcp_store.backend.facade.contracts import MemberServerStatus
from products.signals.backend.facade import api as signals
from products.tasks.backend.facade.api import get_task_run_completed_at, task_owned_by_user

logger = structlog.get_logger(__name__)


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


def list_topics(team_id: int, owner_id: int, conversation: UUID | None, page: PageRequest) -> Page[TopicDetails]:
    query = _active_topics(team_id, owner_id, conversation).only(
        "id", "title", "mission", "conversation_id", "created_at"
    )
    return Page(
        results=[_details(topic) for topic in query[page.offset : page.offset + page.limit]], count=query.count()
    )


def read_topic(team_id: int, owner_id: int, topic_id: UUID, conversation: UUID | None) -> TopicDetails:
    return _details(get_object_or_404(_active_topics(team_id, owner_id, conversation), pk=topic_id))


@transaction.atomic
def create_topic(team_id: int, owner_id: int, title: str, mission: str) -> TopicDetails:
    owner = User.objects.get(pk=owner_id)
    topic_id = uuid7()
    replication.apply_command(
        team_id, owner, uuid4(), topic_id, {"kind": "CreateTopic", "name": title, "mission": mission}
    )
    topic = _topics(team_id, owner_id).get(pk=topic_id)
    return _details(topic)


@transaction.atomic
def bind_conversation(team_id: int, owner_id: int, topic_id: UUID, task_id: UUID) -> TopicDetails:
    lock_owner(owner_id)
    topic = get_object_or_404(
        _topics(team_id, owner_id).select_for_update(), pk=topic_id, deleted=False, archived=False
    )
    if topic.conversation_id == task_id:
        return _details(topic)
    if topic.conversation_id or not task_owned_by_user(task_id, team_id, owner_id):
        raise ValidationError("This task can't be linked here.")
    try:
        with transaction.atomic():
            topic.conversation_id = task_id
            topic.save(update_fields=["conversation_id"])
    except IntegrityError as error:
        raise ValidationError("This task is already linked to a Hog.") from error
    return _details(topic)


def command(
    team_id: int,
    owner_id: int,
    command_id: UUID,
    topic_id: UUID,
    body: dict[str, JsonValue],
    *,
    steer: bool = False,
    scout_request: Request | None = None,
) -> CommandOutcome:
    try:
        if body.get("kind") in {"StoreGoalChecks", "WithdrawNeed"}:
            raise ValidationError("This change can only be made by Hogs.")
        result = replication.apply_command(
            team_id, User.objects.get(pk=owner_id), command_id, topic_id, body, steer=steer, scout_request=scout_request
        )
    except (PermissionDenied, ValidationError) as error:
        return CommandOutcome(status="rejected", id=command_id, reason=error_text(error))
    return CommandOutcome(**result)


def changes(
    team_id: int, owner_id: int, after: int, include_scouts: bool = False, compact: bool = False
) -> ChangesPage:
    topics = _topics(team_id, owner_id)
    if cache.add(f"hogs:routine-status:{team_id}:{owner_id}", 1, timeout=60):
        sync_routine_status(team_id, owner_id)
    live_scouts = {}
    if include_scouts:
        registries = topics.filter(archived=False, deleted=False, state__has_key="scout_registry").values_list(
            "pk", "team__parent_team_id", "state__scout_registry"
        )
        live_scouts = _live_scout_runs(
            (key, canonical_id or team_id, registry) for key, canonical_id, registry in registries
        )
    receipts = CommandReceipt.objects.for_team(team_id).filter(topic__in=topics, pk__gt=after)
    if compact:
        latest = receipts.aggregate(latest=Max("id"))["latest"]
        changed = receipts.filter(pk__lte=latest).values("topic_id") if latest else []
        return ChangesPage(
            topics=_snapshots(
                list(topics.filter(pk__in=changed).select_related("team", "owner")), include_scouts, live_scouts
            ),
            cursor=latest or after,
            more=False,
            live_scouts=live_scouts,
        )
    entries = list(receipts.order_by("pk").values_list("pk", "topic_id")[:65])
    page = entries[:64]
    return ChangesPage(
        topics=_snapshots(
            list(topics.filter(pk__in=[i for _, i in page]).select_related("team", "owner")),
            include_scouts,
            live_scouts,
        ),
        cursor=page[-1][0] if page else after,
        more=len(entries) > 64,
        live_scouts=live_scouts,
    )


def _live_runs(team_id: int, topic_ids: list[UUID]) -> dict[UUID, dict[str, list[str]]]:
    thread_ids: dict[UUID, list[str]] = {topic_id: [] for topic_id in topic_ids}
    live: dict[UUID, dict[str, list[str]]] = {
        topic_id: {"threads": ids, "tasks": []} for topic_id, ids in thread_ids.items()
    }
    turns = ChatTurn.objects.for_team(team_id).filter(topic_id__in=topic_ids, finished_at=None).order_by("id")
    for topic_id, message_id, target_message_id in turns.values_list("topic_id", "message_id", "target_message_id"):
        thread = str(target_message_id or message_id)
        if thread not in thread_ids[topic_id]:
            thread_ids[topic_id].append(thread)
    runs = (
        BoardRun.objects.for_team(team_id)
        .filter(topic_id__in=topic_ids, finished=False, cancel_requested_at__isnull=True)
        .order_by("id")
    )
    for topic_id, item_id in runs.values_list("topic_id", "item_id"):
        live[topic_id]["tasks"].append(str(item_id))
    return live


def _live_scout_runs(registries: Iterable[tuple[UUID, int, dict]]) -> dict[str, list[str]]:
    owners: dict[int, dict[str, str]] = defaultdict(dict)
    for topic_id, team_id, registry in registries:
        owners[team_id].update((skill, str(topic_id)) for skill in registry)
    now = timezone.now()
    live: dict[str, list[str]] = defaultdict(list)
    for team_id, skills in owners.items():
        if not skills:
            continue
        runs = signals.scout_runs_for_skills(team_id, skills.keys(), start=now - timedelta(days=1), end=now)
        if not runs:
            continue
        completed = get_task_run_completed_at((run.task_run_id for run in runs), team_id)
        for run in runs:
            if run.task_run_id in completed and completed[run.task_run_id] is None:
                live[skills[run.skill_name]].append(run.run_id)
    return dict(live)


def _is_reply(outcome: object) -> bool:
    return isinstance(outcome, dict) and isinstance((outcome.get("Reply") or {}).get("text"), str)


def _snapshots(
    topics: list[Topic], include_scouts: bool, live_scouts: dict[str, list[str]]
) -> list[dict[str, JsonValue]]:
    if not topics:
        return []
    live = _live_runs(topics[0].team_id, [topic.pk for topic in topics])
    for topic in topics:
        if scout_run_ids := live_scouts.get(str(topic.pk)):
            live[topic.pk]["scouts"] = scout_run_ids
    connections = list_member_connectors(topics[0])
    return [
        {**_snapshot(topic, include_scouts, connections), "live": cast(JsonValue, live[topic.pk])} for topic in topics
    ]


def _plain_outcomes(outcomes: list[Any]) -> list[Any]:
    return [
        {"Reply": {**outcome["Reply"], "text": normalize_reply_links(outcome["Reply"]["text"])}}
        if _is_reply(outcome)
        else outcome
        for outcome in outcomes
    ]


def _research_copy(state: dict, threads: list[dict]) -> dict:
    stored = state.get("goal_findings", {})
    followups = {
        row["continuation_id"]: "I used your answer." if row.get("answer_fact_id") else "I used the follow-up check."
        for row in stored.values()
        if row.get("continuation_id")
    }
    proposal_threads = {row["trigger_id"] for row in state.get("goal_proposals", {}).values()}
    findings = {}
    for key, row in stored.items():
        if "cause" not in row:
            continue
        finding = {
            field: value
            for field, value in row.items()
            if field
            not in {
                "check_brief",
                "research_seed",
                "continuation_wait",
                "recorded_events",
                "measurement_summary",
                "measurement_comparison",
                "measured_at",
            }
        }
        finding.update(cause=plain_research_text(row["cause"]), not_proven=plain_research_text(row["not_proven"]))
        if note := followups.get(key):
            has_card = key in proposal_threads or "question_status" in row or "check_status" in row
            finding.update(finding="" if has_card else note, cause="", evidence=[])
            if row["idea"]:
                finding["not_proven"] = ""
            if has_card:
                finding.pop("details", None)
        elif row["evidence"]:
            headline = describe_evidence(row["evidence"], recorded_events=row.get("recorded_events", False))
            finding.update(
                finding=" ".join(line for line in (headline, row.get("measurement_summary")) if line),
                evidence=[{**entry, "what": evidence_label(entry["what"])} for entry in row["evidence"]],
            )
        if idea := row["idea"]:
            finding["idea"] = {**idea, "step": plain_research_text(idea["step"]), "gap_label": ""}
        findings[key] = finding

    for thread in threads:
        key = thread["id"]
        if key in findings:
            before, after = research.finding_text(stored[key]), research.finding_text(findings[key])
            if thread.get("summary", "").startswith(before):
                summary = (after + plain_research_text(thread["summary"][len(before) :])).strip()
                thread.update(summary=summary, subject=summary.partition("\n")[0][:255])
                for outcome in thread["outcomes"]:
                    if "Reply" in outcome and outcome["Reply"]["text"].startswith(before):
                        outcome["Reply"]["text"] = (
                            after + plain_research_text(outcome["Reply"]["text"][len(before) :])
                        ).strip()

    goals = {goal["id"]: goal for goal in state["topic"]["goals"]}
    proposals = {
        key: {
            **{
                field: row[field]
                for field in (
                    "id",
                    "trigger_id",
                    "goal_id",
                    "goal_revision",
                    "comparison",
                    "kind",
                    "effect",
                    "segment_key",
                    "gap",
                    "gap_unit",
                    "where",
                    "status",
                    "task_id",
                    "outcome_fact_id",
                    "completed_at",
                    "live_at",
                    "result_thread",
                    "measure_trigger",
                )
                if field in row
            },
            **(
                {
                    "build_result": {
                        field: result[field]
                        for field in ("outcome", "reason", "details", "pr_url", "pull_request_state")
                        if field in result
                    }
                }
                if (result := row.get("build_result"))
                else {}
            ),
            "step": plain_research_text(row["step"]),
            "gap_label": proposal_label(goals.get(row["goal_id"]), row.get("effect"), row.get("basis_kind")),
            "secondary_effects": {
                goal: effect
                for goal, effect in row["secondary_effects"].items()
                if goal != row["goal_id"] or effect != "may improve"
            },
        }
        for key, row in state.get("goal_proposals", {}).items()
        if row.get("kind") == "change_product"
    }
    return {"goal_findings": findings, "goal_proposals": proposals}


def _plain_state(state: dict) -> dict:
    threads = [
        {**thread, "outcomes": _plain_outcomes(thread.get("outcomes", []))}
        for thread in all_threads(state, allow_missing=True)
    ]
    project_needs(state, threads, timezone.now())
    open_requests = request_queue({**state, "threads": threads})
    for thread in threads:
        thread.pop("posthog_access_request", None)
        thread.pop("posthog_access_once", None)
    tasks = []
    for item in state.get("tasks", []):
        task = {
            key: value
            for key, value in item.items()
            if key not in {"posthog_person_requested_at", "posthog_access_request", "posthog_access_once"}
        }
        if isinstance(task.get("result"), str):
            task["result"] = normalize_reply_links(task["result"])
        tasks.append(task)
    topic = state["topic"]
    public = {
        key: value
        for key, value in state.items()
        if key
        not in {
            "pending_chat_stops",
            "task_purge_pending",
            "posthog_denials",
            "pending_board_followups",
            "board_followup_receipts",
            "child_question_answers",
            "goal_scout_runs",
            "scout_registry",
            "scout_stop",
            "last_visited_at",
            "request_queue_position",
        }
    }
    return {
        **public,
        "activity": [
            {**row, "text": notice_line(row["text"])}
            if row["actor"] == "Agent" and row.get("change", {}).get("kind") == "mission_set"
            else row
            for row in state.get("activity", [])
        ],
        "topic": {
            **{key: value for key, value in topic.items() if key != "permissions"},
            "rules": compatible_rules(state),
            "goals": [
                {
                    "id": goal["id"],
                    "text": goal["text"],
                    **{
                        key: goal[key]
                        for key in (
                            "insight",
                            "better_when",
                            "role",
                            "rhythm",
                            "revision",
                            "baseline",
                            "baseline_requested",
                            "trend",
                            "flat_periods",
                            "suggested_rhythm",
                            "episode",
                        )
                    },
                }
                for goal in topic["goals"]
            ],
            "budget": topic.get("budget", {"weekly_usd": None}),
            "posthog_changes": topic.get("posthog_changes", "ask_first"),
        },
        "removed_rules": state.get("removed_rules", {}),
        "threads": threads,
        "open_requests": open_requests,
        "tasks": tasks,
        "pending_goal_research": [
            {
                **{key: value for key, value in trigger.items() if key != "followup"},
                "segments": [
                    {key: value for key, value in row.items() if key != "rest_after"} for row in trigger["segments"]
                ],
                **(
                    {
                        "reason": "The check ended without a usable result."
                        if not trigger.get("retry_at")
                        else "The check ended without a usable result. I’ll try again."
                    }
                    if trigger["status"] == "record_refused"
                    else {}
                ),
            }
            for trigger in state.get("pending_goal_research", [])
        ],
        **_research_copy(state, threads),
        "goal_scout_runs": {
            key: {field: row[field] for field in ("state", "submitted_at", "task_run_id")}
            for key, row in state.get("goal_scout_runs", {}).items()
        },
    }


def _snapshot(
    topic: Topic, include_scouts: bool, connectors: tuple[MemberServerStatus, ...] | None = None
) -> dict[str, JsonValue]:
    snapshot = replication.snapshot(topic)
    state = snapshot["state"]
    snapshot["state"] = _plain_state(_without_restricted_reports(topic, state, include_scouts))
    snapshot["state"]["permissions"] = permission_groups(
        state, connector_status(topic, connectors) if not topic.deleted else []
    )
    snapshot["first_unseen"] = first_unseen(
        snapshot["state"], state.get("last_visited_at", state["topic"]["created_at"])
    )
    if topic.scout_digest or topic.state.get("scout_registry"):
        # The Signals projection is read-only; it never enters the replicated command state.
        snapshot["state"] = {**snapshot["state"], "scouts": scouts.linked_scouts(topic) if include_scouts else []}
    return snapshot


def _without_restricted_reports(topic: Topic, state: dict, include_scouts: bool) -> dict:
    report_ids = {
        thread["id"]
        for thread in all_threads(state, allow_missing=True)
        if not include_scouts
        and ((thread.get("report_sources") or {}).get("external") or {}).get("provider") == "posthog-scout"
    }
    proposals = state.get("goal_proposals", {})
    hidden = {
        key: proposal
        for key, proposal in proposals.items()
        if proposal.get("basis_kind") == "report"
        and not may_read_report(topic, proposal.get("basis_id"), include_scouts)
    }
    if not report_ids and not hidden:
        return state
    report_ids.update(
        value
        for proposal in hidden.values()
        for field in ("trigger_id", "result_thread")
        if (value := proposal.get(field))
    )
    hidden_tasks = {
        row["id"]
        for row in state.get("tasks", [])
        if row.get("proposal_id") in hidden or row.get("from_thread") in report_ids
    }
    hidden_facts = {
        row["id"] for row in state["topic"]["facts"] if row.get("provenance", {}).get("thread") in report_ids
    }
    return {
        **state,
        "goal_proposals": {key: row for key, row in proposals.items() if key not in hidden},
        "tasks": [row for row in state.get("tasks", []) if row["id"] not in hidden_tasks],
        "topic": {**state["topic"], "facts": [row for row in state["topic"]["facts"] if row["id"] not in hidden_facts]},
        "removed_facts": {
            key: row
            for key, row in state.get("removed_facts", {}).items()
            if row.get("provenance", {}).get("thread") not in report_ids
        },
        "threads": [
            thread
            for thread in all_threads(state)
            if thread["id"] not in report_ids
            and thread.get("need", {}).get("event") not in report_ids
            and thread.get("need", {}).get("source") not in hidden_tasks
        ],
        "archived_threads": [thread_id for thread_id in state["archived_threads"] if thread_id not in report_ids],
        "activity": [
            entry
            for entry in state["activity"]
            if not any(
                isinstance(value, dict)
                and (
                    value.get("Thread") in report_ids
                    or value.get("Inbox") in report_ids
                    or value.get("Task") in hidden_tasks
                    or value.get("Fact") in hidden_facts
                )
                for value in (entry["subject"], entry["actor"])
            )
        ],
        "history": [
            entry
            for entry in state["history"]
            if not any(
                entry["kind"].get(key) in report_ids for key in ("ThreadOpened", "ThreadUpdated", "ThreadSkipped")
            )
            and (entry["kind"].get("MessageReceived") or [None])[0] not in report_ids
        ],
    }


def topic_snapshot(team_id: int, owner_id: int, topic_id: UUID, include_scouts: bool = False) -> dict[str, JsonValue]:
    topic = get_object_or_404(_topics(team_id, owner_id).select_related("team", "owner"), pk=topic_id)
    live_scouts = (
        _live_scout_runs([(topic.pk, scout_team_id(topic), topic.state.get("scout_registry", {}))])
        if include_scouts and not topic.archived and not topic.deleted
        else {}
    )
    return _snapshots([topic], include_scouts, live_scouts)[0]


def topic_budget(team_id: int, owner_id: int, topic_id: UUID) -> TopicBudget:
    topic = get_object_or_404(_topics(team_id, owner_id), pk=topic_id, deleted=False)
    return week_spend(topic)


@transaction.atomic
def _record_chat_stops(team_id: int, owner_id: int, topic_id: UUID, thread_id: UUID) -> tuple[set[UUID], list[UUID]]:
    lock_owner(owner_id)
    topic = get_object_or_404(_topics(team_id, owner_id), pk=topic_id, deleted=False)
    owner = User.objects.get(pk=owner_id)
    turns = related_turns(topic, {thread_id})
    run_ids = set(turns.filter(finished_at=None).values_list("run_id", flat=True))
    children = list(topic.board_runs.filter(parent_turn__in=turns, finished=False))
    topic.child_waits.filter(turn__in=turns, status="waiting").update(status="cancelled")
    topic.board_runs.filter(parent_turn__in=turns).update(notified=True)
    if run_ids or children:
        state = replication.snapshot(topic)["state"]
        now = timezone.now()
        active_items = {item["id"] for item in state["tasks"] if item["column"] == "InProgress"}
        for job in children:
            if not topic.archived and str(job.item_id) in active_items:
                state = transition(
                    "topic",
                    state,
                    {
                        "id": uuid4(),
                        "topic": topic_id,
                        "issued_at": now,
                        "command": {"kind": "CancelRun", "task": str(job.item_id)},
                    },
                )
        if run_ids:
            state["pending_chat_stops"] = sorted(set(state.get("pending_chat_stops", ())) | set(map(str, run_ids)))
        for run_id in run_ids:
            transaction.on_commit(lambda run_id=run_id: stop_turn(run_id, team_id, owner), robust=True)
        stop_jobs(topic, state, children)
        topic.state = state
        topic.save_and_publish()
    return run_ids, [job.run_id for job in children]


def stop_chat(team_id: int, owner_id: int, topic_id: UUID, thread_id: UUID) -> dict[str, JsonValue]:
    try:
        run_ids, children = _record_chat_stops(team_id, owner_id, topic_id, thread_id)
    except (OperationalError, InterfaceError):
        logger.exception("hogs_stop_request_write_failed", team_id=team_id, topic_id=str(topic_id))
        return {"status": "unavailable", "reason": "Could not record the stop request. Try again."}
    try:
        pending = (
            ChatTurn.objects.for_team(team_id).filter(topic_id=topic_id, run_id__in=run_ids, finished_at=None).exists()
            or BoardRun.objects.for_team(team_id)
            .filter(topic_id=topic_id, run_id__in=children, finished=False)
            .exists()
        )
    except (OperationalError, InterfaceError):
        logger.exception("hogs_stop_request_read_failed", team_id=team_id, topic_id=str(topic_id))
        pending = True
    if pending:
        return {"status": "stopping", "reason": "Stop requested. Some runs are still stopping."}
    return {"status": "stopped"}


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
    choices = available_chat_models(topic.team)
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
    default_model, _, default_effort = (
        resolve_run_model(topic, choices=choices, use_topic_model=False) if choices else (None, None, None)
    )
    return {
        "models": [
            {
                "model": c.model,
                "display_name": c.label,
                "runtime_adapter": c.runtime_adapter,
                "supported_efforts": list(c.supported_efforts),
                "cost_multiplier": c.cost_multiplier,
                "context_window": c.context_window,
                "allowed": c.allowed,
            }
            for c in choices
        ],
        "selected": topic.chat_model or None,
        "effort": topic.chat_effort or None,
        "default_model": default_model,
        "default_effort": default_effort,
        "billing": topic.chat_billing or "posthog-gateway",
    }


def topic_context(
    team_id: int, owner_id: int, topic_id: UUID, conversation: UUID | None, include_scouts: bool = False
) -> dict[str, JsonValue]:
    topic = get_object_or_404(_active_topics(team_id, owner_id, conversation), pk=topic_id)
    connections = list_member_connectors(topic)
    state = _snapshot(topic, include_scouts, connections)["state"]
    context = {k: state["topic"][k] for k in ("goals", "facts", "rules", "context_sources")}
    context["permissions"] = state["permissions"]
    context["open_requests"] = state["open_requests"]
    context["mcp_servers"] = connector_status(topic, connections)
    context["goal_status"] = goal_status(topic)
    context["open_proposals"] = [
        {"id": row["id"], "step": row["step"]}
        for row in state.get("goal_proposals", {}).values()
        if row["status"] == "open"
    ]
    context["routines"] = [
        {key: routine[key] for key in ("id", "name", "backend", "external_id", "trigger")}
        for routine in state["topic"].get("routines", [])
    ]
    result_files = FileRevision.objects.for_team(team_id).filter(
        topic_id=topic.id, path__startswith="Routine results/", competing_with=None
    )
    deleted = state.get("deleted_files", {})
    context["routine_results"] = list(
        result_files.exclude(path__in=deleted).order_by("-id").values_list("path", flat=True)[:64]
    )
    context["files"] = list(
        FileRevision.objects.for_team(team_id)
        .filter(topic_id=topic.id, competing_with=None)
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
