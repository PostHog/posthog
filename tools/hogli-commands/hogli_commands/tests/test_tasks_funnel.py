from __future__ import annotations

import copy
import json
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import yaml
import requests
from click.testing import CliRunner, Result
from hogli.manifest import REPO_ROOT
from hogli_commands.tasks import _shared, funnel

_DNS = "laptop.tail1234.ts.net"
_BOX = "devbox-alice-work-eu"
_TOKEN = "phe_laptoptokensecretvalue9"
_MINTED = "phe_mintedtokensecretvalue8"
_MODAL = {"MODAL_TOKEN_ID": "ak-laptopmodalid1", "MODAL_TOKEN_SECRET": "as-laptopmodalsecret2"}
_DEVBOX_ENV = f"SANDBOX_AI_GATEWAY_DEV_TOKEN={_TOKEN}\n" + "".join(f"{key}={value}\n" for key, value in _MODAL.items())
_FORWARD_PID = 4242
_GATE = "http://127.0.0.1:8011"
_REMOTE_OK = json.dumps({"writes": [], "remaining": [], "restart": None})
_MCP = "http://127.0.0.1:8012"
_LAPTOP_ENV = f"SANDBOX_API_URL=https://{_DNS}\nSANDBOX_MCP_URL=https://{_DNS}:10000/mcp\n"


def _listener(port: int, proxy: str) -> dict[str, Any]:
    host = f"{_DNS}:{port}"
    return {
        "TCP": {str(port): {"HTTPS": True}},
        "Web": {host: {"Handlers": {"/": {"Proxy": proxy}}}},
        "AllowFunnel": {host: True},
    }


