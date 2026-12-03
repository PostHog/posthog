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
from hogli_commands.devbox.cli import _local_port_is_available, _skip_startup_wait, resolve_workspace_name
from hogli_commands.tasks import _shared
from hogli_commands.tasks._shared import ENV, ENV_LOCAL, LENT_RESTART_COMMAND, TOKEN_KEY

API_PUBLIC_PORT = 443
MCP_PUBLIC_PORT = 10000
GATE_PORT = 8011
MCP_GATE_PORT = 8012
DEVBOX_API_PORT = 28011
DEVBOX_MCP_PORT = 28012
STATE_PATH = Path.home() / ".hogli" / "tasks-funnel.json"
FORWARD_LOG_PATH = Path.home() / ".hogli" / "tasks-funnel-forward.log"
TAILSCALE_TIMEOUT_SECONDS = 30
REMOTE_SETUP_TIMEOUT_SECONDS = 180
FORWARD_READY_SECONDS = 30
FORWARD_STOP_SECONDS = 5
PROBE_TIMEOUT_SECONDS = 10
PUBLIC_DNS_URL = "https://cloudflare-dns.com/dns-query"
PUBLIC_READY_SECONDS = 300
PUBLIC_READY_ROUNDS = 3
PUBLIC_PROBE_INTERVAL_SECONDS = 2
PUBLIC_PROBE_TIMEOUT_SECONDS = 5
PROBE_AUTHORIZATION = "Bearer pha_hogli-tasks-funnel-probe"

TAILSCALE_STEP = "Tailscale: install, join the PostHog tailnet, enable Funnel"
SETUP_STEP = "Funnel URLs not set: hogli tasks:setup"
GATE_STEP = "Proxy not serving 8011: restart hogli start (devbox: on the box)"
MODAL_STEP = "No Modal token on the laptop: hogli tasks:setup"
LEND_HOURS = 12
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
        _exit_with_steps({"tailscale": TAILSCALE_STEP})
    state = _load_state()
    devbox = None
    if devbox_target is not None:
        coder.ensure_runtime_ready()
        devbox = _resolve_devbox(devbox_target)
        secrets_lend.require_own_unshared_box(devbox_target, devbox)
    if state.devbox is not None and state.devbox != devbox:
        raise click.ClickException(f"Funnel is up for {state.devbox}: hogli tasks:funnel down")
    targets = _targets(devbox)
    funnels = _plan_funnels(_read_serve_config(), targets, state.funnels)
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
    if not all(probe.ok for probe in _run(_local_checks(targets))):
        _exit_with_steps({"gate": GATE_STEP})
    owned = dict(state.funnels)
    added = [funnel for funnel in funnels if funnel.ownership in ("free", "stale")]
    for funnel in added:
        _tailscale(["funnel", "--bg", "--yes", f"--https={funnel.port}", funnel.target])
        owned[funnel.port] = funnel.target
        _save_state(State(devbox=devbox, forward_pid=forward_pid, funnels=owned))
    public = _wait_until_public(dns, sorted(targets))
    _shared.print_done(f"Funnel up: https://{dns}")

    remaining = _laptop_env_steps(dns) if devbox is None else _sync_devbox(devbox_target, devbox, dns, non_interactive)
    if not public:
        remaining["public"] = PUBLIC_STEP
    if remaining:
        _exit_with_steps(remaining)


@tasks_funnel.command(name="down", help="Stop what up started.")
@click.option("--dry-run", is_flag=True, help="Show plan only.")
def down(dry_run: bool) -> None:
    state = _load_state()
    config = _read_serve_config() if state.funnels else {}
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
        _tailscale(["funnel", f"--https={port}", "off"])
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
            funnels = _plan_funnels(_read_serve_config(), targets, state.funnels)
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
        _print_status(dns, state, funnels, forward_alive, probes)
        if funnels_error is not None:
            _shared.print_check(False, f"Funnel config: {funnels_error}")
    if not healthy:
        raise SystemExit(1)


def _resolve_devbox(target: str) -> str:
    return resolve_workspace_name(target)[0]


def is_up() -> bool:
    state = _load_state()
    if state.devbox is not None:
        return True
    funnels = _plan_funnels(_read_serve_config(), _targets(None), state.funnels)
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
    if not set(funnels) <= {API_PUBLIC_PORT, MCP_PUBLIC_PORT}:
        raise click.ClickException(f"Unexpected ports in {STATE_PATH}: delete it")
    return State(devbox=devbox, forward_pid=forward_pid if isinstance(forward_pid, int) else None, funnels=funnels)


def _save_state(state: State) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"devbox": state.devbox, "forward_pid": state.forward_pid, "funnels": dict(state.funnels)}
    env_file.write(STATE_PATH, json.dumps(payload, indent=2) + "\n")


