"""Generic outbound API egress observability — the metrics analog of the egress limiter.

A domain-agnostic mechanism: each third-party API constructs one :class:`EgressObservability` with
its own metric set and, when the API reports its budget, a parser for its rate-limit response headers.
The domain's transport records every request through that instance.

A new domain records on the one shared family below (``egress_api_*``) through
:func:`shared_egress_metrics`, labeled by ``domain``, so it declares no counter or gauge of its own.
The domains that shipped before the shared family keep their own metric names so existing dashboards
stay valid.
"""

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

import requests
from prometheus_client import Counter, Gauge


@dataclass(frozen=True)
class RateLimitSnapshot:
    """What a domain's parser extracts from one response. Any field may be ``None`` if the API
    didn't report it on this response (e.g. an error before headers were attached)."""

    resource: str = "unknown"
    remaining: float | None = None
    limit: float | None = None
    reset_at: float | None = None


# Parses a response into a RateLimitSnapshot from its headers and, for a domain that keys its
# gauge resource by endpoint (e.g. Firecrawl), the request url. Per-domain because each API exposes
# its budget differently (GitHub: X-RateLimit-* headers; others may use different headers or a body
# field), and transport-agnostic — headers and a url exist whether the request was requests- or
# aiohttp-based.
ResponseParser = Callable[[Mapping[str, str] | None, str | None], RateLimitSnapshot]


def float_header(headers: Mapping[str, str] | None, name: str) -> float | None:
    """A numeric header, or ``None`` when it is absent or unparseable. Telemetry must never break the
    request it records, so a malformed value is dropped rather than raised."""
    if headers is None:
        return None
    value = headers.get(name)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def scope_fingerprint(*parts: str) -> str:
    """A metric scope built from values that must not reach a label in plain form, such as a token.
    The scope reaches Prometheus, and from there dashboards and alerts."""
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class EgressMetrics:
    """The Prometheus instruments one domain records on. The recorder fills labels positionally,
    so a domain's metrics must declare them in this order: the counter as
    ``(<scope>, method, endpoint, status_code, source)`` and each gauge as ``(<scope>, resource)``,
    with the same ``<scope>`` name. Construction raises ``ValueError`` on any other order. The shared
    family sets ``domain`` and puts a ``domain`` label first on every instrument.

    The gauges are optional. A domain whose API reports no rate-limit headers declares none, because
    a gauge that nothing can set only adds an empty series to every dashboard query.

    ``<scope>`` is the rate-limit budget owner in the *domain's own* id space — for GitHub the App
    ``installation_id`` (what GitHub actually meters), never a PostHog DB row id. Keeping the identity in
    the external API's namespace is what lets one shared budget map to one series: several PostHog
    integration rows can share a GitHub installation, and they must all land on the same gauge, otherwise
    one real budget splits into N flip-flopping per-row series. The recorder fills ``<scope>`` from the
    ``scope`` argument; per-caller attribution is the ``source`` label's job, not the identity's.

    The gauges deliberately carry no ``source``: the budget is shared across sources, so all sources must
    update one series per (scope, resource). Labeling gauges by source would strand a stale last-observed
    value per source after that source goes quiet, misreporting remaining budget."""

    request_counter: Counter
    remaining_gauge: Gauge | None = None
    limit_gauge: Gauge | None = None
    reset_gauge: Gauge | None = None
    domain: str | None = None

    def __post_init__(self) -> None:
        # A wrong order mislabels every series without an error, so it is refused at import.
        leading_names = ("domain",) if self.domain is not None else ()
        counter_labels = tuple(self.request_counter._labelnames)
        own_labels = counter_labels[len(leading_names) :]
        if (
            counter_labels[: len(leading_names)] != leading_names
            or len(own_labels) != 5
            or own_labels[1:] != ("method", "endpoint", "status_code", "source")
        ):
            raise ValueError(
                f"request_counter labels must be {leading_names} + (<scope>, method, endpoint, status_code, source), got {counter_labels}"
            )
        gauge_labels = (*leading_names, own_labels[0], "resource")
        for gauge in (self.remaining_gauge, self.limit_gauge, self.reset_gauge):
            if gauge is not None and tuple(gauge._labelnames) != gauge_labels:
                raise ValueError(
                    f"gauge labels must be {gauge_labels} to match the counter, got {tuple(gauge._labelnames)}"
                )

    def leading_labels(self) -> tuple[str, ...]:
        """The label values the recorder puts before ``<scope>``: the domain name on the shared family."""
        return (self.domain,) if self.domain is not None else ()


