import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from unittest.mock import patch

import responses
import posthoganalytics
from requests import PreparedRequest

API_KEY = "phc_test"
CAPTURE_HOST = "https://capture.posthog.invalid"
EVENTS_URL = f"{CAPTURE_HOST}/i/v1/analytics/events"
REQUIRED_EVENT_FIELDS = frozenset({"uuid", "event", "distinct_id", "timestamp"})


def _is_capturable(event: object) -> bool:
    return isinstance(event, dict) and REQUIRED_EVENT_FIELDS <= event.keys()


class AnalyticsSink:
    def __init__(self) -> None:
        self._received: list[dict[str, Any]] = []
        self._delivery_errors: list[Exception] = []

    def properties_of(self, event: str) -> list[dict[str, Any]]:
        return [received["properties"] for received in self._received if received["event"] == event]

    def receive(self, request: PreparedRequest) -> tuple[int, dict[str, str], str]:
        if request.headers.get("Authorization") != f"Bearer {API_KEY}":
            return 401, {}, json.dumps({"error": "invalid API key"})
        body = json.loads(request.body or "{}")
        batch = body.get("batch")
        if "created_at" not in body or not isinstance(batch, list) or not all(map(_is_capturable, batch)):
            return 400, {}, json.dumps({"error": "invalid batch"})
        self._received.extend(batch)
        return 200, {}, json.dumps({"results": {event["uuid"]: {"result": "ok"} for event in batch}})

    def record_delivery_error(self, error: Exception, _batch: list[dict[str, Any]]) -> None:
        self._delivery_errors.append(error)

    def assert_delivered(self) -> None:
        assert not self._delivery_errors, f"the SDK reported failed deliveries: {self._delivery_errors}"


@contextmanager
def analytics_sink() -> Iterator[AnalyticsSink]:
    sink = AnalyticsSink()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
        http.add_callback(responses.POST, EVENTS_URL, callback=sink.receive)
        client = posthoganalytics.Client(
            API_KEY, host=CAPTURE_HOST, sync_mode=True, on_error=sink.record_delivery_error
        )
        with patch.multiple(posthoganalytics, default_client=client, disabled=False):
            yield sink
        client.shutdown()
    sink.assert_delivered()
