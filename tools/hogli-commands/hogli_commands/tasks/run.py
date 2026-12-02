from __future__ import annotations

import re
import sys
import json
import shlex
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import click
from hogli.manifest import REPO_ROOT

from hogli_commands.devbox import coder
from hogli_commands.tasks import _shared

MANAGEMENT_COMMAND = "dev_task_run"
PROTOCOL_KEY = "dev_task_run"
PROTOCOL_VERSION = 1
SMOKE_PROMPT = (
    "Use the PostHog MCP to fetch the name of the current project, then reply with exactly: PONG <project name>."
)
SMOKE_REPLY = re.compile(r"PONG\s+(?!<)\S.*", re.DOTALL)
TIMEOUT_SECONDS_DEFAULT = 600
NOISE_TAIL_LINES = 15
EXIT_FAILED = 1
EXIT_TIMEOUT = 2

HINTS = (
    (
        "isn't included in the free plan",
        "The local org is on the free PostHog Code plan. Run `hogli tasks:doctor` and apply its org_plan fix.",
    ),
    (
        "AI gateway isn't configured",
        "Run `hogli tasks:setup`, then re-activate flox and restart the stack.",
    ),
    (
        "Couldn't get a PostHog AI token",
        "Run `hogli tasks:doctor` to check the gateway dev token.",
    ),
    (
        "MCP server didn't connect",
        "The sandbox could not reach your MCP server. Run `hogli tasks:funnel status`, then `hogli tasks:doctor`.",
    ),
)

ITEM_STYLES: dict[str, tuple[str, str | None]] = {
    "progress": ("·", None),
    "user": (">", "cyan"),
    "agent": ("◆", "blue"),
    "tool": ("↳", None),
    "turn": ("─", None),
    "warning": ("!", "yellow"),
    "error": ("✗", "red"),
}

OnEvent = Callable[[dict[str, Any]], None]


@dataclass
class Collected:
    events: list[dict[str, Any]] = field(default_factory=list)
    noise: list[str] = field(default_factory=list)

    def first(self, name: str) -> dict[str, Any] | None:
        return next((event for event in self.events if event["event"] == name), None)

    def all(self, name: str) -> list[dict[str, Any]]:
        return [event for event in self.events if event["event"] == name]


@click.command(name="tasks:run", help="Start a Tasks cloud run on your local stack (exit 1 on failure, 2 on timeout).")
@click.argument("prompt", required=False)
@click.option("--repo", help="Repository as org/name. Without it, the run has no repository.")
@click.option("--wait", is_flag=True, help="Follow the run until it ends and print the agent's reply.")
@click.option("--smoke", is_flag=True, help="Run the built-in PONG prompt (sandbox, AI gateway, MCP); implies --wait.")
@click.option("--timeout", "timeout_seconds", type=int, default=TIMEOUT_SECONDS_DEFAULT, show_default=True)
@click.option("--user-email", help="Run as this local user. Defaults to the first one.")
@click.option("--team-id", type=int, help="Run in this team. Defaults to the user's first team.")
@click.option("--devbox", "devbox_target", help="Run it on the stack on this devbox.")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON object at the end, for agents.")
def tasks_run(
    prompt: str | None,
    repo: str | None,
    wait: bool,
    smoke: bool,
    timeout_seconds: int,
    user_email: str | None,
    team_id: int | None,
    devbox_target: str | None,
    as_json: bool,
) -> None:
    if smoke == (prompt is not None):
        raise click.UsageError("Pass a PROMPT or --smoke, not both.")
    wait = wait or smoke
    args = ["run", SMOKE_PROMPT if prompt is None else prompt, "--timeout", str(timeout_seconds)]
    args += _optional("--repo", repo) + _optional("--user-email", user_email) + _optional("--team-id", team_id)
    if wait:
        args.append("--wait")
    collected = execute(args, devbox_target, as_json)
    report = run_report(collected, smoke=smoke, wait=wait)
    _finish(report, as_json, lambda: _print_run_footer(collected, report, wait=wait))


