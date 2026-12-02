from __future__ import annotations

import os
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
from hogli.manifest import REPO_ROOT

from hogli_commands import env_file
from hogli_commands.devbox import coder
from hogli_commands.tasks import _shared
from hogli_commands.tasks._shared import ENV, ENV_LOCAL, TOKEN_KEY

API_PUBLIC_PORT = 443
MCP_PUBLIC_PORT = 10000
GATE_PORT = 8011
MCP_PORT = 8787
DEVBOX_API_PORT = 28011
DEVBOX_MCP_PORT = 28787
STATE_PATH = Path.home() / ".hogli" / "tasks-funnel.json"
FORWARD_LOG_PATH = Path.home() / ".hogli" / "tasks-funnel-forward.log"
TAILSCALE_TIMEOUT_SECONDS = 30
REMOTE_SETUP_TIMEOUT_SECONDS = 180
FORWARD_READY_SECONDS = 30
FORWARD_STOP_SECONDS = 5
PROBE_TIMEOUT_SECONDS = 10
PROBE_AUTHORIZATION = "Bearer hogli-tasks-funnel-probe"

TAILSCALE_STEP = "Install Tailscale, connect it to the PostHog tailnet, and enable Funnel for this machine."
SETUP_STEP = "Run `hogli tasks:setup` so SANDBOX_API_URL and SANDBOX_MCP_URL point at this machine's Funnel."
GATE_STEP = (
    "The token gate on port 8011 does not answer. Restart the dev stack (`hogli up -d`, on the devbox with --devbox) "
    "so the proxy container listens on it, then check with `hogli tasks:funnel status`."
)
SSH_STEP = "Run `hogli devbox:setup` so hogli can reach the devbox over ssh, then re-run `hogli tasks:funnel up`."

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


@click.group(name="tasks:funnel", help="Expose your dev stack to Modal task sandboxes through Tailscale Funnel.")
def tasks_funnel() -> None:
    if os.environ.get("CODER_WORKSPACE_NAME"):
        raise click.ClickException(
            "tasks:funnel runs on your laptop: devboxes have no Tailscale. "
            "Run `hogli tasks:funnel up --devbox <name>` on your laptop instead."
        )


@tasks_funnel.command(name="up", help="Start the Funnels, and the devbox port forward with --devbox.")
@click.option("--devbox", "devbox_target", help="Devbox that runs the stack. Without it, the stack on this machine.")
@click.option("--dry-run", is_flag=True, help="Print what would change and change nothing.")
@click.option("--non-interactive", is_flag=True, help="Never open a browser to mint a gateway dev token.")
def up(devbox_target: str | None, dry_run: bool, non_interactive: bool) -> None:
    dns = coder.tailscale_self_dns()
    if dns is None:
        _exit_with_steps({"tailscale": TAILSCALE_STEP})
    state = _load_state()
    devbox = None
    if devbox_target is not None:
        coder.ensure_runtime_ready()
        devbox = _resolve_devbox(devbox_target)
    if state.devbox is not None and state.devbox != devbox:
        raise click.ClickException(f"The Funnel is up for devbox {state.devbox}. Run `hogli tasks:funnel down` first.")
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
    owned = dict(state.funnels)
    for funnel in funnels:
        if funnel.ownership in ("free", "stale"):
            _tailscale(["funnel", "--bg", "--yes", f"--https={funnel.port}", funnel.target])
            owned[funnel.port] = funnel.target
            _save_state(State(devbox=devbox, forward_pid=forward_pid, funnels=owned))
    _shared.print_done(f"Funnel up: https://{dns} (API) and https://{dns}:{MCP_PUBLIC_PORT}/mcp (MCP)")

    remaining = _laptop_env_steps(dns) if devbox is None else _sync_devbox(devbox, dns, non_interactive)
    if not _probe(_checks_for("gate", targets[API_PUBLIC_PORT])[0]).ok:
        remaining["gate"] = GATE_STEP
    if remaining:
        _exit_with_steps(remaining)


@tasks_funnel.command(name="down", help="Remove only the Funnels and port forward that `up` started.")
@click.option("--dry-run", is_flag=True, help="Print what would change and change nothing.")
def down(dry_run: bool) -> None:
    state = _load_state()
    config = _read_serve_config() if state.funnels else {}
    _shared.echo(click.style("Plan for taking the tasks Funnel down", bold=True))
    removals = []
    for port, target in state.funnels.items():
        if _served(config, port) == target:
            removals.append(port)
            _print_action("remove", f"Funnel on port {port} -> {target}")
        else:
            _print_action("keep", f"port {port}: no longer serves {target}, left alone")
    forward_alive = _forward_alive(state.forward_pid, state.devbox)
    if forward_alive:
        _print_action("stop", f"coder port-forward to {state.devbox} (pid {state.forward_pid})")
    if not removals and not forward_alive:
        _shared.echo("  Nothing that tasks:funnel started is running.")
    if dry_run:
        _print_dry_run()
        return

    for port in removals:
        _tailscale(["funnel", f"--https={port}", "off"])
    if forward_alive and state.forward_pid is not None:
        _stop_forward(state.forward_pid)
    STATE_PATH.unlink(missing_ok=True)
    _shared.print_done("Funnel down")


