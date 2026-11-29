from collections.abc import Iterable
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from unittest.mock import MagicMock, patch

import responses
from requests.exceptions import HTTPError

from products.warehouse_sources.sources.growthbook._config import GrowthBookSourceConfig
from products.warehouse_sources.sources.growthbook.growthbook import GrowthBookResumeConfig
from products.warehouse_sources.sources.growthbook.source import GrowthBookSource
from products.warehouse_sources.sources.sdk import RESTClient, SourceInputs
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, error_message_matches, route


@pytest.mark.parametrize("resume_offset", [None, 100])
def test_pagination_and_resume(
    config: GrowthBookSourceConfig,
    inputs: SourceInputs,
    manager: MagicMock,
    http: responses.RequestsMock,
    resume_offset: int | None,
) -> None:
    manager.can_resume.return_value = resume_offset is not None
    manager.load_state.return_value = GrowthBookResumeConfig(next_offset=resume_offset or 0)
    offset = resume_offset or 0
    url = "https://api.growthbook.io/api/v2/features"
    first = {"id": "flag-one", "dateCreated": "2025-01-01T00:00:00Z", "archived": True}
    last = {"id": "flag-two", "dateCreated": "2025-01-02T00:00:00Z"}
    http.add(responses.GET, url, json={"features": [first], "hasMore": True, "nextOffset": offset + 7})
    http.add(responses.GET, url, json={"features": [last], "hasMore": False, "nextOffset": None})
    result = GrowthBookSource().source_for_pipeline(config, manager, inputs)
    batches = iter(cast(Iterable[Any], result.items()))
    assert next(batches) == [first]
    manager.save_state.assert_not_called()
    assert next(batches) == [last]
    manager.save_state.assert_called_once_with(GrowthBookResumeConfig(next_offset=offset + 7))
    assert list(batches) == []
    assert len(http.calls) == 2
    for call, expected_offset in zip(http.calls, [offset, offset + 7]):
        assert parse_qs(urlsplit(call.request.url).query) == {
            "limit": ["100"],
            "offset": [str(expected_offset)],
            "archived": ["true"],
        }
        assert call.request.headers["Authorization"] == "Bearer secret_test_growthbook"
    assert result.primary_keys == ["id"]
    assert result.partition_keys == ["dateCreated"]
    assert result.sort_mode is None


def test_experiment_results_continue_past_pages_without_snapshots(
    config: GrowthBookSourceConfig,
    inputs: SourceInputs,
    manager: MagicMock,
    http: responses.RequestsMock,
) -> None:
    inputs.schema_name = "experiment_results"
    url = "https://api.growthbook.io/api/v1/experiments/results"
    snapshot = {"id": "snp_one", "experimentId": "exp_one", "phase": "0", "results": []}
    http.add(responses.GET, url, json={"experimentResults": [], "count": 0, "hasMore": True, "nextOffset": 100})
    http.add(
        responses.GET, url, json={"experimentResults": [snapshot], "count": 1, "hasMore": False, "nextOffset": None}
    )
    result = GrowthBookSource().source_for_pipeline(config, manager, inputs)
    assert [row for batch in cast(Iterable[Any], result.items()) for row in batch] == [snapshot]
    assert [parse_qs(urlsplit(call.request.url).query)["offset"] for call in http.calls] == [["0"], ["100"]]
    assert result.partition_keys is None


@pytest.mark.parametrize("empty", [True, False])
def test_empty_collection_or_missing_envelope(
    config: GrowthBookSourceConfig,
    inputs: SourceInputs,
    manager: MagicMock,
    http: responses.RequestsMock,
    empty: bool,
) -> None:
    payload: dict[str, Any] = {"features": [], "nextOffset": None, "hasMore": False} if empty else {"unexpected": []}
    http.add(responses.GET, "https://api.growthbook.io/api/v2/features", json=payload)
    result = GrowthBookSource().source_for_pipeline(config, manager, inputs)
    if empty:
        assert list(cast(Iterable[Any], result.items())) == []
    else:
        with pytest.raises(ValueError, match="matched nothing"):
            list(cast(Iterable[Any], result.items()))
    assert len(http.calls) == 1
    manager.save_state.assert_not_called()


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_http_error_classification(
    config: GrowthBookSourceConfig,
    inputs: SourceInputs,
    manager: MagicMock,
    http: responses.RequestsMock,
    status: int,
) -> None:
    url = "https://api.growthbook.io/api/v2/features"
    http.add(responses.GET, url, status=status, json={"message": "Request failed"}, headers={"Retry-After": "1"})
    source = GrowthBookSource()
    if status in (401, 403):
        with pytest.raises(HTTPError) as error:
            list(cast(Iterable[Any], source.source_for_pipeline(config, manager, inputs).items()))
        assert error_message_matches(str(error.value), source.get_non_retryable_errors())
        assert len(http.calls) == 1
    else:
        http.add(responses.GET, url, json={"features": [{"id": "recovered"}], "nextOffset": None})
        with patch.object(cast(Any, RESTClient._send_request).retry, "sleep"):
            assert list(cast(Iterable[Any], source.source_for_pipeline(config, manager, inputs).items())) == [
                [{"id": "recovered"}]
            ]
        assert len(http.calls) == 2


