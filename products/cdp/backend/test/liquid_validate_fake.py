import json
import itertools
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from unittest.mock import patch

from django.test import override_settings

import requests

LIQUID_VALIDATE_KEY = "test-liquid-validate-key-for-hmac-sha256"
BROKEN_LIQUID = "{% invalid %}"
BROKEN_LIQUID_ERROR = 'Liquid template error: tag "invalid" not found, line:1, col:1'


def cdp_response(status_code: int, body: Any) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return response


@dataclass
class RecordedLiquidRequest:
    url: str
    values: dict[str, Any]
    authorization: str


@dataclass
class FakeLiquidValidateApi:
    received: list[RecordedLiquidRequest] = field(default_factory=list)
    queued: list[Exception | requests.Response] = field(default_factory=list)

    def fail_next(self, outcome: Exception | requests.Response) -> None:
        self.queued.append(outcome)

    def __call__(self, url: str, *, json: dict, headers: dict, timeout: float) -> requests.Response:
        self.received.append(RecordedLiquidRequest(url, json["values"], headers["Authorization"]))
        if self.queued:
            outcome = self.queued.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        errors = {key: BROKEN_LIQUID_ERROR for key, value in json["values"].items() if BROKEN_LIQUID in _as_text(value)}
        return cdp_response(200, {"errors": errors})


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


# Each clock starts later than the one before and before any real monotonic reading, so a pause that one
# test opens has ended for every test that runs after it, whatever clock that test reads.
_clock_starts = itertools.count(start=-1_000_000_000, step=10_000)


@dataclass
class FakeMonotonicClock:
    now: float = field(default_factory=lambda: float(next(_clock_starts)))

    def advance(self, seconds: float) -> None:
        self.now += seconds


@contextmanager
def fake_liquid_validate_api(key_provisioned: bool = True) -> Iterator[FakeLiquidValidateApi]:
    api = FakeLiquidValidateApi()
    secrets = [LIQUID_VALIDATE_KEY] if key_provisioned else []
    with (
        override_settings(CDP_LIQUID_VALIDATE_JWT_SECRETS=secrets),
        patch("posthog.plugins.plugin_server_api.internal_requests.post", new=api),
    ):
        yield api


@contextmanager
def fake_monotonic_clock() -> Iterator[FakeMonotonicClock]:
    clock = FakeMonotonicClock()
    with patch("products.cdp.backend.validation.monotonic", new=lambda: clock.now):
        yield clock
