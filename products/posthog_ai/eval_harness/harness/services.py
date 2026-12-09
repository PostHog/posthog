from __future__ import annotations

import io
import os
import sys
import json
import time
import shutil
import signal
import asyncio
import hashlib
import logging
import secrets
import zipfile
import contextlib
import subprocess
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.db import InterfaceError, OperationalError, close_old_connections, connections

import redis
import requests
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
    ResponseError as RedisResponseError,
    TimeoutError as RedisTimeoutError,
)

from posthog.models.team.team import Team
from posthog.storage.gateway_credential_cache import GATEWAY_CREDENTIAL_SECRET_KEY_CACHE_TTL
from posthog.test.postgres_url import postgres_url

from products.aeo.backend.facade.contracts import AI_VISIBILITY_ACCESS_FLAG
from products.posthog_ai.eval_harness.long_lived_subprocess import LongLivedSubprocessManager, SubprocessStartupError
from products.tasks.backend.facade.agents import (
    ENV_LOCAL_SKILLS_HOST_PATH,
    MCP_EXEC_SKILLS_FEATURE_FLAG,
    LocalSkillsCache,
)

from .ports import (
    AI_GATEWAY_PORT,
    AI_GATEWAY_REDIS_URL,
    FLAGS_SERVICE_PORT,
    FLAGS_SERVICE_REDIS_PORT,
    MCP_PORT,
    PERSONHOG_REPLICA_PORT,
    PERSONHOG_ROUTER_PORT,
    SKILL_ARCHIVE_PORT,
)
from .providers import PreflightError

logger = logging.getLogger(__name__)

LONG_LIVED_SUBPROCESSES = LongLivedSubprocessManager()
FLAGS_SERVICE_EMPTY_BUCKET = "posthog-ai-eval-empty"
FLAGS_SERVICE_READY_TIMEOUT_SECONDS = 60
FLAGS_SERVICE_UNREACHABLE_S3_ENDPOINT = "http://127.0.0.1:1"
FLAGS_SERVICE_RUST_LOG = "info,feature_flags::flags_body_log=off"
FLAGS_SERVICE_ENV_PASSTHROUGH = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ")
FLAGS_SERVICE_REDIS_CONTAINER = "posthog-ai-eval-flags-redis"
FLAGS_SERVICE_REDIS_NETWORK = "posthog-ai-eval-flags-redis"
FLAGS_SERVICE_REDIS_IMAGE = "redis:7.2-alpine"
FLAGS_SERVICE_REDIS_SCRIPT = 'exec redis-server --save "" --appendonly no - <<EOF\nrequirepass $REDIS_PASSWORD\nEOF\n'
FLAGS_SERVICE_REDIS_START_TIMEOUT_SECONDS = 120
FLAGS_SERVICE_REDIS_READY_TIMEOUT_SECONDS = 30
DOCKER_CLIENT_ENV_PASSTHROUGH = (
    "PATH",
    "HOME",
    "TMPDIR",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
)
GEOIP_DOWNLOAD_TIMEOUT_SECONDS = 10 * 60
_ZIP_FIXED_TIME = (2020, 1, 1, 0, 0, 0)

EVAL_AI_PRODUCT = "posthog_ai"
"""The gateway product eval tasks resolve to through their ``posthog_ai`` origin."""
# Mirrors MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG in services/mcp/src/hono/guidance/rules/index.ts.
MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG = "mcp-guidance-error-tracking-sd-activation"

