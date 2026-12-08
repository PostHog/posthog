from __future__ import annotations

import re
import json
import stat
import time
import uuid
import shlex
import base64
import shutil
import asyncio
import logging
import tempfile
import threading
import subprocess
import dataclasses
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from http import HTTPStatus
from io import StringIO
from pathlib import Path
from typing import Any, Literal, NoReturn, cast

from django.conf import settings

import modal
import requests
from cachetools import TTLCache, cached
from modal._utils.async_utils import synchronizer as modal_synchronizer
from modal.exception import (
    ConnectionError as ModalConnectionError,
    InvalidError as ModalInvalidError,
    NotFoundError as ModalNotFoundError,
    ResourceExhaustedError as ModalResourceExhaustedError,
    SandboxFilesystemNotADirectoryError as ModalSandboxFilesystemNotADirectoryError,
    SandboxFilesystemNotFoundError as ModalSandboxFilesystemNotFoundError,
    SandboxFilesystemPermissionError as ModalSandboxFilesystemPermissionError,
    ServiceError as ModalServiceError,
    TimeoutError as ModalTimeoutError,
)
from modal.experimental import image_delete as modal_image_delete
from modal.stream_type import StreamType
from modal.types import (
    FileInfo as ModalFileInfo,
    FileType as ModalFileType,
)
from modal_proto import api_pb2
from python_socks import ProxyError as SocksProxyError
from semantic_version import NpmSpec

from posthog.exceptions_capture import capture_exception
from posthog.settings import CLOUD_DEPLOYMENT
from posthog.utils import get_instance_region

from products.tasks.backend.constants import ALLOWED_DIRECTORY_RESUME_SNAPSHOT_MOUNT_PATHS, DEV_STACK_IMAGE_NAME
from products.tasks.backend.exceptions import (
    SandboxCleanupError,
    SandboxControlPlaneError,
    SandboxControlPlaneUnavailableError,
    SandboxExecutionError,
    SandboxNetworkPolicyError,
    SandboxNotFoundError,
    SandboxNotRunningError,
    SandboxProvisionError,
    SandboxRateLimitedError,
    SandboxTimeoutError,
    SnapshotCreationError,
    SnapshotFileLimitExceededError,
    SnapshotTimeoutError,
)
from products.tasks.backend.logic.services.cpu_billing import (
    CPU_BILLING_SAMPLER_PATH as CPU_BILLING_SAMPLER_PATH,
    CPU_BILLING_STATE_PATH,
    CPU_STAT_PATH,
    CPUACCT_USAGE_PATH,
    build_sampler_start_command,
    compute_billed_cpu_usage_usec,
    parse_cpu_stat_usage_usec,
)
from products.tasks.backend.logic.services.launch_preparation_metrics import record_launch_preparation_ms
from products.tasks.backend.logic.services.local_packages import (
    LocalPackage,
    get_local_package_runtime_dependencies,
    get_local_posthog_code_packages,
)
from products.tasks.backend.logic.services.local_skills import (
    BUILT_SKILLS_RELATIVE_PATH as LOCAL_BUILT_SKILLS_PATH,
    LocalSkillsCache,
    populate_skills_directory,
)
from products.tasks.backend.logic.services.modal_launch_preparation import (
    build_modal_agent_server_launch_script,
    build_modal_launch_preparation_script,
)
from products.tasks.backend.logic.services.modal_provision_diagnostics import (
    SandboxProvisionDiagnostics,
    capture_modal_output_if_debug,
    summarize_modal_output,
)
from products.tasks.backend.logic.services.sandbox import (
    LIST_DIR_MISSING_EXIT_CODE,
    SandboxDirEntry,
    build_bundled_skills_clear_command,
    list_dir_command,
    parse_list_dir_output,
    read_bounded_output,
    redact_sandbox_command,
    sandbox_repo_path,
)
from products.tasks.backend.logic.services.task_filesystem import (
    TASK_FILESYSTEM_SCRIPT,
    TASK_FILESYSTEM_VERSION,
    read_task_filesystem_script,
    task_filesystem_command,
)
from products.tasks.backend.models import DevStackImageTarget, SandboxSnapshot

from .agent_server_launcher import (
    AGENT_SERVER_PORT as AGENT_SERVER_PORT,
    AGENT_SERVER_PREFLIGHT_CREDENTIAL_EXIT_CODE,
    AGENT_SERVER_PREFLIGHT_REUSE_MARKER,
    AGENT_SERVER_PREFLIGHT_TIMEOUT_SECONDS,
    AgentServerLaunchMixin,
    AgentServerPreflight,
    _session_init_probe_hosts as _session_init_probe_hosts,
    build_agent_server_preflight_lines,
)
from .sandbox import (
    AgentServerResult,
    ExecutionResult,
    ExecutionStream,
    SandboxConfig,
    SandboxStatus,
    SandboxTemplate,
    SandboxWorkload,
)

logger = logging.getLogger(__name__)

_MODAL_FILE_KINDS: dict[ModalFileType, Literal["file", "dir", "symlink"]] = {
    ModalFileType.FILE: "file",
    ModalFileType.DIRECTORY: "dir",
    ModalFileType.SYMLINK: "symlink",
}


def _modal_entry_kind(info: ModalFileInfo) -> Literal["file", "dir", "symlink", "other"]:
    # Modal reports FIFOs and sockets as FileType.FILE, and reading a FIFO blocks until a writer
    # appears. The POSIX mode tells them apart; the enum is only a fallback for a mode without type bits.
    if stat.S_IFMT(info.mode) == 0:
        return _MODAL_FILE_KINDS.get(info.type, "other")
    if stat.S_ISREG(info.mode):
        return "file"
    if stat.S_ISDIR(info.mode):
        return "dir"
    if stat.S_ISLNK(info.mode):
        return "symlink"
    return "other"


DEFAULT_MODAL_APP_NAME = "posthog-sandbox-default"
NOTEBOOK_MODAL_APP_NAME = "posthog-sandbox-notebook"
STREAMLIT_MODAL_APP_NAME = "posthog-sandbox-streamlit"
# Self-driving runs boot the same default image as a user's task, so only the app separates them.
# Images and snapshots are workspace-scoped in Modal, not app-scoped, so a box here still restores
# a snapshot baked under the default app.
SELF_DRIVING_MODAL_APP_NAME = "posthog-sandbox-self-driving"


# The Modal SDK reports an exec that outlives its `timeout` as this return code instead of raising.
MODAL_EXEC_TIMEOUT_RETURNCODE = -1

SANDBOX_BASE_IMAGE = "ghcr.io/posthog/posthog-sandbox-base"
SANDBOX_NOTEBOOK_IMAGE = "ghcr.io/posthog/posthog-sandbox-notebook"
SANDBOX_VM_IMAGE = "ghcr.io/posthog/posthog-sandbox-vm"
SANDBOX_STREAMLIT_IMAGE = "ghcr.io/posthog/posthog-sandbox-streamlit"
SANDBOX_AUTORESEARCH_IMAGE = "ghcr.io/posthog/posthog-sandbox-autoresearch"
SANDBOX_IMAGE = SANDBOX_BASE_IMAGE

# SLIM_BASE has no registry image and no CD publish pipeline — it's built inline by Modal
# (see _build_slim_template_image below) from debian_slim + apt packages, so there's nothing
# to push or pin a digest for. Keep these two pins in sync with
# Dockerfile.sandbox-slim's NODE_MAJOR / uv COPY --from pins (and with Dockerfile.sandbox-base,
# which both mirror).
SANDBOX_SLIM_NODE_MAJOR = 26
SANDBOX_SLIM_UV_IMAGE = "ghcr.io/astral-sh/uv:0.13.10"
# Set as image ENV, so the build step that warms the cache and every `uv run` inside the sandbox
# use the same directory whatever HOME the sandbox process gets.
SANDBOX_STAMPHOG_UV_CACHE_DIR = "/opt/uv-cache"
READINESS_PROBE_INTERVAL_MS = 250
READINESS_PROBE_TIMEOUT_SECONDS = 45
POST_MOUNT_PROBE_TIMEOUT_SECONDS = 45
UNREADY_TERMINATE_MAX_ATTEMPTS = 3
UNREADY_TERMINATE_BACKOFF_BASE_SECONDS = 1.0

# Recoverable infra errors Modal surfaces when filesystem snapshotting times out or loses its
# connection (e.g. the command router's "Deadline exceeded"). These usually succeed on retry, so
# Temporal should retry them rather than treating them as hard snapshot failures.
TRANSIENT_SNAPSHOT_ERRORS: tuple[type[BaseException], ...] = (
    ModalTimeoutError,
    ModalConnectionError,
    ModalServiceError,
    TimeoutError,
    ConnectionError,
    asyncio.CancelledError,
)

DIRECTORY_SNAPSHOT_TIMEOUT_SECONDS = 240

PROXY_RATE_LIMIT_MARKERS = ("too many requests",)
PROXY_UNAVAILABLE_MARKERS = ("bad gateway", "service unavailable", "gateway timeout")
PROXY_ERROR_TYPES: tuple[type[BaseException], ...] = (SocksProxyError, requests.exceptions.ProxyError)
_MAX_PROXY_ERROR_CHAIN_DEPTH = 10
# The proxy answers a refused CONNECT with a bare status line ("502 Bad gateway"), which
# python_socks re-raises verbatim. This runs against every exception in the chain, not just the
# proxy types, because the wrapper a gateway status arrives in is not guaranteed to be one of
# them. To make that safe it matches the whole message and bounds the reason phrase to the three
# words a real one takes at most, so provider prose that merely opens with a number ("500 lines
# of output were truncated") is not read as a control-plane failure. A status buried inside a
# longer message is left to `error_code` or the markers below.
_PROXY_STATUS_LINE = re.compile(r"\s*(\d{3})\s+[A-Za-z]+(?: [A-Za-z]+){0,2}\s*")
# A proxy error wraps the CONNECT reply in its own prose ("Tunnel connection failed: 500
# Internal Server Error"), so the status has to be read out of the middle of the message.
_EMBEDDED_PROXY_STATUS = re.compile(r"\b([45]\d{2})\b")

ControlPlaneFailure = Literal["rate_limited", "unavailable"]

RUNNING_STATUS_CACHE_SECONDS = 10.0
MODAL_LAUNCH_PREPARATION_TIMEOUT_SECONDS = 120
MODAL_INLINE_COMMAND_MAX_BYTES = 60_000


def _launch_preparation_failed_stage(stderr: str) -> str:
    stage = re.search(
        r"^__posthog_launch_preparation_failed=(install|bundled_skills|preflight|daemon_session)$",
        stderr,
        re.MULTILINE,
    )
    return stage.group(1) if stage else "unknown"


def _classify_control_plane_failure(error: BaseException) -> ControlPlaneFailure | None:
    """Classify one error as a refusal by the control plane, reading its status where it has one.

    python_socks re-raises a non-200 CONNECT reply as ``ProxyError(error_code=<status>)``, so
    the status is structured. ``requests`` proxy errors carry it in the message only.
    """
    message = str(error)
    status = getattr(error, "error_code", None)
    if not isinstance(status, int) and isinstance(error, PROXY_ERROR_TYPES):
        status_line = _PROXY_STATUS_LINE.fullmatch(message)
        status = int(status_line.group(1)) if status_line else None
    # A proxy error only ever wraps a CONNECT reply, never command output, so its message is
    # safe to search for a status the wrapper did not expose structurally.
    if status is None and isinstance(error, PROXY_ERROR_TYPES):
        embedded = _EMBEDDED_PROXY_STATUS.search(message)
        status = int(embedded.group(1)) if embedded else None

    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return "rate_limited"
    if status is not None and 500 <= status < 600:
        return "unavailable"
    # A proxy that names the reason but not the status.
    if isinstance(error, PROXY_ERROR_TYPES):
        folded = message.casefold()
        if any(marker in folded for marker in PROXY_RATE_LIMIT_MARKERS):
            return "rate_limited"
        if any(marker in folded for marker in PROXY_UNAVAILABLE_MARKERS):
            return "unavailable"
    return None


