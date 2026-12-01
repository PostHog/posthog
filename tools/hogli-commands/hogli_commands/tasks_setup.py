from __future__ import annotations

import os
import re
import sys
import json
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import click
from hogli.manifest import REPO_ROOT

from hogli_commands import env_file, gateway, posthog_auth
from hogli_commands.devbox import coder

ENV = ".env"
ENV_LOCAL = ".env.local"
ENV_EXAMPLE = ".env.example"
DISABLE_MARKER = "# disabled by hogli tasks:setup: "
HEADER = "# Local Tasks sandboxes on Modal (written by hogli tasks:setup)"

PROVIDER = "MODAL_DOCKER"
GATEWAY_URL = "https://ai-gateway.us.posthog.com"
GATEWAY_PRODUCT = "posthog_code"
TOKEN_KEY = "SANDBOX_AI_GATEWAY_DEV_TOKEN"
TOKEN_TTL_SECONDS = 7 * 24 * 60 * 60
TOKEN_REFRESH_WINDOW = timedelta(days=1)
MODAL_KEYS = ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
SECRET_KEYS = frozenset({*MODAL_KEYS, TOKEN_KEY})
MODAL_REASON = "shared Modal dev token"
OP_ITEM = "op://General/Modal Development Token"
OP_TIMEOUT_SECONDS = 30
LOCAL_HOSTS = ("localhost", "127.0.0.1", "host.docker.internal")
LEGACY_KEYS = ("SANDBOX_LLM_GATEWAY_URL", "SANDBOX_AI_GATEWAY_WORKER_URL")

MODAL_STEP = (
    "Fill in MODAL_TOKEN_ID and MODAL_TOKEN_SECRET from 'Modal Development Token' in the General vault of "
    "PostHog's 1Password, or install the 1Password CLI (https://developer.1password.com/docs/cli/get-started/) and sign in, then re-run."
)
FUNNEL_STEP = (
    "Set SANDBOX_API_URL and SANDBOX_MCP_URL: connect Tailscale and re-run, "
    "or pass --funnel-host <machine>.<tailnet>.ts.net when the Funnel runs on another machine."
)
RESTART_TEXT = "Restart to pick these up: re-activate flox (this shell still holds the old .env values), then run:"
RESTART_COMMAND = "hogli stop && hogli up -d"
OUTPUT_WIDTH = 100
VALUES_WIDTH = 60
REASON_INDENT = " " * 11

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")

Action = Literal["add", "update", "disable", "keep", "manual"]
NO_CHANGE_ACTIONS: tuple[Action, ...] = ("keep", "manual")
ACTION_STYLES: dict[Action, dict[str, Any]] = {
    "add": {"fg": "green"},
    "update": {"fg": "yellow"},
    "disable": {"fg": "red"},
    "manual": {"fg": "magenta"},
    "keep": {"dim": True},
}
SUMMARY_LABELS: dict[Action, str] = {
    "add": "to add",
    "update": "to update",
    "disable": "to disable",
    "manual": "to fill in by hand",
    "keep": "unchanged",
}


@dataclass(frozen=True)
class Desired:
    value: str | None
    reason: str
    overwrite_ok: bool = False
    manual: bool = False


@dataclass(frozen=True)
class Row:
    key: str
    file: str
    current: str | None
    new: str | None
    action: Action
    reason: str
    needs_force: bool = False


@dataclass(frozen=True)
class Plan:
    rows: tuple[Row, ...]
    remaining: Mapping[str, str]
    funnel_dns: str | None
    verified_token: str | None

    @property
    def changes(self) -> tuple[Row, ...]:
        return tuple(row for row in self.rows if row.action not in NO_CHANGE_ACTIONS)


@dataclass(frozen=True)
class Check:
    label: str
    topic: str
    step: str | None

    @property
    def ok(self) -> bool:
        return self.step is None


@dataclass(frozen=True)
class Write:
    file: str
    backup: str | None


@dataclass(frozen=True)
class Outcome:
    remaining: Mapping[str, str]
    checks: tuple[Check, ...]
    writes: tuple[Write, ...]
    dry_run: bool


