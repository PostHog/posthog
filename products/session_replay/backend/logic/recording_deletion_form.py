"""Parsing and describing what staff type into the recording deletion form; no Temporal or database access."""

import io
import re
import csv
import json
from datetime import datetime
from urllib import parse

from dateutil import parser as isoparser

RECENT_RUNS = 20
_QUERY_OPERATOR_LABELS = {"lt": "<", "gt": ">", "lte": "<=", "gte": ">=", "exact": "=", "is_not": "!="}
_QUERY_UNIT_SUFFIXES = {"duration": "s"}


def normalize_date_filter(value: str) -> str:
    """A date filter in a form the recordings query parses, or ValueError.

    The query falls back to its default date window for a value it cannot parse, such as "null", so a
    deletion with such a value would cover other recordings than staff asked for.
    """
    value = value.strip()
    # A bare integer is ambiguous: "-30" reads as days, but "2024" or "202401" is meant as a date and as
    # days would reach back thousands of days. The query also parses it as an int and fails validation.
    if re.fullmatch(r"-?[0-9]+", value):
        raise ValueError(f"{value!r} has no unit")
    # Only the units posthog.utils.get_delta_mapping_for handles; it is case-sensitive ("m" is months, "M" minutes)
    # and returns no delta for any other unit, or for a unit without a number, which would move the cutoff to now.
    # Without a number only a Start or End of h, d, w, m, q or y moves the date, such as "mStart" for this month.
    # [0-9], not \d: the query reads only ASCII digits, so a number in other digits would move the cutoff to now.
    if re.fullmatch(r"-?[0-9]+[hdwmMsqy](Start|End)?|[hdwmqy](Start|End)", value):
        return value
    try:
        isoparser.isoparse(value)
    except ValueError:
        datetime.strptime(value, "%Y-%m-%d")
    return value


def describe_query(query: str) -> str:
    """A query string as staff and customers read it, for example "date from: -30d, duration < 5s"."""
    parts = []
    for key, value in parse.parse_qsl(query):
        if key not in ("having_predicates", "properties"):
            parts.append(f"{key.replace('_', ' ')}: {value}")
            continue
        try:
            for item in json.loads(value):
                label = item.get("key", "?").replace("_", " ")
                operator = _QUERY_OPERATOR_LABELS.get(item.get("operator", ""), item.get("operator", "?"))
                raw_value = item.get("value", "?")
                shown = ", ".join(raw_value) if isinstance(raw_value, list) else str(raw_value)
                parts.append(f"{label} {operator} {shown}{_QUERY_UNIT_SUFFIXES.get(item.get('key', ''), '')}")
        except (json.JSONDecodeError, TypeError, AttributeError):
            parts.append(f"{key}: {value}")
    return ", ".join(parts) if parts else query


def session_ids_from_csv(content: str) -> list[str]:
    """The session IDs in the first column, without a session_id header row and without repeats, in file order."""
    session_ids = []
    for row in csv.reader(io.StringIO(content)):
        if not row:
            continue
        value = row[0].strip()
        if value and value.lower() != "session_id":
            session_ids.append(value)
    return list(dict.fromkeys(session_ids))