def _classify_control_plane_failure_chain(error: BaseException) -> ControlPlaneFailure | None:
    seen: set[int] = set()
    current: BaseException | None = error
    for _ in range(_MAX_PROXY_ERROR_CHAIN_DEPTH):
        if current is None or id(current) in seen:
            return None
        seen.add(id(current))
        failure = _classify_control_plane_failure(current)
        if failure is not None:
            return failure
        current = current.__cause__ or current.__context__
    return None


def _raise_if_proxy_failure(error: BaseException, sandbox_id: str | None, operation: str) -> None:
    """Re-raise a control-plane refusal as the matching retryable, uncaptured error.

    Returns without raising when the failure is not the control plane's, so the caller's own
    classification still runs.
    """
    failure = _classify_control_plane_failure_chain(error)
    if failure is None:
        return
    context = {"sandbox_id": sandbox_id, "operation": operation}
    if failure == "rate_limited":
        raise SandboxRateLimitedError("Sandbox control plane is rate limited", context) from error
    raise SandboxControlPlaneUnavailableError("Sandbox control plane is unavailable", context) from error


# Heavy, reproducible directories to prune before retrying a snapshot that hit Modal's
# 1M-file cap. Each is a package cache or install tree the resume sandbox rebuilds, so
# dropping them shrinks the file count without losing the run's own work.
SNAPSHOT_PRUNE_DIR_NAMES = (
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pnpm-store",
    ".cache",
    ".pytest_cache",
    ".mypy_cache",
)
SNAPSHOT_PRUNE_TIMEOUT_SECONDS = 90


def _is_snapshot_file_cap_error(error: BaseException) -> bool:
    """Whether Modal's ``ResourceExhaustedError`` is the permanent >1M-file snapshot cap
    rather than a generic (retryable) quota/rate-limit ``RESOURCE_EXHAUSTED``.

    ``ResourceExhaustedError`` is Modal's generic gRPC RESOURCE_EXHAUSTED wrapper, so we
    key on the file-count message ("... snapshot contains more than 1000000 files") to avoid
    classifying a transient quota/rate-limit blip as a permanent, non-retryable failure.
    """
    message = str(error).lower()
    return "snapshot" in message and "more than" in message and "file" in message


# Modal's snapshot_filesystem default timeout is 55s, which multi-GB sandbox filesystems
# routinely exceed. The default fits the standalone snapshot activity's 10-minute budget;
# resume snapshots run under a 5-minute activity budget and pass a tighter per-call
# timeout (see create_resume_snapshot) so Modal's classified timeout fires before
# Temporal kills the attempt. Published-image snapshots (the prebaked dev-stack bake,
# with gigabytes of docker state) get a far larger budget bounded only by the bake
# activity timeout.
FILESYSTEM_SNAPSHOT_TIMEOUT_SECONDS = 8 * 60
PUBLISHED_IMAGE_SNAPSHOT_TIMEOUT_SECONDS = 30 * 60

_MODAL_NETWORK_POLICY_REJECTION_MARKERS = (
    "outbound_domain_allowlist",
    "outbound domain allowlist",
    "domain allowlist",
    "allowed domains",
)


def _is_modal_network_policy_rejection(error: BaseException) -> bool:
    if not isinstance(error, ModalInvalidError):
        return False
    message = str(error).casefold()
    return any(marker in message for marker in _MODAL_NETWORK_POLICY_REJECTION_MARKERS)


# Modal region mapping based on cloud deployment
MODAL_REGION_BY_DEPLOYMENT: dict[str | None, str] = {
    "EU": "eu-west",
    "US": "us-east",
}
DEFAULT_MODAL_REGION = "us-east"


def _sandbox_poll_result(sb: modal.Sandbox) -> str:
    try:
        return str(sb.poll())
    except Exception:
        return "unavailable"


def _get_modal_region() -> str:
    return MODAL_REGION_BY_DEPLOYMENT.get(CLOUD_DEPLOYMENT, DEFAULT_MODAL_REGION)


def _resource_create_kwargs(config: SandboxConfig) -> dict[str, object]:
    """Build the `cpu`/`memory` kwargs for ``modal.Sandbox.create``.

    `cpu_cores` / `memory_gb` are the limit (max). When the config is burstable, emit Modal's
    ``(request, limit)`` tuple form so the box is billed at ``max(request, actual)`` and can burst
    up to the limit; otherwise emit the flat scalar, which makes request == limit (fixed size).

    The burstable request floors come from the config's ``effective_*_request`` properties — the
    same values the usage ledger records — so what Modal reserves and what pricing bills can't
    diverge.
    """
    cpu_limit = float(config.cpu_cores)
    memory_limit_mb = int(config.memory_gb * 1024)
    if not config.burstable_resources:
        return {"cpu": cpu_limit, "memory": memory_limit_mb}

    return {
        "cpu": (config.effective_cpu_request_cores, cpu_limit),
        "memory": (config.effective_memory_request_mb, memory_limit_mb),
    }


def _sandbox_name(config: SandboxConfig) -> str:
    """A name no earlier create in this provision used, so a retry cannot collide with the sandbox it replaces.

    One provision makes several creates: every image candidate and every readiness recreate.
    Modal rejects a create when the name is held by a sandbox the same provision just made.
    Egress probes keep the fixed name because the probe runner looks them up by it.
    """
    if config.agent_egress_probe:
        return config.name
    return f"{config.name}-{uuid.uuid4().hex[:6]}"


LOCAL_MODAL_DOCKERFILES = {
    SandboxTemplate.DEFAULT_BASE: Path("products/tasks/backend/sandbox/images/Dockerfile.sandbox-base"),
    SandboxTemplate.NOTEBOOK_BASE: Path("products/tasks/backend/sandbox/images/Dockerfile.sandbox-notebook"),
    SandboxTemplate.VM_BASE: Path("products/tasks/backend/sandbox/images/Dockerfile.sandbox-vm"),
    SandboxTemplate.STREAMLIT_BASE: Path("products/tasks/backend/sandbox/images/Dockerfile.sandbox-streamlit"),
    SandboxTemplate.AUTORESEARCH_BASE: Path("products/tasks/backend/sandbox/images/Dockerfile.sandbox-autoresearch"),
}
LOCAL_MODAL_INSTALL_SKILLS_SCRIPT = Path("products/tasks/backend/sandbox/images/install-skills.sh")
LOCAL_MODAL_GIT_GUARD_SCRIPT = Path("products/tasks/backend/sandbox/images/git-guard.sh")
LOCAL_MODAL_GH_GUARD_SCRIPT = Path("products/tasks/backend/sandbox/images/gh-guard.sh")
LOCAL_MODAL_HOGLI_SHIM_SCRIPT = Path("products/tasks/backend/sandbox/images/hogli-shim.sh")
# The notebook image bakes the notebooks SQLV2 kernel and stamps its content hash,
# so a local build context needs the package and the module that computes the hash.
LOCAL_MODAL_NOTEBOOK_KERNEL_MODULE = Path("products/notebooks/backend/kernel_package.py")
LOCAL_MODAL_NOTEBOOK_KERNEL_DIR = Path("products/notebooks/backend/sandbox/kernel")
LOCAL_MODAL_CPU_BILLING_SAMPLER = Path("products/tasks/backend/sandbox/images/cpu_billing_sampler.py")
LOCAL_MODAL_MEMORY_WATCHDOG = Path("products/tasks/backend/sandbox/images/memory_watchdog.py")
# The base image builds the agent-shadow observer from source in its first stage.
LOCAL_MODAL_AGENT_SHADOW_DIR = Path("packages/agent/agent-shadow")


# One entry per registry-backed template, so a worker serving every template evicts nothing.
_image_ref_cache: TTLCache = TTLCache(maxsize=8, ttl=300)
_image_ref_lock = threading.Lock()


# Modal caches images by reference indefinitely. Falling back to the mutable
# `:master` tag therefore lets Modal keep serving a stale or broken image
# (e.g. one missing /scripts/node_modules/.bin/agent-server) forever, so we
# retry transient GHCR failures and otherwise fail closed.
_GHCR_RESOLVE_MAX_ATTEMPTS = 4
_GHCR_RESOLVE_BACKOFF_BASE_SECONDS = 1.0


class _ImageDigestResolutionError(Exception):
    """A single attempt to resolve the GHCR digest failed."""


def _resolve_image_digest_once(image: str) -> str:
    """Resolve ``image:master`` to an immutable ``image@sha256:...`` reference.

    Raises ``_ImageDigestResolutionError`` for non-200 responses or missing
    fields; network-level exceptions (``ConnectionError``, ``Timeout``, etc.)
    propagate as-is. The caller catches ``Exception`` in all cases, so we never
    fall back to the mutable ``:master`` tag.
    """
    image_repo = image.replace("ghcr.io/", "")

    token_resp = requests.get(
        f"https://ghcr.io/token?service=ghcr.io&scope=repository:{image_repo}:pull",
        timeout=10,
    )
    if token_resp.status_code != 200:
        raise _ImageDigestResolutionError(f"GHCR token request failed: status={token_resp.status_code}")

    token = token_resp.json().get("token")
    if not token:
        raise _ImageDigestResolutionError("GHCR token response missing token field")

    manifest_resp = requests.get(
        f"https://ghcr.io/v2/{image_repo}/manifests/master",
        headers={
            "Accept": "application/vnd.oci.image.index.v1+json",
            "Authorization": f"Bearer {token}",
        },
        timeout=10,
    )
    if manifest_resp.status_code != 200:
        raise _ImageDigestResolutionError(f"GHCR manifest request failed: status={manifest_resp.status_code}")

    digest = manifest_resp.headers.get("Docker-Content-Digest")
    if not digest:
        raise _ImageDigestResolutionError("GHCR manifest response missing Docker-Content-Digest header")

    return f"{image}@{digest}"


def _resolve_sandbox_image_reference(image: str) -> str:
    last_error: Exception | None = None
    for attempt in range(1, _GHCR_RESOLVE_MAX_ATTEMPTS + 1):
        try:
            reference = _resolve_image_digest_once(image)
            logger.info(f"Resolved sandbox image digest for {image} on attempt {attempt}: {reference}")
            return reference
        except Exception as e:
            last_error = e
            logger.warning(
                f"Failed to resolve sandbox image digest for {image} "
                f"(attempt {attempt}/{_GHCR_RESOLVE_MAX_ATTEMPTS}): {e}"
            )
            if attempt < _GHCR_RESOLVE_MAX_ATTEMPTS:
                time.sleep(_GHCR_RESOLVE_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))

    raise SandboxProvisionError(
        f"Could not resolve an immutable digest for {image}:master after "
        f"{_GHCR_RESOLVE_MAX_ATTEMPTS} attempts; refusing to fall back to the mutable "
        f":master tag because Modal caches images by reference indefinitely",
        {"image": image},
        cause=last_error if last_error is not None else RuntimeError("digest resolution failed"),
    )


@cached(cache=_image_ref_cache, lock=_image_ref_lock)
def _get_sandbox_image_reference(image: str = SANDBOX_IMAGE) -> str:
    """Resolve the sandbox image to an immutable digest pin.

    Modal caches sandbox images by reference indefinitely, so a mutable
    ``:master`` tag would let Modal keep serving a stale or broken image. We
    therefore retry transient GHCR failures with exponential backoff and, if
    resolution still fails, fail closed by raising ``SandboxProvisionError``
    (transient — the provisioning activity retries) rather than ever returning
    the floating tag. Successful resolutions are cached for ~5 minutes;
    failures are not cached and re-resolve on the next call.
    """
    return _resolve_sandbox_image_reference(image)


# Templates whose image bundles the agent-server at /scripts and can therefore
# take a live local dist overlay in DEBUG. Add new agent-server-bearing templates here.
AGENT_SERVER_TEMPLATES = frozenset(
    {SandboxTemplate.DEFAULT_BASE, SandboxTemplate.VM_BASE, SandboxTemplate.AUTORESEARCH_BASE}
)


@dataclass(frozen=True)
class ImageCandidate:
    """One entry of the ordered image-downgrade chain a sandbox is created from."""

    image: modal.Image
    label: str
    restored_from_snapshot: bool = False
    has_dev_stack: bool = False


