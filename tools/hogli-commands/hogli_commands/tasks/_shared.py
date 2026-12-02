from __future__ import annotations

import os
import sys
import json
import tomllib
import contextlib
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import click

from hogli_commands import env_file, gateway, posthog_auth
from hogli_commands.devbox import coder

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
TOKEN_STATUS_TIMEOUT_SECONDS = 30.0
FUNNEL_API_PORT = 443
FUNNEL_MCP_PORT = 10000
DEVBOX_API_PORT = 28011
DEVBOX_MCP_PORT = 28012
DEVBOX_FORWARD_PORTS = (DEVBOX_API_PORT, DEVBOX_MCP_PORT)
PROBE_TIMEOUT_SECONDS = 10
PROBE_AUTHORIZATION = "Bearer pha_hogli-tasks-funnel-probe"
MODAL_KEYS = ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
LENT_MARKER = "DEVBOX_SECRETS_LENT"
LENT_NAMES = "DEVBOX_SECRETS_NAMES"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "host.docker.internal")
LEGACY_KEYS = ("SANDBOX_LLM_GATEWAY_URL", "SANDBOX_AI_GATEWAY_WORKER_URL")
RESTART_COMMAND = "hogli start"
LENT_RESTART_COMMAND = "hogli stop && devbox-secrets run -- hogli up -d"
MODAL_TOML_PATH = Path.home() / ".modal.toml"
OUTPUT_WIDTH = 100
TAILSCALE_TIMEOUT_SECONDS = 30
TAILSCALE_STEP = "Tailscale: install, join the PostHog tailnet, enable Funnel"

TokenState = Literal["live", "expiring", "unchecked", "dead"]


@dataclass(frozen=True)
class TokenHealth:
    state: TokenState
    problem: str | None
    expires_at: datetime | None = None
    remaining_usd: float | None = None
    cap_usd: float | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class ProbeCheck:
    name: str
    method: str
    url: str
    authorized: bool
    expected: int | None


@dataclass(frozen=True, kw_only=True, slots=True)
class Probe:
    check: ProbeCheck
    status: int | None

    @property
    def ok(self) -> bool:
        if self.status is None:
            return False
        if self.check.expected is None:
            return self.status != 404 and self.status < 500
        return self.status == self.check.expected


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


def lent_secrets(environ: Mapping[str, str]) -> dict[str, str]:
    if environ.get(LENT_MARKER) != "1":
        return {}
    names = set(environ.get(LENT_NAMES, "").split())
    return {key: environ[key] for key in (*MODAL_KEYS, TOKEN_KEY) if key in names and environ.get(key)}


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
    return token_health(current, timeout_seconds=TOKEN_STATUS_TIMEOUT_SECONDS).problem


def token_health(token: str, *, timeout_seconds: float) -> TokenHealth:
    if not token.startswith("phe_"):
        return TokenHealth("dead", "not a phe_ token")
    try:
        status = gateway.token_status(posthog_auth.DEFAULT_HOST, token, timeout_seconds=timeout_seconds)
    except gateway.GatewayRefusal as error:
        if error.status_code == 404:
            return TokenHealth("dead", "unknown to the gateway")
        return TokenHealth("unchecked", f"could not check the current one: {error.message}")
    except click.ClickException as error:
        return TokenHealth("unchecked", f"unchecked ({error.message})")
    if status.get("status") != "live":
        return TokenHealth("dead", f"{status.get('status')}")
    try:
        expires_at = datetime.fromisoformat(str(status["expires_at"]))
    except (KeyError, ValueError):
        return TokenHealth("dead", "no expiry")
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    remaining_usd = _usd(status.get("remaining_usd"))
    cap_usd = _usd(status.get("cap_usd"))
    if remaining_usd is not None and remaining_usd <= 0:
        return TokenHealth("dead", "budget spent", expires_at, remaining_usd, cap_usd)
    if expires_at - datetime.now(UTC) < TOKEN_REFRESH_WINDOW:
        return TokenHealth("expiring", "expires within 2 hours", expires_at, remaining_usd, cap_usd)
    return TokenHealth("live", None, expires_at, remaining_usd, cap_usd)


def _usd(raw: object) -> float | None:
    if not isinstance(raw, int | float | str):
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def funnel_urls(dns: str) -> dict[str, str]:
    return {"SANDBOX_API_URL": f"https://{dns}", "SANDBOX_MCP_URL": f"https://{dns}:{FUNNEL_MCP_PORT}/mcp"}


def mask_secret(value: str) -> str:
    if len(value) <= 12:
        return "…"
    prefix = value[: value.index("_") + 1] if "_" in value[:5] else ""
    return f"{prefix}…{value[-4:]}"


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


def resolve_devbox(target: str) -> str:
    from hogli_commands.devbox.cli import resolve_workspace_name

    return resolve_workspace_name(target)[0]


def resolve_devbox_or_name(target: str) -> str:
    try:
        with contextlib.redirect_stdout(sys.stderr):
            return resolve_devbox(target)
    except (OSError, click.ClickException, SystemExit):
        return target


def port_open(port: int) -> bool:
    from hogli_commands.devbox.cli import _local_port_is_available

    return not _local_port_is_available(port)


def probe(
    check: ProbeCheck,
    *,
    timeout_seconds: float | tuple[float, float] = PROBE_TIMEOUT_SECONDS,
) -> Probe:
    import requests

    headers = {"Authorization": PROBE_AUTHORIZATION} if check.authorized else {}
    status: int | None
    try:
        status = requests.request(
            check.method, check.url, headers=headers, timeout=timeout_seconds, allow_redirects=False
        ).status_code
    except requests.RequestException:
        status = None
    return Probe(check=check, status=status)


def tailscale(
    args: list[str], *, timeout_seconds: float = TAILSCALE_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    cli = coder.tailscale_cli()
    if cli is None:
        raise click.ClickException(TAILSCALE_STEP)
    path, env = cli
    try:
        completed = subprocess.run(
            [path, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise click.ClickException(f"`tailscale {' '.join(args)}` timed out")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise click.ClickException(f"`tailscale {' '.join(args)}` failed: {detail}")
    return completed


def funnel_config(*, timeout_seconds: float = TAILSCALE_TIMEOUT_SECONDS) -> dict[str, Any]:
    output = tailscale(["funnel", "status", "--json"], timeout_seconds=timeout_seconds).stdout.strip()
    if not output:
        return {}
    try:
        config = json.loads(output)
    except json.JSONDecodeError:
        raise click.ClickException("`tailscale funnel status --json` is not JSON")
    if not isinstance(config, dict):
        raise click.ClickException("`tailscale funnel status --json` has an odd shape")
    return config
