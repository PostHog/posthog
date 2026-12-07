import sys
import json
import argparse
import threading
import subprocess
import importlib.util
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

SCRIPTS = Path(__file__).parents[3] / ".agents" / "skills" / "verifying-workflows" / "scripts"
KEY_ID = "VERIFYWORKFLOWSTESTKEY"
SECRET = "run-secret"
SEEDED = {
    "run_id": "20261207T000000Z",
    "team_id": 7,
    "user_id": 9,
    "user_email": "owner@example.com",
    "recipient_email": "verify-recipient-0123@example.com",
    "api_key": "phx_seeded_key",
    "workflow_id": "flow-1",
    "action_id": "action_email_sandbox_1",
    "sends": [],
}
FAKE_DJANGO = """
import sys, json
from http.server import BaseHTTPRequestHandler, HTTPServer

routes = json.loads(open(sys.argv[2]).read())


class Handler(BaseHTTPRequestHandler):
    def answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else None
        with open(sys.argv[3], "a") as log:
            log.write(json.dumps({"method": self.command, "path": self.path,
                                  "authorization": self.headers.get("Authorization"), "body": body}) + "\\n")
        status, payload = routes.get(f"{self.command} {self.path}", [404, {}])
        raw = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PATCH = answer

    def log_message(self, *args):
        pass


server = HTTPServer(("127.0.0.1", 0), Handler)
print(server.server_address[1], flush=True)
server.serve_forever()
"""


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = _load("control_workflows")
    state_home = tmp_path / "state"
    run = state_home / "runs" / SEEDED["run_id"]
    (run / "evidence").mkdir(parents=True)
    (run / "evidence" / "kept.json").write_text("{}")
    monkeypatch.setattr(module, "STATE_HOME", state_home)
    monkeypatch.setattr(module, "CURRENT", state_home / "current")
    (state_home / "current").symlink_to(run)
    return module


