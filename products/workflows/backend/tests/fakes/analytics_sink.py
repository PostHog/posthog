import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from unittest.mock import patch

import responses
import posthoganalytics
from requests import PreparedRequest

CAPTURE_HOST = "https://capture.posthog.invalid"
EVENTS_URL = f"{CAPTURE_HOST}/i/v1/analytics/events"


class AnalyticsSink:
    def __init__(self) -> None:
        self._received: list[dict[str, Any]] = []

    def properties_of(self, event: str) -> list[dict[str, Any]]:
        return [received["properties"] for received in self._received if received["event"] == event]

    def receive(self, request: PreparedRequest) -> tuple[int, dict[str, str], str]:
        self._received.extend(json.loads(request.body or "{}")["batch"])
        return 200, {}, json.dumps({"status": "Ok"})


@contextmanager
def analytics_sink() -> Iterator[AnalyticsSink]:
    sink = AnalyticsSink()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
        http.add_callback(responses.POST, EVENTS_URL, callback=sink.receive)
        client = posthoganalytics.Client("phc_test", host=CAPTURE_HOST, sync_mode=True)
        with patch.multiple(posthoganalytics, default_client=client, disabled=False):
            yield sink
        client.shutdown()
