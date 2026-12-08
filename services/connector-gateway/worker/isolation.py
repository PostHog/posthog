"""The forkserver: a single-threaded process that runs each connector call in its own child process.

The Flight process starts one or more forkservers with `ForkserverProcess`. A forkserver sets up Django with
the worker settings, imports every source and the handler registry, then serves calls on a unix socket.

One call on one connection:

1. The Flight process sends a header: the action, the request id, the absolute deadline and the body size.
2. The forkserver forks a child, or answers `exit` (draining, busy, deadline passed, fork failed).
3. The child applies its resource limits and sends `forked`. The Flight process then sends the request body,
   which only the child reads.
4. The child runs the handler and sends `exit` with the encoded response.
5. When the child stops without a response (crash, limit, deadline, cancel), the forkserver reaps it and sends
   `exit` with the reason. A status pipe from the child tells the forkserver that the child is not in the
   middle of a message.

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
import shutil
import signal
import socket
import resource
import tempfile
import subprocess
import faulthandler
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from typing import IO, Any, NoReturn

import structlog

from products.warehouse_sources.backend.facade.connector_gateway import (
    MAX_REQUEST_BYTES,
    ActionResponse,
    ContractError,
    TransportError,
    TransportErrorKind,
    build_response,
    decode_request,
    encode_response,
    error_response,
)

from .actions import ActionRegistry, Deadline
from .dispatch import DJANGO_SETTINGS_MODULE, ForkserverEndpoint, run_handler, transport_error
from .framing import (
    EVENT_EXIT,
    EVENT_FORKED,
    MAX_HEADER_BYTES,
    OP_DESCRIBE,
    OP_RUN,
    STATUS_DONE,
    STATUS_IDLE,
    STATUS_WRITING,
    ExitReason,
    FramingError,
    MessageReader,
    encode_message,
    peer_pid,
)

logger = structlog.get_logger(__name__)

FORKSERVER_MODULE = "worker.isolation"
DEFAULT_MEMORY_HEADROOM_BYTES = 1024**3
DEFAULT_OPEN_FILES = 256
DEFAULT_MAX_CHILDREN = 64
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
# The forkserver gets its config as an argument and runs with dummy stores, so it needs no credential and no store
# address. A child copies the forkserver's memory, the environment it started with included, so a variable that
# reaches the forkserver reaches every connector call. These name parts cover the worker's own settings (the
# token keys among them), credentials, and the stores that `posthog/settings/connector_gateway_env.py` also strips.
_WITHHELD_PREFIXES = ("CONNECTOR_GATEWAY_", "PG")
_WITHHELD_NAME_PARTS = (
    "SECRET",
    "PASSWORD",
    "TOKEN",
    "CREDENTIAL",
    "ACCESS_KEY",
    "PRIVATE_KEY",
    "API_KEY",
    "_DSN",
    "DATABASE",
    "REDIS",
    "KAFKA",
    "CLICKHOUSE",
    "POSTGRES",
    "TEMPORAL",
    "PERSONHOG",
    "DYNAMODB",
    "PERSONS_DB",
    "PRODUCT_DB",
    "CELERY",
)
_STATUS_READ_BYTES = 4096
# After the exit, the reap reads at most this much from a status pipe. A descendant that kept the write end could
# write without end, and the single-threaded forkserver must get back to the other calls.
_STATUS_DRAIN_LIMIT_BYTES = 64 * 1024

_WORKER_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = _WORKER_ROOT.parents[1]

_PR_SET_PDEATHSIG = 1
_PR_SET_DUMPABLE = 4
_PR_SET_CHILD_SUBREAPER = 36
_PR_SET_NO_NEW_PRIVS = 38
_libc = ctypes.CDLL(None, use_errno=True)

_READ_BYTES = 256 * 1024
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
    # Children that run at the same time. A call over the limit gets `busy`. The Flight process's call slots
    # limit calls first, and this also counts children that were killed but not yet reaped.
    max_children: int = DEFAULT_MAX_CHILDREN
    # The write end of a pipe. The forkserver writes one line to it when it takes calls.
    ready_fd: int | None = None

    def __post_init__(self) -> None:
        unknown = sorted(set(self.warmups) - set(WARMUPS))
        if unknown:
            raise ValueError(f"unknown warm-ups {unknown}, the known ones are {sorted(WARMUPS)}")
        if self.memory_headroom_bytes <= 0 or self.open_files <= 0 or self.max_children <= 0:
            raise ValueError("memory_headroom_bytes, open_files and max_children must be positive")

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


def is_withheld_variable(name: str) -> bool:
    upper = name.upper()
    return upper.startswith(_WITHHELD_PREFIXES) or any(part in upper for part in _WITHHELD_NAME_PARTS)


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
        # A None entry makes `import polars` raise ImportError, which is how clickhouse_connect checks for it.
        sys.modules["polars"] = None  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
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


@dataclass(frozen=True, kw_only=True, slots=True)
class _CallHeader:
    action: str
    request_id: str | None
    # A `time.monotonic()` value from the Flight process. CLOCK_MONOTONIC is the same clock in every process on
    # the machine, so the deadline never restarts.
    expires_at: float
    body_bytes: int


@dataclass(frozen=False, kw_only=True, slots=True)
class _Child:
    pid: int
    connection: "_Connection"
    call: _CallHeader
    status_fd: int | None
    # Set from the status pipe. The forkserver writes to the connection only when the child is not in the
    # middle of a message, so the two writers never mix their bytes.
    writing: bool = False
    done: bool = False
    timed_out: bool = False
    cancelled: bool = False
    # The call's private temporary directory. The forkserver removes it after the reap, so a file such as a TLS
    # client key that a killed child left there does not outlive the call.
    scratch_dir: str


@dataclass(frozen=False, kw_only=True, slots=True)
class _Connection:
    sock: socket.socket
    reader: MessageReader
    child: _Child | None = None


class Forkserver:
    """The event loop. It reads only call headers: request bodies and responses go between the Flight process and
    the child, so the forkserver's memory, which every later child copies, never holds another call's data."""

    def __init__(
        self, *, registry: ActionRegistry, listener: socket.socket, config: ForkserverConfig, client_pid: int
    ) -> None:
        self._registry = registry
        self._listener: socket.socket | None = listener
        self._config = config
        self._client_pid = client_pid
        self._epoll = select.epoll()
        self._handlers: dict[int, Callable[[int], None]] = {}
        self._connections: dict[int, _Connection] = {}
        self._children: dict[int, _Child] = {}
        self._draining = False
        self._wakeup_read, self._wakeup_write = os.pipe()
        os.set_blocking(self._wakeup_read, False)
        os.set_blocking(self._wakeup_write, False)

    def serve(self) -> None:
        # A signal writes to the wakeup pipe, so `poll` returns at once and the loop sees the signal.
        signal.set_wakeup_fd(self._wakeup_write)
        signal.signal(signal.SIGCHLD, lambda *_: None)
        signal.signal(signal.SIGTERM, self._on_sigterm)
        # The Flight process decides when to stop. Ctrl-C in a terminal reaches it too.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        assert self._listener is not None
        self._listener.setblocking(False)
        self._watch(self._listener.fileno(), select.EPOLLIN, lambda events: self._accept())
        self._watch(self._wakeup_read, select.EPOLLIN, lambda events: self._on_wakeup())
        while True:
            if self._draining and self._listener is not None:
                self._stop_listening()
            if self._draining and not self._children and not self._connections:
                return
            for fd, events in self._epoll.poll(self._poll_timeout()):
                handler = self._handlers.get(fd)
                if handler is not None:
                    handler(events)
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

    def _watch(self, fd: int, events: int, handler: Callable[[int], None]) -> None:
        self._epoll.register(fd, events)
        self._handlers[fd] = handler

    def _unwatch(self, fd: int) -> None:
        if self._handlers.pop(fd, None) is not None:
            self._epoll.unregister(fd)

    def _stop_listening(self) -> None:
        assert self._listener is not None
        self._unwatch(self._listener.fileno())
        self._listener.close()
        self._listener = None

    def _poll_timeout(self) -> float:
        deadlines = [child.call.expires_at for child in self._children.values() if self._killable(child)]
        if not deadlines:
            return -1
        return max(0.0, min(deadlines) - time.monotonic())

    @staticmethod
    def _killable(child: _Child) -> bool:
        # Handler code runs in the child and can write to the status pipe, so `done` never stops a kill.
        return not (child.timed_out or child.cancelled)

    def _accept(self) -> None:
        assert self._listener is not None
        try:
            sock, _ = self._listener.accept()
        except BlockingIOError:
            return
        # Children run as the same user and can reach the socket path. Only the Flight process may send calls.
        if peer_pid(sock) != self._client_pid:
            logger.warning("connector_gateway_forkserver_refused_peer", peer_pid=peer_pid(sock))
            sock.close()
            return
        sock.setblocking(False)
        connection = _Connection(sock=sock, reader=MessageReader(max_body_bytes=0))
        self._connections[sock.fileno()] = connection
        self._watch(sock.fileno(), select.EPOLLIN | select.EPOLLRDHUP, partial(self._on_connection, connection))

    def _on_connection(self, connection: _Connection, events: int) -> None:
        child = connection.child
        if child is not None:
            # A running call watches only for a hang-up: the Flight process closed or half-closed the socket.
            self._unwatch(connection.sock.fileno())
            if self._killable(child):
                child.cancelled = True
                _kill(child.pid)
                logger.info(
                    "connector_gateway_child_cancelled", action=child.call.action, request_id=child.call.request_id
                )
            return
        data = b""
        if events & select.EPOLLIN:
            try:
                data = connection.sock.recv(MAX_HEADER_BYTES)
            except BlockingIOError:
                return
            except OSError:
                data = b""
        if not data:
            self._close_connection(connection)
            return
        connection.reader.feed(data)
        try:
            message = connection.reader.next_message()
        except FramingError:
            self._close_connection(connection)
            return
        if message is not None:
            self._on_header(connection, message.header)

    def _on_header(self, connection: _Connection, header: dict[str, Any]) -> None:
        op = header.get("op")
        if op == OP_DESCRIBE:
            self._answer(connection, {"actions": [str(action) for action in self._registry.actions()]})
            return
        try:
            if op != OP_RUN:
                raise ValueError(op)
            call = _CallHeader(
                action=str(header["action"]),
                request_id=header.get("request_id"),
                expires_at=float(header["deadline"]),
                body_bytes=int(header["body_bytes"]),
            )
        except (KeyError, TypeError, ValueError):
            self._close_connection(connection)
            return
        if not 0 <= call.body_bytes <= MAX_REQUEST_BYTES:
            self._close_connection(connection)
        elif self._draining:
            self._answer(connection, _exit_header(ExitReason.DRAINING))
        elif call.expires_at <= time.monotonic():
            self._answer(connection, _exit_header(ExitReason.EXPIRED))
        elif len(self._children) >= self._config.max_children:
            self._answer(connection, _exit_header(ExitReason.BUSY))
        else:
            self._start_child(connection, call)

    def _start_child(self, connection: _Connection, call: _CallHeader) -> None:
        try:
            scratch_dir = tempfile.mkdtemp(prefix="connector-gateway-call-")
        except OSError as error:
            self._answer(connection, _exit_header(ExitReason.FORK_FAILED, error.strerror or type(error).__name__))
            return
        try:
            status_read, status_write = os.pipe()
        except OSError as error:
            shutil.rmtree(scratch_dir, ignore_errors=True)
            self._answer(connection, _exit_header(ExitReason.FORK_FAILED, error.strerror or type(error).__name__))
            return
        connection_fd = connection.sock.fileno()
        inherited = [fd for fd in self._own_fds() if fd != connection_fd] + [status_read]
        parent_pid = os.getpid()
        started = time.perf_counter()
        try:
            pid = os.fork()
        except OSError as error:
            os.close(status_read)
            os.close(status_write)
            shutil.rmtree(scratch_dir, ignore_errors=True)
            self._answer(connection, _exit_header(ExitReason.FORK_FAILED, error.strerror or type(error).__name__))
            return
        if pid == 0:
            _child_main(
                registry=self._registry,
                call=call,
                connection_fd=connection_fd,
                status_fd=status_write,
                scratch_dir=scratch_dir,
                inherited_fds=inherited,
                parent_pid=parent_pid,
                fork_started=started,
                config=self._config,
            )
        os.close(status_write)
        # The child calls it too. The group must exist before the first kill, whichever process runs first.
        _set_process_group(pid)
        os.set_blocking(status_read, False)
        child = _Child(pid=pid, connection=connection, call=call, status_fd=status_read, scratch_dir=scratch_dir)
        connection.child = child
        self._children[pid] = child
        # The request body now flows to the child on this socket, so the forkserver stops reading it.
        self._epoll.modify(connection_fd, select.EPOLLRDHUP)

        def on_status(events: int) -> None:
            # A running child gets one bounded read for each event. The reap drains the rest.
            self._read_status(child, limit=_STATUS_READ_BYTES)

        self._watch(status_read, select.EPOLLIN, on_status)

    def _own_fds(self) -> list[int]:
        fds = [self._epoll.fileno(), self._wakeup_read, self._wakeup_write, *self._connections]
        if self._listener is not None:
            fds.append(self._listener.fileno())
        fds.extend(child.status_fd for child in self._children.values() if child.status_fd is not None)
        return fds

    def _read_status(self, child: _Child, *, limit: int) -> bool:
        """Read at most `limit` bytes. A running child gets one read for each event, and the reap a bounded drain.

        Return True when the limit stopped the read and more status can wait in the pipe.
        """
        while child.status_fd is not None:
            if limit <= 0:
                return True
            try:
                data = os.read(child.status_fd, min(_STATUS_READ_BYTES, limit))
            except BlockingIOError:
                return False
            except OSError:
                data = b""
            if not data:
                self._close_status(child)
                return False
            limit -= len(data)
            for byte in data:
                if byte == STATUS_WRITING:
                    child.writing = True
                elif byte == STATUS_IDLE:
                    child.writing = False
                elif byte == STATUS_DONE:
                    child.writing = False
                    child.done = True
        return False

    def _close_status(self, child: _Child) -> None:
        if child.status_fd is not None:
            self._unwatch(child.status_fd)
            os.close(child.status_fd)
            child.status_fd = None

    def _reap(self) -> None:
        reaped = False
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                break
            reaped = True
            # The forkserver is a subreaper, so orphaned grandchildren end up here too. They have no entry.
            child = self._children.pop(pid, None)
            if child is not None:
                # A grandchild can outlive the child. The group id stays reserved while any member lives.
                _kill(pid)
                if self._read_status(child, limit=_STATUS_DRAIN_LIMIT_BYTES):
                    # More status than a call ever writes: a descendant holds the pipe. The stream counts as
                    # incomplete, and `_finish` closes the pipe.
                    child.writing = True
                self._finish(child, os.waitstatus_to_exitcode(status))
        if reaped:
            self._kill_orphans()

    def _finish(self, child: _Child, exit_code: int) -> None:
        if child.done:
            header = None
        elif child.writing:
            # The child stopped in the middle of a message, so no other message can follow on this stream. The
            # Flight process sees the end of the stream and maps it from the deadline.
            header = None
            logger.warning(
                "connector_gateway_child_stopped_mid_message",
                action=child.call.action,
                request_id=child.call.request_id,
            )
        elif child.cancelled:
            header = _exit_header(ExitReason.CANCELLED)
        elif child.timed_out:
            header = _exit_header(ExitReason.TIMEOUT)
        else:
            reason, detail = exit_reason(exit_code)
            header = _exit_header(reason, detail)
            logger.warning(
                "connector_gateway_child_failed",
                action=child.call.action,
                request_id=child.call.request_id,
                pid=child.pid,
                reason=str(reason),
                detail=detail,
            )
        if header is not None:
            self._send_nowait(child.connection, header)
        self._close_connection(child.connection)
        self._close_status(child)
        shutil.rmtree(child.scratch_dir, ignore_errors=True)

    def _kill_orphans(self) -> None:
        # A descendant that left the child's process group (setsid) survives the group kill. When its parent
        # exits, it becomes a child of this subreaper, so every child that is not a call's child is an orphan.
        try:
            pids = Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()
        except OSError:
            return
        for pid in map(int, pids):
            if pid not in self._children:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def _expire(self) -> None:
        now = time.monotonic()
        for child in self._children.values():
            if self._killable(child) and child.call.expires_at <= now:
                child.timed_out = True
                _kill(child.pid)

    def _answer(self, connection: _Connection, header: dict[str, Any]) -> None:
        self._send_nowait(connection, header)
        self._close_connection(connection)

    @staticmethod
    def _send_nowait(connection: _Connection, header: dict[str, Any]) -> None:
        # The forkserver sends only small headers and never waits for a slow reader, so one call cannot stall
        # the deadlines of the others. A header that does not fit is dropped and the Flight process sees the
        # end of the stream.
        try:
            connection.sock.send(encode_message(header))
        except OSError:
            pass

    def _close_connection(self, connection: _Connection) -> None:
        fd = connection.sock.fileno()
        if fd < 0 or self._connections.pop(fd, None) is None:
            return
        self._unwatch(fd)
        connection.sock.close()


def _exit_header(reason: ExitReason, detail: str = "") -> dict[str, Any]:
    return {"event": EVENT_EXIT, "reason": str(reason), "detail": detail}


def exit_reason(exit_code: int) -> tuple[ExitReason, str]:
    """Classify a child that exited without a complete result. `exit_code` is negative for a signal."""
    if exit_code < 0:
        sig = -exit_code
        if sig == signal.SIGXCPU:
            return ExitReason.RESOURCE_LIMIT, "CPU time limit"
        if sig == signal.SIGKILL:
            # The forkserver records its own kills, so here the kernel sent it: the hard CPU limit, or the
            # out-of-memory killer of the pod's cgroup.
            return ExitReason.RESOURCE_LIMIT, "CPU time or memory limit"
        # Real-time signals have no `signal.Signals` member.
        try:
            name = signal.Signals(sig).name
        except ValueError:
            name = str(sig)
        return ExitReason.CHILD_CRASHED, f"signal {name}"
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


def make_undumpable() -> None:
    """Stop other processes of the same user, connector children included, from reading this process's memory,
    environment or file descriptors, and stop core dumps. A forked child keeps the setting."""
    _prctl(_PR_SET_DUMPABLE, 0)


def _mapped_bytes() -> int:
    pages = int(Path("/proc/self/statm").read_text().split()[0])
    return pages * resource.getpagesize()


def _set_limit(kind: int, soft: int, hard: int) -> None:
    # A limit can only go down, so it stays at or below the limit the process already has.
    _, current_hard = resource.getrlimit(kind)
    if current_hard != resource.RLIM_INFINITY:
        hard = min(hard, current_hard)
    resource.setrlimit(kind, (min(soft, hard), hard))


def apply_child_limits(*, config: ForkserverConfig, expires_at: float) -> None:
    # A child that the forkserver outlives gets SIGKILL from the kernel. `no_new_privs` makes setuid binaries
    # run without their privileges.
    _prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
    _prctl(_PR_SET_NO_NEW_PRIVS, 1)
    _set_limit(resource.RLIMIT_CORE, 0, 0)
    # The child starts with all the forkserver mapped (Django, every source), so the limit is relative to it.
    address_space = _mapped_bytes() + config.memory_headroom_bytes
    _set_limit(resource.RLIMIT_AS, address_space, address_space)
    # CPU time grows faster than wall time only with several threads, so this stops parallel work that the
    # deadline alone would let run.
    cpu_seconds = math.ceil(max(0.0, expires_at - time.monotonic())) + 1
    _set_limit(resource.RLIMIT_CPU, cpu_seconds, cpu_seconds + 1)
    _set_limit(resource.RLIMIT_NOFILE, config.open_files, config.open_files)


def check_child_limits(config: ForkserverConfig) -> None:
    """Apply the child limits once in a throwaway child, so a pod that cannot apply them fails at startup."""
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            apply_child_limits(config=config, expires_at=time.monotonic() + 1)
            code = 0
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    if os.waitstatus_to_exitcode(status) != 0:
        raise StartupError("a child cannot apply its resource limits in this environment")


def _send_message(connection: socket.socket, status_fd: int, data: bytes, *, final: bool) -> None:
    os.write(status_fd, bytes([STATUS_WRITING]))
    connection.sendall(data)
    os.write(status_fd, bytes([STATUS_DONE if final else STATUS_IDLE]))


def _receive_exactly(connection: socket.socket, size: int) -> bytes | None:
    data = bytearray()
    while len(data) < size:
        chunk = connection.recv(min(size - len(data), 256 * 1024))
        if not chunk:
            return None
        data += chunk
    return bytes(data)


def _child_main(
    *,
    registry: ActionRegistry,
    call: _CallHeader,
    connection_fd: int,
    status_fd: int,
    scratch_dir: str,
    inherited_fds: Sequence[int],
    parent_pid: int,
    fork_started: float,
    config: ForkserverConfig,
) -> NoReturn:
    code = _EXIT_FAILED
    try:
        signal.set_wakeup_fd(-1)
        for signum in (signal.SIGCHLD, signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, signal.SIG_DFL)
        # The listening socket, the other calls' connections and the other children's status pipes. The child
        # keeps only its own connection and status pipe.
        for fd in inherited_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        os.setpgid(0, 0)
        os.environ["TMPDIR"] = scratch_dir
        tempfile.tempdir = scratch_dir
        apply_child_limits(config=config, expires_at=call.expires_at)
        # The forkserver died before the death signal was set, so the kernel will not send it.
        if os.getppid() != parent_pid:
            os._exit(code)
        connection = socket.socket(fileno=connection_fd)
        connection.settimeout(max(0.001, call.expires_at - time.monotonic()))
        forked = {"event": EVENT_FORKED, "pid": os.getpid(), "fork_seconds": time.perf_counter() - fork_started}
        _send_message(connection, status_fd, encode_message(forked), final=False)
        body = _receive_exactly(connection, call.body_bytes)
        if body is not None:
            # Log lines go to the pod log, as in the web process, and carry the call's request id.
            structlog.contextvars.bind_contextvars(request_id=call.request_id, connector_action=call.action)
            data = _run_child(registry, body, call.expires_at)
            # The call's log lines reach the log before the caller gets the response.
            sys.stdout.flush()
            sys.stderr.flush()
            _send_message(connection, status_fd, data, final=True)
        code = 0
    except MemoryError:
        code = _EXIT_OUT_OF_MEMORY
    except BaseException as error:
        # The type only: a message can hold a value from the request.
        logger.warning("connector_gateway_child_error", request_id=call.request_id, error_type=type(error).__name__)
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            # `os._exit` skips atexit handlers and finalizers, which belong to the forkserver.
            os._exit(code)


def _run_child(registry: ActionRegistry, body: bytes, expires_at: float) -> bytes:
    request = decode_request(body)
    handler = registry.get(request.action)
    if handler is None:
        error = transport_error(
            TransportErrorKind.BAD_REQUEST, f"the worker has no handler for {request.action}", retry_safe=True
        )
        response = build_response(request, error=error, duration_ms=0)
    else:
        # The forkserver kills the child when the caller goes away, so the child never sees a cancelled call.
        deadline = Deadline(expires_at=expires_at, is_cancelled=lambda: False)
        response = run_handler(handler, request, deadline)
    data, response = _encode(response)
    over_limit = isinstance(response.error, TransportError) and response.error.kind == TransportErrorKind.RESOURCE_LIMIT
    return encode_message(
        {"event": EVENT_EXIT, "reason": ExitReason.RESOURCE_LIMIT if over_limit else ExitReason.OK}, data
    )


def _encode(response: ActionResponse) -> tuple[bytes, ActionResponse]:
    """Encode the response. A response the contract refuses, such as one over the size limit, becomes `internal`."""
    try:
        return encode_response(response), response
    except ContractError as error:
        internal = transport_error(
            TransportErrorKind.INTERNAL, "the worker could not encode the response", retry_safe=False, detail=str(error)
        )
        fallback = error_response(
            response.action,
            internal,
            request_id=response.request_id,
            duration_ms=response.duration_ms,
            contract_version=response.contract_version,
        )
        return encode_response(fallback), fallback


class ForkserverProcess:
    """A forkserver as seen from the Flight process."""

    def __init__(self, *, config: ForkserverConfig, process: subprocess.Popen[bytes], ready_fd: int) -> None:
        self.config = config
        self._process = process
        self._ready_fd: int | None = ready_fd

    @classmethod
    def launch(
        cls, config: ForkserverConfig, *, module: str = FORKSERVER_MODULE, output: IO[bytes] | None = None
    ) -> "ForkserverProcess":
        """Start `python -m <module>`. Call `wait_ready` before the first call.

        Tests pass a module with test handlers, and `output` to read the log lines of the forkserver and its children.
        """
        ready_read, ready_write = os.pipe()
        python_path = [str(_WORKER_ROOT), str(_REPO_ROOT), *filter(None, [os.environ.get("PYTHONPATH")])]
        env = {name: value for name, value in os.environ.items() if not is_withheld_variable(name)}
        env.update({**FORKSERVER_ENVIRONMENT, "PYTHONPATH": os.pathsep.join(python_path)})
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", module, replace(config, ready_fd=ready_write).to_json()],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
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

    @property
    def endpoint(self) -> ForkserverEndpoint:
        return ForkserverEndpoint(socket_path=self.config.socket_path, pid=self.pid)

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
            if peer_pid(sock) != self.pid:
                raise StartupError("another process listens on the forkserver socket")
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
    client_pid = os.getppid()
    # The forkserver drains when the Flight process dies, and it reaps the grandchildren that children leave.
    _prctl(_PR_SET_PDEATHSIG, signal.SIGTERM)
    _prctl(_PR_SET_CHILD_SUBREAPER, 1)
    make_undumpable()
    try:
        registry = bootstrap(config, load_registry)
        check_child_limits(config)
    except StartupError as error:
        logger.exception("connector_gateway_forkserver_startup_failed", error=str(error))
        sys.stdout.flush()
        sys.stderr.flush()
        # The threads that failed the check can abort a normal interpreter shutdown.
        os._exit(2)
    # An address that starts with a NUL byte is in the abstract namespace: no file, so a child cannot remove it.
    if not config.socket_path.startswith("\0"):
        Path(config.socket_path).unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(config.socket_path)
    listener.listen(128)
    if config.ready_fd is not None:
        os.write(config.ready_fd, b"ready\n")
        os.close(config.ready_fd)
    logger.info("connector_gateway_forkserver_started", pid=os.getpid(), actions=len(registry.actions()))
    Forkserver(registry=registry, listener=listener, config=config, client_pid=client_pid).serve()
    logger.info("connector_gateway_forkserver_stopped", pid=os.getpid())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
