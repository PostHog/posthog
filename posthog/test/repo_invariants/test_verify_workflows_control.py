import re
import sys
import json
import socket
import argparse
import threading
import subprocess
import importlib.util
from collections.abc import Iterator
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
SEEDED: dict[str, Any] = {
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
                                  "authorization": self.headers.get("Authorization"), "body": body,
                                  "cookie": self.headers.get("Cookie"), "csrf": self.headers.get("X-CSRFToken")}) + "\\n")
        status, payload, *extra = routes.get(f"{self.command} {self.path}", [404, {}])
        raw = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
        self.send_response(status)
        for name, value in (extra[0] if extra else {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PATCH = do_DELETE = answer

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


def test_cleanup_revokes_the_key_and_the_login_when_the_archive_fails(
    control: ModuleType, start_django: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_state(control)
    start_django({"PATCH /api/projects/7/hog_flows/flow-1/": [500, {}], "GET /api/users/@me/": [401, {}]})
    shells: list[str] = []

    def django_shell(code: str) -> str:
        shells.append(code)
        return "1 1 0 1"

    monkeypatch.setattr(control, "django_shell", django_shell)

    assert control.cmd_cleanup(argparse.Namespace()) == 1

    revoked = next(code for code in shells if "PersonalAPIKey" in code)
    assert ".delete()" in revoked and "is_active=False" in revoked and "make_password(None)" in revoked
    assert control.load_state()["api_keys_revoked"] is True


def test_seed_revokes_the_fixture_key_and_keeps_the_owner_email_out_of_the_run(
    control: ModuleType, start_django: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    control.save_state({"run_id": SEEDED["run_id"], "sends": []})
    fixture_key = "phx_test_api_key_for_playwright_tests_0123"
    workspace = {
        "team_id": 7,
        "organization_id": "org-1",
        "user_id": 9,
        "user_email": "test-0123@posthog.com",
        "personal_api_key": fixture_key,
    }
    log = start_django(
        {
            "POST /api/setup_test/organization_with_team/": [200, {"result": workspace}],
            "POST /api/login": [200, {}, {"Set-Cookie": "posthog_csrftoken=csrf-1; Path=/"}],
            "POST /api/personal_api_keys/": [201, {"id": "run-key", "value": "phx_random_run_key"}],
            "GET /api/personal_api_keys/": [200, [{"id": "fixture-key"}, {"id": "run-key"}]],
            "DELETE /api/personal_api_keys/fixture-key/": [204, ""],
            "GET /api/users/@me/": [401, {}],
            "POST /api/projects/7/workflow_email_sandbox/provision/": [200, {}],
            "POST /api/projects/7/hog_flows/": [
                201,
                {"id": "flow-1", "created_by": {"email": workspace["user_email"]}},
            ],
        }
    )

    def django_shell(code: str) -> str:
        recipient = re.search(r"verify-recipient-[0-9a-f]+@example\.com", code)
        return recipient.group() if recipient else "random-password"

    monkeypatch.setattr(control, "django_shell", django_shell)

    assert control.cmd_seed(argparse.Namespace()) == 0

    state = control.load_state()
    assert (state["api_key"], state["password"]) == ("phx_random_run_key", "random-password")
    requests_made = _requests(log)
    login = next(r for r in requests_made if r["path"] == "/api/login")
    assert json.loads(login["body"]) == {"email": workspace["user_email"], "password": "random-password"}
    created = next(r for r in requests_made if r["method"] == "POST" and r["path"] == "/api/personal_api_keys/")
    assert (created["csrf"], json.loads(created["body"])["expires_at"] is not None) == ("csrf-1", True)
    deletes = [(r["path"], r["csrf"], r["cookie"]) for r in requests_made if r["method"] == "DELETE"]
    assert deletes == [("/api/personal_api_keys/fixture-key/", "csrf-1", "posthog_csrftoken=csrf-1")]
    evidence = "".join(path.read_text() for path in control.evidence_dir().iterdir())
    assert fixture_key not in evidence
    assert workspace["user_email"] not in (control.evidence_dir() / "seed-workflow.json").read_text()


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
    docker.write_text(
        f"#!/bin/sh\necho \"$DOCKER_CONTEXT|$DOCKER_HOST\" > {tmp_path / 'docker-env'}\necho '{stderr}' >&2\nexit 1\n"
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("DOCKER_HOST", "tcp://shared-docker.example.com:2376")
    monkeypatch.setenv("DOCKER_CONTEXT", "shared-docker")

    assert control.cmd_cleanup(argparse.Namespace()) == code
    assert (tmp_path / "docker-env").read_text() == "default|\n"


def test_cleanup_stops_only_this_runs_phrocs(
    control: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control.save_state({"run_id": SEEDED["run_id"], "sends": []})
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    own = subprocess.Popen([*sleeper, str(control.run_dir() / "phrocs.yaml")])
    replacement = subprocess.Popen([*sleeper, str(tmp_path / "next-run" / "phrocs.yaml")])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("phrocs", f'echo "$@" >> {tmp_path / "phrocs-calls"}'), ("docker", "exit 0")):
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    try:
        assert control.cmd_cleanup(argparse.Namespace()) == 0
        assert own.wait(timeout=5) is not None
        assert replacement.poll() is None
        assert not (tmp_path / "phrocs-calls").exists()
    finally:
        for process in (own, replacement):
            process.kill()
            process.wait()


def test_launch_takes_no_infrastructure_setting_from_the_shell() -> None:
    shell = {
        "PATH": "/usr/bin",
        "DATABASE_URL": "postgres://shared-db.example.com/posthog",
        "KAFKA_HOSTS": "shared-kafka.example.com:9092",
        "CELERY_BROKER_REDIS_URL": "redis://shared-broker.example.com:6379/",
        "OBJECT_STORAGE_ENDPOINT": "https://shared-storage.example.com",
        "SHARED_QUEUE_URL": "https://shared-queue.example.com",
        "SES_RATE_LIMITER_VALKEY_HOST": "shared-valkey.example.com",
        "DOCKER_HOST": "tcp://shared-docker.example.com:2376",
        "DOCKER_CONTEXT": "shared-docker",
    }
    committed = {"DATABASE_URL": "postgres://localhost/posthog", "KAFKA_HOSTS": "localhost:9092"}

    env = _load("control_workflows").launch_env(shell, committed)

    assert {name: env.get(name) for name in shell} == {
        "PATH": "/usr/bin",
        "DATABASE_URL": "postgres://localhost/posthog",
        "KAFKA_HOSTS": "localhost:9092",
        "CELERY_BROKER_REDIS_URL": None,
        "OBJECT_STORAGE_ENDPOINT": None,
        "SHARED_QUEUE_URL": None,
        "SES_RATE_LIMITER_VALKEY_HOST": None,
        "DOCKER_HOST": None,
        "DOCKER_CONTEXT": "default",
    }
    assert env["_POSTHOG_OP_RESOLVED"] == "1"


@pytest.fixture
def env_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".flox" / "env").mkdir(parents=True)
    (repo / ".env.services").write_text("KAFKA_HOSTS=kafka:9092\nOBJECT_STORAGE_ACCESS_KEY_ID=op://vault/key\n")
    (repo / ".env.development").write_text("DEBUG=0\n")
    (repo / ".env.example").write_text('# local only\nOIDC_RSA_PRIVATE_KEY="-----BEGIN\\nkey"\n')
    (repo / ".flox" / "env" / "manifest.toml").write_text(
        '[vars]\nFLAGS_REDIS_URL = "redis://localhost:6379/1"\nOPENSSL_DIR = "$FLOX_ENV"\n'
    )
    for command in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "env"],
    ):
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *command], cwd=repo, check=True
        )
    return repo


