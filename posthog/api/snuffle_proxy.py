"""Proxy PromQL and LogQL queries to Snuffle.

Snuffle (https://github.com/PostHog/snuffle) is the PromQL/LogQL bridge deployed alongside the
logs ClickHouse cluster. It speaks the Prometheus and Loki HTTP APIs and translates them to
ClickHouse SQL. PostHog owns authentication and tenant resolution: the viewset resolves the team
from the URL and forwards the request with an ``X-Team-ID`` header, which Snuffle turns into a
tenant filter on every ClickHouse query. Snuffle's own credential is the ClickHouse user, sent as
HTTP Basic auth and never exposed to the API caller.
"""

import re
import json
import time
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import ClassVar

from django.conf import settings
from django.http import HttpResponse, QueryDict

import httpx
import requests
import structlog
from drf_spectacular.utils import extend_schema
from requests.auth import HTTPBasicAuth
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser
from rest_framework.request import Request

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api_queries_budget import debit
from posthog.clickhouse.client.connection import ClickHouseCredentials, ClickHouseUser, Workload, connection_creds
from posthog.hogql_queries.query_runner import api_queries_budget_enforcement_enabled, get_api_queries_budget_status
from posthog.permissions import PostHogFeatureFlagPermission
from posthog.rate_limit import ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle
from posthog.security.outbound_proxy import internal_httpx_async_client, internal_requests

logger = structlog.get_logger(__name__)

# This private-alpha flag gates all Snuffle proxy endpoints.
# New subclasses use the flag by default.
SNUFFLE_API_FEATURE_FLAG = "logs-metrics-snuffle-api"

TEAM_ID_HEADER = "X-Team-ID"
SNUFFLE_READ_BYTES_HEADER = "X-Snuffle-ClickHouse-Read-Bytes"
# Debit outside the response-critical path. The bound limits work retained in a web process if
# Redis is slow or unavailable; a skipped debit is safe because the budget deliberately fails open.
SNUFFLE_BUDGET_DEBIT_MAX_PENDING = 8
_snuffle_budget_debit_slots = threading.BoundedSemaphore(SNUFFLE_BUDGET_DEBIT_MAX_PENDING)
_snuffle_budget_debit_executor: ThreadPoolExecutor | None = None
_snuffle_budget_debit_executor_lock = threading.Lock()
# Snuffle also accepts the tenant as a `team_id` parameter, with lower precedence than the header;
# strip it so the forwarded request only ever names the team from the URL. PostHog accepts the
# caller's personal API key as a parameter too, and that must never leave PostHog.
STRIPPED_PARAMS = frozenset({"team_id", "personal_api_key"})


def _forwardable(params: QueryDict) -> dict[str, list[str]]:
    return {key: values for key, values in params.lists() if key not in STRIPPED_PARAMS}


def _error_response(status_code: int, error_type: str, message: str) -> HttpResponse:
    # Prometheus/Loki error envelope, so clients surface `error` the same way they do for
    # upstream failures.
    return HttpResponse(
        json.dumps({"status": "error", "errorType": error_type, "error": message}),
        status=status_code,
        content_type="application/json",
    )


def _read_bytes_from(upstream: requests.Response | httpx.Response) -> int | None:
    """Read the total ClickHouse bytes that Snuffle reports for this request.

    A missing or malformed header means an older or unhealthy upstream. Metering
    must fail open in that case, like the shared query budget does.
    """
    value = upstream.headers.get(SNUFFLE_READ_BYTES_HEADER)
    if value is None:
        return None
    try:
        bytes_read = int(value)
    except (TypeError, ValueError):
        logger.warning("snuffle_proxy_invalid_read_bytes", value=value)
        return None
    return bytes_read if bytes_read >= 0 else None


def _elapsed_ms(start: float, end: float | None = None) -> int:
    return round(((time.monotonic() if end is None else end) - start) * 1000)


def _get_snuffle_budget_debit_executor() -> ThreadPoolExecutor:
    # Start the threads in the serving worker rather than in a pre-fork parent process.
    global _snuffle_budget_debit_executor
    if _snuffle_budget_debit_executor is None:
        with _snuffle_budget_debit_executor_lock:
            if _snuffle_budget_debit_executor is None:
                _snuffle_budget_debit_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="snuffle-budget")
    return _snuffle_budget_debit_executor


def schedule_snuffle_budget_debit(team_id: str, bytes_read: int) -> None:
    """Debit the query budget without delaying a completed Snuffle response."""
    if not _snuffle_budget_debit_slots.acquire(blocking=False):
        logger.warning("snuffle_proxy_budget_debit_skipped", team_id=team_id, reason="saturated")
        return

    def _debit() -> None:
        try:
            debit(team_id, bytes_read)
        except Exception:
            logger.exception("snuffle_proxy_budget_debit_failed", team_id=team_id)
        finally:
            _snuffle_budget_debit_slots.release()

    try:
        _get_snuffle_budget_debit_executor().submit(_debit)
    except Exception:
        _snuffle_budget_debit_slots.release()
        logger.exception("snuffle_proxy_budget_debit_submit_failed", team_id=team_id)


