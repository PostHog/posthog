"""The forkserver: a single-threaded process that runs each connector call in its own child process.

The Flight process starts one or more forkservers with `ForkserverProcess`. A forkserver sets up Django with
the worker settings, imports every source and the handler registry, then serves calls on a unix socket. For
each call it forks a child. The child applies its resource limits, runs the handler and writes the response to
a pipe. The forkserver answers as soon as the response is complete. It kills a child at the call's deadline, or
when the caller closes its socket, and it reaps children when SIGCHLD arrives.

A fork copies only the thread that calls it, so a lock that another thread holds stays locked in the child
forever. The forkserver refuses to start when it has more than one thread.

Linux only. Run it with `python -m worker.isolation <config JSON>`.
"""

import gc
import os
import sys
import json
import math
import time
import ctypes
import select
import signal
import socket
import resource
import selectors
import traceback
import subprocess
import faulthandler
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, NoReturn

import structlog

from products.warehouse_sources.backend.facade.connector_gateway import (
    MAX_REQUEST_BYTES,
    GatewayErrorKind,
    decode_request,
)

from .actions import ActionRegistry, Deadline
from .dispatch import DJANGO_SETTINGS_MODULE, encode_or_internal, error_response, run_handler
from .framing import (
    EVENT_EXIT,
    EVENT_FORKED,
    OP_DESCRIBE,
    OP_RUN,
    ExitReason,
    FramingError,
    Message,
    MessageReader,
    encode_message,
)

logger = structlog.get_logger(__name__)

FORKSERVER_MODULE = "worker.isolation"
DEFAULT_MEMORY_HEADROOM_BYTES = 1024**3
DEFAULT_OPEN_FILES = 256
STARTUP_TIMEOUT_SECONDS = 300.0

# Each of these stops a library from starting a thread when it is imported.
FORKSERVER_ENVIRONMENT: Mapping[str, str] = {
    "OPENBLAS_NUM_THREADS": "1",
    # The jemalloc builds in polars and in pyarrow.
    "_RJEM_MALLOC_CONF": "background_thread:false",
    "JE_ARROW_MALLOC_CONF": "background_thread:false",
    "SNOWFLAKE_DISABLE_MINICORE": "1",
    # The posthoganalytics client starts consumer threads, and restarts them in each child after a fork.
    "OPT_OUT_CAPTURE": "1",
    "DJANGO_SETTINGS_MODULE": DJANGO_SETTINGS_MODULE,
}

_WORKER_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = _WORKER_ROOT.parents[1]

_PR_SET_PDEATHSIG = 1
_PR_SET_CHILD_SUBREAPER = 36
_PR_SET_NO_NEW_PRIVS = 38
_libc = ctypes.CDLL(None, use_errno=True)

_READ_BYTES = 256 * 1024
_SEND_TIMEOUT_SECONDS = 5.0
_STDERR_TAIL_BYTES = 4096
_EXIT_FAILED = 70
_EXIT_OUT_OF_MEMORY = 71


class StartupError(RuntimeError):
    pass


@dataclass(frozen=True, kw_only=True, slots=True)
class ForkserverConfig:
    socket_path: str
    # Set up Django and import every source before the first fork, so that no child pays for it.
    load_sources: bool = True
    # Names in `WARMUPS`. Each runs once before the first fork, so that children start with warm libraries.
    warmups: tuple[str, ...] = ()
    # A child can map this much virtual memory above what the forkserver had mapped at the fork.
    memory_headroom_bytes: int = DEFAULT_MEMORY_HEADROOM_BYTES
    open_files: int = DEFAULT_OPEN_FILES
    # The write end of a pipe. The forkserver writes one line to it when it takes calls.
    ready_fd: int | None = None

    def __post_init__(self) -> None:
        unknown = sorted(set(self.warmups) - set(WARMUPS))
        if unknown:
            raise ValueError(f"unknown warm-ups {unknown}, the known ones are {sorted(WARMUPS)}")
        if self.memory_headroom_bytes <= 0 or self.open_files <= 0:
            raise ValueError("memory_headroom_bytes and open_files must be positive")

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, data: str) -> "ForkserverConfig":
        values = json.loads(data)
        return cls(**{**values, "warmups": tuple(values["warmups"])})


def _warm_http() -> None:
    import requests  # noqa: PLC0415 - only the forkserver warms up

    with requests.Session() as session:
        # Proxy variables would send the request off the machine.
        session.trust_env = False
        try:
            session.get("http://127.0.0.1:1/", timeout=1)
        except requests.RequestException:
            pass


