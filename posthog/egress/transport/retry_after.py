"""The wait that a response asks for in the standard ``Retry-After`` header.

The header holds delta-seconds or an HTTP-date. A vendor that sends its own reset header, such as
an epoch or an instant in another format, differs from vendor to vendor, so the domain that knows
the vendor reads it and passes that reader as ``RateLimitWaits.read_wait_seconds``.

The value is not capped here. The caller decides what to do with a wait longer than it will honor.

``warehouse_sources`` keeps its own parser, which also reads vendor headers. Egress must not import
from ``products/``, so a fix to the standard forms probably belongs in both.
"""

import math
from email.utils import parsedate_to_datetime

import requests


def _seconds_until_http_date(value: str, *, now: float) -> float | None:
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, retry_at.timestamp() - now)


def read_retry_after(response: requests.Response, now: float) -> float | None:
    """The wait in seconds that ``Retry-After`` asks for, or None when it is absent or unreadable.

    ``now`` is the current UNIX time, which an HTTP-date is measured against. A date in the past
    reads as 0.
    """
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return None
    try:
        delay = float(value)
    except ValueError:
        return _seconds_until_http_date(value, now=now)
    if not math.isfinite(delay):
        return None
    return max(0.0, delay)