class SnuffleNotConfiguredError(Exception):
    """Raised when no Snuffle URL is configured for this deployment."""


def snuffle_url(workload: Workload) -> str:
    return settings.SNUFFLE_METRICS_URL if workload == Workload.METRICS else settings.SNUFFLE_APM_URL


def _snuffle_auth(ch_user: ClickHouseUser, workload: Workload) -> HTTPBasicAuth | None:
    # A token-backed user's file rotates, so the credential is read for each request.
    if (creds := connection_creds(workload, ch_user)) is not None:
        return HTTPBasicAuth(creds.user, creds.read_password())
    if workload == Workload.METRICS:
        fallback = ClickHouseCredentials(
            user=settings.SNUFFLE_METRICS_USER,
            password=settings.SNUFFLE_METRICS_PASSWORD,
            password_file=settings.SNUFFLE_METRICS_PASSWORD_FILE,
        )
    else:
        fallback = ClickHouseCredentials(
            user=settings.SNUFFLE_APM_USER,
            password=settings.SNUFFLE_APM_PASSWORD,
            password_file=settings.SNUFFLE_APM_PASSWORD_FILE,
        )
    return HTTPBasicAuth(fallback.user, fallback.read_password()) if fallback.user else None


def snuffle_request(
    team_id: int,
    method: str,
    upstream_path: str,
    *,
    params: dict[str, list[str]] | dict[str, str] | None = None,
    data: dict[str, list[str]] | dict[str, str] | None = None,
    accept: str = "application/json",
    timeout: float | None = None,
    ch_user: ClickHouseUser | None = None,
    workload: Workload = Workload.LOGS,
    stream: bool = False,
) -> requests.Response:
    """Send one request to Snuffle as `team_id` and debit the bytes it read from the query budget.

    `upstream_path` is the Snuffle path, for example ``/api/v1/query_range``. `workload` picks the
    Snuffle: METRICS for PromQL, LOGS for LogQL. Snuffle connects to ClickHouse as `ch_user` when
    it is a registered user of that workload's cluster. Without a `ch_user` it connects as SNUFFLE,
    once the deployment registers that user, and as the configured Snuffle user until then. Network
    errors from `requests` propagate, so each caller can map them to its own error format. With
    `stream` the body is left unread, so a caller can cap its size, and must close the response.
    """
    base_url = snuffle_url(workload)
    if not base_url:
        raise SnuffleNotConfiguredError("PromQL/LogQL query API is not configured")
    headers = {TEAM_ID_HEADER: str(team_id), "Accept": accept}
    auth = _snuffle_auth(ch_user or ClickHouseUser.SNUFFLE, workload)
    upstream = internal_requests.request(
        method,
        f"{base_url.rstrip('/')}{upstream_path}",
        params=params,
        data=data,
        headers=headers,
        auth=auth,
        timeout=settings.SNUFFLE_APM_TIMEOUT_SECONDS if timeout is None else timeout,
        stream=stream,
    )
    bytes_read = _read_bytes_from(upstream)
    if bytes_read is not None:
        schedule_snuffle_budget_debit(str(team_id), bytes_read)
    return upstream


@asynccontextmanager
async def snuffle_stream(
    team_id: int,
    method: str,
    upstream_path: str,
    *,
    data: dict[str, str],
    workload: Workload = Workload.LOGS,
) -> AsyncIterator[httpx.Response]:
    base_url = snuffle_url(workload)
    if not base_url:
        raise SnuffleNotConfiguredError("PromQL/LogQL query API is not configured")
    auth = _snuffle_auth(ClickHouseUser.SNUFFLE, workload)
    async with internal_httpx_async_client(timeout=settings.SNUFFLE_APM_TIMEOUT_SECONDS) as client:
        async with client.stream(
            method,
            f"{base_url.rstrip('/')}{upstream_path}",
            data=data,
            headers={TEAM_ID_HEADER: str(team_id), "Accept": "application/json"},
            auth=(auth.username, auth.password) if auth else None,
        ) as upstream:
            bytes_read = _read_bytes_from(upstream)
            if bytes_read is not None:
                schedule_snuffle_budget_debit(str(team_id), bytes_read)
            yield upstream


class SnuffleProxyViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    """Base for the team-scoped Prometheus- and Loki-compatible query endpoints.

    Subclasses set ``scope_object``, ``upstream_prefix`` (the Snuffle path the ``api/v1/``
    suffix maps onto) and ``allowed_paths`` (read-only endpoints, matched against the rest
    of the path). Anything else, including remote write and push, is rejected before it
    leaves PostHog.
    """

    upstream_prefix: ClassVar[str]
    allowed_paths: ClassVar[tuple[re.Pattern[str], ...]]
    workload: ClassVar[Workload] = Workload.LOGS

    scope_object_read_actions = ["proxy"]
    posthog_feature_flag = SNUFFLE_API_FEATURE_FLAG
    permission_classes = [PostHogFeatureFlagPermission]
    # The Prometheus and Loki APIs take POST bodies as form fields, the same shape as the query string.
    parser_classes = [FormParser]
    # Kept as a fallback until the upstream version that reports read bytes is deployed.
    # The byte-budget flag removes these request-count limits before the proxy action runs.
    throttle_classes = [ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle]

    def _is_api_queries_budget_enforced(self) -> bool:
        if not hasattr(self, "_api_queries_budget_enforced"):
            self._api_queries_budget_enforced = api_queries_budget_enforcement_enabled(self.team)
        return self._api_queries_budget_enforced

    def get_throttles(self):
        if self._is_api_queries_budget_enforced():
            return []
        return super().get_throttles()

    def before_forward(self, request: Request, path: str) -> None:
        """Runs once for each request that the proxy forwards upstream. Subclasses override it."""

    @extend_schema(exclude=True)
    @action(detail=False, methods=["GET", "POST"], url_path=r"api/v1/(?P<path>[A-Za-z0-9_./-]+)")
    def proxy(self, request: Request, path: str, **kwargs) -> HttpResponse:
        # The router's trailing slash is optional and the path group can capture it, so without
        # this `.../api/v1/query/` misses the allowlist while `.../api/v1/query` matches.
        path = path.rstrip("/")
        if not any(pattern.fullmatch(path) for pattern in self.allowed_paths):
            return _error_response(status.HTTP_404_NOT_FOUND, "not_found", f"unsupported endpoint: {path}")

        if not snuffle_url(self.workload):
            return _error_response(
                status.HTTP_501_NOT_IMPLEMENTED, "unavailable", "PromQL/LogQL query API is not configured"
            )

        started = time.monotonic()
        team_id = self.team_id
        enforcement_enabled = self._is_api_queries_budget_enforced()
        budget_status = get_api_queries_budget_status(self.team) if enforcement_enabled else None
        if budget_status is not None and budget_status.remaining_bytes <= 0:
            response = _error_response(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "rate_limited",
                "ClickHouse query byte budget exhausted. Try again later.",
            )
            response["Retry-After"] = str(budget_status.retry_after_seconds)
            return response

        self.before_forward(request, path)
        method = request.method or "GET"
        body = _forwardable(request.data) if method == "POST" and isinstance(request.data, QueryDict) else None
        timeout = settings.SNUFFLE_METRICS_TIMEOUT_SECONDS if self.workload == Workload.METRICS else None

        forwarded = time.monotonic()
        pre_forward_ms = _elapsed_ms(started, forwarded)
        try:
            upstream = snuffle_request(
                team_id,
                method,
                f"{self.upstream_prefix}/{path}",
                params=_forwardable(request.query_params),
                data=body,
                accept=request.headers.get("Accept", "application/json"),
                timeout=timeout,
                workload=self.workload,
            )
        except requests.Timeout:
            logger.warning(
                "snuffle_proxy_timeout",
                team_id=team_id,
                path=path,
                pre_forward_ms=pre_forward_ms,
                upstream_ms=_elapsed_ms(forwarded),
            )
            return _error_response(status.HTTP_504_GATEWAY_TIMEOUT, "timeout", "query timed out")
        except requests.RequestException:
            logger.exception(
                "snuffle_proxy_unreachable",
                team_id=team_id,
                path=path,
                pre_forward_ms=pre_forward_ms,
                upstream_ms=_elapsed_ms(forwarded),
            )
            return _error_response(status.HTTP_502_BAD_GATEWAY, "unavailable", "query backend is unreachable")

        bytes_read = _read_bytes_from(upstream)
        logger.info(
            "snuffle_proxy_forwarded",
            team_id=team_id,
            path=path,
            status=upstream.status_code,
            pre_forward_ms=pre_forward_ms,
            upstream_ms=_elapsed_ms(forwarded),
            read_bytes=bytes_read,
        )

        if upstream.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
            # Snuffle only rejects the ClickHouse credential we sent, never the caller, so this is
            # our misconfiguration and must not read as the caller's auth failure.
            logger.error("snuffle_proxy_rejected_credentials", team_id=team_id, path=path, status=upstream.status_code)
            return _error_response(status.HTTP_502_BAD_GATEWAY, "unavailable", "query backend rejected the request")
        if upstream.status_code >= 500:
            logger.warning("snuffle_proxy_upstream_error", team_id=team_id, path=path, status=upstream.status_code)

        response = HttpResponse(
            upstream.content,
            status=upstream.status_code,
            content_type=upstream.headers.get("Content-Type", "application/json"),
        )
        if bytes_read is not None:
            response["X-PostHog-Query-Bytes-Read"] = str(bytes_read)
        return response
