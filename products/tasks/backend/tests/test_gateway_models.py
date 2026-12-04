from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, Final

import pytest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import override_settings

import httpx
from openai import OpenAI
from openai.types import Model
from prometheus_client import REGISTRY

from products.tasks.backend.logic.services import gateway_models
from products.tasks.backend.logic.services.gateway_models import (
    GatewayModel,
    cached_gateway_models,
    known_gateway_models,
    list_gateway_models,
)

pytestmark = pytest.mark.live_gateway_model_listing

_BUILD_CLIENT = "posthog.llm.gateway_client.build_openai_client"
_PRODUCT: Final = "posthog_code"
_FRESH_KEY = f"{gateway_models._CACHE_KEY_PREFIX}:{_PRODUCT}"
_LAST_GOOD_KEY = f"{gateway_models._LAST_GOOD_CACHE_KEY_PREFIX}:{_PRODUCT}"
_REFRESH_CLAIM_KEY = f"{gateway_models._REFRESH_CLAIM_KEY_PREFIX}:{_PRODUCT}"

_GATEWAY_URL: Final = "https://gateway.test/v1"
_GATEWAY_KEY: Final = "phs_test"

_BARE_ROW: dict[str, Any] = {"id": "gpt-6.2-sol", "canonical": "openai/gpt-6.2-sol", "owned_by": "openai"}


def _client(rows: list[dict[str, Any]]) -> MagicMock:
    client = MagicMock()
    client.with_options.return_value.models.list.return_value = SimpleNamespace(
        data=[Model.construct(**row) for row in rows]
    )
    return client


@pytest.fixture(autouse=True)
def _empty_cache() -> Iterator[None]:
    cache.delete_many([_FRESH_KEY, _LAST_GOOD_KEY, _REFRESH_CLAIM_KEY])
    yield
    cache.delete_many([_FRESH_KEY, _LAST_GOOD_KEY, _REFRESH_CLAIM_KEY])


@pytest.fixture(autouse=True)
def _gateway_credentials() -> Iterator[None]:
    with override_settings(AI_GATEWAY_URL=_GATEWAY_URL, AI_GATEWAY_API_KEY=_GATEWAY_KEY):
        yield


@pytest.mark.parametrize(
    "row,expected",
    [
        pytest.param(
            {
                **_BARE_ROW,
                "context_window": 922000,
                "name": "GPT-6.2 Sol",
                "family": "gpt-sol",
                "release_date": "2026-11-17",
                "reasoning": {"efforts": ["low", "medium", "high", "xhigh", "max"], "can_disable": False},
                "pricing": {"prompt": "0.000002", "completion": "0.00001"},
                "api_shapes": ["openai-chat-completions", "openai-responses"],
            },
            GatewayModel(
                id="gpt-6.2-sol",
                owned_by="openai",
                context_window=922000,
                name="GPT-6.2 Sol",
                family="gpt-sol",
                release_date="2026-11-17",
                reasoning_efforts=("low", "medium", "high", "xhigh", "max"),
                input_per_mtok=2.0,
                output_per_mtok=10.0,
                api_shapes=("openai-chat-completions", "openai-responses"),
            ),
            id="every_fact",
        ),
        pytest.param(
            {**_BARE_ROW, "context_window": 922000, "family": "gpt-sol", "pricing": {"prompt": "0.000002"}},
            GatewayModel(
                id="gpt-6.2-sol", owned_by="openai", context_window=922000, family="gpt-sol", input_per_mtok=2.0
            ),
            id="some_facts",
        ),
        pytest.param(
            {**_BARE_ROW, "pricing": {"prompt": "n/a", "completion": "0.00001"}},
            GatewayModel(id="gpt-6.2-sol", owned_by="openai", context_window=0, output_per_mtok=10.0),
            id="unparseable_price",
        ),
        pytest.param(
            _BARE_ROW,
            GatewayModel(id="gpt-6.2-sol", owned_by="openai", context_window=0),
            id="no_facts",
        ),
        pytest.param(
            {**_BARE_ROW, "reasoning": None},
            GatewayModel(id="gpt-6.2-sol", owned_by="openai", context_window=0, reasoning_efforts=()),
            id="does_not_reason",
        ),
        pytest.param(
            {**_BARE_ROW, "reasoning": {"efforts": [], "can_disable": True}},
            GatewayModel(id="gpt-6.2-sol", owned_by="openai", context_window=0, reasoning_efforts=()),
            id="no_effort_control",
        ),
    ],
)
def test_reads_model_facts_from_a_listing_row(row: dict[str, Any], expected: GatewayModel) -> None:
    with patch(_BUILD_CLIENT, autospec=True, return_value=_client([row])):
        assert list_gateway_models(_PRODUCT) == (expected,)