def test_self_hosted_url_and_redirect_rejection(
    inputs: SourceInputs,
    manager: MagicMock,
    http: responses.RequestsMock,
) -> None:
    config = GrowthBookSourceConfig.from_dict(
        {"api_key": "secret_test_growthbook", "base_url": "https://flags.example.com/custom/api/"}
    )
    http.add(
        responses.GET,
        "https://flags.example.com/custom/api/v2/features",
        status=302,
        headers={"Location": "https://other.example.com/api/v2/features"},
    )
    with pytest.raises(ValueError, match="redirect"):
        list(cast(Iterable[Any], GrowthBookSource().source_for_pipeline(config, manager, inputs).items()))
    assert len(http.calls) == 1


def test_contextual_bandit_results_fan_out_per_bandit(config: GrowthBookSourceConfig) -> None:
    first = {"contextualBanditSnapshot": None, "overallWeights": [{"variationId": "v0", "weight": 0.5}]}
    second = {"contextualBanditSnapshot": None, "overallWeights": None, "results": None, "latest": None}
    bandits = [{"id": "cb_one", "name": "First"}, {"id": "cb_gone"}, {"id": "cb_two"}]
    result = SourceDriver(GrowthBookSource(), config).run(
        "contextual_bandit_results",
        route(
            {
                "/v1/contextual-bandits": [ScriptedResponse(json={"contextualBandits": bandits})],
                "/cb_one/results": [ScriptedResponse(json=first)],
                "/cb_gone/results": [ScriptedResponse(status=404, json={"message": "Not found"})],
                "/cb_two/results": [ScriptedResponse(json=second)],
            }
        ),
    )
    assert result.raised is None
    assert result.rows == [{**first, "contextualBanditId": "cb_one"}, {**second, "contextualBanditId": "cb_two"}]
    assert result.paths == [
        "/api/v1/contextual-bandits",
        "/api/v1/contextual-bandits/cb_one/results",
        "/api/v1/contextual-bandits/cb_gone/results",
        "/api/v1/contextual-bandits/cb_two/results",
    ]
    assert result.queries == [{}, {}, {}, {}]
    assert result.committed_states == []


@pytest.mark.parametrize(
    ("schema_name", "path"),
    [("feature_revisions", "/v2/feature-revisions"), ("saved_group_revisions", "/v1/saved-groups-revisions")],
)
def test_newest_first_revisions_restart_and_drop_repeated_rows(
    config: GrowthBookSourceConfig, schema_name: str, path: str
) -> None:
    first_page = [{"id": "rev_new"}, {"id": "rev_middle"}]
    # A revision created between the two requests pushes rev_middle onto the second page too.
    second_page = [{"id": "rev_middle"}, {"id": "rev_old"}]
    result = SourceDriver(GrowthBookSource(), config).run(
        schema_name,
        route(
            {
                path: [
                    ScriptedResponse(json={"revisions": first_page, "hasMore": True, "nextOffset": 2}),
                    ScriptedResponse(json={"revisions": second_page, "hasMore": False, "nextOffset": None}),
                ]
            }
        ),
        resume_state=GrowthBookResumeConfig(next_offset=50),
    )
    assert result.raised is None
    assert [row["id"] for row in result.rows] == ["rev_new", "rev_middle", "rev_old"]
    assert result.params("offset") == ["0", "2"]
    assert result.saved_states == []
