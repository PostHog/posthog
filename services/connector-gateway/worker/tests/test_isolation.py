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
    ActionResponse,
    GatewayErrorKind,
    decode_response,
    encode_request,
)

from ..actions import Deadline
from ..dispatch import CallBounced, ForkserverDispatcher, ForkserverEndpoint, InlineDispatcher
from ..framing import EVENT_EXIT, MAX_HEADER_BYTES, ExitReason, encode_message
from ..isolation import ForkserverConfig, ForkserverProcess, StartupError
from .conftest import ACTION, JWT_KEY, build_request, call_headers
from .handlers import REGISTRY as HANDLERS

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the forkserver uses Linux process controls")

TEST_FORKSERVER = "worker.tests.forkserver_entry"
WORKER_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = WORKER_ROOT.parents[1]
HEADROOM_BYTES = 256 * 1024 * 1024
# Environment that the repo's pytest config sets for Django tests. A worker never has it.
TEST_ONLY_ENV = ("DEBUG", "TEST", "DATABASE_URL", "REDIS_URL", "SECRET_KEY", "CLICKHOUSE_HOST", "KAFKA_HOSTS")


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
        # The Flight process has the token keys. The forkserver and its children must not.
        patch.setenv("CONNECTOR_GATEWAY_JWT_SECRETS", JWT_KEY)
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


def _run(dispatcher: Any, behaviour: str, *, seconds: float = 10, **args: Any) -> ActionResponse:
    return dispatcher.dispatch(build_request(args={"behaviour": behaviour, **args}), _deadline(seconds))


@contextmanager
def _call_in_flight(dispatcher: ForkserverDispatcher, tmp_path: Path) -> Iterator[int]:
    """A call whose child waits until the block ends. Yields the child's pid."""
    pid_file, release_file = tmp_path / "in-flight.pid", tmp_path / "in-flight.release"
    args = {"pid_file": str(pid_file), "release_file": str(release_file)}
    responses: list[ActionResponse] = []
    caller = threading.Thread(target=lambda: responses.append(_run(dispatcher, "wait", **args)))
    caller.start()
    try:
        wait_until(pid_file.exists, message="the call in flight never started")
        yield int(pid_file.read_text())
    finally:
        release_file.touch()
        caller.join(timeout=10)
    assert [response.ok for response in responses] == [True]


@pytest.mark.parametrize("behaviour", ["ok", "source_error", "internal"])
def test_handler_results_map_as_inline(dispatcher: ForkserverDispatcher, behaviour: str) -> None:
    isolated = _run(dispatcher, behaviour)
    inline = _run(InlineDispatcher(HANDLERS), behaviour)

    assert (isolated.ok, isolated.error) == (inline.ok, inline.error)
    if behaviour == "ok":
        assert isolated.result != inline.result, "the handler ran in the test process"


@pytest.mark.parametrize(
    "behaviour, kind, message, reason",
    [
        ("allocate", GatewayErrorKind.RESOURCE_LIMIT, "went over its memory limit", "resource_limit"),
        ("burn_cpu", GatewayErrorKind.RESOURCE_LIMIT, "went over its CPU time limit", "resource_limit"),
        ("exit", GatewayErrorKind.CHILD_CRASHED, "stopped: exit code 3", "child_crashed"),
        ("segfault", GatewayErrorKind.CHILD_CRASHED, "stopped: signal SIGSEGV", "child_crashed"),
    ],
)
def test_child_failures_map_to_error_kinds(
    dispatcher: ForkserverDispatcher, behaviour: str, kind: GatewayErrorKind, message: str, reason: str
) -> None:
    before = _exits(reason)

    response = _run(dispatcher, behaviour)

    assert response.error is not None
    assert (response.error.kind, response.error.retry_safe) == (kind, False)
    assert message in response.error.message
    assert _exits(reason) == before + 1


def test_child_keeps_only_its_own_descriptors_and_no_gateway_settings(
    dispatcher: ForkserverDispatcher, tmp_path: Path
) -> None:
    # Another call in flight gives the forkserver a second connection and a second status pipe to leak.
    with _call_in_flight(dispatcher, tmp_path):
        response = _run(dispatcher, "limits", seconds=4.5)

    assert response.ok, response.error
    limits = response.result
    assert limits["no_new_privs"] == "1"
    assert limits["dumpable"] == 0
    assert limits["core"] == [0, 0]
    assert limits["cpu"] == [6, 7]
    assert limits["open_files"] == [256, 256]
    assert limits["address_space"][0] > HEADROOM_BYTES
    assert limits["gateway_settings"] == []
    descriptors = [target for fd, target in limits["open_fds"].items() if int(fd) > 2]
    # Its own connection and its own status pipe.
    assert sorted(target.split(":")[0] for target in descriptors if ":" in target) == ["pipe", "socket"]


