import time
import random
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone

import requests
import structlog
import posthoganalytics
from celery import Task, shared_task
from celery.exceptions import SoftTimeLimitExceeded
from prometheus_client import Counter, Gauge, Histogram

from posthog.egress.browserless.transport import BrowserlessEgressBudgetExhausted, browserless_request
from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.models.team.team_heatmap_config import TeamHeatmapConfig
from posthog.ph_client import ph_scoped_capture
from posthog.scoping_audit import skip_team_scope_audit
from posthog.security.url_validation import is_url_allowed
from posthog.tasks.utils import CeleryQueue

from products.web_analytics.backend.api.heatmaps_utils import DEFAULT_TARGET_WIDTHS, MAX_TARGET_WIDTHS, PREWARM_TTL
from products.web_analytics.backend.models import HeatmapSnapshot, SavedHeatmap
from products.web_analytics.backend.screenshot_settings import normalize_screenshot_hostname

logger = structlog.get_logger(__name__)

HEATMAP_SCREENSHOT_COOKIE_NAME = "__ph_heatmap_render"

HEATMAP_SCREENSHOT_CREDENTIAL_DELIVERY = Counter(
    "heatmap_screenshot_credential_delivery",
    "Whether a screenshot render included the bypass cookie",
    labelnames=["reason"],
)

# Reclaim a hung worker rather than letting a stuck render hold an EXPORTS slot for the full retry budget.
HEATMAP_SCREENSHOT_SOFT_TIME_LIMIT = 600  # seconds
HEATMAP_SCREENSHOT_TIME_LIMIT = HEATMAP_SCREENSHOT_SOFT_TIME_LIMIT + 30
# Reject implausibly large Browserless responses before they reach worker memory / Postgres.
HEATMAP_SCREENSHOT_MAX_BYTES = 20 * 1024 * 1024
HEATMAP_SCREENSHOT_STUCK_THRESHOLD_SECONDS = HEATMAP_SCREENSHOT_TIME_LIMIT + 60
HEATMAP_SCREENSHOT_STUCK_SAMPLE_SIZE = 20
PAGE_HTTP_STATUS_MAX_RETRIES = 2

# Browserless' scrollPage stops only when document.body.scrollHeight is reached, so on pages where body is
# taller than the window can scroll (CSS zoom, fixed-height body) it loops until the session times out.
# This stops when the window stops moving or when its budget runs out, so infinite-scroll pages also finish.
# It runs as the waitForFunction predicate, which goes over CDP: an injected <script> tag is blocked by a
# page's CSP. Browserless can call the predicate more than once, so it reuses one scroll per page.
HEATMAP_SCROLL_BUDGET_MS = 20_000
HEATMAP_SCROLL_WAIT_TIMEOUT_MS = HEATMAP_SCROLL_BUDGET_MS + 10_000
HEATMAP_SCROLL_FN = f"""async () => {{
    window.__phHeatmapScroll = window.__phHeatmapScroll || new Promise((resolve) => {{
        const deadline = Date.now() + {HEATMAP_SCROLL_BUDGET_MS};
        let lastY = -1;
        let stillSteps = 0;
        const step = () => {{
            window.scrollBy(0, Math.floor(window.innerHeight / 2));
            stillSteps = window.pageYOffset === lastY ? stillSteps + 1 : 0;
            lastY = window.pageYOffset;
            if (stillSteps >= 3 || Date.now() >= deadline) {{
                window.scrollTo(0, 0);
                setTimeout(resolve, 500);
                return;
            }}
            setTimeout(step, 100);
        }};
        step();
    }});
    await window.__phHeatmapScroll;
}}"""