@pytest.fixture
def start_django(tmp_path: Path, control: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    processes: list[subprocess.Popen] = []
    script = tmp_path / "fake_django.py"
    script.write_text(FAKE_DJANGO)

    def start(routes: dict[str, Any], owned: bool = True) -> Path:
        config = str(control.run_dir() / "phrocs.yaml")
        if not owned:
            processes.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", config]))
        (tmp_path / "routes.json").write_text(json.dumps(routes))
        log = tmp_path / "requests.jsonl"
        command = [sys.executable, str(script), config if owned else "foreign", str(tmp_path / "routes.json"), str(log)]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
        processes.append(process)
        assert process.stdout is not None
        monkeypatch.setattr(control, "DJANGO_PORT", int(process.stdout.readline()))
        return log

    yield start
    for process in processes:
        process.kill()
        process.wait()


def _seed_state(control: ModuleType, **changes: Any) -> None:
    control.save_state({**SEEDED, **changes})


def _requests(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


STATUS_OK = {"adoption_enabled": True, "from_address": "test-sender@example.com", "integration_id": 1}


@pytest.mark.parametrize(
    "_name,owned,health,key_sent",
    [
        ("own healthy django", True, "ok", True),
        ("own django failing its health check", True, "starting", False),
        ("a listener outside the run's stack", False, "ok", False),
    ],
)
def test_doctor_sends_the_key_only_to_this_runs_healthy_django(
    _name: str, owned: bool, health: str, key_sent: bool, control: ModuleType, start_django: Any
) -> None:
    _seed_state(control)
    log = start_django(
        {"GET /_health": [200, health], "GET /api/projects/7/workflow_email_sandbox/status/": [200, STATUS_OK]},
        owned=owned,
    )

    control.cmd_doctor(argparse.Namespace())

    keys = [request["authorization"] for request in _requests(log) if request["authorization"]]
    assert keys == (["Bearer phx_seeded_key"] if key_sent else [])


def test_send_mails_the_throwaway_recipient_not_the_seeded_owner(control: ModuleType, start_django: Any) -> None:
    _seed_state(control)
    step = control.sandbox_action(SEEDED["action_id"], "seed")
    log = start_django(
        {
            "GET /api/projects/7/hog_flows/flow-1/": [200, {"name": "flow", "actions": [step], "edges": []}],
            "POST /api/projects/7/hog_flows/flow-1/invocations/": [200, {"execResult": {"status": "success"}}],
        }
    )

    assert control.cmd_send(argparse.Namespace(subject="recipient canary")) == 0

    invocation = json.loads(_requests(log)[-1]["body"])
    assert invocation["globals"]["person"]["properties"]["email"] == SEEDED["recipient_email"]
    assert SEEDED["user_email"] not in json.dumps(invocation)


def test_a_seed_that_fails_after_the_call_leaves_a_key_cleanup_can_find(control: ModuleType, start_django: Any) -> None:
    control.save_state({"run_id": SEEDED["run_id"], "sends": []})
    log = start_django({"POST /api/setup_test/organization_with_team/": [500, {}]})

    with pytest.raises(control.ControlError, match="setup_test failed"):
        control.cmd_seed(argparse.Namespace())

    sent = json.loads(_requests(log)[-1]["body"])
    assert control.load_state()["seed_organization"] == sent["organization_name"]
    with pytest.raises(control.ControlError, match="unrevoked API key"):
        control.cmd_launch(argparse.Namespace(timeout=1))


def test_cleanup_revokes_the_key_when_the_archive_fails(
    control: ModuleType, start_django: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_state(control)
    start_django({"PATCH /api/projects/7/hog_flows/flow-1/": [500, {}], "GET /api/users/@me/": [401, {}]})
    shells: list[str] = []
    monkeypatch.setattr(control, "django_shell", lambda code: shells.append(code) or "1 1 0")

    assert control.cmd_cleanup(argparse.Namespace()) == 1

    assert any("PersonalAPIKey" in code and ".delete()" in code for code in shells)
    assert control.load_state()["api_keys_revoked"] is True


@pytest.mark.parametrize(
    "_name,stderr,code",
    [
        ("a refused removal fails cleanup", "Error response from daemon: permission denied", 1),
        ("a container already gone passes", "Error response from daemon: No such container: x", 0),
    ],
)
def test_cleanup_reports_a_maildev_container_it_could_not_remove(
    _name: str, stderr: str, code: int, control: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control.save_state({"run_id": SEEDED["run_id"], "sends": []})
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(f"#!/bin/sh\necho '{stderr}' >&2\nexit 1\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    assert control.cmd_cleanup(argparse.Namespace()) == code


def test_launch_drops_kafka_settings_inherited_from_the_shell() -> None:
    shared = {"KAFKA_HOSTS": "shared-kafka.example.com:9092", "KAFKA_CONSUMER_SASL_PASSWORD": "shared-secret"}

    pinned = _load("control_workflows").pinned_env(shared)

    assert {name: pinned.get(name) for name in shared}.items().isdisjoint(shared.items())


@pytest.fixture
def standin(tmp_path: Path) -> Iterator[tuple[Any, str]]:
    module = _load("ses_standin")
    instance = module.StandIn(tmp_path, "local-test-sender", "token", KEY_ID, SECRET)
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.make_handler(instance))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield instance, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _signed(url: str, body: bytes, secret: str = SECRET) -> dict[str, str]:
    request = AWSRequest(method="POST", url=url, data=body, headers={"Content-Type": "application/json"})
    SigV4Auth(Credentials(KEY_ID, secret), "ses", "us-east-1").add_auth(request)
    return dict(request.headers.items())


TENANT = json.dumps({"TenantName": "local-test-sender"}).encode()


@pytest.mark.parametrize(
    "_name,headers,body,status",
    [
        ("signed with the run's secret", lambda url: _signed(url, TENANT), TENANT, 200),
        ("signed with another secret", lambda url: _signed(url, TENANT, "other"), TENANT, 403),
        ("a body changed after signing", lambda url: _signed(url, TENANT), TENANT + b" ", 403),
        (
            "the key id with no signature",
            lambda url: {"Authorization": f"not-sigv4 Credential={KEY_ID}/garbage"},
            TENANT,
            403,
        ),
    ],
)
def test_standin_answers_only_requests_signed_with_the_runs_secret(
    _name: str, headers: Any, body: bytes, status: int, standin: tuple[Any, str]
) -> None:
    url = f"{standin[1]}/v2/email/tenants/get"

    assert requests.post(url, data=body, headers=headers(url), timeout=10).status_code == status


def test_standin_holds_its_send_cap_under_concurrent_requests(standin: tuple[Any, str]) -> None:
    instance, base = standin
    instance.accepted = 999
    url = f"{base}/v2/email/outbound-emails"
    body = json.dumps(
        {
            "FromEmailAddress": "test-sender@example.com",
            "Destination": {"ToAddresses": ["verify-recipient@example.com"]},
            "Content": {"Simple": {"Subject": {"Data": "cap"}, "Body": {"Text": {"Data": "cap"}}}},
        }
    ).encode()
    settled = threading.Condition()
    released = threading.Event()
    progress = {"relaying": 0, "answered": 0}
    statuses: list[int] = []

    def relay(*_args: Any) -> None:
        with settled:
            progress["relaying"] += 1
            settled.notify_all()
        released.wait(10)

    instance._relay = relay

    def post() -> None:
        status = requests.post(url, data=body, headers=_signed(url, body), timeout=30).status_code
        with settled:
            statuses.append(status)
            progress["answered"] += 1
            settled.notify_all()

    threads = [threading.Thread(target=post) for _ in range(16)]
    for thread in threads:
        thread.start()
    with settled:
        assert settled.wait_for(lambda: progress["relaying"] + progress["answered"] == 16, timeout=10)
    released.set()
    for thread in threads:
        thread.join(10)

    assert sorted(statuses) == [200] + [429] * 15
