from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from typing import Any

import pytest

import click
from click.testing import CliRunner, Result
from hogli_commands.tasks import _shared, run

_RUN_ID = "0b6f9d1e-0000-4000-8000-000000000001"
_TASK_ID = "0b6f9d1e-0000-4000-8000-000000000002"
_CREATED = {"event": "created", "task_id": _TASK_ID, "run_id": _RUN_ID, "team_id": 7, "user_email": "dev@example.com"}


def _result(outcome: str, *, ok: bool, reply: str | None = None, error: str | None = None) -> dict[str, Any]:
    return {
        "event": "result",
        "outcome": outcome,
        "ok": ok,
        "status": "in_progress" if outcome in ("timeout", "turn_completed") else outcome,
        "stage": None,
        "elapsed_seconds": 75,
        "reply": reply,
        "error": error,
    }


def _item(kind: str, text: str, **extra: Any) -> dict[str, Any]:
    return {"event": "item", "kind": kind, "text": text, "timestamp": "2026-11-30T09:00:00Z", **extra}


class FakeProcess:
    def __init__(self, output: str) -> None:
        self.stdout = io.StringIO(output)

    def wait(self) -> int:
        return 0


def _line(event: dict[str, Any] | str) -> str:
    if isinstance(event, str):
        return event
    return json.dumps({run.PROTOCOL_KEY: run.PROTOCOL_VERSION, **event})


@dataclass
class Invoker:
    monkeypatch: pytest.MonkeyPatch
    commands: list[list[str]] = field(default_factory=list)

    def __call__(self, command: Any, args: list[str], events: list[dict[str, Any] | str]) -> Result:
        output = "".join(f"{_line(event)}\n" for event in events)

        def popen(argv: list[str], **_: Any) -> FakeProcess:
            self.commands.append(argv)
            return FakeProcess(output)

        self.monkeypatch.setattr(run.subprocess, "Popen", popen)
        return CliRunner(mix_stderr=False).invoke(command, args, env={"NO_COLOR": "1"})


@pytest.fixture
def invoke(monkeypatch: pytest.MonkeyPatch) -> Invoker:
    monkeypatch.setattr(_shared, "resolve_devbox", lambda target: f"devbox-jonathan-{target}")
    return Invoker(monkeypatch)


@pytest.mark.parametrize(
    "events,exit_code,smoke_passed",
    [
        pytest.param([_CREATED, _result("completed", ok=True, reply="PONG Hedgebox")], 0, True, id="pong"),
        pytest.param(
            [_CREATED, '{"event": "error", "level": "info"}', _result("completed", ok=True, reply="PONG Hedgebox")],
            0,
            True,
            id="json_log_line_is_not_an_event",
        ),
        pytest.param([_CREATED, _result("turn_completed", ok=True, reply="`PONG Hedgebox`")], 0, True, id="turn_done"),
        pytest.param(
            [_CREATED, _result("completed", ok=True, reply="PONG <project name>")], 1, False, id="placeholder_reply"
        ),
        pytest.param(
            [_CREATED, _result("completed", ok=True, reply="I couldn't reach the MCP.")], 1, False, id="no_pong"
        ),
        pytest.param([_CREATED, _result("timeout", ok=False)], 2, False, id="timeout"),
    ],
)
def test_smoke_json(
    invoke: Invoker,
    events: list[dict[str, Any]],
    exit_code: int,
    smoke_passed: bool,
) -> None:
    result = invoke(run.tasks_run, ["--smoke", "--json"], events)

    report = json.loads(result.stdout)
    assert (result.exit_code, report["ok"], report["smoke"]["passed"]) == (exit_code, exit_code == 0, smoke_passed)
    assert report["run_id"] == _RUN_ID
    assert invoke.commands[0][-6:] == ["run", run.SMOKE_PROMPT, "--timeout", "600", "--wait", "--no-github"]


@pytest.mark.parametrize(
    "error,issue,hint",
    [
        pytest.param(
            "Cloud runs can't reach PostHog AI: the AI gateway isn't configured for posthog_code.",
            None,
            "hogli tasks:setup",
            id="gateway",
        ),
        pytest.param(None, "MCP server didn't connect (CONNECT_TIMEOUT after 30000ms)", "tasks:funnel", id="mcp"),
    ],
)
def test_failure_prints_the_fix(invoke: Invoker, error: str | None, issue: str | None, hint: str) -> None:
    events: list[dict[str, Any]] = [_CREATED]
    if issue is not None:
        events.append(_item("error", issue))
    events.append(_result("failed", ok=False, error=error))

    result = invoke(run.tasks_run, ["hello", "--wait"], events)

    assert result.exit_code == 1
    assert "Run failed after 1m15s" in result.stdout
    assert hint in result.stdout.split("Needs you:")[1]


def test_run_without_wait_points_at_logs(
    invoke: Invoker,
) -> None:
    result = invoke(run.tasks_run, ["hello", "--repo", "posthog/posthog"], [_CREATED])

    assert result.exit_code == 0
    assert f"hogli tasks:logs {_RUN_ID} --follow" in result.stdout
    assert invoke.commands[0][2:] == ["dev_task_run", "run", "hello", "--timeout", "600", "--repo", "posthog/posthog"]


