"""The wait a rate-limited or failing response asks for, read from its headers.

``Retry-After`` comes first, as delta-seconds or an HTTP-date. Without it, the vendor reset headers
in ``_RESET_HEADERS`` are read. The value is not capped here, except for the Anthropic replenish
instant (see ``_seconds_until_anthropic_replenish``): the caller decides what to do with a wait
longer than it will honor.

``warehouse_sources`` keeps its own copy of these rules in its retry policy. Egress must not import
from ``products/``, so a fix to one copy probably belongs in the other.
"""

import math
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import requests

# Dub puts the UNIX epoch at which its window resets in ``Retry-After``, in milliseconds, not a
# delay. Read as seconds, that is a wait of decades. A value that lands this close to now, read as
# epoch seconds or milliseconds, is taken as that instant.
_RETRY_AFTER_EPOCH_WINDOW_SECONDS = 24 * 60 * 60


def _seconds_until_epoch_in_retry_after(value: float, *, now: float) -> float | None:
    for reset_epoch in (value, value / 1000):
        if abs(reset_epoch - now) <= _RETRY_AFTER_EPOCH_WINDOW_SECONDS:
            return reset_epoch - now
    return None


def _seconds_from_http_date(value: str, *, now: float) -> float | None:
    try:
        reset_at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if reset_at.tzinfo is None:
        reset_at = reset_at.replace(tzinfo=UTC)
    return max(0.0, reset_at.timestamp() - now)


def _seconds_from_retry_after(value: str, *, now: float) -> float | None:
    try:
        delay = float(value)
    except ValueError:
        return _seconds_from_http_date(value, now=now)
    if not math.isfinite(delay):
        return None
    epoch_wait = _seconds_until_epoch_in_retry_after(delay, now=now)
    if epoch_wait is None:
        return max(0.0, delay)
    # A reset instant in the past says the window has cleared, so the caller backs off instead.
    return epoch_wait if epoch_wait > 0 else None


def _seconds_from_epoch_reset(value: str, now: float) -> float | None:
    try:
        reset_epoch = int(value)
    except ValueError:
        return None
    return reset_epoch - now


def _seconds_from_rfc3339_reset(value: str, now: float) -> float | None:
    try:
        reset_at = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if reset_at.tzinfo is None:
        reset_at = reset_at.replace(tzinfo=UTC)
    return reset_at.timestamp() - now


# Each reset header, paired with the parser that turns its value into seconds from now.
_RESET_HEADERS: tuple[tuple[str, Callable[[str, float], float | None]], ...] = (
    # Sentry signals its rate-limit window with a UNIX epoch instead of ``Retry-After``.
    ("X-Sentry-Rate-Limit-Reset", _seconds_from_epoch_reset),
    # X (Twitter) answers a 429 with this UNIX epoch and no ``Retry-After``. Its windows are 15
    # minutes wide, so an exponential backoff spends every retry inside one window.
    ("x-rate-limit-reset", _seconds_from_epoch_reset),
    # The common ``X-RateLimit-*`` convention with a UNIX epoch, which SendGrid and GitHub send. An
    # API that puts delta-seconds here parses to an instant in the past, and the caller backs off.
    ("X-RateLimit-Reset", _seconds_from_epoch_reset),
)


def _seconds_until_anthropic_replenish(value: str, *, now: float, replenish_cap_seconds: float) -> float | None:
    # Anthropic documents this instant as the time when the request budget is full again, not the
    # time when the next request is allowed. The bucket refills all the time, so a request usually
    # succeeds long before the instant. The instant can be an hour away, which would fail every 429
    # at once, so the wait is capped and the caller sends again after the cap.
    seconds = _seconds_from_rfc3339_reset(value, now)
    if seconds is None:
        return None
    return min(seconds, replenish_cap_seconds)


def read_retry_after(response: requests.Response, *, now: float, replenish_cap_seconds: float) -> float | None:
    """The wait in seconds that ``response`` asks for, or None when it asks for none we can read.

    ``now`` is the current UNIX time. ``replenish_cap_seconds`` caps only a header that names when
    the vendor's budget is full again rather than when the next request is allowed. Pass the
    longest wait the caller honors, so that header never makes the caller give up.
    """
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        return _seconds_from_retry_after(retry_after.strip(), now=now)

    anthropic_reset = response.headers.get("anthropic-ratelimit-requests-reset")
    if anthropic_reset:
        seconds = _seconds_until_anthropic_replenish(
            anthropic_reset, now=now, replenish_cap_seconds=replenish_cap_seconds
        )
        return seconds if seconds is not None and seconds > 0 else None

    for header, parse in _RESET_HEADERS:
        value = response.headers.get(header)
        if not value:
            continue
        seconds = parse(value, now)
        # A reset in the past says the window has cleared, so the caller backs off instead of
        # sending again with no wait at all.
        return seconds if seconds is not None and seconds > 0 else None

    return None