def _merge_runtime_dependency_specs(name: str, existing: str, candidate: str) -> str:
    if existing == candidate:
        return existing

    try:
        NpmSpec(existing)
        NpmSpec(candidate)
    except ValueError as error:
        raise ValueError(
            f"Conflicting non-semver runtime dependency specs for {name}: {existing!r} and {candidate!r}"
        ) from error

    return f"{existing} {candidate}"


def _local_package_bin_link_commands(packages: tuple[LocalPackage, ...]) -> list[str]:
    commands: list[str] = []
    bin_root = "/scripts/node_modules/.bin"

    for package in packages:
        manifest = json.loads((package.source_path / "package.json").read_text())
        package_name = manifest.get("name")
        package_bin = manifest.get("bin", {})
        if not isinstance(package_name, str):
            continue
        if isinstance(package_bin, str):
            package_bin = {package_name.rsplit("/", 1)[-1]: package_bin}
        if not isinstance(package_bin, dict):
            continue

        for executable, target in package_bin.items():
            if not isinstance(executable, str) or not isinstance(target, str):
                continue
            target_path = f"../{package_name}/{target.removeprefix('./')}"
            executable_path = f"{bin_root}/{executable}"
            commands.append(f"ln -sfn {shlex.quote(target_path)} {shlex.quote(executable_path)}")

    return commands


def _attach_local_package_mounts(
    image: modal.Image, template: SandboxTemplate, *, install_dependencies: bool = True
) -> modal.Image:
    """Overlay each local package's built `dist/` dir onto the installed package
    via add_local_dir(copy=False). No-op unless `template` bundles the agent-server
    and local packages are available.

    Install external runtime dependencies that are missing from the published image
    before mounting the compiled output. The published package can lag behind a local
    branch, but running npm inside it would also process unpublished workspace packages.

    ``install_dependencies=False`` skips that npm-install build layer and attaches the
    mounts only. Sandbox filesystem snapshots (resume/repo snapshots, the published
    dev-stack image) cannot take Modal build steps — the image build fails and the
    sandbox loses the snapshot entirely — while the mounts are attached at create time
    without a build. Runtime dependencies a local branch added over the published
    package are then missing; that dev-only gap surfaces as an agent-server import
    error rather than silently forfeiting the snapshot.
    """
    if template not in AGENT_SERVER_TEMPLATES:
        return image
    packages = get_local_posthog_code_packages()
    if not packages:
        return image

    dependencies = get_local_package_runtime_dependencies(packages)
    if dependencies and not install_dependencies:
        logger.info(
            "Skipping local package dependency install on snapshot-derived image; attaching dist mounts only",
            extra={"packages": sorted(dependencies)},
        )
    elif dependencies:
        if any("@openai/codex" in package_dependencies for package_dependencies in dependencies.values()):
            image = image.apt_install("musl")

        runtime_dependencies: dict[str, str] = {}
        for package_dependencies in dependencies.values():
            for name, version in package_dependencies.items():
                if existing_version := runtime_dependencies.get(name):
                    runtime_dependencies[name] = _merge_runtime_dependency_specs(name, existing_version, version)
                    continue
                runtime_dependencies[name] = version

        dependency_json = json.dumps(runtime_dependencies, separators=(",", ":"), sort_keys=True)
        merge_manifest_script = (
            'const fs=require("fs");'
            'const path="/scripts/package.json";'
            'const manifest=JSON.parse(fs.readFileSync(path,"utf8"));'
            "const dependencies=JSON.parse(process.argv[1]);"
            "manifest.dependencies={...(manifest.dependencies||{}),...dependencies};"
            "fs.writeFileSync(path,JSON.stringify(manifest));"
        )
        install_command = (
            f"node -e {shlex.quote(merge_manifest_script)} {shlex.quote(dependency_json)} && "
            "npm install --prefix /scripts --package-lock=false "
            "--omit=dev --no-audit --no-fund"
        )
        image = image.run_commands(install_command)

    bin_link_commands = _local_package_bin_link_commands(packages)
    if bin_link_commands:
        image = image.run_commands(*bin_link_commands)

    for package in packages:
        image = image.add_local_dir(
            str(package.build_output_path),
            package.sandbox_build_output_path,
            copy=False,
        )
    return image


def _build_slim_template_image() -> modal.Image:
    """Inline image for SLIM_BASE: git + ca-certificates + node + uv + the CPU billing sampler, nothing else.

    Built and cached by Modal itself from debian_slim — no registry image, no CD publish
    pipeline, no digest pin to resolve. The first sandbox create after this definition
    changes pays a one-time Modal-side build; every create after that reuses the cached
    image layers.
    """
    # Modal caches each layer by its definition, so the apt packages below, nodejs included,
    # keep the versions of their first build. The ISO week in the first layer changes the
    # definition once a week, so the first create of each week rebuilds them from the newest packages.
    year, week, _ = datetime.now(UTC).isocalendar()
    return (
        modal.Image.debian_slim()
        .run_commands(f"echo 'Refresh the apt packages for {year}-W{week:02d}'")
        # bash is required by the NodeSource setup script below; debian_slim doesn't guarantee it.
        .apt_install("git", "ca-certificates", "curl", "bash")
        .run_commands(
            f"curl -fsSL https://deb.nodesource.com/setup_{SANDBOX_SLIM_NODE_MAJOR}.x | bash -",
            "apt-get install -y --no-install-recommends nodejs",
            "rm -rf /var/lib/apt/lists/*",
            "npm install -g corepack@0.36.0",
        )
        .dockerfile_commands(
            [f"COPY --from={SANDBOX_SLIM_UV_IMAGE} /uv /uvx /usr/local/bin/"],
        )
        # start_cpu_billing_sampler runs this script for every provider. Without it in the image,
        # no billing state file exists and read_billed_cpu_usage_usec fails for each slim sandbox.
        .add_local_file(
            str(Path(settings.BASE_DIR) / "products/tasks/backend/sandbox/images/cpu_billing_sampler.py"),
            CPU_BILLING_SAMPLER_PATH,
            copy=True,
        )
        .run_commands(f"chmod +x {CPU_BILLING_SAMPLER_PATH} && {CPU_BILLING_SAMPLER_PATH} --check")
    )


def _build_canvas_template_image() -> modal.Image:
    # The builder directory is baked in beside the npm dependencies, so a build
    # only ships its project payload into the sandbox. node resolves
    # /scripts/node_modules from the script's parent.
    builder_dir = Path(settings.CANVAS_BUILDER_DIR)
    return (
        _build_slim_template_image()
        .add_local_file(str(builder_dir / "package.json"), "/scripts/package.json", copy=True)
        .add_local_file(str(builder_dir / "package-lock.json"), "/scripts/package-lock.json", copy=True)
        .run_commands("npm ci --prefix /scripts --omit=dev --no-audit --no-fund")
        .add_local_dir(
            str(builder_dir),
            "/scripts/canvas-builder",
            copy=True,
            ignore=["node_modules", "package.json", "package-lock.json"],
        )
    )


def _pep723_script_header(script: Path) -> str:
    """The ``# /// script`` metadata block of a PEP 723 script, including its delimiters."""
    lines = script.read_text().splitlines()
    try:
        start = lines.index("# /// script")
        end = lines.index("# ///", start + 1)
    except ValueError:
        raise ValueError(f"{script} has no PEP 723 '# /// script' block") from None
    return "\n".join(lines[start : end + 1]) + "\n"


def _build_stamphog_review_template_image() -> modal.Image:
    # Only the header is baked, not the whole engine script, so the layer rebuilds when the
    # pins change and not on every engine edit. uv keys its package cache by requirement, so a
    # header-only script fills the same cache entries the real engine resolves against. PyPI
    # stays on the review egress allowlist, so a pin that drifted past this image still installs.
    header = _pep723_script_header(Path(settings.STAMPHOG_REVIEW_ENGINE_SCRIPT))
    # Modal turns each command into one Dockerfile RUN line, so the multi-line header travels as
    # base64 on a single line.
    encoded_header = base64.b64encode(header.encode()).decode()
    warm_script = "/opt/stamphog-review-deps.py"
    return (
        _build_slim_template_image()
        .env({"UV_CACHE_DIR": SANDBOX_STAMPHOG_UV_CACHE_DIR})
        .run_commands(
            f"echo {encoded_header} | base64 -d > {warm_script}",
            f"uv sync --no-config --script {warm_script}",
        )
    )


# One entry per template, so a worker serving every template evicts nothing.
_template_image_cache: TTLCache = TTLCache(maxsize=8, ttl=300)
_template_image_lock = threading.Lock()


@cached(cache=_template_image_cache, lock=_template_image_lock)
def get_template_base_image(template: SandboxTemplate) -> modal.Image:
    """The template's base image without local dev mounts — safe to extend with further layers."""
    if template == SandboxTemplate.SLIM_BASE:
        # Built inline (see _build_slim_template_image), never from a registry or a local
        # Dockerfile build context — same image in DEBUG and in production.
        return _build_slim_template_image()
    if template == SandboxTemplate.CANVAS_BUILD:
        return _build_canvas_template_image()
    if template == SandboxTemplate.STAMPHOG_REVIEW:
        return _build_stamphog_review_template_image()

    registry_image = {
        SandboxTemplate.DEFAULT_BASE: SANDBOX_BASE_IMAGE,
        SandboxTemplate.NOTEBOOK_BASE: SANDBOX_NOTEBOOK_IMAGE,
        SandboxTemplate.VM_BASE: SANDBOX_VM_IMAGE,
        SandboxTemplate.STREAMLIT_BASE: SANDBOX_STREAMLIT_IMAGE,
        SandboxTemplate.AUTORESEARCH_BASE: SANDBOX_AUTORESEARCH_IMAGE,
    }.get(template)
    if registry_image is None:
        raise ValueError(f"Unknown template: {template}")

    if settings.DEBUG:
        published_reference = _published_image_for_checkout(registry_image, LOCAL_MODAL_DOCKERFILES[template])
        if published_reference is not None:
            return modal.Image.from_registry(published_reference)
        dockerfile_path, context_dir = _prepare_local_modal_build_context(template)
        return modal.Image.from_dockerfile(dockerfile_path, context_dir=context_dir, ignore=[])
    image_reference = resolve_template_base_image_reference(template)
    if image_reference is None:
        raise ValueError(f"Template does not use a registry image: {template}")
    return modal.Image.from_registry(image_reference)


def _published_image_for_checkout(registry_image: str, dockerfile: Path) -> str | None:
    if settings.SANDBOX_FORCE_LOCAL_IMAGE_BUILD:
        logger.info(f"Building {registry_image} locally: SANDBOX_FORCE_LOCAL_IMAGE_BUILD is set")
        return None
    try:
        reference, revision = _published_master_image(registry_image)
        inputs = [str(dockerfile.parent), *_copied_paths((Path(settings.BASE_DIR) / dockerfile).read_text())]
        diff = _git("diff", "--unified=0", revision, "--", *inputs)
    except Exception as error:
        logger.info(f"Building {registry_image} locally: no published image for this checkout ({error})")
        return None
    if not _diff_changes_only_agent_pin(diff):
        logger.info(f"Building {registry_image} locally: inputs differ from {revision[:12]}")
        return None
    logger.info(f"Pulling {reference}, built from {revision[:12]}")
    return reference


def _published_master_image(image: str) -> tuple[str, str]:
    repository = image.removeprefix("ghcr.io/")
    registry = f"https://ghcr.io/v2/{repository}"
    token = requests.get(
        f"https://ghcr.io/token?service=ghcr.io&scope=repository:{repository}:pull", timeout=10
    ).json()["token"]
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.oci.image.index.v1+json,application/vnd.oci.image.manifest.v1+json",
    }
    index_response = requests.get(f"{registry}/manifests/master", headers=headers, timeout=10)
    index_response.raise_for_status()
    manifest_digest = next(
        manifest["digest"]
        for manifest in index_response.json()["manifests"]
        if manifest["platform"] == {"architecture": "amd64", "os": "linux"}
    )
    manifest_response = requests.get(f"{registry}/manifests/{manifest_digest}", headers=headers, timeout=10)
    manifest_response.raise_for_status()
    config_digest = manifest_response.json()["config"]["digest"]
    config_response = requests.get(f"{registry}/blobs/{config_digest}", headers=headers, timeout=10)
    config_response.raise_for_status()
    revision = config_response.json()["config"]["Labels"]["org.opencontainers.image.revision"]
    return f"{image}@{index_response.headers['Docker-Content-Digest']}", revision