@pytest.mark.parametrize(
    "events,expected",
    [
        pytest.param(
            [{"event": "error", "message": "dev_task_run only runs with DEBUG on, on a local stack"}],
            "dev_task_run only runs with DEBUG on",
            id="refused",
        ),
        pytest.param(
            ["Traceback (most recent call last):", "django.db.utils.OperationalError: no db"],
            "OperationalError: no db",
            id="crash",
        ),
    ],
)
def test_run_failure_without_a_run(invoke: Invoker, events: list[Any], expected: str) -> None:
    result = invoke(run.tasks_run, ["hello", "--wait"], events)

    assert (result.exit_code, expected in result.stdout) == (1, True)


def test_json_keeps_the_output_of_a_crash(
    invoke: Invoker,
) -> None:
    crash = ["Traceback (most recent call last):", "django.db.utils.OperationalError: no db"]

    result = invoke(run.tasks_run, ["hello", "--json"], crash)

    assert json.loads(result.stdout)["output"] == crash


@pytest.mark.parametrize(
    "args,events",
    [
        pytest.param([], [_CREATED], id="no_wait"),
        pytest.param(["--wait"], [_CREATED, _result("timeout", ok=False)], id="timeout"),
    ],
)
def test_follow_hint_keeps_the_devbox(invoke: Invoker, args: list[str], events: list[dict[str, Any]]) -> None:
    result = invoke(run.tasks_run, ["hello", "--devbox", "logs-e2e", *args], events)

    assert f"hogli tasks:logs {_RUN_ID} --follow --devbox logs-e2e" in result.stdout


@pytest.mark.parametrize("command", [run.tasks_run, run.tasks_logs])
def test_no_args_prints_help(invoke: Invoker, command: click.Command) -> None:
    result = invoke(command, [], [])

    assert ("Usage:" in result.stdout, "Options:" in result.stdout, invoke.commands) == (True, True, [])


def test_prompt_and_smoke_are_exclusive(
    invoke: Invoker,
) -> None:
    result = invoke(run.tasks_run, ["hello", "--smoke"], [])

    assert (result.exit_code, invoke.commands) == (2, [])


def test_devbox_runs_the_command_on_the_box_over_ssh(
    invoke: Invoker,
) -> None:
    invoke(run.tasks_logs, [_RUN_ID, "--devbox", "logs-e2e"], [])

    assert invoke.commands[0] == [
        "ssh",
        "coder.devbox-jonathan-logs-e2e",
        f"cd /home/coder/posthog && exec flox activate -- python manage.py dev_task_run logs {_RUN_ID} --timeout 600",
    ]


_LOG_EVENTS: list[dict[str, Any]] = [
    {"event": "run", "run_id": _RUN_ID, "task_id": _TASK_ID, "team_id": 7},
    {"event": "notice", "kind": "sandbox_build", "text": "The sandbox image may be building"},
    _item("user", "Fetch the project name"),
    _item("tool", "posthog.exec call project-get {}", status="completed"),
    _item("tool", "Bash ls /missing", status="failed", detail="No such file"),
    _item("error", "MCP server didn't connect (CONNECT_TIMEOUT after 30000ms)"),
    _item("agent", "I couldn't reach the MCP.\nRetry later."),
]


def test_logs_renders_items(
    invoke: Invoker,
) -> None:
    events = [*_LOG_EVENTS, _result("completed", ok=False, reply="I couldn't reach the MCP.")]

    result = invoke(run.tasks_logs, [_RUN_ID], events)

    assert result.exit_code == 0
    assert result.stdout.splitlines()[:8] == [
        f"Run {_RUN_ID} (task {_TASK_ID})",
        "  The sandbox image may be building",
        "  > Fetch the project name",
        "  ↳ posthog.exec call project-get {}",
        "  ↳ Bash ls /missing (failed): No such file",
        "  ✗ MCP server didn't connect (CONNECT_TIMEOUT after 30000ms)",
        "  ◆ I couldn't reach the MCP.",
        "    Retry later.",
    ]
    assert "Run completed (1m15s)" in result.stdout


def test_logs_strip_terminal_control_characters(
    invoke: Invoker,
) -> None:
    payload = "\x1b]52;c;aGk=\x07\x1b[1A\u202eok"

    result = invoke(run.tasks_logs, [_RUN_ID], [_item("agent", payload), payload])

    assert result.stdout.splitlines() == [
        "  ◆ ]52;c;aGk=[1Aok",
        "No result. Last output:",
        "    ]52;c;aGk=[1Aok",
    ]


@pytest.mark.parametrize(
    "result_event,exit_code",
    [
        pytest.param(_result("completed", ok=True), 0, id="ended"),
        pytest.param(_result("timeout", ok=False), 2, id="timeout"),
        pytest.param(None, 1, id="no_result"),
    ],
)
def test_logs_json(invoke: Invoker, result_event: dict[str, Any] | None, exit_code: int) -> None:
    events = _LOG_EVENTS + ([result_event] if result_event else [])

    result = invoke(run.tasks_logs, [_RUN_ID, "--follow", "--json"], events)

    report = json.loads(result.stdout)
    assert (result.exit_code, report["exit_code"]) == (exit_code, exit_code)
    assert [item["kind"] for item in report["items"]] == ["user", "tool", "tool", "error", "agent"]
    assert report["issues"] == ["MCP server didn't connect (CONNECT_TIMEOUT after 30000ms)"]
    assert report["notices"] == ["The sandbox image may be building"]
    assert any("tasks:funnel" in hint for hint in report["hints"])
    assert invoke.commands[0][-1] == "--follow"
