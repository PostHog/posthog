import json
import time
import uuid
from collections import ChainMap, UserDict
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple, NoReturn
from urllib.parse import SplitResult, urlparse, urlsplit

from django.http import QueryDict
from django.test import SimpleTestCase
from django.utils.functional import SimpleLazyObject

import httpx
import structlog
from parameterized import parameterized

from posthog.helpers.url_scrubbing import REDACTED, scrub_log_event, scrub_log_text

CASES = json.loads((Path(__file__).parents[3] / "common" / "log-scrubbing" / "cases.json").read_text())
TEXT_CASES = [
    *CASES["text"],
    ["Authorization: Api-Key fake0token0value0x1 status=503", "Authorization: [REDACTED] status=503"],
    ["Proxy-Authorization: Api-Key fake0token0value0x1 status=503", "Proxy-Authorization: [REDACTED] status=503"],
]


class _Result(NamedTuple):
    status: int
    url: str


class _UrlWithMaskedRepr(NamedTuple):
    user: str
    password: str

    def __repr__(self) -> str:
        return f"_UrlWithMaskedRepr({self.user}:***)"


class _Link(NamedTuple):
    target: SplitResult


class _MaskedUserDict(UserDict):
    def __repr__(self) -> str:
        return "<masked user dict>"


class _ClientWithUrlInStr:
    def __init__(self, url: str) -> None:
        self.url = url

    def __str__(self) -> str:
        return f"client for {self.url}"

    def __repr__(self) -> str:
        return "<client>"


class _CountedRender:
    def __init__(self) -> None:
        self.renders = 0

    def __repr__(self) -> str:
        self.renders += 1
        return "<rows from https://user:pw@example.com/a>"

    __str__ = __repr__


class _WithStructlogHook:
    def __repr__(self) -> str:
        return "<record fake-private-field>"

    def __structlog__(self) -> dict[str, str]:
        return {"url": "https://user:pw@example.com/a"}


class _MappingWithStructlogHook(UserDict):
    def __structlog__(self) -> dict[str, str]:
        return {"note": "https://user:pw@example.com/a"}


class _FailingType:
    def __getattribute__(self, name: str) -> object:
        raise RuntimeError("lazy value failed")


class _UnreadableMapping(dict):
    def items(self) -> NoReturn:
        raise RuntimeError("unreadable")


def _walked(value: object) -> object:
    return scrub_log_event(None, "info", {"field": value})["field"]


class TestScrubLogText(SimpleTestCase):
    @parameterized.expand([(str(index), *case) for index, case in enumerate(TEXT_CASES)])
    def test_scrubs_shared_text_cases(self, _name: str, text: str, expected: str) -> None:
        assert scrub_log_text(text) == expected
        assert scrub_log_text(expected) == expected

    @parameterized.expand([(str(index), *case) for index, case in enumerate(CASES["fields"])])
    def test_scrubs_shared_field_cases(self, _name: str, fields: dict, expected: dict) -> None:
        assert json.loads(json.dumps(scrub_log_event(None, "info", fields))) == expected

    @parameterized.expand(
        [
            ("letters_without_a_scheme", "a" * 100_000),
            ("hyphen_joined_letters", "a-" * 50_000),
            ("name_then_spaces", "token" + " " * 50_000 + "x"),
            ("chained_assignments", "a=" * 10_000),
        ]
    )
    def test_scans_adversarial_text_in_linear_time(self, _name: str, text: str) -> None:
        elapsed = min(self._time(text) for _ in range(3))

        assert elapsed < 0.1

    @staticmethod
    def _time(text: str) -> float:
        started = time.perf_counter()
        scrub_log_text(text)
        return time.perf_counter() - started