def _targets(devbox: str | None) -> dict[int, str]:
    api_port, mcp_port = (DEVBOX_API_PORT, DEVBOX_MCP_PORT) if devbox else (GATE_PORT, MCP_GATE_PORT)
    return {API_PUBLIC_PORT: f"http://127.0.0.1:{api_port}", MCP_PUBLIC_PORT: f"http://127.0.0.1:{mcp_port}"}


def _tailscale(args: list[str]) -> subprocess.CompletedProcess[str]:
    cli = coder.tailscale_cli()
    if cli is None:
        _exit_with_steps({"tailscale": TAILSCALE_STEP})
    path, env = cli
    try:
        completed = subprocess.run(
            [path, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=TAILSCALE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise click.ClickException(f"`tailscale {' '.join(args)}` timed out")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise click.ClickException(f"`tailscale {' '.join(args)}` failed: {detail}")
    return completed


def _read_serve_config() -> dict[str, Any]:
    output = _tailscale(["funnel", "status", "--json"]).stdout.strip()
    if not output:
        return {}
    try:
        config = json.loads(output)
    except json.JSONDecodeError:
        raise click.ClickException("`tailscale funnel status --json` is not JSON")
    if not isinstance(config, dict):
        raise click.ClickException("`tailscale funnel status --json` has an odd shape")
    return config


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
            f"coder port-forward {devbox} --tcp={DEVBOX_API_PORT}:{GATE_PORT} --tcp={DEVBOX_MCP_PORT}:{MCP_GATE_PORT}",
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
    for port in (DEVBOX_API_PORT, DEVBOX_MCP_PORT):
        if not _local_port_is_available(port):
            raise click.ClickException(f"Port {port} in use: free it and retry")
    args = coder.port_forward_args(devbox, [(DEVBOX_API_PORT, GATE_PORT), (DEVBOX_MCP_PORT, MCP_GATE_PORT)])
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
    while _local_port_is_available(DEVBOX_API_PORT) or _local_port_is_available(DEVBOX_MCP_PORT):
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
    wanted = {"SANDBOX_API_URL": f"https://{dns}", "SANDBOX_MCP_URL": f"https://{dns}:{MCP_PUBLIC_PORT}/mcp"}
    if all(_shared.effective(parsed, key) == value for key, value in wanted.items()):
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


def _probes(targets: Mapping[int, str], dns: str | None) -> list[Probe]:
    checks = _local_checks(targets)
    if dns is not None:
        checks.extend(_checks_for("public URL", f"https://{dns}"))
        checks.extend(_mcp_checks("public MCP", f"https://{dns}:{MCP_PUBLIC_PORT}"))
    return _run(checks)


def _local_checks(targets: Mapping[int, str]) -> list[ProbeCheck]:
    return [*_checks_for("gate", targets[API_PUBLIC_PORT]), *_mcp_checks("MCP gate", targets[MCP_PUBLIC_PORT])]


def _run(checks: list[ProbeCheck]) -> list[Probe]:
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        return list(pool.map(_probe, checks))


def _mcp_checks(label: str, base: str) -> list[ProbeCheck]:
    return [
        ProbeCheck(name=f"{label} blocks no token", method="POST", url=f"{base}/mcp", authorized=False, expected=404),
        ProbeCheck(name=f"{label} blocks /metrics", method="GET", url=f"{base}/metrics", authorized=True, expected=404),
    ]


def _checks_for(label: str, base: str) -> list[ProbeCheck]:
    api = f"{base}/api/users/@me/"
    return [
        ProbeCheck(name=f"{label} blocks /login", method="GET", url=f"{base}/login", authorized=False, expected=404),
        ProbeCheck(name=f"{label} blocks /api without a token", method="GET", url=api, authorized=False, expected=404),
        ProbeCheck(name=f"{label} passes /api with a token", method="GET", url=api, authorized=True, expected=None),
    ]


def _probe(check: ProbeCheck) -> Probe:
    import requests

    headers = {"Authorization": PROBE_AUTHORIZATION} if check.authorized else {}
    status: int | None
    try:
        status = requests.request(
            check.method, check.url, headers=headers, timeout=PROBE_TIMEOUT_SECONDS, allow_redirects=False
        ).status_code
    except requests.RequestException:
        status = None
    return Probe(check=check, status=status)


def _print_status(
    dns: str | None, state: State, funnels: list[Funnel], forward_alive: bool, probes: list[Probe]
) -> None:
    _shared.echo(click.style(f"Tailscale: {dns or 'not connected'}", bold=True))
    for funnel in funnels:
        _shared.echo(f"  Funnel on port {funnel.port}: {funnel.served or 'nothing'} ({funnel.ownership})")
    if state.devbox is not None:
        alive = "running" if forward_alive else "down: hogli tasks:funnel up"
        _shared.print_check(forward_alive, f"port forward to {state.devbox}: {alive}")
    for probe in probes:
        status = probe.status if probe.status is not None else "no answer"
        expected = probe.check.expected if probe.check.expected is not None else "not 404"
        _shared.print_check(probe.ok, f"{probe.check.name}: {status} (expected {expected})")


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