def _merge(*configs: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for config in configs:
        for key, value in config.items():
            merged.setdefault(key, {}).update(value)
    return merged


@dataclass
class System:
    root: Path
    serve: dict[str, Any] = field(default_factory=dict)
    argv: list[list[str]] = field(default_factory=list)
    stdin: list[str] = field(default_factory=list)
    spawned: list[list[str]] = field(default_factory=list)
    killed: list[int] = field(default_factory=list)
    responses: dict[tuple[str, bool], int] = field(default_factory=lambda: {("/api/users/@me/", True): 401})
    remote: subprocess.CompletedProcess[str] = field(
        default_factory=lambda: subprocess.CompletedProcess([], 0, _REMOTE_OK, "")
    )
    funnel_status_fails: bool = False
    proxy_closed: bool = False
    minted: int = 0
    lent: list[str] = field(default_factory=list)
    shares: list[str] = field(default_factory=list)

    def run(self, *args: str, input: str | None = None) -> Result:
        return CliRunner(mix_stderr=False).invoke(funnel.tasks_funnel, list(args), input=input)

    def state(self) -> dict[str, Any] | None:
        path = funnel.STATE_PATH
        return json.loads(path.read_text()) if path.exists() else None

    def kill(self, pid: int, _signal: int) -> None:
        if pid in self.killed:
            raise ProcessLookupError(pid)
        self.killed.append(pid)

    def mutating(self) -> list[list[str]]:
        return [argv for argv in self.argv if "--bg" in argv or argv[-1] == "off" or argv[0] == "ssh"]

    def fake_run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.argv.append(list(argv))
        if kwargs.get("input") is not None:
            self.stdin.append(kwargs["input"])
        if argv[0] == "/bin/tailscale":
            return self._tailscale(argv[1:])
        if argv[0] == "ps":
            alive = int(argv[2]) == _FORWARD_PID and _FORWARD_PID not in self.killed
            command = f"/bin/coder port-forward {_BOX} --tcp=28011:8011" if alive else ""
            return subprocess.CompletedProcess(argv, 0 if alive else 1, command, "")
        if argv[:2] == ["op", "inject"]:
            lines = kwargs["input"].splitlines()
            resolved = [f"{line.split('=', 1)[0]}=resolved-{line.split('=', 1)[0]}" for line in lines]
            return subprocess.CompletedProcess(argv, 0, "".join(f"{line}\n" for line in resolved), "")
        assert argv[0] == "ssh", f"unexpected subprocess: {argv}"
        if "tasks:setup" not in argv[-1]:
            if " store " in argv[-1]:
                self.lent.append(kwargs["input"])
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, self.remote.returncode, self.remote.stdout, self.remote.stderr)

    def _tailscale(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if args == ["funnel", "status", "--json"]:
            if self.funnel_status_fails:
                return subprocess.CompletedProcess(args, 1, "", "backend error")
            return subprocess.CompletedProcess(args, 0, json.dumps(self.serve), "")
        port = int(next(arg for arg in args if arg.startswith("--https=")).split("=")[1])
        host = f"{_DNS}:{port}"
        if args[-1] == "off":
            self.serve.get("TCP", {}).pop(str(port), None)
            self.serve.get("Web", {}).pop(host, None)
            self.serve.get("AllowFunnel", {}).pop(host, None)
            self.serve = {key: value for key, value in self.serve.items() if value}
        else:
            self.serve = _merge(self.serve, _listener(port, args[-1]))
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> System:
    fake = System(root=tmp_path)

    def popen(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        fake.spawned.append(list(argv))
        return SimpleNamespace(pid=_FORWARD_PID, poll=lambda: None, wait=lambda timeout: 0)

    def token_status(_host: str, _token: str, *, timeout_seconds: float) -> dict[str, Any]:
        return {"status": "live", "expires_at": (datetime.now(UTC) + timedelta(days=5)).isoformat()}

    def mint_token(_host: str, **_kwargs: Any) -> dict[str, Any]:
        fake.minted += 1
        return {"token": _MINTED}

    def request(_method: str, url: str, *, headers: dict[str, str], **_kwargs: Any) -> SimpleNamespace:
        if fake.proxy_closed and url.startswith(funnel.LOCAL_PROBE_PREFIX):
            raise requests.ConnectionError(url)
        path = "/" + url.split("://", 1)[1].split("/", 1)[1]
        return SimpleNamespace(status_code=fake.responses.get((path, "Authorization" in headers), 404))

    monkeypatch.delenv("CODER_WORKSPACE_NAME", raising=False)
    monkeypatch.delenv(_shared.TOKEN_KEY, raising=False)
    monkeypatch.setattr(funnel, "STATE_PATH", tmp_path / "state" / "tasks-funnel.json")
    monkeypatch.setattr(funnel, "FORWARD_LOG_PATH", tmp_path / "state" / "forward.log")
    monkeypatch.setattr(funnel, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(funnel.subprocess, "run", fake.fake_run)
    monkeypatch.setattr(funnel.subprocess, "Popen", popen)
    monkeypatch.setattr(funnel.os, "kill", fake.kill)
    monkeypatch.setattr(_shared, "port_open", lambda _port: bool(fake.spawned))
    monkeypatch.setattr(funnel, "_wait_until_public", lambda _dns, _ports: True)
    monkeypatch.setattr(funnel, "_skip_startup_wait", lambda: None)
    monkeypatch.setattr("requests.request", request)
    monkeypatch.setattr(funnel.coder, "tailscale_self_dns", lambda: _DNS)
    monkeypatch.setattr(funnel.coder, "tailscale_cli", lambda: ("/bin/tailscale", None))
    monkeypatch.setattr(funnel.coder, "ensure_runtime_ready", lambda: None)
    monkeypatch.setattr(funnel.coder, "coder_ssh_alias_configured", lambda _name: True)
    monkeypatch.setattr(funnel.secrets_lend, "REFERENCES_FILE", tmp_path / "no-references.env")
    monkeypatch.setattr(funnel.secrets_lend, "get_workspace_shares", lambda _name: fake.shares)
    monkeypatch.setattr(funnel.coder, "_coder_bin", lambda: "/bin/coder")
    monkeypatch.setattr(_shared, "resolve_devbox", lambda target: target)
    monkeypatch.setattr(_shared.gateway, "token_status", token_status)
    monkeypatch.setattr(_shared.gateway, "mint_token", mint_token)
    return fake


@pytest.mark.parametrize("args", [(), ("--devbox", _BOX)])
def test_dry_run_changes_nothing(system: System, args: tuple[str, ...]) -> None:
    (system.root / ".env").write_text(_DEVBOX_ENV)

    result = system.run("up", *args, "--dry-run")

    assert result.exit_code == 0, result.output
    assert "[DRY-RUN] Nothing changed." in result.stdout
    assert system.serve == {}
    assert system.mutating() == []
    assert system.spawned == []
    assert system.state() is None


@pytest.mark.parametrize(
    "serve",
    [
        _listener(443, "http://127.0.0.1:3000"),
        _listener(10000, "http://127.0.0.1:18787"),
        {**_listener(443, _GATE), "Web": {f"{_DNS}:443": {"Handlers": {"/": {"Proxy": _GATE}, "/x": {"Text": "x"}}}}},
        {"TCP": {"443": {"TCPForward": "127.0.0.1:22"}}},
        {"Foreground": {"session": _listener(10000, _MCP)}},
    ],
)
@pytest.mark.parametrize("args", [(), ("--dry-run",), ("--devbox", _BOX)])
def test_up_refuses_to_clobber_foreign_funnels(system: System, serve: dict[str, Any], args: tuple[str, ...]) -> None:
    system.serve = copy.deepcopy(serve)

    result = system.run("up", *args)

    assert result.exit_code == 1
    assert "Not ours, left alone" in result.stderr
    assert system.serve == serve
    assert system.mutating() == []
    assert system.spawned == []


def test_up_on_a_laptop_serves_the_gate_and_mcp_and_a_rerun_changes_nothing(system: System) -> None:
    (system.root / ".env").write_text(_LAPTOP_ENV)

    first = system.run("up")
    after_first = len(system.mutating())
    second = system.run("up")

    assert (first.exit_code, second.exit_code) == (0, 0), first.output + second.output
    assert system.serve == _merge(_listener(443, _GATE), _listener(10000, _MCP))
    assert after_first == 2
    assert len(system.mutating()) == after_first


@pytest.mark.parametrize(
    "env",
    [
        f"SANDBOX_MCP_URL=https://{_DNS}:10000/mcp\n",
        f"SANDBOX_API_URL=https://{_DNS}\nSANDBOX_MCP_URL=https://old.ngrok.app/mcp\n",
    ],
)
def test_up_on_a_laptop_asks_for_setup_until_both_urls_point_at_the_funnel(system: System, env: str) -> None:
    (system.root / ".env").write_text(env)

    result = system.run("up")

    assert result.exit_code == 1
    assert funnel.SETUP_STEP in " ".join(result.stdout.split())


def test_identical_listener_made_by_hand_is_kept_but_not_claimed(system: System) -> None:
    (system.root / ".env").write_text(_LAPTOP_ENV)
    system.serve = _listener(443, _GATE)

    up = system.run("up")
    down = system.run("down")

    assert (up.exit_code, down.exit_code) == (0, 0), up.output + down.output
    assert system.serve == _listener(443, _GATE)


def test_down_removes_only_the_funnels_it_created(system: System) -> None:
    system.run("up")
    system.serve = _merge(system.serve, _listener(10000, "http://127.0.0.1:9999"))

    result = system.run("down")

    assert result.exit_code == 0, result.output
    assert system.serve == _listener(10000, "http://127.0.0.1:9999")
    assert [argv[1:] for argv in system.mutating() if argv[-1] == "off"] == [["funnel", "--https=443", "off"]]
    assert system.state() is None


def test_down_with_nothing_recorded_needs_no_tailscale(system: System, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(funnel.coder, "tailscale_cli", lambda: None)

    result = system.run("down")

    assert result.exit_code == 0, result.output
    assert system.argv == []


def test_down_dry_run_changes_nothing(system: System) -> None:
    (system.root / ".env").write_text(_DEVBOX_ENV)
    system.run("up", "--devbox", _BOX)
    serve, state = copy.deepcopy(system.serve), system.state()

    result = system.run("down", "--dry-run")

    assert result.exit_code == 0, result.output
    assert (system.serve, system.state(), system.killed) == (serve, state, [])


def test_devbox_up_forwards_the_gate_and_down_stops_only_that_forward(system: System) -> None:
    (system.root / ".env").write_text(_DEVBOX_ENV)

    up = system.run("up", "--devbox", _BOX)
    down = system.run("down")

    assert up.exit_code == 0, up.output
    assert down.exit_code == 0, down.output
    assert system.spawned == [["/bin/coder", "port-forward", _BOX, "--tcp=28011:8011", "--tcp=28012:8012"]]
    assert system.killed == [_FORWARD_PID]
    assert system.serve == {}


@pytest.mark.parametrize(
    "remote,exit_code",
    [
        (subprocess.CompletedProcess([], 0, _REMOTE_OK, ""), 0),
        (subprocess.CompletedProcess([], 0, f"Welcome to the box\n{json.dumps({'writes': []}, indent=2)}\n", ""), 0),
        (subprocess.CompletedProcess([], 1, "", f"Traceback: bad token {_TOKEN}\n"), 1),
    ],
)
def test_devbox_lends_the_tokens_in_memory_and_never_in_argv_or_output(
    system: System, remote: subprocess.CompletedProcess[str], exit_code: int
) -> None:
    (system.root / ".env").write_text(_DEVBOX_ENV)
    system.remote = remote

    result = system.run("up", "--devbox", _BOX)

    assert result.exit_code == exit_code, result.output
    assert system.lent == [
        f"MODAL_TOKEN_ID={_MODAL['MODAL_TOKEN_ID']}\nMODAL_TOKEN_SECRET={_MODAL['MODAL_TOKEN_SECRET']}\nSANDBOX_AI_GATEWAY_DEV_TOKEN={_TOKEN}\n"
    ]
    setup = next(argv for argv in system.argv if argv[0] == "ssh" and "tasks:setup" in argv[-1])
    assert "devbox-secrets run -- ./bin/hogli tasks:setup --yes --json --funnel-host" in setup[-1]
    secrets = [_TOKEN, *_MODAL.values()]
    assert not [
        argv for argv in [*system.argv, *system.spawned] if any(secret in arg for arg in argv for secret in secrets)
    ]
    assert not [secret for secret in secrets if secret in result.stdout + result.stderr]


def test_devbox_resolves_1password_refs_on_the_laptop(system: System) -> None:
    refs = {key: f"op://General/item/{key}" for key in _MODAL}
    (system.root / ".env.local").write_text(
        f"SANDBOX_AI_GATEWAY_DEV_TOKEN={_TOKEN}\n" + "".join(f"{key}={value}\n" for key, value in refs.items())
    )

    result = system.run("up", "--devbox", _BOX)

    assert result.exit_code == 0, result.output
    assert system.lent == [
        f"MODAL_TOKEN_ID=resolved-MODAL_TOKEN_ID\nMODAL_TOKEN_SECRET=resolved-MODAL_TOKEN_SECRET\nSANDBOX_AI_GATEWAY_DEV_TOKEN={_TOKEN}\n"
    ]


def test_devbox_refuses_to_lend_to_a_shared_box(system: System) -> None:
    (system.root / ".env").write_text(_DEVBOX_ENV)
    system.shares = ["bob"]

    result = system.run("up", "--devbox", _BOX)

    assert result.exit_code == 1
    assert system.lent == []
    assert system.serve == {}
    assert system.spawned == []
    assert not [argv for argv in system.argv if argv[0] == "ssh" and "tasks:setup" in argv[-1]]


def test_devbox_mints_a_token_once_and_keeps_it_on_the_laptop(system: System) -> None:
    (system.root / ".env").write_text("".join(f"{key}={value}\n" for key, value in _MODAL.items()))

    first = system.run("up", "--devbox", _BOX)
    second = system.run("up", "--devbox", _BOX)

    assert (first.exit_code, second.exit_code) == (0, 0), first.output + second.output
    assert system.minted == 1
    assert [f"SANDBOX_AI_GATEWAY_DEV_TOKEN={_MINTED}" in lent for lent in system.lent] == [True, True]
    assert f"SANDBOX_AI_GATEWAY_DEV_TOKEN={_MINTED}" in (system.root / ".env.local").read_text()


def test_devbox_setup_steps_and_restart_come_back_as_remaining_steps(system: System) -> None:
    (system.root / ".env").write_text(_DEVBOX_ENV)
    report = {
        "writes": [{"file": ".env.local", "backup": None}],
        "remaining": [{"topic": "modal", "step": "Fill in the Modal token."}],
        "restart": "hogli stop && hogli up -d",
    }
    system.remote = subprocess.CompletedProcess([], 0, json.dumps(report), "")

    result = system.run("up", "--devbox", _BOX)

    output = " ".join(result.stdout.split())
    assert result.exit_code == 1
    assert f"On {_BOX}: Fill in the Modal token." in output
    assert f"Next, on {_BOX}: re-activate flox, then hogli stop && devbox-secrets run -- hogli up -d" in output


@pytest.mark.parametrize("stderr", ["Error: No such option: --json\n", "Error: No such command 'tasks:setup'.\n"])
def test_devbox_with_an_outdated_checkout_asks_to_update_it(system: System, stderr: str) -> None:
    (system.root / ".env").write_text(_DEVBOX_ENV)
    system.remote = subprocess.CompletedProcess([], 2, "", stderr)

    result = system.run("up", "--devbox", _BOX)

    assert result.exit_code == 1
    assert "checkout is too old" in " ".join(result.stdout.split())


def test_up_checks_the_relays_again_on_a_rerun(system: System, monkeypatch: pytest.MonkeyPatch) -> None:
    (system.root / ".env").write_text(_LAPTOP_ENV)
    monkeypatch.setattr(funnel, "_wait_until_public", lambda _dns, _ports: False)

    results = [system.run("up"), system.run("up")]

    assert [funnel.PUBLIC_STEP in " ".join(result.stdout.split()) for result in results] == [True, True]


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_interrupted_forward_startup_stops_the_forward(
    system: System, monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
) -> None:
    (system.root / ".env").write_text(_DEVBOX_ENV)

    def port_open(_port: int) -> bool:
        if system.spawned:
            raise interrupt()
        return False

    monkeypatch.setattr(_shared, "port_open", port_open)

    system.run("up", "--devbox", _BOX)

    assert system.killed == [_FORWARD_PID]
    assert system.state() is None


@pytest.mark.parametrize(
    "responses",
    [
        {("/login", False): 502, ("/api/users/@me/", True): 401},
        {("/login", False): 200, ("/api/users/@me/", True): 200},
        {("/api/users/@me/", True): 401, ("/mcp", False): 401},
    ],
)
def test_up_publishes_nothing_while_the_ports_do_not_filter(
    system: System, responses: dict[tuple[str, bool], int]
) -> None:
    (system.root / ".env").write_text(_LAPTOP_ENV)
    system.responses = responses

    result = system.run("up")

    assert (result.exit_code, funnel.UNSAFE_STEP in " ".join(result.stdout.split()), system.serve) == (1, True, {})


@pytest.mark.parametrize("proxy_closed,responses", [(True, {}), (False, {("/api/users/@me/", True): 502})])
def test_up_publishes_while_the_stack_is_down(
    system: System, proxy_closed: bool, responses: dict[tuple[str, bool], int]
) -> None:
    (system.root / ".env").write_text(_LAPTOP_ENV)
    system.proxy_closed = proxy_closed
    system.responses = responses

    result = system.run("up")

    assert (funnel.STACK_STEP in " ".join(result.stdout.split()), system.serve == _SERVED) == (True, True)


@pytest.mark.parametrize("content", ["{not json", '{"funnels": {"80": "http://127.0.0.1:1"}}', "[]"])
@pytest.mark.parametrize("command", ["up", "down", "status"])
def test_an_unreadable_state_file_fails_with_a_next_step(system: System, content: str, command: str) -> None:
    funnel.STATE_PATH.parent.mkdir(parents=True)
    funnel.STATE_PATH.write_text(content)

    result = system.run(command)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert str(funnel.STATE_PATH) in result.stderr
    assert system.mutating() == []


def test_status_json_stays_json_when_the_funnel_config_cannot_be_read(system: System) -> None:
    system.funnel_status_fails = True

    result = system.run("status", "--json")

    assert result.exit_code == 1
    assert json.loads(result.stdout)["funnels_error"] is not None


def test_devbox_without_a_live_token_lists_the_mint_step_when_non_interactive(system: System) -> None:
    result = system.run("up", "--devbox", _BOX, "--non-interactive")

    assert result.exit_code == 1
    assert "hogli tasks:setup --refresh-token" in " ".join(result.stdout.split())
    assert not [argv for argv in system.argv if argv[0] == "ssh"]


_SERVED = _merge(_listener(443, _GATE), _listener(10000, _MCP))
_PRIVATE = {**_SERVED, "AllowFunnel": {f"{_DNS}:443": False, f"{_DNS}:10000": True}}


@pytest.mark.parametrize(
    "responses,serve,healthy",
    [
        ({("/api/users/@me/", True): 401}, _SERVED, True),
        ({("/api/users/@me/", True): 401, ("/login", False): 200}, _SERVED, False),
        ({("/api/users/@me/", True): 401, ("/api/users/@me/", False): 401}, _SERVED, False),
        ({("/api/users/@me/", True): 502}, _SERVED, False),
        ({}, _SERVED, False),
        ({("/api/users/@me/", True): 401, ("/mcp", False): 401}, _SERVED, False),
        ({("/api/users/@me/", True): 401, ("/metrics", True): 200}, _SERVED, False),
        ({("/api/users/@me/", True): 401}, _PRIVATE, False),
        ({("/api/users/@me/", True): 401}, {}, False),
    ],
)
def test_status_checks_the_gate_locally_and_through_the_public_url(
    system: System, responses: dict[tuple[str, bool], int], serve: dict[str, Any], healthy: bool
) -> None:
    system.responses = responses
    system.serve = copy.deepcopy(serve)

    result = system.run("status", "--json")

    assert json.loads(result.stdout)["healthy"] is healthy
    assert result.exit_code == (0 if healthy else 1)


@pytest.mark.parametrize(
    "proxy_closed,serve,rows",
    [
        (False, _SERVED, ["✓ stack 5 checks pass", "✓ funnel :443 -> 8011, :10000 -> 8012", "✓ public 5 checks pass"]),
        (True, _SERVED, ["✗ stack not running", funnel.STACK_STEP]),
        (False, {}, ["✗ funnel off", "- public skipped, funnel off", "Funnel off: hogli tasks:funnel up"]),
    ],
)
def test_status_prints_one_row_per_layer_with_its_fix(
    system: System, proxy_closed: bool, serve: dict[str, Any], rows: list[str]
) -> None:
    system.proxy_closed = proxy_closed
    system.serve = copy.deepcopy(serve)

    output = " ".join(system.run("status").stdout.split())

    assert [row for row in rows if row not in output] == []


def test_status_without_tailscale_prints_only_the_tailscale_row(
    system: System, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(funnel.coder, "tailscale_self_dns", lambda: None)

    output = " ".join(system.run("status").stdout.split())

    assert ("✗ tailscale not connected" in output, _shared.TAILSCALE_STEP in output, "proxy" in output) == (
        True,
        True,
        False,
    )


def test_refuses_to_run_on_a_devbox(system: System, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODER_WORKSPACE_NAME", "box")

    result = system.run("up")

    assert result.exit_code == 1
    assert system.argv == []


def _caddyfile() -> str:
    compose = yaml.safe_load((Path(REPO_ROOT) / "docker-compose.dev.yml").read_text())
    proxy = compose["services"]["proxy"]
    assert "127.0.0.1:8011:8011" in proxy["ports"]
    return proxy["environment"]["CADDYFILE"]


def test_gates_only_proxy_requests_that_carry_a_sandbox_token() -> None:
    gates = _caddyfile().split("http://:8011 {", 1)[1]
    lines = [line.strip() for line in gates.splitlines() if line.strip()]
    proxy = [
        "header_up -Cookie",
        "header_up -X-Internal*",
        "header_up -X_internal*",
        "flush_interval -1",
        "}",
        "}",
    ]

    assert lines == [
        "@tasks-gate {",
        "path /api/* /oauth/introspect/",
        "not path /api/login* /api/signup* /api/social_signup* /api/reset* /api/webauthn/* /api/cli-auth/* "
        "/api/setup_test/* /api/users/verify_email* /api/users/request_email_verification* /api/security/*",
        "not path_regexp ^/api/(.+/)?internal(/|$)",
        'header Authorization "Bearer pha_*"',
        "}",
        "@tasks-events {",
        "path /api/projects/*/tasks/*/runs/*/event_stream/",
        'header Authorization "Bearer *"',
        "}",
        "handle @tasks-gate {",
        "reverse_proxy web:8000 {",
        *proxy,
        "handle @tasks-events {",
        "reverse_proxy web:8000 {",
        *proxy,
        "handle {",
        "respond 404",
        "}",
        "}",
        "http://:8012 {",
        "@tasks-mcp {",
        "path /mcp /mcp/*",
        'header Authorization "Bearer pha_*"',
        "}",
        "handle @tasks-mcp {",
        "reverse_proxy mcp:8787 {",
        "header_up -Cookie",
        "flush_interval -1",
        "}",
        "}",
        "handle {",
        "respond 404",
        "}",
        "}",
    ]


@pytest.mark.skipif(shutil.which("caddy") is None, reason="needs the caddy binary")
def test_caddyfile_validates(tmp_path: Path) -> None:
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        _caddyfile()
        .replace("${CADDY_TRUSTED_PROXIES:-127.0.0.1/32 ::1/128}", "127.0.0.1/32 ::1/128")
        .replace("${CADDY_HOST:-http://localhost:8000}", "http://localhost:8000")
    )

    completed = subprocess.run(
        ["caddy", "validate", "--config", str(caddyfile), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("answers,ready", [([True], True), ([False], False)])
def test_wait_until_public_needs_clean_rounds_from_every_relay(
    monkeypatch: pytest.MonkeyPatch, answers: list[bool], ready: bool
) -> None:
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr(funnel, "_public_ips", lambda _host: ["203.0.113.1", "203.0.113.2"])
    monkeypatch.setattr(funnel, "_relay_answers", lambda _ip, _host, _port: answers[0])
    monkeypatch.setattr(funnel.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(funnel.time, "sleep", lambda _seconds: None)

    assert funnel._wait_until_public(_DNS, [443, 10000]) is ready