class TestScrubLogEvent(SimpleTestCase):
    @parameterized.expand(
        [
            ("split_url", urlsplit("https://user:pw@example.com/?token=abc"), "https://example.com/?token=[REDACTED]"),
            ("parsed_url", urlparse("https://example.com/?page=2"), "https://example.com/?page=2"),
            (
                "query_dict",
                QueryDict("next=https://user:pw@example.com/a&page=1&page=2"),
                {"next": "https://example.com/a", "page": "2"},
            ),
            ("named_tuple", _Result(200, "https://user:pw@example.com/a"), [200, "https://example.com/a"]),
            ("unreadable_mapping", _UnreadableMapping(page=2), REDACTED),
            ("credential_with_a_failing_type", {"token": _FailingType()}, {"token": REDACTED}),
            ("url_key", {urlsplit("https://user:pw@example.com/a"): 1}, {"https://example.com/a": 1}),
            (
                "named_tuple_key",
                {_Link(urlsplit("https://user:pw@example.com/a")): 1},
                {
                    "_Link(target=SplitResult(scheme='https', netloc='example.com', path='/a', query='', fragment=''))": 1
                },
            ),
            ("lazy_string", SimpleLazyObject(lambda: "https://user:pw@example.com/a"), "https://example.com/a"),
            ("bytes_key", {b"Authorization": b"Basic ZmFrZTpmYWtl"}, {"b'Authorization'": REDACTED}),
            (
                "values_that_hold_no_credential",
                {
                    "query": {"token": "phc_fakePublicKey123"},
                    "api_token": "phc_...ab12",
                    "has_token": True,
                    "secret": None,
                },
                {
                    "query": {"token": "phc_fakePublicKey123"},
                    "api_token": "phc_...ab12",
                    "has_token": True,
                    "secret": None,
                },
            ),
            (
                "credential_values_near_them",
                {
                    "token": "phc_fake public",
                    "password": "phc_fakePublicKey123",
                    "client_secret": "********",
                    "api_key": 0,
                },
                {"token": REDACTED, "password": REDACTED, "client_secret": REDACTED, "api_key": REDACTED},
            ),
            (
                "tuple_key",
                {("team", 2): "https://user:pw@example.com/a", ("next", urlsplit("https://u:p@example.com/b")): 1},
                {"('team', 2)": "https://example.com/a", "('next', 'https://example.com/b')": 1},
            ),
        ]
    )
    def test_walks_python_values(self, _name: str, value: object, expected: object) -> None:
        assert _walked(value) == expected

    def test_keeps_an_object_without_a_credential(self) -> None:
        value = uuid.UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b")

        assert (repr(_walked(value)), str(_walked(value))) == (repr(value), str(value))

    @parameterized.expand(
        [
            (
                "tuple_subclass",
                _UrlWithMaskedRepr("fake-user", "fake-pw"),
                "_UrlWithMaskedRepr(fake-user:***)",
                "fake-pw",
            ),
            (
                "parse_result_inside",
                _Link(urlsplit("https://user:pw@example.com/a")),
                "_Link(target=SplitResult(scheme='https', netloc='example.com', path='/a', query='', fragment=''))",
                "user:pw",
            ),
        ]
    )
    def test_keeps_a_subclass_repr_on_the_console(self, _name: str, value: object, shown: str, hidden: str) -> None:
        event = scrub_log_event(None, "info", {"event": "connect", "field": value})

        line = structlog.dev.ConsoleRenderer(colors=False)(None, "info", event)

        assert (f"field={shown}" in line, hidden in line) == (True, False)

    @parameterized.expand(
        [
            (
                "httpx_headers",
                httpx.Headers({"Proxy-Authorization": "Basic ZmFrZTpmYWtl", "Accept": "text/plain"}),
                "Headers({'proxy-authorization': '[REDACTED]', 'accept': 'text/plain'})",
            ),
            ("user_dict", _MaskedUserDict(cookie="fake-cookie"), "<masked user dict>"),
            (
                "chain_map",
                ChainMap({"next": "https://user:pw@example.com/a"}),
                "ChainMap({'next': 'https://example.com/a'})",
            ),
        ]
    )
    def test_renders_a_custom_mapping_as_its_own_repr(self, _name: str, value: object, expected: str) -> None:
        line = structlog.processors.JSONRenderer()(None, "info", scrub_log_event(None, "info", {"field": value}))

        assert json.loads(line) == {"field": expected}

    def test_scrubs_each_rendering_of_an_object(self) -> None:
        walked = _walked(_ClientWithUrlInStr("https://user:pw@example.com/a"))

        assert (repr(walked), str(walked)) == ("<client>", "client for https://example.com/a")

    @parameterized.expand(
        [
            ("structlog_json", structlog.processors.JSONRenderer()),
            ("temporal_json", lambda _logger, _name, event: json.dumps(event, default=str)),
        ]
    )
    def test_renders_an_object_once_in_its_sink(self, _name: str, renderer: Callable[..., str | bytes]) -> None:
        value = _CountedRender()

        line = renderer(None, "info", scrub_log_event(None, "info", {"field": value}))

        assert (json.loads(line), value.renders) == ({"field": "<rows from https://example.com/a>"}, 1)

    @parameterized.expand(
        [
            ("object", _WithStructlogHook(), {"url": "https://example.com/a"}),
            ("mapping", _MappingWithStructlogHook(note="fake-private-note"), {"note": "https://example.com/a"}),
        ]
    )
    def test_renders_a_value_through_its_structlog_hook(self, _name: str, value: object, expected: object) -> None:
        event = scrub_log_event(None, "info", {"field": value})

        line = structlog.processors.JSONRenderer()(None, "info", event)

        assert json.loads(line) == {"field": expected}

    def test_keeps_routing_keys_and_exc_info_as_given(self) -> None:
        error = ValueError("https://user:pw@example.com/a")
        event = {"workflow_run_id": "sk-ant-fake-run", "exc_info": error, "password": "fake"}

        scrubbed = scrub_log_event(None, "info", event, kept=frozenset({"workflow_run_id"}))

        assert scrubbed == {"workflow_run_id": "sk-ant-fake-run", "exc_info": error, "password": REDACTED}