# The gauges keep the most recent value across worker processes, because the last response any worker
# saw is the freshest view of a budget that all workers share.
egress_api_requests = Counter(
    "egress_api_requests",
    "Outbound third-party API requests made through an egress domain.",
    labelnames=["domain", "scope", "method", "endpoint", "status_code", "source"],
)
egress_api_rate_limit_remaining = Gauge(
    "egress_api_rate_limit_remaining",
    "Most recently observed remaining count of a third-party API rate limit, from its response headers.",
    labelnames=["domain", "scope", "resource"],
    multiprocess_mode="mostrecent",
)
egress_api_rate_limit_limit = Gauge(
    "egress_api_rate_limit_limit",
    "Most recently observed size of a third-party API rate limit, from its response headers.",
    labelnames=["domain", "scope", "resource"],
    multiprocess_mode="mostrecent",
)
egress_api_rate_limit_reset_timestamp_seconds = Gauge(
    "egress_api_rate_limit_reset_timestamp_seconds",
    "Most recently observed reset time of a third-party API rate limit as a Unix timestamp, from its response headers.",
    labelnames=["domain", "scope", "resource"],
    multiprocess_mode="mostrecent",
)


def shared_egress_metrics(domain: str) -> EgressMetrics:
    """The shared metric family, bound to one declared domain's name."""
    return EgressMetrics(
        request_counter=egress_api_requests,
        remaining_gauge=egress_api_rate_limit_remaining,
        limit_gauge=egress_api_rate_limit_limit,
        reset_gauge=egress_api_rate_limit_reset_timestamp_seconds,
        domain=domain,
    )


def default_normalize_endpoint(url: str | None) -> str:
    """Collapse a URL path to a low-cardinality endpoint label by templating out numeric ids.
    Domains with structured paths (e.g. GitHub's owner/repo) can pass their own normaliser."""
    if not url:
        return "unknown"
    path = urlparse(url).path.strip("/")
    if not path:
        return "/"
    return "/" + "/".join("{id}" if seg.isdigit() else seg for seg in path.split("/"))


