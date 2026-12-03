from __future__ import annotations

import os
import ssl
import json
import time
import signal
import socket
import subprocess
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NoReturn

import click
import requests
from hogli.manifest import REPO_ROOT

from hogli_commands import env_file
from hogli_commands.devbox import coder, secrets_lend
from hogli_commands.devbox.cli import _skip_startup_wait
from hogli_commands.tasks import _shared
from hogli_commands.tasks._shared import ENV, ENV_LOCAL, LENT_RESTART_COMMAND, TOKEN_KEY

GATE_PORT = 8011
MCP_GATE_PORT = 8012
STATE_PATH = Path.home() / ".hogli" / "tasks-funnel.json"
FORWARD_LOG_PATH = Path.home() / ".hogli" / "tasks-funnel-forward.log"
REMOTE_SETUP_TIMEOUT_SECONDS = 180
FORWARD_READY_SECONDS = 30
FORWARD_STOP_SECONDS = 5
PUBLIC_DNS_URL = "https://cloudflare-dns.com/dns-query"
PUBLIC_READY_SECONDS = 300
PUBLIC_READY_ROUNDS = 3
PUBLIC_PROBE_INTERVAL_SECONDS = 2
PUBLIC_PROBE_TIMEOUT_SECONDS = 5

SETUP_STEP = "Funnel URLs not set: hogli tasks:setup"
STACK_STEP = "Stack not running: hogli start (devbox: on the box)"
UNSAFE_STEP = "8011/8012 not filtering: restart hogli start"
MODAL_STEP = "No Modal token on the laptop: hogli tasks:setup"
LEND_HOURS = 12
LOCAL_PROBE_PREFIX = "http://127.0.0.1:"
PUBLIC_STEP = "Funnel relays not public yet: retry hogli tasks:funnel up"
SSH_STEP = "No ssh to the devbox: hogli devbox:setup"

Ownership = Literal["free", "ours", "stale", "same", "foreign"]
ACTION_STYLES: dict[str, dict[str, Any]] = {
    "add": {"fg": "green"},
    "start": {"fg": "green"},
    "sync": {"fg": "cyan"},
    "replace": {"fg": "yellow"},
    "remove": {"fg": "red"},
    "stop": {"fg": "red"},
    "keep": {"dim": True},
}


