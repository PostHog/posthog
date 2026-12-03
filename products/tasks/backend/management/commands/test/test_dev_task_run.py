from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.models import Organization, Team, User
from posthog.storage.object_storage import ObjectStorageError

from products.tasks.backend.facade.profiles import GithubAccess, TaskRunOptions
from products.tasks.backend.logic.run_log_view import view_of
from products.tasks.backend.logic.services.dev_task_run import POLL_SECONDS, Snapshot, Turn, watch
from products.tasks.backend.models import Task, TaskRun

SERVICE = "products.tasks.backend.logic.services.dev_task_run"
PROMPT = "Fetch the project name, then reply PONG <name>."


def _notification(method: str | None, params: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    notification: dict[str, Any] = {"jsonrpc": "2.0", **extra}
    if method is not None:
        notification["method"] = method
    if params is not None:
        notification["params"] = params
    return {"type": "notification", "timestamp": "2026-11-30T09:00:00Z", "notification": notification}


def _update(update: dict[str, Any]) -> dict[str, Any]:
    return _notification("session/update", {"sessionId": "s-1", "update": update})


def _tool(call_id: str, name: str, raw_input: dict[str, Any], *, failed: bool = False) -> list[dict[str, Any]]:
    meta = {"claudeCode": {"toolName": name}}
    output = {"isError": failed, "content": [{"type": "text", "text": "boom" if failed else "ok"}]}
    return [
        _update(
            {"_meta": meta, "toolCallId": call_id, "sessionUpdate": "tool_call", "rawInput": {}, "status": "pending"}
        ),
        _update({"_meta": meta, "toolCallId": call_id, "sessionUpdate": "tool_call_update", "rawInput": raw_input}),
        _update(
            {
                "_meta": meta,
                "toolCallId": call_id,
                "sessionUpdate": "tool_call_update",
                "status": "completed",
                "rawOutput": output,
                "content": [
                    {"type": "content", "content": {"type": "text", "text": "Error: boom" if failed else "ok"}}
                ],
            }
        ),
    ]


def _agent(text: str, kind: str = "agent_message") -> dict[str, Any]:
    return _update({"sessionUpdate": kind, "content": {"type": "text", "text": text}})


def _prompt(text: str) -> dict[str, Any]:
    return _update({"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": text}})


def _progress(label: str, status: str) -> dict[str, Any]:
    return _notification("_posthog/progress", {"step": "sandbox", "status": status, "label": label})


def _stop(reason: str, **meta: Any) -> dict[str, Any]:
    return _notification(None, id=2, result={"stopReason": reason, **({"_meta": meta} if meta else {})})


def _pi(event_type: str, **fields: Any) -> dict[str, Any]:
    return {"type": "pi_event", "event": {"type": event_type, "timestamp": 1, **fields}}


PI_PONG_LOG = [
    _pi("user_message", id="m-1", content=[{"type": "text", "text": PROMPT}]),
    _pi(
        "tool_call_started", toolCall={"id": "t-1", "title": "bash", "status": "pending", "rawInput": {"command": "ls"}}
    ),
    _pi("tool_call_updated", toolCall={"id": "t-1", "status": "completed"}),
    *[_pi("assistant_message_chunk", content={"type": "text", "text": text}) for text in ("PONG", " Hedge", "box")],
    _pi("turn_completed", stopReason="stop"),
]

PONG_LOG = [
    _progress("Setting up sandbox", "in_progress"),
    _progress("Sandbox ready", "completed"),
    _notification("_posthog/console", {"level": "debug", "message": "Agent version: 9.9.9"}),
    _prompt(PROMPT),
    *_tool("toolu_a", "mcp__posthog__exec", {"command": "call project-get {}", "context": "project name"}),
    _notification("session/update", {"sessionId": "s-1", "update": {"sessionUpdate": "usage_update", "used": 10}}),
    _agent("PONG Hedgebox"),
    _stop("end_turn"),
    _notification("_posthog/turn_complete", {"stopReason": "end_turn"}),
]

MCP_TIMEOUT_LOG = [
    _prompt(PROMPT),
    *_tool("toolu_b", "mcp__posthog-code-tools__task_summary_update", {"summary": "The posthog MCP server failed"}),
    _agent("The PostHog MCP server didn't connect: it timed out (CONNECT_TIMEOUT after 30000ms), so no project name."),
    _agent("Retry once the MCP server connects (`CONNECT_TIMEOUT`)."),
    _stop("end_turn"),
]


