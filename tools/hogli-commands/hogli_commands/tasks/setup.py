from __future__ import annotations

import os
import re
import sys
import json
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import click
from hogli.manifest import REPO_ROOT

from hogli_commands import env_file
from hogli_commands.devbox import coder
from hogli_commands.tasks._shared import (
    ALL_PRODUCTS,
    ENV,
    ENV_LOCAL,
    GATEWAY_PRODUCT,
    GATEWAY_URL,
    LEGACY_KEYS,
    MODAL_KEYS,
    PROVIDER,
    RESTART_COMMAND,
    TOKEN_KEY,
    Write,
    disable_reason,
    echo,
    effective,
    mint_token,
    parsed_env,
    print_check,
    print_remaining,
    print_write,
    product_entries,
    read_env,
    routes_product,
    token_refresh_reason,
    token_step,
    write_env,
)

ENV_EXAMPLE = ".env.example"

SECRET_KEYS = frozenset({*MODAL_KEYS, TOKEN_KEY})
MODAL_REASON = "shared Modal dev token"
ALL_PRODUCTS_REASON = "routes every product (DEBUG-only)"
OP_ITEM = "op://General/Modal Development Token"
OP_ACCOUNT_TIMEOUT_SECONDS = 5
OP_READ_TIMEOUT_SECONDS = 15
OP_REASON = "read from 'Modal Development Token' in PostHog's General vault in 1Password when applied"

MODAL_STEP = (
    "Fill in MODAL_TOKEN_ID and MODAL_TOKEN_SECRET from 'Modal Development Token' in the General vault of "
    "PostHog's 1Password, or install the 1Password CLI (https://developer.1password.com/docs/cli/get-started/) and sign in, then re-run."
)
FUNNEL_STEP = (
    "Set SANDBOX_API_URL and SANDBOX_MCP_URL: connect Tailscale and re-run, "
    "or pass --funnel-host <machine>.<tailnet>.ts.net when the Funnel runs on another machine."
)
RESTART_TEXT = "Restart to pick these up: re-activate flox (this shell still holds the old .env values), then run:"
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
    notable: bool = False


@dataclass(frozen=True)
class Row:
    key: str
    file: str
    current: str | None
    new: str | None
    action: Action
    reason: str
    needs_force: bool = False
    notable: bool = False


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