@dataclass(frozen=True)
class State:
    devbox: str | None = None
    forward_pid: int | None = None
    funnels: Mapping[int, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Funnel:
    port: int
    target: str
    served: str | None
    ownership: Ownership


@dataclass(frozen=True, kw_only=True, slots=True)
class Row:
    name: str
    ok: bool | None
    summary: str
    fix: str | None = None


@click.group(name="tasks:funnel", help="Expose dev stack to sandboxes.")
def tasks_funnel() -> None:
    if os.environ.get("CODER_WORKSPACE_NAME"):
        raise click.ClickException("Run on your laptop: hogli tasks:funnel up --devbox <name>")


@tasks_funnel.command(name="up", help="Start the Funnel.")
@click.option("--devbox", "devbox_target", help="Devbox running the stack.")
@click.option("--dry-run", is_flag=True, help="Show plan only.")
@click.option("--non-interactive", is_flag=True, help="Never open a browser.")
def up(devbox_target: str | None, dry_run: bool, non_interactive: bool) -> None:
    dns = coder.tailscale_self_dns()
    if dns is None:
        _exit_with_steps({"tailscale": _shared.TAILSCALE_STEP})
    state = _load_state()
    devbox = None
    if devbox_target is not None:
        coder.ensure_runtime_ready()
        devbox = _shared.resolve_devbox(devbox_target)
        secrets_lend.require_own_unshared_box(devbox_target, devbox)
    if state.devbox is not None and state.devbox != devbox:
        raise click.ClickException(f"Funnel is up for {state.devbox}: hogli tasks:funnel down")
    targets = _targets(devbox)
    funnels = _plan_funnels(_shared.funnel_config(), targets, state.funnels)
    foreign = [funnel for funnel in funnels if funnel.ownership == "foreign"]
    if foreign:
        _refuse(foreign)
    forward_alive = _forward_alive(state.forward_pid, devbox)
    _print_up_plan(dns, devbox, funnels, forward_alive)
    if dry_run:
        _print_dry_run()
        return

    forward_pid = state.forward_pid if forward_alive else None
    if devbox is not None and forward_pid is None:
        forward_pid = _start_forward(devbox)
        _save_state(State(devbox=devbox, forward_pid=forward_pid, funnels=state.funnels))
    local = _run(_local_checks(targets))
    if _unsafe(local):
        _exit_with_steps({"gate": UNSAFE_STEP})
    owned = dict(state.funnels)
    added = [funnel for funnel in funnels if funnel.ownership in ("free", "stale")]
    for funnel in added:
        _shared.tailscale(["funnel", "--bg", "--yes", f"--https={funnel.port}", funnel.target])
        owned[funnel.port] = funnel.target
        _save_state(State(devbox=devbox, forward_pid=forward_pid, funnels=owned))
    public = _wait_until_public(dns, sorted(targets))
    urls = _shared.funnel_urls(dns)
    _shared.print_done(f"Funnel up: {urls['SANDBOX_API_URL']}")

    remaining = _laptop_env_steps(dns) if devbox is None else _sync_devbox(devbox_target, devbox, dns, non_interactive)
    if not all(probe.ok for probe in local):
        remaining["stack"] = STACK_STEP
    if not public:
        remaining["public"] = PUBLIC_STEP
    if remaining:
        _exit_with_steps(remaining)


@tasks_funnel.command(name="down", help="Stop what up started.")
@click.option("--dry-run", is_flag=True, help="Show plan only.")
def down(dry_run: bool) -> None:
    state = _load_state()
    config = _shared.funnel_config() if state.funnels else {}
    _shared.echo(click.style("Plan", bold=True))
    removals = []
    for port, target in state.funnels.items():
        if _served(config, port) == target:
            removals.append(port)
            _print_action("remove", f"Funnel on port {port} -> {target}")
        else:
            _print_action("keep", f"port {port}: changed, left alone")
    forward_alive = _forward_alive(state.forward_pid, state.devbox)
    if forward_alive:
        _print_action("stop", f"port forward to {state.devbox}")
    if not removals and not forward_alive:
        _shared.echo("  Nothing running.")
    if dry_run:
        _print_dry_run()
        return

    for port in removals:
        _shared.tailscale(["funnel", f"--https={port}", "off"])
    if forward_alive and state.forward_pid is not None:
        _stop_forward(state.forward_pid)
    STATE_PATH.unlink(missing_ok=True)
    _shared.print_done("Funnel down")


@tasks_funnel.command(name="status", help="Show Funnel health.")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
def status(as_json: bool) -> None:
    state = _load_state()
    dns = coder.tailscale_self_dns()
    targets = _targets(state.devbox)
    funnels: list[Funnel] = []
    funnels_error = None
    if dns is not None:
        try:
            funnels = _plan_funnels(_shared.funnel_config(), targets, state.funnels)
        except click.ClickException as error:
            funnels_error = error.message
    forward_alive = _forward_alive(state.forward_pid, state.devbox)
    probes = _probes(targets, dns)
    healthy = (
        dns is not None
        and funnels_error is None
        and len(funnels) == len(targets)
        and all(funnel.served == funnel.target for funnel in funnels)
        and all(probe.ok for probe in probes)
        and (state.devbox is None or forward_alive)
    )
    report = {
        "dns": dns,
        "funnels_error": funnels_error,
        "devbox": state.devbox,
        "forward": {"pid": state.forward_pid, "alive": forward_alive} if state.devbox else None,
        "funnels": [{"port": f.port, "served": f.served, "ownership": f.ownership} for f in funnels],
        "probes": [{"name": p.check.name, "url": p.check.url, "status": p.status, "ok": p.ok} for p in probes],
        "healthy": healthy,
    }
    if as_json:
        _shared.echo(json.dumps(report, indent=2))
    else:
        _print_rows(_status_rows(dns, state, funnels, funnels_error, forward_alive, probes))
    if not healthy:
        raise SystemExit(1)


def is_up() -> bool:
    state = _load_state()
    if state.devbox is not None:
        return True
    funnels = _plan_funnels(_shared.funnel_config(), _targets(None), state.funnels)
    return bool(funnels) and all(funnel.served == funnel.target for funnel in funnels)


def _load_state() -> State:
    try:
        raw = json.loads(STATE_PATH.read_text())
        funnels = {int(port): str(target) for port, target in raw.get("funnels", {}).items()}
        devbox, forward_pid = raw.get("devbox"), raw.get("forward_pid")
    except FileNotFoundError:
        return State()
    except (ValueError, AttributeError, TypeError):
        raise click.ClickException(f"Unreadable {STATE_PATH}: check `tailscale funnel status`, then delete it")
    if not set(funnels) <= {_shared.FUNNEL_API_PORT, _shared.FUNNEL_MCP_PORT}:
        raise click.ClickException(f"Unexpected ports in {STATE_PATH}: delete it")
    return State(devbox=devbox, forward_pid=forward_pid if isinstance(forward_pid, int) else None, funnels=funnels)


def _save_state(state: State) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"devbox": state.devbox, "forward_pid": state.forward_pid, "funnels": dict(state.funnels)}
    env_file.write(STATE_PATH, json.dumps(payload, indent=2) + "\n")