class TestRunLogView(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "pong_reply",
                PONG_LOG,
                [
                    ("progress", "Setting up sandbox"),
                    ("progress", "Sandbox ready"),
                    ("user", PROMPT),
                    ("tool", "posthog.exec call project-get {}"),
                    ("agent", "PONG Hedgebox"),
                    ("turn", "turn ended"),
                ],
            ),
            (
                "mcp_connect_timeout",
                MCP_TIMEOUT_LOG,
                [
                    ("user", PROMPT),
                    ("tool", "posthog-code-tools.task_summary_update The posthog MCP server failed"),
                    ("agent", MCP_TIMEOUT_LOG[4]["notification"]["params"]["update"]["content"]["text"]),
                    ("error", "MCP server didn't connect (CONNECT_TIMEOUT after 30000ms)"),
                    ("agent", "Retry once the MCP server connects (`CONNECT_TIMEOUT`)."),
                    ("turn", "turn ended"),
                ],
            ),
            (
                "failures",
                [
                    _progress("Setting up sandbox", "failed"),
                    _notification("_posthog/console", {"level": "warn", "message": "Gateway slow\nmore detail"}),
                    *_tool("toolu_c", "Bash", {"command": "ls /missing"}, failed=True),
                    _notification("_posthog/error", {"message": "model unavailable", "errorCategory": "agent_error"}),
                    _stop("cancelled", interruptReason="budget_exhausted"),
                ],
                [
                    ("error", "Setting up sandbox (failed)"),
                    ("warning", "Gateway slow"),
                    ("tool", "Bash ls /missing"),
                    ("error", "agent_error: model unavailable"),
                    ("error", "turn stopped: cancelled (budget_exhausted)"),
                ],
            ),
            (
                "pi_run",
                PI_PONG_LOG,
                [("user", PROMPT), ("tool", "bash ls"), ("agent", "PONG Hedgebox"), ("turn", "turn ended")],
            ),
            (
                "errno_and_mcp_on_different_console_lines",
                [
                    _notification(
                        "_posthog/console",
                        {
                            "level": "debug",
                            "message": "Waiting for pending MCP servers\nPOST /api/x failed: ECONNRESET",
                        },
                    )
                ],
                [],
            ),
            (
                "late_update_after_tool_completed",
                [
                    *_tool("toolu_f", "Bash", {"command": "ls"}),
                    _update({"toolCallId": "toolu_f", "sessionUpdate": "tool_call_update", "_meta": {}}),
                ],
                [("tool", "Bash ls")],
            ),
            (
                "subagent_text_and_unfinished_tool",
                [
                    _update(
                        {
                            "sessionUpdate": "agent_message",
                            "_meta": {"claudeCode": {"parentToolCallId": "toolu_parent"}},
                            "content": {"type": "text", "text": "child text"},
                        }
                    ),
                    *_tool("toolu_d", "Read", {"file_path": "/tmp/workspace/a.py"})[:2],
                ],
                [("tool", "Read /tmp/workspace/a.py")],
            ),
        ]
    )
    def test_items(self, _name: str, entries: list[dict[str, Any]], expected: list[tuple[str, str]]) -> None:
        items = view_of(entries, final=True)

        self.assertEqual([(item["kind"], item["text"]) for item in items], expected)

    def test_failed_tool_keeps_its_error(self) -> None:
        items = view_of(_tool("toolu_e", "Bash", {"command": "false"}, failed=True), final=False)

        self.assertEqual((items[0]["status"], items[0]["detail"]), ("failed", "Error: boom"))

    def test_items_only_grow_as_the_log_grows(self) -> None:
        for size in range(len(PONG_LOG)):
            shorter = view_of(PONG_LOG[:size], final=False)
            longer = view_of(PONG_LOG[: size + 1], final=False)
            self.assertEqual(longer[: len(shorter)], shorter)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


OPEN_TURN = Turn(finished=False, reply=None, error=None)
PONG_TURN = Turn(finished=True, reply="PONG Hedgebox", error=None)


def _snapshot(
    status: str,
    entries: list[dict[str, Any]],
    turn: Turn = OPEN_TURN,
    *,
    terminal: bool = False,
    error: str | None = None,
) -> Snapshot:
    return Snapshot(
        status=status,
        stage=None,
        error=error,
        created_at=timezone.now() - timedelta(seconds=42),
        terminal=terminal,
        turn=turn,
        items=view_of(entries, final=terminal),
    )


FREE_PLAN = "This run's model isn't included in the free plan."


