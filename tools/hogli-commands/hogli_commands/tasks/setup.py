from __future__ import annotations

import os
import re
import sys
import json
import fcntl
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import click
from hogli.manifest import REPO_ROOT

from hogli_commands import env_file
from hogli_commands.devbox import coder
from hogli_commands.tasks import funnel
from hogli_commands.tasks._shared import (
    ALL_PRODUCTS,
    ENV,
    ENV_LOCAL,
    GATEWAY_PRODUCT,
    GATEWAY_URL,
    LEGACY_KEYS,
    LENT_RESTART_COMMAND,
    MODAL_KEYS,
    PROVIDER,
    RESTART_COMMAND,
    RESTART_DETACHED_COMMAND,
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
JWT_KEY = "SANDBOX_JWT_PRIVATE_KEY"
JWT_PUBLIC_KEY = "SANDBOX_JWT_PUBLIC_KEY"
JWT_PUBLIC_KEY_SECONDARY = "SANDBOX_JWT_PUBLIC_KEY_SECONDARY"
JWT_KEY_SECONDARY = "SANDBOX_JWT_PRIVATE_KEY_SECONDARY"
JWT_KEYS = frozenset({JWT_KEY, JWT_PUBLIC_KEY, JWT_PUBLIC_KEY_SECONDARY, JWT_KEY_SECONDARY})

SECRET_KEYS = frozenset({*MODAL_KEYS, TOKEN_KEY})
LENT_MARKER = "DEVBOX_SECRETS_LENT"
LENT_NAMES = "DEVBOX_SECRETS_NAMES"
LENT_REASON = "lent, keep off disk"
MODAL_REASON = "shared dev token"
ALL_PRODUCTS_REASON = "all products (DEBUG)"
OP_MARKER = "op://"
OP_TIMEOUT_SECONDS = 5
MODAL_OP_ITEM = f"{OP_MARKER}General/7gahz6lcjsaegkuiii4vy4o5hi"

MODAL_STEP = "Modal token: install the 1Password CLI and re-run, or copy 'Modal Development Token' (General)"
FUNNEL_STEP = "Funnel URLs: connect Tailscale and re-run, or pass --funnel-host <host>"
TUNNEL_DOMAINS = (".ngrok.app", ".ngrok-free.app", ".ngrok.io", ".ngrok.dev", ".ngrok-free.dev")
RESTART_TEXT = "Restart: re-activate flox, then restart"
PHROCS_LOCK = Path(".posthog", ".generated", "phrocs.pid.lock")
VALUES_WIDTH = 60
KEY_WIDTH_MIN = 29
REASON_INDENT = " " * 11

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")

Action = Literal["add", "update", "disable", "remove", "keep", "manual"]
NO_CHANGE_ACTIONS: tuple[Action, ...] = ("keep", "manual")
ACTION_STYLES: dict[Action, dict[str, Any]] = {
    "add": {"fg": "green"},
    "update": {"fg": "yellow"},
    "disable": {"fg": "red"},
    "remove": {"fg": "red"},
    "manual": {"fg": "magenta"},
    "keep": {"dim": True},
}
SUMMARY_LABELS: dict[Action, str] = {
    "add": "to add",
    "update": "to update",
    "disable": "to disable",
    "remove": "to remove",
    "manual": "manual",
    "keep": "unchanged",
}


@dataclass(frozen=True)
class Desired:
    value: str | None
    reason: str
    overwrite_ok: bool = False
    manual: bool = False
    notable: bool = False
    file: str | None = None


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


@dataclass(frozen=True, kw_only=True, slots=True)
class Edits:
    assign: dict[str, dict[str, str]]
    disable: dict[str, set[str]]
    remove: dict[str, set[str]]


@dataclass(frozen=True)
class Plan:
    rows: tuple[Row, ...]
    remaining: Mapping[str, str]
    funnel_dns: str | None
    verified_token: str | None
    lent: Mapping[str, str]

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
    restart: str | None


def _validate_funnel_host(_context: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    if value is None:
        return None
    host = value.strip().rstrip(".").lower()
    if not _HOST_RE.match(host):
        raise click.BadParameter(f"not a DNS name: {value!r}")
    return host


def _validate_products(_context: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    if value is None:
        return None
    entries = product_entries(value)
    if not entries:
        raise click.BadParameter("empty list")
    if ALL_PRODUCTS in entries and len(entries) > 1:
        raise click.BadParameter(f"pass {ALL_PRODUCTS} alone")
    products = ",".join(entries)
    if not env_file.is_safe_value(products):
        raise click.BadParameter(f"bad product list: {value!r}")
    return products


@click.command(name="tasks:setup", help="Set up env for local Modal runs.")
@click.option("--dry-run", is_flag=True, help="Show plan only.")
@click.option("--yes", is_flag=True, help="Apply without asking.")
@click.option("--force", is_flag=True, help="Replace your own values.")
@click.option(
    "--non-interactive",
    is_flag=True,
    help="Never prompt; exit 1 if steps remain.",
)
@click.option("--refresh-token", is_flag=True, help="Mint a new dev token.")
@click.option(
    "--funnel-host",
    callback=_validate_funnel_host,
    help="Funnel host on another machine.",
)
@click.option(
    "--products",
    callback=_validate_products,
    help="Gateway products to route (default *).",
)
@click.option("--verbose", is_flag=True, help="Show unchanged keys.")
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="JSON output (add --yes to apply).",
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
        op_ready=shutil.which("op") is not None and (dry_run or _op_has_account()),
    )
    if not as_json:
        _print_plan(plan, verbose=verbose)

    remaining = dict(plan.remaining)
    if dry_run:
        _render(plan, Outcome(remaining, (), (), dry_run=True, restart=None), as_json=as_json)
        return
    writes: tuple[Write, ...] = ()
    if plan.changes:
        _confirm(plan.changes, interactive=not unattended and _terminal(), yes=yes, force=force)
        edits = _edits(plan.changes)
        mint_files = [
            row.file
            for row in plan.changes
            if row.key == TOKEN_KEY and row.action in ("add", "update") and row.new is None
        ]
        if mint_files:
            token = mint_token(remaining)
            if token is not None:
                for file in mint_files:
                    edits.assign[file][TOKEN_KEY] = token
        writes = write_env(
            root,
            texts,
            edits.assign,
            edits.disable,
            remove=edits.remove,
            on_write=_ignore_write if as_json else print_write,
        )

    final = parsed_env(read_env(root))
    checks = _checks(final, plan.funnel_dns, plan.verified_token, plan.lent)
    for check in checks:
        if check.step is not None:
            remaining.setdefault(check.topic, check.step)
    restart = _restart_command(plan, root) if writes else None
    _render(plan, Outcome(remaining, checks, writes, dry_run=False, restart=restart), as_json=as_json)
    if plan.funnel_dns and not unattended and not yes and _terminal() and not os.environ.get("CODER_WORKSPACE_NAME"):
        _offer_funnel()
    if non_interactive and remaining:
        raise SystemExit(1)


def _restart_command(plan: Plan, root: Path) -> str:
    if plan.lent:
        return LENT_RESTART_COMMAND
    if _stack_detached(root):
        return RESTART_DETACHED_COMMAND
    return RESTART_COMMAND


def _stack_detached(root: Path) -> bool:
    try:
        lock = os.open(root / PHROCS_LOCK, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(lock)
    return False


def _offer_funnel() -> None:
    try:
        if funnel.is_up():
            return
    except click.ClickException:
        return
    echo()
    if click.confirm("Start the funnel now?", default=True):
        _start_funnel()


def _start_funnel() -> None:
    click.get_current_context().invoke(funnel.up, devbox_target=None, dry_run=False, non_interactive=False)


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
    op_ready: bool = True,
) -> Plan:
    parsed = parsed_env(texts)
    current = {key: effective(parsed, key) for key in (*MODAL_KEYS, TOKEN_KEY, "SANDBOX_AI_GATEWAY_PRODUCTS")}
    remaining: dict[str, str] = {}
    lent = _lent(environ)

    desired: dict[str, Desired] = {"SANDBOX_PROVIDER": Desired(PROVIDER, "like production")}
    if not all(key in lent for key in MODAL_KEYS):
        desired.update(_modal_desired(current, remaining, op_ready))
    desired["SANDBOX_AI_GATEWAY_URL"] = Desired(GATEWAY_URL, "AI gateway")
    desired["SANDBOX_AI_GATEWAY_PRODUCTS"] = _products_desired(current["SANDBOX_AI_GATEWAY_PRODUCTS"], products)
    token = None if TOKEN_KEY in lent else _token_desired(current[TOKEN_KEY], refresh_token, non_interactive, remaining)
    if token is not None:
        desired[TOKEN_KEY] = token

    example_values = env_file.values(example)
    desired[JWT_KEY] = _jwt_desired(effective(parsed, JWT_KEY), example_values.get(JWT_KEY, []))

    funnel_dns = funnel_host or coder.tailscale_self_dns()
    if funnel_dns is None:
        remaining["funnel"] = FUNNEL_STEP
    else:
        desired["SANDBOX_API_URL"] = Desired(f"https://{funnel_dns}", "Tailscale Funnel on port 443")
        desired["SANDBOX_MCP_URL"] = Desired(f"https://{funnel_dns}:10000/mcp", "Tailscale Funnel on port 10000")

    rows = [row for key, want in desired.items() for row in _rows(parsed, key, want, example_values.get(key, []))]
    unsafe = [
        row
        for row in rows
        if row.action not in NO_CHANGE_ACTIONS and row.new is not None and not env_file.is_safe_value(row.new)
    ]
    for row in unsafe:
        remaining[f"unsafe:{row.key}"] = f"Set {row.key} in {row.file} by hand"
    rows = [row for row in rows if row not in unsafe]
    rows.extend(_disable_rows(parsed, lent, set(desired)))
    rows.extend(_jwt_pair_rows(parsed, desired[JWT_KEY].value, example_values.get(JWT_KEY, [])))
    remaining.update(_shell_overrides(parsed, environ, desired))
    verified_token = token.value if token is not None and "token" not in remaining else None
    return Plan(rows=tuple(rows), remaining=remaining, funnel_dns=funnel_dns, verified_token=verified_token, lent=lent)


def _lent(environ: Mapping[str, str]) -> dict[str, str]:
    if environ.get(LENT_MARKER) != "1":
        return {}
    names = set(environ.get(LENT_NAMES, "").split())
    return {key: environ[key] for key in SECRET_KEYS & names if environ.get(key)}


def _rows(parsed: Mapping[str, Mapping[str, list[str]]], key: str, want: Desired, defaults: list[str]) -> list[Row]:
    set_in = [file for file in (ENV, ENV_LOCAL) if _file_value(parsed, file, key)]
    if want.file is None and len(set_in) == 2:
        stale = [file for file in set_in if _file_value(parsed, file, key) != want.value]
        if stale:
            return [_row(key, file, _file_value(parsed, file, key), want, defaults) for file in stale]
    file = want.file or (ENV if key in parsed[ENV] else ENV_LOCAL)
    return [_row(key, file, effective(parsed, key), want, defaults)]


def _file_value(parsed: Mapping[str, Mapping[str, list[str]]], file: str, key: str) -> str | None:
    values = parsed[file].get(key)
    if not values:
        return None
    return values[-1] if file == ENV else values[0]


def _row(key: str, file: str, current: str | None, want: Desired, defaults: list[str]) -> Row:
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
        key
        for key, want in desired.items()
        if want.value is not None
        and not want.value.startswith(OP_MARKER)
        and key in exported
        and exported[key] != want.value
    ]
    stale += [key for key in LEGACY_KEYS if key in exported and disable_reason(key, exported[key])]
    return {f"shell:{key}": (f"{key} is set only in your shell: re-activate flox or unset it") for key in stale}


def _disable_rows(
    parsed: Mapping[str, Mapping[str, list[str]]], lent: Mapping[str, str], managed: set[str]
) -> list[Row]:
    rows: list[Row] = []
    for file in (ENV, ENV_LOCAL):
        for key in sorted(lent):
            values = [value for value in parsed[file].get(key, []) if value]
            if values:
                rows.append(Row(key, file, values[-1], None, "remove", LENT_REASON))
        for key, values in parsed[file].items():
            reason = _stale_reason(key, values, managed | set(lent))
            if reason is not None:
                rows.append(Row(key, file, _origin(values[-1]), None, "disable", reason))
    return rows


def _jwt_pair_rows(
    parsed: Mapping[str, Mapping[str, list[str]]], private_key: str | None, examples: list[str]
) -> list[Row]:
    trusted = _public_pem(private_key)
    example_publics = {pem for pem in map(_public_pem, examples) if pem is not None}
    rows: list[Row] = []
    for file in (ENV, ENV_LOCAL):
        for key in (JWT_PUBLIC_KEY, JWT_PUBLIC_KEY_SECONDARY, JWT_KEY_SECONDARY):
            value = _file_value(parsed, file, key)
            if not value:
                continue
            reason = _jwt_pair_reason(key, value, trusted, examples, example_publics)
            if reason is not None:
                rows.append(Row(key, file, value, None, "disable", reason))
    return rows


def _jwt_pair_reason(
    key: str, value: str, trusted: str | None, examples: list[str], example_publics: set[str]
) -> str | None:
    if key == JWT_KEY_SECONDARY:
        return "example key" if value in examples else None
    pem = _pem(value)
    if pem in example_publics:
        return "example key"
    if key == JWT_PUBLIC_KEY and trusted is not None and pem != trusted:
        return f"does not match {JWT_KEY}"
    return None


def _pem(value: str) -> str:
    return value.replace("\\n", "\n").strip()


def _public_pem(private_key: str | None) -> str | None:
    from cryptography.hazmat.primitives import serialization

    if not private_key:
        return None
    try:
        key = serialization.load_pem_private_key(_pem(private_key).encode(), password=None)
    except ValueError:
        return None
    public = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return public.decode().strip()


def _stale_reason(key: str, values: list[str], managed: set[str]) -> str | None:
    if key in LEGACY_KEYS:
        return next((reason for value in values if (reason := disable_reason(key, value)) is not None), None)
    if key in managed:
        return None
    if any(_is_tunnel_url(value) for value in values):
        return "dead tunnel URL"
    return None


def _is_tunnel_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or host is None:
        return False
    return host.endswith(TUNNEL_DOMAINS)


def _origin(value: str) -> str:
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "…"
    if not parts.scheme or host is None:
        return "…"
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def _modal_desired(current: Mapping[str, str | None], remaining: dict[str, str], op_ready: bool) -> dict[str, Desired]:
    if all(current[key] for key in MODAL_KEYS):
        return {key: Desired(current[key], MODAL_REASON) for key in MODAL_KEYS}
    if not any(current[key] for key in MODAL_KEYS) and op_ready:
        return {key: Desired(f"{MODAL_OP_ITEM}/{key}", "1Password ref", file=ENV_LOCAL) for key in MODAL_KEYS}
    remaining["modal"] = MODAL_STEP
    return {
        key: Desired(current[key], MODAL_REASON) if current[key] else Desired(None, "missing", manual=True)
        for key in MODAL_KEYS
    }


def _op_has_account() -> bool:
    try:
        completed = subprocess.run(
            ["op", "account", "list", "--format", "json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=OP_TIMEOUT_SECONDS,
            check=False,
            start_new_session=True,
        )
        accounts = json.loads(completed.stdout) if completed.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return isinstance(accounts, list) and len(accounts) > 0


def _products_desired(current: str | None, products: str | None) -> Desired:
    if products is not None:
        return Desired(products, "from --products", overwrite_ok=True)
    entries = product_entries(current)
    if entries == [ALL_PRODUCTS]:
        return Desired(current, ALL_PRODUCTS_REASON)
    if not entries:
        return Desired(ALL_PRODUCTS, ALL_PRODUCTS_REASON, overwrite_ok=True)
    if entries == [GATEWAY_PRODUCT]:
        return Desired(ALL_PRODUCTS, f"{ALL_PRODUCTS_REASON}, not only {GATEWAY_PRODUCT}", overwrite_ok=True)
    if routes_product(current, GATEWAY_PRODUCT):
        return Desired(current, "your list, kept", notable=True)
    reason = f"your list, kept, lacks {GATEWAY_PRODUCT}"
    return Desired(current, reason, notable=True)


def _jwt_desired(current: str | None, examples: list[str]) -> Desired:
    if current and current not in examples:
        return Desired(current, "per-machine key")
    return Desired(_new_jwt_key(), "per-machine key", overwrite_ok=True)


def _new_jwt_key() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem.decode().strip().replace("\n", "\\n")


def _token_desired(
    current: str | None,
    refresh_token: bool,
    non_interactive: bool,
    remaining: dict[str, str],
) -> Desired | None:
    replaceable = not current or current.startswith("phe_")
    problem = token_refresh_reason(current, refresh_token)
    if problem is None:
        return Desired(current, "live")
    if non_interactive:
        remaining["token"] = token_step(problem)
        return Desired(current, f"needs refresh: {problem}") if current is not None else None
    return Desired(None, f"mint in browser: {problem}", overwrite_ok=replaceable)


def _print_plan(plan: Plan, *, verbose: bool) -> None:
    echo(click.style("Plan", bold=True))
    manual = [row for row in plan.rows if row.action == "manual"]
    kept = [row for row in plan.rows if row.action == "keep"]
    shown = [row for row in kept if verbose or row.notable]
    listed = [*plan.changes, *manual, *shown]
    key_width = max([KEY_WIDTH_MIN, *(len(row.key) + 1 for row in listed)])
    for row in listed:
        _print_row(row, key_width)
    if len(shown) < len(kept):
        echo(click.style(f"  {len(kept) - len(shown)} unchanged (--verbose to show)", dim=True))
    echo()
    echo(_summary(plan.rows))
    if not plan.changes:
        echo(click.style("Nothing to change.", fg="green"))


def _print_row(row: Row, key_width: int) -> None:
    action = click.style(f"{row.action:<8}", **ACTION_STYLES[row.action])
    key = click.style(f"{row.key:<{key_width}}", bold=True)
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
    if row.action == "remove":
        return "removed"
    return "new token"


def _mask(key: str, value: str | None) -> str | None:
    if not value:
        return value
    return _show(key, value, "")


def _show(key: str, value: str | None, missing: str) -> str:
    if value is None:
        return f"({missing})"
    if value == "":
        return "(empty)"
    if key not in SECRET_KEYS and key not in JWT_KEYS:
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
            raise click.UsageError("No terminal to confirm: re-run with --yes")
        raise click.UsageError(f"Would replace your {overwrites}: re-run with --force")
    prompt = f"Apply, replacing your {overwrites}?" if overwrites else "Apply?"
    if not click.confirm(prompt, default=False):
        raise click.ClickException("Aborted, nothing changed")


def _edits(changes: tuple[Row, ...]) -> Edits:
    edits = Edits(
        assign={ENV: {}, ENV_LOCAL: {}},
        disable={ENV: set(), ENV_LOCAL: set()},
        remove={ENV: set(), ENV_LOCAL: set()},
    )
    for row in changes:
        if row.action == "disable":
            edits.disable[row.file].add(row.key)
        elif row.action == "remove":
            edits.remove[row.file].add(row.key)
        elif row.new is not None:
            edits.assign[row.file][row.key] = row.new
    return edits


def _checks(
    final: Mapping[str, Mapping[str, list[str]]],
    funnel_dns: str | None,
    verified_token: str | None,
    lent: Mapping[str, str],
) -> tuple[Check, ...]:
    modal_ok = all(lent.get(key) or effective(final, key) for key in MODAL_KEYS)
    token = lent.get(TOKEN_KEY) or effective(final, TOKEN_KEY)
    token_problem = None if token is not None and token == verified_token else token_refresh_reason(token, False)
    token_label = "Dev token live" if not token_problem else f"Dev token: {token_problem}"
    funnel_label = f"Funnel host {funnel_dns}" if funnel_dns else "Tailscale connected"
    return (
        Check("Modal token set", "modal", None if modal_ok else MODAL_STEP),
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
    if outcome.restart is not None:
        echo()
        echo(RESTART_TEXT)
        echo(click.style(f"  {outcome.restart}", fg="cyan"))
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
        "restart": outcome.restart,
    }
