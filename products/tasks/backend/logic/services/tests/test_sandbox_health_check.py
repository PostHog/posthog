import os
import json
import time
import subprocess
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from products.tasks.backend.facade.contracts import AgentStartupFailure
from products.tasks.backend.logic.services.agent_server_launcher import (
    AGENT_SERVER_LAUNCH_CAPABILITIES,
    AGENT_SERVER_PREFLIGHT_CAPABILITY_PREFIX,
    AGENT_SERVER_PREFLIGHT_REUSE_MARKER,
    build_agent_server_preflight_script,
)
from products.tasks.backend.logic.services.sandbox import (
    AGENT_SERVER_CAPABILITY_TOKENS,
    build_health_check_command,
    health_check_budget_seconds,
)
from products.tasks.backend.logic.services.startup_failure import (
    AgentServerStartupError,
    raise_startup_failure,
    startup_failure_needs_user_action,
)


def _path_with_fake_curl(tmp_path: Path, body: str, delay_seconds: float) -> dict[str, str]:
    curl = tmp_path / "curl"
    curl.write_text(f"#!/bin/bash\nsleep {delay_seconds}\nprintf '%s' '{body}'\n")
    curl.chmod(0o755)
    return {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}


def test_health_check_ignores_curl_config(tmp_path: Path) -> None:
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok","hasSession":true}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        (tmp_path / ".curlrc").write_text(f'url = "http://127.0.0.1:{port}/unexpected"\n')
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = subprocess.run(
                ["bash", "-c", build_health_check_command(port, 1, 0.0)],
                env={**os.environ, "CURL_HOME": str(tmp_path)},
                capture_output=True,
                text=True,
                timeout=10,
            )
        finally:
            server.shutdown()
            thread.join()

    assert result.returncode == 0, result.stderr
    assert requests == ["/health"]


@pytest.mark.parametrize(
    ("body", "expected_exit_code", "expected_stdout"),
    [
        ('{"status":"ok","hasSession":true}', 0, "ok:1"),
        ('{"status":"ok","hasSession":false}', 1, ""),
        (
            '{"status":"ok","hasSession":false,"readiness":"failed"}',
            1,
            '{"status":"ok","hasSession":false,"readiness":"failed"}',
        ),
        ('{"status":"error","code":"codex_credential_unavailable"}', 1, "codex_credential_unavailable"),
    ],
)
def test_health_check_loop_stops_at_wall_clock_budget(tmp_path, body, expected_exit_code, expected_stdout) -> None:
    max_attempts, poll_interval, poll_delay = 100, 0.01, 0.2
    env = _path_with_fake_curl(tmp_path, body, poll_delay)
    budget = health_check_budget_seconds(max_attempts, poll_interval)

    started = time.monotonic()
    completed = subprocess.run(
        ["bash", "-c", build_health_check_command(port=1, max_attempts=max_attempts, poll_interval=poll_interval)],
        env=env,
        capture_output=True,
        text=True,
        timeout=max_attempts * poll_delay,
    )
    elapsed = time.monotonic() - started

    assert completed.returncode == expected_exit_code
    assert completed.stdout.strip() == expected_stdout
    assert elapsed < budget + poll_delay + poll_interval + 2