AI_GATEWAY_EVAL_DATABASE = "ai_gateway_evals"
AI_GATEWAY_EVAL_CREDITS_USD = "10000"
_AI_GATEWAY_INTERNAL_TOKEN = secrets.token_urlsafe(32)
_AI_GATEWAY_CREDIT_GRANT_ID = secrets.token_hex(16)
AI_GATEWAY_CREDENTIAL_REFRESH_SECONDS = max(1, min(3600, GATEWAY_CREDENTIAL_SECRET_KEY_CACHE_TTL // 3))


def ai_gateway_repo() -> Path:
    """The local ``PostHog/ai-gateway`` clone, at the path ``bin/start-ai-gateway`` uses."""
    override = os.environ.get("AI_GATEWAY_REPO")
    return (Path(override).expanduser() if override else Path.home() / "Development" / "ai-gateway").resolve()


def _ai_gateway_binary() -> Path:
    return ai_gateway_repo() / ".run" / "eval-gateway"


def ensure_ai_gateway_binary() -> None:
    """Build the Go ai-gateway from the local clone, during preflight.

    The sandboxed agent's model calls go through the Go gateway, as they do in
    production for PostHog AI runs. The build is incremental, so only the first
    one after a pull is slow.
    """
    repo = ai_gateway_repo()
    if not (repo / "cmd" / "gateway").is_dir():
        raise PreflightError(
            f"No PostHog/ai-gateway clone at {repo}. The sandboxed agent's model calls go through it. "
            f"Run `git clone git@github.com:PostHog/ai-gateway.git {repo}`, "
            "or set AI_GATEWAY_REPO to the path of your clone."
        )
    if shutil.which("go") is None:
        raise PreflightError("`go` not found on PATH. The harness builds the ai-gateway from your clone.")

    logger.info("Building the ai-gateway from %s", repo)
    result = subprocess.run(
        ["go", "build", "-o", str(_ai_gateway_binary()), "./cmd/gateway"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=10 * 60,
    )
    if result.returncode != 0:
        tail = "\n".join(((result.stdout or "") + (result.stderr or "")).splitlines()[-30:])
        raise PreflightError(f"Failed to build the ai-gateway (go exit {result.returncode}):\n{tail}")


def _ai_gateway_compose(*args: str) -> subprocess.CompletedProcess[str]:
    # PostHog's dev env exports COMPOSE_PROJECT_NAME=posthog, which outranks the
    # gateway compose file's own project name.
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=ai_gateway_repo(),
        env={**os.environ, "COMPOSE_PROJECT_NAME": "ai-gateway"},
        check=True,
        capture_output=True,
        text=True,
        timeout=5 * 60,
    )


def start_ai_gateway(capture_url: str | None = None) -> Callable[[], None]:
    """Start the Go ai-gateway on a non-default port, in resolver mode.

    It shares the Postgres and Valkey containers of the gateway repo's compose file
    with a dev-stack gateway, but uses its own database and Valkey DB index, so eval
    ledger rows and team policy blobs never mix with dev ones. The containers stay up
    after the run, as they do for ``bin/start-ai-gateway``.
    """
    _ai_gateway_compose("up", "-d", "--wait", "postgres", "valkey")
    exists = _ai_gateway_compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "postgres",
        "-tAc",
        f"SELECT 1 FROM pg_database WHERE datname = '{AI_GATEWAY_EVAL_DATABASE}'",
    ).stdout.strip()
    if exists != "1":
        _ai_gateway_compose("exec", "-T", "postgres", "createdb", "-U", "postgres", AI_GATEWAY_EVAL_DATABASE)

    # A dev .env can carry AI_GATEWAY_* settings meant for Django or for a dev gateway.
    env = {key: value for key, value in os.environ.items() if not key.startswith("AI_GATEWAY_")}
    env.update(
        {
            "AI_GATEWAY_ENV": "dev",
            "AI_GATEWAY_AUTH_MODE": "resolver",
            "AI_GATEWAY_LISTEN_ADDR": f":{AI_GATEWAY_PORT}",
            "AI_GATEWAY_POSTGRES_DSN": f"postgres://postgres:postgres@localhost:5435/{AI_GATEWAY_EVAL_DATABASE}",
            "AI_GATEWAY_REDIS_URL": AI_GATEWAY_REDIS_URL,
            "AI_GATEWAY_INTERNAL_TOKEN": _AI_GATEWAY_INTERNAL_TOKEN,
            "AI_GATEWAY_ANTHROPIC_API_KEY": os.environ["LLM_GATEWAY_ANTHROPIC_API_KEY"],
            # The gateway refuses to boot without an OpenAI key, which only codex runs use.
            "AI_GATEWAY_OPENAI_API_KEY": os.environ.get("LLM_GATEWAY_OPENAI_API_KEY") or "unused",
            "AI_GATEWAY_LOG_FORMAT": "text",
            "AI_GATEWAY_LOG_LEVEL": "info",
        }
    )
    if capture_url is not None:
        env["AI_GATEWAY_CAPTURE_URL"] = capture_url
        # The gateway emits to capture only signed events, so the local sink needs a secret too.
        env["AI_GATEWAY_SIGNING_SECRET"] = secrets.token_urlsafe(32)
    # Open-weight models such as DeepSeek run on Baseten. The host is declared only with a key,
    # because the gateway refuses to boot a declared host that has no credential.
    if baseten_api_key := os.environ.get("AI_GATEWAY_BASETEN_API_KEY"):
        env["AI_GATEWAY_BASETEN_API_KEY"] = baseten_api_key
        env["AI_GATEWAY_SERVED_HOSTS"] = json.dumps(
            [{"id": "baseten", "kind": "baseten", "base_url": "https://inference.baseten.co/v1"}]
        )
    binary = _ai_gateway_binary()
    migrate = subprocess.run([str(binary), "migrate"], env=env, capture_output=True, text=True, timeout=120)
    if migrate.returncode != 0:
        raise SubprocessStartupError(f"ai-gateway ledger migration failed:\n{migrate.stdout}{migrate.stderr}")

    logger.info("Starting ai-gateway on port %d", AI_GATEWAY_PORT)
    _, stop = LONG_LIVED_SUBPROCESSES.start(
        name="ai-gateway",
        port=AI_GATEWAY_PORT,
        cmd=[str(binary)],
        cwd=ai_gateway_repo(),
        env=env,
        log_prefix="ai-gateway",
    )
    try:
        _wait_for_ai_gateway_ready()
    except Exception:
        stop()
        raise
    logger.info("ai-gateway ready on port %d", AI_GATEWAY_PORT)
    return stop


def _wait_for_ai_gateway_ready(timeout_seconds: float = 120) -> None:
    # The gateway listens before its model catalog is built. Until a provider listing
    # succeeds, /readyz answers 503 and /v1/models is empty. A bad provider key never gets past this.
    _wait_for_http_ready(
        "ai-gateway",
        f"http://localhost:{AI_GATEWAY_PORT}/readyz",
        timeout_seconds=timeout_seconds,
        hint="Check the provider API keys.",
    )


def _wait_for_http_ready(
    name: str,
    url: str,
    *,
    timeout_seconds: float,
    hint: str = "",
    process: subprocess.Popen | None = None,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    body = ""
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise SubprocessStartupError(
                f"{name} exited with code {process.returncode} before it became ready. Last {url}: {body}"
            )
        try:
            response = requests.get(url, timeout=5)
        except requests.RequestException as e:
            body = str(e)
        else:
            if response.status_code == 200:
                return
            body = response.text[:500]
        time.sleep(1)
    hint_text = f" {hint}" if hint else ""
    raise SubprocessStartupError(
        f"{name} did not become ready in {timeout_seconds:.0f}s.{hint_text} Last {url}: {body}"
    )


def refresh_ai_gateway_mint_key(team_id: int, mint_key: str) -> None:
    try:
        call_command("setup_local_gateway_credential", "--phs", mint_key, "--team", str(team_id), stdout=io.StringIO())
        call_command("llm_gateway_team", "refresh", str(team_id), stdout=io.StringIO())
    finally:
        close_old_connections()


@contextlib.asynccontextmanager
async def maintain_ai_gateway_mint_key(team_id: int, mint_key: str) -> AsyncIterator[None]:
    async def refresh() -> None:
        expires_at = time.monotonic() + GATEWAY_CREDENTIAL_SECRET_KEY_CACHE_TTL
        while True:
            await asyncio.sleep(AI_GATEWAY_CREDENTIAL_REFRESH_SECONDS)
            retry_delay = 1.0
            while True:
                pending = asyncio.create_task(asyncio.to_thread(refresh_ai_gateway_mint_key, team_id, mint_key))
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    await pending
                    raise
                except (InterfaceError, OperationalError, RedisConnectionError, RedisTimeoutError):
                    remaining = expires_at - time.monotonic()
                    if remaining <= 0:
                        raise
                    logger.warning("Gateway credential refresh failed; retrying", exc_info=True)
                    await asyncio.sleep(min(retry_delay, remaining))
                    retry_delay = min(retry_delay * 2, 60)
                else:
                    expires_at = time.monotonic() + GATEWAY_CREDENTIAL_SECRET_KEY_CACHE_TTL
                    break

    async with asyncio.TaskGroup() as group:
        task = group.create_task(refresh())
        try:
            yield
        finally:
            task.cancel()


def _team_organization_id(team_id: int) -> str:
    try:
        return str(Team.objects.only("organization_id").get(pk=team_id).organization_id)
    finally:
        close_old_connections()


def provision_ai_gateway_mint_key(team_id: int, *, agent_model: str) -> str:
    """Give the master demo team a ``phs_`` key the worker mints per-run tokens with.

    Each run's ``phe_`` token bills the minting team, so only the master team needs
    admission and spend headroom, not the per-case teams. Scoped tokens cannot
    use an overspend allowance, so the isolated eval ledger needs test credits.
    A model listing and one mint check the catalog and the credential, so a broken
    setup fails here and not as a model error in every case.
    """
    mint_key = f"phs_{secrets.token_hex(24)}"
    refresh_ai_gateway_mint_key(team_id, mint_key)

    base_url = f"http://localhost:{AI_GATEWAY_PORT}"
    credits = requests.post(
        f"{base_url}/internal/accounts/{_team_organization_id(team_id)}/credits",
        json={"amount_usd": AI_GATEWAY_EVAL_CREDITS_USD, "reason": "Local eval test credits"},
        headers={
            "Authorization": f"Bearer {_AI_GATEWAY_INTERNAL_TOKEN}",
            "Idempotency-Key": f"eval-{team_id}-{_AI_GATEWAY_CREDIT_GRANT_ID}",
            "X-Internal-Actor": "eval-harness",
        },
        timeout=10,
    )
    if not 200 <= credits.status_code < 300:
        raise SubprocessStartupError(f"ai-gateway refused eval test credits: HTTP {credits.status_code}")
    headers = {"Authorization": f"Bearer {mint_key}"}
    models = requests.get(f"{base_url}/v1/models", headers=headers, timeout=10)
    models.raise_for_status()
    model_ids = {entry.get("id") for entry in models.json().get("data", [])}
    if agent_model not in model_ids:
        raise SubprocessStartupError(f"The ai-gateway model catalog does not serve {agent_model!r}")
    mint = requests.post(
        f"{base_url}/v1/tokens",
        json={"cap_usd": "0.01", "ttl_seconds": 60, "product": EVAL_AI_PRODUCT, "obo": str(team_id)},
        headers=headers,
        timeout=10,
    )
    if not 200 <= mint.status_code < 300:
        raise SubprocessStartupError(
            f"ai-gateway refused to mint a run token: HTTP {mint.status_code} {mint.text[:300]}"
        )
    logger.info("ai-gateway mint key provisioned for team_id=%d", team_id)
    return mint_key


MCP_FLAG_OVERRIDES_ENV = "EVAL_MCP_FLAG_OVERRIDES"


def run_mcp_flag_overrides() -> dict[str, bool | str]:
    """MCP feature flags this run forces on top of the harness defaults, from ``EVAL_MCP_FLAG_OVERRIDES``.

    A JSON object of flag key to ``true``, ``false`` or a variant key. It lets one suite run with a
    flagged MCP behavior on and off, without that flag changing the instructions of every other run.
    """
    raw = os.environ.get(MCP_FLAG_OVERRIDES_ENV, "").strip()
    if not raw:
        return {}
    try:
        overrides = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError(f"{MCP_FLAG_OVERRIDES_ENV} is not valid JSON: {error}") from error
    if not isinstance(overrides, dict) or not all(isinstance(value, bool | str) for value in overrides.values()):
        raise ValueError(f"{MCP_FLAG_OVERRIDES_ENV} must be a JSON object of flag key to a boolean or a variant key")
    return overrides


def start_mcp_server(
    live_server_url: str,
    skill_archive_url: str | None,
    *,
    exec_skills_enabled: bool,
    skill_archive_sha256: str | None = None,
) -> Callable[[], None]:
    """Start the MCP server as a subprocess for the eval session.

    Pointed at the in-process Django live server (which uses the test DB).
    Uses a non-default port to avoid conflicts with a running dev MCP server.

    Runs the Node-native Hono server via ``pnpm dev``. In production the
    Cloudflare Worker is now a proxy that forwards to a regional Hono
    deployment, so Hono is what real users hit.
    """
    if exec_skills_enabled and skill_archive_url is None:
        raise ValueError("skill_archive_url is required when exec skills are enabled")
    if exec_skills_enabled and skill_archive_sha256 is None:
        raise ValueError("skill_archive_sha256 is required when exec skills are enabled")

    mcp_dir = Path(settings.BASE_DIR) / "services" / "mcp"
    if not (mcp_dir / "node_modules").exists():
        logger.info("Installing MCP server dependencies")
        subprocess.run(["pnpm", "install", "--frozen-lockfile"], cwd=mcp_dir, check=True, capture_output=True)

    api_url = live_server_url

    # The Hono server reads config directly from process env — no wrangler
    # --var wiring needed. PORT picks the listen port; the dev script
    # bundles via esbuild then spawns Node on the bundle.
    env = {
        **os.environ,
        "POSTHOG_API_BASE_URL": api_url,
        "MCP_APPS_BASE_URL": f"http://localhost:{MCP_PORT}",
        "POSTHOG_MCP_APPS_ANALYTICS_BASE_URL": api_url,
        "NODE_ENV": "development",
        "PORT": str(MCP_PORT),
        "HOST": "0.0.0.0",
        # The MCP server evaluates feature flags via posthog-node, which is disabled
        # here (no POSTHOG_ANALYTICS_* config), so every flag would resolve false.
        # Force the selected behavior via the dev/test-only override seam
        # (honored only when NODE_ENV is explicitly development/test — set above).
        # mcp-exec-skills follows the run's skill delivery mode. dashboard-widgets gates
        # the widget batch tools that the dashboard widget evals exercise. The Self-driving
        # activation flag lets the notice reach error tracking results once per conversation,
        # which the signals activation eval measures. The AI visibility flag gates every `aeo-*`
        # tool that the AI visibility evals exercise.
        "FEATURE_FLAG_OVERRIDES": json.dumps(
            {
                "dashboard-widgets": True,
                "notebook-app-builder": True,
                AI_VISIBILITY_ACCESS_FLAG: True,
                **run_mcp_flag_overrides(),
                MCP_EXEC_SKILLS_FEATURE_FLAG: exec_skills_enabled,
                MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG: True,
            }
        ),
    }

    # Never let a shell-level archive URL contaminate the bundled-skills baseline.
    env.pop("POSTHOG_MCP_SKILLS_URL", None)
    env.pop("POSTHOG_MCP_SKILLS_SHA256", None)
    env.pop("POSTHOG_MCP_LOCAL_SKILLS_URL", None)
    if exec_skills_enabled and skill_archive_url is not None:
        env["POSTHOG_MCP_SKILLS_URL"] = skill_archive_url
        assert skill_archive_sha256 is not None
        env["POSTHOG_MCP_SKILLS_SHA256"] = skill_archive_sha256

    logger.info(
        "Starting MCP server (Hono runtime) on port %d (API: %s, exec skills: %s, flag overrides: %s)",
        MCP_PORT,
        api_url,
        exec_skills_enabled,
        run_mcp_flag_overrides() or "none",
    )
    _, stop = LONG_LIVED_SUBPROCESSES.start(
        name="MCP server",
        port=MCP_PORT,
        cmd=["pnpm", "dev"],
        cwd=mcp_dir,
        env=env,
        log_prefix="mcp",
        # Cover the 60-second skill warmup, an in-flight download, and the development build.
        readiness_timeout=120 if exec_skills_enabled else 30,
    )

    logger.info("MCP server ready on port %d", MCP_PORT)
    return stop


def _cargo_target_dir(rust_dir: Path) -> Path:
    """Resolve where cargo drops the debug binaries.

    Defaults to ``rust/target``, but the flox dev shell exports
    ``CARGO_TARGET_DIR`` to a shared out-of-tree location, so honor it — otherwise
    the build lands there while we look under ``rust/target`` and never find it.
    """
    override = os.environ.get("CARGO_TARGET_DIR")
    return Path(override) if override else rust_dir / "target"


def ensure_personhog_binaries() -> None:
    """Build the personhog binaries the harness runs for person/group reads.

    The query API reads persons and groups exclusively through personhog (there is
    no ORM fallback), so the harness stands up ``personhog-replica`` +
    ``personhog-router`` from ``rust/`` against the test persons DB. Building here,
    during preflight, keeps the slow first compile off the async run path.
    """
    _cargo_build(
        ("personhog-replica", "personhog-router"),
        label="personhog binaries",
        reason="The query API reads persons/groups through personhog, which the harness builds from rust/.",
    )


def ensure_flags_service_binary() -> None:
    _cargo_build(
        ("feature-flags",),
        label="the feature-flags service",
        reason="Flag test evaluation calls the feature-flags service, which the harness builds from rust/.",
    )


def ensure_geoip_database() -> None:
    try:
        download = subprocess.run(
            [str(Path(settings.BASE_DIR) / "bin" / "download-mmdb")],
            cwd=settings.BASE_DIR,
            capture_output=True,
            text=True,
            timeout=GEOIP_DOWNLOAD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as e:
        raise PreflightError(
            f"Downloading the GeoIP database the feature-flags service loads took over {e.timeout:.0f}s."
        ) from e
    if download.returncode != 0:
        tail = "\n".join((download.stdout + download.stderr).splitlines()[-10:])
        raise PreflightError(f"Failed to download the GeoIP database the feature-flags service loads:\n{tail}")


def _cargo_build(packages: tuple[str, ...], *, label: str, reason: str) -> None:
    if shutil.which("cargo") is None:
        raise PreflightError(
            f"`cargo` not found on PATH. {reason} Enter the flox dev shell or install the Rust toolchain."
        )

    rust_dir = Path(settings.BASE_DIR) / "rust"
    logger.info("Building %s (first build can take several minutes; later builds are incremental no-ops)", label)
    # Cargo runs in its own process group so a cancel can stop the rustc processes it
    # starts. A SIGINT to the harness alone stops Cargo and leaves the compilers running.
    build = subprocess.Popen(
        ["cargo", "build", *(arg for package in packages for arg in ("-p", package))],
        cwd=rust_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        # The first build compiles the whole dependency tree; only later builds are
        # incremental no-ops. Keep the ceiling well clear of a cold compile.
        stdout, stderr = build.communicate(timeout=20 * 60)
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(build.pid, signal.SIGKILL)
        build.wait()
        raise
    if build.returncode != 0:
        output = (stdout or "") + (stderr or "")
        tail = "\n".join(output.splitlines()[-30:])
        raise PreflightError(f"Failed to build {label} (cargo exit {build.returncode}):\n{tail}")


def start_personhog() -> Callable[[], None]:
    """Start personhog-replica + personhog-router against the test persons DB.

    Django reads persons/groups only through personhog (no ORM fallback), so
    ``/query`` scorers read 0 unless the router is up and ``PERSONHOG_ADDR`` points
    at it. Both run as raw debug binaries — the read path needs no etcd, config
    server, or leader election (the router defaults to ``router_mode=replica``).
    """
    persons_url = os.environ.get("PERSONS_DB_WRITER_URL")
    if not persons_url:
        raise SubprocessStartupError(
            "PERSONS_DB_WRITER_URL is unset. personhog reads the seeded persons DB from it; "
            "start_personhog() must run after EvalDatabase.setup() has provisioned the test persons DB."
        )

    rust_dir = Path(settings.BASE_DIR) / "rust"
    target_dir = _cargo_target_dir(rust_dir)
    replica_bin = target_dir / "debug" / "personhog-replica"
    router_bin = target_dir / "debug" / "personhog-router"

    # METRICS_PORT=0 binds the Prometheus listener to an OS-assigned ephemeral port,
    # so the harness never collides with a dev stack's 9100/9101.
    logger.info("Starting personhog-replica on port %d", PERSONHOG_REPLICA_PORT)
    _, stop_replica = LONG_LIVED_SUBPROCESSES.start(
        name="personhog-replica",
        port=PERSONHOG_REPLICA_PORT,
        cmd=[str(replica_bin)],
        cwd=rust_dir,
        env={
            **os.environ,
            "PRIMARY_DATABASE_URL": persons_url,
            "GRPC_ADDRESS": f"127.0.0.1:{PERSONHOG_REPLICA_PORT}",
            "METRICS_PORT": "0",
            "RUST_LOG": "info",
        },
        log_prefix="personhog-replica",
    )

    logger.info("Starting personhog-router on port %d", PERSONHOG_ROUTER_PORT)
    try:
        _, stop_router = LONG_LIVED_SUBPROCESSES.start(
            name="personhog-router",
            port=PERSONHOG_ROUTER_PORT,
            cmd=[str(router_bin)],
            cwd=rust_dir,
            env={
                **os.environ,
                "REPLICA_URL": f"http://127.0.0.1:{PERSONHOG_REPLICA_PORT}",
                "GRPC_ADDRESS": f"127.0.0.1:{PERSONHOG_ROUTER_PORT}",
                "METRICS_PORT": "0",
                "RUST_LOG": "info",
            },
            log_prefix="personhog-router",
        )
    except Exception:
        stop_replica()
        raise

    logger.info("personhog ready (router on port %d)", PERSONHOG_ROUTER_PORT)

    def stop() -> None:
        try:
            stop_router()
        finally:
            stop_replica()

    return stop


def _passthrough_env(names: tuple[str, ...]) -> dict[str, str]:
    return {name: os.environ[name] for name in names if name in os.environ}


def _wait_for_redis_ready(url: str, *, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    client = redis.Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1)
    last_error: Exception | None = None
    try:
        while time.monotonic() < deadline:
            try:
                client.ping()
                return
            except (RedisConnectionError, RedisTimeoutError, RedisResponseError) as error:
                last_error = error
                time.sleep(0.25)
    finally:
        client.close()
    raise SubprocessStartupError(
        f"The feature-flags service Redis did not answer PING within {timeout_seconds:.0f}s: {last_error}"
    )


def _ensure_docker_network(name: str, env: dict[str, str]) -> None:
    exists = subprocess.run(
        ["docker", "network", "inspect", name], env=env, capture_output=True, check=False, timeout=60
    )
    if exists.returncode == 0:
        return
    created = subprocess.run(
        ["docker", "network", "create", "--driver", "bridge", name],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if created.returncode != 0 and "already exists" not in created.stderr:
        raise SubprocessStartupError(
            f"Failed to create the Docker network for the feature-flags service Redis: {created.stderr.strip()}"
        )


def start_flags_service_redis() -> tuple[str, Callable[[], None]]:
    """Start a Redis container for the feature-flags service and return its URL and a stop callback.

    The dev Redis has no password, and a Docker sandbox can reach it, so a sandbox could plant
    flag definitions that the service trusts before it reads Postgres. This container takes a
    random password for each run. The password reaches the container through its environment
    and Redis through stdin, so it never shows up in a command line. A sandbox that reaches the
    port can't authenticate. The container runs on its own Docker network, so a sandbox on the
    default bridge can't see its traffic. The container is removed when it stops, and a leftover
    one from a killed run is removed first.
    """
    password = secrets.token_urlsafe(24)
    docker_env = _passthrough_env(DOCKER_CLIENT_ENV_PASSTHROUGH)
    try:
        subprocess.run(
            ["docker", "rm", "--force", FLAGS_SERVICE_REDIS_CONTAINER],
            env=docker_env,
            capture_output=True,
            check=False,
            timeout=60,
        )
    except FileNotFoundError as error:
        raise SubprocessStartupError(
            "docker is not on PATH. The feature-flags service needs a Redis container for each eval run."
        ) from error
    _ensure_docker_network(FLAGS_SERVICE_REDIS_NETWORK, docker_env)

    _, stop = LONG_LIVED_SUBPROCESSES.start(
        name="feature-flags-redis",
        port=FLAGS_SERVICE_REDIS_PORT,
        cmd=[
            "docker",
            "run",
            "--rm",
            "--name",
            FLAGS_SERVICE_REDIS_CONTAINER,
            "--network",
            FLAGS_SERVICE_REDIS_NETWORK,
            "--publish",
            f"127.0.0.1:{FLAGS_SERVICE_REDIS_PORT}:6379",
            "--env",
            "REDIS_PASSWORD",
            FLAGS_SERVICE_REDIS_IMAGE,
            "sh",
            "-c",
            FLAGS_SERVICE_REDIS_SCRIPT,
        ],
        cwd=Path(settings.BASE_DIR),
        env={**docker_env, "REDIS_PASSWORD": password},
        log_prefix="feature-flags-redis",
        readiness_timeout=FLAGS_SERVICE_REDIS_START_TIMEOUT_SECONDS,
    )
    url = f"redis://:{password}@127.0.0.1:{FLAGS_SERVICE_REDIS_PORT}/0"
    try:
        _wait_for_redis_ready(url, timeout_seconds=FLAGS_SERVICE_REDIS_READY_TIMEOUT_SECONDS)
    except Exception:
        stop()
        raise
    return url, stop


def start_flags_service() -> Callable[[], None]:
    """Start the Rust feature-flags service against the eval test databases.

    Django's flag test evaluation calls this service. Every flag read must come from the test
    database, never from a cache a dev service or a sandbox could have written:

    - Its Redis caches live in a container the harness starts for each run, with a random
      password. Eval team ids overlap with dev team ids, so the dev Redis would also serve a
      dev team's flags.
    - The service has no switch to turn its S3 fallback off, so it points at a local port
      nothing listens on. Each read fails at once and falls through to Postgres, and with an
      endpoint set the S3 client never falls back to real AWS.
    - Cookieless mode is off, so the cookieless client, which takes no password, never reads
      the dev Redis.
    - The environment is built from an allowlist, so optional backends such as the realtime
      cohort database and request body logging stay off unless the harness sets them.
    """
    persons_url = os.environ.get("PERSONS_DB_WRITER_URL")
    if not persons_url:
        raise SubprocessStartupError(
            "PERSONS_DB_WRITER_URL is unset. The feature-flags service reads persons from it; "
            "start_flags_service() must run after EvalDatabase.setup() has provisioned the test persons DB."
        )

    rust_dir = Path(settings.BASE_DIR) / "rust"
    database_url = _default_test_database_url()
    redis_url, stop_redis = start_flags_service_redis()
    env = _passthrough_env(FLAGS_SERVICE_ENV_PASSTHROUGH)
    env.update(
        {
            "ADDRESS": f"127.0.0.1:{FLAGS_SERVICE_PORT}",
            "READ_DATABASE_URL": database_url,
            "WRITE_DATABASE_URL": database_url,
            "PERSONS_READ_DATABASE_URL": persons_url,
            "PERSONS_WRITE_DATABASE_URL": persons_url,
            "BEHAVIORAL_COHORTS_READ_DATABASE_URL": "",
            "REDIS_URL": redis_url,
            "REDIS_READER_URL": redis_url,
            "FLAGS_REDIS_URL": redis_url,
            "FLAGS_REDIS_READER_URL": redis_url,
            "COOKIELESS_DISABLED": "true",
            "CACHE_TTL_SECONDS": "1",
            "OBJECT_STORAGE_ENDPOINT": FLAGS_SERVICE_UNREACHABLE_S3_ENDPOINT,
            "OBJECT_STORAGE_BUCKET": FLAGS_SERVICE_EMPTY_BUCKET,
            "HYPERCACHE_S3_TIMEOUT_MS": "500",
            "AWS_MAX_ATTEMPTS": "1",
            "AWS_ACCESS_KEY_ID": "eval-unused",
            "AWS_SECRET_ACCESS_KEY": "eval-unused",
            "AWS_EC2_METADATA_DISABLED": "true",
            "INTERNAL_REQUEST_TOKEN": settings.INTERNAL_REQUEST_TOKEN,
            "SECRET_KEY": settings.SECRET_KEY,
            "FLAGS_SECRET_KEYS": ",".join(settings.FLAGS_SECRET_KEYS),
            "MAXMIND_DB_PATH": str(Path(settings.BASE_DIR) / "share" / "GeoLite2-City.mmdb"),
            "RUST_LOG": FLAGS_SERVICE_RUST_LOG,
        }
    )

    logger.info("Starting the feature-flags service on port %d", FLAGS_SERVICE_PORT)
    try:
        process, stop_service = LONG_LIVED_SUBPROCESSES.start(
            name="feature-flags",
            port=FLAGS_SERVICE_PORT,
            cmd=[str(_cargo_target_dir(rust_dir) / "debug" / "feature-flags")],
            cwd=rust_dir,
            env=env,
            log_prefix="feature-flags",
        )
    except Exception:
        stop_redis()
        raise
    try:
        _wait_for_http_ready(
            "feature-flags service",
            f"http://127.0.0.1:{FLAGS_SERVICE_PORT}/_readiness",
            timeout_seconds=FLAGS_SERVICE_READY_TIMEOUT_SECONDS,
            process=process,
        )
    except Exception:
        stop_service()
        stop_redis()
        raise
    logger.info("feature-flags service ready on port %d", FLAGS_SERVICE_PORT)

    def stop() -> None:
        try:
            stop_service()
        finally:
            stop_redis()

    return stop


def _default_test_database_url() -> str:
    database = connections["default"].settings_dict
    return postgres_url(database, database["NAME"])


def build_local_skills(*, set_bind_mount_env: bool, output_dir: Path | None = None) -> Path:
    """Build rendered skills from this checkout.

    Eval runs supply a private output directory so shared builds cannot enter the snapshot.

    Depends on ``DEBUG=True`` being active while the skill renderer runs — some
    template helpers (e.g. HogQL example rendering) guard on that setting. The
    harness sets ``DEBUG=1`` in the environment before ``django.setup()``, so
    that ordering holds by the time this runs.

    A failed build raises instead of reusing an older ``dist/skills``: the cache
    would pin the new source hash onto the old output, and every later run would
    silently give the agent skills from another branch or edit.
    """
    cache = LocalSkillsCache(output_dir=output_dir)
    source_hash = cache.source_sha256
    dist_dir = cache.ensure_built(allow_stale=False)
    if cache.source_sha256 != source_hash:
        raise RuntimeError("Skill sources changed during the eval build")
    if set_bind_mount_env:
        os.environ[ENV_LOCAL_SKILLS_HOST_PATH] = str(dist_dir)
    return dist_dir


def package_local_skills_archive(skills_dir: Path, archive_path: Path | None = None) -> Path:
    """Create a deterministic MCP archive from the rendered working-tree skills."""
    destination = archive_path or skills_dir.parent / "skills.zip"
    destination.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for file_path in sorted(skills_dir.rglob("*")):
            if not file_path.is_file():
                continue
            relative_path = file_path.relative_to(skills_dir)
            if any(part.startswith(".") or part == "__pycache__" for part in relative_path.parts):
                continue
            info = zipfile.ZipInfo(relative_path.as_posix(), date_time=_ZIP_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, file_path.read_bytes())

    return destination


def start_skill_archive_server(archive_path: Path) -> tuple[str, Callable[[], None]]:
    """Serve the local skill archive to MCP under a content-addressed URL."""
    archive_digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()[:16]
    archive_url = f"http://127.0.0.1:{SKILL_ARCHIVE_PORT}/{archive_path.name}?v={archive_digest}"
    logger.info("Starting skill archive server on port %d", SKILL_ARCHIVE_PORT)
    _, stop = LONG_LIVED_SUBPROCESSES.start(
        name="skill archive server",
        port=SKILL_ARCHIVE_PORT,
        cmd=[
            sys.executable,
            "-m",
            "http.server",
            str(SKILL_ARCHIVE_PORT),
            "--bind",
            "127.0.0.1",
            "--directory",
            str(archive_path.parent),
        ],
        cwd=archive_path.parent,
        env={**os.environ},
        log_prefix="skill-archive",
    )
    return archive_url, stop


def stop_all_subprocesses() -> None:
    LONG_LIVED_SUBPROCESSES.stop_all()