def _validate_funnel_host(_context: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    if value is None:
        return None
    host = value.strip().rstrip(".").lower()
    if not _HOST_RE.match(host):
        raise click.BadParameter(f"expected a DNS name like machine.tailnet.ts.net, got {value!r}")
    return host


@click.command(name="tasks:setup", help="Configure your env files so local Tasks runs use Modal sandboxes.")
@click.option("--dry-run", is_flag=True, help="Print the plan and change nothing.")
@click.option("--yes", is_flag=True, help="Apply the plan without asking. Required without a terminal.")
@click.option("--force", is_flag=True, help="Allow replacing values you set yourself.")
@click.option(
    "--non-interactive",
    is_flag=True,
    help="Never prompt or open a browser, and exit 1 when manual steps remain.",
)
@click.option("--refresh-token", is_flag=True, help="Mint a new gateway dev token even if the current one is live.")
@click.option(
    "--token-stdin",
    is_flag=True,
    help="Read a live gateway dev token from stdin instead of checking or minting one.",
)
@click.option(
    "--funnel-host",
    callback=_validate_funnel_host,
    help="Tailscale Funnel host, for when the Funnel runs on another machine such as your laptop.",
)
@click.option("--verbose", is_flag=True, help="Also list the keys that stay unchanged.")
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help=(
        "Print the plan, checks and manual steps as JSON, with secrets masked. Never prompts or opens a "
        "browser; pass --yes to apply. Usage errors exit 2 with no JSON."
    ),
)
def tasks_setup(
    dry_run: bool,
    yes: bool,
    force: bool,
    non_interactive: bool,
    refresh_token: bool,
    token_stdin: bool,
    funnel_host: str | None,
    verbose: bool,
    as_json: bool,
) -> None:
    if token_stdin and refresh_token:
        raise click.UsageError("--token-stdin and --refresh-token cannot be used together.")
    supplied_token = _read_supplied_token() if token_stdin else None
    root = Path(REPO_ROOT)
    texts = _read_env(root)
    unattended = non_interactive or as_json
    plan = build_plan(
        texts,
        env_file.read(root / ENV_EXAMPLE),
        os.environ,
        funnel_host,
        refresh_token,
        unattended,
        supplied_token=supplied_token,
    )
    if not as_json:
        _print_plan(plan, verbose=verbose)

    remaining = dict(plan.remaining)
    if dry_run:
        _render(plan, Outcome(remaining, (), (), dry_run=True), as_json=as_json)
        return
    writes: tuple[Write, ...] = ()
    if plan.changes:
        _confirm(plan.changes, interactive=not unattended and _terminal(), yes=yes, force=force)
        assign, disable = _edits(plan.changes)
        mint_row = next((row for row in plan.changes if row.key == TOKEN_KEY and row.new is None), None)
        if mint_row is not None:
            token = _mint_token(remaining)
            if token is not None:
                assign[mint_row.file][TOKEN_KEY] = token
        writes = _apply(root, texts, assign, disable, on_write=_ignore_write if as_json else _print_write)

    final = _parsed(_read_env(root))
    checks = _checks(final, plan.funnel_dns, plan.verified_token)
    for check in checks:
        if check.step is not None:
            remaining.setdefault(check.topic, check.step)
    _render(plan, Outcome(remaining, checks, writes, dry_run=False), as_json=as_json)
    if non_interactive and remaining:
        raise SystemExit(1)


def _terminal() -> bool:
    return sys.stdin.isatty()


def _read_supplied_token() -> str:
    if _terminal():
        raise click.UsageError("--token-stdin reads a piped token. Pipe it in, so it is not typed into the terminal.")
    token = sys.stdin.readline().strip()
    if not _writable_token(token):
        raise click.UsageError("--token-stdin expects a phe_ gateway dev token on stdin.")
    return token


def _writable_token(token: str) -> bool:
    return token.startswith("phe_") and env_file.is_safe_value(token)


def _read_env(root: Path) -> dict[str, str]:
    return {name: env_file.read(root / name) for name in (ENV, ENV_LOCAL)}


def _parsed(texts: Mapping[str, str]) -> dict[str, dict[str, list[str]]]:
    return {name: env_file.values(text) for name, text in texts.items()}


def env_value(root: Path, key: str) -> str | None:
    return _effective(_parsed(_read_env(root)), key)


def ensure_local_token(root: Path, non_interactive: bool) -> tuple[str | None, dict[str, str]]:
    texts = _read_env(root)
    parsed = _parsed(texts)
    token = _effective(parsed, TOKEN_KEY) or os.environ.get(TOKEN_KEY)
    problem = _token_refresh_reason(token, False)
    if problem is None:
        return token, {}
    if non_interactive:
        return None, {"token": _token_step(problem)}
    remaining: dict[str, str] = {}
    minted = _mint_token(remaining)
    if minted is None:
        return None, remaining
    assign: dict[str, dict[str, str]] = {ENV: {}, ENV_LOCAL: {}}
    assign[ENV if TOKEN_KEY in parsed[ENV] else ENV_LOCAL][TOKEN_KEY] = minted
    _apply(root, texts, assign, {ENV: set(), ENV_LOCAL: set()}, on_write=_print_write)
    return minted, remaining