@click.command(name="tasks:logs", help="Print a Tasks run's conversation: replies, tool calls and errors.")
@click.argument("run_id")
@click.option("--follow", is_flag=True, help="Keep printing until the run ends.")
@click.option("--timeout", "timeout_seconds", type=int, default=TIMEOUT_SECONDS_DEFAULT, show_default=True)
@click.option("--devbox", "devbox_target", help="Read it from the stack on this devbox.")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON object at the end, for agents.")
def tasks_logs(run_id: str, follow: bool, timeout_seconds: int, devbox_target: str | None, as_json: bool) -> None:
    args = ["logs", run_id, "--timeout", str(timeout_seconds)] + (["--follow"] if follow else [])
    collected = execute(args, devbox_target, as_json)
    report = logs_report(collected)
    _finish(report, as_json, lambda: _print_logs_footer(collected, report))


def execute(args: list[str], devbox_target: str | None, as_json: bool) -> Collected:
    devbox = _shared.resolve_devbox_or_name(devbox_target) if devbox_target else None
    command = management_command(args, devbox)
    try:
        process = subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as error:
        raise click.ClickException(f"could not start `{shlex.join(command)}`: {error}") from error
    assert process.stdout is not None
    try:
        return consume(process.stdout, None if as_json else render_event)
    finally:
        process.stdout.close()
        process.wait()


def management_command(args: list[str], devbox: str | None) -> list[str]:
    if devbox is None:
        return [sys.executable, "manage.py", MANAGEMENT_COMMAND, *args]
    return coder.ssh_command(devbox, ["python", "manage.py", MANAGEMENT_COMMAND, *args], in_flox=True)


def consume(lines: Iterable[str], on_event: OnEvent | None) -> Collected:
    collected = Collected()
    for line in lines:
        text = line.rstrip("\n")
        event = _parse_event(text)
        if event is None:
            if text.strip():
                collected.noise.append(text)
            continue
        collected.events.append(event)
        if on_event is not None:
            on_event(event)
    return collected


def _parse_event(text: str) -> dict[str, Any] | None:
    if not text.startswith("{"):
        return None
    try:
        event = json.loads(text)
    except ValueError:
        return None
    if not isinstance(event, dict) or event.pop(PROTOCOL_KEY, None) != PROTOCOL_VERSION:
        return None
    return event if isinstance(event.get("event"), str) else None


def run_report(collected: Collected, *, smoke: bool, wait: bool) -> dict[str, Any]:
    created = collected.first("created")
    report = _report(collected, created)
    report["user_email"] = (created or {}).get("user_email")
    if smoke:
        report["smoke"] = {"passed": smoke_passed(report["reply"]), "expected": "PONG <project name>"}
    report["exit_code"] = _run_exit_code(collected, report, wait=wait)
    report["ok"] = report["exit_code"] == 0
    return report


def logs_report(collected: Collected) -> dict[str, Any]:
    report = _report(collected, collected.first("run"))
    report["exit_code"] = _logs_exit_code(collected, report)
    report["ok"] = report["exit_code"] == 0
    return report


def _report(collected: Collected, header: dict[str, Any] | None) -> dict[str, Any]:
    header = header or {}
    result = collected.first("result") or {}
    items = [{key: value for key, value in item.items() if key != "event"} for item in collected.all("item")]
    errors = [event["message"] for event in collected.all("error")]
    issues = [item["text"] for item in items if item["kind"] == "error"]
    texts = [result.get("error") or "", *errors, *issues]
    return {
        "run_id": header.get("run_id"),
        "task_id": header.get("task_id"),
        "team_id": header.get("team_id"),
        **{key: result.get(key) for key in ("outcome", "status", "stage", "elapsed_seconds", "reply", "error")},
        "run_ok": bool(result.get("ok")),
        "items": items,
        "errors": errors,
        "issues": issues,
        "hints": [hint for marker, hint in HINTS if any(marker in text for text in texts)],
    }


def _run_exit_code(collected: Collected, report: dict[str, Any], *, wait: bool) -> int:
    if report["run_id"] is None or collected.first("error") is not None:
        return EXIT_FAILED
    if not wait:
        return 0
    if report["outcome"] == "timeout":
        return EXIT_TIMEOUT
    if not report["run_ok"]:
        return EXIT_FAILED
    if "smoke" in report and not report["smoke"]["passed"]:
        return EXIT_FAILED
    return 0


def _logs_exit_code(collected: Collected, report: dict[str, Any]) -> int:
    if collected.first("error") is not None or collected.first("result") is None:
        return EXIT_FAILED
    if report["outcome"] == "timeout":
        return EXIT_TIMEOUT
    return 0


def smoke_passed(reply: object) -> bool:
    return isinstance(reply, str) and SMOKE_REPLY.fullmatch(reply.strip().strip("`").strip()) is not None