class EgressObservability:
    """One third-party API's egress telemetry: a metric set, an optional response parser, and an
    endpoint normaliser. Construct one per domain; the domain's transport records through it.

    ``scope`` is the rate-limit budget owner in the domain's own id space (e.g. a GitHub App installation
    id, which several PostHog integrations can share) — not a PostHog DB row id. The counter is always
    incremented; the gauges are only set when a ``scope`` is given, since a last-observed gauge is
    meaningless when many owners alias onto one empty label.
    """

    def __init__(
        self,
        metrics: EgressMetrics,
        parser: ResponseParser | None = None,
        endpoint_normalizer: Callable[[str | None], str] = default_normalize_endpoint,
    ) -> None:
        self._metrics = metrics
        self._parser = parser
        self._normalize_endpoint = endpoint_normalizer

    def record_response(
        self,
        status_code: int,
        headers: Mapping[str, str] | None,
        *,
        source: str,
        scope: str | None = None,
        method: str | None = None,
        endpoint: str | None = None,
        request_method: str | None = None,
        request_url: str | None = None,
    ) -> None:
        """``status_code``/``headers`` are the response's own; ``request_method``/``request_url`` are
        the request's, used only as a fallback when the caller doesn't pass a curated ``method``/
        ``endpoint``. Callers unpack their transport's response type into these primitives (see
        :meth:`record_requests_response` for the ``requests`` case) so this method stays
        transport-agnostic — sync (``requests``) and async (``aiohttp``) domains share it alike."""
        method_label = (method or request_method or "GET").upper()
        endpoint_label = endpoint if endpoint is not None else self._normalize_endpoint(request_url)
        self._metrics.request_counter.labels(
            *self._metrics.leading_labels(), scope or "", method_label, endpoint_label, str(status_code), source
        ).inc()

        if not scope or self._parser is None:
            return

        # Gauges are keyed by (scope, resource) only — the shared budget owner, no source. Every
        # source sharing one budget updates one series; a per-source gauge would strand stale values.
        snapshot = self._parser(headers, request_url)
        for gauge, value in (
            (self._metrics.remaining_gauge, snapshot.remaining),
            (self._metrics.limit_gauge, snapshot.limit),
            (self._metrics.reset_gauge, snapshot.reset_at),
        ):
            if gauge is not None and value is not None:
                gauge.labels(*self._metrics.leading_labels(), scope, snapshot.resource).set(value)

    def normalize_endpoint(self, url: str | None) -> str:
        return self._normalize_endpoint(url)

    def record_requests_response(
        self,
        response: requests.Response,
        *,
        source: str,
        scope: str | None = None,
        method: str | None = None,
        endpoint: str | None = None,
    ) -> None:
        """:meth:`record_response` for a ``requests.Response``, the shape every sync domain holds.

        A response's ``.request`` (and its method/url) may be absent or non-string — a response built
        without a prepared request, or a test mock whose attributes are themselves Mocks — so this
        coerces them to str-or-None rather than raising: telemetry is best-effort, and a
        urlparse(Mock) blowing up here must not fail the actual outbound call."""
        request = getattr(response, "request", None)
        request_method = getattr(request, "method", None)
        request_url = getattr(request, "url", None)
        self.record_response(
            response.status_code,
            response.headers if isinstance(response.headers, Mapping) else None,
            source=source,
            scope=scope,
            method=method,
            endpoint=endpoint,
            request_method=request_method if isinstance(request_method, str) else None,
            request_url=request_url if isinstance(request_url, str) else None,
        )

    def record_exception(
        self,
        *,
        source: str,
        method: str,
        endpoint: str | None = None,
        url: str | None = None,
        scope: str | None = None,
        outcome: Literal["exception", "cancelled"] = "exception",
    ) -> None:
        """Record a request that raised before a response (timeout, connection error). Pass a pre-normalised
        ``endpoint`` or a raw ``url`` (normalised here via the domain's normaliser) — mirrors record_response,
        so a caller that only holds a URL doesn't need the domain's normaliser."""
        endpoint_label = endpoint if endpoint is not None else self._normalize_endpoint(url)
        # Uppercase to match record_response, so a method never splits into two series by case.
        self._metrics.request_counter.labels(
            *self._metrics.leading_labels(), scope or "", method.upper(), endpoint_label, outcome, source
        ).inc()


# Limiter admission decisions, domain-labeled like everything else here. Counter (not gauge) so the
# grant/deny rate per domain+source+priority is visible — that's how you see deferrable BATCH traffic
# being shed before CRITICAL as a shared budget fills. ``granted`` is "true"/"false"; prometheus_client
# appends ``_total`` to the exposed series name.
outbound_rate_limit_decisions = Counter(
    "outbound_rate_limit_decisions",
    "Outbound egress rate limiter admission decisions. Recorded per attempt, so a shed call that retries "
    "(e.g. warehouse _fetch_page under tenacity) inflates granted=false by the retry count — alert on the "
    "grant/deny ratio or rate, not raw denied totals.",
    labelnames=["domain", "scope", "source", "priority", "granted"],
)


def record_outbound_decision(*, domain: str, scope: str, source: str, priority: str, granted: bool) -> None:
    """Record one limiter decision. ``priority`` is the lane string (e.g. ``"batch"``); the caller
    derives ``domain`` from the limiter key's first segment so this stays limiter-library-agnostic."""
    outbound_rate_limit_decisions.labels(domain, scope, source, priority, "true" if granted else "false").inc()
