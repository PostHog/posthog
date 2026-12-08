"""Prometheus metrics of the integrations shadow reads.

The metrics are process metrics on the default registry. Prometheus scrapes them from each process
(web, Celery, Temporal). Shadow code never pushes metrics to the Pushgateway, because a push from
many short-lived processes makes series that never go away.

The labels are `kind` and `outcome` only. A label never holds a team id, an integration id or a
deployment name. The code creates a label combination at its first use only.
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager

from django.conf import settings

import structlog
from prometheus_client import Counter, Histogram

from posthog.integrations.shadow.outcomes import ShadowOutcome

logger = structlog.get_logger(__name__)

_READS = Counter(
    "integrations_shadow_read_total",
    "Number of integrations shadow reads, by integration kind and outcome.",
    labelnames=["kind", "outcome"],
)
_DURATION = Histogram(
    "integrations_shadow_read_duration_seconds",
    "Time of one integrations shadow read against the credentials service.",
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5),
)


def count(kind: str, outcome: ShadowOutcome | str) -> None:
    """Count one shadow read outcome. An unknown outcome raises in tests and counts as `error` otherwise."""
    try:
        checked = ShadowOutcome(outcome)
    except ValueError:
        if settings.TEST:
            raise
        logger.warning("integrations_shadow_unknown_outcome", kind=kind, outcome=str(outcome))
        checked = ShadowOutcome.ERROR
    try:
        _READS.labels(kind=kind, outcome=checked.value).inc()
    except Exception:
        logger.exception("integrations_shadow_count_failed", kind=kind, outcome=checked.value)


@contextmanager
def measure_duration() -> Iterator[None]:
    """Record the time of the enclosed shadow read, also when it raises."""
    start = time.perf_counter()
    try:
        yield
    finally:
        try:
            _DURATION.observe(time.perf_counter() - start)
        except Exception:
            logger.exception("integrations_shadow_duration_failed")