def _validate_products(_context: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    if value is None:
        return None
    entries = product_entries(value)
    if not entries:
        raise click.BadParameter("expected product names like posthog_code,slack_app")
    if ALL_PRODUCTS in entries and len(entries) > 1:
        raise click.BadParameter(f"{ALL_PRODUCTS} already routes every product, so pass it alone")
    products = ",".join(entries)
    if not env_file.is_safe_value(products):
        raise click.BadParameter(f"product names may not contain spaces or quotes, got {value!r}")
    return products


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
    "--funnel-host",
    callback=_validate_funnel_host,
    help="Tailscale Funnel host, for when the Funnel runs on another machine such as your laptop.",
)
@click.option(
    "--products",
    callback=_validate_products,
    help="AI gateway products to route, comma-separated, to match production. Without it, every product (*).",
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
    funnel_host: str | None,
    products: str | None,
    verbose: bool,
    as_json: bool,
) -> None:
    root = Path(REPO_ROOT)
    texts = read_env(root)
    unattended = non_interactive or as_json
    plan = build_plan(
        texts,
        env_file.read(root / ENV_EXAMPLE),
        os.environ,
        funnel_host,
        refresh_token,
        unattended,
        products=products,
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
        _assign_from_1password(plan.changes, assign, remaining)
        mint_row = next((row for row in plan.changes if row.key == TOKEN_KEY and row.new is None), None)
        if mint_row is not None:
            token = mint_token(remaining)
            if token is not None:
                assign[mint_row.file][TOKEN_KEY] = token
        writes = write_env(root, texts, assign, disable, on_write=_ignore_write if as_json else print_write)

    final = parsed_env(read_env(root))
    checks = _checks(final, plan.funnel_dns, plan.verified_token)
    for check in checks:
        if check.step is not None:
            remaining.setdefault(check.topic, check.step)
    _render(plan, Outcome(remaining, checks, writes, dry_run=False), as_json=as_json)
    if non_interactive and remaining:
        raise SystemExit(1)


def _terminal() -> bool:
    return sys.stdin.isatty()


def build_plan(
    texts: Mapping[str, str],
    example: str,
    environ: Mapping[str, str],
    funnel_host: str | None,
    refresh_token: bool,
    non_interactive: bool,
    products: str | None = None,
) -> Plan:
    parsed = parsed_env(texts)
    current = {key: effective(parsed, key) for key in (*MODAL_KEYS, TOKEN_KEY, "SANDBOX_AI_GATEWAY_PRODUCTS")}
    remaining: dict[str, str] = {}

    desired: dict[str, Desired] = {"SANDBOX_PROVIDER": Desired(PROVIDER, "Modal sandboxes, like production")}
    desired.update(_modal_desired(current, remaining))
    desired["SANDBOX_AI_GATEWAY_URL"] = Desired(GATEWAY_URL, "production AI gateway")
    desired["SANDBOX_AI_GATEWAY_PRODUCTS"] = _products_desired(current["SANDBOX_AI_GATEWAY_PRODUCTS"], products)
    token = _token_desired(current[TOKEN_KEY], refresh_token, non_interactive, remaining)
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
    unsafe = [
        row
        for row in rows
        if row.action not in NO_CHANGE_ACTIONS and row.new is not None and not env_file.is_safe_value(row.new)
    ]
    for row in unsafe:
        remaining[f"unsafe:{row.key}"] = (
            f"Set {row.key} in {row.file} by hand: it holds characters hogli does not write unquoted."
        )
    rows = [row for row in rows if row not in unsafe]
    rows.extend(_disable_rows(parsed))
    remaining.update(_shell_overrides(parsed, environ, desired))
    verified_token = token.value if token is not None and "token" not in remaining else None
    return Plan(rows=tuple(rows), remaining=remaining, funnel_dns=funnel_dns, verified_token=verified_token)


def _row(parsed: Mapping[str, Mapping[str, list[str]]], key: str, want: Desired, defaults: list[str]) -> Row:
    file = ENV if key in parsed[ENV] else ENV_LOCAL
    current = effective(parsed, key)
    if want.manual:
        return Row(key, file, current, None, "manual", want.reason)
    if current is None:
        return Row(key, file, None, want.value, "add", want.reason)
    if current == want.value:
        return Row(key, file, current, want.value, "keep", want.reason, notable=want.notable)
    needs_force = bool(current) and not want.overwrite_ok and current not in defaults
    return Row(key, file, current, want.value, "update", want.reason, needs_force)


def _shell_overrides(
    parsed: Mapping[str, Mapping[str, list[str]]], environ: Mapping[str, str], desired: Mapping[str, Desired]
) -> dict[str, str]:
    exported = {key: value for key, value in environ.items() if effective(parsed, key) is None}
    stale = [
        key for key, want in desired.items() if not want.manual and key in exported and exported[key] != want.value
    ]
    stale += [key for key in LEGACY_KEYS if key in exported and disable_reason(key, exported[key])]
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
            values = parsed[file].get(key, [])
            reason = next((reason for value in values if (reason := disable_reason(key, value)) is not None), None)
            if reason is not None:
                rows.append(Row(key, file, values[-1], None, "disable", reason))
    return rows


def _modal_desired(current: Mapping[str, str | None], remaining: dict[str, str]) -> dict[str, Desired]:
    if all(current[key] for key in MODAL_KEYS):
        return {key: Desired(current[key], MODAL_REASON) for key in MODAL_KEYS}
    if shutil.which("op") is not None:
        return {key: Desired(None, OP_REASON, overwrite_ok=True) for key in MODAL_KEYS}
    remaining["modal"] = MODAL_STEP
    return {
        key: Desired(current[key], MODAL_REASON)
        if current[key]
        else Desired(None, "missing: fill in from 'Modal Development Token' in 1Password", manual=True)
        for key in MODAL_KEYS
    }


def _assign_from_1password(
    changes: tuple[Row, ...], assign: dict[str, dict[str, str]], remaining: dict[str, str]
) -> None:
    rows = [row for row in changes if row.key in MODAL_KEYS and row.new is None]
    if not rows:
        return
    tokens = _op_read_modal()
    if tokens is None:
        remaining["modal"] = MODAL_STEP
        return
    for row in rows:
        assign[row.file][row.key] = tokens[row.key]


def _op_read_modal() -> dict[str, str] | None:
    op = shutil.which("op")
    if op is None:
        return None
    accounts = _op(op, ["account", "list", "--format", "json"], OP_ACCOUNT_TIMEOUT_SECONDS)
    if accounts is None or not _has_accounts(accounts.stdout):
        return None
    echo(click.style("Reading the Modal token from 1Password. Approve it if 1Password asks.", fg="cyan"), err=True)
    tokens: dict[str, str] = {}
    for key in MODAL_KEYS:
        completed = _op(op, ["read", f"{OP_ITEM}/{key}"], OP_READ_TIMEOUT_SECONDS)
        value = completed.stdout.strip() if completed is not None else ""
        if not value or not env_file.is_safe_value(value):
            return None
        tokens[key] = value
    return tokens


def _op(op: str, args: list[str], timeout_seconds: float) -> subprocess.CompletedProcess[str] | None:
    try:
        completed = subprocess.run(
            [op, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            start_new_session=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed if completed.returncode == 0 else None


def _has_accounts(output: str) -> bool:
    try:
        accounts = json.loads(output)
    except ValueError:
        return False
    return isinstance(accounts, list) and len(accounts) > 0


def _products_desired(current: str | None, products: str | None) -> Desired:
    if products is not None:
        return Desired(products, "the list passed with --products", overwrite_ok=True)
    entries = product_entries(current)
    if entries == [ALL_PRODUCTS]:
        return Desired(current, ALL_PRODUCTS_REASON)
    if not entries:
        return Desired(ALL_PRODUCTS, ALL_PRODUCTS_REASON, overwrite_ok=True)
    if entries == [GATEWAY_PRODUCT]:
        return Desired(ALL_PRODUCTS, f"{ALL_PRODUCTS_REASON}, not only {GATEWAY_PRODUCT}", overwrite_ok=True)
    if routes_product(current, GATEWAY_PRODUCT):
        return Desired(current, "your explicit list, left alone (--products changes it)", notable=True)
    reason = f"your explicit list, left alone, but it lacks {GATEWAY_PRODUCT} (--products '*' routes it)"
    return Desired(current, reason, notable=True)


def _token_desired(
    current: str | None, refresh_token: bool, non_interactive: bool, remaining: dict[str, str]
) -> Desired | None:
    problem = token_refresh_reason(current, refresh_token)
    if problem is None:
        return Desired(current, "dev token is live for more than a day")
    if non_interactive:
        remaining["token"] = token_step(problem)
        return Desired(current, f"needs a new dev token: {problem}") if current is not None else None
    replaceable = not current or current.startswith("phe_")
    return Desired(None, f"new 7-day dev token after browser approval: {problem}", overwrite_ok=replaceable)


def _print_plan(plan: Plan, *, verbose: bool) -> None:
    echo(click.style("Plan for local Tasks runs on Modal", bold=True))
    manual = [row for row in plan.rows if row.action == "manual"]
    kept = [row for row in plan.rows if row.action == "keep"]
    shown = [row for row in kept if verbose or row.notable]
    for row in [*plan.changes, *manual, *shown]:
        _print_row(row)
    if len(shown) < len(kept):
        echo(click.style(f"  {len(kept) - len(shown)} unchanged (--verbose to show)", dim=True))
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
    if row.action == "disable":
        return "commented out"
    return "from 1Password" if row.key in MODAL_KEYS else "new token"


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


def _checks(
    final: Mapping[str, Mapping[str, list[str]]], funnel_dns: str | None, verified_token: str | None
) -> tuple[Check, ...]:
    modal_ok = all(effective(final, key) for key in MODAL_KEYS)
    token = effective(final, TOKEN_KEY)
    token_problem = None if token is not None and token == verified_token else token_refresh_reason(token, False)
    token_label = "Gateway dev token live" + (f" ({token_problem})" if token_problem else "")
    funnel_label = f"Tailscale Funnel host: {funnel_dns}" if funnel_dns else "Tailscale available"
    return (
        Check("Modal token present", "modal", None if modal_ok else MODAL_STEP),
        Check(token_label, "token", None if token_problem is None else token_step(token_problem)),
        Check(funnel_label, "funnel", None if funnel_dns else FUNNEL_STEP),
    )


def _render(plan: Plan, outcome: Outcome, *, as_json: bool) -> None:
    if as_json:
        echo(json.dumps(_json_report(plan, outcome), indent=2))
        return
    _print_outcome(outcome)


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