_AGENT_PIN_ARGS = ("ARG AGENT_VERSION=", "ARG AGENT_TARBALL_SHA256=")


def _copied_paths(dockerfile: str) -> list[str]:
    paths: list[str] = []
    for line in dockerfile.splitlines():
        words = line.split()
        if not words or words[0].upper() not in ("COPY", "ADD"):
            continue
        if any(word.startswith("--from=") for word in words):
            continue
        paths.extend(word for word in words[1:-1] if not word.startswith("--"))
    return paths


def _diff_changes_only_agent_pin(diff: str) -> bool:
    in_header = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_header = True
        elif line.startswith("@@"):
            in_header = False
        elif in_header:
            if not line.startswith(("index ", "--- ", "+++ ")):
                return False
        elif not line.startswith(("+", "-")) or not line[1:].startswith(_AGENT_PIN_ARGS):
            return False
    return True


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=settings.BASE_DIR, capture_output=True, text=True, check=True, timeout=10
    )
    return result.stdout.strip()


def _get_template_image(template: SandboxTemplate) -> modal.Image:
    return _attach_local_package_mounts(get_template_base_image(template), template)


def resolve_template_base_image(template: SandboxTemplate) -> modal.Image:
    # Undecorated import surface: the @cached wrapper on get_template_base_image trips
    # mypy's cross-module attribute resolution intermittently, so external callers import this.
    return get_template_base_image(template)


def resolve_template_base_image_reference(template: SandboxTemplate, *, use_cache: bool = True) -> str | None:
    if settings.DEBUG:
        return None

    registry_image = {
        SandboxTemplate.DEFAULT_BASE: SANDBOX_BASE_IMAGE,
        SandboxTemplate.NOTEBOOK_BASE: SANDBOX_NOTEBOOK_IMAGE,
        SandboxTemplate.VM_BASE: SANDBOX_VM_IMAGE,
        SandboxTemplate.STREAMLIT_BASE: SANDBOX_STREAMLIT_IMAGE,
        SandboxTemplate.AUTORESEARCH_BASE: SANDBOX_AUTORESEARCH_IMAGE,
    }.get(template)
    if registry_image is None:
        raise ValueError(f"Template does not use a registry image: {template}")
    return (
        _get_sandbox_image_reference(registry_image) if use_cache else _resolve_sandbox_image_reference(registry_image)
    )


@lru_cache(maxsize=3)
def _prepare_local_modal_build_context(template: SandboxTemplate) -> tuple[str, str]:
    dockerfile_relative_path = LOCAL_MODAL_DOCKERFILES.get(template)
    if dockerfile_relative_path is None:
        raise ValueError(f"Unknown template: {template}")

    base_dir = Path(settings.BASE_DIR)
    source_dockerfile_path = base_dir / dockerfile_relative_path
    if not source_dockerfile_path.exists():
        raise FileNotFoundError(f"Dockerfile not found at {source_dockerfile_path}")

    context_dir = Path(tempfile.mkdtemp(prefix=f"posthog-modal-build-{template.value}-"))
    destination_dockerfile_path = context_dir / dockerfile_relative_path
    destination_dockerfile_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_dockerfile_path, destination_dockerfile_path)

    # Both base and notebook Dockerfiles COPY the git and gh guards, so include
    # them in every local build context.
    destination_git_guard_path = context_dir / LOCAL_MODAL_GIT_GUARD_SCRIPT
    destination_git_guard_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(base_dir / LOCAL_MODAL_GIT_GUARD_SCRIPT, destination_git_guard_path)
    destination_gh_guard_path = context_dir / LOCAL_MODAL_GH_GUARD_SCRIPT
    destination_gh_guard_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(base_dir / LOCAL_MODAL_GH_GUARD_SCRIPT, destination_gh_guard_path)

    if template in {SandboxTemplate.DEFAULT_BASE, SandboxTemplate.VM_BASE}:
        destination_sampler_path = context_dir / LOCAL_MODAL_CPU_BILLING_SAMPLER
        destination_sampler_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(base_dir / LOCAL_MODAL_CPU_BILLING_SAMPLER, destination_sampler_path)
        shutil.copy2(base_dir / LOCAL_MODAL_MEMORY_WATCHDOG, context_dir / LOCAL_MODAL_MEMORY_WATCHDOG)

    if template == SandboxTemplate.DEFAULT_BASE:
        for relative_path in (
            "products/signals/scripts/score_assignees.py",
            "products/tasks/backend/sandbox/images/build_assignee_evidence.py",
        ):
            destination = context_dir / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(base_dir / relative_path, destination)
        shutil.copytree(
            base_dir / "packages/owners-yaml/owners_yaml",
            context_dir / "packages/owners-yaml/owners_yaml",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        filesystem_script = Path("products/tasks/backend/sandbox/images/task_filesystem.py")
        shutil.copy2(base_dir / filesystem_script, context_dir / filesystem_script)
        destination_hogli_shim_path = context_dir / LOCAL_MODAL_HOGLI_SHIM_SCRIPT
        destination_hogli_shim_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(base_dir / LOCAL_MODAL_HOGLI_SHIM_SCRIPT, destination_hogli_shim_path)

        source_install_script_path = base_dir / LOCAL_MODAL_INSTALL_SKILLS_SCRIPT
        destination_install_script_path = context_dir / LOCAL_MODAL_INSTALL_SKILLS_SCRIPT
        destination_install_script_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_install_script_path, destination_install_script_path)

        # Refresh dist/skills if out of date so the context picks up the
        # latest rendered output.
        LocalSkillsCache(base_dir).ensure_built()
        populate_skills_directory(context_dir / LOCAL_BUILT_SKILLS_PATH, base_dir=base_dir)

        shutil.copytree(base_dir / LOCAL_MODAL_AGENT_SHADOW_DIR, context_dir / LOCAL_MODAL_AGENT_SHADOW_DIR)

    elif template == SandboxTemplate.NOTEBOOK_BASE:
        destination_kernel_module_path = context_dir / LOCAL_MODAL_NOTEBOOK_KERNEL_MODULE
        destination_kernel_module_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(base_dir / LOCAL_MODAL_NOTEBOOK_KERNEL_MODULE, destination_kernel_module_path)
        # A checkout that ran the tests locally has bytecode here, and this context
        # bypasses .dockerignore, so drop it rather than bake it into the image.
        shutil.copytree(
            base_dir / LOCAL_MODAL_NOTEBOOK_KERNEL_DIR,
            context_dir / LOCAL_MODAL_NOTEBOOK_KERNEL_DIR,
            ignore=shutil.ignore_patterns("__pycache__"),
        )

    elif template == SandboxTemplate.STREAMLIT_BASE:
        # Copy all sibling files (streamlit_auth_proxy.py, etc.)
        # needed by COPY instructions in the Dockerfile
        source_images_dir = source_dockerfile_path.parent
        dest_images_dir = destination_dockerfile_path.parent
        for sibling in source_images_dir.iterdir():
            if sibling.is_file() and sibling != source_dockerfile_path:
                shutil.copy2(sibling, dest_images_dir / sibling.name)

    return str(destination_dockerfile_path), str(context_dir)


