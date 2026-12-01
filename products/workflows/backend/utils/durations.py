import re
from typing import Literal, Optional, cast

from posthog.dataclasses import frozen

_DURATION_BODY = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)[dhms]"

DURATION_PATTERN = rf"^{_DURATION_BODY}$"
SIGNED_DURATION_PATTERN = rf"^-?{_DURATION_BODY}$"

_SIGNED_DURATION_REGEX = re.compile(SIGNED_DURATION_PATTERN)

DurationUnit = Literal["d", "h", "m", "s"]

SECONDS_PER_DURATION_UNIT: dict[str, float] = {"d": 86400, "h": 3600, "m": 60, "s": 1}
MINUTES_PER_DURATION_UNIT: dict[str, float] = {"d": 1440, "h": 60, "m": 1, "s": 1 / 60}

MAX_DELAY_VALUE_FOR_DURATION_UNIT: dict[str, float] = {"d": 365, "h": 24, "m": 60, "s": 60}
MAX_WAIT_VALUE_FOR_DURATION_UNIT: dict[str, float] = {"d": 30, "h": 24, "m": 60, "s": 60}

DURATION_EXAMPLES = "'30s', '30m', '2h', '1.5d'"


@frozen
class ParsedDuration:
    amount: float
    unit: DurationUnit
    negative: bool


def parse_duration(value: object) -> Optional[ParsedDuration]:
    """The parts of a duration string, or None when it is not one.

    Returns the parts rather than a total because each caller bounds them differently: a fixed delay
    clamps the amount per unit, an offset keeps its sign, and a conversion window takes the value whole.
    """
    if not isinstance(value, str) or not _SIGNED_DURATION_REGEX.fullmatch(value):
        return None
    negative = value.startswith("-")
    body = value[1:] if negative else value
    return ParsedDuration(amount=float(body[:-1]), unit=cast(DurationUnit, body[-1]), negative=negative)


def is_duration(value: object) -> bool:
    """True for an unsigned duration string."""
    parsed = parse_duration(value)
    return parsed is not None and not parsed.negative


def is_signed_duration(value: object) -> bool:
    """True for a duration string that may point backwards, as a delay_until offset may."""
    return parse_duration(value) is not None


def duration_minutes(value: str) -> Optional[float]:
    """Minutes for an unsigned duration string, or None when it is not one."""
    parsed = parse_duration(value)
    if parsed is None or parsed.negative:
        return None
    return parsed.amount * MINUTES_PER_DURATION_UNIT[parsed.unit]


def ceilings_for_field(field: str) -> dict[str, float]:
    return MAX_WAIT_VALUE_FOR_DURATION_UNIT if field == "max_wait_duration" else MAX_DELAY_VALUE_FOR_DURATION_UNIT


def exceeds_unit_cap(field: str, value: object) -> bool:
    """True for a duration whose amount is above what the executor waits for in that unit."""
    parsed = parse_duration(value)
    return parsed is not None and parsed.amount > ceilings_for_field(field)[parsed.unit]


def duration_cap_error(field: str) -> str:
    max_days = int(ceilings_for_field(field)["d"])
    return (
        f"{field} can be at most {max_days}d, 24h, 60m or 60s, and a longer value only waits that long. "
        "Use a larger unit, for example '1.5d' instead of '36h'."
    )


def duration_error(field: str) -> str:
    return f"{field} must be a duration string such as {DURATION_EXAMPLES}. ISO-8601 formats are not supported."