def build_plan(
    texts: Mapping[str, str],
    example: str,
    environ: Mapping[str, str],
    funnel_host: str | None,
    refresh_token: bool,
    non_interactive: bool,
    supplied_token: str | None = None,
) -> Plan:
    parsed = _parsed(texts)
    current = {key: _effective(parsed, key) for key in (*MODAL_KEYS, TOKEN_KEY, "SANDBOX_AI_GATEWAY_PRODUCTS")}
    remaining: dict[str, str] = {}

    desired: dict[str, Desired] = {"SANDBOX_PROVIDER": Desired(PROVIDER, "Modal sandboxes, like production")}
    desired.update(_modal_desired(current, remaining))
    desired["SANDBOX_AI_GATEWAY_URL"] = Desired(GATEWAY_URL, "production AI gateway")
    desired["SANDBOX_AI_GATEWAY_PRODUCTS"] = _products_desired(current["SANDBOX_AI_GATEWAY_PRODUCTS"])
    token = _token_desired(current[TOKEN_KEY], refresh_token, non_interactive, remaining, supplied_token)
    if token is not None:
        desired[TOKEN_KEY] = token

    funnel_dns = funnel_host or coder.tailscale_self_dns()
    if funnel_dns is None:
        remaining["funnel"] = FUNNEL_STEP
    else:
        desired["SANDBOX_API_URL"] = Desired(f"https://{funnel_dns}", "Tailscale Funnel on port 443")
        desired["SANDBOX_MCP_URL"] = Desired(f"https://{funnel_dns}:10000/mcp", "Tailscale Funnel on port 10000")

    example_values = env_file.values(example)
    rows = [_row(parsed, key, want, example_values.get(key, [])) for key, want in desired.items()]
    unsafe = [row for row in rows if row.new is not None and not env_file.is_safe_value(row.new)]
    for row in unsafe:
        remaining[f"unsafe:{row.key}"] = (
            f"Set {row.key} in {row.file} by hand: it holds characters hogli does not write unquoted."
        )
    rows = [row for row in rows if row not in unsafe]
    rows.extend(_disable_rows(parsed))
    remaining.update(_shell_overrides(parsed, environ, desired))
    verified_token = token.value if token is not None and "token" not in remaining else None
    return Plan(rows=tuple(rows), remaining=remaining, funnel_dns=funnel_dns, verified_token=verified_token)


def _effective(parsed: Mapping[str, Mapping[str, list[str]]], key: str) -> str | None:
    if parsed[ENV].get(key, [""])[-1]:
        return parsed[ENV][key][-1]
    if key in parsed[ENV_LOCAL]:
        return parsed[ENV_LOCAL][key][0]
    if key in parsed[ENV]:
        return parsed[ENV][key][-1]
    return None


def _row(parsed: Mapping[str, Mapping[str, list[str]]], key: str, want: Desired, defaults: list[str]) -> Row:
    file = ENV if key in parsed[ENV] else ENV_LOCAL
    current = _effective(parsed, key)
    if want.manual:
        return Row(key, file, current, None, "manual", want.reason)
    if current is None:
        return Row(key, file, None, want.value, "add", want.reason)
    if current == want.value:
        return Row(key, file, current, want.value, "keep", want.reason)
    needs_force = bool(current) and not want.overwrite_ok and current not in defaults
    return Row(key, file, current, want.value, "update", want.reason, needs_force)


def _shell_overrides(
    parsed: Mapping[str, Mapping[str, list[str]]], environ: Mapping[str, str], desired: Mapping[str, Desired]
) -> dict[str, str]:
    exported = {key: value for key, value in environ.items() if _effective(parsed, key) is None}
    stale = [
        key for key, want in desired.items() if not want.manual and key in exported and exported[key] != want.value
    ]
    stale += [key for key in LEGACY_KEYS if key in exported and _disable_reason(key, exported[key])]
    return {
        f"shell:{key}": (
            f"{key} is exported in this shell but no env file sets it: re-activate flox, "
            "or unset it in your shell profile if it is set there."
        )
        for key in stale
    }