@tasks_funnel.command(name="status", help="Show the Funnels, the port forward, and whether the gate answers.")
@click.option("--json", "as_json", is_flag=True, help="Print the status as JSON.")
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
    from hogli_commands.devbox.cli import resolve_workspace_name

    if any(workspace.get("name") == target for workspace in coder.list_user_workspaces()):
        return target
    return resolve_workspace_name(target)[0]


def _load_state() -> State:
    try:
        raw = json.loads(STATE_PATH.read_text())
        funnels = {int(port): str(target) for port, target in raw.get("funnels", {}).items()}
        devbox, forward_pid = raw.get("devbox"), raw.get("forward_pid")
    except FileNotFoundError:
        return State()
    except (ValueError, AttributeError, TypeError):
        raise click.ClickException(
            f"{STATE_PATH} is not a state file tasks:funnel wrote. Check `tailscale funnel status`, "
            "remove the Funnels you no longer need, then delete the file."
        )
    if not set(funnels) <= {API_PUBLIC_PORT, MCP_PUBLIC_PORT}:
        raise click.ClickException(f"{STATE_PATH} records Funnels on ports tasks:funnel does not use.")
    return State(devbox=devbox, forward_pid=forward_pid if isinstance(forward_pid, int) else None, funnels=funnels)


def _save_state(state: State) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"devbox": state.devbox, "forward_pid": state.forward_pid, "funnels": dict(state.funnels)}
    env_file.write(STATE_PATH, json.dumps(payload, indent=2) + "\n")


def _targets(devbox: str | None) -> dict[int, str]:
    api_port, mcp_port = (DEVBOX_API_PORT, DEVBOX_MCP_PORT) if devbox else (GATE_PORT, MCP_PORT)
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
        raise click.ClickException(f"`tailscale {' '.join(args)}` timed out. Is Funnel enabled for this machine?")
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
        raise click.ClickException("`tailscale funnel status --json` did not return JSON, so nothing was changed.")
    if not isinstance(config, dict):
        raise click.ClickException("`tailscale funnel status --json` returned an unexpected shape.")
    return config


def _served(config: Mapping[str, Any], port: int) -> str | None:
    if any(_served_in(foreground, port) is not None for foreground in (config.get("Foreground") or {}).values()):
        return "(a foreground tailscale funnel)"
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
        return "(a custom tailscale serve config)"
    path, handler = handlers[0]
    proxy = handler.get("Proxy")
    if path != "/" or set(handler) != {"Proxy"} or not isinstance(proxy, str):
        return "(a custom tailscale serve config)"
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
    _shared.echo(click.style("Refusing to change Funnels that tasks:funnel did not create:", fg="red"), err=True)
    for funnel in foreign:
        _shared.echo(f"  port {funnel.port} serves {funnel.served}", err=True)
    ports = ", ".join(str(funnel.port) for funnel in foreign)
    _exit_with_steps(
        {
            "foreign": (
                f"Port(s) {ports} already serve something else. If you no longer need it, "
                f"remove it with `tailscale funnel --https=<port> off`, then re-run `hogli tasks:funnel up`."
            )
        }
    )


def _print_up_plan(dns: str, devbox: str | None, funnels: list[Funnel], forward_alive: bool) -> None:
    _shared.echo(click.style(f"Plan for the tasks Funnel on {dns}", bold=True))
    if devbox is not None:
        _print_action(
            "keep" if forward_alive else "start",
            f"coder port-forward {devbox} --tcp={DEVBOX_API_PORT}:{GATE_PORT} --tcp={DEVBOX_MCP_PORT}:{MCP_PORT}",
        )
    for funnel in funnels:
        action = {"free": "add", "stale": "replace", "ours": "keep", "same": "keep"}[funnel.ownership]
        note = " (not created by tasks:funnel, left alone)" if funnel.ownership == "same" else ""
        _print_action(action, f"Funnel on port {funnel.port} -> {funnel.target}{note}")
    if devbox is not None:
        _print_action("sync", f"gateway dev token and Funnel URLs into {devbox}'s env with `hogli tasks:setup`")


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
        if _port_open(port):
            raise click.ClickException(
                f"Local port {port} is already in use, so the devbox port forward cannot start. Free it and re-run."
            )
    args = coder.port_forward_args(devbox, [(DEVBOX_API_PORT, GATE_PORT), (DEVBOX_MCP_PORT, MCP_PORT)])
    FORWARD_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with FORWARD_LOG_PATH.open("a") as log:
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    deadline = time.monotonic() + FORWARD_READY_SECONDS
    while not (_port_open(DEVBOX_API_PORT) and _port_open(DEVBOX_MCP_PORT)):
        if process.poll() is not None or time.monotonic() > deadline:
            process.terminate()
            raise click.ClickException(f"coder port-forward did not come up. See {FORWARD_LOG_PATH}.")
        time.sleep(0.5)
    _shared.print_done(f"Started coder port-forward to {devbox} (pid {process.pid})")
    return process.pid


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


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _laptop_env_steps(dns: str) -> dict[str, str]:
    parsed = _shared.parsed_env(_shared.read_env(Path(REPO_ROOT)))
    wanted = {"SANDBOX_API_URL": f"https://{dns}", "SANDBOX_MCP_URL": f"https://{dns}:{MCP_PUBLIC_PORT}/mcp"}
    if all(_shared.effective(parsed, key) == value for key, value in wanted.items()):
        return {}
    return {"setup": SETUP_STEP}


