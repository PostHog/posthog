import os
import sys
import time
import signal
import socket
import threading
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest

from prometheus_client import REGISTRY
from pyarrow import flight

from posthog.test.waiting import wait_until

from products.warehouse_sources.backend.facade.connector_gateway import (
    ActionRequest,
    ActionResponse,
    CustomOAuth2Snapshot,
    IntegrationSnapshot,
    PreviewResourceArgs,
    PreviewResourceResult,
    ResolvedConfig,
    SourceError,
    SourceErrorCode,
    TeamContext,
    TokenRefreshError,
    TransportError,
    TransportErrorKind,
    build_request as build_contract_request,
    decode_response,
    encode_request,
)

from ..actions import Deadline
from ..dispatch import CallBounced, ForkserverDispatcher, ForkserverEndpoint, InlineDispatcher
from ..framing import EVENT_EXIT, MAX_HEADER_BYTES, ExitReason, encode_message
from ..isolation import ForkserverConfig, ForkserverProcess, StartupError, exit_reason, is_withheld_variable
from .conftest import JWT_KEY, call_headers
from .handlers import (
    ACTION,
    REGISTRY as HANDLERS,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the forkserver uses Linux process controls")

TEST_FORKSERVER = "worker.tests.forkserver_entry"
WORKER_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = WORKER_ROOT.parents[1]
HEADROOM_BYTES = 256 * 1024 * 1024
# Environment that the repo's pytest config sets for Django tests. A worker never has it.
TEST_ONLY_ENV = ("DEBUG", "TEST", "DATABASE_URL", "REDIS_URL", "SECRET_KEY", "CLICKHOUSE_HOST", "KAFKA_HOSTS")
# Set for the forkserver fixture. The withheld ones must not reach a child, the kept one must.
WITHHELD_ENV = {
    "CONNECTOR_GATEWAY_JWT_SECRETS": JWT_KEY,
    "PGPASSWORD": "not-a-password",
    "AWS_SECRET_ACCESS_KEY": "not-a-key",
    "OBJECT_STORAGE_ACCESS_KEY_ID": "not-a-key",
    "POSTHOG_PERSONAL_API_KEY": "not-a-key",
    "SENTRY_DSN": "https://not-a-dsn.example.com/1",
}
CUSTOM_OAUTH2_ID = "0190b3c0-0000-7000-8000-000000000001"


def _exits(reason: str) -> float:
    return REGISTRY.get_sample_value("connector_gateway_child_exit_total", {"reason": reason}) or 0.0


def _gone(pid: int) -> bool:
    return not Path(f"/proc/{pid}").exists()


def _deadline(seconds: float, is_cancelled: Callable[[], bool] = lambda: False) -> Deadline:
    return Deadline(expires_at=time.monotonic() + seconds, is_cancelled=is_cancelled)


@pytest.fixture(scope="module")
def forkserver_log(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("forkserver-log") / "output.log"


@pytest.fixture(scope="module")
def forkserver(tmp_path_factory: pytest.TempPathFactory, forkserver_log: Path) -> Iterator[ForkserverProcess]:
    socket_path = tmp_path_factory.mktemp("forkserver") / "forkserver.sock"
    with pytest.MonkeyPatch.context() as patch, forkserver_log.open("wb") as output:
        # The Flight process has the token keys and the pod's credentials. The forkserver and its children must not.
        for name, value in WITHHELD_ENV.items():
            patch.setenv(name, value)
        patch.setenv("CONNECTOR_TEST_KEPT", "1")
        process = ForkserverProcess.launch(
            ForkserverConfig(socket_path=str(socket_path), load_sources=False, memory_headroom_bytes=HEADROOM_BYTES),
            module=TEST_FORKSERVER,
            output=output,
        )
    process.wait_ready(timeout=60)
    yield process
    assert process.stop(timeout=10) == 0


@pytest.fixture(scope="module")
def dispatcher(forkserver: ForkserverProcess) -> ForkserverDispatcher:
    return ForkserverDispatcher([forkserver.endpoint], [ACTION])


def _integration(integration_id: int) -> IntegrationSnapshot:
    return IntegrationSnapshot(
        id=integration_id,
        reference="ref",
        kind="google-ads",
        integration_id=None,
        auth_type="oauth2",
        config={},
        sensitive_config={},
    )


def _request(
    behaviour: str,
    *,
    request_id: str = "req-1",
    integrations: tuple[int, ...] = (),
    custom_oauth2: tuple[str, ...] = (),
    **inputs: Any,
) -> ActionRequest:
    # The test handlers read their behaviour from the job inputs, the one free-form part of a request.
    return build_contract_request(
        action=ACTION,
        request_id=request_id,
        team=TeamContext(team_id=7, organization_id="org-1", region="us"),
        args=PreviewResourceArgs(resource_name="test"),
        config=ResolvedConfig(
            source_type="Postgres",
            job_inputs={"behaviour": behaviour, **inputs},
            integrations=[_integration(integration_id) for integration_id in integrations],
            custom_oauth2_integrations=[CustomOAuth2Snapshot(id=row_id, config={}) for row_id in custom_oauth2],
        ),
    )


def _row(response: ActionResponse) -> dict[str, Any]:
    assert response.ok, response.error
    assert isinstance(response.result, PreviewResourceResult)
    return response.result.rows[0]


def _transport_error(response: ActionResponse) -> TransportError:
    assert isinstance(response.error, TransportError), response.error
    return response.error


def _run(dispatcher: Any, behaviour: str, *, seconds: float = 10, **inputs: Any) -> ActionResponse:
    return dispatcher.dispatch(_request(behaviour, **inputs), _deadline(seconds))


@contextmanager
def _call_in_flight(dispatcher: ForkserverDispatcher, tmp_path: Path) -> Iterator[int]:
    """A call whose child waits until the block ends. Yields the child's pid."""
    pid_file, release_file = tmp_path / "in-flight.pid", tmp_path / "in-flight.release"
    responses: list[ActionResponse] = []
    caller = threading.Thread(
        target=lambda: responses.append(
            _run(dispatcher, "wait", pid_file=str(pid_file), release_file=str(release_file))
        )
    )
    caller.start()
    try:
        wait_until(pid_file.exists, message="the call in flight never started")
        yield int(pid_file.read_text())
    finally:
        release_file.touch()
        caller.join(timeout=10)
    assert [response.ok for response in responses] == [True]


@pytest.mark.parametrize("behaviour", ["ok", "source_error", "token_refresh", "internal"])
def test_handler_results_map_as_inline(dispatcher: ForkserverDispatcher, behaviour: str) -> None:
    # The call sends the integration that `token_refresh` names.
    isolated = _run(dispatcher, behaviour, integrations=(5,))
    inline = _run(InlineDispatcher(HANDLERS), behaviour, integrations=(5,))

    assert (isolated.ok, isolated.error) == (inline.ok, inline.error)
    if behaviour == "ok":
        assert _row(isolated) != _row(inline), "the handler ran in the test process"


@pytest.mark.parametrize(
    "behaviour, kind, message, reason",
    [
        ("allocate", TransportErrorKind.RESOURCE_LIMIT, "went over its memory limit", "resource_limit"),
        ("burn_cpu", TransportErrorKind.RESOURCE_LIMIT, "went over its CPU time limit", "resource_limit"),
        ("exit", TransportErrorKind.CHILD_CRASHED, "exit code 3", "child_crashed"),
        ("segfault", TransportErrorKind.CHILD_CRASHED, "signal SIGSEGV", "child_crashed"),
    ],
)
def test_child_failures_map_to_error_kinds(
    dispatcher: ForkserverDispatcher, behaviour: str, kind: TransportErrorKind, message: str, reason: str
) -> None:
    before = _exits(reason)

    response = _run(dispatcher, behaviour)

    error = _transport_error(response)
    assert (error.kind, error.retry_safe) == (kind, False)
    # A crash's signal or exit code is a diagnostic, so it is in the hidden `detail`.
    assert message in f"{error.message} {error.detail}"
    assert _exits(reason) == before + 1


def test_child_keeps_only_its_own_descriptors_and_no_credentials(
    dispatcher: ForkserverDispatcher, tmp_path: Path
) -> None:
    # Another call in flight gives the forkserver a second connection and a second status pipe to leak.
    with _call_in_flight(dispatcher, tmp_path):
        response = _run(dispatcher, "limits", seconds=4.5)

    limits = _row(response)
    assert limits["no_new_privs"] == "1"
    assert limits["dumpable"] == 0
    assert limits["core"] == [0, 0]
    assert limits["cpu"] == [6, 7]
    assert limits["open_files"] == [256, 256]
    assert limits["address_space"][0] > HEADROOM_BYTES
    assert [name for name in limits["environ_names"] if is_withheld_variable(name)] == []
    assert set(WITHHELD_ENV).isdisjoint(limits["environ_names"])
    assert "CONNECTOR_TEST_KEPT" in limits["environ_names"]
    descriptors = [target for fd, target in limits["open_fds"].items() if int(fd) > 2]
    # Its own connection and its own status pipe.
    assert sorted(target.split(":")[0] for target in descriptors if ":" in target) == ["pipe", "socket"]


@pytest.mark.parametrize(
    "named, integrations, custom_oauth2, allowed",
    [
        (5, (5,), (), True),
        (5, (4, 5), (CUSTOM_OAUTH2_ID,), True),
        (CUSTOM_OAUTH2_ID, (), (CUSTOM_OAUTH2_ID,), True),
        (5, (), (), False),
        (6, (5,), (), False),
        (CUSTOM_OAUTH2_ID, (5,), (), False),
        # An id of the other kind with the same text names another row.
        ("5", (5,), (), False),
        (5, (), ("5",), False),
    ],
    ids=[
        "sent integration",
        "one of several sent rows",
        "sent custom oauth2 row",
        "nothing sent",
        "another integration",
        "custom oauth2 row not sent",
        "str id for an integration",
        "int id for a custom oauth2 row",
    ],
)
def test_child_can_ask_to_refresh_only_an_integration_the_call_sent(
    dispatcher: ForkserverDispatcher,
    named: int | str,
    integrations: tuple[int, ...],
    custom_oauth2: tuple[str, ...],
    allowed: bool,
) -> None:
    response = _run(
        dispatcher, "token_refresh", integration_id=named, integrations=integrations, custom_oauth2=custom_oauth2
    )

    if allowed:
        assert response.error == TokenRefreshError(integration_id=named)
    else:
        error = _transport_error(response)
        assert (error.kind, error.retry_safe) == (TransportErrorKind.INTERNAL, False)


def test_descendant_that_floods_the_status_pipe_does_not_stall_the_forkserver(
    dispatcher: ForkserverDispatcher,
) -> None:
    assert _row(_run(dispatcher, "spam_status")) == {"spamming": True}

    started = time.monotonic()
    assert _run(dispatcher, "ok", seconds=5).ok
    assert time.monotonic() - started < 5


def test_call_scratch_directory_is_removed_after_the_call(dispatcher: ForkserverDispatcher) -> None:
    row = _row(_run(dispatcher, "scratch"))

    scratch_dir = Path(row["scratch_dir"])
    assert scratch_dir.name.startswith("connector-gateway-call-")
    assert Path(row["file"]).parent == scratch_dir
    wait_until(lambda: not scratch_dir.exists(), message="the scratch directory outlived the call")


@pytest.mark.parametrize(
    "name, withheld",
    [
        ("CONNECTOR_GATEWAY_JWT_SECRETS", True),
        ("connector_gateway_flight_port", True),
        ("PGPASSWORD", True),
        ("PGHOST", True),
        ("PGSERVICE", True),
        ("PERSONS_DB_WRITER_URL", True),
        ("PRODUCT_DB_URL", True),
        ("DATABASE_URL", True),
        ("REDIS_URL", True),
        ("KAFKA_HOSTS", True),
        ("CLICKHOUSE_PASSWORD", True),
        ("SECRET_KEY", True),
        ("AWS_SECRET_ACCESS_KEY", True),
        ("OBJECT_STORAGE_ACCESS_KEY_ID", True),
        ("GITHUB_TOKEN", True),
        ("SENTRY_DSN", True),
        ("TEMPORAL_HOST", True),
        ("PERSONHOG_ADDR", True),
        ("CELERY_BROKER_URL", True),
        ("PATH", False),
        ("HOME", False),
        ("PYTHONPATH", False),
        ("DJANGO_SETTINGS_MODULE", False),
        ("OPENBLAS_NUM_THREADS", False),
        ("CONNECTOR_TEST_KEPT", False),
    ],
)
def test_withheld_variables(name: str, withheld: bool) -> None:
    assert is_withheld_variable(name) is withheld


@pytest.mark.parametrize(
    "exit_code, reason, detail",
    [
        (-signal.SIGSEGV, ExitReason.CHILD_CRASHED, "signal SIGSEGV"),
        (-signal.SIGXCPU, ExitReason.RESOURCE_LIMIT, "CPU time limit"),
        (-signal.SIGKILL, ExitReason.RESOURCE_LIMIT, "CPU time or memory limit"),
        # Real-time signals have no name.
        (-(signal.SIGRTMIN + 2), ExitReason.CHILD_CRASHED, f"signal {signal.SIGRTMIN + 2}"),
        (3, ExitReason.CHILD_CRASHED, "exit code 3"),
    ],
)
def test_exit_reason(exit_code: int, reason: ExitReason, detail: str) -> None:
    assert exit_reason(exit_code) == (reason, detail)


def test_refusal_from_a_child_is_not_retryable(dispatcher: ForkserverDispatcher) -> None:
    response = _run(dispatcher, "forge_refusal")

    error = _transport_error(response)
    assert (error.kind, error.retry_safe) == (TransportErrorKind.INTERNAL, False)


def test_child_keeps_the_callers_deadline(dispatcher: ForkserverDispatcher) -> None:
    deadline = _deadline(10)

    response = dispatcher.dispatch(_request("deadline"), deadline)

    assert _row(response)["expires_at"] == deadline.expires_at


def test_call_past_its_deadline_never_starts_a_child(dispatcher: ForkserverDispatcher, tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    before = _exits("timeout")
    request = _request("wait", pid_file=str(pid_file))

    response = dispatcher.dispatch(request, Deadline(expires_at=time.monotonic() - 1, is_cancelled=lambda: False))

    assert _transport_error(response).kind == TransportErrorKind.TIMEOUT
    assert not pid_file.exists()
    assert _exits("timeout") == before


@pytest.mark.parametrize("behaviour", ["wait", "claim_done"], ids=["waits", "claims to be done and waits"])
def test_child_past_its_deadline_is_killed(dispatcher: ForkserverDispatcher, tmp_path: Path, behaviour: str) -> None:
    pid_file = tmp_path / "pid"
    before = _exits("timeout")
    started = time.monotonic()

    response = _run(dispatcher, behaviour, seconds=0.5, pid_file=str(pid_file))

    assert time.monotonic() - started < 3
    assert _transport_error(response).kind == TransportErrorKind.TIMEOUT
    assert _exits("timeout") == before + 1
    assert _gone(int(pid_file.read_text()))


def test_cancelled_call_returns_after_its_child_is_gone(dispatcher: ForkserverDispatcher, tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    before = _exits("cancelled")
    request = _request("wait", pid_file=str(pid_file))

    # The caller goes away once the child runs.
    response = dispatcher.dispatch(request, _deadline(30, is_cancelled=pid_file.exists))

    assert _transport_error(response).kind == TransportErrorKind.TIMEOUT
    assert _exits("cancelled") == before + 1
    # The call held its slot until the forkserver reaped the child.
    assert _gone(int(pid_file.read_text()))


def test_descendant_in_a_new_session_is_killed(dispatcher: ForkserverDispatcher, tmp_path: Path) -> None:
    pid_file = tmp_path / "orphan.pid"

    response = _run(dispatcher, "orphan", pid_file=str(pid_file))

    assert response.ok, response.error
    # The forkserver can kill the orphan before it writes its pid file, so the handler returns the pid.
    orphan = _row(response)["orphan"]
    wait_until(lambda: _gone(orphan), message=f"orphan {orphan} is still alive")


def test_child_log_lines_reach_the_log_with_the_request_id(
    dispatcher: ForkserverDispatcher, forkserver_log: Path
) -> None:
    request = _request("log", request_id="req-logs")

    assert dispatcher.dispatch(request, _deadline(10)).ok

    lines = forkserver_log.read_text().splitlines()
    assert [line for line in lines if "connector_gateway_test_structlog" in line and "req-logs" in line]


def test_forkserver_refuses_a_connection_from_another_process(forkserver: ForkserverProcess) -> None:
    script = (
        "import socket, sys\n"
        "from worker.framing import encode_message\n"
        "sock = socket.socket(socket.AF_UNIX)\n"
        "sock.connect(sys.argv[1])\n"
        "sock.sendall(encode_message({'op': 'describe'}))\n"
        "try:\n"
        "    print(repr(sock.recv(1024)))\n"
        "except ConnectionResetError:\n"
        "    print(repr(b''))\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(WORKER_ROOT), str(REPO_ROOT)])}

    completed = subprocess.run(
        [sys.executable, "-c", script, forkserver.config.socket_path],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert completed.stdout.strip() == "b''", completed.stderr[-2000:]


def test_forkserver_at_its_child_limit_bounces_as_busy(tmp_path: Path) -> None:
    process = ForkserverProcess.launch(
        ForkserverConfig(socket_path=str(tmp_path / "forkserver.sock"), load_sources=False, max_children=1),
        module=TEST_FORKSERVER,
    )
    try:
        process.wait_ready(timeout=60)
        dispatcher = ForkserverDispatcher([process.endpoint], [ACTION])
        with _call_in_flight(dispatcher, tmp_path):
            with pytest.raises(CallBounced) as bounced:
                _run(dispatcher, "ok")
    finally:
        process.stop(timeout=10)

    assert bounced.value.detail.startswith("busy: ")
    assert bounced.value.marker == b"connector-gateway-refused:busy"


def _fake_forkserver(socket_path: Path, reason: ExitReason) -> None:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    listener.listen(1)

    def answer() -> None:
        with listener, listener.accept()[0] as connection:
            connection.recv(MAX_HEADER_BYTES)
            # A dispatcher that refuses this peer closes the socket before the answer arrives.
            with suppress(OSError):
                connection.sendall(encode_message({"event": EVENT_EXIT, "reason": str(reason), "detail": "EAGAIN"}))

    threading.Thread(target=answer, daemon=True).start()


@pytest.mark.parametrize(
    "reason, pid_offset, detail",
    [
        (ExitReason.DRAINING, 0, "draining: the forkserver is shutting down"),
        (ExitReason.FORK_FAILED, 0, "internal: the worker could not start a process for the call: EAGAIN"),
        (None, 0, "internal: the worker could not reach its forkserver"),
        (ExitReason.DRAINING, 1, "internal: another process listens on the forkserver socket"),
    ],
    ids=["forkserver draining", "fork failed", "forkserver unreachable", "another process on the socket"],
)
def test_call_that_no_child_started_bounces(
    tmp_path: Path, reason: ExitReason | None, pid_offset: int, detail: str
) -> None:
    socket_path = tmp_path / "forkserver.sock"
    if reason is not None:
        _fake_forkserver(socket_path, reason)
    endpoint = ForkserverEndpoint(socket_path=str(socket_path), pid=os.getpid() + pid_offset)

    with pytest.raises(CallBounced) as bounced:
        _run(ForkserverDispatcher([endpoint], [ACTION]), "ok")

    assert bounced.value.detail.startswith(detail)
    assert bounced.value.marker == b"connector-gateway-refused:" + detail.split(":")[0].encode()


def test_forkserver_with_a_thread_refuses_to_start(tmp_path: Path) -> None:
    process = ForkserverProcess.launch(
        ForkserverConfig(
            socket_path=str(tmp_path / "forkserver.sock"),
            load_sources=False,
        ),
        module="worker.tests.threaded_handlers",
    )

    with pytest.raises(StartupError):
        process.wait_ready(timeout=60)
    assert not process.alive()


def test_full_bootstrap_has_one_thread_and_children_cannot_use_the_orm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in TEST_ONLY_ENV:
        monkeypatch.delenv(name, raising=False)
    log = tmp_path / "output.log"
    # Django, every source and the default warm-ups load, so a thread from any of them fails startup.
    with log.open("wb") as output:
        process = ForkserverProcess.launch(
            ForkserverConfig(socket_path=str(tmp_path / "forkserver.sock"), warmups=("http", "postgres")),
            module=TEST_FORKSERVER,
            output=output,
        )
    try:
        process.wait_ready(timeout=300)
        dispatcher = ForkserverDispatcher([process.endpoint], [ACTION])
        response = _run(dispatcher, "orm")
        logged = dispatcher.dispatch(_request("log", request_id="req-logs"), _deadline(10))
    finally:
        process.stop(timeout=10)

    # An unclassified exception in a handler is a `SourceError` with code `unexpected` and the exception type.
    assert isinstance(response.error, SourceError)
    assert (response.error.code, response.error.exception_type) == (SourceErrorCode.UNEXPECTED, "ImproperlyConfigured")
    # The worker's logging config: both structlog and stdlib lines carry the request id.
    assert logged.ok, logged.error
    lines = [line for line in log.read_text().splitlines() if "req-logs" in line]
    assert any("connector_gateway_test_structlog" in line for line in lines), lines
    assert any("connector_gateway_test_stdlib" in line for line in lines), lines


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _readiness(port: int) -> int:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/_readiness", timeout=1) as reply:
            return reply.status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return 0


def _call(client: flight.FlightClient, behaviour: str, **inputs: Any) -> ActionResponse:
    request = _request(behaviour, **inputs)
    body = encode_request(request)
    headers = call_headers(request, body)
    # pyarrow-stubs types headers as str pairs, but pyarrow requires bytes.
    encoded = [(name.encode(), value.encode()) for name, value in headers.items()]
    options = flight.FlightCallOptions(headers=encoded)  # type: ignore[arg-type]
    results = list(client.do_action(flight.Action(str(request.action), body), options=options))
    return decode_response(results[0].body.to_pybytes())


def test_sigterm_drains_the_call_in_flight_and_exits_zero(tmp_path: Path) -> None:
    flight_port, http_port = _free_port(), _free_port()
    env = {name: value for name, value in os.environ.items() if name not in TEST_ONLY_ENV}
    env.update(
        {
            "PYTHONPATH": os.pathsep.join([str(WORKER_ROOT), str(REPO_ROOT)]),
            "CONNECTOR_GATEWAY_JWT_SECRETS": JWT_KEY,
            "CONNECTOR_GATEWAY_FLIGHT_HOST": "127.0.0.1",
            "CONNECTOR_GATEWAY_FLIGHT_PORT": str(flight_port),
            "CONNECTOR_GATEWAY_HTTP_HOST": "127.0.0.1",
            "CONNECTOR_GATEWAY_HTTP_PORT": str(http_port),
            "CONNECTOR_GATEWAY_LOAD_SOURCES": "false",
            "CONNECTOR_GATEWAY_WARMUPS": "",
            "CONNECTOR_GATEWAY_DRAIN_SECONDS": "20",
        }
    )
    worker = subprocess.Popen([sys.executable, "-m", "worker.tests.server_entry"], env=env, cwd=REPO_ROOT)
    client = flight.FlightClient(f"grpc://127.0.0.1:{flight_port}")
    in_flight: list[ActionResponse] = []
    pid_file, release_file = tmp_path / "pid", tmp_path / "release"
    caller = threading.Thread(
        target=lambda: in_flight.append(_call(client, "wait", pid_file=str(pid_file), release_file=str(release_file)))
    )
    try:
        wait_until(lambda: _readiness(http_port) == 200, timeout=60, message="the worker never became ready")
        caller.start()
        wait_until(pid_file.exists, message="the call never started")

        worker.send_signal(signal.SIGTERM)
        wait_until(lambda: _readiness(http_port) == 503, message="the worker never started to drain")
        with pytest.raises(flight.FlightUnavailableError, match="^draining: ") as refused:
            _call(client, "ok")
        release_file.touch()
        caller.join(timeout=10)
        exit_code = worker.wait(timeout=30)
    finally:
        client.close()
        if worker.poll() is None:
            worker.kill()

    assert [_row(response) for response in in_flight] == [{"released": True}]
    assert exit_code == 0
    assert refused.value.extra_info == b"connector-gateway-refused:draining"
