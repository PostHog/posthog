import re
import json
import itertools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from unittest.mock import patch

from django.test import override_settings

import requests

LIQUID_VALIDATE_KEY = "test-liquid-validate-key-for-hmac-sha256"
BROKEN_LIQUID = "{% invalid %}"
_PLAIN_KEY = re.compile(r"^[A-Za-z_$][\w$]*$")


def broken_liquid_error(path: str | None = None, *, line: int = 1, col: int = 1) -> str:
    detail = f'tag "invalid" not found, line:{line}, col:{col}'
    return f'Liquid template error at "{path}": {detail}' if path else f"Liquid template error: {detail}"


BROKEN_LIQUID_ERROR = broken_liquid_error()


def cdp_response(status_code: int, body: Any) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return response


@dataclass(frozen=True)
class RecordedLiquidRequest:
    url: str
    values: dict[str, Any]
    authorization: str


def _join_leaf_path(parent: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{parent}[{key}]"
    if not _PLAIN_KEY.match(key):
        escaped = key.replace("\\", "\\\\").replace("'", "\\'")
        return f"{parent}['{escaped}']"
    return f"{parent}.{key}" if parent else key


def _find_broken_leaf_error(value: Any, path: str = "") -> str | None:
    if isinstance(value, str):
        offset = value.find(BROKEN_LIQUID)
        if offset == -1:
            return None
        prefix = value[:offset]
        line = prefix.count("\n") + 1
        col = offset - prefix.rfind("\n")
        return broken_liquid_error(path or None, line=line, col=col)
    if isinstance(value, list):
        for index, item in enumerate(value):
            error = _find_broken_leaf_error(item, _join_leaf_path(path, index))
            if error:
                return error
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            error = _find_broken_leaf_error(item, _join_leaf_path(path, str(key)))
            if error:
                return error
    return None


@dataclass(frozen=False)
class FakeLiquidValidateApi:
    received: list[RecordedLiquidRequest] = field(default_factory=list)
    queued: list[Exception | requests.Response] = field(default_factory=list)
    on_call: Callable[[], None] | None = None

    def fail_next(self, outcome: Exception | requests.Response) -> None:
        self.queued.append(outcome)

    def __call__(
        self,
        url: str,
        *,
        json: dict,
        headers: dict,
        timeout: float | tuple[float, float],
        stream: bool = False,
        allow_redirects: bool = False,
    ) -> requests.Response:
        self.received.append(RecordedLiquidRequest(url, json["values"], headers["Authorization"]))
        if self.on_call is not None:
            self.on_call()
        if self.queued:
            outcome = self.queued.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        errors = {
            key: error for key, value in json["values"].items() if (error := _find_broken_leaf_error(value)) is not None
        }
        return cdp_response(200, {"errors": errors})


# Each clock starts later than the one before and before any real monotonic reading, so a pause that one
# test opens has ended for every test that runs after it, whatever clock that test reads.
_clock_starts = itertools.count(start=-1_000_000_000, step=10_000)


@dataclass(frozen=False)
class FakeMonotonicClock:
    now: float = field(default_factory=lambda: float(next(_clock_starts)))

    def advance(self, seconds: float) -> None:
        self.now += seconds


@contextmanager
def fake_liquid_validate_api(key_provisioned: bool = True) -> Iterator[FakeLiquidValidateApi]:
    from products.cdp.backend import validation

    api = FakeLiquidValidateApi()
    secrets = [LIQUID_VALIDATE_KEY] if key_provisioned else []
    previous_paused_until = validation._liquid_validation_paused_until
    validation._liquid_validation_paused_until = float("-inf")
    try:
        with (
            override_settings(CDP_LIQUID_VALIDATE_JWT_SECRETS=secrets),
            patch("posthog.plugins.plugin_server_api.internal_requests.post", new=api),
        ):
            yield api
    finally:
        validation._liquid_validation_paused_until = previous_paused_until


@contextmanager
def fake_monotonic_clock() -> Iterator[FakeMonotonicClock]:
    clock = FakeMonotonicClock()
    with (
        patch("posthog.plugins.plugin_server_api.monotonic", new=lambda: clock.now),
        patch("products.cdp.backend.validation.monotonic", new=lambda: clock.now),
        patch("products.workflows.backend.presentation.views.hog_flow.monotonic", new=lambda: clock.now),
    ):
        yield clock