def _sync_devbox(devbox: str, dns: str, non_interactive: bool) -> dict[str, str]:
    if not coder.coder_ssh_alias_configured(devbox):
        return {"ssh": SSH_STEP}
    token, remaining = _ensure_local_token(Path(REPO_ROOT), non_interactive)
    if token is None:
        return remaining
    setup = ["tasks:setup", "--yes", "--json", "--token-stdin", "--funnel-host", dns]
    _shared.echo(f"Running `hogli tasks:setup` on {devbox} with the gateway dev token on stdin.")
    try:
        completed = coder.run_in_workspace(
            devbox,
            coder.remote_hogli(setup),
            timeout=REMOTE_SETUP_TIMEOUT_SECONDS,
            input=f"{token}\n",
            env={**os.environ, "CODER_SSH_WAIT": "no"},
        )
    except subprocess.TimeoutExpired:
        return {"devbox": f"`hogli tasks:setup` on {devbox} timed out. Run it there by hand."}
    report = _remote_report(completed)
    if report is None:
        return {"devbox": _remote_failure_step(devbox, dns, completed.stderr.replace(token, "…"))}
    for write in report.get("writes", []):
        _shared.print_done(f"Updated {write['file']} on {devbox}")
    for item in report.get("remaining", []):
        remaining[f"devbox:{item['topic']}"] = f"On {devbox}: {item['step']}"
    if report.get("restart"):
        remaining["devbox:restart"] = f"On {devbox}: re-activate flox, then run `{report['restart']}`."
    return remaining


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


def _remote_report(completed: subprocess.CompletedProcess[str]) -> dict[str, Any] | None:
    if completed.returncode != 0:
        return None
    lines = completed.stdout.splitlines()
    starts = [index for index, line in enumerate(lines) if line.startswith("{")]
    if not starts:
        return None
    try:
        report = json.loads("\n".join(lines[starts[-1] :]))
    except ValueError:
        return None
    return report if isinstance(report, dict) else None


def _remote_failure_step(devbox: str, dns: str, stderr: str) -> str:
    if "No such option" in stderr or "No such command" in stderr:
        return (
            f"The checkout on {devbox} predates `tasks:setup --token-stdin`. Update it "
            "(`hogli devbox:sync`, or pull on the box), then re-run `hogli tasks:funnel up`."
        )
    detail = stderr.strip().splitlines()[-1] if stderr.strip() else "no output"
    return f"`hogli tasks:setup` on {devbox} stopped ({detail}). Run `hogli tasks:setup --funnel-host {dns}` there."


def _probes(targets: Mapping[int, str], dns: str | None) -> list[Probe]:
    bases = [("gate", targets[API_PUBLIC_PORT])]
    if dns is not None:
        bases.append(("public URL", f"https://{dns}"))
    checks = [check for label, base in bases for check in _checks_for(label, base)]
    if dns is not None:
        checks.append(
            ProbeCheck(
                name="public MCP asks for a token",
                method="POST",
                url=f"https://{dns}:{MCP_PUBLIC_PORT}/mcp",
                authorized=False,
                expected=401,
            )
        )
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        return list(pool.map(_probe, checks))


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
        alive = "running" if forward_alive else "not running, run `hogli tasks:funnel up` again"
        _shared.print_check(forward_alive, f"coder port-forward to {state.devbox}: {alive}")
    for probe in probes:
        status = probe.status if probe.status is not None else "no answer"
        expected = probe.check.expected if probe.check.expected is not None else "not 404"
        _shared.print_check(probe.ok, f"{probe.check.name}: {status} (expected {expected})")


def _exit_with_steps(remaining: Mapping[str, str]) -> NoReturn:
    _shared.print_remaining(remaining)
    raise SystemExit(1)
