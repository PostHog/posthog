"""Metrics recorded outside `temporal/`, emitted like `temporal/metrics.py` as a Prometheus instrument plus an OTLP twin."""

from prometheus_client import Counter, Histogram

from posthog.otel_metrics import OtelInstrumentFactory

_otel = OtelInstrumentFactory("replay-vision")

REPLAY_VISION_SCANNER_LIMIT_REACHED = Counter(
    "replay_vision_scanner_limit_reached_total",
    "Requests refused because a per-scanner credit limit left no room, by the API surface that refused",
    ["surface"],
)

REPLAY_VISION_ENQUEUE_CLAIM_FAILURES = Counter(
    "replay_vision_enqueue_claim_failures_total",
    "Redis enqueue-claim operations that failed (claims fail open, so failures over-admit)",
    ["operation"],
)

REPLAY_VISION_ESTIMATE_OUTCOMES = Counter(
    "replay_vision_estimate_outcomes_total",
    "Estimate outcomes, recorded by scanner saves and the hourly refresher: refreshed, or skipped "
    "because the scanner's experiment targeting can't resolve an exposed population. Most skips "
    "are drafts that heal at launch; a rising unresolved count means scanners are stuck with no "
    "estimate. Failures of the scanner's own query stay on the error path and are not counted",
    ["outcome"],
)

REPLAY_VISION_SEARCH_RERANK = Counter(
    "replay_vision_search_rerank_total",
    "Observation searches by rerank outcome",
    ["outcome"],
)

REPLAY_VISION_SEARCH_RERANK_LATENCY = Histogram(
    "replay_vision_search_rerank_latency_seconds",
    "Wall-clock time a search waited on the rerank model",
    buckets=(0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 2.5),
)


def record_scanner_limit_reached(surface: str) -> None:
    """`surface` is "on_demand", "bulk", "evaluation", "max_tool", or "admission": the path that refused the work."""
    REPLAY_VISION_SCANNER_LIMIT_REACHED.labels(surface=surface).inc()
    _otel.record_counter_twin(REPLAY_VISION_SCANNER_LIMIT_REACHED, 1, {"surface": surface})


def record_estimate_outcome(outcome: str) -> None:
    REPLAY_VISION_ESTIMATE_OUTCOMES.labels(outcome=outcome).inc()
    _otel.record_counter_twin(REPLAY_VISION_ESTIMATE_OUTCOMES, 1, {"outcome": outcome})


def record_enqueue_claim_failure(operation: str) -> None:
    REPLAY_VISION_ENQUEUE_CLAIM_FAILURES.labels(operation=operation).inc()
    _otel.record_counter_twin(REPLAY_VISION_ENQUEUE_CLAIM_FAILURES, 1, {"operation": operation})


def record_search_rerank(outcome: str, seconds: float) -> None:
    REPLAY_VISION_SEARCH_RERANK.labels(outcome=outcome).inc()
    _otel.record_counter_twin(REPLAY_VISION_SEARCH_RERANK, 1, {"outcome": outcome})
    REPLAY_VISION_SEARCH_RERANK_LATENCY.observe(seconds)
    _otel.record_histogram_twin(REPLAY_VISION_SEARCH_RERANK_LATENCY, seconds, {})