def _disable_rows(parsed: Mapping[str, Mapping[str, list[str]]]) -> list[Row]:
    rows: list[Row] = []
    for file in (ENV, ENV_LOCAL):
        for key in LEGACY_KEYS:
            if key not in parsed[file]:
                continue
            value = parsed[file][key][-1]
            reason = _disable_reason(key, value)
            if reason is not None:
                rows.append(Row(key, file, value, None, "disable", reason))
    return rows


def _disable_reason(key: str, value: str) -> str | None:
    if key == "SANDBOX_LLM_GATEWAY_URL":
        return "the legacy LLM gateway is retired for local runs"
    assert key == "SANDBOX_AI_GATEWAY_WORKER_URL"
    if any(host in value for host in LOCAL_HOSTS):
        return "points at a local gateway"
    return None


def _modal_desired(current: Mapping[str, str | None], remaining: dict[str, str]) -> dict[str, Desired]:
    if all(current[key] for key in MODAL_KEYS):
        return {key: Desired(current[key], MODAL_REASON) for key in MODAL_KEYS}
    tokens = _op_read_modal()
    if tokens is not None:
        return {key: Desired(tokens[key], f"{MODAL_REASON} from 1Password") for key in MODAL_KEYS}
    remaining["modal"] = MODAL_STEP
    return {
        key: Desired(current[key], MODAL_REASON)
        if current[key]
        else Desired(None, "missing: fill in from 'Modal Development Token' in 1Password", manual=True)
        for key in MODAL_KEYS
    }