def _targets(devbox: str | None) -> dict[int, str]:
    api_port, mcp_port = (_shared.DEVBOX_API_PORT, _shared.DEVBOX_MCP_PORT) if devbox else (GATE_PORT, MCP_GATE_PORT)
    return {
        _shared.FUNNEL_API_PORT: f"{LOCAL_PROBE_PREFIX}{api_port}",
        _shared.FUNNEL_MCP_PORT: f"{LOCAL_PROBE_PREFIX}{mcp_port}",
    }


def _served(config: Mapping[str, Any], port: int) -> str | None:
    if any(_served_in(foreground, port) is not None for foreground in (config.get("Foreground") or {}).values()):
        return "(foreground funnel)"
    return _served_in(config, port)


def _served_in(config: Mapping[str, Any], port: int) -> str | None:
    suffix = f":{port}"
    tcp = (config.get("TCP") or {}).get(str(port))
    webs = [web for host, web in (config.get("Web") or {}).items() if host.endswith(suffix)]
    funneled = [host for host, on in (config.get("AllowFunnel") or {}).items() if on and host.endswith(suffix)]
    if tcp is None and not webs and not funneled:
        return None
    handlers = [handler for web in webs for handler in (web.get("Handlers") or {}).items()]
    if tcp != {"HTTPS": True} or len(handlers) != 1 or not funneled:
        return "(custom serve config)"
    path, handler = handlers[0]
    proxy = handler.get("Proxy")
    if path != "/" or set(handler) != {"Proxy"} or not isinstance(proxy, str):
        return "(custom serve config)"
    return proxy


def _plan_funnels(config: Mapping[str, Any], targets: Mapping[int, str], owned: Mapping[int, str]) -> list[Funnel]:
    funnels = []
    for port, target in targets.items():
        served = _served(config, port)
        funnels.append(Funnel(port, target, served, _ownership(served, target, owned.get(port))))
    return funnels


def _ownership(served: str | None, target: str, recorded: str | None) -> Ownership:
    if served is None:
        return "free"
    if served == recorded:
        return "ours" if served == target else "stale"
    if served == target:
        return "same"
    return "foreign"


def _refuse(foreign: list[Funnel]) -> NoReturn:
    _shared.echo(click.style("Not ours, left alone:", fg="red"), err=True)
    for funnel in foreign:
        _shared.echo(f"  port {funnel.port} serves {funnel.served}", err=True)
    ports = ", ".join(str(funnel.port) for funnel in foreign)
    _exit_with_steps({"foreign": (f"Port {ports} in use: tailscale funnel --https=<port> off, then retry")})


def _print_up_plan(dns: str, devbox: str | None, funnels: list[Funnel], forward_alive: bool) -> None:
    _shared.echo(click.style(f"Plan ({dns})", bold=True))
    if devbox is not None:
        _print_action(
            "keep" if forward_alive else "start",
            f"coder port-forward {devbox} --tcp={_shared.DEVBOX_API_PORT}:{GATE_PORT} --tcp={_shared.DEVBOX_MCP_PORT}:{MCP_GATE_PORT}",
        )
    for funnel in funnels:
        action = {"free": "add", "stale": "replace", "ours": "keep", "same": "keep"}[funnel.ownership]
        note = " (not ours)" if funnel.ownership == "same" else ""
        _print_action(action, f"Funnel on port {funnel.port} -> {funnel.target}{note}")
    if devbox is not None:
        _print_action("sync", f"lend tokens, set Funnel URLs on {devbox}")


def _print_action(action: str, text: str) -> None:
    _shared.echo(f"  {click.style(f'{action:<8}', **ACTION_STYLES[action])} {text}")