def test_skips_a_model_the_credential_may_not_call() -> None:
    rows = [{**_BARE_ROW, "allowed": False}, {**_BARE_ROW, "id": "gpt-6-luna", "allowed": True}]
    with patch(_BUILD_CLIENT, autospec=True, return_value=_client(rows)):
        assert [model.id for model in list_gateway_models(_PRODUCT)] == ["gpt-6-luna"]


def test_serves_the_cached_listing_without_fetching_again() -> None:
    with patch(_BUILD_CLIENT, autospec=True, return_value=_client([_BARE_ROW])):
        served = list_gateway_models(_PRODUCT)

    with patch(_BUILD_CLIENT, autospec=True, return_value=_client([{**_BARE_ROW, "id": "fetched-again"}])):
        assert list_gateway_models(_PRODUCT) == served


def test_a_cache_that_refuses_writes_does_not_fail_the_listing() -> None:
    with (
        patch(_BUILD_CLIENT, autospec=True, return_value=_client([_BARE_ROW])),
        patch.object(cache, "set", side_effect=RuntimeError("cache down")),
    ):
        assert [model.id for model in list_gateway_models(_PRODUCT)] == ["gpt-6.2-sol"]


@pytest.mark.parametrize("read", [list_gateway_models, known_gateway_models], ids=["refreshing_read", "known_read"])
def test_asks_the_gateway_when_the_cache_cannot_be_read(read: Callable[[Any], tuple[GatewayModel, ...]]) -> None:
    with (
        patch(_BUILD_CLIENT, return_value=_client([_BARE_ROW])),
        patch.object(cache, "get", side_effect=RuntimeError("cache down")),
    ):
        assert [model.id for model in read(_PRODUCT)] == ["gpt-6.2-sol"]


@pytest.mark.parametrize(
    "gateway",
    [
        pytest.param({"side_effect": RuntimeError("gateway down")}, id="an_unreachable_gateway"),
        pytest.param({"return_value": _client([])}, id="an_answer_with_no_models"),
    ],
)
def test_serves_the_last_listing_when_a_fetch_brings_no_models(gateway: dict[str, Any]) -> None:
    with patch(_BUILD_CLIENT, autospec=True, return_value=_client([_BARE_ROW])):
        served = list_gateway_models(_PRODUCT)
    cache.delete(_FRESH_KEY)

    with patch(_BUILD_CLIENT, autospec=True, **gateway):
        assert list_gateway_models(_PRODUCT) == served
        assert list_gateway_models(_PRODUCT) == served


def test_a_caller_arriving_during_a_refresh_is_served_the_last_listing() -> None:
    with patch(_BUILD_CLIENT, return_value=_client([_BARE_ROW])):
        last = list_gateway_models(_PRODUCT)
    cache.delete(_FRESH_KEY)

    refreshing = _client([{**_BARE_ROW, "id": "fetched-again"}])
    fetch = refreshing.with_options.return_value.models.list
    page = fetch.return_value
    first_fetch = iter([True])
    served_meanwhile: list[tuple[GatewayModel, ...]] = []

    def answer_after_another_caller_arrives() -> SimpleNamespace:
        if next(first_fetch, False):
            served_meanwhile.append(list_gateway_models(_PRODUCT))
        return page

    fetch.side_effect = answer_after_another_caller_arrives
    with patch(_BUILD_CLIENT, return_value=refreshing):
        refreshed = list_gateway_models(_PRODUCT)

    assert served_meanwhile == [last]
    assert [model.id for model in refreshed] == ["fetched-again"]


def test_serves_nothing_when_the_gateway_has_never_answered() -> None:
    with patch(_BUILD_CLIENT, autospec=True, side_effect=RuntimeError("gateway down")):
        assert list_gateway_models(_PRODUCT) == ()


def _fetches_counted(outcome: str) -> float:
    return REGISTRY.get_sample_value("posthog_tasks_gateway_model_listing_fetches_total", {"outcome": outcome}) or 0.0


