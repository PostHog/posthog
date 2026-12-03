from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from django.db import DatabaseError, close_old_connections
from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.models import Team, User
from posthog.storage.object_storage import ObjectStorageError

from products.tasks.backend import task_profiles
from products.tasks.backend.facade.api import (
    create_and_run_task,
    parse_task_run_log_entries,
    read_task_run_conversation_logs,
)
from products.tasks.backend.facade.profiles import GithubAccess, TaskRunOptions
from products.tasks.backend.logic.run_log_view import END_TURN, view_of
from products.tasks.backend.logic.services.custom_prompt_internals import (
    AgentTurnFailed,
    check_log_content,
    extract_agent_error,
)
from products.tasks.backend.models import TaskRun

POLL_SECONDS = 3.0
TITLE_LIMIT = 80
WAIT_ITEM_KINDS = frozenset({"progress", "error", "warning"})
READ_ERRORS = (DatabaseError, ObjectStorageError)
USER_PROMPT_MARKER = "user_message"
SANDBOX_SETUP_LABEL = "Setting up sandbox"
SANDBOX_BUILD_NOTICE_SECONDS = 30.0
SANDBOX_BUILD_NOTICE = "The sandbox image may be building (first build ~10 min)"

Emit = Callable[[dict[str, Any]], None]


class RunError(Exception):
    pass


@frozen
class Turn:
    finished: bool
    reply: str | None
    error: str | None


@frozen
class Snapshot:
    status: str
    stage: str | None
    error: str | None
    created_at: datetime
    terminal: bool
    turn: Turn
    items: list[dict[str, Any]]


def run_dev_task(
    *,
    prompt: str,
    repo: str | None,
    user_email: str | None,
    team_id: int | None,
    github: bool,
    wait: bool,
    timeout_seconds: int,
    emit: Emit,
) -> bool:
    try:
        return _run_task(prompt, repo, user_email, team_id, github, wait, timeout_seconds, emit)
    except RunError as error:
        emit({"event": "error", "message": str(error)})
        return False


def show_dev_task_run_logs(*, run_id: str, follow: bool, timeout_seconds: int, emit: Emit) -> bool:
    try:
        return _show_logs(run_id, follow, timeout_seconds, emit)
    except RunError as error:
        emit({"event": "error", "message": str(error)})
        return False


def _run_task(
    prompt: str,
    repo: str | None,
    user_email: str | None,
    team_id: int | None,
    github: bool,
    wait: bool,
    timeout_seconds: int,
    emit: Emit,
) -> bool:
    user, team = resolve_owner(user_email, team_id)
    try:
        created = create_and_run_task(
            team=team,
            title=_title(prompt),
            description=prompt,
            user_id=user.id,
            profile=task_profiles.USER,
            repository=repo,
            create_pr=False,
            options=None if github else TaskRunOptions(github_access=GithubAccess.NONE),
        )
    except Exception as error:
        raise RunError(f"creating the task failed: {type(error).__name__}: {error}") from error
    if created.latest_run is None:
        raise RunError("the task was created without a run")
    run_id = str(created.latest_run.id)
    emit(
        {
            "event": "created",
            "task_id": str(created.task_id),
            "run_id": run_id,
            "team_id": created.team_id,
            "user_email": user.email,
        }
    )
    if not wait:
        return True
    return watch(lambda: snapshot(run_id), emit, kinds=WAIT_ITEM_KINDS, timeout_seconds=timeout_seconds)


def _show_logs(run_id: str, follow: bool, timeout_seconds: int, emit: Emit) -> bool:
    run = TaskRun.objects.filter(id=run_id).values("task_id", "team_id").first()
    if run is None:
        raise RunError(f"no task run {run_id}")
    emit({"event": "run", "run_id": run_id, "task_id": str(run["task_id"]), "team_id": run["team_id"]})
    if follow:
        return watch(lambda: snapshot(run_id), emit, kinds=None, timeout_seconds=timeout_seconds)
    current = snapshot(run_id, final=True)
    emit_items(current.items, emit)
    emit(result_event(current, outcome_of(current)))
    return True


def resolve_owner(user_email: str | None, team_id: int | None) -> tuple[User, Team]:
    users = User.objects.order_by("id")
    user = users.filter(email=user_email).first() if user_email else users.first()
    if user is None:
        raise RunError(f"no local user with email {user_email}" if user_email else "there are no local users yet")
    teams = Team.objects.filter(organization__in=user.organizations.all()).order_by("id")
    team = teams.filter(id=team_id).first() if team_id is not None else teams.first()
    if team is None:
        raise RunError(f"{user.email} has no team {team_id}" if team_id is not None else f"{user.email} has no team")
    return user, team


def snapshot(run_id: str, *, final: bool = False) -> Snapshot:
    run = TaskRun.objects.get(id=run_id)
    content = read_task_run_conversation_logs(run.id, run.task_id, run.team_id) or ""
    items = view_of(parse_task_run_log_entries(content), final=final or run.is_terminal)
    return Snapshot(
        status=run.status,
        stage=run.stage,
        error=run.error_message,
        created_at=run.created_at,
        terminal=run.is_terminal,
        turn=turn_of(content, items),
        items=items,
    )