def test_launch_sets_the_committed_values_whatever_the_working_tree_says(
    env_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control = _load("control_workflows")
    (env_repo / ".env.services").write_text("KAFKA_HOSTS=shared-kafka.example.com:9092\n")
    monkeypatch.setattr(control, "REPO_ROOT", env_repo)

    assert control.committed_env() == {
        "KAFKA_HOSTS": "kafka:9092",
        "DEBUG": "0",
        "OIDC_RSA_PRIVATE_KEY": "-----BEGIN\\nkey",
        "FLAGS_REDIS_URL": "redis://localhost:6379/1",
    }


@pytest.mark.parametrize(
    "_name,file_name,contents,refused",
    [
        ("a broker in .env.local, which the run skips", ".env.local", "REDIS_URL=redis://shared.example.com/\n", False),
        ("a broker edited in .env.services", ".env.services", "KAFKA_HOSTS=shared-kafka.example.com:9092\n", True),
        (
            "a new name in .env.development",
            ".env.development",
            "DEBUG=0\nSHARED_QUEUE_URL=https://q.example.com\n",
            True,
        ),
    ],
)
def test_launch_refuses_env_files_changed_from_the_commit(
    _name: str, file_name: str, contents: str, refused: bool, env_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control = _load("control_workflows")
    (env_repo / file_name).write_text(contents)
    monkeypatch.setattr(control, "REPO_ROOT", env_repo)

    if refused:
        with pytest.raises(control.ControlError, match=file_name):
            control.refuse_changed_env_files()
    else:
        control.refuse_changed_env_files()


@pytest.mark.parametrize(
    "_name,message_id,verdict,code",
    [
        ("a send the SES message id ties to its mail", "standin-1", "DELIVERED", 0),
        ("a send whose reply carried no message id", None, "UNCORRELATED", 3),
    ],
)
def test_check_claims_delivery_only_for_a_send_tied_to_its_mail(
    _name: str,
    message_id: str | None,
    verdict: str,
    code: int,
    control: ModuleType,
    start_django: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_at = "2026-12-07T10:00:00+00:00"
    send = {"send": 1, "subject": "same subject", "sent_at": sent_at, "status": 200, "message_id": message_id}
    _seed_state(control, sends=[send])
    accepted = {"message_id": "standin-1", "mode": "relay", "relayed": True, "to": ["r@example.com"]}
    (control.evidence_dir() / "ses-standin.jsonl").write_text(
        json.dumps({**accepted, "subject": "same subject", "received_at": "2026-12-07T10:00:03+00:00"}) + "\n"
    )
    start_django(
        {
            "GET /email": [200, [{"id": "m1", "headers": {"x-ses-message-id": "standin-1"}}]],
            "GET /email/m1/source": [200, "Subject: same subject"],
        }
    )
    monkeypatch.setattr(control, "MAILDEV", f"http://127.0.0.1:{control.DJANGO_PORT}")

    assert control.cmd_check(argparse.Namespace(subject=None, send=None, wait=0)) == code

    assert json.loads((control.evidence_dir() / "check-1.json").read_text())["verdict"] == verdict


@pytest.mark.parametrize(
    "_name,owned,key_sent", [("this run's django", True, True), ("another listener", False, False)]
)
def test_api_sends_the_key_only_to_this_runs_django(
    _name: str, owned: bool, key_sent: bool, control: ModuleType, start_django: Any
) -> None:
    _seed_state(control)
    log = start_django({"GET /api/projects/7/hog_flows/": [200, {"results": []}]}, owned=owned)
    call = argparse.Namespace(method="GET", path="/api/projects/7/hog_flows/", data=None, name=None)

    if key_sent:
        assert control.cmd_api(call) == 0
    else:
        with pytest.raises(control.ControlError):
            control.cmd_api(call)

    keys = [request["authorization"] for request in _requests(log) if request["authorization"]]
    assert keys == (["Bearer phx_seeded_key"] if key_sent else [])


def test_api_keeps_no_field_value_in_its_evidence(control: ModuleType, start_django: Any) -> None:
    _seed_state(control)
    answer = {"id": 5, "config": {"account_sid": "AC-example", "auth_token": "example-token"}}
    start_django({"POST /api/projects/7/integrations/": [201, answer]})
    data = json.dumps({"kind": "twilio", "config": answer["config"]})
    call = argparse.Namespace(method="POST", path="/api/projects/7/integrations/", data=data, name="twilio")

    assert control.cmd_api(call) == 0

    evidence = json.loads((control.evidence_dir() / "twilio.json").read_text())
    assert "example-token" not in json.dumps(evidence) and "AC-example" not in json.dumps(evidence)
    assert (evidence["status"], evidence["request_fields"], evidence["id"]) == (201, ["config", "kind"], 5)


@pytest.fixture
def standin(tmp_path: Path) -> Iterator[tuple[Any, str]]:
    module = _load("ses_standin")
    instance = module.StandIn(tmp_path, "local-test-sender", "token", KEY_ID, SECRET)
    server = module.BoundedServer(("127.0.0.1", 0), module.make_handler(instance))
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


@pytest.mark.parametrize("_name,idle,answered", [("below the cap", 15, True), ("at the cap", 16, False)])
def test_standin_refuses_connections_past_its_cap(
    _name: str, idle: int, answered: bool, standin: tuple[Any, str]
) -> None:
    url = f"{standin[1]}/v2/email/tenants/get"
    host, port = url.split("/")[2].split(":")
    held = [socket.create_connection((host, int(port))) for _ in range(idle)]
    try:
        try:
            status: int | None = requests.post(url, data=TENANT, headers=_signed(url, TENANT), timeout=10).status_code
        except requests.ConnectionError:
            status = None
    finally:
        for connection in held:
            connection.close()

    assert status == (200 if answered else None)
