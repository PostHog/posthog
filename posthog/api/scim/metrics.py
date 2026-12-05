import time
from collections.abc import Iterator
from contextlib import contextmanager

from prometheus_client import Histogram

SCIM_REQUEST_DURATION_SECONDS = Histogram(
    "posthog_scim_request_duration_seconds",
    "Time from SCIM view dispatch until the response is rendered.",
    ["endpoint", "method", "status"],
)
SCIM_AUTHENTICATION_DURATION_SECONDS = Histogram(
    "posthog_scim_authentication_duration_seconds",
    "Time spent authenticating a SCIM request, including rejected requests.",
)
SCIM_TOKEN_HASH_DURATION_SECONDS = Histogram(
    "posthog_scim_token_hash_duration_seconds",
    "Time spent checking a SCIM token against its stored password hash when the lookup digest is missing or mismatched.",
)
SCIM_REQUEST_LOG_DURATION_SECONDS = Histogram(
    "posthog_scim_request_log_duration_seconds",
    "Time spent writing the synchronous SCIM request log.",
)


def observe_scim_timing(metric: Histogram, start: float, **labels: str | int) -> None:
    try:
        histogram = metric.labels(**labels) if labels else metric
        histogram.observe(time.monotonic() - start)
    except (OSError, ValueError):
        # Multiprocess metrics can run out of disk space after a provisioning write has committed.
        pass


@contextmanager
def time_scim_phase(metric: Histogram) -> Iterator[None]:
    start = time.monotonic()
    try:
        yield
    finally:
        observe_scim_timing(metric, start)