def _warm_postgres() -> None:
    import psycopg  # noqa: PLC0415 - only the forkserver warms up

    try:
        psycopg.connect("host=/nonexistent-connector-gateway dbname=warmup user=warmup connect_timeout=1")
    except psycopg.Error:
        pass


# Each warm-up runs the first-call path of a client library (lazy imports, library setup) without network:
# the requests go to a closed local port or a unix socket that does not exist.
WARMUPS: Mapping[str, Callable[[], None]] = {"http": _warm_http, "postgres": _warm_postgres}


def thread_names() -> list[str]:
    names = []
    for task in os.listdir("/proc/self/task"):
        try:
            names.append(Path(f"/proc/self/task/{task}/comm").read_text().strip())
        except FileNotFoundError:
            continue
    return names


def load_actions_registry() -> ActionRegistry:
    from .actions import REGISTRY  # noqa: PLC0415 - handler modules can need Django, which loads first

    return REGISTRY


def bootstrap(config: ForkserverConfig, load_registry: Callable[[], ActionRegistry]) -> ActionRegistry:
    faulthandler.enable()
    if config.load_sources:
        _load_sources()
    registry = load_registry()
    for name in config.warmups:
        WARMUPS[name]()
    gc.collect()
    # Objects that exist now move to a generation that the collector never scans, so a collection in a child
    # does not write to their pages and copy them.
    gc.freeze()
    threads = thread_names()
    if len(threads) != 1:
        raise StartupError(f"the forkserver must have 1 thread before it forks, it has {len(threads)}: {threads}")
    return registry


def _load_sources() -> None:
    import django  # noqa: PLC0415 - only the forkserver sets up Django

    # clickhouse_connect imports polars when polars is installed, and that import starts a thread. Nothing the
    # worker runs uses clickhouse_connect's polars support, so clickhouse_connect loads with polars hidden.
    hide_polars = "polars" not in sys.modules
    if hide_polars:
        sys.modules["polars"] = None  # type: ignore[assignment]
    try:
        import clickhouse_connect.driver.options  # noqa: F401, PLC0415
    finally:
        if hide_polars:
            del sys.modules["polars"]

    django.setup()

    from products.warehouse_sources.backend.facade.source_management import (  # noqa: PLC0415 - needs Django
        load_all_sources_or_raise,
    )

    load_all_sources_or_raise()


@dataclass(frozen=False, kw_only=True, slots=True)
class _Child:
    pid: int
    connection: "_Connection"
    action: str
    request_id: str | None
    expires_at: float
    result_fd: int | None
    stderr_fd: int | None
    result: MessageReader = field(default_factory=MessageReader)
    stderr: bytearray = field(default_factory=bytearray)
    answered: bool = False


@dataclass(frozen=False, kw_only=True, slots=True)
class _Connection:
    sock: socket.socket
    reader: MessageReader
    child: _Child | None = None