def _optional(flag: str, value: object) -> list[str]:
    return [] if value is None else [flag, str(value)]


def _finish(report: dict[str, Any], as_json: bool, print_footer: Callable[[], None]) -> None:
    if as_json:
        _shared.echo(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print_footer()
    raise SystemExit(report["exit_code"])


def render_event(event: dict[str, Any]) -> None:
    kind = event["event"]
    if kind == "created":
        _shared.print_done(f"Created task {event['task_id']} as {event['user_email']} in team {event['team_id']}")
        _shared.echo(f"  Run {click.style(event['run_id'], bold=True)}")
    elif kind == "run":
        _shared.echo(click.style(f"Run {event['run_id']} (task {event['task_id']})", bold=True))
    elif kind == "status":
        stage = f" · {event['stage']}" if event.get("stage") else ""
        _shared.echo(click.style(f"  [{_elapsed(event)}] {event['status']}{stage}", dim=True))
    elif kind == "item":
        render_item(event)
    elif kind == "error":
        _shared.echo(f"  {click.style('✗', fg='red')} {event['message']}")


def render_item(item: dict[str, Any]) -> None:
    mark, color = ITEM_STYLES.get(item["kind"], ("·", None))
    text = item["text"]
    if item["kind"] == "tool" and item.get("status") != "completed":
        color = "red" if item.get("status") == "failed" else "yellow"
        text = f"{text} ({item.get('status')})" + (f": {item['detail']}" if item.get("detail") else "")
    body = "\n    ".join(click.style(line, fg=color, dim=color is None) for line in text.splitlines() or [""])
    _shared.echo(f"  {click.style(mark, fg=color)} {body}")


def _print_run_footer(collected: Collected, report: dict[str, Any], *, wait: bool) -> None:
    if report["run_id"] is None:
        _print_failure(collected)
    elif not wait:
        _shared.echo(f"  Follow it: hogli tasks:logs {report['run_id']} --follow")
    else:
        _print_result(report)
        _print_failure(collected)
    _print_hints(report["hints"])


def _print_result(report: dict[str, Any]) -> None:
    elapsed = _elapsed(report)
    outcome = report["outcome"]
    if outcome is None:
        return
    if outcome == "timeout":
        _shared.print_check(False, f"Still {report['status']} after {elapsed}: gave up waiting")
        _shared.echo(f"  Keep following: hogli tasks:logs {report['run_id']} --follow")
        return
    if outcome == "turn_completed":
        summary = f"The agent's turn ended after {elapsed} (the run is still {report['status']})"
    else:
        summary = f"Run {outcome} after {elapsed}"
    _shared.print_check(report["run_ok"], summary)
    _print_error(report)
    if report.get("reply"):
        _shared.echo(click.style("  Reply:", bold=True))
        _shared.echo("    " + "\n    ".join(report["reply"].splitlines()))
    if "smoke" in report:
        passed = report["smoke"]["passed"]
        verdict = "passed" if passed else "failed: the reply is not `PONG <project name>`"
        _shared.print_check(passed, f"Smoke test {verdict}")


def _print_logs_footer(collected: Collected, report: dict[str, Any]) -> None:
    if report["outcome"] == "timeout":
        _shared.print_check(False, f"Still {report['status']} after {_elapsed(report)}: stopped following")
    elif report["status"] is not None:
        _shared.echo(click.style(f"Run is {report['status']} ({_elapsed(report)} since it was created)", bold=True))
        _print_error(report)
    _print_failure(collected)
    _print_hints(report["hints"])


def _print_error(report: dict[str, Any]) -> None:
    if report.get("error"):
        _shared.echo(f"  {click.style('Error:', fg='red', bold=True)} {report['error']}")


def _print_failure(collected: Collected) -> None:
    if collected.first("result") is not None or collected.first("error") is not None or not collected.noise:
        return
    _shared.echo(click.style("The management command printed no result. Its last output:", fg="red"))
    for line in collected.noise[-NOISE_TAIL_LINES:]:
        _shared.echo(f"    {line}")


def _print_hints(hints: list[str]) -> None:
    _shared.print_remaining({hint: hint for hint in hints})


def _elapsed(event: dict[str, Any]) -> str:
    seconds = event.get("elapsed_seconds")
    if not isinstance(seconds, int):
        return "?"
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m{seconds:02d}s" if minutes else f"{seconds}s"
