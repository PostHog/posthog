import re
import json
import math
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from unittest.mock import patch

import responses
import posthoganalytics
from posthoganalytics.capture_compression import CaptureCompression
from requests import PreparedRequest

CAPTURE_HOST = "https://capture.example.com"
CAPTURE_EVENTS_PATH = "/i/v1/analytics/events"
CAPTURE_API_KEY = "phc_workflows_test"

# Capture v1's request contract, as rust/capture/src/v1/README.md states it.
REQUIRED_HEADERS = (
    "PostHog-Sdk-Info",
    "PostHog-Attempt",
    "PostHog-Request-Id",
    "PostHog-Request-Timestamp",
    "Content-Type",
    "User-Agent",
)


RFC3339_DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})")


def _is_rfc3339(value: object) -> bool:
    if not isinstance(value, str) or not RFC3339_DATE_TIME.fullmatch(value):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _is_uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _request_error(request: PreparedRequest) -> str | None:
    missing = [header for header in REQUIRED_HEADERS if not request.headers.get(header)]
    if missing:
        return f"missing headers: {', '.join(missing)}"
    if request.headers["Content-Type"].split(";")[0].strip() != "application/json":
        return "content type is not application/json"
    if not request.headers["PostHog-Attempt"].isdigit() or int(request.headers["PostHog-Attempt"]) < 1:
        return "invalid PostHog-Attempt"
    if not _is_uuid(request.headers["PostHog-Request-Id"]):
        return "invalid PostHog-Request-Id"
    if not _is_rfc3339(request.headers["PostHog-Request-Timestamp"]):
        return "invalid PostHog-Request-Timestamp"
    return None


BOOLEAN_OPTIONS = ("cookieless_mode", "disable_skew_correction", "process_person_profile")
BOOLEAN_WORDS = frozenset({"true", "t", "yes", "y", "on", "false", "f", "no", "n", "off"})


def _boolean_option_readable(value: object) -> bool:
    if value is None or isinstance(value, bool | int | float):
        return True
    if not isinstance(value, str):
        return False
    word = value.strip().lower()
    if not word or word in BOOLEAN_WORDS:
        return True
    try:
        return math.isfinite(float(word))
    except ValueError:
        return False


def _options_readable(options: object) -> bool:
    if options is None:
        return True
    if not isinstance(options, dict):
        return False
    tour_id = options.get("product_tour_id")
    tour_id_readable = tour_id is None or isinstance(tour_id, str) or type(tour_id) is int
    return tour_id_readable and all(_boolean_option_readable(options.get(key)) for key in BOOLEAN_OPTIONS)


def _drop_reason(event: Mapping[str, Any]) -> str | None:
    if not isinstance(event.get("event"), str) or not event["event"]:
        return "missing_event_name"
    if not isinstance(event.get("distinct_id"), str) or not event["distinct_id"].strip():
        return "missing_distinct_id"
    if not _is_rfc3339(event.get("timestamp")):
        return "invalid_timestamp"
    if not isinstance(event.get("properties", {}), dict):
        return "invalid_properties"
    if not _options_readable(event.get("options")):
        return "invalid_options"
    return None


@contextmanager
def recorded_analytics_events() -> Iterator[list[dict[str, Any]]]:
    received: list[dict[str, Any]] = []

    def record(request: PreparedRequest) -> tuple[int, dict[str, str], str]:
        if request.headers.get("Authorization") != f"Bearer {CAPTURE_API_KEY}":
            return 401, {}, json.dumps({"error": "invalid api key"})
        error = _request_error(request)
        if error:
            return 400, {}, json.dumps({"error": error})
        try:
            body = json.loads(request.body or "")
            batch = body["batch"]
        except (ValueError, KeyError, TypeError):
            return 400, {}, json.dumps({"error": "invalid body"})
        if not _is_rfc3339(body.get("created_at")):
            return 400, {}, json.dumps({"error": "created_at is not valid RFC 3339"})
        if not isinstance(batch, list) or not batch or not all(isinstance(event, dict) for event in batch):
            return 400, {}, json.dumps({"error": "empty or invalid batch"})
        if not all(_is_uuid(event.get("uuid")) for event in batch):
            return 400, {}, json.dumps({"error": "invalid uuid"})

        results: dict[str, dict[str, str]] = {}
        for event in batch:
            reason = _drop_reason(event)
            if reason:
                results[event["uuid"]] = {"result": "drop", "details": reason}
            else:
                received.append(event)
                results[event["uuid"]] = {"result": "ok"}
        return 200, {}, json.dumps({"results": results})

    client = posthoganalytics.Posthog(
        CAPTURE_API_KEY,
        host=CAPTURE_HOST,
        sync_mode=True,
        max_retries=0,
        capture_compression=CaptureCompression.NONE,
    )
    with (
        responses.RequestsMock(assert_all_requests_are_fired=False) as capture_endpoint,
        patch.object(posthoganalytics, "default_client", client),
        # The SDK copies this module flag onto the client on every call, and test settings set it.
        patch.object(posthoganalytics, "disabled", False),
    ):
        capture_endpoint.add_callback(responses.POST, f"{CAPTURE_HOST}{CAPTURE_EVENTS_PATH}", callback=record)
        yield received


def properties_of(events: list[dict[str, Any]], event: str) -> list[dict[str, Any]]:
    return [received["properties"] for received in events if received.get("event") == event]