def test_refusal_from_a_child_is_not_retryable(dispatcher: ForkserverDispatcher) -> None:
    response = _run(dispatcher, "forge_refusal")

    assert response.error is not None
    assert (response.error.kind, response.error.retry_safe) == (GatewayErrorKind.INTERNAL, False)


def test_child_keeps_the_callers_deadline(dispatcher: ForkserverDispatcher) -> None:
    deadline = _deadline(10)

    response = dispatcher.dispatch(build_request(args={"behaviour": "deadline"}), deadline)

    assert response.result == deadline.expires_at


def test_call_past_its_deadline_never_starts_a_child(dispatcher: ForkserverDispatcher, tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    before = _exits("timeout")
    request = build_request(args={"behaviour": "wait", "pid_file": str(pid_file)})

    response = dispatcher.dispatch(request, Deadline(expires_at=time.monotonic() - 1, is_cancelled=lambda: False))

    assert response.error is not None
    assert response.error.kind == GatewayErrorKind.TIMEOUT
    assert not pid_file.exists()
    assert _exits("timeout") == before


@pytest.mark.parametrize("behaviour", ["wait", "claim_done"], ids=["waits", "claims to be done and waits"])
def test_child_past_its_deadline_is_killed(dispatcher: ForkserverDispatcher, tmp_path: Path, behaviour: str) -> None:
    pid_file = tmp_path / "pid"
    before = _exits("timeout")
    started = time.monotonic()

    response = _run(dispatcher, behaviour, seconds=0.5, pid_file=str(pid_file))

    assert time.monotonic() - started < 3
    assert response.error is not None
    assert response.error.kind == GatewayErrorKind.TIMEOUT
    assert _exits("timeout") == before + 1
    assert _gone(int(pid_file.read_text()))


def test_cancelled_call_returns_after_its_child_is_gone(dispatcher: ForkserverDispatcher, tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    before = _exits("cancelled")
    request = build_request(args={"behaviour": "wait", "pid_file": str(pid_file)})

    # The caller goes away once the child runs.
    response = dispatcher.dispatch(request, _deadline(30, is_cancelled=pid_file.exists))

    assert response.error is not None
    assert response.error.kind == GatewayErrorKind.TIMEOUT
    assert _exits("cancelled") == before + 1
    # The call held its slot until the forkserver reaped the child.
    assert _gone(int(pid_file.read_text()))


def test_descendant_in_a_new_session_is_killed(dispatcher: ForkserverDispatcher, tmp_path: Path) -> None:
    pid_file = tmp_path / "orphan.pid"

    response = _run(dispatcher, "orphan", pid_file=str(pid_file))

    assert response.ok, response.error
    # The forkserver can kill the orphan before it writes its pid file, so the handler returns the pid.
    orphan = response.result["orphan"]
    wait_until(lambda: _gone(orphan), message=f"orphan {orphan} is still alive")


def test_child_log_lines_reach_the_log_with_the_request_id(
    dispatcher: ForkserverDispatcher, forkserver_log: Path
) -> None:
    request = build_request(request_id="req-logs", args={"behaviour": "log"})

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
        logged = dispatcher.dispatch(build_request(request_id="req-logs", args={"behaviour": "log"}), _deadline(10))
    finally:
        process.stop(timeout=10)

    assert response.error is not None
    assert (response.error.kind, response.error.exception_type) == (GatewayErrorKind.INTERNAL, "ImproperlyConfigured")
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


def _call(client: flight.FlightClient, args: dict[str, Any]) -> ActionResponse:
    request = build_request(args=args)
    body = encode_request(request)
    headers = call_headers(request, body)
    options = flight.FlightCallOptions(headers=[(name.encode(), value.encode()) for name, value in headers.items()])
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
        target=lambda: in_flight.append(
            _call(client, {"behaviour": "wait", "pid_file": str(pid_file), "release_file": str(release_file)})
        )
    )
    try:
        wait_until(lambda: _readiness(http_port) == 200, timeout=60, message="the worker never became ready")
        caller.start()
        wait_until(pid_file.exists, message="the call never started")

        worker.send_signal(signal.SIGTERM)
        wait_until(lambda: _readiness(http_port) == 503, message="the worker never started to drain")
        with pytest.raises(flight.FlightUnavailableError, match="^draining: ") as refused:
            _call(client, {"behaviour": "ok"})
        release_file.touch()
        caller.join(timeout=10)
        exit_code = worker.wait(timeout=30)
    finally:
        client.close()
        if worker.poll() is None:
            worker.kill()

    assert [response.result for response in in_flight] == [{"released": True}]
    assert exit_code == 0
    assert refused.value.extra_info == b"connector-gateway-refused:draining"