def _op_read_modal() -> dict[str, str] | None:
    op = shutil.which("op")
    if op is None:
        return None
    tokens: dict[str, str] = {}
    for key in MODAL_KEYS:
        try:
            completed = subprocess.run(
                [op, "read", f"{OP_ITEM}/{key}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=OP_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        value = completed.stdout.strip()
        if completed.returncode != 0 or not value:
            return None
        if not env_file.is_safe_value(value):
            raise click.ClickException(f"1Password returned a {key} that cannot be written to an env file safely.")
        tokens[key] = value
    return tokens


def _products_desired(current: str | None) -> Desired:
    entries = [entry.strip() for entry in (current or "").split(",") if entry.strip()]
    if GATEWAY_PRODUCT in entries:
        return Desired(current, f"routes {GATEWAY_PRODUCT} to the gateway")
    reason = f"adds {GATEWAY_PRODUCT}, keeping the existing entries" if entries else f"routes {GATEWAY_PRODUCT}"
    return Desired(",".join([*entries, GATEWAY_PRODUCT]), reason, overwrite_ok=True)


def _token_desired(
    current: str | None,
    refresh_token: bool,
    non_interactive: bool,
    remaining: dict[str, str],
    supplied: str | None,
) -> Desired | None:
    replaceable = not current or current.startswith("phe_")
    if supplied is not None:
        return Desired(supplied, "dev token supplied on stdin", overwrite_ok=replaceable)
    problem = _token_refresh_reason(current, refresh_token)
    if problem is None:
        return Desired(current, "dev token is live for more than a day")
    if non_interactive:
        remaining["token"] = _token_step(problem)
        return Desired(current, f"needs a new dev token: {problem}") if current is not None else None
    return Desired(None, f"new 7-day dev token after browser approval: {problem}", overwrite_ok=replaceable)


def _token_refresh_reason(current: str | None, refresh_token: bool) -> str | None:
    if refresh_token:
        return "--refresh-token was passed"
    if not current:
        return "there is no dev token yet"
    return _token_problem(current)


def _token_problem(token: str) -> str | None:
    if not token.startswith("phe_"):
        return "the current value is not a phe_ token"
    try:
        status = gateway.token_status(posthog_auth.DEFAULT_HOST, token)
    except click.ClickException as error:
        return f"could not check the current one: {error.message}"
    if status.get("status") != "live":
        return f"the current one is {status.get('status')}"
    try:
        expires_at = datetime.fromisoformat(str(status["expires_at"]))
    except (KeyError, ValueError):
        return "the gateway did not say when the current one expires"
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at - datetime.now(UTC) < TOKEN_REFRESH_WINDOW:
        return "the current one expires within a day"
    return None


def echo(text: str = "", *, err: bool = False) -> None:
    click.echo(text, err=err, color=False if os.environ.get("NO_COLOR") else None)


def _print_plan(plan: Plan, *, verbose: bool) -> None:
    echo(click.style("Plan for local Tasks runs on Modal", bold=True))
    manual = [row for row in plan.rows if row.action == "manual"]
    kept = [row for row in plan.rows if row.action == "keep"]
    for row in [*plan.changes, *manual, *(kept if verbose else [])]:
        _print_row(row)
    if kept and not verbose:
        echo(click.style(f"  {len(kept)} unchanged (--verbose to show)", dim=True))
    echo()
    echo(_summary(plan.rows))
    if not plan.changes:
        echo(click.style("Nothing to change.", fg="green"))


def _print_row(row: Row) -> None:
    action = click.style(f"{row.action:<8}", **ACTION_STYLES[row.action])
    key = click.style(f"{row.key:<29}", bold=True)
    echo(f"  {action} {key}{_values(row)}")
    force = " · " + click.style("needs --force", fg="yellow") if row.needs_force else ""
    echo(click.style(f"{REASON_INDENT}{row.file} · {row.reason}", dim=True) + force)


def _values(row: Row) -> str:
    current = _CONTROL_RE.sub("?", _show(row.key, row.current, "unset"))
    if row.action in NO_CHANGE_ACTIONS:
        return _fit(current, VALUES_WIDTH)
    new = _CONTROL_RE.sub("?", _show(row.key, row.new, _placeholder(row)))
    budget = VALUES_WIDTH - len(" → ")
    current_width = min(len(current), max(budget - len(new), budget // 2))
    return f"{_fit(current, current_width)} → {_fit(new, budget - current_width)}"


def _fit(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    head = (width - 1) // 2
    return f"{text[:head]}…{text[len(text) - (width - 1 - head) :]}"


def _counts(rows: tuple[Row, ...]) -> dict[Action, int]:
    return {action: sum(1 for row in rows if row.action == action) for action in SUMMARY_LABELS}


def _summary(rows: tuple[Row, ...]) -> str:
    return " · ".join(f"{count} {SUMMARY_LABELS[action]}" for action, count in _counts(rows).items() if count)


def _placeholder(row: Row) -> str:
    return "commented out" if row.action == "disable" else "new token"


def _mask(key: str, value: str | None) -> str | None:
    if not value:
        return value
    return _show(key, value, "")


def _show(key: str, value: str | None, missing: str) -> str:
    if value is None:
        return f"({missing})"
    if value == "":
        return "(empty)"
    if key not in SECRET_KEYS:
        return value
    if len(value) <= 12:
        return "…"
    prefix = value[: value.index("_") + 1] if "_" in value[:5] else ""
    return f"{prefix}…{value[-4:]}"


def _confirm(changes: tuple[Row, ...], *, interactive: bool, yes: bool, force: bool) -> None:
    overwrites = ", ".join(f"{row.key} in {row.file}" for row in changes if row.needs_force)
    blocked = bool(overwrites) and not force
    if yes and not blocked:
        return
    if not interactive:
        if not yes:
            raise click.UsageError(
                "Nothing can confirm this plan here (no terminal, or --json/--non-interactive). "
                "Re-run with --yes to apply it."
            )
        raise click.UsageError(
            f"This would replace values you set yourself ({overwrites}). Re-run with --force to replace them."
        )
    prompt = (
        f"Apply these changes, replacing your own values for {overwrites}?" if overwrites else "Apply these changes?"
    )
    if not click.confirm(prompt, default=False):
        raise click.ClickException("Aborted. Nothing changed.")


def _edits(changes: tuple[Row, ...]) -> tuple[dict[str, dict[str, str]], dict[str, set[str]]]:
    assign: dict[str, dict[str, str]] = {ENV: {}, ENV_LOCAL: {}}
    disable: dict[str, set[str]] = {ENV: set(), ENV_LOCAL: set()}
    for row in changes:
        if row.action == "disable":
            disable[row.file].add(row.key)
        elif row.new is not None:
            assign[row.file][row.key] = row.new
    return assign, disable


def _mint_token(remaining: dict[str, str]) -> str | None:
    echo(click.style("Approve the gateway dev token in your browser.", fg="cyan"), err=True)
    try:
        minted = gateway.mint_token(posthog_auth.DEFAULT_HOST, cap_usd=None, ttl_seconds=TOKEN_TTL_SECONDS)
    except (posthog_auth.AuthError, click.ClickException) as error:
        remaining["token"] = _token_step(error.message)
        return None
    token = str(minted["token"])
    if not _writable_token(token):
        raise click.ClickException("The gateway returned a token hogli cannot write safely.")
    return token


def _apply(
    root: Path,
    texts: Mapping[str, str],
    assign: Mapping[str, dict[str, str]],
    disable: Mapping[str, set[str]],
    *,
    on_write: Callable[[Write], None],
) -> tuple[Write, ...]:
    updates = {
        name: env_file.edit(
            texts[name], assign=assign[name], disable=disable[name], disable_marker=DISABLE_MARKER, header=HEADER
        )
        for name in (ENV, ENV_LOCAL)
        if assign[name] or disable[name]
    }
    stamp = _today()
    writes: list[Write] = []
    for name, updated in updates.items():
        path = root / name
        backup = root / f"{name}.bak-tasks-setup-{stamp}"
        backed_up = path.exists() and not backup.exists()
        if backed_up:
            shutil.copy2(path, backup)
        env_file.write(path, updated)
        writes.append(Write(name, backup.name if backed_up else None))
        on_write(writes[-1])

        written = env_file.values(env_file.read(path))
        for key, value in assign[name].items():
            assert key in written
            assert all(entry == value for entry in written[key])
        for key in disable[name]:
            assert key not in written
    return tuple(writes)


def _today() -> str:
    return datetime.now(UTC).strftime("%Y%m%d")


def _token_step(problem: str) -> str:
    return (
        f"Mint a gateway dev token ({problem}): run `hogli tasks:setup --refresh-token` in a terminal "
        "and approve it in your browser."
    )


def _checks(
    final: Mapping[str, Mapping[str, list[str]]], funnel_dns: str | None, verified_token: str | None
) -> tuple[Check, ...]:
    modal_ok = all(_effective(final, key) for key in MODAL_KEYS)
    token = _effective(final, TOKEN_KEY)
    token_problem = None if token is not None and token == verified_token else _token_refresh_reason(token, False)
    token_label = "Gateway dev token live" + (f" ({token_problem})" if token_problem else "")
    funnel_label = f"Tailscale Funnel host: {funnel_dns}" if funnel_dns else "Tailscale available"
    return (
        Check("Modal token present", "modal", None if modal_ok else MODAL_STEP),
        Check(token_label, "token", None if token_problem is None else _token_step(token_problem)),
        Check(funnel_label, "funnel", None if funnel_dns else FUNNEL_STEP),
    )


def _render(plan: Plan, outcome: Outcome, *, as_json: bool) -> None:
    if as_json:
        echo(json.dumps(_json_report(plan, outcome), indent=2))
        return
    _print_outcome(outcome)


def _print_write(write: Write) -> None:
    if write.backup is not None:
        print_done(f"Backed up {write.file} to {write.backup}")
    print_done(f"Updated {write.file}")


def _ignore_write(_write: Write) -> None:
    return None


def _print_outcome(outcome: Outcome) -> None:
    if outcome.checks:
        echo()
        echo(click.style("Checks", bold=True))
    for check in outcome.checks:
        print_check(check.ok, check.label)
    print_remaining(outcome.remaining)
    if outcome.writes:
        echo()
        echo(RESTART_TEXT)
        echo(click.style(f"  {RESTART_COMMAND}", fg="cyan"))
    if outcome.dry_run:
        echo()
        echo(click.style("[DRY-RUN] Nothing changed.", bold=True))


def print_check(ok: bool, label: str) -> None:
    mark = click.style("✓", fg="green") if ok else click.style("✗", fg="red")
    echo(f"  {mark} {label}")


def print_remaining(remaining: Mapping[str, str]) -> None:
    if not remaining:
        return
    echo()
    echo(click.style("Needs you:", fg="yellow", bold=True))
    for step in remaining.values():
        echo(click.wrap_text(step, width=OUTPUT_WIDTH, initial_indent="  • ", subsequent_indent="    "))


def print_done(text: str) -> None:
    echo(f"  {click.style('✓', fg='green')} {click.style(text, dim=True)}")


def _json_report(plan: Plan, outcome: Outcome) -> dict[str, Any]:
    return {
        "dry_run": outcome.dry_run,
        "plan": [
            {
                "key": row.key,
                "file": row.file,
                "action": row.action,
                "current": _mask(row.key, row.current),
                "new": _mask(row.key, row.new),
                "reason": row.reason,
                "needs_force": row.needs_force,
            }
            for row in plan.rows
        ],
        "summary": _counts(plan.rows),
        "writes": [{"file": write.file, "backup": write.backup} for write in outcome.writes],
        "checks": [{"label": check.label, "ok": check.ok} for check in outcome.checks],
        "remaining": [{"topic": topic, "step": step} for topic, step in outcome.remaining.items()],
        "restart": RESTART_COMMAND if outcome.writes else None,
    }