HEATMAP_SCREENSHOT_SUCCEEDED = Counter(
    "heatmap_screenshot_task_succeeded",
    "A heatmap screenshot task succeeded",
)
HEATMAP_SCREENSHOT_FAILED = Counter(
    "heatmap_screenshot_task_failed",
    "A heatmap screenshot task failed",
    labelnames=["failure_type"],
)
HEATMAP_SCREENSHOT_TIMER = Histogram(
    "heatmap_screenshot_task_duration_seconds",
    "End-to-end heatmap screenshot render time",
    labelnames=["outcome"],
    buckets=(1, 5, 10, 30, 60, 120, 240, 300, 360, 420, 480, 540, 600, float("inf")),
)
HEATMAP_BROWSERLESS_REQUEST_SECONDS = Histogram(
    "heatmap_screenshot_browserless_request_duration_seconds",
    "Latency of a single Browserless /screenshot call",
    labelnames=["outcome", "width_bucket"],
    buckets=(0.5, 1, 2, 5, 10, 20, 30, 60, 120, float("inf")),
)
HEATMAP_SCREENSHOT_STUCK_PROCESSING = Gauge(
    "heatmap_screenshot_stuck_processing",
    "Screenshot heatmaps still processing past the task time limit",
)


class BrowserlessError(Exception):
    """Base class for Browserless /screenshot failures."""

    def __init__(self, message: str, *, status_code: int | None = None, cause: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.cause = cause


class BrowserlessTransientError(BrowserlessError):
    """A failure that may succeed on retry (5xx, timeout, empty/blank render)."""


class BrowserlessPermanentError(BrowserlessError):
    """A failure that will not be fixed by retrying (4xx, misconfiguration, oversized output)."""


class PageHttpStatusError(BrowserlessPermanentError):
    """The customer's page answered the render with a non-2xx, so the capture is a picture of that."""

    @property
    def retryable(self) -> bool:
        return self.status_code in (408, 429) or (self.status_code is not None and 500 <= self.status_code < 600)


def is_retryable_failure(e: BaseException) -> bool:
    if isinstance(e, PageHttpStatusError):
        return e.retryable
    return not isinstance(e, BrowserlessPermanentError)


def _width_bucket(width: int) -> str:
    if width < 500:
        return "mobile"
    if width < 900:
        return "tablet"
    if width < 1440:
        return "desktop"
    return "wide"


def _classify_failure(e: BaseException) -> str:
    if isinstance(e, SoftTimeLimitExceeded):
        return "soft_time_limit"
    if isinstance(e, PageHttpStatusError):
        return "page_http_status"
    if isinstance(e, BrowserlessError):
        if e.cause in ("not_configured", "invalid_image", "ssrf_blocked"):
            return e.cause
        if e.cause in ("empty_body", "non_image", "non_jpeg", "oversized"):
            return "validation_error"
        if e.cause == "egress_budget_exhausted":
            return "egress_budget_exhausted"
        if e.cause == "request_exception":
            return "browserless_timeout"
        if e.status_code is not None:
            if e.status_code == 408:
                return "browserless_timeout"
            if 400 <= e.status_code < 500:
                return "browserless_4xx"
            if e.status_code >= 500:
                return "browserless_5xx"
    return "unknown"


def _capture_mode_usage(
    screenshot: SavedHeatmap,
    *,
    success: bool,
    width_count: int | None = None,
    duration_seconds: float | None = None,
    error_type: str | None = None,
    failure_type: str | None = None,
    page_status: int | None = None,
) -> None:
    # ph_scoped_capture (not posthoganalytics.capture) — events from Celery tasks are otherwise
    # silently lost; no-ops off PostHog Cloud. Telemetry must never fail the task, so swallow errors.
    team = screenshot.team
    try:
        with ph_scoped_capture() as capture:
            capture(
                distinct_id=str(team.uuid),
                event="heatmap screenshot generated",
                properties={
                    "mode": "browserless",
                    "success": success,
                    "width_count": width_count,
                    "duration_seconds": duration_seconds,
                    "error_type": error_type,
                    "failure_type": failure_type,
                    "page_status": page_status,
                    "team_id": team.id,
                    "screenshot_id": str(screenshot.id),
                },
                groups={"organization": str(team.organization_id), "project": str(team.id)},
            )
    except Exception:
        logger.warning("heatmap_screenshot.usage_capture_failed", screenshot_id=screenshot.id, exc_info=True)


def _record_failure(screenshot: SavedHeatmap, e: Exception, *, started_at: float | None = None) -> None:
    failure_type = _classify_failure(e)
    screenshot.status = SavedHeatmap.Status.FAILED
    screenshot.exception = str(e)
    screenshot.save(update_fields=["status", "exception"])

    HEATMAP_SCREENSHOT_FAILED.labels(failure_type=failure_type).inc()
    if started_at is not None:
        HEATMAP_SCREENSHOT_TIMER.labels(outcome="failed").observe(time.monotonic() - started_at)

    _capture_mode_usage(
        screenshot,
        success=False,
        error_type=type(e).__name__,
        failure_type=failure_type,
        page_status=e.status_code if isinstance(e, PageHttpStatusError) else None,
    )

    logger.exception(
        "heatmap_screenshot.failed",
        screenshot_id=screenshot.id,
        team_id=screenshot.team_id,
        url=screenshot.url,
        failure_type=failure_type,
        exception=str(e),
        exc_info=True,
    )

    capture_exception(
        e,
        additional_properties={
            "celery_task": "heatmap_screenshot",
            "team_id": screenshot.team_id,
            "screenshot_id": screenshot.id,
        },
    )


@shared_task(
    bind=True,
    ignore_result=True,
    queue=CeleryQueue.EXPORTS.value,
    max_retries=3,
    soft_time_limit=HEATMAP_SCREENSHOT_SOFT_TIME_LIMIT,
    time_limit=HEATMAP_SCREENSHOT_TIME_LIMIT,
)
def generate_heatmap_screenshot(self: Task, screenshot_id: str) -> None:
    try:
        screenshot = SavedHeatmap.objects.select_related("team", "created_by").get(id=screenshot_id)
    except SavedHeatmap.DoesNotExist:
        logger.exception("heatmap_screenshot.not_found", screenshot_id=screenshot_id)
        return

    queue_wait_seconds = max((timezone.now() - screenshot.updated_at).total_seconds(), 0.0)
    logger.info(
        "heatmap_screenshot.started",
        screenshot_id=screenshot.id,
        team_id=screenshot.team_id,
        url=screenshot.url,
        retries=self.request.retries,
        task_id=self.request.id,
        queue_wait_seconds=round(queue_wait_seconds, 2),
    )

    started_at = time.monotonic()
    with posthoganalytics.new_context():
        posthoganalytics.tag("team_id", screenshot.team_id)
        posthoganalytics.tag("screenshot_id", screenshot.id)

        try:
            ok, err = is_url_allowed(screenshot.url)
            if not ok:
                screenshot.status = SavedHeatmap.Status.FAILED
                screenshot.exception = f"SSRF blocked: {err}"
                screenshot.save(update_fields=["status", "exception"])
                HEATMAP_SCREENSHOT_FAILED.labels(failure_type="ssrf_blocked").inc()
                HEATMAP_SCREENSHOT_TIMER.labels(outcome="failed").observe(time.monotonic() - started_at)
                logger.warning(
                    "heatmap_screenshot.ssrf_blocked",
                    screenshot_id=screenshot.id,
                    team_id=screenshot.team_id,
                    url=screenshot.url,
                    reason=err,
                )
                return

            width_count = _generate_screenshots(screenshot)
            duration_seconds = round(time.monotonic() - started_at, 2)

            # If a create expanded target_widths mid-render, finish the new widths in a follow-up run
            # rather than marking complete. The row lock keeps this in step with the create's enqueue check.
            with transaction.atomic():
                locked = SavedHeatmap.objects.select_for_update().get(id=screenshot.id)
                remaining = _unrendered_widths(locked)
                if not remaining:
                    locked.status = SavedHeatmap.Status.COMPLETED
                    locked.save(update_fields=["status", "updated_at"])

            if remaining:
                logger.info(
                    "heatmap_screenshot.followup_enqueued",
                    screenshot_id=screenshot.id,
                    team_id=screenshot.team_id,
                    remaining=remaining,
                )
                generate_heatmap_screenshot.delay(screenshot.id)
                return

            HEATMAP_SCREENSHOT_SUCCEEDED.inc()
            HEATMAP_SCREENSHOT_TIMER.labels(outcome="succeeded").observe(duration_seconds)

            _capture_mode_usage(
                screenshot,
                success=True,
                width_count=width_count,
                duration_seconds=duration_seconds,
            )

            logger.info(
                "heatmap_screenshot.completed",
                screenshot_id=screenshot.id,
                team_id=screenshot.team_id,
                url=screenshot.url,
                mode="browserless",
                width_count=width_count,
                duration_seconds=duration_seconds,
            )

        except Exception as e:
            # Transient Browserless failure: retry with backoff, but only record FAILED + emit the
            # failure event once retries are exhausted, so a blip doesn't flap the status or inflate
            # the failure metric.
            permanent = isinstance(e, SoftTimeLimitExceeded) or not is_retryable_failure(e)
            page_error = isinstance(e, PageHttpStatusError)
            max_retries = PAGE_HTTP_STATUS_MAX_RETRIES if page_error else self.max_retries
            if permanent or self.request.called_directly or self.request.retries >= max_retries:
                _record_failure(screenshot, e, started_at=started_at)
                raise
            countdown = min(2 ** (self.request.retries + 1), 60)
            if page_error:
                countdown = random.randint(10, 20) * 2**self.request.retries
            logger.warning(
                "heatmap_screenshot.retrying",
                screenshot_id=screenshot.id,
                team_id=screenshot.team_id,
                url=screenshot.url,
                retries=self.request.retries,
                max_retries=max_retries,
                countdown=countdown,
                failure_type=_classify_failure(e),
                exception=str(e),
            )
            raise self.retry(exc=e, countdown=countdown)


def _build_browserless_screenshot_url() -> str | None:
    # Read settings at call time (not import) so override_settings works in tests.
    # Strip whitespace + any inline comment a bash-sourced .env left in the value.
    base_url = settings.HEATMAP_BROWSERLESS_ISOLATED_URL.split("#", 1)[0].strip()
    parsed = urlsplit(base_url) if base_url else None
    host = parsed.hostname if parsed else None
    if not parsed or not host:
        return None
    # Preserve a non-default port so self-hosted / local Browserless (e.g. wss://host:3000/chromium) works.
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    # Keep a plain-http scheme for in-network Browserless (e.g. hobby's http://browserless:3000);
    # anything else (https/wss/missing) goes over https.
    scheme = "http" if parsed.scheme in ("http", "ws") else "https"
    params = {
        "token": settings.HEATMAP_BROWSERLESS_ISOLATED_TOKEN,
        "timeout": str(settings.HEATMAP_BROWSERLESS_TIMEOUT_MS),
    }
    return f"{scheme}://{netloc}/screenshot?{urlencode(params)}"


def _redact_browserless_url(url: str) -> str:
    # Strip userinfo and the token value so the URL is safe to put in errors/logs.
    parts = urlsplit(url)
    safe_query = urlencode(
        [(k, "REDACTED" if k == "token" else v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
    )
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit(parts._replace(netloc=netloc, query=safe_query))


def _is_permanent_status(status: int) -> bool:
    # 4xx won't be fixed by retrying, except request-timeout / rate-limit which are worth a retry.
    return 400 <= status < 500 and status not in (408, 429)


def _validate_screenshot_response(response: requests.Response, endpoint_url: str) -> bytes:
    # A 200 from Browserless isn't necessarily a usable JPEG: bestAttempt can return a blank/partial
    # render, and errors can come back as a 200 with a JSON/text body. Reject anything that isn't a
    # sane image before it's stored and served as image/jpeg.
    content = response.content
    if len(content) > HEATMAP_SCREENSHOT_MAX_BYTES:
        raise BrowserlessPermanentError(
            f"Browserless screenshot too large ({len(content)} bytes) for {_redact_browserless_url(endpoint_url)}",
            cause="oversized",
        )
    if not content:
        raise BrowserlessTransientError(
            f"Browserless returned an empty body for {_redact_browserless_url(endpoint_url)}",
            cause="empty_body",
        )
    content_type = response.headers.get("content-type", "")
    if not content_type.startswith("image/"):
        raise BrowserlessTransientError(
            f"Browserless returned non-image content for {_redact_browserless_url(endpoint_url)}",
            cause="non_image",
        )
    if not content.startswith(b"\xff\xd8\xff"):  # JPEG start-of-image marker
        raise BrowserlessTransientError(
            f"Browserless returned a non-JPEG body for {_redact_browserless_url(endpoint_url)}",
            cause="non_jpeg",
        )
    return content


def _page_status_from(response: requests.Response) -> int | None:
    # Browserless answers 200 with a valid JPEG even when the page it rendered returned 429 or 403,
    # so this header is the only thing separating a heatmap from a picture of the customer's error
    # page. It is documented under Browserless' Request Configuration rather than on the Screenshot
    # API page. Absent or unparseable means we don't know, which must not fail an otherwise fine render.
    try:
        return int(response.headers["x-response-code"])
    except (KeyError, TypeError, ValueError):
        return None


def screenshot_credential_delivery_reason(secret: str | None, url: str, allowed_hostnames: list[str]) -> str:
    if not settings.HEATMAP_BROWSERLESS_SCREENSHOT_COOKIES_ENABLED:
        return "delivery_disabled"
    if not secret:
        return "no_secret"
    if not allowed_hostnames:
        return "no_approved_hostnames"
    if urlsplit(url).scheme != "https":
        return "https_required"
    try:
        hostname = normalize_screenshot_hostname(urlsplit(url).hostname or "")
    except ValueError:
        return "hostname_not_approved"
    if hostname not in allowed_hostnames:
        return "hostname_not_approved"
    return "sent"


def heatmap_screenshot_cookies(secret: str | None, url: str, allowed_hostnames: list[str]) -> list[dict[str, object]]:
    if screenshot_credential_delivery_reason(secret, url, allowed_hostnames) != "sent":
        return []
    return [
        {
            "name": HEATMAP_SCREENSHOT_COOKIE_NAME,
            "value": secret,
            "secure": True,
            "httpOnly": True,
            "sameSite": "Lax",
            # Omitting Domain prevents disclosure to child and sibling hosts, including shared hosting tenants.
            "url": f"https://{hostname}/",
            "path": "/",
        }
        for hostname in allowed_hostnames
    ]


def _browserless_screenshot(
    endpoint_url: str,
    page_url: str,
    width: int,
    block_consent_modals: bool,
    cookies: list[dict[str, object]] | None = None,
    *,
    priority: Priority = Priority.NORMAL,
    source: str = "heatmap_screenshot",
) -> tuple[bytes, int | None]:
    # Render one width via the Browserless /screenshot REST API. viewport.width sets the captured width;
    # HEATMAP_SCROLL_FN triggers lazy-loaded content and blockConsentModals dismisses cookie banners server-side.
    body: dict[str, object] = {
        "url": page_url,
        "options": {"fullPage": True, "type": "jpeg", "quality": 70},
        "viewport": {
            "width": int(width),
            "height": 800,
            "deviceScaleFactor": 1,
            "isMobile": width < 500,
            "hasTouch": width < 500,
        },
        "gotoOptions": {"waitUntil": "networkidle2", "timeout": 30_000},
        "scrollPage": False,
        "waitForFunction": {"fn": HEATMAP_SCROLL_FN, "timeout": HEATMAP_SCROLL_WAIT_TIMEOUT_MS},
        "bestAttempt": True,
    }
    if cookies and settings.HEATMAP_BROWSERLESS_SCREENSHOT_COOKIES_ENABLED:
        body["cookies"] = cookies
    # blockConsentModals / blockAds are browserless.io cloud API extensions; the self-hosted OSS
    # image rejects unknown body fields (400 "must NOT have additional properties"), so only send
    # them when enabled.
    if block_consent_modals:
        body["blockConsentModals"] = True
    if settings.HEATMAP_BROWSERLESS_BLOCK_ADS:
        body["blockAds"] = True

    timeout = (
        settings.HEATMAP_BROWSERLESS_CONNECT_TIMEOUT_MS / 1000,
        settings.HEATMAP_BROWSERLESS_TIMEOUT_MS / 1000 + 30,
    )
    width_bucket = _width_bucket(width)
    started = time.monotonic()
    try:
        # NORMAL by default: somebody is waiting on this render. Background callers such as the daily
        # history capture pass BATCH and are shed first, which is what leaves headroom for this call.
        response = browserless_request(
            "POST",
            endpoint_url,
            token=settings.HEATMAP_BROWSERLESS_ISOLATED_TOKEN,
            source=source,
            endpoint="screenshot",
            priority=priority,
            json=body,
            timeout=timeout,
            allow_redirects=False,
        )
    except BrowserlessEgressBudgetExhausted as e:
        # Transient by nature: the budget refills on its own, so the existing retry path is the
        # right answer. Given its own cause so a starved fleet is not read as a broken one.
        elapsed = time.monotonic() - started
        HEATMAP_BROWSERLESS_REQUEST_SECONDS.labels(outcome="error", width_bucket=width_bucket).observe(elapsed)
        logger.warning(
            "heatmap_screenshot.browserless_request",
            width=width,
            outcome="error",
            cause="egress_budget_exhausted",
            latency_ms=round(elapsed * 1000),
        )
        raise BrowserlessTransientError(str(e), cause="egress_budget_exhausted") from None
    except Exception:
        elapsed = time.monotonic() - started
        HEATMAP_BROWSERLESS_REQUEST_SECONDS.labels(outcome="error", width_bucket=width_bucket).observe(elapsed)
        err: BrowserlessError = BrowserlessTransientError(
            f"Browserless screenshot request failed for {_redact_browserless_url(endpoint_url)}",
            cause="request_exception",
        )
        logger.warning(
            "heatmap_screenshot.browserless_request",
            width=width,
            outcome="error",
            cause="request_exception",
            latency_ms=round(elapsed * 1000),
        )
        raise err from None

    elapsed = time.monotonic() - started
    status_code = response.status_code
    byte_size = len(response.content or b"")

    if status_code != 200:
        HEATMAP_BROWSERLESS_REQUEST_SECONDS.labels(outcome="error", width_bucket=width_bucket).observe(elapsed)
        message = f"Browserless screenshot failed ({status_code}) for {_redact_browserless_url(endpoint_url)}"
        error_cls = BrowserlessPermanentError if _is_permanent_status(status_code) else BrowserlessTransientError
        err = error_cls(message, status_code=status_code, cause="http_status")
        logger.warning(
            "heatmap_screenshot.browserless_request",
            width=width,
            browserless_status=status_code,
            latency_ms=round(elapsed * 1000),
            bytes=byte_size,
            outcome="error",
        )
        raise err

    try:
        content = _validate_screenshot_response(response, endpoint_url)
    except BrowserlessError as err:
        HEATMAP_BROWSERLESS_REQUEST_SECONDS.labels(outcome="error", width_bucket=width_bucket).observe(elapsed)
        logger.warning(
            "heatmap_screenshot.browserless_request",
            width=width,
            browserless_status=status_code,
            latency_ms=round(elapsed * 1000),
            bytes=byte_size,
            outcome="error",
            cause=err.cause,
        )
        raise

    page_status = _page_status_from(response)
    HEATMAP_BROWSERLESS_REQUEST_SECONDS.labels(outcome="ok", width_bucket=width_bucket).observe(elapsed)
    logger.info(
        "heatmap_screenshot.browserless_request",
        width=width,
        browserless_status=status_code,
        page_status=page_status,
        latency_ms=round(elapsed * 1000),
        bytes=len(content),
        outcome="ok",
    )
    return content, page_status


def _resolve_widths(screenshot: SavedHeatmap) -> list[int]:
    target_widths = screenshot.target_widths or DEFAULT_TARGET_WIDTHS
    seen: set[int] = set()
    widths: list[int] = []
    for w in target_widths:
        if isinstance(w, int) and 100 <= w <= 3000 and w not in seen:
            widths.append(w)
            seen.add(w)
    if not widths:
        logger.warning(
            "heatmap_screenshot.no_valid_widths",
            screenshot_id=screenshot.id,
            team_id=screenshot.team_id,
            target_widths=target_widths,
        )
        return [1024]
    if len(widths) > MAX_TARGET_WIDTHS:
        logger.warning(
            "heatmap_screenshot.widths_capped",
            screenshot_id=screenshot.id,
            team_id=screenshot.team_id,
            requested_count=len(widths),
            cap=MAX_TARGET_WIDTHS,
        )
    # Backstop the per-width render fan-out for heatmaps created before the serializer cap (or via the
    # regenerate path), so one heatmap can't spawn an unbounded number of Browserless sessions.
    return widths[:MAX_TARGET_WIDTHS]


def _persist_snapshot(screenshot: SavedHeatmap, width: int, image_data: bytes) -> None:
    snapshot, _ = HeatmapSnapshot.objects.get_or_create(heatmap=screenshot, width=width)
    snapshot.content = image_data
    snapshot.content_location = None
    snapshot.save()


def _rendered_widths(screenshot: SavedHeatmap, widths: list[int]) -> set[int]:
    return set(
        HeatmapSnapshot.objects.filter(heatmap=screenshot, width__in=widths, content__isnull=False).values_list(
            "width", flat=True
        )
    )


def _unrendered_widths(screenshot: SavedHeatmap) -> list[int]:
    widths = _resolve_widths(screenshot)
    rendered = _rendered_widths(screenshot, widths)
    return [w for w in widths if w not in rendered]


def _generate_screenshots(screenshot: SavedHeatmap) -> int:
    widths = _resolve_widths(screenshot)
    return _generate_browserless_screenshots(screenshot, widths)


def _generate_browserless_screenshots(screenshot: SavedHeatmap, widths: list[int]) -> int:
    # REST /screenshot: one request per width (viewport.width sets the captured width). Persist and
    # release each image as it arrives so worker memory holds one full-page JPEG at a time.
    # Skip widths already rendered, so promoting a prewarm only renders the still-missing widths.
    already_rendered = _rendered_widths(screenshot, widths)
    pending = [w for w in widths if w not in already_rendered]
    logger.info(
        "heatmap_screenshot.rendering_widths",
        screenshot_id=screenshot.id,
        team_id=screenshot.team_id,
        width_count=len(pending),
        widths=pending,
        reused_widths=sorted(already_rendered),
    )
    count = 0
    for w in pending:
        image_data = render_page(screenshot.team_id, screenshot.url, w, screenshot.block_consent_modals)
        _persist_snapshot(screenshot, w, image_data)
        count += 1
    return count


def render_page(
    team_id: int,
    page_url: str,
    width: int,
    block_consent_modals: bool,
    *,
    priority: Priority = Priority.NORMAL,
    source: str = "heatmap_screenshot",
) -> bytes:
    endpoint_url = _build_browserless_screenshot_url()
    if not endpoint_url:
        raise BrowserlessPermanentError(
            "Heatmap screenshot rendering is not configured. Contact your PostHog administrator.",
            cause="not_configured",
        )
    config = TeamHeatmapConfig.objects.filter(team_id=team_id).first()
    secret = config.screenshot_secret if config else None
    allowed_hostnames = config.allowed_hostnames if config else []
    reason = screenshot_credential_delivery_reason(secret, page_url, allowed_hostnames)
    HEATMAP_SCREENSHOT_CREDENTIAL_DELIVERY.labels(reason=reason).inc()
    cookies = heatmap_screenshot_cookies(secret, page_url, allowed_hostnames)
    image_data, page_status = _browserless_screenshot(
        endpoint_url, page_url, width, block_consent_modals, cookies, priority=priority, source=source
    )
    if page_status is not None and not 200 <= page_status < 300:
        guidance = (
            "Screenshot cookie delivery is disabled on this installation. Contact your PostHog administrator."
            if reason == "delivery_disabled"
            else "The screenshot cookie was configured. Check the page and your bot protection rule before retrying."
            if cookies
            else "No screenshot cookie was sent. If bot protection blocks this page, ask a project admin to "
            "approve its HTTPS hostname and configure a screenshot cookie in project settings under Heatmaps."
        )
        raise PageHttpStatusError(
            f"{_host_of(page_url)} returned {page_status} when we loaded the page, so the capture "
            f"is a picture of that response. {guidance}",
            status_code=page_status,
            cause="page_http_status",
        )
    return image_data


def _host_of(url: str) -> str:
    return urlsplit(url).hostname or "The page"


@shared_task(ignore_result=True, queue=CeleryQueue.EXPORTS.value)
@skip_team_scope_audit
def report_stuck_heatmap_screenshots() -> int:
    now = timezone.now()
    cutoff = now - timedelta(seconds=HEATMAP_SCREENSHOT_STUCK_THRESHOLD_SECONDS)
    stuck = SavedHeatmap.objects.filter(
        type=SavedHeatmap.Type.SCREENSHOT,
        status=SavedHeatmap.Status.PROCESSING,
        updated_at__lt=cutoff,
    )
    count = stuck.count()
    HEATMAP_SCREENSHOT_STUCK_PROCESSING.set(count)
    if count:
        sample = stuck.order_by("updated_at").only("id", "team_id", "updated_at")[:HEATMAP_SCREENSHOT_STUCK_SAMPLE_SIZE]
        logger.warning(
            "heatmap_screenshot.stuck_processing",
            stuck_count=count,
            threshold_seconds=HEATMAP_SCREENSHOT_STUCK_THRESHOLD_SECONDS,
            sample=[
                {
                    "screenshot_id": str(s.id),
                    "team_id": s.team_id,
                    "age_seconds": round((now - s.updated_at).total_seconds()),
                }
                for s in sample
            ],
        )
    return count


def _capture_prewarm_wasted(rows: list[SavedHeatmap]) -> None:
    # A prewarm reaped without being promoted is a cache miss — a speculative render the user never
    # turned into a heatmap. `rendered` marks the ones that actually paid the Browserless cost.
    rendered_ids = set(
        HeatmapSnapshot.objects.filter(heatmap__in=rows, content__isnull=False).values_list("heatmap_id", flat=True)
    )
    now = timezone.now()
    try:
        with ph_scoped_capture() as capture:
            for row in rows:
                team = row.team
                capture(
                    distinct_id=str(team.uuid),
                    event="heatmap prewarm wasted",
                    properties={
                        "team_id": team.id,
                        "url": row.url,
                        "rendered": row.id in rendered_ids,
                        "status": row.status,
                        "age_seconds": round((now - row.created_at).total_seconds()),
                        "screenshot_id": str(row.id),
                    },
                    groups={"organization": str(team.organization_id), "project": str(team.id)},
                )
    except Exception:
        logger.warning("heatmap_screenshot.prewarm_wasted_capture_failed", exc_info=True)


@shared_task(ignore_result=True, queue=CeleryQueue.EXPORTS.value)
@skip_team_scope_audit
def reap_stale_prewarm_heatmaps() -> int:
    cutoff = timezone.now() - PREWARM_TTL
    stale = list(SavedHeatmap.objects.filter(is_prewarm=True, created_at__lt=cutoff).select_related("team"))
    if not stale:
        return 0
    _capture_prewarm_wasted(stale)
    SavedHeatmap.objects.filter(id__in=[row.id for row in stale], is_prewarm=True, created_at__lt=cutoff).delete()
    logger.info("heatmap_screenshot.reaped_prewarm", reaped_count=len(stale))
    return len(stale)
