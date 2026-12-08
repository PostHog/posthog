"""Handlers that the isolation tests run in forkserver children.

`request.config.job_inputs["behaviour"]` picks one. A handler's data comes back as the one row of a
`PreviewResourceResult`, the result model that holds free-form JSON.
"""

import os
import ctypes
import signal
import logging
import resource
import threading
from pathlib import Path
from typing import Any

import structlog

from products.warehouse_sources.backend.facade.connector_gateway import (
    ActionRequest,
    ActionResult,
    ConnectorAction,
    PreviewResourceResult,
    SourceError,
    SourceErrorCode,
    TokenRefreshRequired,
)

from ..actions import ActionRegistry, ClassifiedSourceError, Deadline
from ..framing import EVENT_EXIT, ExitReason, encode_message

# The forkserver imports this module, so it must not import conftest, which loads the Flight client.
ACTION = ConnectorAction.SOURCE_PREVIEW_RESOURCE
_PR_GET_DUMPABLE = 3


def _wait_for_release(args: dict[str, Any]) -> Any:
    Path(args["pid_file"]).write_text(str(os.getpid()))
    release = Path(args["release_file"]) if "release_file" in args else None
    # Runs until the release file appears, or until the forkserver kills the child.
    while release is None or not release.exists():
        threading.Event().wait(0.01)
    return {"released": True}


def _limits() -> dict[str, Any]:
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    return {
        "no_new_privs": status["NoNewPrivs"].strip(),
        "core": list(resource.getrlimit(resource.RLIMIT_CORE)),
        "cpu": list(resource.getrlimit(resource.RLIMIT_CPU)),
        "open_files": list(resource.getrlimit(resource.RLIMIT_NOFILE)),
        "address_space": list(resource.getrlimit(resource.RLIMIT_AS)),
        "open_fds": _open_fds(),
        "gateway_settings": sorted(name for name in os.environ if name.startswith("CONNECTOR_GATEWAY_")),
        "dumpable": ctypes.CDLL(None).prctl(_PR_GET_DUMPABLE, 0, 0, 0, 0),
    }


def _open_fds() -> dict[str, str]:
    targets = {}
    for fd in os.listdir("/proc/self/fd"):
        try:
            targets[fd] = os.readlink(f"/proc/self/fd/{fd}")
        except FileNotFoundError:
            continue
    return targets


def _burn_cpu() -> Any:
    # The child's own limit is at least 2 CPU seconds. A lower soft limit keeps the test short.
    _, hard = resource.getrlimit(resource.RLIMIT_CPU)
    resource.setrlimit(resource.RLIMIT_CPU, (1, hard))
    while True:
        pass


def _leave_an_orphan(args: dict[str, Any]) -> Any:
    pid = os.fork()
    if pid == 0:
        # A new session leaves the child's process group, so only the orphan cleanup can stop it.
        os.setsid()
        Path(args["pid_file"]).write_text(str(os.getpid()))
        threading.Event().wait(300)
        os._exit(0)
    return {"orphan": pid}


def _claim_done_and_wait(args: dict[str, Any]) -> Any:
    # Handler code can find the status pipe and claim that the call is done.
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}").startswith("pipe:") and int(fd) > 2:
                os.write(int(fd), b"!")
        except OSError:
            continue
    return _wait_for_release(args)


def _forge_a_refusal() -> Any:
    # Handler code can find the connection and write a forkserver refusal on it after the handler ran.
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}").startswith("socket:"):
                os.write(int(fd), encode_message({"event": EVENT_EXIT, "reason": str(ExitReason.BUSY), "detail": ""}))
        except OSError:
            continue
    os._exit(0)


def _log() -> Any:
    structlog.get_logger("connector_gateway_test").warning("connector_gateway_test_structlog")
    logging.getLogger("connector_gateway_test").warning("connector_gateway_test_stdlib")
    return None


def _use_the_orm() -> Any:
    from posthog.models import Team  # noqa: PLC0415 - needs Django, which only the full bootstrap sets up

    Team.objects.first()
    return None


def _behave(inputs: dict[str, Any], deadline: Deadline) -> Any:
    match inputs["behaviour"]:
        case "ok":
            return {"pid": os.getpid()}
        case "source_error":
            raise ClassifiedSourceError(
                SourceError(
                    code=SourceErrorCode.INVALID_CREDENTIALS,
                    user_message="the source refused the credentials",
                    retryable=False,
                    http_status=400,
                )
            )
        case "token_refresh":
            raise TokenRefreshRequired(5)
        case "internal":
            raise ValueError("the handler broke")
        case "limits":
            return _limits()
        case "allocate":
            return {"bytes": len(bytearray(8 * 1024**3))}
        case "burn_cpu":
            return _burn_cpu()
        case "exit":
            os._exit(3)
        case "segfault":
            os.kill(os.getpid(), signal.SIGSEGV)
            return None
        case "wait":
            return _wait_for_release(inputs)
        case "forge_refusal":
            return _forge_a_refusal()
        case "claim_done":
            return _claim_done_and_wait(inputs)
        case "deadline":
            return {"expires_at": deadline.expires_at}
        case "orphan":
            return _leave_an_orphan(inputs)
        case "log":
            return _log()
        case "orm":
            return _use_the_orm()
    raise AssertionError(f"unknown behaviour {inputs['behaviour']}")


def handle(request: ActionRequest, deadline: Deadline) -> ActionResult:
    row = _behave(dict(request.config.job_inputs), deadline)
    return PreviewResourceResult(rows=[row or {}], row_count=1, columns=[])


REGISTRY = ActionRegistry([(ACTION, handle)])
