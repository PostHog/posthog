import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from unittest.mock import patch

import responses
import posthoganalytics
from posthoganalytics.capture_compression import CaptureCompression
from requests import PreparedRequest

CAPTURE_HOST = "https://capture.example.com"
CAPTURE_EVENTS_PATH = "/i/v1/analytics/events"
CAPTURE_API_KEY = "phc_workflows_test"


@contextmanager
def recorded_analytics_events() -> Iterator[list[dict[str, Any]]]:
    received: list[dict[str, Any]] = []

    def record(request: PreparedRequest) -> tuple[int, dict[str, str], str]:
        if request.headers.get("Authorization") != f"Bearer {CAPTURE_API_KEY}":
            return 401, {}, json.dumps({"error": "invalid api key"})
        batch = json.loads(request.body or "{}")["batch"]
        if any(not event.get("distinct_id") or not event.get("event") or not event.get("uuid") for event in batch):
            return 400, {}, json.dumps({"error": "invalid event"})
        received.extend(batch)
        return 200, {}, json.dumps({"results": {event["uuid"]: {"result": "ok"} for event in batch}})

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
