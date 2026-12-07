#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""Drive the local Workflows stack for verification: launch, doctor, seed, send, check, cleanup.

Run it through `scripts/control`, which puts it in the repository's Flox environment.
"""

from __future__ import annotations

import os
import re
import sys
import copy
import json
import time
import uuid
import fcntl
import shlex
import shutil
import signal
import hashlib
import secrets
import tomllib
import argparse
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml
import requests

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[3]
STATE_HOME = Path(os.environ.get("VERIFY_WORKFLOWS_HOME", Path.home() / ".local/state/verify-workflows"))
CURRENT = STATE_HOME / "current"

DJANGO = "http://localhost:8010"
DJANGO_PORT = 8000
CDP_API = "http://127.0.0.1:6738"
SANDBOX_WORKER_PORT = 6760
SANDBOX_WORKER = f"http://127.0.0.1:{SANDBOX_WORKER_PORT}"
SES_STANDIN_PORT = 4566
SES_STANDIN = f"http://127.0.0.1:{SES_STANDIN_PORT}"
TENANT_MAX_AGE_S = 300
MAILDEV = "http://127.0.0.1:1080"
INTENTS = ("workflows",)
MAILDEV_PORTS = (1080, 1025)
TEST_SENDER_ADDRESS = "test-sender@example.com"

SANDBOX_SENDER_FLAG = "workflows-sandbox-sender"
SANDBOX_ENV = {
    "WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED": "true",
    "WORKFLOWS_SANDBOX_SENDER_ENABLED": "true",
    "SES_ENDPOINT": SES_STANDIN,
    "AWS_ENDPOINT_URL_SESV2": SES_STANDIN,
    "SES_SANDBOX_FROM_ADDRESS": TEST_SENDER_ADDRESS,
    "SES_SANDBOX_CONFIGURATION_SET": "local-test-sender",
    "SES_SANDBOX_TENANT_NAME": "local-test-sender",
    "WORKFLOWS_SANDBOX_DAILY_TEAM_CAP": "200",
    "WORKFLOWS_SANDBOX_DAILY_RECIPIENT_CAP": "50",
    "WORKFLOWS_SANDBOX_CAPS_VALKEY_HOST": "127.0.0.1",
    "WORKFLOWS_SANDBOX_EMAIL_TEST_URL": SANDBOX_WORKER,
    "UV_THREADPOOL_SIZE": "64",
    "CDP_API_URL": "http://localhost:6738",
    "INTERNAL_API_SECRET": "posthog123",
    "INTERNAL_API_SECRET_FALLBACKS": "",
}
PROCESS_SETTINGS = {
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LANGUAGE",
    "TZ",
    "TMPDIR",
    "PWD",
    "HOSTNAME",
    "SSL_CERT_FILE",
    "LOCALE_ARCHIVE",
    "GLIBC_TUNABLES",
    "CPATH",
    "CPPFLAGS",
    "LDFLAGS",
    "LIBRARY_PATH",
    "INFOPATH",
    "MANPATH",
    "BUILDENV_NIX",
    "GLOW_BIN",
    "PROCESS_COMPOSE_BIN",
    "DIRENV_LOG_FORMAT",
    "GOCACHE",
    "GOFLAGS",
    "GOMODCACHE",
    "GOPATH",
    "GOROOT",
    "GOTOOLCHAIN",
    "VIRTUAL_ENV",
    "_activate_d",
}
PROCESS_PREFIXES = (
    "LC_",
    "XDG_",
    "FLOX_",
    "_FLOX",
    "_flox",
    "NIX_",
    "OPENSSL_",
    "LD_",
    "PKG_CONFIG",
    "CMAKE_",
    "ACLOCAL_",
    "RUST",
    "CARGO_",
    "UV_",
)
WILDCARD_HOSTS = {"*", "0.0.0.0", "[::]"}
COMMITTED_ENV_FILES = (".env.services", ".env.development")
LOCAL_DOCKER = {"DOCKER_CONTEXT": "default"}
INVOCATION_TIMEOUT_S = 120
HEALTH = {
    "django": f"{DJANGO}/_health",
    "cdp-api": f"{CDP_API}/_health",
    "email-sandbox-worker": f"{SANDBOX_WORKER}/_health",
    "maildev": f"{MAILDEV}/email",
}
HTTP = requests.Session()
HTTP.trust_env = False


class ControlError(Exception):
    pass


def now() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def run_dir() -> Path:
    if not CURRENT.exists():
        raise ControlError("No current run. Start one with `control launch`.")
    return CURRENT.resolve()


def evidence_dir() -> Path:
    path = run_dir() / "evidence"
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_state(directory: Path | None = None) -> dict[str, Any]:
    path = (directory or run_dir()) / "state.json"
    return json.loads(path.read_text()) if path.exists() else {}


def save_state(state: dict[str, Any]) -> None:
    path = run_dir() / "state.json"
    staged = path.with_suffix(".tmp")
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(state, indent=2))
    os.replace(staged, path)


def write_evidence(name: str, payload: Any, directory: Path | None = None) -> Path:
    evidence = directory / "evidence" if directory else evidence_dir()
    evidence.mkdir(parents=True, exist_ok=True)
    path = evidence / name
    path.write_text(json.dumps(payload, indent=2, default=str) if not isinstance(payload, str) else payload)
    return path


def http(
    method: str,
    url: str,
    body: Any = None,
    token: str | None = None,
    timeout: float = 30,
    client: requests.Session = HTTP,
    **headers: str,
) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = client.request(method, url, data=data, headers=headers, timeout=timeout, allow_redirects=False)
    except requests.RequestException as connection_error:
        return 0, {"error": str(connection_error)}
    raw, status = response.content, response.status_code
    try:
        return status, json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return status, raw.decode(errors="replace")[:2000]


def http_raw(url: str, timeout: float = 30) -> tuple[int, bytes]:
    try:
        response = HTTP.get(url, timeout=timeout, allow_redirects=False)
    except requests.RequestException:
        return 0, b""
    return response.status_code, response.content


def checkout_fingerprint() -> dict[str, str]:
    digest = hashlib.sha256(
        subprocess.run(["git", "diff", "HEAD", "--binary"], cwd=REPO_ROOT, capture_output=True, check=True).stdout
    )
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=REPO_ROOT, capture_output=True, check=True
    ).stdout
    for name in sorted(filter(None, untracked.split(b"\0"))):
        path = REPO_ROOT / name.decode()
        digest.update(name)
        if path.is_file():
            digest.update(path.read_bytes())
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    return {"head": head.stdout.strip(), "changes": digest.hexdigest()}


@contextmanager
def run_lock() -> Iterator[None]:
    private_dir(STATE_HOME)
    with open(STATE_HOME / "control.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def require_this_checkout(state: dict[str, Any]) -> None:
    launched_from = state.get("repo_root")
    if launched_from and launched_from != str(REPO_ROOT):
        raise ControlError(
            f"The current run was launched from {launched_from}. Run this command from that checkout, "
            "or launch a new run here once its stack is stopped."
        )


def own_phrocs_pids(directory: Path) -> set[int]:
    listed = subprocess.run(["pgrep", "-af", "phrocs"], capture_output=True, text=True).stdout
    config = str(directory / "phrocs.yaml")
    return {int(line.split(maxsplit=1)[0]) for line in listed.splitlines() if config in line}


def own_stack_running(directory: Path) -> bool:
    return bool(own_phrocs_pids(directory))


def stop_own_stack(directory: Path, timeout: float = 60) -> bool:
    for pid in own_phrocs_pids(directory):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + timeout
    while own_stack_running(directory) and time.monotonic() < deadline:
        time.sleep(0.5)
    return not own_stack_running(directory)


def parent_pid(pid: int) -> int:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return 0
    return int(stat.rpartition(")")[2].split()[1])


def descends_from(pid: int, ancestors: set[int]) -> bool:
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        if pid in ancestors:
            return True
        seen.add(pid)
        pid = parent_pid(pid)
    return False


def own_django(directory: Path) -> str:
    owners = own_phrocs_pids(directory)
    if not owners:
        raise ControlError(
            "This run's stack is not running, and the run's API key goes only to its own stack. Launch a new run."
        )
    listeners = subprocess.run(["ss", "-ltnpH", f"sport = :{DJANGO_PORT}"], capture_output=True, text=True).stdout
    for line in listeners.splitlines():
        fields = line.split()
        if len(fields) > 3 and any(descends_from(int(pid), owners) for pid in re.findall(r"pid=(\d+)", line)):
            host = fields[3].rpartition(":")[0]
            return f"http://{'127.0.0.1' if host in WILDCARD_HOSTS else host}:{DJANGO_PORT}"
    raise ControlError(
        f"No process of this run's stack listens on port {DJANGO_PORT}, so the run's API key stays unsent. "
        "Run `control doctor`, or launch a new run."
    )


def listening(port: int) -> bool:
    return bool(subprocess.run(["ss", "-ltnH", f"sport = :{port}"], capture_output=True, text=True).stdout.strip())


def maildev_container(run_id: str) -> str:
    return f"verify-workflows-maildev-{run_id}"


def extra_procs(run_id: str) -> dict[str, Any]:
    image = yaml.safe_load((REPO_ROOT / "docker-compose.base.yml").read_text())["services"]["maildev"]["image"]
    ports = " ".join(f"-p 127.0.0.1:{port}:{port}" for port in MAILDEV_PORTS)
    standin = shlex.quote(str(SCRIPTS_DIR / "ses_standin.py"))
    worker = shlex.quote(
        "PLUGIN_SERVER_MODE=cdp-cyclotron-worker-email-sandbox "
        'AWS_ACCESS_KEY_ID="$SES_ACCESS_KEY_ID" AWS_SECRET_ACCESS_KEY="$SES_SECRET_ACCESS_KEY" '
        f"HTTP_SERVER_PORT={SANDBOX_WORKER_PORT} ./bin/posthog-node"
    )
    return {
        "maildev": {
            "shell": f"bin/wait-for-docker && exec docker run --rm --name {maildev_container(run_id)} {ports} "
            + shlex.quote(image),
            "groups": {"layer": "Tools", "tech": "Docker"},
        },
        "ses-standin": {
            "shell": f"python3 {standin} --port {SES_STANDIN_PORT} --tenant {SANDBOX_ENV['SES_SANDBOX_TENANT_NAME']} "
            '--evidence-dir "$VERIFY_WORKFLOWS_EVIDENCE"',
            "autorestart": True,
            "ready_pattern": "ses-standin listening",
            "groups": {"layer": "Tools", "tech": "Python"},
        },
        "email-sandbox-worker": {
            "shell": f"bin/wait-for-docker && bin/dev-sandbox {worker}",
            "ready_pattern": "All systems go",
            "groups": {"layer": "Processing", "tech": "Node"},
            "depends_on": ["docker-compose"],
        },
    }


def env_entries(text: str) -> list[tuple[str, str]]:
    lines = [line.strip().partition("=") for line in text.splitlines()]
    return [(name.strip(), value) for name, equals, value in lines if equals and name.strip() and name[0] != "#"]


def committed_file(name: str) -> str:
    shown = subprocess.run(["git", "show", f"HEAD:{name}"], cwd=REPO_ROOT, capture_output=True, text=True)
    return shown.stdout if shown.returncode == 0 else ""


def committed_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for file_name in COMMITTED_ENV_FILES:
        env.update((name, value) for name, value in env_entries(committed_file(file_name)) if "op://" not in value)
    env.update((name, value.strip().strip('"')) for name, value in env_entries(committed_file(".env.example")))
    manifest = tomllib.loads(committed_file(".flox/env/manifest.toml")).get("vars", {})
    env.update({name: value for name, value in manifest.items() if "$" not in value})
    return env


def launch_env(shell: dict[str, str], committed: dict[str, str]) -> dict[str, str]:
    process = {
        name: value for name, value in shell.items() if name in PROCESS_SETTINGS or name.startswith(PROCESS_PREFIXES)
    }
    return {**process, **committed, **SANDBOX_ENV, **LOCAL_DOCKER, "_POSTHOG_OP_RESOLVED": "1"}


def local_docker_env() -> dict[str, str]:
    return {**{name: value for name, value in os.environ.items() if not name.startswith("DOCKER_")}, **LOCAL_DOCKER}


def refuse_changed_env_files() -> None:
    changed = [
        name
        for name in COMMITTED_ENV_FILES
        if subprocess.run(["git", "diff", "--quiet", "HEAD", "--", name], cwd=REPO_ROOT).returncode
    ]
    if changed:
        raise ControlError(
            f"{', '.join(changed)} differ from the commit, and bin/start reads them for every setting the run "
            "leaves unset: undo the changes and run the command again."
        )


def has_unrevoked_key(state: dict[str, Any]) -> bool:
    return bool(state.get("user_id") or state.get("seed_organization")) and not state.get("api_keys_revoked")


def cmd_launch(args: argparse.Namespace) -> int:
    previous = load_state() if CURRENT.exists() else {}
    if has_unrevoked_key(previous):
        raise ControlError(f"Run {previous['run_id']} still has an unrevoked API key: run `control cleanup` first.")
    refuse_changed_env_files()
    for port in (8000, 6738, SANDBOX_WORKER_PORT, SES_STANDIN_PORT, *MAILDEV_PORTS):
        if listening(port):
            raise ControlError(
                f"Port {port} is already in use. Another stack runs here: stop it (`hogli down`) or drive it "
                "only if this skill started it (`control doctor`)."
            )
    run_id = now()
    private_dir(STATE_HOME / "runs")
    directory = private_dir(STATE_HOME / "runs" / run_id)
    (directory / "evidence").mkdir()
    if CURRENT.is_symlink() or CURRENT.exists():
        CURRENT.unlink()
    CURRENT.symlink_to(directory)

    config_path = directory / "phrocs.yaml"
    env = {**os.environ, "HOGLI_MPROCS_PATH": str(config_path)}
    subprocess.run(["hogli", "dev:apply", *INTENTS], cwd=REPO_ROOT, env=env, check=True, stdout=subprocess.DEVNULL)
    config = yaml.safe_load(config_path.read_text())
    config["procs"].pop("ngrok", None)
    config["procs"].update(extra_procs(run_id))
    config_path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True))

    standin_token = secrets.token_urlsafe(32)
    ses_key_id = f"VERIFYWORKFLOWS{secrets.token_hex(8).upper()}"
    committed = committed_env()
    save_state(
        {
            "run_id": run_id,
            "committed_env": committed,
            "launched_at": now(),
            "repo_root": str(REPO_ROOT),
            "checkout": checkout_fingerprint(),
            "standin_token": standin_token,
            "sends": [],
        }
    )
    flags = [flag for flag in os.environ.get("PERSISTED_FEATURE_FLAGS", "").split(",") if flag.strip()]
    stack_env = {
        **launch_env(dict(os.environ), committed),
        "PERSISTED_FEATURE_FLAGS": ",".join(dict.fromkeys([*flags, SANDBOX_SENDER_FLAG])),
        "VERIFY_WORKFLOWS_EVIDENCE": str(directory / "evidence"),
        "VERIFY_WORKFLOWS_STANDIN_TOKEN": standin_token,
        "SES_ACCESS_KEY_ID": ses_key_id,
        "SES_SECRET_ACCESS_KEY": secrets.token_urlsafe(32),
        "WORKFLOWS_SANDBOX_EMAIL_TEST_JWT_SECRET": secrets.token_urlsafe(48),
    }
    log = (directory / "launch.log").open("w")
    print(f"run {run_id}: starting the stack, log in {directory / 'launch.log'}")
    subprocess.run(
        ["bin/start", "-d", "--custom", str(config_path)],
        cwd=REPO_ROOT,
        env=stack_env,
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    return wait_ready(args.timeout)


def tenant_read_age() -> int | None:
    status, body = http("GET", f"{SES_STANDIN}/_standin/health", timeout=5)
    return body.get("tenant_read_age_s") if status == 200 else None


def service_check(body: Any, service: str) -> str | None:
    checks = body.get("checks") if isinstance(body, dict) else None
    result = checks.get(service) if isinstance(checks, dict) else None
    return result.get("status") if isinstance(result, dict) else result


def answers(name: str, url: str) -> tuple[bool, int]:
    status, body = http("GET", url, timeout=5)
    if name == "django":
        return status == 200 and body == "ok", status
    if name == "cdp-api":
        return status in (200, 503) and service_check(body, "cdp-api") == "ok", status
    return status == 200, status


def wait_ready(timeout: int) -> int:
    deadline = time.monotonic() + timeout
    probes = {**HEALTH, "ses-standin": f"{SES_STANDIN}/_standin/health"}
    announced: set[str] = set()
    down = list(probes)
    synced = False
    while time.monotonic() < deadline:
        down = [name for name, url in probes.items() if not answers(name, url)[0]]
        for name in probes:
            if name not in down and name not in announced:
                print(f"ready: {name}")
                announced.add(name)
        synced = tenant_read_age() is not None
        if not down and synced:
            print("ready: tenant-sync")
            break
        time.sleep(10)
    pending = down + ([] if synced else ["tenant-sync"])
    if pending:
        print(f"not ready after {timeout}s: {', '.join(pending)}. The last lines of each unit's log:")
        for log in sorted((REPO_ROOT / ".posthog" / ".generated" / "logs").glob("*.log")):
            print(f"  {log}:\n    " + "\n    ".join(log.read_text(errors="replace").splitlines()[-3:]))
        return 1
    print("stack ready")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    directory = run_dir()
    state = load_state(directory)
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    for name, url in HEALTH.items():
        ok, status = answers(name, url)
        check(
            name, ok, f"GET {url} -> {status}" + ("" if ok or status not in (200, 503) else ", not from this service")
        )

    status, body = http("GET", f"{SES_STANDIN}/_standin/health", timeout=5)
    check("ses-standin", status == 200, f"mode {body.get('mode')}" if status == 200 else f"-> {status}")
    age = body.get("tenant_read_age_s") if status == 200 else None
    check(
        "tenant-sync",
        age is not None and age <= TENANT_MAX_AGE_S,
        f"Celery read the tenant {age} s ago" if age is not None else "Celery never read the tenant from the stand-in",
    )

    own = own_stack_running(directory)
    ours = str(directory / "phrocs.yaml")
    check("stack-owner", own, f"phrocs runs {'this run' if own else 'another config'}: {ours}")

    launched_from = state.get("repo_root")
    same_checkout = launched_from in (None, str(REPO_ROOT))
    check("checkout", same_checkout, f"run launched from {launched_from or 'an unrecorded checkout'}")

    launched = state.get("checkout", {})
    current = checkout_fingerprint()
    fresh = same_checkout and launched == current
    changed = f"checkout changed since launch ({launched.get('head', '?')[:12]} -> {current['head'][:12]})"
    check("freshness", fresh, "checkout unchanged since launch" if fresh else f"{changed}: see Doctor in SKILL.md")

    if state.get("team_id"):
        check_test_sender(directory, state, check)
    else:
        check("test-sender", True, "not seeded yet: run `control seed`")

    path = write_evidence(f"doctor-{stamp()}.json", checks, directory)
    for item in checks:
        print(f"{'ok  ' if item['ok'] else 'FAIL'} {item['check']}: {item['detail']}")
    print(f"evidence: {path}")
    return 0 if all(item["ok"] for item in checks) else 1


def check_test_sender(directory: Path, state: dict[str, Any], check: Callable[[str, bool, str], None]) -> None:
    try:
        django = own_django(directory)
    except ControlError as stranger:
        check("test-sender", False, f"not checked: {stranger}")
        return
    if not answers("django", f"{django}/_health")[0]:
        check(
            "test-sender", False, f"not checked: this run's Django at {django} is not healthy, so the key stays unsent"
        )
        return
    status, body = http(
        "GET", f"{django}/api/projects/{state['team_id']}/workflow_email_sandbox/status/", token=state["api_key"]
    )
    ok = (
        status == 200
        and isinstance(body, dict)
        and body.get("adoption_enabled") is True
        and body.get("from_address") == TEST_SENDER_ADDRESS
        and bool(body.get("integration_id"))
    )
    check("test-sender", ok, f"status -> {status}: {json.dumps(body)[:300]}")


def sandbox_action(action_id: str, subject: str) -> dict[str, Any]:
    return {
        "id": action_id,
        "type": "email_sandbox",
        "name": "Test sender email",
        "description": "",
        "on_error": "continue",
        "config": {
            "message_category_type": "transactional",
            "inputs": {
                "email": {
                    "templating": "liquid",
                    "value": {
                        "to": {"email": "{{ person.properties.email }}", "name": ""},
                        "subject": subject,
                        "preheader": "",
                        "text": f"{subject}\n\nSent by the verifying-workflows skill.",
                        "html": f"<p>{subject}</p><p>Sent by the verifying-workflows skill.</p>",
                        "design": {},
                    },
                }
            },
        },
    }


def workflow_body(action_id: str, subject: str) -> dict[str, Any]:
    return {
        "name": f"verify-workflows {load_state()['run_id']}",
        "status": "draft",
        "actions": [
            {
                "id": "trigger_node",
                "type": "trigger",
                "name": "Trigger",
                "description": "",
                "config": {
                    "type": "manual",
                    "template_id": "template-source-webhook",
                    "inputs": {
                        "event": {"value": "$workflow_triggered"},
                        "distinct_id": {"value": "{request.body.user_id}"},
                    },
                },
            },
            sandbox_action(action_id, subject),
            {
                "id": "exit_node",
                "type": "exit",
                "name": "Exit",
                "description": "",
                "config": {"reason": "Default exit"},
            },
        ],
        "edges": [
            {"from": "trigger_node", "to": action_id, "type": "continue"},
            {"from": action_id, "to": "exit_node", "type": "continue"},
        ],
    }


def django_shell(code: str) -> str:
    result = subprocess.run(
        ["python", "manage.py", "shell", "-c", code],
        cwd=REPO_ROOT,
        env=launch_env(dict(os.environ), load_state().get("committed_env") or committed_env()),
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise ControlError(f"manage.py shell failed: {result.stderr[-2000:]}")
    return result.stdout.strip()


def rotate_fixture_key(state: dict[str, Any], django: str) -> None:
    fixture_key = state["api_key"]
    login = requests.Session()
    login.trust_env = False
    status, _ = http(
        "POST", f"{django}/api/login", {"email": state["user_email"], "password": state["password"]}, client=login
    )
    if status != 200:
        raise ControlError(f"logging in as the seeded user failed: HTTP {status}")
    csrf = {"X-CSRFToken": login.cookies.get("posthog_csrftoken", "")}
    keys = f"{django}/api/personal_api_keys/"
    expires_at = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    request = {"label": "verify-workflows", "scopes": ["*"], "scoped_teams": [], "scoped_organizations": []}
    status, created = http("POST", keys, {**request, "expires_at": expires_at}, client=login, **csrf)
    if status != 201 or not isinstance(created, dict) or not created.get("value"):
        detail = "" if status == 201 else f", {created!r}"
        raise ControlError(f"creating the run's own API key failed: HTTP {status}{detail}")
    state["api_key"] = created["value"]
    save_state(state)
    status, listed = http("GET", keys, client=login)
    found = listed.get("results") if isinstance(listed, dict) else listed
    if status != 200 or not isinstance(found, list):
        raise ControlError(f"listing the seeded user's API keys failed: HTTP {status}")
    for key in found:
        if key.get("id") != created.get("id"):
            status, _ = http("DELETE", f"{keys}{quote(str(key.get('id')), safe='')}/", client=login, **csrf)
            if status != 204:
                raise ControlError(f"revoking the fixture's API key failed: HTTP {status}")
    status, _ = http("GET", f"{django}/api/users/@me/", token=fixture_key)
    if status not in (401, 403):
        raise ControlError(f"the fixture's API key still answers HTTP {status} after its revocation")


def cmd_seed(args: argparse.Namespace) -> int:
    state = load_state()
    if state.get("user_id"):
        raise ControlError(
            f"This run already seeded team {state.get('team_id')}: send against it, or run `control cleanup` "
            "and launch a new run."
        )
    if state.get("seed_organization"):
        raise ControlError(
            "An earlier seed of this run did not finish and may have left an API key: run `control cleanup`, "
            "then launch a new run."
        )
    django = own_django(run_dir())
    state["seed_organization"] = f"verify-workflows {state['run_id']} {secrets.token_hex(8)}"
    save_state(state)
    status, body = http(
        "POST",
        f"{django}/api/setup_test/organization_with_team/",
        {"skip_onboarding": True, "no_demo_data": True, "organization_name": state["seed_organization"]},
        timeout=120,
    )
    if status != 200 or not isinstance(body, dict) or "result" not in body:
        raise ControlError(f"setup_test failed: HTTP {status}, body {body!r}: run `control doctor`")
    workspace = body["result"]
    state.update(
        team_id=workspace["team_id"],
        organization_id=workspace["organization_id"],
        user_id=workspace["user_id"],
        user_email=workspace["user_email"],
        api_key=workspace["personal_api_key"],
    )
    save_state(state)
    print(f"workspace: team {state['team_id']}, user {state['user_id']}")

    state["password"] = django_shell(
        "import secrets; from django.utils import timezone; from posthog.models import User; "
        f"user = User.objects.get(id={int(state['user_id'])}, email={state['user_email']!r}, "
        f"organization_membership__organization_id={state['organization_id']!r}); "
        "password = secrets.token_urlsafe(18); user.set_password(password); user.is_email_verified = True; "
        "user.credentials_reviewed_at = timezone.now(); user.save(); print(password)"
    ).splitlines()[-1]
    save_state(state)
    rotate_fixture_key(state, django)

    recipient = f"verify-recipient-{secrets.token_hex(8)}@example.com"
    joined = django_shell(
        "from posthog.models import Organization, User; "
        f"user = User.objects.create_and_join(Organization.objects.get(id={state['organization_id']!r}), "
        f"{recipient!r}, None, first_name='Verification recipient'); "
        "user.set_unusable_password(); user.is_email_verified = True; user.save(); print(user.email)"
    )
    if joined.splitlines()[-1] != recipient:
        raise ControlError(f"could not add the verified recipient {recipient}: {joined}")
    state["recipient_email"] = recipient
    save_state(state)

    team = state["team_id"]
    token = state["api_key"]
    status, body = http("POST", f"{django}/api/projects/{team}/workflow_email_sandbox/provision/", {}, token)
    write_evidence("seed-provision.json", {"status": status, "body": body})
    if status not in (200, 201):
        raise ControlError(f"setting up the test sender failed: {status} {body}")

    action_id = f"action_email_sandbox_{uuid.uuid4()}"
    status, body = http("POST", f"{django}/api/projects/{team}/hog_flows/", workflow_body(action_id, "seed"), token)
    write_evidence(
        "seed-workflow.json",
        {"status": status, "body": {key: value for key, value in body.items() if key != "created_by"}}
        if isinstance(body, dict)
        else {"status": status, "body": body},
    )
    if status not in (200, 201):
        raise ControlError(f"creating the workflow failed: {status} {json.dumps(body)[:1500]}")
    state.update(workflow_id=body["id"], action_id=action_id)
    save_state(state)
    print(f"workflow {state['workflow_id']} with test sender step {action_id}")
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    state = load_state()
    if not state.get("workflow_id"):
        raise ControlError("Not seeded: run `control seed` first.")
    django = own_django(run_dir())
    subject = (args.subject or "").strip() or f"verify-workflows {state['run_id']} send {len(state['sends']) + 1}"
    if any(ord(char) < 32 or ord(char) == 127 or char in "{}\ufeff" for char in subject):
        raise ControlError(
            "--subject takes one line of plain text, without braces, control characters or a byte order mark"
        )
    if any(sent["subject"] == subject for sent in state["sends"]):
        raise ControlError(f"send {subject!r} exists in this run: give each send a unique subject")
    team = state["team_id"]
    status, workflow = http(
        "GET", f"{django}/api/projects/{team}/hog_flows/{state['workflow_id']}/", token=state["api_key"]
    )
    if status != 200 or not isinstance(workflow, dict):
        raise ControlError(f"reading the workflow failed: {status}")
    workflow = {**workflow, **(workflow.get("draft") or {})}
    step = next((action for action in workflow["actions"] if action["id"] == state["action_id"]), None)
    if step is None or step.get("type") != "email_sandbox":
        raise ControlError(
            f"the workflow has no test sender step {state['action_id']}: run `control cleanup` and launch a new run"
        )
    step = copy.deepcopy(step)
    step["config"]["inputs"]["email"]["value"]["subject"] = subject
    actions = [step if action["id"] == state["action_id"] else action for action in workflow["actions"]]
    payload = {
        "configuration": {
            **{key: workflow[key] for key in ("name", "trigger", "edges", "variables") if key in workflow},
            "actions": actions,
        },
        "globals": {
            "event": {
                "uuid": str(uuid.uuid4()),
                "distinct_id": str(uuid.uuid4()),
                "timestamp": datetime.now(UTC).isoformat(),
                "elements_chain": "",
                "url": f"{DJANGO}/project/{team}",
                "event": "$pageview",
                "properties": {},
            },
            "person": {
                "id": str(uuid.uuid4()),
                "properties": {"email": state["recipient_email"]},
                "name": "Verification recipient",
                "url": f"{DJANGO}/project/{team}",
            },
            "groups": {},
            "project": {"id": team, "name": "Default project", "url": f"{DJANGO}/project/{team}"},
            "source": {"name": workflow["name"], "url": f"{DJANGO}/project/{team}"},
            "variables": {
                variable["key"]: variable.get("default")
                for variable in workflow.get("variables") or []
                if isinstance(variable, dict) and variable.get("key")
            },
        },
        "mock_async_functions": False,
        "current_action_id": state["action_id"],
    }
    sent_at = datetime.now(UTC).isoformat()
    status, body = http(
        "POST",
        f"{django}/api/projects/{team}/hog_flows/{state['workflow_id']}/invocations/",
        payload,
        state["api_key"],
        timeout=INVOCATION_TIMEOUT_S,
    )
    send_id = len(state["sends"]) + 1
    exec_result = body.get("execResult") if isinstance(body, dict) else None
    exec_result = exec_result if isinstance(exec_result, dict) else {}
    record = {"send": send_id, "subject": subject, "sent_at": sent_at, "status": status, "response": body}
    path = write_evidence(f"send-{send_id}.json", record)
    state["sends"].append(
        {
            "send": send_id,
            "subject": subject,
            "sent_at": sent_at,
            "status": status,
            "message_id": exec_result.get("message_id"),
            "step_status": exec_result.get("status"),
            "step_reason": exec_result.get("reason"),
            "evidence": str(path),
        }
    )
    save_state(state)
    print(
        f"send {send_id}, '{subject}': HTTP {status}, step {exec_result.get('status', '?')}"
        + (f" ({exec_result['reason']})" if exec_result.get("reason") else "")
        + (f", SES message {exec_result['message_id']}" if exec_result.get("message_id") else "")
    )
    print(f"evidence: {path}")
    return 0 if status == 200 else 2


def standin_records() -> list[dict[str, Any]]:
    log = evidence_dir() / "ses-standin.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines() if line.strip()]


def maildev_messages() -> list[dict[str, Any]]:
    status, body = http("GET", f"{MAILDEV}/email", timeout=10)
    if status != 200 or not isinstance(body, list):
        raise ControlError(f"maildev is not answering: {status}")
    return body


def ses_message_id(message: dict[str, Any]) -> str | None:
    return (message.get("headers") or {}).get("x-ses-message-id")


def select_send(args: argparse.Namespace, sends: list[dict[str, Any]]) -> dict[str, Any]:
    if not sends:
        raise ControlError("Nothing sent yet: run `control send` first.")
    number = len(sends) if args.send is None else args.send
    send = next((item for item in sends if item.get("send") == number), None)
    if send is None:
        raise ControlError(f"no send {number} in this run: sends 1 to {len(sends)} exist")
    return send


def acceptances_for(
    message_id: str | None, subject: str, since: str | None, until: str | None = None
) -> list[dict[str, Any]]:
    records = standin_records()
    if message_id:
        return [record for record in records if record["message_id"] == message_id]
    matches = [
        record
        for record in records
        if record["subject"] == subject
        and (since is None or record["received_at"] >= since)
        and (until is None or record["received_at"] <= until)
    ]
    if len(matches) > 1:
        raise ControlError(
            f"{len(matches)} SES acceptances share the subject '{subject}': give each send a unique subject"
        )
    return matches


def cmd_check(args: argparse.Namespace) -> int:
    state = load_state()
    if args.subject is not None and not args.subject.strip():
        raise ControlError("--subject is empty: pass the subject of the send to check")
    send = None if args.subject is not None else select_send(args, state.get("sends", []))
    sent = send or {}
    subject = sent.get("subject", args.subject)
    message_id, since = sent.get("message_id"), sent.get("sent_at")
    uncorrelated = send is not None and not message_id
    rejected = 400 <= (sent.get("status") or 0) < 500
    until = (
        (datetime.fromisoformat(since) + timedelta(seconds=INVOCATION_TIMEOUT_S + 10)).isoformat() if since else None
    )

    deadline = time.monotonic() + args.wait
    while True:
        accepted = [] if rejected else acceptances_for(message_id, subject, since, until)
        message_ids = {record["message_id"] for record in accepted if record["relayed"]}
        delivered = [message for message in maildev_messages() if ses_message_id(message) in message_ids]
        if delivered or rejected or time.monotonic() >= deadline:
            break
        time.sleep(2)

    label = str(sent["send"]) if send else f"ses-{accepted[0]['message_id']}" if accepted else f"subject-{stamp()}"
    verdict, code = (
        ("UNCORRELATED", 3)
        if accepted and uncorrelated
        else ("DELIVERED", 0)
        if delivered
        else ("SUBMITTED_NOT_DELIVERED", 1)
        if accepted
        else ("NOT_SUBMITTED", 2)
    )
    result = {
        "verdict": verdict,
        "send": sent.get("send"),
        "subject": subject,
        "submission": {
            "api_status": sent.get("status"),
            "step_status": sent.get("step_status"),
            "step_reason": sent.get("step_reason"),
            "ses_message_id": message_id,
        },
        "ses_accepted": [
            {key: record[key] for key in ("message_id", "mode", "relayed", "received_at", "to")} for record in accepted
        ],
        "maildev": [
            {
                "id": message.get("id"),
                "to": [recipient.get("address") for recipient in message.get("to", [])],
                "from": [sender.get("address") for sender in message.get("from", [])],
                "ses_message_id": ses_message_id(message),
            }
            for message in delivered
        ],
        "checked_at": datetime.now(UTC).isoformat(),
    }
    path = write_evidence(f"check-{label}.json", result)
    if delivered:
        status, raw = http_raw(f"{MAILDEV}/email/{delivered[0]['id']}/source")
        if status != 200:
            raise ControlError(f"the mail arrived, but maildev did not return its source: HTTP {status}")
        (evidence_dir() / f"mail-{label}.eml").write_bytes(raw)
    print(f"{verdict}: send {label}, '{subject}'")
    print(f"  submitted: HTTP {result['submission']['api_status']}, step {result['submission']['step_status']}")
    if result["submission"]["step_reason"]:
        print(f"  step reason: {result['submission']['step_reason']} (see the test sender's Gotchas)")
    print(f"  accepted by SES stand-in: {len(accepted)} (relayed: {[record['relayed'] for record in accepted]})")
    print(f"  in maildev: {len(delivered)}")
    print(f"evidence: {path}")
    return code


def revoke_api_keys(state: dict[str, Any], django: str | None) -> None:
    if state.get("user_id"):
        users = f"User.objects.filter(id={int(state['user_id'])}, email={state['user_email']!r})"
        keys = f"PersonalAPIKey.objects.filter(user_id={int(state['user_id'])}, user__email={state['user_email']!r})"
    else:
        organization = f"organization_membership__organization__name={state['seed_organization']!r}"
        users = f"User.objects.filter({organization})"
        keys = f"PersonalAPIKey.objects.filter(user__{organization})"
    counts = django_shell(
        "from django.contrib.auth.hashers import make_password; from posthog.models import PersonalAPIKey, User; "
        f"print({users}.count(), {keys}.delete()[0], {keys}.count(), "
        f"{users}.update(is_active=False, password=make_password(None)))"
    ).splitlines()[-1]
    found, revoked, left, deactivated = counts.split()
    if found != "1" and (state.get("user_id") or found != "0"):
        raise ControlError(
            f"the seeded user {state.get('user_id') or state['seed_organization']} is not in the database "
            "`manage.py` reached, so the env differs from the launch's"
        )
    print(f"API keys of the seeded user revoked: {revoked}, left: {left}; users deactivated: {deactivated}")
    if left != "0":
        raise ControlError(f"{left} API keys of the seeded user are still in the database")
    if django and state.get("api_key"):
        status, _ = http("GET", f"{django}/api/users/@me/", token=state["api_key"])
        if status not in (401, 403):
            raise ControlError(f"the seeded key still answers HTTP {status} after revocation")
        print(f"the seeded key now answers HTTP {status}")


def archive_in_database(state: dict[str, Any]) -> None:
    django_shell(
        "from products.workflows.backend.models.hog_flow.hog_flow import HogFlow; "
        f"print(HogFlow.objects.filter(team_id={int(state['team_id'])}, id={state['workflow_id']!r})"
        ".update(status='archived'))"
    )
    print("workflow archived in the database, since the run's API key is revoked")


def cmd_api(args: argparse.Namespace) -> int:
    state = load_state()
    if not state.get("api_key"):
        raise ControlError("This run has no API key: run `control seed` first.")
    if not args.path.startswith("/api/"):
        raise ControlError("the path starts with /api/, such as /api/projects/<project id>/hog_flows/")
    if args.name and not re.fullmatch(r"[\w-]+", args.name):
        raise ControlError("--name takes letters, digits, - and _ only")
    body = json.loads(args.data) if args.data else None
    django = own_django(run_dir())
    status, response = http(args.method, f"{django}{args.path}", body, state["api_key"], INVOCATION_TIMEOUT_S)
    name = args.name or f"api-{stamp()}"
    record = {
        "method": args.method,
        "path": args.path,
        "status": status,
        "request_fields": sorted(body) if isinstance(body, dict) else None,
        "response_fields": sorted(response) if isinstance(response, dict) else None,
        "id": response.get("id") if isinstance(response, dict) else None,
    }
    path = write_evidence(f"{name}.json", record)
    print(json.dumps(response, indent=2))
    print(f"HTTP {status}, evidence: {path}")
    return 0 if 200 <= status < 300 else 1


def cmd_delivery(args: argparse.Namespace) -> int:
    mode = {"break": "drop", "restore": "relay"}[args.action]
    token = load_state().get("standin_token", "")
    status, body = http("POST", f"{SES_STANDIN}/_standin/mode", {"mode": mode}, **{"X-Standin-Token": token})
    write_evidence(f"delivery-{args.action}-{stamp()}.json", {"status": status, "body": body})
    print(f"SES stand-in mode: {body.get('mode') if isinstance(body, dict) else body} (HTTP {status})")
    return 0 if status == 200 else 1


def cmd_cleanup(args: argparse.Namespace) -> int:
    directory = run_dir()
    state = load_state()
    failures: list[str] = []
    own = own_stack_running(directory)
    django, stranger = None, "this run's stack is not running, so the workflow stays unarchived"
    if own:
        try:
            django = own_django(directory)
        except ControlError as error:
            stranger = str(error)
    if state.get("workflow_id") and not state.get("workflow_archived"):
        if state.get("api_keys_revoked"):
            archive_in_database(state)
            state["workflow_archived"] = True
            save_state(state)
        elif not state.get("api_key"):
            failures.append("the workflow is not archived, and the run state has no API key to archive it")
        elif not django:
            failures.append(stranger)
        else:
            status, body = http(
                "PATCH",
                f"{django}/api/projects/{state['team_id']}/hog_flows/{state['workflow_id']}/",
                {"status": "archived"},
                state["api_key"],
            )
            archived = status == 404 or (status == 200 and isinstance(body, dict) and body.get("status") == "archived")
            print(f"archive request: HTTP {status}, workflow {'archived' if archived else 'not archived'}")
            state["workflow_archived"] = archived
            save_state(state)
            if not archived:
                failures.append(f"archiving the workflow answered HTTP {status} without an archived workflow")
    if has_unrevoked_key(state):
        try:
            revoke_api_keys(state, django)
            state["api_keys_revoked"] = True
        except ControlError as revoke_error:
            failures.append(f"revoking the seeded user's API keys failed: {revoke_error}")
        save_state(state)
    keep_running = own and bool(failures)
    if keep_running:
        print("stack left running, since the next `control cleanup` may need Django")
    elif own:
        if stop_own_stack(directory):
            print("stack stopped")
        else:
            failures.append("this run's phrocs still runs 60 seconds after its stop signal")
    else:
        print("phrocs is not running this run's config: left alone")
    if not keep_running:
        container = maildev_container(directory.name)
        removed = subprocess.run(
            ["docker", "rm", "-f", container], env=local_docker_env(), capture_output=True, text=True, check=False
        )
        if removed.returncode != 0 and "No such container" not in removed.stderr:
            failures.append(f"`docker rm -f {container}` exited {removed.returncode}: {removed.stderr.strip()[-300:]}")
    if not failures:
        state.pop("api_key", None)
    save_state(state)
    evidence = directory / "evidence"
    files = sorted(path.name for path in evidence.iterdir()) if evidence.exists() else []
    print(f"evidence kept in {evidence}: {len(files)} files" + "".join(f"\n  {name}" for name in files))
    for failure in failures:
        print(f"FAIL {failure}: fix it and run `control cleanup` again")
    if not files:
        print("FAIL no evidence was kept")
    return 0 if files and not failures else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="control", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    launch = sub.add_parser("launch", help="Start the Workflows stack with the test sender wired to maildev.")
    launch.add_argument("--timeout", type=int, default=1200, help="Seconds to wait for readiness.")
    launch.set_defaults(func=cmd_launch)
    sub.add_parser("doctor", help="Read-only: is this stack worth driving?").set_defaults(func=cmd_doctor)
    sub.add_parser("seed", help="New workspace, verified recipient, test sender, workflow.").set_defaults(func=cmd_seed)
    send = sub.add_parser("send", help="Send a test email from the workflow's test sender step.")
    send.add_argument("--subject", help="Subject; unique per send by default.")
    send.set_defaults(func=cmd_send)
    check = sub.add_parser(
        "check",
        help="Did the email arrive? Exit 0 delivered, 1 accepted but lost, 2 not sent, 3 matched by subject only.",
    )
    selector = check.add_mutually_exclusive_group()
    selector.add_argument("--send", type=int, help="Number of the `control send` to check; the last one by default.")
    selector.add_argument("--subject", help="Check a send made outside this CLI, such as from the UI, by subject.")
    check.add_argument("--wait", type=int, default=30, help="Seconds to wait for the mail to arrive.")
    check.set_defaults(func=cmd_check)
    api = sub.add_parser("api", help="Call this run's Django with the run's API key, and keep the answer.")
    api.add_argument("method", choices=("GET", "POST", "PATCH", "PUT", "DELETE"))
    api.add_argument("path", help="Path under /api/, such as /api/projects/<project id>/hog_flows/.")
    api.add_argument("--data", help="JSON request body.")
    api.add_argument("--name", help="Evidence file name, without .json; api-<time> by default.")
    api.set_defaults(func=cmd_api)
    delivery = sub.add_parser("delivery", help="Break or restore delivery behind a successful SES submission.")
    delivery.add_argument("action", choices=("break", "restore"))
    delivery.set_defaults(func=cmd_delivery)
    sub.add_parser("cleanup", help="Archive the workflow, revoke the key, stop the stack.").set_defaults(
        func=cmd_cleanup
    )
    args = parser.parse_args()
    if shutil.which("hogli") is None and args.command == "launch":
        raise SystemExit("hogli is not on PATH: run through scripts/control, which enters Flox.")
    try:
        if args.command == "doctor":
            sys.exit(args.func(args))
        with run_lock():
            if args.command != "launch":
                require_this_checkout(load_state())
            code = args.func(args)
        sys.exit(code)
    except ControlError as control_error:
        print(f"error: {control_error}", file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