class Forkserver:
    def __init__(self, *, registry: ActionRegistry, listener: socket.socket, config: ForkserverConfig) -> None:
        self._registry = registry
        self._listener: socket.socket | None = listener
        self._config = config
        self._selector = selectors.DefaultSelector()
        self._connections: dict[int, _Connection] = {}
        self._children: dict[int, _Child] = {}
        self._draining = False
        self._wakeup_read, self._wakeup_write = os.pipe()
        os.set_blocking(self._wakeup_read, False)
        os.set_blocking(self._wakeup_write, False)

    def serve(self) -> None:
        # A signal writes to the wakeup pipe, so `select` returns at once and the loop sees the signal.
        signal.set_wakeup_fd(self._wakeup_write)
        signal.signal(signal.SIGCHLD, lambda *_: None)
        signal.signal(signal.SIGTERM, self._on_sigterm)
        # The Flight process decides when to stop. Ctrl-C in a terminal reaches it too.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        assert self._listener is not None
        self._listener.setblocking(False)
        self._selector.register(self._listener, selectors.EVENT_READ, self._accept)
        self._selector.register(self._wakeup_read, selectors.EVENT_READ, self._on_wakeup)
        while True:
            if self._draining and self._listener is not None:
                self._stop_listening()
            if self._draining and not self._children and not self._connections:
                return
            for key, _ in self._selector.select(self._select_timeout()):
                key.data()
            self._reap()
            self._expire()

    def _on_sigterm(self, signum: int, frame: object) -> None:
        self._draining = True

    def _on_wakeup(self) -> None:
        try:
            while os.read(self._wakeup_read, 512):
                pass
        except BlockingIOError:
            pass

    def _stop_listening(self) -> None:
        assert self._listener is not None
        self._selector.unregister(self._listener)
        self._listener.close()
        self._listener = None

    def _select_timeout(self) -> float | None:
        deadlines = [child.expires_at for child in self._children.values() if not child.answered]
        if not deadlines:
            return None
        return max(0.0, min(deadlines) - time.monotonic())

    def _accept(self) -> None:
        assert self._listener is not None
        try:
            sock, _ = self._listener.accept()
        except BlockingIOError:
            return
        # Reads happen only when the selector reports data. The timeout bounds a send to a caller that stopped reading.
        sock.settimeout(_SEND_TIMEOUT_SECONDS)
        connection = _Connection(sock=sock, reader=MessageReader(max_body_bytes=MAX_REQUEST_BYTES))
        self._connections[sock.fileno()] = connection
        self._selector.register(sock, selectors.EVENT_READ, partial(self._on_connection, connection))

    def _on_connection(self, connection: _Connection) -> None:
        try:
            data = connection.sock.recv(_READ_BYTES)
        except OSError:
            data = b""
        if not data:
            # The caller went away, so nothing reads the result. Kill the child that runs for it.
            child = connection.child
            if child is not None and not child.answered:
                child.answered = True
                _kill(child.pid)
                logger.info("connector_gateway_child_cancelled", action=child.action, request_id=child.request_id)
            self._close_connection(connection)
            return
        if connection.child is not None:
            return
        connection.reader.feed(data)
        try:
            message = connection.reader.next_message()
        except ValueError:
            self._close_connection(connection)
            return
        if message is None:
            return
        op = message.header.get("op")
        if op == OP_RUN:
            self._start_child(connection, message)
        elif op == OP_DESCRIBE:
            self._send(connection, {"actions": [str(action) for action in self._registry.actions()]})
            self._close_connection(connection)
        else:
            self._close_connection(connection)

    def _start_child(self, connection: _Connection, message: Message) -> None:
        if self._draining:
            self._answer(connection, ExitReason.DRAINING)
            return
        header = message.header
        timeout_seconds = float(header["timeout_seconds"])
        result_read, result_write = os.pipe()
        stderr_read, stderr_write = os.pipe()
        inherited = [*self._own_fds(), result_read, stderr_read]
        parent_pid = os.getpid()
        started = time.perf_counter()
        try:
            pid = os.fork()
        except OSError as error:
            for fd in (result_read, result_write, stderr_read, stderr_write):
                os.close(fd)
            self._answer(connection, ExitReason.FORK_FAILED, detail=error.strerror or type(error).__name__)
            return
        if pid == 0:
            _child_main(
                registry=self._registry,
                message=message,
                timeout_seconds=timeout_seconds,
                result_fd=result_write,
                stderr_fd=stderr_write,
                inherited_fds=inherited,
                parent_pid=parent_pid,
                config=self._config,
            )
        fork_seconds = time.perf_counter() - started
        os.close(result_write)
        os.close(stderr_write)
        # The child calls it too. The group must exist before the first kill, whichever process runs first.
        _set_process_group(pid)
        os.set_blocking(result_read, False)
        os.set_blocking(stderr_read, False)
        child = _Child(
            pid=pid,
            connection=connection,
            action=str(header.get("action", "")),
            request_id=header.get("request_id"),
            expires_at=time.monotonic() + timeout_seconds,
            result_fd=result_read,
            stderr_fd=stderr_read,
        )
        connection.child = child
        self._children[pid] = child
        self._selector.register(result_read, selectors.EVENT_READ, partial(self._on_result, child))
        self._selector.register(stderr_read, selectors.EVENT_READ, partial(self._on_stderr, child))
        self._send(connection, {"event": EVENT_FORKED, "pid": pid, "fork_seconds": fork_seconds})

    def _own_fds(self) -> list[int]:
        fds = [self._selector.fileno(), self._wakeup_read, self._wakeup_write]
        if self._listener is not None:
            fds.append(self._listener.fileno())
        fds.extend(self._connections)
        for child in self._children.values():
            fds.extend(fd for fd in (child.result_fd, child.stderr_fd) if fd is not None)
        return fds

    def _on_result(self, child: _Child) -> None:
        if child.result_fd is None:
            return
        try:
            data = os.read(child.result_fd, _READ_BYTES)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            # The reaper decides from the exit status once the child exits.
            child.result_fd = self._close_fd(child.result_fd)
            return
        child.result.feed(data)
        self._check_result(child)

    def _check_result(self, child: _Child) -> None:
        if child.answered:
            return
        try:
            message = child.result.next_message()
        except (FramingError, ValueError):
            _kill(child.pid)
            self._answer_child(child, ExitReason.CHILD_CRASHED, detail="it sent a result that does not decode")
            return
        if message is None:
            return
        reason = message.header.get("reason")
        if reason not in (ExitReason.OK, ExitReason.RESOURCE_LIMIT):
            reason = ExitReason.OK
        self._answer_child(child, ExitReason(reason), body=message.body)

    def _on_stderr(self, child: _Child) -> None:
        if child.stderr_fd is None:
            return
        try:
            data = os.read(child.stderr_fd, _READ_BYTES)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            child.stderr_fd = self._close_fd(child.stderr_fd)
            return
        child.stderr += data
        del child.stderr[:-_STDERR_TAIL_BYTES]

    def _reap(self) -> None:
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            if pid == 0:
                return
            # The forkserver is a subreaper, so orphaned grandchildren end up here too. They have no entry.
            child = self._children.pop(pid, None)
            if child is None:
                continue
            # A grandchild can outlive the child. The group id stays reserved while any member lives.
            _kill(pid)
            self._drain(child)
            if not child.answered:
                reason, detail = exit_reason(os.waitstatus_to_exitcode(status))
                self._answer_child(child, reason, detail=detail)
            child.result_fd = self._close_fd(child.result_fd)
            child.stderr_fd = self._close_fd(child.stderr_fd)

    def _drain(self, child: _Child) -> None:
        # The child exited, so all it wrote is in the pipes. A grandchild that holds a write end can keep a pipe
        # open, so the reads stop at the first empty read or at `BlockingIOError`.
        while child.result_fd is not None and not child.answered:
            try:
                data = os.read(child.result_fd, _READ_BYTES)
            except OSError:
                break
            if not data:
                break
            child.result.feed(data)
            self._check_result(child)
        while child.stderr_fd is not None:
            try:
                data = os.read(child.stderr_fd, _READ_BYTES)
            except OSError:
                break
            if not data:
                break
            child.stderr += data
            del child.stderr[:-_STDERR_TAIL_BYTES]

    def _expire(self) -> None:
        now = time.monotonic()
        for child in list(self._children.values()):
            if not child.answered and child.expires_at <= now:
                _kill(child.pid)
                self._answer_child(child, ExitReason.TIMEOUT)

    def _answer_child(self, child: _Child, reason: ExitReason, *, detail: str = "", body: bytes = b"") -> None:
        child.answered = True
        if reason in (ExitReason.CHILD_CRASHED, ExitReason.RESOURCE_LIMIT) and not body:
            # stderr holds a crash report (faulthandler, a traceback), never the request or the response.
            logger.warning(
                "connector_gateway_child_failed",
                action=child.action,
                request_id=child.request_id,
                reason=str(reason),
                detail=detail,
                stderr=bytes(child.stderr).decode("utf-8", errors="replace"),
            )
        if child.connection.sock.fileno() in self._connections:
            self._answer(child.connection, reason, detail=detail, body=body)

    def _answer(self, connection: _Connection, reason: ExitReason, *, detail: str = "", body: bytes = b"") -> None:
        self._send(connection, {"event": EVENT_EXIT, "reason": str(reason), "detail": detail}, body)
        self._close_connection(connection)

    def _send(self, connection: _Connection, header: dict[str, Any], body: bytes = b"") -> None:
        try:
            connection.sock.sendall(encode_message(header, body))
        except OSError:
            child = connection.child
            if child is not None and not child.answered:
                child.answered = True
                _kill(child.pid)
            self._close_connection(connection)

    def _close_connection(self, connection: _Connection) -> None:
        fd = connection.sock.fileno()
        if fd < 0 or self._connections.pop(fd, None) is None:
            return
        self._selector.unregister(connection.sock)
        connection.sock.close()

    def _close_fd(self, fd: int | None) -> None:
        """Close a child's pipe. Returns None, so a caller can clear the field in one line."""
        if fd is not None:
            self._selector.unregister(fd)
            os.close(fd)
        return None


