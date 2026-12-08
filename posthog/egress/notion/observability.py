"""Notion egress telemetry, recorded on the shared ``egress_api_*`` family under ``domain="notion"``.

Notion documents no rate-limit status headers, only ``Retry-After`` on a 429, so the domain has no
header parser and its gauges stay empty.
"""

import re
from urllib.parse import urlparse

from posthog.egress.observability.observability import EgressObservability, shared_egress_metrics

# Notion ids are UUIDs, sent with or without dashes.
_NOTION_ID = re.compile(r"^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$", re.IGNORECASE)

_ID_COLLECTIONS = frozenset({"pages", "blocks", "databases", "users"})


def _endpoint_segment(previous: str, segment: str) -> str:
    if previous == "users" and segment == "me":
        return segment
    if previous in _ID_COLLECTIONS or _NOTION_ID.match(segment):
        return "{id}"
    return segment


def _normalize_notion_endpoint(url: str | None) -> str:
    """Template the page, block and database ids out of a Notion path, so the endpoint label does not
    mint one series per page."""
    if not url:
        return "unknown"
    path = urlparse(url).path.strip("/")
    if not path:
        return "/"
    segments = path.split("/")
    previous_segments = ["", *segments[:-1]]
    return "/" + "/".join(
        _endpoint_segment(previous, segment) for previous, segment in zip(previous_segments, segments)
    )


notion_egress = EgressObservability(shared_egress_metrics("notion"), endpoint_normalizer=_normalize_notion_endpoint)