def turn_of(content: str, items: list[dict[str, Any]]) -> Turn:
    if _awaits_reply(items):
        return Turn(finished=False, reply=None, error=None)
    start = _latest_turn_start(content)
    try:
        state = check_log_content(content, start)
    except AgentTurnFailed as failure:
        return Turn(finished=True, reply=None, error=str(failure))
    agent_error = extract_agent_error(content, start)
    error = agent_error.describe() if agent_error is not None else None
    if state.refused:
        return Turn(finished=True, reply=None, error=error or "the model refused this turn")
    if state.empty_end_turn:
        return Turn(finished=True, reply=None, error=error or "the agent ended its turn without a reply")
    stop_reason = _stop_reason(items)
    if stop_reason is not None and stop_reason != END_TURN:
        return Turn(finished=True, reply=None, error=error or f"the turn stopped: {stop_reason}")
    return Turn(finished=state.agent_finished, reply=state.last_message, error=error)


def _latest_turn_start(content: str) -> int:
    start = 0
    for index, line in enumerate(content.strip().split("\n")):
        if _is_user_prompt(line):
            start = index
    return start


def _is_user_prompt(line: str) -> bool:
    if USER_PROMPT_MARKER not in line:
        return False
    entries = list(parse_task_run_log_entries(line))
    return any(item["kind"] == "user" for item in view_of(entries, final=False))


def _awaits_reply(items: list[dict[str, Any]]) -> bool:
    for item in reversed(items):
        if item["kind"] == "user":
            return True
        if "stop_reason" in item:
            return False
    return False


def _stop_reason(items: list[dict[str, Any]]) -> str | None:
    return next((item["stop_reason"] for item in reversed(items) if "stop_reason" in item), None)


def watch(
    read: Callable[[], Snapshot],
    emit: Emit,
    *,
    kinds: frozenset[str] | None,
    timeout_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    deadline = clock() + timeout_seconds
    printed = 0
    last_state: tuple[str, str | None, str | None] | None = None
    latest: Snapshot | None = None
    setup_since: float | None = None
    noticed = False
    while True:
        current = _read_or_warn(read, emit)
        if current is not None:
            latest = current
            new_items = current.items[printed:]
            printed = len(current.items)
            emit_items([item for item in new_items if kinds is None or item["kind"] in kinds], emit)
            state = (current.status, current.stage, current.error)
            if state != last_state:
                last_state = state
                emit({"event": "status", **_status_fields(current), "error": current.error})
            setup_since = _setup_since(current.items, setup_since, clock())
            if not noticed and setup_since is not None and clock() - setup_since >= SANDBOX_BUILD_NOTICE_SECONDS:
                noticed = True
                emit({"event": "notice", "kind": "sandbox_build", "text": SANDBOX_BUILD_NOTICE})
            outcome = outcome_of(current)
            if outcome is not None:
                result = result_event(current, outcome)
                emit(result)
                return result["ok"]
        if clock() >= deadline:
            if latest is None:
                emit({"event": "error", "message": "gave up: the run could not be read"})
            else:
                emit(result_event(latest, "timeout"))
            return False
        sleep(POLL_SECONDS)


def _setup_since(items: list[dict[str, Any]], since: float | None, now: float) -> float | None:
    if not items or items[-1]["kind"] != "progress" or items[-1]["text"] != SANDBOX_SETUP_LABEL:
        return None
    return now if since is None else since


def _read_or_warn(read: Callable[[], Snapshot], emit: Emit) -> Snapshot | None:
    try:
        return read()
    except READ_ERRORS as error:
        close_old_connections()
        text = f"reading the run failed ({type(error).__name__}), retrying"
        emit({"event": "item", "kind": "warning", "text": text, "timestamp": None})
        return None


def outcome_of(current: Snapshot) -> str | None:
    if current.terminal:
        return current.status
    if current.turn.finished:
        return "turn_completed"
    return None


def result_event(current: Snapshot, outcome: str | None) -> dict[str, Any]:
    error = current.error or current.turn.error
    finished = outcome in (TaskRun.Status.COMPLETED, "turn_completed")
    return {
        "event": "result",
        "outcome": outcome,
        "ok": finished and not error,
        **_status_fields(current),
        "reply": current.turn.reply,
        "error": error,
    }


def emit_items(items: list[dict[str, Any]], emit: Emit) -> None:
    for item in items:
        emit({"event": "item", **item})


def _status_fields(current: Snapshot) -> dict[str, Any]:
    return {
        "status": current.status,
        "stage": current.stage,
        "elapsed_seconds": int((timezone.now() - current.created_at).total_seconds()),
    }


def _title(prompt: str) -> str:
    lines = prompt.strip().splitlines()
    first_line = lines[0] if lines else "hogli tasks:run"
    return first_line if len(first_line) <= TITLE_LIMIT else f"{first_line[: TITLE_LIMIT - 1]}…"