def test_health_check_loop_outlasts_its_budget_while_session_hooks_run(tmp_path: Path) -> None:
    max_attempts, poll_interval, hook_polls = 20, 0.01, 30
    curl = tmp_path / "curl"
    curl.write_text(
        "#!/bin/bash\n"
        f"count=$(( $(cat {tmp_path}/polls 2>/dev/null || echo 0) + 1 )); echo $count > {tmp_path}/polls\n"
        f'if [ "$count" -le {hook_polls} ]; then printf \'%s\' \'{{"status":"ok","hasSession":false,"initializationPhase":"setup_hooks"}}\'; '
        'else printf \'%s\' \'{"status":"ok","hasSession":true}\'; fi\n'
    )
    curl.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    completed = subprocess.run(
        ["bash", "-c", build_health_check_command(port=1, max_attempts=max_attempts, poll_interval=poll_interval)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == f"ok:{hook_polls + 1}"


def _run_preflight(tmp_path: Path, health_body: str, capability_tokens: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fakes = {
        "curl": f"printf '%s' '{health_body}'",
        "grep": 'case " $FAKE_CAPABILITIES " in *" $2 "*) exit 0;; esac\nexit 1',
        "kill": f'echo "$@" >> {tmp_path}/kill.log',
        "pgrep": f"if [ -e {tmp_path}/pgrep.seen ]; then exit 1; fi; touch {tmp_path}/pgrep.seen; echo 424242",
    }
    for name, body in fakes.items():
        fake = bin_dir / name
        fake.write_text(f"#!/bin/bash\n{body}\n")
        fake.chmod(0o755)
    guard = tmp_path / "gh"
    guard.write_text("#!/bin/bash\n")
    script = build_agent_server_preflight_script(probe_health=True, executable_paths=(str(guard),))
    return subprocess.run(
        ["bash", "-c", script],
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_CAPABILITIES": capability_tokens,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_preflight_reuses_a_healthy_agent_server_without_freeing_the_port(tmp_path: Path) -> None:
    completed = _run_preflight(tmp_path, '{"status":"ok","hasSession":true}', "")

    assert completed.returncode == 0
    assert AGENT_SERVER_PREFLIGHT_REUSE_MARKER in completed.stdout.splitlines()
    assert not (tmp_path / "kill.log").exists()
    assert os.access(tmp_path / "gh", os.X_OK)


def test_preflight_frees_the_port_when_no_healthy_agent_server_answers(tmp_path: Path) -> None:
    completed = _run_preflight(tmp_path, '{"status":"ok","hasSession":false}', "")

    assert completed.returncode == 0
    assert AGENT_SERVER_PREFLIGHT_REUSE_MARKER not in completed.stdout.splitlines()
    assert (tmp_path / "kill.log").read_text().splitlines() == ["-TERM 424242"]


def test_preflight_does_not_kill_its_own_shell_when_freeing_the_port(tmp_path: Path) -> None:
    env = _path_with_fake_curl(tmp_path, "", 0.0)
    kill = tmp_path / "kill"
    kill.write_text(f'#!/bin/bash\necho "$@" >> {tmp_path}/kill.log\n')
    kill.chmod(0o755)
    script = build_agent_server_preflight_script(probe_health=True, executable_paths=())

    completed = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)

    assert completed.returncode == 0, completed.stderr
    assert not (tmp_path / "kill.log").exists()


@pytest.mark.parametrize("capabilities", [(), ("auto_publish",), AGENT_SERVER_LAUNCH_CAPABILITIES])
def test_preflight_reports_only_the_capabilities_the_binary_carries(
    tmp_path: Path, capabilities: tuple[str, ...]
) -> None:
    tokens = " ".join(AGENT_SERVER_CAPABILITY_TOKENS[capability] for capability in capabilities)

    completed = _run_preflight(tmp_path, '{"status":"ok","hasSession":false}', tokens)

    reported = [
        line.removeprefix(AGENT_SERVER_PREFLIGHT_CAPABILITY_PREFIX)
        for line in completed.stdout.splitlines()
        if line.startswith(AGENT_SERVER_PREFLIGHT_CAPABILITY_PREFIX)
    ]
    assert sorted(reported) == sorted(capabilities)


@pytest.mark.parametrize(
    ("provider", "reason", "reported_retryability", "expected_reason", "expected_retryability"),
    [
        ("claude", "proxy_invalid", "unknown", "proxy_invalid", "requires_action"),
        ("claude", "sandbox_required_unavailable", "unknown", "sandbox_required_unavailable", "requires_action"),
        ("claude", "worktree_unverified", "requires_action", "worktree_unverified", "transient"),
        ("claude", None, "requires_action", None, "unknown"),
        ("claude", "arbitrary-reason", "requires_action", None, "unknown"),
        ("codex", "credential_service_unavailable", "requires_action", "credential_service_unavailable", "transient"),
    ],
)
def test_health_check_carries_validated_startup_failure(
    tmp_path: Path, provider, reason, reported_retryability, expected_reason, expected_retryability
) -> None:
    payload = {
        "status": "ok",
        "hasSession": False,
        "readiness": "failed",
        "runId": "example-run",
        "startupFailure": {
            "provider": provider,
            "phase": "sdk_initialization",
            "reason": reason,
            "retryability": reported_retryability,
        },
    }
    result = subprocess.run(
        ["bash", "-c", build_health_check_command(port=1, max_attempts=1, poll_interval=0.0)],
        env=_path_with_fake_curl(tmp_path, json.dumps(payload), 0.0),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    with pytest.raises(AgentServerStartupError) as raised:
        raise_startup_failure(result.stdout, "example-sandbox")
    assert raised.value.run_id == "example-run"
    assert raised.value.startup_failure.reason == expected_reason
    assert raised.value.startup_failure.retryability == expected_retryability


@pytest.mark.parametrize(
    "change",
    [
        {"runId": None},
        {"hasSession": True},
        {"readiness": "ready"},
    ],
)
def test_health_check_ignores_unconfirmed_startup_failures(change) -> None:
    payload = {
        "hasSession": False,
        "readiness": "failed",
        "runId": "example-run",
        "startupFailure": {
            "provider": "claude",
            "phase": "sdk_initialization",
            "reason": "proxy_invalid",
            "retryability": "requires_action",
        },
        **change,
    }
    raise_startup_failure(json.dumps(payload), "example-sandbox")


_REQUIRES_ACTION = AgentStartupFailure(
    provider="claude", phase="sdk_initialization", reason=None, retryability="requires_action"
)


@pytest.mark.parametrize(
    ("failure", "claude_own_subscription", "needs_user_action"),
    [
        (replace(_REQUIRES_ACTION, reason="sandbox_required_unavailable"), False, True),
        (replace(_REQUIRES_ACTION, reason="managed_settings_invalid"), True, True),
        (replace(_REQUIRES_ACTION, reason="managed_settings_invalid"), False, False),
        (replace(_REQUIRES_ACTION, reason="provider_not_allowed"), False, False),
        (replace(_REQUIRES_ACTION, reason="credential_unavailable"), True, True),
        (replace(_REQUIRES_ACTION, provider="codex", reason="credential_unavailable"), True, False),
        (replace(_REQUIRES_ACTION, reason="cli_version_too_old"), True, False),
    ],
)
def test_startup_failure_needs_user_action(
    failure: AgentStartupFailure, claude_own_subscription: bool, needs_user_action: bool
) -> None:
    assert startup_failure_needs_user_action(failure, claude_own_subscription=claude_own_subscription) is (
        needs_user_action
    )