class TestWatch(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "completed",
                [_snapshot("queued", []), _snapshot("completed", PONG_LOG, PONG_TURN, terminal=True)],
                {"outcome": "completed", "ok": True, "reply": "PONG Hedgebox", "error": None},
            ),
            (
                "failed",
                [_snapshot("in_progress", []), _snapshot("failed", [], terminal=True, error=FREE_PLAN)],
                {"outcome": "failed", "ok": False, "reply": None, "error": FREE_PLAN},
            ),
            (
                "turn_completed_while_in_progress",
                [_snapshot("in_progress", PONG_LOG[:3]), _snapshot("in_progress", PONG_LOG, PONG_TURN)],
                {"outcome": "turn_completed", "ok": True, "reply": "PONG Hedgebox", "error": None},
            ),
            (
                "refused_turn",
                [_snapshot("in_progress", [], Turn(finished=True, reply=None, error="the model refused this turn"))],
                {"outcome": "turn_completed", "ok": False, "reply": None, "error": "the model refused this turn"},
            ),
            (
                "timeout",
                [_snapshot("in_progress", PONG_LOG[:3])] * 5,
                {"outcome": "timeout", "ok": False, "reply": None, "error": None},
            ),
        ]
    )
    def test_result(self, _name: str, snapshots: list[Snapshot], expected: dict[str, Any]) -> None:
        events = self._watch(snapshots, timeout_seconds=6)

        result = events[-1]
        self.assertEqual({key: result[key] for key in expected}, expected)
        self.assertEqual(result["event"], "result")

    @parameterized.expand(
        [
            ("slow_setup", [_snapshot("in_progress", PONG_LOG[:1])] * 15 + [_snapshot("in_progress", PONG_LOG[:2])], 1),
            ("fast_setup", [_snapshot("in_progress", PONG_LOG[:1])] * 9 + [_snapshot("in_progress", PONG_LOG[:2])], 0),
            ("setup_never_seen", [_snapshot("queued", [])] * 15, 0),
        ]
    )
    def test_sandbox_build_notice(self, _name: str, snapshots: list[Snapshot], count: int) -> None:
        events = self._watch(snapshots, timeout_seconds=(len(snapshots) - 1) * POLL_SECONDS)

        self.assertEqual(len([event for event in events if event["event"] == "notice"]), count)

    def test_retries_after_a_failed_read(self) -> None:
        snapshots = iter([_snapshot("completed", PONG_LOG, PONG_TURN, terminal=True)])
        reads: list[int] = []

        def read() -> Snapshot:
            reads.append(1)
            if len(reads) == 1:
                raise ObjectStorageError("storage is down")
            return next(snapshots)

        events: list[dict[str, Any]] = []
        clock = FakeClock()
        ok = watch(read, events.append, kinds=None, timeout_seconds=60, clock=clock, sleep=clock.sleep)

        self.assertEqual((ok, events[0]["kind"], events[-1]["outcome"]), (True, "warning", "completed"))

    def test_streams_status_changes_and_selected_items_once(self) -> None:
        snapshots = [
            _snapshot("queued", []),
            _snapshot("queued", []),
            _snapshot("in_progress", PONG_LOG[:2]),
            _snapshot("completed", PONG_LOG, PONG_TURN, terminal=True),
        ]

        events = self._watch(snapshots, timeout_seconds=60, kinds=frozenset({"progress"}))

        self.assertEqual(
            [(event["event"], event.get("status") or event.get("text")) for event in events[:-1]],
            [
                ("status", "queued"),
                ("item", "Setting up sandbox"),
                ("item", "Sandbox ready"),
                ("status", "in_progress"),
                ("status", "completed"),
            ],
        )
        self.assertEqual(events[0]["elapsed_seconds"], 42)

    def _watch(
        self, snapshots: list[Snapshot], *, timeout_seconds: float, kinds: frozenset[str] | None = None
    ) -> list[dict[str, Any]]:
        remaining = iter(snapshots)
        events: list[dict[str, Any]] = []
        clock = FakeClock()
        watch(
            lambda: next(remaining),
            events.append,
            kinds=kinds,
            timeout_seconds=timeout_seconds,
            clock=clock,
            sleep=clock.sleep,
        )
        return events


def _jsonl(entries: list[dict[str, Any]]) -> str:
    return "".join(f"{json.dumps(entry)}\n" for entry in entries)