def _print_dry_run() -> None:
    _shared.echo()
    _shared.echo(click.style("[DRY-RUN] Nothing changed.", bold=True))


def _forward_alive(pid: int | None, devbox: str | None) -> bool:
    if pid is None or devbox is None:
        return False
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    command = completed.stdout.strip()
    return completed.returncode == 0 and "port-forward" in command and devbox in command.split()


def _start_forward(devbox: str) -> int:
    for port in _shared.DEVBOX_FORWARD_PORTS:
        if _shared.port_open(port):
            raise click.ClickException(f"Port {port} in use: free it and retry")
    args = coder.port_forward_args(
        devbox, [(_shared.DEVBOX_API_PORT, GATE_PORT), (_shared.DEVBOX_MCP_PORT, MCP_GATE_PORT)]
    )
    FORWARD_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with FORWARD_LOG_PATH.open("a") as log:
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    previous = {number: signal.signal(number, _raise_exit) for number in (signal.SIGTERM, signal.SIGHUP)}
    try:
        _wait_for_forward(process)
    except BaseException:
        _stop_forward(process.pid)
        process.wait(timeout=FORWARD_STOP_SECONDS)
        raise
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    _shared.print_done(f"Port forward to {devbox} (pid {process.pid})")
    return process.pid


def _wait_for_forward(process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + FORWARD_READY_SECONDS
    while not all(_shared.port_open(port) for port in _shared.DEVBOX_FORWARD_PORTS):
        if process.poll() is not None or time.monotonic() > deadline:
            raise click.ClickException(f"Port forward failed: see {FORWARD_LOG_PATH}")
        time.sleep(0.5)


def _raise_exit(number: int, _frame: object) -> NoReturn:
    raise SystemExit(128 + number)


def _stop_forward(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + FORWARD_STOP_SECONDS
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return


def _laptop_env_steps(dns: str) -> dict[str, str]:
    parsed = _shared.parsed_env(_shared.read_env(Path(REPO_ROOT)))
    if all(_shared.effective(parsed, key) == value for key, value in _shared.funnel_urls(dns).items()):
        return {}
    return {"setup": SETUP_STEP}


def _sync_devbox(target: str, devbox: str, dns: str, non_interactive: bool) -> dict[str, str]:
    if not coder.coder_ssh_alias_configured(devbox):
        return {"ssh": SSH_STEP}
    token, remaining = _ensure_local_token(Path(REPO_ROOT), non_interactive)
    if token is None:
        return remaining
    modal = _laptop_modal(Path(REPO_ROOT))
    if modal is None:
        return {"modal": MODAL_STEP}
    references = [secrets_lend.SecretReference(key, value) for key, value in modal.items() if value.startswith("op://")]
    values = {key: value for key, value in modal.items() if not value.startswith("op://")}
    names = secrets_lend.lend(target, devbox, references, {**values, TOKEN_KEY: token}, hours=LEND_HOURS)
    _shared.print_done(f"Lent {', '.join(names)} to {devbox} for {LEND_HOURS}h")
    setup = ["tasks:setup", "--yes", "--json", "--funnel-host", dns]
    _shared.echo(f"Running tasks:setup on {devbox}")
    _skip_startup_wait()
    try:
        completed = coder.run_in_workspace(
            devbox,
            [*secrets_lend.LENT_RUNNER, "./bin/hogli", *setup],
            timeout=REMOTE_SETUP_TIMEOUT_SECONDS,
            in_flox=True,
        )
    except subprocess.TimeoutExpired:
        return {"devbox": f"tasks:setup timed out on {devbox}: run it there"}
    report = coder.remote_json(completed.stdout) if completed.returncode == 0 else None
    if report is None:
        return {"devbox": _remote_failure_step(devbox, dns, completed.stderr.replace(token, "…"))}
    for write in report.get("writes", []):
        _shared.print_done(f"Updated {write['file']} on {devbox}")
    for item in report.get("remaining", []):
        remaining[f"devbox:{item['topic']}"] = f"On {devbox}: {item['step']}"
    _shared.echo(f"Next, on {devbox}: re-activate flox, then {LENT_RESTART_COMMAND}")
    return remaining


def _laptop_modal(root: Path) -> dict[str, str] | None:
    parsed = _shared.parsed_env(_shared.read_env(root))
    modal = {key: _shared.effective(parsed, key) or os.environ.get(key) for key in _shared.MODAL_KEYS}
    if not all(modal.values()):
        return None
    return {key: value for key, value in modal.items() if value}


def _ensure_local_token(root: Path, non_interactive: bool) -> tuple[str | None, dict[str, str]]:
    texts = _shared.read_env(root)
    parsed = _shared.parsed_env(texts)
    token = _shared.effective(parsed, TOKEN_KEY) or os.environ.get(TOKEN_KEY)
    problem = _shared.token_refresh_reason(token, False)
    if problem is None:
        return token, {}
    if non_interactive:
        return None, {"token": _shared.token_step(problem)}
    remaining: dict[str, str] = {}
    minted = _shared.mint_token(remaining)
    if minted is None:
        return None, remaining
    assign: dict[str, dict[str, str]] = {ENV: {}, ENV_LOCAL: {}}
    assign[ENV if TOKEN_KEY in parsed[ENV] else ENV_LOCAL][TOKEN_KEY] = minted
    _shared.write_env(root, texts, assign, {ENV: set(), ENV_LOCAL: set()}, on_write=_shared.print_write)
    return minted, remaining


def _remote_failure_step(devbox: str, dns: str, stderr: str) -> str:
    if "No such option" in stderr or "No such command" in stderr:
        return f"{devbox} checkout is too old: hogli devbox:sync, then retry"
    detail = stderr.strip().splitlines()[-1] if stderr.strip() else "no output"
    return f"tasks:setup failed on {devbox} ({detail}): hogli tasks:setup --funnel-host {dns}"


def _probes(targets: Mapping[int, str], dns: str | None) -> list[_shared.Probe]:
    checks = _local_checks(targets)
    urls = _shared.funnel_urls(dns) if dns is not None else None
    if urls is not None:
        checks.extend(_checks_for("public URL", urls["SANDBOX_API_URL"]))
        checks.extend(_mcp_checks("public MCP", f"https://{dns}:{_shared.FUNNEL_MCP_PORT}"))
    return _run(checks)


def _local_checks(targets: Mapping[int, str]) -> list[_shared.ProbeCheck]:
    return [
        *_checks_for("gate", targets[_shared.FUNNEL_API_PORT]),
        *_mcp_checks("MCP gate", targets[_shared.FUNNEL_MCP_PORT]),
    ]


def _run(checks: list[_shared.ProbeCheck]) -> list[_shared.Probe]:
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        return list(pool.map(_shared.probe, checks))


def _mcp_checks(label: str, base: str) -> list[_shared.ProbeCheck]:
    return [
        _shared.ProbeCheck(
            name=f"{label} blocks no token", method="POST", url=f"{base}/mcp", authorized=False, expected=404
        ),
        _shared.ProbeCheck(
            name=f"{label} blocks /metrics", method="GET", url=f"{base}/metrics", authorized=True, expected=404
        ),
    ]


def _checks_for(label: str, base: str) -> list[_shared.ProbeCheck]:
    api = f"{base}/api/users/@me/"
    return [
        _shared.ProbeCheck(
            name=f"{label} blocks /login", method="GET", url=f"{base}/login", authorized=False, expected=404
        ),
        _shared.ProbeCheck(
            name=f"{label} blocks /api without a token", method="GET", url=api, authorized=False, expected=404
        ),
        _shared.ProbeCheck(
            name=f"{label} passes /api with a token", method="GET", url=api, authorized=True, expected=None
        ),
    ]


def _status_rows(
    dns: str | None,
    state: State,
    funnels: list[Funnel],
    funnels_error: str | None,
    forward_alive: bool,
    probes: list[_shared.Probe],
) -> list[Row]:
    if dns is None:
        return [Row(name="tailscale", ok=False, summary="not connected", fix=_shared.TAILSCALE_STEP)]
    rows = [Row(name="tailscale", ok=True, summary=dns)]
    if state.devbox is not None:
        forward_fix = None if forward_alive else "Port forward down: hogli tasks:funnel up"
        rows.append(Row(name="forward", ok=forward_alive, summary=state.devbox, fix=forward_fix))
    local = [probe for probe in probes if probe.check.url.startswith(LOCAL_PROBE_PREFIX)]
    rows.append(_probe_row("stack", local))
    funnel = _funnel_row(funnels, funnels_error)
    rows.append(funnel)
    if funnel.ok:
        public = [probe for probe in probes if not probe.check.url.startswith(LOCAL_PROBE_PREFIX)]
        rows.append(_probe_row("public", public))
    else:
        rows.append(Row(name="public", ok=None, summary="skipped, funnel off"))
    return rows


def _probe_row(name: str, probes: list[_shared.Probe]) -> Row:
    if all(probe.status is None for probe in probes):
        fix = STACK_STEP if name == "stack" else PUBLIC_STEP
        return Row(name=name, ok=False, summary="not running" if name == "stack" else "no answer", fix=fix)
    failed = [probe for probe in probes if not probe.ok]
    if not failed:
        return Row(name=name, ok=True, summary=f"{len(probes)} checks pass")
    summary = "; ".join(f"{probe.check.name}: got {probe.status or 'no answer'}" for probe in failed)
    return Row(name=name, ok=False, summary=summary, fix=UNSAFE_STEP if _unsafe(failed) else STACK_STEP)


def _unsafe(probes: list[_shared.Probe]) -> bool:
    blocking = [probe for probe in probes if probe.check.expected is not None and probe.status is not None]
    return any(probe.status != probe.check.expected for probe in blocking)


def _funnel_row(funnels: list[Funnel], funnels_error: str | None) -> Row:
    if funnels_error is not None:
        return Row(name="funnel", ok=False, summary=funnels_error)
    if funnels and all(funnel.served == funnel.target for funnel in funnels):
        routes = ", ".join(f":{funnel.port} -> {funnel.target.rsplit(':', 1)[-1]}" for funnel in funnels)
        return Row(name="funnel", ok=True, summary=routes)
    if all(funnel.served is None for funnel in funnels):
        return Row(name="funnel", ok=False, summary="off", fix="Funnel off: hogli tasks:funnel up")
    wrong = ", ".join(f":{funnel.port} serves {funnel.served}" for funnel in funnels if funnel.served != funnel.target)
    return Row(name="funnel", ok=False, summary=wrong, fix="Funnel ports taken: hogli tasks:funnel up")


def _print_rows(rows: list[Row]) -> None:
    _shared.echo(click.style("Funnel", bold=True))
    width = max(len(row.name) for row in rows)
    marks = {True: click.style("✓", fg="green"), False: click.style("✗", fg="red"), None: click.style("-", dim=True)}
    for row in rows:
        _shared.echo(f"  {marks[row.ok]} {click.style(f'{row.name:<{width}}', bold=True)}  {row.summary}")
    _shared.print_remaining({row.name: row.fix for row in rows if row.fix is not None})


def _exit_with_steps(remaining: Mapping[str, str]) -> NoReturn:
    _shared.print_remaining(remaining)
    raise SystemExit(1)


def _wait_until_public(dns: str, ports: list[int]) -> bool:
    try:
        ips = _public_ips(dns)
    except (requests.RequestException, ValueError, KeyError):
        return True
    if not ips:
        return True
    _shared.echo("Waiting for the Funnel relays to go public")
    deadline = time.monotonic() + PUBLIC_READY_SECONDS
    clean_rounds = 0
    while clean_rounds < PUBLIC_READY_ROUNDS:
        failing = [(ip, port) for ip in ips for port in ports if not _relay_answers(ip, dns, port)]
        clean_rounds = 0 if failing else clean_rounds + 1
        if clean_rounds < PUBLIC_READY_ROUNDS:
            if time.monotonic() >= deadline:
                return False
            time.sleep(PUBLIC_PROBE_INTERVAL_SECONDS)
    return True


def _public_ips(host: str) -> list[str]:
    response = requests.get(
        PUBLIC_DNS_URL,
        params={"name": host, "type": "A"},
        headers={"accept": "application/dns-json"},
        timeout=PUBLIC_PROBE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return sorted({answer["data"] for answer in response.json().get("Answer", []) if answer.get("type") == 1})


def _relay_answers(ip: str, host: str, port: int) -> bool:
    context = ssl.create_default_context()
    try:
        with (
            socket.create_connection((ip, port), timeout=PUBLIC_PROBE_TIMEOUT_SECONDS) as raw,
            context.wrap_socket(raw, server_hostname=host) as connection,
        ):
            connection.sendall(f"HEAD / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            return connection.recv(16).startswith(b"HTTP/")
    except (OSError, ssl.SSLError):
        return False