def exit_reason(exit_code: int) -> tuple[ExitReason, str]:
    """Classify a child that exited without a complete result. `exit_code` is negative for a signal."""
    if exit_code < 0:
        sig = -exit_code
        if sig == signal.SIGXCPU:
            return ExitReason.RESOURCE_LIMIT, "CPU time limit"
        if sig == signal.SIGKILL:
            # The forkserver answered already when it sent the kill itself. Here the kernel sent it: the hard CPU
            # limit, or the out-of-memory killer of the pod's cgroup.
            return ExitReason.RESOURCE_LIMIT, "CPU time or memory limit"
        return ExitReason.CHILD_CRASHED, f"signal {signal.Signals(sig).name}"
    if exit_code == _EXIT_OUT_OF_MEMORY:
        return ExitReason.RESOURCE_LIMIT, "memory limit"
    if exit_code == 0:
        return ExitReason.CHILD_CRASHED, "it exited without a result"
    return ExitReason.CHILD_CRASHED, f"exit code {exit_code}"


def _kill(pid: int) -> None:
    """Kill the child and every process in its group. The forkserver makes the group right after the fork."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _set_process_group(pid: int) -> None:
    try:
        os.setpgid(pid, pid)
    except OSError:
        pass


def _prctl(option: int, value: int) -> None:
    if _libc.prctl(option, ctypes.c_ulong(value), 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def _mapped_bytes() -> int:
    pages = int(Path("/proc/self/statm").read_text().split()[0])
    return pages * resource.getpagesize()


def apply_child_limits(*, config: ForkserverConfig, timeout_seconds: float) -> None:
    # A child that the forkserver outlives gets SIGKILL from the kernel. `no_new_privs` makes setuid binaries
    # run without their privileges.
    _prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
    _prctl(_PR_SET_NO_NEW_PRIVS, 1)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # When the pod runs out of memory, the kernel kills a child, not the forkserver or the Flight process.
    Path("/proc/self/oom_score_adj").write_text("1000")
    # The child starts with all the forkserver mapped (Django, every source), so the limit is relative to it.
    address_space = _mapped_bytes() + config.memory_headroom_bytes
    resource.setrlimit(resource.RLIMIT_AS, (address_space, address_space))
    # CPU time grows faster than wall time only with several threads, so this stops parallel work that the
    # deadline alone would let run.
    cpu_seconds = math.ceil(timeout_seconds) + 1
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
    _, hard_files = resource.getrlimit(resource.RLIMIT_NOFILE)
    files = config.open_files if hard_files == resource.RLIM_INFINITY else min(config.open_files, hard_files)
    resource.setrlimit(resource.RLIMIT_NOFILE, (files, files))


def _child_main(
    *,
    registry: ActionRegistry,
    message: Message,
    timeout_seconds: float,
    result_fd: int,
    stderr_fd: int,
    inherited_fds: Sequence[int],
    parent_pid: int,
    config: ForkserverConfig,
) -> NoReturn:
    code = _EXIT_FAILED
    try:
        signal.set_wakeup_fd(-1)
        for signum in (signal.SIGCHLD, signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, signal.SIG_DFL)
        # The forkserver's sockets and pipes carry other calls. A child must not read or write them.
        for fd in inherited_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        os.dup2(stderr_fd, 2)
        os.close(stderr_fd)
        os.setpgid(0, 0)
        apply_child_limits(config=config, timeout_seconds=timeout_seconds)
        # The forkserver died before the death signal was set, so the kernel will not send it.
        if os.getppid() != parent_pid:
            os._exit(code)
        data = _run_child(registry, message, timeout_seconds)
        view = memoryview(data)
        while view:
            view = view[os.write(result_fd, view) :]
        code = 0
    except MemoryError:
        code = _EXIT_OUT_OF_MEMORY
    except BaseException:
        traceback.print_exc()
    finally:
        try:
            sys.stderr.flush()
        finally:
            # `os._exit` skips atexit handlers and finalizers, which belong to the forkserver.
            os._exit(code)


def _run_child(registry: ActionRegistry, message: Message, timeout_seconds: float) -> bytes:
    request = decode_request(message.body)
    handler = registry.get(request.action)
    if handler is None:
        response = error_response(
            GatewayErrorKind.BAD_REQUEST,
            f"the worker has no handler for {request.action}",
            retry_safe=True,
            expected=False,
            duration_ms=0,
        )
    else:
        # The forkserver kills the child when the caller goes away, so the child never sees a cancelled call.
        deadline = Deadline(expires_at=time.monotonic() + timeout_seconds, is_cancelled=lambda: False)
        response = run_handler(handler, request, deadline)
    data, response = encode_or_internal(response)
    over_limit = response.error is not None and response.error.kind == GatewayErrorKind.RESOURCE_LIMIT
    return encode_message({"reason": ExitReason.RESOURCE_LIMIT if over_limit else ExitReason.OK}, data)


class ForkserverProcess:
    """A forkserver as seen from the Flight process."""

    def __init__(self, *, config: ForkserverConfig, process: subprocess.Popen[bytes], ready_fd: int) -> None:
        self.config = config
        self._process = process
        self._ready_fd: int | None = ready_fd

    @classmethod
    def launch(cls, config: ForkserverConfig, *, module: str = FORKSERVER_MODULE) -> "ForkserverProcess":
        """Start `python -m <module>`. Call `wait_ready` before the first call. Tests pass a module with test handlers."""
        ready_read, ready_write = os.pipe()
        python_path = [str(_WORKER_ROOT), str(_REPO_ROOT), *filter(None, [os.environ.get("PYTHONPATH")])]
        env = {**os.environ, **FORKSERVER_ENVIRONMENT, "PYTHONPATH": os.pathsep.join(python_path)}
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", module, replace(config, ready_fd=ready_write).to_json()],
                env=env,
                stdin=subprocess.DEVNULL,
                pass_fds=(ready_write,),
            )
        except BaseException:
            os.close(ready_read)
            raise
        finally:
            os.close(ready_write)
        return cls(config=config, process=process, ready_fd=ready_read)

    @property
    def pid(self) -> int:
        return self._process.pid

    def wait_ready(self, timeout: float = STARTUP_TIMEOUT_SECONDS) -> None:
        assert self._ready_fd is not None
        try:
            readable, _, _ = select.select([self._ready_fd], [], [], timeout)
            line = os.read(self._ready_fd, 64) if readable else None
        finally:
            os.close(self._ready_fd)
            self._ready_fd = None
        if line is not None and line.startswith(b"ready"):
            return
        self._process.kill()
        code = self._process.wait()
        if line is None:
            raise StartupError(f"the forkserver did not start within {timeout} seconds")
        raise StartupError(f"the forkserver exited before it was ready, exit code {code}")

    def alive(self) -> bool:
        return self._process.poll() is None

    def describe(self, timeout: float = 5.0) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(self.config.socket_path)
            sock.sendall(encode_message({"op": OP_DESCRIBE}))
            reader = MessageReader()
            while (message := reader.next_message()) is None:
                chunk = sock.recv(_READ_BYTES)
                if not chunk:
                    raise StartupError("the forkserver closed the describe call")
                reader.feed(chunk)
        return message.header

    def stop(self, timeout: float) -> int:
        """Ask the forkserver to drain: it finishes the calls it runs, then exits. Kill it after `timeout`."""
        if self._process.poll() is None:
            self._process.send_signal(signal.SIGTERM)
        try:
            return self._process.wait(timeout)
        except subprocess.TimeoutExpired:
            self._process.kill()
            return self._process.wait()


def main(argv: Sequence[str], *, load_registry: Callable[[], ActionRegistry] = load_actions_registry) -> int:
    config = ForkserverConfig.from_json(argv[1])
    # The forkserver drains when the Flight process dies, and it reaps the grandchildren that children leave.
    _prctl(_PR_SET_PDEATHSIG, signal.SIGTERM)
    _prctl(_PR_SET_CHILD_SUBREAPER, 1)
    try:
        registry = bootstrap(config, load_registry)
    except StartupError as error:
        logger.exception("connector_gateway_forkserver_startup_failed", error=str(error))
        sys.stdout.flush()
        sys.stderr.flush()
        # The threads that failed the check can abort a normal interpreter shutdown.
        os._exit(2)
    Path(config.socket_path).unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(config.socket_path)
    listener.listen(128)
    if config.ready_fd is not None:
        os.write(config.ready_fd, b"ready\n")
        os.close(config.ready_fd)
    logger.info("connector_gateway_forkserver_started", pid=os.getpid(), actions=len(registry.actions()))
    Forkserver(registry=registry, listener=listener, config=config).serve()
    logger.info("connector_gateway_forkserver_stopped", pid=os.getpid())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