class TestDevTaskRunCommand(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.organization = Organization.objects.create(name="Org")
        self.team = Team.objects.create(organization=self.organization, name="Team")
        self.user = User.objects.create_and_join(self.organization, "dev@example.com", "password")

    def _call(self, *args: str) -> tuple[list[dict[str, Any]], int]:
        out = StringIO()
        code = 0
        try:
            call_command("dev_task_run", *args, stdout=out)
        except SystemExit as exit:
            code = int(exit.code or 0)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual({line.pop("dev_task_run") for line in lines}, {1})
        return lines, code

    @override_settings(DEBUG=False)
    def test_refuses_outside_debug(self) -> None:
        with patch(f"{SERVICE}.create_and_run_task") as create:
            events, code = self._call("run", "hello")

        self.assertEqual((events[0]["event"], code, create.called), ("error", 2, False))

    @parameterized.expand(
        [
            ("with_github", [], None),
            ("without_github", ["--no-github"], TaskRunOptions(github_access=GithubAccess.NONE)),
        ]
    )
    @override_settings(DEBUG=True)
    def test_run_creates_a_task_for_the_first_user_and_team(
        self, _name: str, extra_args: list[str], options: TaskRunOptions | None
    ) -> None:
        task_id, run_id = uuid4(), uuid4()
        created = SimpleNamespace(task_id=task_id, team_id=self.team.id, latest_run=SimpleNamespace(id=run_id))
        with patch(f"{SERVICE}.create_and_run_task", return_value=created) as create:
            events, code = self._call("run", "Say hi\nthen stop", "--repo", "posthog/posthog", *extra_args)

        expected = {"task_id": str(task_id), "run_id": str(run_id), "team_id": self.team.id}
        self.assertEqual((events, code), ([{"event": "created", **expected, "user_email": "dev@example.com"}], 0))
        kwargs = create.call_args.kwargs
        self.assertEqual(
            (
                kwargs["team"],
                kwargs["user_id"],
                kwargs["title"],
                kwargs["repository"],
                kwargs["create_pr"],
                kwargs["options"],
            ),
            (self.team, self.user.id, "Say hi", "posthog/posthog", False, options),
        )

    @parameterized.expand(
        [
            (
                "unknown_user",
                ["run", "hi", "--user-email", "nobody@example.com"],
                "no local user with email nobody@example.com",
            ),
            ("unknown_team", ["run", "hi", "--team-id", "999999"], "dev@example.com has no team 999999"),
            (
                "unknown_run",
                ["logs", "00000000-0000-0000-0000-000000000001"],
                "no task run 00000000-0000-0000-0000-000000000001",
            ),
        ]
    )
    @override_settings(DEBUG=True)
    def test_reports_what_it_cannot_find(self, _name: str, args: list[str], message: str) -> None:
        events, code = self._call(*args)

        self.assertEqual((events, code), ([{"event": "error", "message": message}], 1))

    @parameterized.expand(
        [
            ("completed_run", TaskRun.Status.COMPLETED, PONG_LOG, "completed", True, "PONG Hedgebox", None),
            ("turn_done_run_open", TaskRun.Status.IN_PROGRESS, PONG_LOG, "turn_completed", True, "PONG Hedgebox", None),
            (
                "refused_turn",
                TaskRun.Status.IN_PROGRESS,
                [_prompt(PROMPT), _stop("refusal")],
                "turn_completed",
                False,
                None,
                "the model refused this turn",
            ),
            ("turn_still_open", TaskRun.Status.IN_PROGRESS, PONG_LOG[:4], None, False, None, None),
            (
                "refused_follow_up",
                TaskRun.Status.IN_PROGRESS,
                [*PONG_LOG, _prompt("again"), _stop("refusal")],
                "turn_completed",
                False,
                None,
                "the model refused this turn",
            ),
            (
                "stopped_turn",
                TaskRun.Status.IN_PROGRESS,
                [_prompt(PROMPT), _agent("partial"), _stop("max_tokens")],
                "turn_completed",
                False,
                None,
                "the turn stopped: max_tokens",
            ),
            (
                "error_in_an_earlier_turn",
                TaskRun.Status.IN_PROGRESS,
                [_prompt(PROMPT), _notification("_posthog/error", {"message": "boom"}), _stop("end_turn"), *PONG_LOG],
                "turn_completed",
                True,
                "PONG Hedgebox",
                None,
            ),
            ("follow_up_turn_open", TaskRun.Status.IN_PROGRESS, [*PONG_LOG, _prompt("again")], None, False, None, None),
        ]
    )
    @override_settings(DEBUG=True)
    def test_logs_reads_the_turn_from_storage(
        self,
        _name: str,
        status: str,
        entries: list[dict[str, Any]],
        outcome: str | None,
        ok: bool,
        reply: str | None,
        error: str | None,
    ) -> None:
        task = Task.objects.create(
            team=self.team, title="t", description="d", origin_product=Task.OriginProduct.USER_CREATED
        )
        run = TaskRun.objects.create(task=task, team=self.team, status=status)
        with patch("products.tasks.backend.storage.object_storage.read", return_value=_jsonl(entries) + "not json\n"):
            events, code = self._call("logs", str(run.id))

        self.assertEqual(code, 0)
        self.assertEqual(
            events[0], {"event": "run", "run_id": str(run.id), "task_id": str(task.id), "team_id": self.team.id}
        )
        result = events[-1]
        self.assertEqual(
            (result["outcome"], result["ok"], result["reply"], result["error"]), (outcome, ok, reply, error)
        )
        self.assertEqual(len(events), len(view_of(entries, final=True)) + 2)