@pytest.mark.parametrize(
    "gateway,outcome",
    [
        pytest.param({"return_value": _client([_BARE_ROW])}, "ok", id="a_listing"),
        pytest.param({"return_value": _client([])}, "empty", id="no_models"),
        pytest.param({"side_effect": RuntimeError("gateway down")}, "failed", id="an_unreachable_gateway"),
    ],
)
def test_counts_a_fetch_under_its_outcome(gateway: dict[str, Any], outcome: str) -> None:
    before = _fetches_counted(outcome)

    with patch(_BUILD_CLIENT, **gateway):
        list_gateway_models(_PRODUCT)

    assert _fetches_counted(outcome) == before + 1


@pytest.mark.parametrize(
    "url,api_key,fetched_before",
    [
        pytest.param("", "", False, id="no_url_and_no_key"),
        pytest.param(_GATEWAY_URL, "", False, id="a_url_without_a_key"),
        pytest.param("", _GATEWAY_KEY, False, id="a_key_without_a_url"),
        pytest.param("", "", True, id="no_url_and_no_key_after_a_listing"),
    ],
)
def test_a_pod_without_gateway_credentials_leaves_the_fetch_to_one_with_them(
    url: str, api_key: str, fetched_before: bool
) -> None:
    last: tuple[GatewayModel, ...] = ()
    if fetched_before:
        with patch(_BUILD_CLIENT, return_value=_client([_BARE_ROW])):
            last = list_gateway_models(_PRODUCT)
        cache.delete(_FRESH_KEY)
    failed_before = _fetches_counted("failed")

    with override_settings(AI_GATEWAY_URL=url, AI_GATEWAY_API_KEY=api_key):
        assert list_gateway_models(_PRODUCT) == last

    assert _fetches_counted("failed") == failed_before
    with patch(_BUILD_CLIENT, return_value=_client([{**_BARE_ROW, "id": "fetched-with-credentials"}])):
        assert [model.id for model in list_gateway_models(_PRODUCT)] == ["fetched-with-credentials"]


@pytest.mark.parametrize(
    "failures,expected",
    [
        pytest.param(1, ["gpt-6.2-sol"], id="answers_on_the_second_attempt"),
        pytest.param(2, [], id="still_failing_on_the_second_attempt"),
    ],
)
def test_retries_a_failed_fetch_once_without_the_wait_the_gateway_asks_for(failures: int, expected: list[str]) -> None:
    responses = iter(
        [
            *(httpx.Response(503, headers={"retry-after": "60"}) for _ in range(failures)),
            httpx.Response(200, json={"object": "list", "data": [{**_BARE_ROW, "object": "model", "created": 0}]}),
        ]
    )
    client = OpenAI(
        api_key="test",
        base_url="http://gateway.test/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda _request: next(responses))),
    )

    with patch(_BUILD_CLIENT, return_value=client), patch("time.sleep", side_effect=AssertionError("waited")):
        assert [model.id for model in list_gateway_models(_PRODUCT)] == expected


@pytest.mark.parametrize(
    "read,expire_fresh,fetched_before,expected_ids",
    [
        pytest.param(cached_gateway_models, False, True, ["gpt-6.2-sol"], id="cached_fresh_listing"),
        pytest.param(cached_gateway_models, True, True, ["gpt-6.2-sol"], id="cached_last_listing_after_expiry"),
        pytest.param(cached_gateway_models, False, False, [], id="cached_nothing_fetched_yet"),
        pytest.param(known_gateway_models, False, True, ["gpt-6.2-sol"], id="known_fresh_listing"),
        pytest.param(known_gateway_models, True, True, ["gpt-6.2-sol"], id="known_last_listing_after_expiry"),
        pytest.param(known_gateway_models, False, False, ["fetched-on-read"], id="known_nothing_fetched_yet"),
    ],
)
def test_a_cached_listing_is_read_without_calling_the_gateway(
    read: Callable[[Any], tuple[GatewayModel, ...]], expire_fresh: bool, fetched_before: bool, expected_ids: list[str]
) -> None:
    if fetched_before:
        with patch(_BUILD_CLIENT, return_value=_client([_BARE_ROW])):
            list_gateway_models(_PRODUCT)
    if expire_fresh:
        cache.delete(_FRESH_KEY)

    with patch(_BUILD_CLIENT, return_value=_client([{**_BARE_ROW, "id": "fetched-on-read"}])):
        assert [model.id for model in read(_PRODUCT)] == expected_ids


def test_cached_listing_is_empty_when_the_cache_is_down() -> None:
    with patch.object(cache, "get", side_effect=RuntimeError("cache down")):
        assert cached_gateway_models(_PRODUCT) == ()