class ModalSandbox(AgentServerLaunchMixin):
    """
    Modal-based sandbox for production use.
    A box in the cloud. Sand optional.
    """

    id: str
    config: SandboxConfig
    _sandbox: modal.Sandbox
    _app: modal.App
    _sandbox_url: str | None
    _running_status_expires_at: float = 0.0
    provision_diagnostics: SandboxProvisionDiagnostics | None
    DEFAULT_APP_NAME = DEFAULT_MODAL_APP_NAME
    NOTEBOOK_APP_NAME = NOTEBOOK_MODAL_APP_NAME
    STREAMLIT_APP_NAME = STREAMLIT_MODAL_APP_NAME
    SELF_DRIVING_APP_NAME = SELF_DRIVING_MODAL_APP_NAME

    def __init__(self, sandbox: modal.Sandbox, config: SandboxConfig, sandbox_url: str | None = None):
        self.id = sandbox.object_id
        self.config = config
        self._sandbox = sandbox
        self._app = type(self)._get_app_for_config(config)
        self._sandbox_url = sandbox_url
        self._running_status_expires_at = 0.0
        self.provision_diagnostics = None
        self._destroyed = False

    def _validate_agent_server_launch(self) -> None:
        if self.config.agent_egress_probe:
            raise RuntimeError("Egress probe sandboxes cannot launch an agent server")
        if not self._is_running_cached():
            raise RuntimeError("Sandbox not in running state.")

    def _wrap_agent_server_command(self, command: str) -> str:
        return f"/usr/bin/python3 -I {TASK_FILESYSTEM_SCRIPT} enter -- {command}"

    def _prepare_task_filesystem(self) -> None:
        if self.config.template not in {
            SandboxTemplate.DEFAULT_BASE,
            SandboxTemplate.AUTORESEARCH_BASE,
            SandboxTemplate.VM_BASE,
        }:
            return
        if (self.config.metadata or {}).get("purpose") == "dev_stack_image_bake":
            return
        enabled = settings.TASKS_SANDBOX_PERSISTENT_FILESYSTEM_ENABLED
        if self.config.snapshot_restored:
            result = self.execute(f"test -f {TASK_FILESYSTEM_VERSION} && printf 1", timeout_seconds=30)
            enabled = result.exit_code == 0 and result.stdout == "1"
        elif enabled:
            result = self.execute(
                "test -d /opt/posthog/task-home && test ! -L /opt/posthog/task-home && printf 1", timeout_seconds=30
            )
            enabled = result.exit_code == 0 and result.stdout == "1"
        if not enabled:
            return
        self._write_required_file(TASK_FILESYSTEM_SCRIPT, read_task_filesystem_script())
        result = self.execute(
            f"/usr/bin/python3 -I {TASK_FILESYSTEM_SCRIPT} initialize {self._sandbox_runtime()}", timeout_seconds=120
        )
        if result.exit_code != 0:
            raise RuntimeError(f"Task filesystem initialization failed: {result.stderr[-2000:]}")

    def _sandbox_runtime(self) -> str | None:
        return "vm" if self.config.is_vm else "gvisor"

    def _agent_server_preflight(self, allowed_domains: list[str] | None) -> AgentServerPreflight:
        script = build_modal_agent_server_launch_script(
            allowed_domains,
            bundled_skills_clear_command=build_bundled_skills_clear_command(),
            preflight_lines=build_agent_server_preflight_lines(
                probe_health=self._agent_server_reuse_enabled(),
                executable_paths=(),
                probe_memory_watchdog=settings.TASKS_SANDBOX_MEMORY_WATCHDOG_ENABLED,
            ),
        )
        timeout_seconds = MODAL_LAUNCH_PREPARATION_TIMEOUT_SECONDS + AGENT_SERVER_PREFLIGHT_TIMEOUT_SECONDS
        encoded_script = base64.b64encode(script.encode()).decode()
        command = (
            "script_path=$(mktemp /tmp/posthog-launch-preparation-XXXXXXXX) && "
            f'printf %s {encoded_script} | base64 -d > "$script_path" && bash "$script_path"'
        )

        def run() -> ExecutionResult:
            if len(command.encode()) <= MODAL_INLINE_COMMAND_MAX_BYTES:
                return self.execute(command, timeout_seconds=timeout_seconds)
            script_path = f"/tmp/posthog-launch-preparation-{uuid.uuid4().hex}.sh"
            self._write_required_file(script_path, script.encode())
            return self.execute(f"bash {shlex.quote(script_path)}", timeout_seconds=timeout_seconds)

        result, total_ms = self._run_launch_preparation(
            run, completed_exit_codes=(0, AGENT_SERVER_PREFLIGHT_CREDENTIAL_EXIT_CODE)
        )
        if _launch_preparation_failed_stage(result.stderr) == "bundled_skills":
            raise RuntimeError(f"Failed to clear bundled skills in sandbox {self.id}: {result.stderr}")
        if result.exit_code != AGENT_SERVER_PREFLIGHT_CREDENTIAL_EXIT_CODE:
            self._finish_launch_preparation(result, upload_ms=0, total_ms=total_ms)
        preflight = self._read_agent_server_preflight(result, (), allowed_domains)
        if AGENT_SERVER_PREFLIGHT_REUSE_MARKER in result.stdout.splitlines():
            return preflight
        return dataclasses.replace(preflight, launch_prepared=True)

    def _prepare_agent_server_launch(self, allowed_domains: list[str] | None) -> None:
        script_path = f"/tmp/posthog-launch-preparation-{uuid.uuid4().hex}.sh"
        upload_ms = 0

        def upload_and_run() -> ExecutionResult:
            nonlocal upload_ms
            started_at = time.monotonic()
            self._write_required_file(script_path, build_modal_launch_preparation_script(allowed_domains).encode())
            upload_ms = round((time.monotonic() - started_at) * 1000)
            return self.execute(
                f"bash {shlex.quote(script_path)}", timeout_seconds=MODAL_LAUNCH_PREPARATION_TIMEOUT_SECONDS
            )

        result, total_ms = self._run_launch_preparation(upload_and_run, completed_exit_codes=(0,))
        self._finish_launch_preparation(result, upload_ms=upload_ms, total_ms=total_ms)

    def _run_launch_preparation(
        self, run: Callable[[], ExecutionResult], *, completed_exit_codes: tuple[int, ...]
    ) -> tuple[ExecutionResult, int]:
        started_at = time.monotonic()
        result: ExecutionResult | None = None
        try:
            result = run()
        finally:
            total_ms = round((time.monotonic() - started_at) * 1000)
            completed = result is not None and result.exit_code in completed_exit_codes
            record_launch_preparation_ms(total_ms, "COMPLETED" if completed else "FAILED")
        return result, total_ms

    def _finish_launch_preparation(self, result: ExecutionResult, *, upload_ms: int, total_ms: int) -> None:
        timings = {
            stage: int(duration)
            for stage, duration in re.findall(
                r"^__posthog_launch_preparation_(install_ms|daemon_session_ms)=(\d+)$", result.stdout, re.MULTILINE
            )
        }
        logger.info(
            "Modal launch preparation finished in sandbox %s: upload_ms=%d install_ms=%s "
            "daemon_session_ms=%s total_ms=%d exit_code=%d",
            self.id,
            upload_ms,
            timings.get("install_ms"),
            timings.get("daemon_session_ms"),
            total_ms,
            result.exit_code,
        )
        if result.exit_code != 0:
            preparation_stage = _launch_preparation_failed_stage(result.stderr)
            agentsh_log = ""
            if preparation_stage == "daemon_session":
                try:
                    agentsh_log = self.execute(
                        "tail -c 2000 /var/log/agentsh/agentsh.log 2>/dev/null || true", timeout_seconds=5
                    ).stdout[-2000:]
                except Exception:
                    logger.warning("Failed to read agentsh diagnostics in sandbox %s", self.id, exc_info=True)
                logger.error(
                    "Modal launch preparation failed in sandbox %s; stderr=%r agentsh_log=%r",
                    self.id,
                    result.stderr[-1000:],
                    agentsh_log,
                )
            raise SandboxExecutionError(
                "Failed to prepare agent-server launch",
                {
                    "sandbox_id": self.id,
                    "preparation_stage": preparation_stage,
                    "exit_code": result.exit_code,
                    "stderr": result.stderr[-1000:],
                    "agentsh_log": agentsh_log,
                },
                cause=RuntimeError("Modal launch preparation failed"),
            )

    @property
    def sandbox_url(self) -> str | None:
        """Return the URL for connecting to the agent server, or None if not available."""
        return self._sandbox_url

    @classmethod
    def _template_app_name(cls, template: SandboxTemplate) -> str | None:
        """App a template owns outright, or None when it shares the general-purpose apps.

        Notebook and Streamlit boxes are their own products with their own images, so they stay
        in their own app whatever the workload — neither is ever self-driving.
        """
        if template == SandboxTemplate.NOTEBOOK_BASE:
            return cls.NOTEBOOK_APP_NAME
        if template == SandboxTemplate.STREAMLIT_BASE:
            return cls.STREAMLIT_APP_NAME
        return None

    @classmethod
    def _get_app_for_template(cls, template: SandboxTemplate) -> modal.App:
        """App for a template alone, ignoring workload. For image builds, where the built image
        is visible to every app in the workspace and so has no workload of its own."""
        return modal.App.lookup(cls._template_app_name(template) or cls.DEFAULT_APP_NAME, create_if_missing=True)

    @classmethod
    def _get_app_for_config(cls, config: SandboxConfig) -> modal.App:
        """App that owns this sandbox: the template's when it has one, otherwise the workload's."""
        app_name = cls._template_app_name(config.template)
        if app_name is None and config.workload == SandboxWorkload.SELF_DRIVING:
            app_name = cls.SELF_DRIVING_APP_NAME
        return modal.App.lookup(app_name or cls.DEFAULT_APP_NAME, create_if_missing=True)

    @classmethod
    def create(cls, config: SandboxConfig) -> ModalSandbox:
        if config.agent_egress_probe or config.agent_egress_observation:
            SandboxConfig.model_validate(config.model_dump())
        sb: modal.Sandbox | None = None
        try:
            modal.enable_output()
            try:
                app = cls._get_app_for_config(config)
            except Exception as e:
                _raise_if_proxy_failure(e, None, "lookup")
                raise
            base_image = (
                modal.Image.from_registry(config.base_image_reference)
                if config.base_image_reference
                else _get_template_image(config.template)
            )
            custom_image_bare: modal.Image | None = None
            custom_image: modal.Image | None = None
            custom_image_failure: str | None = None
            if config.custom_image_name:
                try:
                    if config.custom_image_name == DEV_STACK_IMAGE_NAME:
                        target = (
                            DevStackImageTarget.objects.using("default")
                            .filter(region=get_instance_region() or "DEV", name=DEV_STACK_IMAGE_NAME)
                            .first()
                        )
                        if target is not None:
                            if not target.active_image_id:
                                raise RuntimeError("No verified dev-stack image is active")
                            custom_image_bare = modal.Image.from_id(target.active_image_id)
                        else:
                            custom_image_bare = modal.Image.from_name(config.custom_image_name)
                    else:
                        custom_image_bare = modal.Image.from_name(config.custom_image_name)
                    # The prebaked dev-stack image is a published sandbox filesystem snapshot,
                    # which Modal cannot layer build steps on — mount-only overlay for it.
                    custom_image = _attach_local_package_mounts(
                        custom_image_bare,
                        config.template,
                        install_dependencies=config.custom_image_name != DEV_STACK_IMAGE_NAME,
                    )
                except Exception as e:
                    custom_image_failure = f"custom image {config.custom_image_name} unavailable"
                    logger.warning(f"Failed to load custom image {config.custom_image_name}: {e}")
                    capture_exception(e)
            config.snapshot_restored = False
            config.image_fallback = None
            snapshot_external_id: str | None = None
            # No default-fill: a directory snapshot must arrive with an explicit allowed mount
            # path, or the mount below is refused. Defaulting here would silently re-target a
            # snapshot that upstream validation invalidated (mount path stripped).
            snapshot_mount_path: str | None = config.snapshot_mount_path
            snapshot_image: modal.Image | None = None

            if config.resume_snapshot_external_id:
                snapshot_external_id = config.resume_snapshot_external_id
                try:
                    snapshot_image = modal.Image.from_id(config.resume_snapshot_external_id)
                except Exception as e:
                    logger.warning(f"Failed to load resume snapshot image {config.resume_snapshot_external_id}: {e}")
                    capture_exception(e)
            elif config.snapshot_external_id:
                snapshot_external_id = config.snapshot_external_id
                try:
                    snapshot_image = modal.Image.from_id(config.snapshot_external_id)
                except Exception as e:
                    logger.warning(f"Failed to load snapshot image {config.snapshot_external_id}: {e}")
                    capture_exception(e)
            elif config.snapshot_id:
                snapshot = SandboxSnapshot.objects.get(id=config.snapshot_id)
                if snapshot.status == SandboxSnapshot.Status.COMPLETE:
                    snapshot_external_id = snapshot.external_id
                    try:
                        snapshot_image = modal.Image.from_id(snapshot.external_id)
                    except Exception as e:
                        logger.warning(f"Failed to load snapshot image {snapshot.external_id}: {e}")
                        capture_exception(e)

            # Creation candidates, best first. Each later entry is a downgrade attempted only
            # when creating from the previous image fails (e.g. its overlay image build errors),
            # so a broken overlay costs the local packages, never the snapshot or custom image.
            candidates: list[ImageCandidate] = []
            requested_dev_stack = config.is_dev_stack_image
            if snapshot_image is not None and config.resume_snapshot_external_id is None:
                overlaid_snapshot = _attach_local_package_mounts(
                    snapshot_image, config.template, install_dependencies=False
                )
                if overlaid_snapshot is not snapshot_image:
                    candidates.append(
                        ImageCandidate(
                            overlaid_snapshot,
                            f"snapshot image {snapshot_external_id} with local package overlay",
                            restored_from_snapshot=True,
                            has_dev_stack=requested_dev_stack,
                        )
                    )
                candidates.append(
                    ImageCandidate(
                        snapshot_image,
                        f"snapshot image {snapshot_external_id}",
                        restored_from_snapshot=True,
                        has_dev_stack=requested_dev_stack,
                    )
                )
            if custom_image is not None and custom_image_bare is not None:
                if custom_image is not custom_image_bare:
                    candidates.append(
                        ImageCandidate(
                            custom_image,
                            f"custom image {config.custom_image_name} with local package overlay",
                            has_dev_stack=requested_dev_stack,
                        )
                    )
                candidates.append(
                    ImageCandidate(
                        custom_image_bare,
                        f"custom image {config.custom_image_name}",
                        has_dev_stack=requested_dev_stack,
                    )
                )
            candidates.append(ImageCandidate(base_image, "base image"))
            if config.require_snapshot:
                if snapshot_image is None or config.resume_snapshot_external_id is not None:
                    raise RuntimeError("The required filesystem snapshot could not be loaded")
                candidates = [
                    ImageCandidate(
                        snapshot_image, f"snapshot image {snapshot_external_id}", restored_from_snapshot=True
                    )
                ]

            secrets = []
            if config.environment_variables:
                env_dict = cast(dict[str, str | None], config.environment_variables)
                secret = modal.Secret.from_dict(env_dict)
                secrets.append(secret)

            region = _get_modal_region()

            create_kwargs: dict[str, object] = {
                "app": app,
                "timeout": config.ttl_seconds,
                **_resource_create_kwargs(config),
                "region": region,
                "verbose": True,
                "readiness_probe": modal.Probe.with_exec("true", interval_ms=READINESS_PROBE_INTERVAL_MS),
            }

            if config.is_vm:
                create_kwargs["experimental_options"] = {"vm_runtime": True}

            if config.agent_egress_probe or config.agent_egress_observation:
                create_kwargs["experimental_options"] = {"vm_runtime": True, "vm_sidecar_memory_reserve_mib": 1024}
            if config.agent_egress_probe:
                create_kwargs["outbound_cidr_allowlist"] = []

            if config.block_network:
                create_kwargs["block_network"] = True

            if config.outbound_domain_allowlist is not None:
                create_kwargs["outbound_domain_allowlist"] = config.outbound_domain_allowlist

            if secrets:
                create_kwargs["secrets"] = secrets

            sb, modal_output, winner = cls._create_from_image_candidates(create_kwargs, candidates, config)
            if custom_image_failure and winner.label == "base image":
                config.image_fallback = f"{custom_image_failure} -> base image"

            directory_mount_applied = False
            if config.resume_snapshot_external_id and snapshot_image is not None:
                # The mount REPLACES the target directory in the running sandbox — over a live
                # system path (the legacy "/tmp" default) that kills Modal's in-sandbox helpers,
                # and a snapshot's content only fits the path it was captured from. Last-line
                # guard for snapshot rows whose stored mount path bypassed normalization.
                if snapshot_mount_path not in ALLOWED_DIRECTORY_RESUME_SNAPSHOT_MOUNT_PATHS:
                    logger.warning(
                        "Refusing to mount directory snapshot at unsupported path; falling back to base image",
                        extra={
                            "snapshot_external_id": snapshot_external_id,
                            "snapshot_mount_path": snapshot_mount_path,
                        },
                    )
                elif not hasattr(sb, "mount_image"):
                    logger.warning(
                        "Modal sandbox does not support directory snapshot restore; falling back to base image",
                        extra={
                            "snapshot_external_id": snapshot_external_id,
                            "snapshot_mount_path": snapshot_mount_path,
                        },
                    )
                else:
                    try:
                        sb.mount_image(snapshot_mount_path, snapshot_image)
                        config.snapshot_restored = True
                        directory_mount_applied = True
                    except Exception as e:
                        logger.warning(
                            f"Failed to mount directory snapshot image {snapshot_external_id} at {snapshot_mount_path}: {e}"
                        )
                        capture_exception(e)

            # A sandbox can come up dead with every RPC succeeding, most often after a
            # filesystem snapshot restore: a resume snapshot, or the published dev-stack
            # image, which is itself a snapshot because dockerd cannot run in the gVisor
            # image builder. Loops because a recovery can land on another snapshot-derived
            # tier (resume snapshot -> dev-stack image -> base).
            while not cls._is_ready(sb, after_directory_mount=directory_mount_applied):
                logger.warning(
                    "Sandbox never became ready; recreating from the remaining image candidates",
                    extra={
                        "sandbox_id": sb.object_id,
                        "winner_label": winner.label,
                        "snapshot_external_id": snapshot_external_id,
                        "snapshot_mount_path": snapshot_mount_path,
                    },
                )
                cls._terminate_unready_sandbox(sb, config)
                if directory_mount_applied:
                    # The directory resume mount (not the image) wedged the sandbox:
                    # recreate on the same chain and leave the mount off. The run loses
                    # its resume state — exactly what the fallback message must say,
                    # rather than implying an image downgrade that never happened.
                    wedged = (
                        f"directory resume snapshot {snapshot_external_id} "
                        "(sandbox unresponsive after mount; resume state dropped)"
                    )
                    remaining = [c for c in candidates if not c.restored_from_snapshot]
                else:
                    # The winning image itself came up unready: drop it and every tier
                    # above it, along with any resume-snapshot candidates.
                    wedged = f"{winner.label} (never became ready)"
                    remaining = [c for c in candidates[candidates.index(winner) + 1 :] if not c.restored_from_snapshot]
                if not remaining:
                    raise SandboxProvisionError(
                        "Sandbox never became ready and no image candidates remain",
                        {"config_name": config.name, "sandbox_id": sb.object_id, "image": winner.label},
                        cause=RuntimeError("readiness probe never passed"),
                    )
                earlier_fallback: str | None = config.image_fallback
                # Cleared so the chain the recreate records for itself reads back
                # distinguishable: it names a tier this hop would otherwise skip over.
                config.image_fallback = None
                sb, modal_output, winner = cls._create_from_image_candidates(create_kwargs, remaining, config)
                directory_mount_applied = False
                # Every hop stays in the string: the run log reads the field once, so an
                # overwrite would hide the dropped resume snapshot or package overlay.
                hop = f"{wedged} -> {config.image_fallback or winner.label}"
                config.image_fallback = f"{earlier_fallback}; {hop}" if earlier_fallback else hop

            if config.metadata:
                sb.set_tags(config.metadata)

            sandbox = cls(sandbox=sb, config=config)
            try:
                sandbox._prepare_task_filesystem()
            except Exception as e:
                try:
                    cls._terminate_unready_sandbox(sb, config)
                except SandboxProvisionError:
                    logger.exception(
                        "Failed to terminate sandbox after task filesystem initialization",
                        extra={"sandbox_id": sb.object_id},
                    )
                if isinstance(e, SandboxControlPlaneError):
                    sb = None
                    raise
                raise SandboxProvisionError(
                    "Task filesystem initialization failed",
                    {"config_name": config.name, "sandbox_id": sb.object_id},
                    cause=e,
                ) from e
            if modal_output is not None:
                sandbox.provision_diagnostics = summarize_modal_output(modal_output.getvalue())

            logger.info(
                f"Created sandbox {sandbox.id} for {config.name}",
                extra={"modal_app": getattr(app, "name", None), "workload": config.workload.value},
            )

            return sandbox

        except SandboxControlPlaneError:
            if sb is not None:
                try:
                    sb.terminate()
                except Exception as e:
                    logger.warning(f"Failed to terminate sandbox {sb.object_id} after control-plane failure: {e}")
            raise
        except SandboxNetworkPolicyError:
            raise
        except SandboxProvisionError:
            # Already carries the failing image and sandbox id, and already captured its
            # cause — the wrapper below would send a second event with less context.
            raise
        except Exception as e:
            logger.exception(f"Failed to create sandbox: {e}")
            raise SandboxProvisionError(
                "Failed to create sandbox", {"config_name": config.name, "error": str(e)}, cause=e
            ) from e

    @staticmethod
    def _create_from_image_candidates(
        create_kwargs: dict[str, object],
        candidates: list[ImageCandidate],
        config: SandboxConfig,
    ) -> tuple[modal.Sandbox, StringIO | None, ImageCandidate]:
        """Create the sandbox from the best image candidate that works, downgrading in order.

        A downgrade is recorded on ``config.image_fallback`` so callers can surface it in
        run-visible logs instead of the run silently landing on a lesser image. The last
        candidate's failure propagates. Returns the winning candidate so callers that
        re-enter this chain (the wedged-restore recovery) can describe what they landed on.
        """
        for index, candidate in enumerate(candidates):
            config.dev_stack_present = candidate.has_dev_stack
            attempt_kwargs = {
                **create_kwargs,
                "name": _sandbox_name(config),
                "image": candidate.image,
                **_resource_create_kwargs(config),
            }
            try:
                modal_output: StringIO | None
                with capture_modal_output_if_debug() as modal_output:
                    sb = modal.Sandbox.create(**attempt_kwargs)  # type: ignore[arg-type]
            except Exception as e:
                _raise_if_proxy_failure(e, None, "create")
                if config.outbound_domain_allowlist is not None and _is_modal_network_policy_rejection(e):
                    raise SandboxNetworkPolicyError(
                        "Modal rejected the requested sandbox network policy.",
                        {
                            "config_name": config.name,
                            "network_policy_fingerprint": config.network_policy_fingerprint,
                            "error": str(e),
                        },
                        cause=e,
                    ) from e
                if index == len(candidates) - 1:
                    raise
                logger.warning(
                    f"Failed to create sandbox with {candidate.label}, "
                    f"falling back to {candidates[index + 1].label}: {e}"
                )
                capture_exception(e)
                continue
            config.snapshot_restored = candidate.restored_from_snapshot
            if index > 0:
                config.image_fallback = f"{candidates[0].label} -> {candidate.label}"
            return sb, modal_output, candidate
        raise SandboxProvisionError(
            "No sandbox image candidates to create from",
            {"config_name": config.name},
            cause=RuntimeError("empty image candidate list"),
        )

    @staticmethod
    def _terminate_unready_sandbox(sb: modal.Sandbox, config: SandboxConfig) -> None:
        """Terminate a sandbox the readiness probe rejected, retrying before giving up.

        The caller replaces the sandbox and drops its id, and ``process-task`` only records
        an id once ``create()`` has returned, so a sandbox still running here is invisible
        to every later cleanup path. Failing the provision costs one retry; leaking it bills
        until Modal's own timeout.
        """
        for attempt in range(1, UNREADY_TERMINATE_MAX_ATTEMPTS + 1):
            try:
                sb.terminate()
                return
            except Exception as e:
                logger.warning(
                    f"Failed to terminate unready sandbox {sb.object_id} "
                    f"(attempt {attempt}/{UNREADY_TERMINATE_MAX_ATTEMPTS}): {e}"
                )
                if attempt == UNREADY_TERMINATE_MAX_ATTEMPTS:
                    raise SandboxProvisionError(
                        "Failed to terminate an unready sandbox",
                        {"config_name": config.name, "sandbox_id": sb.object_id},
                        cause=e,
                    ) from e
                time.sleep(UNREADY_TERMINATE_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))

    @classmethod
    def _is_ready(cls, sb: modal.Sandbox, *, after_directory_mount: bool) -> bool:
        if not cls._wait_until_ready(sb):
            return False
        if not after_directory_mount:
            return True
        # Modal stops the probe at its first success and returns that state to every later
        # wait, so it cannot see a directory mount — applied to the running sandbox after
        # the probe passed — that left the sandbox unable to run commands.
        return cls._executes_processes(sb)

    @staticmethod
    def _executes_processes(sb: modal.Sandbox) -> bool:
        """Whether the sandbox still runs commands after a directory snapshot mount."""
        try:
            process = sb.exec("true", timeout=30)
            # ContainerProcess.wait() has no timeout and can hang on a wedged container.
            deadline = time.monotonic() + POST_MOUNT_PROBE_TIMEOUT_SECONDS
            while (returncode := process.poll()) is None:
                if time.monotonic() >= deadline:
                    logger.warning(f"Post-mount probe timed out for sandbox {sb.object_id}")
                    return False
                time.sleep(1)
        except Exception as e:
            _raise_if_proxy_failure(e, sb.object_id, "mount_probe")
            logger.warning(f"Post-mount probe errored for sandbox {sb.object_id}: {e}")
            return False
        if returncode != 0:
            logger.warning(
                "Post-mount probe exited non-zero",
                extra={
                    "sandbox_id": sb.object_id,
                    "returncode": returncode,
                    "sandbox_poll": _sandbox_poll_result(sb),
                },
            )
            return False
        return True

    @staticmethod
    def _wait_until_ready(sb: modal.Sandbox) -> bool:
        """Modal keeps an unready sandbox running after the probe times out, so the caller terminates it."""
        try:
            sb.wait_until_ready(timeout=READINESS_PROBE_TIMEOUT_SECONDS)
        except ModalTimeoutError:
            logger.warning(
                "Sandbox readiness probe timed out",
                extra={
                    "sandbox_id": sb.object_id,
                    "timeout_seconds": READINESS_PROBE_TIMEOUT_SECONDS,
                    "sandbox_poll": _sandbox_poll_result(sb),
                },
            )
            return False
        except Exception as e:
            _raise_if_proxy_failure(e, sb.object_id, "readiness_probe")
            logger.warning(
                "Sandbox readiness probe errored",
                extra={"sandbox_id": sb.object_id, "error": str(e), "sandbox_poll": _sandbox_poll_result(sb)},
            )
            return False
        return True

    @staticmethod
    def get_by_id(sandbox_id: str) -> ModalSandbox:
        try:
            sb = modal.Sandbox.from_id(sandbox_id)

            config = SandboxConfig(name=getattr(sb, "name", f"sandbox-{sandbox_id}"))

            return ModalSandbox(sandbox=sb, config=config)

        except Exception as e:
            _raise_if_proxy_failure(e, sandbox_id, "lookup")
            logger.exception(f"Failed to retrieve sandbox {sandbox_id}: {e}")
            raise SandboxNotFoundError(
                f"Sandbox {sandbox_id} not found", {"sandbox_id": sandbox_id, "error": str(e)}, cause=e
            )

    def get_status(self) -> SandboxStatus:
        if self._destroyed:
            return SandboxStatus.SHUTDOWN
        try:
            poll_result = self._sandbox.poll()
        except Exception as e:
            _raise_if_proxy_failure(e, self.id, "poll")
            raise
        return SandboxStatus.SHUTDOWN if poll_result is not None else SandboxStatus.RUNNING

    def _is_running_cached(self) -> bool:
        if time.monotonic() < self._running_status_expires_at:
            return True
        running = self.is_running()
        if running:
            self._running_status_expires_at = time.monotonic() + RUNNING_STATUS_CACHE_SECONDS
        return running

    def _prepare_command(self, command: str, timeout_seconds: int | None) -> tuple[str, int]:
        if not self._is_running_cached():
            raise SandboxNotRunningError(
                f"Sandbox not in running state.",
                {"sandbox_id": self.id},
                cause=RuntimeError(f"Sandbox {self.id} is not running"),
            )

        if timeout_seconds is None:
            timeout_seconds = self.config.default_execution_timeout_seconds

        return redact_sandbox_command(command), timeout_seconds

    def _raise_command_failure(self, error: Exception, redacted_command: str, timeout_seconds: int) -> NoReturn:
        if isinstance(error, TimeoutError):
            capture_exception(error)
            raise SandboxTimeoutError(
                f"Execution timed out after {timeout_seconds} seconds",
                {"sandbox_id": self.id, "timeout_seconds": timeout_seconds},
                cause=error,
            )

        _raise_if_proxy_failure(error, self.id, "exec")
        redacted_error = redact_sandbox_command(str(error))
        # Provider exceptions can echo the shell command, so avoid exc_info here.
        logger.error(  # noqa: TRY400
            "Failed to execute command", extra={"sandbox_id": self.id, "redacted_error": redacted_error}
        )
        raise SandboxExecutionError(
            "Failed to execute command",
            {"sandbox_id": self.id, "command": redacted_command, "error": redacted_error},
            cause=RuntimeError(redacted_error),
        )

    def execute_in_task_filesystem(self, command: str, timeout_seconds: int | None = None) -> ExecutionResult:
        self._write_required_file(
            TASK_FILESYSTEM_SCRIPT, read_task_filesystem_script(), timeout_seconds=timeout_seconds
        )
        return self.execute(task_filesystem_command(command), timeout_seconds=timeout_seconds)

    def execute(
        self,
        command: str,
        timeout_seconds: int | None = None,
    ) -> ExecutionResult:
        redacted_command, timeout_seconds = self._prepare_command(command, timeout_seconds)

        try:
            process = self._sandbox.exec("bash", "-c", command, timeout=timeout_seconds)

            process.wait()

            stdout = process.stdout.read()
            stderr = process.stderr.read()

            result = ExecutionResult(
                stdout=stdout.decode("utf-8") if isinstance(stdout, bytes) else stdout,  # type: ignore[unreachable]
                stderr=stderr.decode("utf-8") if isinstance(stderr, bytes) else stderr,  # type: ignore[unreachable]
                exit_code=process.returncode,
                error=None,
            )

            if result.exit_code == MODAL_EXEC_TIMEOUT_RETURNCODE:
                # Not captured: the launcher re-raises this with startup diagnostics and captures that instead.
                raise SandboxTimeoutError(
                    f"Execution timed out after {timeout_seconds} seconds",
                    {"sandbox_id": self.id, "timeout_seconds": timeout_seconds, "command": redacted_command},
                    cause=TimeoutError(
                        f"exec returned {MODAL_EXEC_TIMEOUT_RETURNCODE} after {timeout_seconds} seconds"
                    ),
                    capture=False,
                )

            return result

        except SandboxTimeoutError:
            raise
        except Exception as e:
            self._raise_command_failure(e, redacted_command, timeout_seconds)

    def execute_bounded(self, command: str, *, timeout_seconds: int, max_output_bytes: int) -> ExecutionResult:
        redacted_command, timeout_seconds = self._prepare_command(command, timeout_seconds)
        process = self._sandbox.exec(
            "bash", "-c", command, timeout=timeout_seconds, text=False, bufsize=-1, stderr=StreamType.DEVNULL
        )
        output = read_bounded_output(process.stdout, max_output_bytes)
        process.wait()
        if process.returncode == MODAL_EXEC_TIMEOUT_RETURNCODE:
            raise SandboxTimeoutError(
                f"Execution timed out after {timeout_seconds} seconds",
                {"sandbox_id": self.id, "timeout_seconds": timeout_seconds, "command": redacted_command},
                cause=TimeoutError("The sandbox command exceeded its time limit"),
                capture=False,
            )
        return ExecutionResult(stdout=output, stderr="", exit_code=process.returncode)

    def execute_stream(
        self,
        command: str,
        timeout_seconds: int | None = None,
    ) -> ExecutionStream:
        redacted_command, timeout_seconds = self._prepare_command(command, timeout_seconds)

        try:
            process = self._sandbox.exec("bash", "-c", command, timeout=timeout_seconds)
        except Exception as e:
            self._raise_command_failure(e, redacted_command, timeout_seconds)

        class _ModalExecutionStream:
            def __init__(self, process: Any, sandbox_id: str):
                self._process = process
                self._sandbox_id = sandbox_id
                self._stdout_buffer: list[str] = []
                self._stdout_iterated = False

            def iter_stdout(self) -> Iterable[str]:
                self._stdout_iterated = True
                try:
                    for line in self._process.stdout:
                        output = line.decode("utf-8") if isinstance(line, bytes) else line
                        self._stdout_buffer.append(output)
                        yield output
                except Exception as e:
                    _raise_if_proxy_failure(e, self._sandbox_id, "exec")
                    raise

            def wait(self) -> ExecutionResult:
                try:
                    self._process.wait()
                    if not self._stdout_iterated:
                        stdout = self._process.stdout.read()
                        stdout_text = stdout.decode("utf-8") if isinstance(stdout, bytes) else stdout
                    else:
                        stdout_text = "".join(self._stdout_buffer)

                    stderr = self._process.stderr.read()
                    stderr_text = stderr.decode("utf-8") if isinstance(stderr, bytes) else stderr
                except Exception as e:
                    _raise_if_proxy_failure(e, self._sandbox_id, "exec")
                    raise
                return ExecutionResult(
                    stdout=stdout_text,
                    stderr=stderr_text,
                    exit_code=self._process.returncode,
                    error=None,
                )

        return _ModalExecutionStream(process, self.id)

    def write_file(self, path: str, payload: bytes, timeout_seconds: int | None = None) -> ExecutionResult:
        if not self._is_running_cached():
            raise SandboxNotRunningError(
                "Sandbox not in running state.",
                {"sandbox_id": self.id},
                cause=RuntimeError(f"Sandbox {self.id} is not running"),
            )

        temp_path = f"{path}.tmp-{uuid.uuid4().hex}"
        step_timeout = timeout_seconds or self.config.default_execution_timeout_seconds
        write_stage = "filesystem_write" if timeout_seconds is None else "exec_write"
        try:
            if timeout_seconds is None:
                try:
                    self._sandbox.filesystem.write_bytes(payload, temp_path)
                except Exception as filesystem_error:
                    _raise_if_proxy_failure(filesystem_error, self.id, "filesystem_write")
                    logger.warning(
                        "sandbox_filesystem_write_fallback",
                        extra={
                            "sandbox_id": self.id,
                            "path": path,
                            "error": str(filesystem_error),
                            "error_type": type(filesystem_error).__name__,
                        },
                    )
                else:
                    write_stage = "atomic_move"
                    mv_command = f"mv {shlex.quote(temp_path)} {shlex.quote(path)}"
                    result = self.execute(mv_command, timeout_seconds=step_timeout)
                    if result.exit_code != 0:
                        logger.warning(
                            "sandbox_write_failed",
                            extra={"stdout": result.stdout, "stderr": result.stderr, "sandbox_id": self.id},
                        )
                        result.error = "atomic_move"
                        self._remove_temp_file(temp_path, step_timeout)
                    return result
            write_stage = "exec_write"
            result = self._write_file_with_exec(path, temp_path, payload, step_timeout)
            if result.exit_code != 0:
                logger.warning(
                    "sandbox_write_failed",
                    extra={"stdout": result.stdout, "stderr": result.stderr, "sandbox_id": self.id},
                )
                result.error = "exec_write"
                self._remove_temp_file(temp_path, step_timeout)
            return result
        except SandboxControlPlaneError:
            raise
        except Exception as e:
            self._remove_temp_file(temp_path, step_timeout)
            capture_exception(e)
            logger.exception(f"Failed to write file to sandbox: {e}")
            raise SandboxExecutionError(
                "Failed to write file",
                {"sandbox_id": self.id, "path": path, "write_stage": write_stage, "error": str(e)},
                cause=e,
            )

    def _raise_unless_running(self) -> None:
        if not self._is_running_cached():
            raise SandboxNotRunningError(
                "Sandbox not in running state.",
                {"sandbox_id": self.id},
                cause=RuntimeError(f"Sandbox {self.id} is not running"),
            )

    def list_dir(self, path: str, *, limit: int | None = None) -> list[SandboxDirEntry] | None:
        self._raise_unless_running()
        # Modal's filesystem listing returns every entry with no limit, and the agent controls how many there are.
        result = self.execute(list_dir_command(path, limit))
        if result.exit_code == LIST_DIR_MISSING_EXIT_CODE:
            return None
        if result.exit_code != 0:
            raise SandboxExecutionError(
                "Failed to list directory",
                {"sandbox_id": self.id, "path": path, "stderr": result.stderr[:500]},
                cause=RuntimeError(result.stderr[:500]),
            )
        return parse_list_dir_output(result.stdout)

    def read_file(self, path: str, max_bytes: int) -> bytes | None:
        self._raise_unless_running()
        try:
            info = self._sandbox.filesystem.stat(path)
        except (
            ModalSandboxFilesystemNotFoundError,
            ModalSandboxFilesystemNotADirectoryError,
            ModalSandboxFilesystemPermissionError,
        ):
            return None
        except Exception as e:
            _raise_if_proxy_failure(e, self.id, "filesystem_stat")
            raise
        if _modal_entry_kind(info) != "file" or info.size > max_bytes:
            return None
        # Modal's supported filesystem API has no bounded read, and a file can grow after the stat,
        # so the bytes come from a capped shell read. Callers validate and cap the content, so a
        # tampered shell can only corrupt the user's own memory.
        result = self.execute(f"set -o pipefail; head -c {max_bytes + 1} -- {shlex.quote(path)} | base64 -w0")
        if result.exit_code != 0:
            return None
        return base64.b64decode(result.stdout.strip())

    def _remove_temp_file(self, temp_path: str, step_timeout: int) -> None:
        try:
            self.execute(f"rm -f {shlex.quote(temp_path)}", timeout_seconds=min(step_timeout, 10))
        except Exception:
            pass

    def _write_file_with_exec(self, path: str, temp_path: str, payload: bytes, timeout_seconds: int) -> ExecutionResult:
        parent_path = str(Path(temp_path).parent)
        chunk_starts = range(0, len(payload), 37_500) if payload else (0,)
        last_index = len(chunk_starts) - 1
        for index, start in enumerate(chunk_starts):
            chunk = base64.b64encode(payload[start : start + 37_500]).decode("ascii")
            if index == 0:
                opener = (
                    f"umask 077 && mkdir -p {shlex.quote(parent_path)} && "
                    f"rm -f {shlex.quote(path)}.tmp-* && "
                    f"base64 -d > {shlex.quote(temp_path)}"
                )
            else:
                opener = f"base64 -d >> {shlex.quote(temp_path)}"
            move = f" && mv {shlex.quote(temp_path)} {shlex.quote(path)}" if index == last_index else ""
            command = f"{opener} <<'POSTHOG_FILE_EOF'{move}\n{chunk}\nPOSTHOG_FILE_EOF"
            result = self.execute(command, timeout_seconds=timeout_seconds)
            if result.exit_code != 0:
                return result
        return result

    def setup_repository(self, repository: str) -> ExecutionResult:
        """No-op: Repository setup is now handled by agent-server."""
        return ExecutionResult(stdout="", stderr="", exit_code=0, error=None)

    def is_git_clean(self, repository: str) -> tuple[bool, str]:
        if not self._is_running_cached():
            raise RuntimeError(f"Sandbox not in running state.")

        repo_path = sandbox_repo_path(repository)

        result = self.execute(f"cd {shlex.quote(repo_path)} && git status --porcelain")
        is_clean = not result.stdout.strip()

        return is_clean, result.stdout

    def execute_task(
        self, task_id: str, run_id: str, repository: str | None = None, create_pr: bool = True
    ) -> ExecutionResult:
        """No-op: Task execution is now handled by agent-server."""
        return ExecutionResult(stdout="", stderr="", exit_code=0, error=None)

    def get_connect_credentials(self) -> AgentServerResult:
        """Get connect credentials (URL and token) for this sandbox.

        Modal connect tokens provide authenticated HTTP access to port 8080 in the sandbox.
        Should be called after sandbox creation to get the URL and token needed for connection.
        """
        try:
            if not self.is_running():
                raise RuntimeError("Sandbox not in running state.")

            credentials = self._sandbox.create_connect_token()
        except Exception as e:
            _raise_if_proxy_failure(e, self.id, "create_connect_token")
            raise
        self._sandbox_url = credentials.url

        logger.info(f"Got connect credentials for sandbox {self.id}: {credentials.url}")
        return AgentServerResult(url=credentials.url, token=credentials.token)

    def create_preview_connect_credentials(self, port: int, user_metadata: dict[str, Any]) -> AgentServerResult:
        if not self.is_running():
            raise RuntimeError("Sandbox not in running state.")

        credentials = self._sandbox.create_connect_token(user_metadata=user_metadata, port=port)

        logger.info(f"Minted preview connect credentials for sandbox {self.id} on port {port}")
        return AgentServerResult(url=credentials.url, token=credentials.token)

    def _termination_failure_reason(self) -> str:
        poll = self._sandbox.poll()
        return (
            f"sandbox terminated before becoming healthy (poll={poll}); "
            "the VM/container exited (OOM, init exit, or reaping) rather than egress being blocked"
        )

    def _snapshot_filesystem_image(
        self, publish_name: str | None = None, *, timeout_seconds: int = FILESYSTEM_SNAPSHOT_TIMEOUT_SECONDS
    ) -> str:
        """Guarded filesystem snapshot, optionally published under a Modal image name.

        Returns the snapshot image's object id.
        """
        if not self.is_running():
            raise SandboxNotRunningError(
                "Sandbox not in running state.",
                {"sandbox_id": self.id},
                cause=RuntimeError(f"Sandbox {self.id} is not running"),
            )

        error_context = {"sandbox_id": self.id, **({"publish_name": publish_name} if publish_name else {})}
        try:
            # Modal can report the sandbox as running before filesystem snapshotting is ready.
            self._sandbox.exec("true", timeout=30).wait()
            # ttl=None keeps indefinite retention; modal 1.5.0 otherwise defaults snapshots to a 30-day TTL.
            image = self._sandbox.snapshot_filesystem(timeout=timeout_seconds, ttl=None)
            if publish_name is not None:
                image.publish(publish_name)
                logger.info(f"Published filesystem image {publish_name} ({image.object_id}) from sandbox {self.id}")
            else:
                logger.info(f"Created snapshot for sandbox {self.id}, snapshot ID: {image.object_id}")
            return image.object_id

        except ModalResourceExhaustedError as e:
            if _is_snapshot_file_cap_error(e):
                # Modal rejects a snapshot whose tree exceeds its hard 1M-file cap. Permanent, not
                # transient: classify it separately so it neither retries forever nor mints a generic
                # captured issue.
                logger.warning(f"Filesystem snapshot for sandbox {self.id} exceeds Modal's file-count cap: {e}")
                raise SnapshotFileLimitExceededError(
                    f"Filesystem snapshot exceeds Modal's file-count cap: {e}",
                    {**error_context, "error": str(e)},
                    cause=e,
                )
            # A generic RESOURCE_EXHAUSTED (server-side quota / rate limit) is transient — let the
            # caller's retry recover it instead of failing permanently.
            logger.warning(f"Transient resource-exhausted error creating snapshot for sandbox {self.id}: {e}")
            raise SnapshotTimeoutError(
                f"Transient resource-exhausted error creating snapshot: {e}",
                {**error_context, "error": str(e)},
                cause=e,
                capture=False,
            )

        except TRANSIENT_SNAPSHOT_ERRORS as e:
            # Transient Modal infra timeout — Temporal retries the activity, so log at warning and
            # skip error-tracking capture to avoid a fresh issue for every recoverable deadline.
            logger.warning(f"Transient error creating snapshot for sandbox {self.id}, will retry: {e}")
            raise SnapshotTimeoutError(
                f"Transient error creating snapshot: {e}",
                {**error_context, "error": str(e)},
                cause=e,
                capture=False,
            )

        except Exception as e:
            logger.exception(f"Failed to create snapshot: {e}")
            raise SnapshotCreationError(f"Failed to create snapshot: {e}", {**error_context, "error": str(e)}, cause=e)

    def create_snapshot(self, *, timeout_seconds: int | None = None) -> str:
        return self._snapshot_filesystem_image(
            timeout_seconds=timeout_seconds if timeout_seconds is not None else FILESYSTEM_SNAPSHOT_TIMEOUT_SECONDS
        )

    def prune_snapshot_heavy_dirs(self, path: str) -> None:
        """Delete reproducible package/cache trees under ``path`` so a later snapshot fits under
        Modal's file-count cap. Best-effort: a failure here must not crash the caller — a partial
        prune may already have shrunk the tree enough, and the caller decides what to do next.
        """
        quoted_path = shlex.quote(path)
        name_predicate = " -o ".join(f"-name {shlex.quote(name)}" for name in SNAPSHOT_PRUNE_DIR_NAMES)
        prune_command = (
            f"find {quoted_path} -type d \\( {name_predicate} \\) -prune -exec rm -rf {{}} + 2>/dev/null || true"
        )
        try:
            self.execute(prune_command, timeout_seconds=SNAPSHOT_PRUNE_TIMEOUT_SECONDS)
            logger.info(f"Pruned heavy directories under {path} for sandbox {self.id}")
        except Exception as e:
            logger.warning(f"Best-effort prune of heavy directories under {path} failed for sandbox {self.id}: {e}")

    def create_directory_snapshot(self, path: str, *, ttl_seconds: int) -> str:
        if not self.is_running():
            raise SandboxNotRunningError(
                f"Sandbox not in running state.",
                {"sandbox_id": self.id},
                cause=RuntimeError(f"Sandbox {self.id} is not running"),
            )

        snapshot_directory = getattr(self._sandbox, "snapshot_directory", None)
        if snapshot_directory is None:
            raise SnapshotCreationError(
                "Modal SDK does not support directory snapshots",
                {"sandbox_id": self.id, "path": path},
                cause=RuntimeError("modal.Sandbox.snapshot_directory is unavailable"),
            )

        try:
            quoted_path = shlex.quote(path)
            self._sandbox.exec("bash", "-c", f"mkdir -p {quoted_path} && test -d {quoted_path}", timeout=30).wait()
            image = snapshot_directory(path, timeout=DIRECTORY_SNAPSHOT_TIMEOUT_SECONDS, ttl=ttl_seconds)
            snapshot_id = image.object_id

            logger.info(f"Created directory snapshot for sandbox {self.id}, path: {path}, snapshot ID: {snapshot_id}")

            return snapshot_id

        except ModalResourceExhaustedError as e:
            if _is_snapshot_file_cap_error(e):
                # Modal rejects a snapshot whose tree exceeds its hard 1M-file cap. This is permanent,
                # not transient — retrying the same tree cannot succeed — so classify it separately
                # (the caller prunes the tree and retries) instead of misclassifying it as a generic error.
                logger.warning(f"Directory snapshot for sandbox {self.id} exceeds Modal's file-count cap: {e}")
                raise SnapshotFileLimitExceededError(
                    f"Directory snapshot exceeds Modal's file-count cap: {e}",
                    {"sandbox_id": self.id, "path": path, "error": str(e)},
                    cause=e,
                )
            # A generic RESOURCE_EXHAUSTED (server-side quota / rate limit) is transient — let the
            # caller's retry recover it instead of failing permanently.
            logger.warning(f"Transient resource-exhausted error creating directory snapshot for sandbox {self.id}: {e}")
            raise SnapshotTimeoutError(
                f"Transient resource-exhausted error creating directory snapshot: {e}",
                {"sandbox_id": self.id, "path": path, "error": str(e)},
                cause=e,
                capture=False,
            )

        except TRANSIENT_SNAPSHOT_ERRORS as e:
            logger.warning(f"Transient error creating directory snapshot for sandbox {self.id}, will retry: {e}")
            raise SnapshotTimeoutError(
                f"Transient error creating directory snapshot: {e}",
                {"sandbox_id": self.id, "path": path, "error": str(e)},
                cause=e,
                capture=False,
            )

        except Exception as e:
            logger.exception(f"Failed to create directory snapshot: {e}")
            raise SnapshotCreationError(
                f"Failed to create directory snapshot: {e}",
                {"sandbox_id": self.id, "path": path, "error": str(e)},
                cause=e,
            )

    def publish_filesystem_image(self, publish_name: str) -> str:
        """Snapshot the filesystem and publish it as a named Modal image.

        Republishing an existing name moves it to the new snapshot, so a fixed name
        (e.g. the prebaked dev-stack image) can be refreshed without touching its
        consumers. Returns the snapshot image's object id.
        """
        return self._snapshot_filesystem_image(publish_name, timeout_seconds=PUBLISHED_IMAGE_SNAPSHOT_TIMEOUT_SECONDS)

    @staticmethod
    def delete_snapshot(external_id: str) -> None:
        try:
            modal_image_delete(external_id)
        except ModalNotFoundError:
            logger.info(f"Snapshot {external_id} is already gone")
            return
        logger.info(f"Deleted snapshot {external_id}")

    def destroy(self) -> None:
        try:
            self._sandbox.terminate()
            self._destroyed = True
            self._running_status_expires_at = 0.0
            logger.info(f"Destroyed sandbox {self.id}")
        except Exception as e:
            _raise_if_proxy_failure(e, self.id, "terminate")
            logger.exception(f"Failed to destroy sandbox: {e}")
            raise SandboxCleanupError(
                f"Failed to destroy sandbox: {e}", {"sandbox_id": self.id, "error": str(e)}, cause=e
            )

    def read_cpu_usage_usec(self) -> int | None:
        try:
            cpu_stat = self._sandbox.filesystem.read_text(CPU_STAT_PATH)
        except Exception:
            cpu_stat = None
        if cpu_stat is not None and (usage := parse_cpu_stat_usage_usec(cpu_stat)) is not None:
            return usage
        try:
            cpuacct_usage = self._sandbox.filesystem.read_text(CPUACCT_USAGE_PATH)
            if cpuacct_usage.strip():
                return int(cpuacct_usage) // 1000
        except Exception:
            pass
        return None

    def _cpu_billing_request_cores(self) -> float:
        return self.config.effective_cpu_request_cores if self.config.burstable_resources else self.config.cpu_cores

    def start_cpu_billing_sampler(self) -> bool:
        result = self.execute(build_sampler_start_command(self._cpu_billing_request_cores()), timeout_seconds=10)
        return result.exit_code == 0

    def read_billed_cpu_usage_usec(self) -> int | None:
        state_text = self._sandbox.filesystem.read_text(CPU_BILLING_STATE_PATH)
        current_cpu = self.read_cpu_usage_usec()
        if current_cpu is None:
            return None
        return compute_billed_cpu_usage_usec(state_text, current_cpu, self._cpu_billing_request_cores(), time.time_ns())

    def is_running(self) -> bool:
        return self.get_status() == SandboxStatus.RUNNING

    def exit_reason(self) -> str | None:
        returncode = self._sandbox.returncode
        if returncode is None:
            try:
                returncode = self._sandbox.poll()
            except Exception as e:
                logger.warning(f"Failed to poll sandbox {self.id} for its exit code: {e}")
                return None
        if returncode is None:
            return None
        if returncode == 137:
            return "killed with exit code 137, usually because it ran out of memory"
        if returncode == 124:
            return "timed out"
        return f"exited with code {returncode}"

    def exit_status(self) -> str | None:
        try:
            returncode = self._sandbox.poll()
        except Exception as e:
            logger.warning(f"Failed to poll sandbox {self.id} for its exit status: {e}")
            return "unknown"
        if returncode is None:
            return "running"
        try:
            result = modal_synchronizer._translate_in(self._sandbox)._impl.result
            if result is not None:
                return api_pb2.GenericResult.GenericStatus.Name(result.status).lower().removeprefix("generic_status_")
        except Exception as e:
            logger.warning(f"Failed to read exit status for sandbox {self.id}: {e}")
        if returncode == 124:
            return "timeout"
        if returncode == 137:
            return "terminated"
        return "success" if returncode == 0 else "failure"

    @property
    def name(self) -> str:
        return self.config.name
