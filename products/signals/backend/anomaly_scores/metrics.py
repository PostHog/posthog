"""SDK metrics of anomaly scoring. Attributes stay low cardinality, so ids go to the logs only."""

import posthoganalytics
from posthoganalytics.metrics_capture import PostHogMetrics
from temporalio import workflow


def _metrics() -> PostHogMetrics | None:
    # A replayed workflow runs its code again, and the values were already recorded the first time.
    if workflow.in_workflow() and workflow.unsafe.is_replaying():
        return None
    client = posthoganalytics.default_client
    return client.metrics if client is not None else None


def record_pick(*, status: str, interval: str, duration_ms: float, events: int, run: str | None = None) -> None:
    metrics = _metrics()
    if metrics is None:
        return
    attributes = {"status": status, "interval": interval, **({"run": run} if run else {})}
    metrics.count("anomaly_scoring.picks", 1, attributes=attributes)
    metrics.histogram("anomaly_scoring.query.duration", duration_ms, unit="ms", attributes=attributes)
    if events:
        metrics.count("anomaly_scoring.events", events, attributes={"interval": interval})


def record_candidates(candidates: int) -> None:
    metrics = _metrics()
    if metrics is not None:
        metrics.gauge("anomaly_scoring.candidates", candidates, attributes={})


def record_watched_set_read(*, hit: bool) -> None:
    """One search read of the stored watched set. A miss computes the set in the request."""
    metrics = _metrics()
    if metrics is not None:
        metrics.count("anomaly_scoring.watched_set.reads", 1, attributes={"outcome": "hit" if hit else "miss"})
