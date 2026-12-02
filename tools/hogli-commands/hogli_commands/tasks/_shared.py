from __future__ import annotations

import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import click

from hogli_commands import env_file, gateway, posthog_auth

ENV = ".env"
ENV_LOCAL = ".env.local"
DISABLE_MARKER = "# disabled by hogli tasks:setup: "
HEADER = "# Tasks (written by hogli tasks:setup)"

PROVIDER = "MODAL_DOCKER"
GATEWAY_URL = "https://ai-gateway.us.posthog.com"
GATEWAY_PRODUCT = "posthog_code"
ALL_PRODUCTS = "*"
TOKEN_KEY = "SANDBOX_AI_GATEWAY_DEV_TOKEN"
TOKEN_CAP_USD = 50.0
TOKEN_TTL_SECONDS = 7 * 24 * 60 * 60
TOKEN_REFRESH_WINDOW = timedelta(hours=2)
MODAL_KEYS = ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
LOCAL_HOSTS = ("localhost", "127.0.0.1", "host.docker.internal")
LEGACY_KEYS = ("SANDBOX_LLM_GATEWAY_URL", "SANDBOX_AI_GATEWAY_WORKER_URL")
RESTART_COMMAND = "hogli start"
LENT_RESTART_COMMAND = "hogli stop && devbox-secrets run -- hogli up -d"
MODAL_TOML_PATH = Path.home() / ".modal.toml"
OUTPUT_WIDTH = 100


@dataclass(frozen=True)
class Write:
    file: str
    backup: str | None


@dataclass(frozen=True, kw_only=True, slots=True)
class ModalToken:
    token_id: str
    secret: str


def modal_toml_token(path: Path) -> ModalToken | None:
    try:
        profiles = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    candidates = [profile for profile in profiles.values() if isinstance(profile, dict)]
    active = [profile for profile in candidates if profile.get("active")]
    chosen = active[0] if active else candidates[0] if len(candidates) == 1 else None
    if chosen is None or not chosen.get("token_id") or not chosen.get("token_secret"):
        return None
    return ModalToken(token_id=str(chosen["token_id"]), secret=str(chosen["token_secret"]))


def read_env(root: Path) -> dict[str, str]:
    return {name: env_file.read(root / name) for name in (ENV, ENV_LOCAL)}


def parsed_env(texts: Mapping[str, str]) -> dict[str, dict[str, list[str]]]:
    return {name: env_file.values(text) for name, text in texts.items()}


def effective(parsed: Mapping[str, Mapping[str, list[str]]], key: str) -> str | None:
    if parsed[ENV].get(key, [""])[-1]:
        return parsed[ENV][key][-1]
    if key in parsed[ENV_LOCAL]:
        return parsed[ENV_LOCAL][key][0]
    if key in parsed[ENV]:
        return parsed[ENV][key][-1]
    return None


def disable_reason(key: str, value: str) -> str | None:
    if key == "SANDBOX_LLM_GATEWAY_URL":
        return "legacy, retired"
    assert key == "SANDBOX_AI_GATEWAY_WORKER_URL"
    if any(host in value for host in LOCAL_HOSTS):
        return "local gateway"
    return None


def product_entries(value: str | None) -> list[str]:
    return [entry.strip() for entry in (value or "").split(",") if entry.strip()]


def routes_product(value: str | None, product: str) -> bool:
    entries = product_entries(value)
    return entries == [ALL_PRODUCTS] or product in entries


def token_refresh_reason(current: str | None, refresh_token: bool) -> str | None:
    if refresh_token:
        return "--refresh-token was passed"
    if not current:
        return "none yet"
    return _token_problem(current)


def _token_problem(token: str) -> str | None:
    if not token.startswith("phe_"):
        return "not a phe_ token"
    try:
        status = gateway.token_status(posthog_auth.DEFAULT_HOST, token)
    except click.ClickException as error:
        return f"unchecked ({error.message})"
    if status.get("status") != "live":
        return f"{status.get('status')}"
    if _budget_spent(status.get("remaining_usd")):
        return "budget spent"
    try:
        expires_at = datetime.fromisoformat(str(status["expires_at"]))
    except (KeyError, ValueError):
        return "no expiry"
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at - datetime.now(UTC) < TOKEN_REFRESH_WINDOW:
        return "expires within 2 hours"
    return None


def _budget_spent(remaining_usd: object) -> bool:
    if remaining_usd is None:
        return False
    try:
        return float(str(remaining_usd)) <= 0
    except ValueError:
        return False


def token_step(problem: str) -> str:
    return f"Dev token {problem}: hogli tasks:setup --refresh-token"


def mint_token(remaining: dict[str, str]) -> str | None:
    echo(click.style("Approve the dev token in your browser", fg="cyan"), err=True)
    try:
        minted = gateway.mint_token(posthog_auth.DEFAULT_HOST, cap_usd=TOKEN_CAP_USD, ttl_seconds=TOKEN_TTL_SECONDS)
    except (posthog_auth.AuthError, click.ClickException) as error:
        remaining["token"] = token_step(error.message)
        return None
    token = str(minted["token"])
    if not writable_token(token):
        raise click.ClickException("Gateway returned an unusable token")
    return token


def writable_token(token: str) -> bool:
    return token.startswith("phe_") and env_file.is_safe_value(token)


def write_env(
    root: Path,
    texts: Mapping[str, str],
    assign: Mapping[str, dict[str, str]],
    disable: Mapping[str, set[str]],
    *,
    remove: Mapping[str, set[str]] | None = None,
    on_write: Callable[[Write], None],
) -> tuple[Write, ...]:
    removed: Mapping[str, set[str]] = remove or {ENV: set(), ENV_LOCAL: set()}
    updates = {
        name: env_file.edit(
            texts[name],
            assign=assign[name],
            disable=disable[name],
            remove=removed[name],
            disable_marker=DISABLE_MARKER,
            header=HEADER,
        )
        for name in (ENV, ENV_LOCAL)
        if assign[name] or disable[name] or removed[name]
    }
    stamp = _today()
    writes: list[Write] = []
    for name, updated in updates.items():
        path = root / name
        backup = root / f"{name}.bak-tasks-setup-{stamp}"
        backed_up = path.exists() and not backup.exists()
        if backed_up:
            env_file.copy_private(path, backup)
        for old_backup in sorted(root.glob(f"{name}.bak-tasks-setup-*")) if removed[name] else []:
            env_file.write(old_backup, _without(env_file.read(old_backup), removed[name]))
        env_file.write(path, updated)
        writes.append(Write(name, backup.name if backed_up else None))
        on_write(writes[-1])

        written = env_file.values(env_file.read(path))
        for key, value in assign[name].items():
            assert key in written
            assert all(entry == value for entry in written[key])
        for key in disable[name] | removed[name]:
            assert key not in written
    return tuple(writes)


def _without(text: str, keys: set[str]) -> str:
    return env_file.edit(text, assign={}, disable=(), remove=keys, disable_marker=DISABLE_MARKER, header=HEADER)


def _today() -> str:
    return datetime.now(UTC).strftime("%Y%m%d")


def echo(text: str = "", *, err: bool = False) -> None:
    click.echo(text, err=err, color=False if os.environ.get("NO_COLOR") else None)


def print_write(write: Write) -> None:
    if write.backup is not None:
        print_done(f"Backed up {write.file} to {write.backup}")
    print_done(f"Updated {write.file}")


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
