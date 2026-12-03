import re
import json
import datetime as dt
from typing import Any, Literal, cast

import pytest
import time_machine
from unittest import mock

from django.db import OperationalError

from requests.exceptions import (
    ChunkedEncodingError,
    JSONDecodeError as RequestsJSONDecodeError,
)

from products.warehouse_sources.sources.meta_ads import meta_ads as meta_ads_module
from products.warehouse_sources.sources.meta_ads._config import MetaAdsSourceConfig
from products.warehouse_sources.sources.meta_ads.meta_ads import (
    AD_ACCOUNT_LISTING_TIMEOUT_SECONDS,
    ENTITY_PAGE_REFUSED_ERROR_MESSAGE,
    INCONSISTENT_INSIGHTS_ERROR_MESSAGE,
    MALFORMED_JSON_MAX_ATTEMPTS,
    MAX_AD_ACCOUNT_PAGES,
    META_AD_ACCOUNT_LISTING_UNAVAILABLE_MESSAGE,
    META_ADS_API_VERSION_V25,
    META_ADS_API_VERSION_V26,
    META_ADS_MAX_HISTORY_DAYS,
    META_AUTH_ERROR_MESSAGE,
    META_CHECKPOINT_ERROR_MESSAGE,
    META_INVALID_CURSOR_ERROR_MESSAGE,
    META_RATE_LIMIT_ERROR_MESSAGE,
    META_TOKEN_REFRESH_ERROR_MESSAGE,
    META_TRANSIENT_ERROR_MAX_ATTEMPTS,
    PAGE_LIMIT_FALLBACK_SIZES,
    SHRINK_EXHAUSTED_ERROR_MESSAGE,
    SMALLEST_PAGE_LIMIT_MAX_RETRIES,
    MetaAdsAuthError,
    MetaAdsRateLimitError,
    MetaAdsResumeConfig,
    MetaAdsTokenRefreshError,
    _earliest_supported_since,
    _fetch_integration_row,
    _is_invalid_cursor_error,
    _is_permanent_auth_error,
    _is_timeout_error,
    _is_transient_error,
    _iter_simple_pagination,
    _iter_time_range_pagination,
    _next_smaller_chunk_size,
    _next_smaller_limit,
    _override_limit,
    _raise_meta_api_error,
    _should_shrink_request,
    _strip_access_token,
    get_integration,
    get_schemas as get_meta_ads_schemas,
    list_ad_accounts,
)
from products.warehouse_sources.sources.meta_ads.schemas import BREAKDOWN_STATS_ENDPOINTS, ENDPOINTS, MetaAdsResource
from products.warehouse_sources.sources.meta_ads.source import MetaAdsSource
from products.warehouse_sources.sources.sdk import (
    IncrementalFieldType,
    IntegrationAccount,
    IntegrationAccountListingError,
    IntegrationNotFound,
    ResumableSourceManager,
    UnknownResourceError,
    VersionDeprecation,
)
from products.warehouse_sources.sources.sdk.testing import (
    DriveResult,
    ScriptedResponse,
    SourceDriver,
    always,
    error_message_matches,
    scripted_network,
)


def _mock_response(status: int, body: dict) -> mock.MagicMock:
    response = mock.MagicMock()
    response.status_code = status
    response.json.return_value = body
    response.text = ""
    return response


def _mock_truncated_response() -> mock.MagicMock:
    # Meta occasionally returns HTTP 200 with a truncated JSON body, so `.json()`
    # raises JSONDecodeError even though the status is healthy. requests raises its
    # own JSONDecodeError (subclass of simplejson's, not the stdlib json's, when
    # simplejson is installed), so mirror that here rather than the stdlib type.
    response = mock.MagicMock()
    response.status_code = 200
    response.json.side_effect = RequestsJSONDecodeError("Unterminated string starting at", "{", 98254)
    response.text = '{"data": [{"id": "1"'
    return response


def _mock_response_with_trailing_garbage(status: int, body: dict) -> mock.MagicMock:
    # Meta has been observed appending a second, unrelated error object right after the real
    # one in the same error response body. `.json()` rejects the extra data ("Extra data"
    # JSONDecodeError), even though the leading object is well-formed.
    text = json.dumps(body) + '{"error":{"code":1,"message":"An unknown error occurred","error_subcode":99}}'
    response = mock.MagicMock()
    response.status_code = status
    response.json.side_effect = RequestsJSONDecodeError("Extra data", text, len(json.dumps(body)))
    response.text = text
    return response


def _build_manager(*, can_resume: bool = False, state: MetaAdsResumeConfig | None = None) -> mock.MagicMock:
    manager = mock.MagicMock(spec=ResumableSourceManager)
    manager.can_resume.return_value = can_resume
    manager.load_state.return_value = state
    return manager


class TestStripAccessToken:
    @pytest.mark.parametrize(
        "url,expected",
        [
            (
                "https://graph.facebook.com/v20/next?access_token=secret&cursor=abc",
                "https://graph.facebook.com/v20/next?cursor=abc",
            ),
            (
                "https://graph.facebook.com/v20/next?cursor=abc&access_token=secret",
                "https://graph.facebook.com/v20/next?cursor=abc",
            ),
            (
                "https://graph.facebook.com/v20/next?access_token=secret",
                "https://graph.facebook.com/v20/next",
            ),
            (
                "https://graph.facebook.com/v20/next?cursor=abc",
                "https://graph.facebook.com/v20/next?cursor=abc",
            ),
            (
                "https://graph.facebook.com/v20/next",
                "https://graph.facebook.com/v20/next",
            ),
            (
                # Multiple access_token params (pathological) — all removed.
                "https://example/path?access_token=a&foo=1&access_token=b",
                "https://example/path?foo=1",
            ),
        ],
    )
    def test_strips(self, url: str, expected: str) -> None:
        assert _strip_access_token(url) == expected


class TestSimplePagination:
    def test_fresh_run_fetches_initial_and_saves_next_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = _source_driver(monkeypatch).run(
            MetaAdsResource.Campaigns,
            [
                ScriptedResponse(
                    json={
                        "data": [{"id": "1"}, {"id": "2"}],
                        "paging": {"next": "https://graph.facebook.com/v26.0/next?access_token=stale&cursor=abc"},
                    }
                ),
                ScriptedResponse(json={"data": [{"id": "3"}], "paging": {}}),
            ],
        )

        assert result.raised is None
        assert result.items == [[{"id": "1"}, {"id": "2"}], [{"id": "3"}]]
        assert result.requests[0].path == "/v26.0/act_123/campaigns"
        assert result.requests[0].param("fields") == ",".join(
            get_meta_ads_schemas()[MetaAdsResource.Campaigns].field_names
        )
        assert result.requests[0].param("access_token") == "token"
        # The cursor uses a fresh token once, even when Meta echoes an older one.
        assert result.requests[1].path == "/v26.0/next"
        assert result.requests[1].param("cursor") == "abc"
        assert result.requests[1].query["access_token"] == ("token",)
        assert result.saved_states == [MetaAdsResumeConfig(next_url="https://graph.facebook.com/v26.0/next?cursor=abc")]

    def test_resume_skips_initial_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Saved URL has access_token stripped; we re-inject a fresh one at request time.
        saved_url = "https://graph.facebook.com/v26.0/next?cursor=xyz"
        result = _source_driver(monkeypatch).run(
            MetaAdsResource.Campaigns,
            [ScriptedResponse(json={"data": [{"id": "5"}], "paging": {}})],
            resume_state=MetaAdsResumeConfig(next_url=saved_url),
        )

        assert result.raised is None
        assert result.items == [[{"id": "5"}]]
        assert result.paths == ["/v26.0/next"]
        # access_token is supplied via params (from config), NOT embedded in the saved URL.
        assert result.requests[0].query == {"cursor": ("xyz",), "access_token": ("token",)}
        # No more pages, no save call needed.
        assert result.saved_states == []

    def test_single_page_does_not_save_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = _source_driver(monkeypatch).run(
            MetaAdsResource.Campaigns,
            [ScriptedResponse(json={"data": [{"id": "1"}], "paging": {}})],
        )

        assert result.raised is None
        assert result.items == [[{"id": "1"}]]
        assert result.saved_states == []

    def test_ignores_resume_state_when_time_range_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A time-range-mode state (end_date set) should NOT be consumed by simple pagination.
        stale_state = MetaAdsResumeConfig(
            next_url="https://example/ignored",
            end_date="2026-01-01",
            chunk_since="2025-12-15",
            chunk_size_days=30,
        )

        result = _source_driver(monkeypatch).run(
            MetaAdsResource.Campaigns,
            [ScriptedResponse(json={"data": [], "paging": {}})],
            resume_state=stale_state,
        )

        # Initial request should be the original URL with params, not the stale next_url.
        assert result.raised is None
        assert result.paths == ["/v26.0/act_123/campaigns"]
        assert result.requests[0].param("access_token") == "token"


class TestSimplePaginationLimitFallback:
    INITIAL_URL = "https://graph.facebook.com/v20/act_123/campaigns"
    # Mirrors production params from `meta_ads_source`: a default page limit is always set.
    PARAMS: dict[str, Any] = {"fields": "id,name", "limit": 500, "access_token": "tok"}
    REDUCE_BODY: dict[str, Any] = {
        "error": {"code": 1, "message": "Please reduce the amount of data you're asking for, then retry your request"}
    }

    def test_initial_too_much_data_retries_with_smaller_limit(self) -> None:
        manager = _build_manager()
        responses = [
            # Initial request at the default limit is rejected as too large.
            _mock_response(500, self.REDUCE_BODY),
            # Retry at the next-smaller limit succeeds.
            _mock_response(200, {"data": [{"id": "1"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert batches == [[{"id": "1"}]]
        # First attempt used the default 500 limit.
        assert mock_get.return_value.get.call_args_list[0].args[0] == self.INITIAL_URL
        assert mock_get.return_value.get.call_args_list[0].kwargs["params"]["limit"] == 500
        # Retry re-issues the same initial URL with the limit reduced to the next rung (100).
        assert mock_get.return_value.get.call_args_list[1].args[0] == self.INITIAL_URL
        assert mock_get.return_value.get.call_args_list[1].kwargs["params"]["limit"] == 100

    def test_cursor_too_much_data_retries_with_smaller_limit(self) -> None:
        manager = _build_manager()
        responses = [
            # Page 1 succeeds and hands back a cursor.
            _mock_response(
                200,
                {"data": [{"id": "1"}], "paging": {"next": "https://graph.facebook.com/v20/next?after=p1"}},
            ),
            # The cursor request is rejected as too large at the default limit.
            _mock_response(500, self.REDUCE_BODY),
            # Retry of the SAME cursor at a smaller limit succeeds; no more pages.
            _mock_response(200, {"data": [{"id": "2"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert batches == [[{"id": "1"}], [{"id": "2"}]]
        # Cursor first tried without a limit override (still at the default).
        assert mock_get.return_value.get.call_args_list[1].args[0] == "https://graph.facebook.com/v20/next?after=p1"
        # Retry uses the SAME cursor with the limit reduced to 100.
        assert (
            mock_get.return_value.get.call_args_list[2].args[0]
            == "https://graph.facebook.com/v20/next?after=p1&limit=100"
        )

    def test_exhausting_limit_ladder_raises_retryable_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        attempts = len(PAGE_LIMIT_FALLBACK_SIZES) + SMALLEST_PAGE_LIMIT_MAX_RETRIES
        responses = []
        for _ in range(attempts):
            response = _mock_response(500, self.REDUCE_BODY)
            # The real body carries Meta's "reduce the amount of data" text, which is a
            # non-retryable pattern, so the raised error must not echo it.
            response.text = json.dumps(self.REDUCE_BODY)
            responses.append(response)

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            with pytest.raises(Exception) as exc_info:
                list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert mock_get.return_value.get.call_count == attempts
        error_message = str(exc_info.value)
        assert ENTITY_PAGE_REFUSED_ERROR_MESSAGE in error_message
        source = MetaAdsSource()
        assert not error_message_matches(error_message, source.get_non_retryable_errors())
        assert error_message_matches(error_message, source.get_retryable_errors())

    def test_smallest_limit_recovers_after_backoff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        refusals = len(PAGE_LIMIT_FALLBACK_SIZES) + SMALLEST_PAGE_LIMIT_MAX_RETRIES - 1
        responses = [
            *(_mock_response(500, self.REDUCE_BODY) for _ in range(refusals)),
            _mock_response(200, {"data": [{"id": "1"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert batches == [[{"id": "1"}]]
        assert mock_get.return_value.get.call_args_list[-1].kwargs["params"]["limit"] == PAGE_LIMIT_FALLBACK_SIZES[-1]

    def test_smallest_limit_refusal_drops_refusable_fields_and_reads_them_per_row(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        params = {**self.PARAMS, "fields": "id,name,targeting"}
        get_responses = [
            *(_mock_response(500, self.REDUCE_BODY) for _ in PAGE_LIMIT_FALLBACK_SIZES),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        batch_response = mock.MagicMock()
        batch_response.status_code = 200
        batch_response.json.return_value = [
            {"code": 200, "body": json.dumps({"id": "1", "targeting": {"age_min": 18}})}
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = [batch_response]
            batches = list(
                _iter_simple_pagination(
                    self.INITIAL_URL, params, None, manager, ("targeting",), "https://graph.facebook.com/v20/"
                )
            )

        assert batches == [[{"id": "1", "name": "a", "targeting": {"age_min": 18}}]]
        get_calls = mock_get.return_value.get.call_args_list
        # Every rung of the ladder is tried with the full field list before any field is dropped.
        assert len(get_calls) == len(PAGE_LIMIT_FALLBACK_SIZES) + 1
        assert all(call.kwargs["params"]["fields"] == "id,name,targeting" for call in get_calls[:-1])
        assert get_calls[-1].kwargs["params"]["fields"] == "id,name"
        assert get_calls[-1].kwargs["params"]["limit"] == PAGE_LIMIT_FALLBACK_SIZES[-1]

    def test_smallest_limit_refusal_without_refusable_fields_still_raises_retryable_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        params = {**self.PARAMS, "fields": "id,name,targeting"}
        attempts = len(PAGE_LIMIT_FALLBACK_SIZES) + 1 + SMALLEST_PAGE_LIMIT_MAX_RETRIES
        responses = [_mock_response(500, self.REDUCE_BODY) for _ in range(attempts)]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            with pytest.raises(Exception, match="smallest page size"):
                list(
                    _iter_simple_pagination(
                        self.INITIAL_URL, params, None, manager, ("targeting",), "https://graph.facebook.com/v20/"
                    )
                )

        assert mock_get.return_value.get.call_count == attempts
        mock_get.return_value.post.assert_not_called()

    def test_non_timeout_error_does_not_retry(self) -> None:
        manager = _build_manager()
        # A generic application error outside Meta's documented transient codes (1, 2) — not a
        # too-much-data error either, so neither the limit fallback nor the transient retry apply.
        responses = [_mock_response(500, {"error": {"message": "Something else went wrong", "code": 100}})]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            with pytest.raises(Exception, match="Meta API request failed: 500"):
                list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert mock_get.return_value.get.call_count == 1


class TestSimplePaginationRefusedFields:
    INITIAL_URL = "https://graph.facebook.com/v20/act_123/ads"
    NODE_LOOKUP_URL = "https://graph.facebook.com/v20/"
    PARAMS: dict[str, Any] = {"fields": "id,name,creative", "limit": 500, "access_token": "tok"}
    REFUSED_BODY: dict[str, Any] = {
        "error": {"message": "Invalid parameter", "code": 100, "error_subcode": 2446211, "is_transient": False}
    }

    @staticmethod
    def _batch_response(entries: list[tuple[int, dict]]) -> mock.MagicMock:
        response = mock.MagicMock()
        response.status_code = 200
        response.json.return_value = [{"code": code, "body": json.dumps(sub_body)} for code, sub_body in entries]
        response.text = ""
        return response

    @staticmethod
    def _null_batch_response() -> mock.MagicMock:
        # Meta leaves a subresponse `null` for a subrequest it hadn't gotten back to before the
        # whole batch call ran out of time.
        response = mock.MagicMock()
        response.status_code = 200
        response.json.return_value = [None]
        response.text = ""
        return response

    @pytest.mark.parametrize("subcode", [2446211, 1443048, 1885649])
    def test_refused_row_syncs_without_refusable_fields(self, subcode: int) -> None:
        manager = _build_manager()
        refused_body = {"error": {**self.REFUSED_BODY["error"], "error_subcode": subcode}}
        get_responses = [
            _mock_response(400, refused_body),
            _mock_response(
                200,
                {
                    "data": [{"id": "1", "name": "a"}, {"id": "2", "name": "b"}],
                    "paging": {"next": "https://graph.facebook.com/v20/act_123/ads?fields=id%2Cname&after=p1"},
                },
            ),
            _mock_response(200, {"data": [{"id": "3", "name": "c", "creative": {"id": "c3"}}], "paging": {}}),
        ]
        # Id 1 restores its creative from the batch lookup; id 2 is refused again and is left out.
        batch_response = self._batch_response([(200, {"id": "1", "creative": {"id": "c1"}}), (400, refused_body)])

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = [batch_response]
            batches = list(
                _iter_simple_pagination(
                    self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                )
            )

        assert batches == [
            [{"id": "1", "name": "a", "creative": {"id": "c1"}}, {"id": "2", "name": "b", "creative": None}],
            [{"id": "3", "name": "c", "creative": {"id": "c3"}}],
        ]
        # The restore lookup hits Meta's batch endpoint (`POST` with a `batch` parameter) rather
        # than the deprecated root `?ids=...` multi-id lookup, which Meta rejects on v26.0+.
        post_call = mock_get.return_value.post.call_args_list[0]
        assert post_call.args[0] == self.NODE_LOOKUP_URL
        assert json.loads(post_call.kwargs["data"]["batch"]) == [
            {"method": "GET", "relative_url": "1?fields=creative"},
            {"method": "GET", "relative_url": "2?fields=creative"},
        ]
        get_calls = mock_get.return_value.get.call_args_list
        assert get_calls[1].kwargs["params"]["fields"] == "id,name"
        assert "fields=id%2Cname%2Ccreative" in get_calls[2].args[0]
        saved = manager.save_state.call_args.args[0]
        assert saved.next_url is not None and "fields=id%2Cname%2Ccreative" in saved.next_url

    def test_refused_node_recovers_other_fields_individually(self) -> None:
        manager = _build_manager()
        refused_body = {"error": {**self.REFUSED_BODY["error"], "error_subcode": 1885649}}
        params = {**self.PARAMS, "fields": "id,name,targeting,promoted_object,daily_budget"}
        get_responses = [
            _mock_response(400, refused_body),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        # The combined lookup is refused for id 1 because one of its three fields (daily_budget) is
        # missing. Retrying each field on its own recovers targeting and promoted_object; only
        # daily_budget, the field Meta actually refuses, stays blank.
        batch_responses = [
            self._batch_response([(400, refused_body)]),
            self._batch_response([(200, {"id": "1", "targeting": {"age_min": 18}})]),
            self._batch_response([(200, {"id": "1", "promoted_object": {"pixel_id": "px1"}})]),
            self._batch_response([(400, refused_body)]),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            batches = list(
                _iter_simple_pagination(
                    self.INITIAL_URL,
                    params,
                    None,
                    manager,
                    ("targeting", "promoted_object", "daily_budget"),
                    self.NODE_LOOKUP_URL,
                )
            )

        assert batches == [
            [
                {
                    "id": "1",
                    "name": "a",
                    "targeting": {"age_min": 18},
                    "promoted_object": {"pixel_id": "px1"},
                    "daily_budget": None,
                }
            ]
        ]
        assert mock_get.return_value.post.call_count == 4

    def test_batch_lookup_error_other_than_refusal_raises(self) -> None:
        manager = _build_manager()
        other_error_body = {"error": {"message": "Something else went wrong", "code": 100}}
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        batch_response = self._batch_response([(500, other_error_body)])

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = [batch_response]
            with pytest.raises(Exception, match="node lookup error"):
                list(
                    _iter_simple_pagination(
                        self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                    )
                )

    @pytest.mark.parametrize(
        "batch_body,expected_message",
        [
            (
                {"error": {"message": "Error validating access token", "type": "OAuthException", "code": 190}},
                META_AUTH_ERROR_MESSAGE,
            ),
            ({"error": {"message": "Something else went wrong", "code": 100}}, "Meta API request failed: 200"),
            (["not a subresponse"], "Meta API request failed: 200"),
        ],
    )
    def test_batch_lookup_body_that_is_not_a_subresponse_list_raises_meta_error(
        self, batch_body: Any, expected_message: str
    ) -> None:
        manager = _build_manager()
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = [_mock_response(200, batch_body)]
            with pytest.raises(Exception, match=re.escape(expected_message)):
                list(
                    _iter_simple_pagination(
                        self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                    )
                )

    def test_batch_subresponse_transient_error_retries_whole_batch(self, monkeypatch) -> None:
        # Meta can abort a single batch subrequest on its own, even though the overall batch call
        # returns 200 — code 960, "Request aborted. This could happen if a dependent request failed
        # or the entire request timed out." Our subrequests have no dependency on one another, so
        # this is the batch nearing a timeout rather than the lookup itself being invalid.
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        aborted_body = {"error": {"message": "Request aborted.", "code": 960, "fbtrace_id": "abc123"}}
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        batch_responses = [
            self._batch_response([(500, aborted_body)]),
            self._batch_response([(200, {"id": "1", "creative": {"id": "c1"}})]),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            batches = list(
                _iter_simple_pagination(
                    self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                )
            )

        assert batches == [[{"id": "1", "name": "a", "creative": {"id": "c1"}}]]
        assert mock_get.return_value.post.call_count == 2

    def test_persistent_batch_subresponse_transient_error_raises_after_bounded_attempts(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        aborted_body = {"error": {"message": "Request aborted.", "code": 960, "fbtrace_id": "abc123"}}
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        batch_responses = [
            self._batch_response([(500, aborted_body)]) for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            # Still surfaces the raw failure, so it stays retryable at the Temporal layer.
            with pytest.raises(Exception, match="node lookup error"):
                list(
                    _iter_simple_pagination(
                        self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                    )
                )

        assert mock_get.return_value.post.call_count == META_TRANSIENT_ERROR_MAX_ATTEMPTS

    UNKNOWN_ERROR_BODY: dict[str, Any] = {
        "error": {
            "message": "An unknown error occurred",
            "type": "OAuthException",
            "code": 1,
            "error_subcode": 99,
            "is_transient": False,
            "fbtrace_id": "abc123",
        }
    }

    def test_persistent_unknown_error_skips_node_after_bounded_attempts(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}, {"id": "2", "name": "b"}], "paging": {}}),
        ]
        batch_responses = [
            self._batch_response([(200, {"id": "1", "creative": {"id": "c1"}}), (500, self.UNKNOWN_ERROR_BODY)])
            for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            batches = list(
                _iter_simple_pagination(
                    self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                )
            )

        assert batches == [
            [{"id": "1", "name": "a", "creative": {"id": "c1"}}, {"id": "2", "name": "b", "creative": None}]
        ]
        assert mock_get.return_value.post.call_count == META_TRANSIENT_ERROR_MAX_ATTEMPTS

    def test_unknown_error_that_clears_on_retry_keeps_node_fields(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        batch_responses = [
            self._batch_response([(500, self.UNKNOWN_ERROR_BODY)]),
            self._batch_response([(200, {"id": "1", "creative": {"id": "c1"}})]),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            batches = list(
                _iter_simple_pagination(
                    self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                )
            )

        assert batches == [[{"id": "1", "name": "a", "creative": {"id": "c1"}}]]
        assert mock_get.return_value.post.call_count == 2

    def test_persistent_unknown_error_on_combined_lookup_recovers_fields_individually(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        refused_body = {"error": {**self.REFUSED_BODY["error"], "error_subcode": 1885649}}
        params = {**self.PARAMS, "fields": "id,name,targeting,daily_budget"}
        get_responses = [
            _mock_response(400, refused_body),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        # The combined lookup fails with the unknown error on every attempt. Each field is then read
        # on its own: targeting comes back, and daily_budget keeps failing and stays blank.
        batch_responses = [
            *(self._batch_response([(500, self.UNKNOWN_ERROR_BODY)]) for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)),
            self._batch_response([(200, {"id": "1", "targeting": {"age_min": 18}})]),
            *(self._batch_response([(500, self.UNKNOWN_ERROR_BODY)]) for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            batches = list(
                _iter_simple_pagination(
                    self.INITIAL_URL, params, None, manager, ("targeting", "daily_budget"), self.NODE_LOOKUP_URL
                )
            )

        assert batches == [[{"id": "1", "name": "a", "targeting": {"age_min": 18}, "daily_budget": None}]]
        assert mock_get.return_value.post.call_count == 2 * META_TRANSIENT_ERROR_MAX_ATTEMPTS + 1

    @pytest.mark.parametrize(
        "error",
        [
            {"message": "An unknown error occurred", "code": 1},
            {"message": "An unknown error occurred", "code": 1, "error_subcode": 1234},
            {"message": "Service temporarily unavailable", "code": 2, "error_subcode": 99},
        ],
        ids=["code_1_without_subcode", "code_1_other_subcode", "code_2_subcode_99"],
    )
    def test_persistent_transient_error_other_than_unknown_error_raises(self, monkeypatch, error: dict) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        batch_responses = [
            self._batch_response([(500, {"error": error})]) for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            with pytest.raises(Exception, match="node lookup error"):
                list(
                    _iter_simple_pagination(
                        self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                    )
                )

        assert mock_get.return_value.post.call_count == META_TRANSIENT_ERROR_MAX_ATTEMPTS

    def test_batch_null_subresponse_retries_then_succeeds(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        batch_responses = [
            self._null_batch_response(),
            self._batch_response([(200, {"id": "1", "creative": {"id": "c1"}})]),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            batches = list(
                _iter_simple_pagination(
                    self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                )
            )

        assert batches == [[{"id": "1", "name": "a", "creative": {"id": "c1"}}]]
        assert mock_get.return_value.post.call_count == 2

    def test_persistent_batch_null_subresponse_raises_after_bounded_attempts(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": [{"id": "1", "name": "a"}], "paging": {}}),
        ]
        batch_responses = [self._null_batch_response() for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            with pytest.raises(Exception, match="node lookup error"):
                list(
                    _iter_simple_pagination(
                        self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                    )
                )

        assert mock_get.return_value.post.call_count == META_TRANSIENT_ERROR_MAX_ATTEMPTS

    def test_restore_lookup_chunks_at_batch_limit(self) -> None:
        # Meta's batch endpoint accepts at most META_BATCH_MAX_SUBREQUESTS (50) subrequests per
        # call, so restoring fields for more ids than that must split across multiple POSTs.
        manager = _build_manager()
        row_count = 51
        rows = [{"id": str(i), "name": f"ad{i}"} for i in range(row_count)]
        get_responses = [
            _mock_response(400, self.REFUSED_BODY),
            _mock_response(200, {"data": rows, "paging": {}}),
        ]
        batch_responses = [
            self._batch_response([(200, {"id": str(i), "creative": {"id": f"c{i}"}}) for i in range(50)]),
            self._batch_response([(200, {"id": "50", "creative": {"id": "c50"}})]),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = get_responses
            mock_get.return_value.post.side_effect = batch_responses
            batches = list(
                _iter_simple_pagination(
                    self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                )
            )

        assert len(batches[0]) == row_count
        assert all(row["creative"] == {"id": f"c{row['id']}"} for row in batches[0])
        assert mock_get.return_value.post.call_count == 2

    def test_refusal_without_refusable_fields_raises(self) -> None:
        manager = _build_manager()
        responses = [_mock_response(400, self.REFUSED_BODY), _mock_response(400, self.REFUSED_BODY)]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            with pytest.raises(Exception, match="Meta API request failed: 400"):
                list(
                    _iter_simple_pagination(
                        self.INITIAL_URL, self.PARAMS, None, manager, ("creative",), self.NODE_LOOKUP_URL
                    )
                )

        assert mock_get.return_value.get.call_count == 2


class TestSimplePaginationMalformedJson:
    INITIAL_URL = "https://graph.facebook.com/v20/act_123/campaigns"
    PARAMS: dict[str, Any] = {"fields": "id,name", "limit": 500, "access_token": "tok"}

    def test_initial_truncated_body_reissues_same_request(self) -> None:
        manager = _build_manager()
        responses = [
            # Initial request comes back 200 but with a truncated JSON body.
            _mock_truncated_response(),
            # Re-issuing the same request returns a complete body.
            _mock_response(200, {"data": [{"id": "1"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert batches == [[{"id": "1"}]]
        # Re-issue targets the same initial URL (no rows were yielded before the retry).
        assert mock_get.return_value.get.call_count == 2
        assert mock_get.return_value.get.call_args_list[1].args[0] == self.INITIAL_URL

    def test_cursor_truncated_body_reissues_same_cursor(self) -> None:
        manager = _build_manager()
        responses = [
            _mock_response(
                200,
                {"data": [{"id": "1"}], "paging": {"next": "https://graph.facebook.com/v20/next?after=p1"}},
            ),
            # The cursor page returns a truncated body, then succeeds on re-issue.
            _mock_truncated_response(),
            _mock_response(200, {"data": [{"id": "2"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        # The already-yielded first page is not re-emitted; the cursor is re-fetched.
        assert batches == [[{"id": "1"}], [{"id": "2"}]]
        assert mock_get.return_value.get.call_args_list[1].args[0] == "https://graph.facebook.com/v20/next?after=p1"
        assert mock_get.return_value.get.call_args_list[2].args[0] == "https://graph.facebook.com/v20/next?after=p1"

    def test_persistently_truncated_body_raises(self) -> None:
        manager = _build_manager()
        responses = [_mock_truncated_response() for _ in range(MALFORMED_JSON_MAX_ATTEMPTS)]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            with pytest.raises(RequestsJSONDecodeError):
                list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        # Bounded: one attempt per allowed try, then it gives up (stays retryable upstream).
        assert mock_get.return_value.get.call_count == MALFORMED_JSON_MAX_ATTEMPTS


class TestIsTransientError:
    @pytest.mark.parametrize(
        "body,expected",
        [
            ({"error": {"is_transient": True, "code": 2}}, True),
            # Meta doesn't always set `is_transient` for code 2 ("API Service") or code 1 ("API
            # Unknown") — both are documented as momentary backend blips regardless of the flag,
            # so the code alone must classify these as transient.
            ({"error": {"code": 2}}, True),
            ({"error": {"code": 1}}, True),
            ({"error": {"is_transient": False, "code": 2}}, True),
            ({"error": {"code": 190}}, False),
            ({"data": []}, False),
        ],
    )
    def test_reads_transient_flag_or_code(self, body: dict, expected: bool) -> None:
        assert _is_transient_error(_mock_response(500, body)) is expected

    def test_non_json_5xx_body_is_transient(self) -> None:
        # A proxy/gateway can return a 5xx with no parseable body at all (an empty response, or
        # a non-JSON error page); the flag check must not crash on it, and a bare server-side
        # failure with no diagnostic body is itself the signature of a momentary blip.
        response = mock.MagicMock()
        response.status_code = 500
        response.json.side_effect = RequestsJSONDecodeError("Expecting value", "<html>", 0)
        assert _is_transient_error(response) is True

    def test_non_json_4xx_body_is_not_transient(self) -> None:
        # A 4xx more likely reflects a bad request of ours than a backend blip, so an
        # unparseable body there must not be swept into the transient-retry path.
        response = mock.MagicMock()
        response.status_code = 400
        response.json.side_effect = RequestsJSONDecodeError("Expecting value", "<html>", 0)
        assert _is_transient_error(response) is False

    def test_trailing_garbage_after_body_still_reads_leading_error(self) -> None:
        # Real-world shape: Meta returns a well-formed error object followed by a second,
        # unrelated one in the same body. `response.json()` rejects the extra data outright,
        # which must not make an otherwise-classifiable transient error read as unclassifiable.
        response = _mock_response_with_trailing_garbage(
            400, {"error": {"message": "Service temporarily unavailable", "code": 2, "is_transient": False}}
        )
        assert _is_transient_error(response) is True


class TestNonIntErrorSubcode:
    def test_list_valued_subcode_does_not_crash_timeout_check(self) -> None:
        # error_subcode is not contractually typed; a list value would raise TypeError on
        # set-membership (`in`) if tested unguarded, aborting classification entirely.
        body = {"error": {"error_subcode": [1504018], "message": "timeout"}}
        assert _is_timeout_error(_mock_response(500, body)) is False

    def test_list_valued_subcode_does_not_crash_shrink_check(self) -> None:
        body = {"error": {"error_subcode": [1504044], "code": 2}}
        assert _should_shrink_request(_mock_response(400, body)) is False


class TestTransientErrorRetry:
    INITIAL_URL = "https://graph.facebook.com/v20/act_123/campaigns"
    PARAMS: dict[str, Any] = {"fields": "id,name", "limit": 500, "access_token": "tok"}
    # Meta's own body for a self-recovering server hiccup: 500, code 2, is_transient true.
    TRANSIENT_BODY: dict[str, Any] = {
        "error": {
            "message": "An unexpected error has occurred. Please retry your request later.",
            "type": "OAuthException",
            "is_transient": True,
            "code": 2,
        }
    }

    def test_transient_error_reissues_same_request_then_succeeds(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        responses = [
            _mock_response(500, self.TRANSIENT_BODY),
            _mock_response(200, {"data": [{"id": "1"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert batches == [[{"id": "1"}]]
        assert mock_get.return_value.get.call_count == 2
        # Retry re-issues the SAME request at the SAME limit — a transient blip is not a
        # too-much-data timeout, so the page limit is left untouched.
        assert mock_get.return_value.get.call_args_list[1].args[0] == self.INITIAL_URL
        assert mock_get.return_value.get.call_args_list[1].kwargs["params"]["limit"] == 500

    def test_persistent_transient_error_raises_after_bounded_attempts(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        responses = [_mock_response(500, self.TRANSIENT_BODY) for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            # Still surfaces the raw failure, tagged retryable, so it stays retryable at the
            # Temporal layer without also re-tracking as a bug (see MetaAdsSource.get_retryable_errors).
            with pytest.raises(Exception, match=r"Meta API request failed \(retryable\): 500"):
                list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert mock_get.return_value.get.call_count == META_TRANSIENT_ERROR_MAX_ATTEMPTS

    def test_transient_error_without_is_transient_flag_still_retries(self, monkeypatch) -> None:
        # Real-world Meta responses have been observed sending code 2 "Service temporarily
        # unavailable" without `is_transient` set true — the documented code alone must still
        # trigger the in-process retry, not just the flag.
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        responses = [
            _mock_response(500, {"error": {"message": "Service temporarily unavailable", "code": 2}}),
            _mock_response(200, {"data": [{"id": "1"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert batches == [[{"id": "1"}]]
        assert mock_get.return_value.get.call_count == 2


class TestNetworkTransientRetry:
    INITIAL_URL = "https://graph.facebook.com/v20/act_123/campaigns"
    PARAMS: dict[str, Any] = {"fields": "id,name", "limit": 500, "access_token": "tok"}

    def test_connection_reset_reissues_same_request_then_succeeds(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        responses = [
            ChunkedEncodingError("Connection broken: ConnectionResetError(104, 'Connection reset by peer')"),
            _mock_response(200, {"data": [{"id": "1"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert batches == [[{"id": "1"}]]
        assert mock_get.return_value.get.call_count == 2

    def test_persistent_connection_reset_raises_after_bounded_attempts(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        responses = [ChunkedEncodingError("Connection broken") for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            # Still surfaces the raw failure so it stays retryable at the Temporal layer.
            with pytest.raises(ChunkedEncodingError):
                list(_iter_simple_pagination(self.INITIAL_URL, self.PARAMS, None, manager))

        assert mock_get.return_value.get.call_count == META_TRANSIENT_ERROR_MAX_ATTEMPTS


class TestTimeRangePagination:
    URL = "https://graph.facebook.com/v20/act_1/insights"
    PARAMS: dict[str, Any] = {"fields": "ad_id", "limit": 500, "level": "ad", "access_token": "tok"}

    def test_fresh_run_saves_chunk_state_after_first_page(self) -> None:
        manager = _build_manager()
        # One 1-day window (since == until), one page with a paging.next, then done.
        responses = [
            _mock_response(
                200,
                {
                    "data": [{"ad_id": "a"}],
                    "paging": {"next": "https://graph.facebook.com/v20/act_1/insights?access_token=tok&after=abc"},
                },
            ),
            _mock_response(200, {"data": [{"ad_id": "b"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL,
                    self.PARAMS,
                    {"since": "2026-04-21", "until": "2026-04-21"},
                    None,
                    manager,
                )
            )

        assert batches == [[{"ad_id": "a"}], [{"ad_id": "b"}]]
        # Two saves: mid-chunk next_url, then the chunk-boundary (past end_date) save.
        assert manager.save_state.call_count == 2
        mid_chunk: MetaAdsResumeConfig = manager.save_state.call_args_list[0].args[0]
        assert mid_chunk.end_date == "2026-04-21"
        assert mid_chunk.chunk_since == "2026-04-21"
        assert mid_chunk.chunk_size_days == 30
        # Saved URL has access_token stripped.
        assert mid_chunk.chunk_next_url == "https://graph.facebook.com/v20/act_1/insights?after=abc"

        final: MetaAdsResumeConfig = manager.save_state.call_args_list[1].args[0]
        assert final.chunk_since == "2026-04-22"
        assert final.chunk_next_url is None

        # Second request uses the stripped URL plus access_token via params (no duplicate token).
        assert (
            mock_get.return_value.get.call_args_list[1].args[0]
            == "https://graph.facebook.com/v20/act_1/insights?after=abc&limit=500"
        )
        assert mock_get.return_value.get.call_args_list[1].kwargs["params"] == {"access_token": "tok"}

    def test_fresh_run_saves_chunk_boundary_between_chunks(self) -> None:
        manager = _build_manager()
        # Two 30-day chunks back to back, each with one page.
        responses = [
            _mock_response(200, {"data": [{"ad_id": "a"}], "paging": {}}),
            _mock_response(200, {"data": [{"ad_id": "b"}], "paging": {}}),
        ]

        with mock.patch(
            "products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session"
        ) as _mock_session_factory:
            _mock_session_factory.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL,
                    self.PARAMS,
                    {"since": "2026-03-01", "until": "2026-04-29"},
                    None,
                    manager,
                )
            )

        assert batches == [[{"ad_id": "a"}], [{"ad_id": "b"}]]
        # After chunk 1 we save pointing at chunk 2; after chunk 2 we save the past-end cursor.
        assert manager.save_state.call_count == 2
        first: MetaAdsResumeConfig = manager.save_state.call_args_list[0].args[0]
        assert first.end_date == "2026-04-29"
        assert first.chunk_since == "2026-03-31"  # chunk 1 covered 2026-03-01..2026-03-30 (30 days)
        assert first.chunk_size_days == 30
        assert first.chunk_next_url is None

        final: MetaAdsResumeConfig = manager.save_state.call_args_list[1].args[0]
        assert final.chunk_since == "2026-04-30"  # one past end_date
        assert final.chunk_next_url is None

    def test_past_end_date_chunk_saved_after_final_chunk(self) -> None:
        """After the final chunk completes, we must save a chunk-boundary cursor
        with ``chunk_since > end_date`` — otherwise a stale mid-chunk next_url
        from an earlier iteration (or no state at all) could cause a resume to
        re-process pages that were already yielded."""
        manager = _build_manager()
        responses = [_mock_response(200, {"data": [{"ad_id": "only"}], "paging": {}})]

        with mock.patch(
            "products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session"
        ) as _mock_session_factory:
            _mock_session_factory.return_value.get.side_effect = responses
            list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-04-21", "until": "2026-04-21"}, None, manager
                )
            )

        assert manager.save_state.call_count == 1
        saved: MetaAdsResumeConfig = manager.save_state.call_args_list[0].args[0]
        assert saved.chunk_since == "2026-04-22"
        assert saved.chunk_next_url is None

    def test_resume_past_end_date_cursor_is_noop(self) -> None:
        """If resume state already says ``chunk_since > end_date``, the generator
        must finish without issuing any HTTP request (the sync already ran to
        completion before the crash)."""
        state = MetaAdsResumeConfig(
            end_date="2026-04-21",
            chunk_since="2026-04-22",
            chunk_size_days=30,
            chunk_next_url=None,
        )
        manager = _build_manager(can_resume=True, state=state)

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            batches = list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-04-10", "until": "2026-04-21"}, state, manager
                )
            )

        assert batches == []
        mock_get.assert_not_called()

    def test_resume_mid_chunk_skips_initial_request(self) -> None:
        saved_next = "https://graph.facebook.com/v20/act_1/insights?after=xyz"
        # End date matches the end of the resumed chunk so no further chunks are fetched.
        state = MetaAdsResumeConfig(
            end_date="2026-04-16",
            chunk_since="2026-04-10",
            chunk_size_days=7,
            chunk_next_url=saved_next,
        )
        manager = _build_manager(can_resume=True, state=state)

        responses = [_mock_response(200, {"data": [{"ad_id": "c"}], "paging": {}})]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-01-01", "until": "2026-04-16"}, state, manager
                )
            )

        assert batches == [[{"ad_id": "c"}]]
        # Two requests: the resumed mid-chunk URL, then nothing more to fetch within this chunk.
        # (There is a final "past end_date" save_state, but no additional HTTP call is made.)
        assert mock_get.return_value.get.call_count == 1
        assert mock_get.return_value.get.call_args_list[0].args[0] == saved_next + "&limit=500"
        # access_token is injected fresh — never served from the saved URL.
        assert mock_get.return_value.get.call_args_list[0].kwargs["params"] == {"access_token": "tok"}

    def test_resume_at_chunk_boundary_issues_fresh_initial_request(self) -> None:
        state = MetaAdsResumeConfig(
            end_date="2026-04-21",
            chunk_since="2026-04-10",
            chunk_size_days=7,
            chunk_next_url=None,
        )
        manager = _build_manager(can_resume=True, state=state)

        responses = [
            _mock_response(200, {"data": [{"ad_id": "d"}], "paging": {}}),
            _mock_response(200, {"data": [], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-01-01", "until": "2026-04-21"}, state, manager
                )
            )

        # First request must be a fresh initial with params embedding the chunk time_range.
        first_call = mock_get.return_value.get.call_args_list[0]
        assert first_call.args[0] == self.URL
        sent_params = first_call.kwargs["params"]
        assert sent_params["access_token"] == "tok"
        # time_range should be JSON-encoded and cover 2026-04-10..2026-04-16 (7 days).
        tr = json.loads(sent_params["time_range"])
        assert tr == {"since": "2026-04-10", "until": "2026-04-16"}

    def test_empty_chunk_still_iterates_to_next(self) -> None:
        manager = _build_manager()
        responses = [
            _mock_response(200, {"data": [], "paging": {}}),
            _mock_response(200, {"data": [{"ad_id": "x"}], "paging": {}}),
        ]

        with mock.patch(
            "products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session"
        ) as _mock_session_factory:
            _mock_session_factory.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL,
                    self.PARAMS,
                    {"since": "2026-03-01", "until": "2026-04-29"},
                    None,
                    manager,
                )
            )

        assert batches == [[], [{"ad_id": "x"}]]

    def test_timeout_fallback_shrinks_chunk_size(self) -> None:
        manager = _build_manager()
        timeout_body = {"error": {"error_subcode": 1504018, "message": "timeout"}}
        # 30-day chunk times out, then 7-day chunks succeed.
        # 2026-03-01..2026-03-30 is one 30-day attempt that fails.
        # After fallback: 7-day chunks: 03-01..03-07, 03-08..03-14, 03-15..03-21, 03-22..03-28, 03-29..03-30.
        responses = [
            _mock_response(500, timeout_body),
            _mock_response(200, {"data": [{"ad_id": "1"}], "paging": {}}),
            _mock_response(200, {"data": [{"ad_id": "2"}], "paging": {}}),
            _mock_response(200, {"data": [{"ad_id": "3"}], "paging": {}}),
            _mock_response(200, {"data": [{"ad_id": "4"}], "paging": {}}),
            _mock_response(200, {"data": [{"ad_id": "5"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-03-01", "until": "2026-03-30"}, None, manager
                )
            )

        assert [b[0]["ad_id"] for b in batches] == ["1", "2", "3", "4", "5"]
        # Subsequent saves should all record chunk_size_days=7.
        for call in manager.save_state.call_args_list:
            saved: MetaAdsResumeConfig = call.args[0]
            assert saved.chunk_size_days == 7
        # The first successful request was for a 7-day chunk.
        tr = json.loads(mock_get.return_value.get.call_args_list[1].kwargs["params"]["time_range"])
        assert tr == {"since": "2026-03-01", "until": "2026-03-07"}

    def test_inconsistent_multi_day_chunk_is_reread_one_day_at_a_time(self) -> None:
        manager = _build_manager()
        zeroed = {"campaign_id": "c", "date_start": "2026-03-01", "impressions": "0", "spend": "0", "cpm": "3.1"}
        day_one = {"campaign_id": "c", "date_start": "2026-03-01", "impressions": "3000", "spend": "9.3", "cpm": "3.1"}
        no_delivery = {"campaign_id": "c", "date_start": "2026-03-02", "impressions": "0", "spend": "0"}

        with scripted_network(
            [
                ScriptedResponse(json={"data": [zeroed, no_delivery], "paging": {}}),
                ScriptedResponse(json={"data": [day_one], "paging": {}}),
                ScriptedResponse(json={"data": [no_delivery], "paging": {}}),
            ]
        ) as network:
            batches = list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-03-01", "until": "2026-03-02"}, None, manager
                )
            )

        assert batches == [[day_one], [no_delivery]]
        assert [json.loads(request.param("time_range") or "") for request in network.requests_log] == [
            {"since": "2026-03-01", "until": "2026-03-02"},
            {"since": "2026-03-01", "until": "2026-03-01"},
            {"since": "2026-03-02", "until": "2026-03-02"},
        ]
        restart_save: MetaAdsResumeConfig = manager.save_state.call_args_list[0].args[0]
        assert (restart_save.chunk_since, restart_save.chunk_size_days) == ("2026-03-01", 1)

    def test_inconsistent_single_day_chunk_raises_instead_of_yielding(self) -> None:
        zeroed = {"campaign_id": "c", "date_start": "2026-03-01", "impressions": "0", "spend": "0", "ctr": "0.09"}

        with scripted_network([ScriptedResponse(json={"data": [zeroed], "paging": {}})]):
            gen = _iter_time_range_pagination(
                self.URL, self.PARAMS, {"since": "2026-03-01", "until": "2026-03-01"}, None, _build_manager()
            )
            with pytest.raises(Exception, match=INCONSISTENT_INSIGHTS_ERROR_MESSAGE):
                next(gen)

    def test_heavy_query_subcode_retries_unchanged_then_shrinks_chunk(self, monkeypatch) -> None:
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        # Production shape: labeled code 2, so it retries unchanged before shrinking.
        heavy_body = {
            "error": {
                "message": "Service temporarily unavailable",
                "type": "OAuthException",
                "is_transient": False,
                "code": 2,
                "error_subcode": 1504044,
            }
        }
        responses = [_mock_response(400, heavy_body) for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)] + [
            _mock_response(200, {"data": [{"ad_id": str(i)}], "paging": {}}) for i in range(1, 6)
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL,
                    self.PARAMS,
                    {"since": "2026-03-01", "until": "2026-03-30"},
                    None,
                    manager,
                )
            )

        assert [b[0]["ad_id"] for b in batches] == ["1", "2", "3", "4", "5"]
        calls = mock_get.return_value.get.call_args_list
        for call in calls[:META_TRANSIENT_ERROR_MAX_ATTEMPTS]:
            assert json.loads(call.kwargs["params"]["time_range"]) == {"since": "2026-03-01", "until": "2026-03-30"}
        assert json.loads(calls[META_TRANSIENT_ERROR_MAX_ATTEMPTS].kwargs["params"]["time_range"]) == {
            "since": "2026-03-01",
            "until": "2026-03-07",
        }

    def test_heavy_query_subcode_with_trailing_garbage_retries_then_shrinks_chunk(self, monkeypatch) -> None:
        # Same production shape as test_heavy_query_subcode_retries_unchanged_then_shrinks_chunk,
        # but Meta appended a second, unrelated error object after the real one in the body. That
        # extra data must not stop the request from retrying and shrinking like the clean case —
        # without the fix this raised an unclassified, non-retrying exception on the first attempt.
        monkeypatch.setattr(meta_ads_module, "_backoff_sleep", lambda attempt: None)
        manager = _build_manager()
        heavy_body = {
            "error": {
                "message": "Service temporarily unavailable",
                "type": "OAuthException",
                "is_transient": False,
                "code": 2,
                "error_subcode": 1504044,
            }
        }
        responses = [
            _mock_response_with_trailing_garbage(400, heavy_body) for _ in range(META_TRANSIENT_ERROR_MAX_ATTEMPTS)
        ] + [_mock_response(200, {"data": [{"ad_id": str(i)}], "paging": {}}) for i in range(1, 6)]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL,
                    self.PARAMS,
                    {"since": "2026-03-01", "until": "2026-03-30"},
                    None,
                    manager,
                )
            )

        assert [b[0]["ad_id"] for b in batches] == ["1", "2", "3", "4", "5"]
        calls = mock_get.return_value.get.call_args_list
        assert json.loads(calls[META_TRANSIENT_ERROR_MAX_ATTEMPTS].kwargs["params"]["time_range"]) == {
            "since": "2026-03-01",
            "until": "2026-03-07",
        }

    def test_exhausting_both_ladders_on_initial_chunk_raises_non_retryable(self) -> None:
        manager = _build_manager()
        timeout_body = {"error": {"error_subcode": 1504018, "message": "timeout"}}
        # Three chunk rungs, then two page-limit rungs once the chunk hits one day.
        responses = [_mock_response(500, timeout_body) for _ in range(5)]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            with pytest.raises(Exception, match=SHRINK_EXHAUSTED_ERROR_MESSAGE):
                list(
                    _iter_time_range_pagination(
                        self.URL,
                        self.PARAMS,
                        {"since": "2026-03-01", "until": "2026-03-30"},
                        None,
                        manager,
                    )
                )

        limits = [call.kwargs["params"]["limit"] for call in mock_get.return_value.get.call_args_list]
        assert limits == [500, 500, 500, 100, 50]


class TestOverrideLimit:
    @pytest.mark.parametrize(
        "url,limit,expected",
        [
            (
                "https://graph.facebook.com/v20/x?after=abc",
                100,
                "https://graph.facebook.com/v20/x?after=abc&limit=100",
            ),
            (
                # Existing limit is replaced (not duplicated).
                "https://graph.facebook.com/v20/x?after=abc&limit=500",
                50,
                "https://graph.facebook.com/v20/x?after=abc&limit=50",
            ),
            (
                "https://graph.facebook.com/v20/x?limit=500&after=abc",
                100,
                "https://graph.facebook.com/v20/x?after=abc&limit=100",
            ),
            (
                "https://graph.facebook.com/v20/x",
                100,
                "https://graph.facebook.com/v20/x?limit=100",
            ),
        ],
    )
    def test_overrides(self, url: str, limit: int, expected: str) -> None:
        assert _override_limit(url, limit) == expected


class TestNextSmallerLimit:
    @pytest.mark.parametrize(
        "current,expected",
        [
            (500, 100),
            (100, 50),
            # Smallest rung — no further fallback available.
            (50, None),
            # Non-standard limit between rungs picks the largest rung below it.
            (250, 100),
            # Non-standard limit below the smallest rung — exhausted.
            (10, None),
            # Non-standard limit above the largest rung steps down to the largest rung.
            (1000, 500),
        ],
    )
    def test_step(self, current: int, expected: int | None) -> None:
        assert _next_smaller_limit(current) == expected


class TestNextSmallerChunkSize:
    @pytest.mark.parametrize(
        "current,expected",
        [
            (30, 7),
            (7, 1),
            # Smallest rung, so no further fallback is available.
            (1, None),
            # A resumed sync can carry a size between rungs; it picks the largest below it.
            (14, 7),
            # A resumed size above the largest rung steps down to that rung.
            (60, 30),
        ],
    )
    def test_step(self, current: int, expected: int | None) -> None:
        assert _next_smaller_chunk_size(current) == expected


class TestMidChunkLimitFallback:
    URL = "https://graph.facebook.com/v20/act_1/insights"
    PARAMS: dict[str, Any] = {"fields": "ad_id", "limit": 500, "level": "ad", "access_token": "tok"}

    def test_mid_chunk_timeout_retries_with_smaller_limit_and_persists(self) -> None:
        manager = _build_manager()
        timeout_body = {"error": {"error_subcode": 1504018, "message": "timeout"}}
        responses = [
            # Initial chunk request returns page 1 + a cursor.
            _mock_response(
                200,
                {
                    "data": [{"ad_id": "1"}],
                    "paging": {"next": "https://graph.facebook.com/v20/act_1/insights?after=p1"},
                },
            ),
            # Cursor request times out at the default limit.
            _mock_response(500, timeout_body),
            # Retry with smaller limit succeeds.
            _mock_response(200, {"data": [{"ad_id": "2"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL,
                    self.PARAMS,
                    {"since": "2026-04-21", "until": "2026-04-21"},
                    None,
                    manager,
                )
            )

        assert batches == [[{"ad_id": "1"}], [{"ad_id": "2"}]]

        # Initial request used the default 500 limit.
        first_params = mock_get.return_value.get.call_args_list[0].kwargs["params"]
        assert first_params["limit"] == 500
        # Second request (the timeout one) used limit=500 on the cursor URL.
        assert (
            mock_get.return_value.get.call_args_list[1].args[0]
            == "https://graph.facebook.com/v20/act_1/insights?after=p1&limit=500"
        )
        # Retry uses the SAME cursor with limit reduced to the next rung (100).
        assert (
            mock_get.return_value.get.call_args_list[2].args[0]
            == "https://graph.facebook.com/v20/act_1/insights?after=p1&limit=100"
        )

        # The mid-chunk save (before the cursor request) recorded chunk_limit=None
        # because the limit hadn't been shrunk yet at save time.
        mid_chunk: MetaAdsResumeConfig = manager.save_state.call_args_list[0].args[0]
        assert mid_chunk.chunk_next_url == "https://graph.facebook.com/v20/act_1/insights?after=p1"
        assert mid_chunk.chunk_limit is None

        # After retry succeeds and the chunk completes, the chunk-boundary save
        # records the reduced limit (100) so future resumes inherit it.
        final: MetaAdsResumeConfig = manager.save_state.call_args_list[-1].args[0]
        assert final.chunk_limit == 100
        assert final.chunk_next_url is None

    def test_resume_honors_chunk_limit_for_mid_chunk_url(self) -> None:
        saved_cursor = "https://graph.facebook.com/v20/act_1/insights?after=resume"
        state = MetaAdsResumeConfig(
            end_date="2026-04-21",
            chunk_since="2026-04-21",
            chunk_size_days=1,
            chunk_next_url=saved_cursor,
            chunk_limit=50,
        )
        manager = _build_manager(can_resume=True, state=state)
        responses = [_mock_response(200, {"data": [{"ad_id": "x"}], "paging": {}})]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-04-21", "until": "2026-04-21"}, state, manager
                )
            )

        # The resumed cursor was reissued with the persisted limit (50), not the default 500.
        assert mock_get.return_value.get.call_args_list[0].args[0] == saved_cursor + "&limit=50"

    def test_resume_honors_chunk_limit_for_initial_chunk_request(self) -> None:
        # When resume state has chunk_limit but no chunk_next_url, the fresh
        # initial chunk request must also use the reduced limit.
        state = MetaAdsResumeConfig(
            end_date="2026-04-21",
            chunk_since="2026-04-21",
            chunk_size_days=1,
            chunk_next_url=None,
            chunk_limit=100,
        )
        manager = _build_manager(can_resume=True, state=state)
        responses = [_mock_response(200, {"data": [{"ad_id": "y"}], "paging": {}})]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-04-21", "until": "2026-04-21"}, state, manager
                )
            )

        sent_params = mock_get.return_value.get.call_args_list[0].kwargs["params"]
        assert sent_params["limit"] == 100

    def test_exhausting_limit_ladder_falls_back_to_smaller_chunk(self) -> None:
        manager = _build_manager()
        timeout_body = {"error": {"error_subcode": 1504018, "message": "timeout"}}
        # 04-01..04-08 is one 30-day attempt clamped to the range end. Once the limit
        # ladder bottoms out mid-chunk, 7-day chunks cover it: 04-01..04-07, 04-08.
        responses = [
            # Initial chunk: page 1 + cursor.
            _mock_response(
                200,
                {
                    "data": [{"ad_id": "1"}],
                    "paging": {"next": "https://graph.facebook.com/v20/act_1/insights?after=p1"},
                },
            ),
            # All limits in PAGE_LIMIT_FALLBACK_SIZES time out.
            *[_mock_response(500, timeout_body) for _ in PAGE_LIMIT_FALLBACK_SIZES],
            _mock_response(200, {"data": [{"ad_id": "2"}], "paging": {}}),
            _mock_response(200, {"data": [{"ad_id": "3"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-04-01", "until": "2026-04-08"}, None, manager
                )
            )

        assert [b[0]["ad_id"] for b in batches] == ["1", "2", "3"]

        # Every rung was tried on the same cursor before the chunk narrowed.
        cursor_calls = [c.args[0] for c in mock_get.return_value.get.call_args_list[1:4]]
        assert cursor_calls == [
            f"https://graph.facebook.com/v20/act_1/insights?after=p1&limit={limit}"
            for limit in PAGE_LIMIT_FALLBACK_SIZES
        ]

        # The restarted chunk re-requests the window from its first day, at 7 days,
        # keeping the smallest limit so the request only ever gets cheaper.
        restart_params = mock_get.return_value.get.call_args_list[4].kwargs["params"]
        assert json.loads(restart_params["time_range"]) == {"since": "2026-04-01", "until": "2026-04-07"}
        assert restart_params["limit"] == PAGE_LIMIT_FALLBACK_SIZES[-1]

        # The restart drops the saved cursor, which still encodes the wider window.
        restart_save: MetaAdsResumeConfig = next(
            s.args[0] for s in manager.save_state.call_args_list if s.args[0].chunk_size_days == 7
        )
        assert restart_save.chunk_since == "2026-04-01"
        assert restart_save.chunk_next_url is None

    def test_exhausting_both_ladders_mid_chunk_raises(self) -> None:
        manager = _build_manager()
        timeout_body = {"error": {"error_subcode": 1504018, "message": "timeout"}}
        responses = [
            # Initial chunk: page 1 + cursor.
            _mock_response(
                200,
                {
                    "data": [{"ad_id": "1"}],
                    "paging": {"next": "https://graph.facebook.com/v20/act_1/insights?after=p1"},
                },
            ),
            # Every page limit on the cursor times out, and so does the restarted
            # chunk at each remaining size (7 days, then 1 day).
            *[_mock_response(500, timeout_body) for _ in PAGE_LIMIT_FALLBACK_SIZES],
            _mock_response(500, timeout_body),
            _mock_response(500, timeout_body),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            gen = _iter_time_range_pagination(
                self.URL, self.PARAMS, {"since": "2026-04-21", "until": "2026-04-21"}, None, manager
            )
            # Drain the first batch (which succeeds), then expect the failure.
            assert next(gen) == [{"ad_id": "1"}]
            with pytest.raises(Exception, match=SHRINK_EXHAUSTED_ERROR_MESSAGE):
                list(gen)

        # Both ladders terminate rather than looping on the smallest request.
        assert mock_get.return_value.get.call_count == len(responses)

    def test_non_timeout_mid_chunk_error_does_not_retry(self) -> None:
        manager = _build_manager()
        responses = [
            _mock_response(
                200,
                {
                    "data": [{"ad_id": "1"}],
                    "paging": {"next": "https://graph.facebook.com/v20/act_1/insights?after=p1"},
                },
            ),
            # A generic application error outside Meta's documented transient codes (1, 2) — not a
            # timeout and not an auth error, so it neither retries-with-smaller-limit, retries
            # transiently, nor gets reclassified as permanent.
            _mock_response(500, {"error": {"message": "Something else went wrong", "code": 100}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            gen = _iter_time_range_pagination(
                self.URL, self.PARAMS, {"since": "2026-04-21", "until": "2026-04-21"}, None, manager
            )
            assert next(gen) == [{"ad_id": "1"}]
            with pytest.raises(Exception, match="Meta API request failed: 500"):
                list(gen)

        # Exactly two requests: initial + the failed cursor. No retry happened.
        assert mock_get.return_value.get.call_count == 2

    def test_permanent_auth_error_raises_clean_message_and_does_not_retry(self) -> None:
        manager = _build_manager()
        responses = [
            _mock_response(
                200,
                {
                    "data": [{"ad_id": "1"}],
                    "paging": {"next": "https://graph.facebook.com/v20/act_1/insights?after=p1"},
                },
            ),
            # code 190 — invalidated session. Re-auth is the only fix, so no retry should happen.
            _mock_response(
                400,
                {"error": {"message": "Error validating access token", "type": "OAuthException", "code": 190}},
            ),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            gen = _iter_time_range_pagination(
                self.URL, self.PARAMS, {"since": "2026-04-21", "until": "2026-04-21"}, None, manager
            )
            assert next(gen) == [{"ad_id": "1"}]
            with pytest.raises(Exception, match="Reconnect with a Facebook account"):
                list(gen)

        # Initial + failed cursor only — the limit ladder is not exercised for auth errors.
        assert mock_get.return_value.get.call_count == 2


class TestTimeRangeMalformedJson:
    URL = "https://graph.facebook.com/v20/act_1/insights"
    PARAMS: dict[str, Any] = {"fields": "ad_id", "limit": 500, "level": "ad", "access_token": "tok"}

    def test_initial_chunk_truncated_body_reissues_chunk_request(self) -> None:
        manager = _build_manager()
        responses = [
            # Initial chunk request returns a truncated 200 body.
            _mock_truncated_response(),
            # Re-issuing the same chunk request returns a complete body.
            _mock_response(200, {"data": [{"ad_id": "a"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-04-21", "until": "2026-04-21"}, None, manager
                )
            )

        assert batches == [[{"ad_id": "a"}]]
        # Both calls are the same initial chunk request, carrying the time_range param.
        assert mock_get.return_value.get.call_count == 2
        for call in mock_get.return_value.get.call_args_list:
            assert call.args[0] == self.URL
            assert json.loads(call.kwargs["params"]["time_range"]) == {"since": "2026-04-21", "until": "2026-04-21"}

    def test_cursor_truncated_body_reissues_same_cursor(self) -> None:
        manager = _build_manager()
        responses = [
            _mock_response(
                200,
                {
                    "data": [{"ad_id": "a"}],
                    "paging": {"next": "https://graph.facebook.com/v20/act_1/insights?after=p1"},
                },
            ),
            # The cursor page returns a truncated body, then succeeds on re-issue.
            _mock_truncated_response(),
            _mock_response(200, {"data": [{"ad_id": "b"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL, self.PARAMS, {"since": "2026-04-21", "until": "2026-04-21"}, None, manager
                )
            )

        # Already-yielded first page is not re-emitted; the cursor is re-fetched at the same limit.
        assert batches == [[{"ad_id": "a"}], [{"ad_id": "b"}]]
        assert (
            mock_get.return_value.get.call_args_list[1].args[0]
            == "https://graph.facebook.com/v20/act_1/insights?after=p1&limit=500"
        )
        assert (
            mock_get.return_value.get.call_args_list[2].args[0]
            == "https://graph.facebook.com/v20/act_1/insights?after=p1&limit=500"
        )

    def test_resumed_cursor_truncated_body_reissues_same_cursor(self) -> None:
        # Mid-chunk resume: pending_next_url comes from a saved MetaAdsResumeConfig,
        # so chunk_params stays None and recovery must go through the last_paging_url branch.
        resumed_cursor = "https://graph.facebook.com/v20/act_1/insights?after=resumed"
        manager = _build_manager(
            can_resume=True,
            state=MetaAdsResumeConfig(
                end_date="2026-04-21",
                chunk_since="2026-04-21",
                chunk_size_days=1,
                chunk_next_url=resumed_cursor,
            ),
        )
        responses = [
            # The resumed cursor page returns a truncated body, then succeeds on re-issue.
            _mock_truncated_response(),
            _mock_response(200, {"data": [{"ad_id": "b"}], "paging": {}}),
        ]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            batches = list(
                _iter_time_range_pagination(
                    self.URL,
                    self.PARAMS,
                    {"since": "2026-04-21", "until": "2026-04-21"},
                    MetaAdsResumeConfig(
                        end_date="2026-04-21",
                        chunk_since="2026-04-21",
                        chunk_size_days=1,
                        chunk_next_url=resumed_cursor,
                    ),
                    manager,
                )
            )

        assert batches == [[{"ad_id": "b"}]]
        # Both calls re-fetch the same resumed cursor at the default limit; no initial chunk request.
        assert mock_get.return_value.get.call_count == 2
        for call in mock_get.return_value.get.call_args_list:
            assert call.args[0] == f"{resumed_cursor}&limit=500"

    def test_persistently_truncated_body_raises(self) -> None:
        manager = _build_manager()
        responses = [_mock_truncated_response() for _ in range(MALFORMED_JSON_MAX_ATTEMPTS)]

        with mock.patch("products.warehouse_sources.sources.meta_ads.meta_ads.make_tracked_session") as mock_get:
            mock_get.return_value.get.side_effect = responses
            with pytest.raises(RequestsJSONDecodeError):
                list(
                    _iter_time_range_pagination(
                        self.URL, self.PARAMS, {"since": "2026-04-21", "until": "2026-04-21"}, None, manager
                    )
                )

        assert mock_get.return_value.get.call_count == MALFORMED_JSON_MAX_ATTEMPTS


class TestNonRetryableErrors:
    @pytest.mark.parametrize(
        "error_message",
        [
            # Token refresh failure raised by get_integration.
            META_TOKEN_REFRESH_ERROR_MESSAGE,
            # Integration row deleted/de-authorized while the source still references it —
            # get_integration raises Django's IntegrationNotFound with this message.
            "Integration matching query does not exist.",
            # `_fetch_integration_row` raises `IntegrationNotFound` with this text.
            "Integration not found: 42",
            # 400 from Meta when the ad account no longer belongs to the authorised user.
            'Meta API request failed: 400 - {"error":{"message":"(#200) Ad account owner has NOT granted ads_management or ads_read permission.","type":"OAuthException","code":200}}',
            # 400 when a specific endpoint cannot be accessed with the granted permissions.
            'Meta API request failed: 400 - {"error":{"message":"(#100) This endpoint cannot be loaded due to missing permissions."}}',
            # 400 with the shorter, generic sibling message for the same missing-permission condition.
            'Meta API request failed: 400 - {"error":{"message":"(#100) Missing perms","type":"OAuthException","code":100}}',
            # 400 GraphMethodException: Meta refuses to route a GET at all for the requested
            # node+edge. No account/object detail in the message, so retrying reaches the same
            # refusal every time.
            'Meta API request failed: 400 - {"error":{"message":"Unsupported request - method type: get","type":"GraphMethodException","code":100,"fbtrace_id":"AbCdEfGhIjK"}}',
            # 400 when a business_management-gated field is requested without that scope.
            'Meta API request failed: 400 - {"error":{"message":"(#200) Requires business_management permission to manage the object.","type":"OAuthException","code":200}}',
            # 400 when the source's configured attribution windows include a value Meta's
            # Insights API doesn't recognise.
            'Meta API request failed: 400 - {"error":{"message":"(#100) action_attribution_windows[0] must be '
            'one of the following values: 1d_view, 7d_view, 28d_view, 1d_click, 7d_click, 28d_click","type":"OAuthException","code":100}}',
            # 500 when Meta's backend refuses to service the query even after adaptive
            # chunking has shrunk the window to its smallest size.
            'Meta API request failed: 500 - {"error":{"code":1,"message":"Please reduce the amount of data you\'re asking for, then retry your request"}}',
            # Both shrink ladders bottomed out, so the next attempt would re-issue
            # the identical single-day, smallest-page request that just failed.
            f"{SHRINK_EXHAUSTED_ERROR_MESSAGE} (Meta API response: 400 - "
            '{"error":{"message":"Service temporarily unavailable","code":2,"error_subcode":1504044}})',
            # code 190 / subcode 459 — account checkpoint, the user must log in to Facebook.
            f"{META_CHECKPOINT_ERROR_MESSAGE} (Meta API response: 400 - "
            '{"error":{"message":"You cannot access the app till you log in to www.facebook.com and follow the '
            'instructions given.","type":"OAuthException","code":190,"error_subcode":459}})',
            # code 190 / subcode 460 — session invalidated after a password change.
            f"{META_AUTH_ERROR_MESSAGE} (Meta API response: 400 - "
            '{"error":{"message":"Error validating access token: The session has been invalidated because the '
            "user changed their password or Facebook has changed the session for security "
            'reasons.","type":"OAuthException","code":190,"error_subcode":460}})',
            # code 2642 — a paging cursor was rejected as invalid mid-sync. Retrying this job
            # would resume with the same saved cursor and fail identically every time.
            f"{META_INVALID_CURSOR_ERROR_MESSAGE} (Meta API response: 400 - "
            '{"error":{"message":"(#2642) Invalid cursors values","type":"OAuthException","code":2642}})',
            # code 100 / subcode 1885719 — the same invalid-cursor condition, surfaced under the
            # generic "Invalid parameter" code instead of the dedicated 2642 one.
            f"{META_INVALID_CURSOR_ERROR_MESSAGE} (Meta API response: 400 - "
            '{"error":{"message":"Invalid parameter","type":"OAuthException","code":100,"error_subcode":1885719,'
            '"error_user_msg":"The pagination cursor data was not valid, please submit a valid cursor or retry '
            'without cursor","error_user_title":"Invalid Pagination Cursor Data"}})',
            # Schema set to incremental/append with no incremental field stored in its config.
            "incremental_field and incremental_field_type can't be None",
        ],
    )
    def test_errors_match_pattern(self, error_message: str) -> None:
        patterns = MetaAdsSource().get_non_retryable_errors()
        assert any(pattern in error_message for pattern in patterns), (
            f"Meta Ads error '{error_message}' does not match any non-retryable pattern"
        )

    @pytest.mark.parametrize(
        "body,expected_pattern",
        [
            (
                {
                    "error": {
                        "message": "You cannot access the app till you log in to www.facebook.com and follow the instructions given.",
                        "type": "OAuthException",
                        "code": 190,
                        "error_subcode": 459,
                    }
                },
                META_CHECKPOINT_ERROR_MESSAGE,
            ),
            (
                {
                    "error": {
                        "message": "(#200) Ad account owner has NOT grant ads_management or ads_read permission",
                        "type": "OAuthException",
                        "code": 200,
                    }
                },
                "Ad account owner has NOT",
            ),
            (
                {"error": {"message": "Error validating access token", "code": 190, "error_subcode": 460}},
                META_AUTH_ERROR_MESSAGE,
            ),
        ],
    )
    def test_auth_error_resolves_to_its_specific_message(self, body: dict, expected_pattern: str) -> None:
        response = _mock_response(400, body)
        response.text = json.dumps(body)
        with pytest.raises(Exception) as exc_info:
            _raise_meta_api_error(response)

        errors = MetaAdsSource().get_non_retryable_errors()
        first_match = next(pattern for pattern in errors if error_message_matches(str(exc_info.value), [pattern]))
        assert errors[first_match] == errors[expected_pattern]

    def test_missing_perms_has_reconnect_guidance(self) -> None:
        # `error_message` isn't surfaced to the user as-is — the friendly value here is, so a
        # blank or wrong one would leak the raw Graph API JSON instead of actionable guidance.
        assert MetaAdsSource().get_non_retryable_errors()["Missing perms"] == (
            "Meta blocked this request because the connected account is missing a permission "
            "required to read your ads data. Please reconnect the Meta Ads integration and grant "
            "all requested permissions."
        )

    @pytest.mark.parametrize(
        "body,expected",
        [
            # Permanent auth/permission failures.
            ({"error": {"code": 190, "error_subcode": 459}}, True),
            ({"error": {"code": 190, "error_subcode": 460}}, True),
            ({"error": {"code": 102}}, True),
            ({"error": {"code": 10}}, True),
            ({"error": {"code": 200}}, True),
            ({"error": {"code": 299}}, True),
            # Real-world "(#100) Unsupported get request" — the token's own account could no
            # longer be resolved, surfaced under the generic "Invalid parameter" code instead
            # of one of the dedicated auth codes above.
            (
                {
                    "error": {
                        "message": "(#100) Unsupported get request. Please read the Graph API documentation "
                        "at https://developers.facebook.com/docs/graph-api",
                        "type": "OAuthException",
                        "code": 100,
                    }
                },
                True,
            ),
            # A different code-100 message is a genuine malformed-request bug, not an auth
            # failure — it must not be swept into the same reclassification.
            ({"error": {"message": "Invalid parameter", "code": 100}}, False),
            # Transient / retryable errors — Meta still tags some of these OAuthException.
            ({"error": {"code": 2, "type": "OAuthException"}}, False),
            ({"error": {"code": 1, "error_subcode": 99}}, False),
            ({"error": {"code": 4}}, False),
            ({"error": {}}, False),
            ({}, False),
        ],
    )
    def test_is_permanent_auth_error(self, body: dict, expected: bool) -> None:
        assert _is_permanent_auth_error(_mock_response(400, body)) is expected

    @pytest.mark.parametrize(
        "body,expected",
        [
            ({"error": {"code": 2642, "message": "(#2642) Invalid cursors values", "type": "OAuthException"}}, True),
            # Real-world "Invalid Pagination Cursor Data" response: the same invalid-cursor
            # condition, surfaced under the generic code 100 instead of the dedicated 2642 one.
            (
                {
                    "error": {
                        "message": "Invalid parameter",
                        "type": "OAuthException",
                        "code": 100,
                        "error_subcode": 1885719,
                    }
                },
                True,
            ),
            # A different code-100 subcode is a genuine malformed-request bug, not an invalid
            # cursor, and must not be swept into the same reclassification.
            ({"error": {"message": "Invalid parameter", "code": 100, "error_subcode": 1885649}}, False),
            # A different code must not be swept into the same reclassification.
            ({"error": {"code": 1, "message": "An unknown error has occurred."}}, False),
            ({"error": {}}, False),
            ({}, False),
        ],
    )
    def test_is_invalid_cursor_error(self, body: dict, expected: bool) -> None:
        assert _is_invalid_cursor_error(_mock_response(400, body)) is expected

    def test_invalid_cursor_error_raises_non_retryable_message(self) -> None:
        # Confirms `_raise_meta_api_error` itself classifies a live 2642 response into the
        # message `get_non_retryable_errors` matches on — the parametrized test above only
        # checks the dict against a hand-written string, not the wiring that produces it.
        body = {"error": {"code": 2642, "message": "(#2642) Invalid cursors values", "type": "OAuthException"}}
        with pytest.raises(Exception, match=META_INVALID_CURSOR_ERROR_MESSAGE):
            _raise_meta_api_error(_mock_response(400, body))


class TestRetryableErrors:
    @pytest.mark.parametrize(
        "body",
        [
            # Real-world Meta responses: code 2 "Service temporarily unavailable" with an
            # explicit is_transient: false, and a generic code 1 "unknown error" with no flag.
            {"error": {"message": "Service temporarily unavailable", "code": 2, "is_transient": False}},
            {"error": {"message": "An unknown error has occurred.", "code": 1}},
        ],
    )
    def test_transient_error_message_matches_retryable_pattern(self, body: dict) -> None:
        patterns = MetaAdsSource().get_retryable_errors()
        with pytest.raises(Exception) as exc_info:
            _raise_meta_api_error(_mock_response(500, body))
        assert any(pattern in str(exc_info.value) for pattern in patterns)

    @pytest.mark.parametrize("code", sorted(meta_ads_module.META_RATE_LIMIT_ERROR_CODES))
    def test_rate_limit_error_matches_retryable_pattern(self, code: int) -> None:
        # Real-world Meta throttling response: code 17 "User request limit reached" with
        # is_transient: false. It must be tagged retryable rather than falling through to the
        # generic, unclassified message and getting reported to error tracking on every attempt.
        body = {
            "error": {
                "message": "User request limit reached",
                "type": "OAuthException",
                "code": code,
                "is_transient": False,
            }
        }
        patterns = MetaAdsSource().get_retryable_errors()
        with pytest.raises(Exception) as exc_info:
            _raise_meta_api_error(_mock_response(400, body))
        assert any(pattern in str(exc_info.value) for pattern in patterns)

    def test_empty_body_500_matches_retryable_pattern(self) -> None:
        # Meta (or a fronting proxy) occasionally returns a bare 500 with an empty body — no
        # JSON, no error code to classify by. It must still be tagged retryable rather than
        # surfacing as a raw, unclassified failure on every attempt.
        response = mock.MagicMock()
        response.status_code = 500
        response.json.side_effect = RequestsJSONDecodeError("Expecting value", "", 0)
        response.text = ""

        patterns = MetaAdsSource().get_retryable_errors()
        with pytest.raises(Exception) as exc_info:
            _raise_meta_api_error(response)
        assert any(pattern in str(exc_info.value) for pattern in patterns)

    def test_html_429_matches_rate_limit_pattern(self) -> None:
        # A fronting proxy has been observed answering throttling with a bare HTTP 429 and an
        # HTML error page instead of Meta's own JSON error body. With no error code to parse,
        # this must still be tagged as rate-limiting rather than falling through to the generic,
        # unclassified message on every attempt.
        response = mock.MagicMock()
        response.status_code = 429
        response.json.side_effect = RequestsJSONDecodeError("Expecting value", "", 0)
        response.text = "<!DOCTYPE html><html><body><h1>4xx Client Error</h1></body></html>"

        patterns = MetaAdsSource().get_retryable_errors()
        with pytest.raises(Exception) as exc_info:
            _raise_meta_api_error(response)
        assert any(pattern in str(exc_info.value) for pattern in patterns)

    @pytest.mark.parametrize(
        "error_message,expected_fragment",
        [
            (
                'Meta API request failed (retryable): 500 - {"error":{"message":"An unexpected error has '
                'occurred. Please retry your request later.","type":"OAuthException","is_transient":true,'
                '"code":2,"fbtrace_id":"AaBbCcDdEeFf00112233"}}',
                "temporary errors",
            ),
            (
                f"{META_RATE_LIMIT_ERROR_MESSAGE} (Meta API response: 400 - "
                '{"error":{"message":"User request limit reached","type":"OAuthException","code":17,'
                '"fbtrace_id":"AaBbCcDdEeFf00112233"}})',
                "rate limiting",
            ),
            (
                f"{ENTITY_PAGE_REFUSED_ERROR_MESSAGE} (Meta API response: 500, code 1, subcode None, "
                "fbtrace_id AaBbCcDdEeFf00112233)",
                "too busy",
            ),
            (
                'Meta API request failed: 400 - {"error":{"message":"Invalid parameter","type":'
                '"OAuthException","code":100,"error_subcode":2446211,"is_transient":false,'
                '"fbtrace_id":"AaBbCcDdEeFf00112233"}}',
                "Advantage+ creative",
            ),
            (
                'Meta API request failed: 400 - {"error":{"message":"Invalid parameter","type":'
                '"OAuthException","code":100,"error_subcode":1443048,"is_transient":false,'
                '"fbtrace_id":"AaBbCcDdEeFf00112233"}}',
                "story is incomplete",
            ),
        ],
    )
    def test_retry_exhausted_message_replaces_the_raw_meta_response(
        self, error_message: str, expected_fragment: str
    ) -> None:
        # Without this the job stores Meta's raw response body as what the customer reads.
        messages = [
            message for key, message in MetaAdsSource().get_retry_exhausted_errors().items() if key in error_message
        ]
        assert messages, f"An exhausted Meta Ads retry should store a customer-facing message: {error_message}"
        assert expected_fragment in messages[0]
        assert "fbtrace_id" not in messages[0]
        assert "next sync runs on schedule" in messages[0]

    def test_too_much_data_timeout_does_not_match_retryable_pattern(self) -> None:
        # The too-much-data timeout keeps its own non-retryable classification (adaptive chunking
        # already exhausted) — plain retries never resolve it, so it must not also be tagged
        # retryable, which would contradict `get_non_retryable_errors`.
        body = {
            "error": {
                "code": 1,
                "message": "Please reduce the amount of data you're asking for, then retry your request",
            }
        }
        patterns = MetaAdsSource().get_retryable_errors()
        with pytest.raises(Exception) as exc_info:
            _raise_meta_api_error(_mock_response(500, body))
        assert not any(pattern in str(exc_info.value) for pattern in patterns)


class TestTimeRangeClamping:
    """Meta rejects insights time ranges starting beyond ~37 months (error 3018).

    The `since` we build must stay inside Meta's supported window, even when it is
    derived from an aged incremental cursor.

    The date is frozen so the ``today`` captured in the test and the
    ``dt.date.today()`` read inside ``get_rows`` always agree (no midnight race).
    """

    @pytest.fixture(autouse=True)
    def _frozen_clock(self):
        with time_machine.travel("2026-06-16", tick=False):
            yield

    def _capture_time_range(self, monkeypatch, **source_kwargs: Any) -> dict | None:
        result = _source_driver(monkeypatch, sync_lookback_days=source_kwargs.pop("sync_lookback_days", None)).run(
            "campaign_stats",
            always(ScriptedResponse(json={"data": []})),
            api_version=META_ADS_API_VERSION_V26,
            **source_kwargs,
        )
        assert result.raised is None
        first = result.requests[0].param("time_range")
        last = result.requests[-1].param("time_range")
        if first is None or last is None:
            return None
        # The walk splits the window into chunks: it starts at the first chunk's `since` and ends at the last chunk's `until`.
        return {"since": json.loads(first)["since"], "until": json.loads(last)["until"]}

    @pytest.mark.parametrize(
        "days_ago,should_clamp",
        [
            # A dormant account's stored cursor has aged past Meta's 37-month limit.
            (META_ADS_MAX_HISTORY_DAYS + 200, True),
            # A recent cursor sits comfortably inside the supported window.
            (5, False),
        ],
    )
    def test_incremental_cursor_clamping(self, monkeypatch, days_ago: int, should_clamp: bool) -> None:
        today = dt.date.today()
        cursor = today - dt.timedelta(days=days_ago)

        time_range = self._capture_time_range(
            monkeypatch,
            should_use_incremental_field=True,
            incremental_field="date_start",
            incremental_field_type=IncrementalFieldType.Date,
            db_incremental_field_last_value=cursor,
        )

        assert time_range is not None
        expected_since = _earliest_supported_since(today) if should_clamp else cursor
        assert time_range["since"] == expected_since.strftime("%Y-%m-%d")
        assert time_range["until"] == today.strftime("%Y-%m-%d")

    def test_stats_lookback_is_clamped_to_supported_window(self, monkeypatch) -> None:
        today = dt.date.today()

        time_range = self._capture_time_range(
            monkeypatch,
            sync_lookback_days=10_000,  # capped to META_ADS_MAX_HISTORY_DAYS upstream
            should_use_incremental_field=False,
        )

        assert time_range is not None
        assert time_range["since"] == _earliest_supported_since(today).strftime("%Y-%m-%d")


class TestGetIntegration:
    def test_refreshes_stale_db_connection_before_query(self, monkeypatch) -> None:
        # `get_integration` runs lazily inside `get_rows` on a worker thread whose
        # pooled Django connection may have been closed server-side, surfacing as
        # `OperationalError: the connection is closed`. We must drop the stale
        # connection before querying, so the read happens on a fresh connection.
        calls: list[str] = []

        monkeypatch.setattr(meta_ads_module, "close_old_connections", lambda: calls.append("close_old_connections"))

        integration = mock.MagicMock()

        def fake_get(*args: Any, **kwargs: Any) -> mock.MagicMock:
            calls.append("IntegrationManager.get")
            return integration

        monkeypatch.setattr(meta_ads_module.IntegrationManager.meta_ads.oauth, "get", fake_get)

        meta_ads_integration = mock.MagicMock()
        meta_ads_integration.integration = integration
        integration.errors = None
        monkeypatch.setattr(meta_ads_module, "MetaAdsIntegration", lambda _integration: meta_ads_integration)

        config = MetaAdsSourceConfig(account_id="act_123", meta_ads_integration_id=42)
        result = get_integration(config, team_id=1)

        assert calls == ["close_old_connections", "IntegrationManager.get"]
        meta_ads_integration.refresh_access_token.assert_called_once()
        assert result is integration


class TestFetchIntegrationRowDbResilience:
    def test_retries_on_dropped_connection_then_succeeds(self, monkeypatch) -> None:
        integration = object()
        get = mock.Mock(side_effect=[OperationalError("server closed the connection unexpectedly"), integration])
        close = mock.Mock()
        monkeypatch.setattr(meta_ads_module.IntegrationManager.meta_ads.oauth, "get", get)
        monkeypatch.setattr(meta_ads_module, "close_old_connections", close)
        monkeypatch.setattr(meta_ads_module.time, "sleep", lambda _s: None)

        result = _fetch_integration_row(integration_id=1, team_id=2)

        assert result is integration
        assert get.call_count == 2
        # Evicted up front, then again after the failed query marked the connection unusable.
        assert close.call_count == 2

    def test_rides_out_pool_wait_timeout_then_succeeds(self, monkeypatch) -> None:
        integration = object()
        get = mock.Mock(
            side_effect=[
                OperationalError("query_wait_timeout"),
                OperationalError("query_wait_timeout"),
                integration,
            ]
        )
        sleeps: list[int] = []
        monkeypatch.setattr(meta_ads_module.IntegrationManager.meta_ads.oauth, "get", get)
        monkeypatch.setattr(meta_ads_module, "close_old_connections", lambda: None)
        monkeypatch.setattr(meta_ads_module.time, "sleep", lambda s: sleeps.append(s))

        result = _fetch_integration_row(integration_id=1, team_id=2)

        assert result is integration
        assert get.call_count == 3
        # Backoff grows per attempt per `min(2 * attempt, 30)`: 2s after the 1st failure, 4s after the 2nd.
        assert sleeps == [2, 4]

    def test_reraises_after_exhausting_attempts(self, monkeypatch) -> None:
        get = mock.Mock(side_effect=OperationalError("query_wait_timeout"))
        sleeps: list[int] = []
        monkeypatch.setattr(meta_ads_module.IntegrationManager.meta_ads.oauth, "get", get)
        monkeypatch.setattr(meta_ads_module, "close_old_connections", lambda: None)
        monkeypatch.setattr(meta_ads_module.time, "sleep", lambda s: sleeps.append(s))

        with pytest.raises(OperationalError):
            _fetch_integration_row(integration_id=1, team_id=2)

        # Bounded attempts: it gives up rather than looping forever, leaving Temporal to retry the activity.
        assert get.call_count == 4
        # Backed off between each attempt (2s, 4s, 6s) but not after the final attempt that re-raises.
        assert sleeps == [2, 4, 6]

    def test_missing_integration_is_not_retried(self, monkeypatch) -> None:
        get = mock.Mock(side_effect=IntegrationNotFound("SDK text"))
        monkeypatch.setattr(meta_ads_module.IntegrationManager.meta_ads.oauth, "get", get)
        monkeypatch.setattr(meta_ads_module, "close_old_connections", lambda: None)
        monkeypatch.setattr(meta_ads_module.time, "sleep", lambda _s: None)

        with pytest.raises(IntegrationNotFound, match="^Integration not found: 1$"):
            _fetch_integration_row(integration_id=1, team_id=2)

        # A deleted integration row is non-retryable — don't mask it as a transient drop.
        assert get.call_count == 1


class TestListAdAccounts:
    @staticmethod
    def _integration() -> Any:
        integration = mock.MagicMock()
        integration.sensitive_config = {"access_token": "token"}
        return integration

    def test_follows_paging_next_to_the_end(self) -> None:
        with scripted_network(
            [
                ScriptedResponse(
                    json={
                        "data": [{"account_id": "1"}],
                        "paging": {
                            "next": "https://graph.facebook.com/v25.0/me/adaccounts?access_token=stale&after=abc"
                        },
                    }
                ),
                ScriptedResponse(json={"data": [{"account_id": "2"}]}),
            ]
        ) as network:
            accounts = list_ad_accounts(self._integration())

        assert [account["account_id"] for account in accounts] == ["1", "2"]
        # The echoed-back token is stripped and a fresh one injected at request time.
        assert len(network.requests_log) == 2
        assert network.requests_log[1].param("access_token") == "token"
        assert network.requests_log[1].param("after") == "abc"
        assert network.requests_log[1].query["access_token"] == ("token",)

    def test_stops_when_a_trailing_cursor_returns_no_data(self) -> None:
        next_page = {"next": "https://graph.facebook.com/v25.0/me/adaccounts?after=abc"}
        with scripted_network(
            [
                ScriptedResponse(json={"data": [{"account_id": "1"}], "paging": next_page}),
                ScriptedResponse(json={"data": [], "paging": next_page}),
            ]
        ) as network:
            accounts = list_ad_accounts(self._integration())

        assert [account["account_id"] for account in accounts] == ["1"]
        assert len(network.requests_log) == 2

    def test_permanent_auth_failure_raises_meta_ads_auth_error(self) -> None:
        with scripted_network(
            [ScriptedResponse(status=400, json={"error": {"code": 190, "message": "Invalid OAuth token"}})]
        ):
            with pytest.raises(MetaAdsAuthError):
                list_ad_accounts(self._integration())

    @pytest.mark.parametrize(
        "answer",
        [
            ScriptedResponse(status=500, json={"error": {"message": "Service temporarily unavailable", "code": 2}}),
            ScriptedResponse(status=503, body=b""),
            ConnectionResetError(104, "Connection reset by peer"),
        ],
        ids=["meta_transient_code", "empty_5xx", "connection_reset"],
    )
    def test_transient_failure_surfaces_retry_message_to_the_picker(self, answer: Any) -> None:
        with scripted_network(always(answer)):
            with pytest.raises(IntegrationAccountListingError, match=META_AD_ACCOUNT_LISTING_UNAVAILABLE_MESSAGE):
                list_ad_accounts(self._integration())

    def test_html_429_raises_meta_ads_rate_limit_error(self) -> None:
        # Before the HTTP-429 fallback in `_is_rate_limit_error`, this fell through to the
        # generic, unclassified error instead of `MetaAdsRateLimitError` (which
        # `get_oauth_accounts` turns into the actionable message the picker shows). A 429 is in
        # the adapter's retry status_forcelist, so `always()` answers every retried attempt.
        with scripted_network(
            always(ScriptedResponse(status=429, body=b"<!DOCTYPE html><html><body>4xx Client Error</body></html>"))
        ):
            with pytest.raises(MetaAdsRateLimitError, match=META_RATE_LIMIT_ERROR_MESSAGE):
                list_ad_accounts(self._integration())

    def test_page_limit_exceeded_fails_closed_instead_of_returning_partial(self) -> None:
        # Meta keeps handing back a fresh, non-empty `next` cursor past the cap. Returning the
        # accumulated (truncated) accounts would present them to the picker as the complete set.
        with scripted_network(
            always(
                ScriptedResponse(
                    json={
                        "data": [{"account_id": "1"}],
                        "paging": {"next": "https://graph.facebook.com/v25.0/next?after=loop"},
                    }
                )
            )
        ) as network:
            with pytest.raises(IntegrationAccountListingError):
                list_ad_accounts(self._integration())
        # Initial request plus one per bounded page: it exhausts the cap rather than raising early.
        assert len(network.requests_log) == MAX_AD_ACCOUNT_PAGES + 1

    def test_error_on_final_page_before_cap_surfaces_real_error_not_too_many_pages(self) -> None:
        # The response fetched on the last loop iteration isn't re-checked by the loop. If it carries an
        # auth failure, it must surface as MetaAdsAuthError, not be masked by the "too many pages" error.
        ok_page = ScriptedResponse(
            json={"data": [{"account_id": "1"}], "paging": {"next": "https://graph.facebook.com/v25.0/next?after=loop"}}
        )
        auth_error = ScriptedResponse(status=400, json={"error": {"code": 190, "message": "Invalid OAuth token"}})
        with scripted_network([ok_page] * MAX_AD_ACCOUNT_PAGES + [auth_error]) as network:
            with pytest.raises(MetaAdsAuthError):
                list_ad_accounts(self._integration())
        assert len(network.requests_log) == MAX_AD_ACCOUNT_PAGES + 1

    def test_masks_token_and_sets_timeout_on_every_request(self) -> None:
        with scripted_network(
            [
                ScriptedResponse(
                    json={
                        "data": [{"account_id": "1"}],
                        "paging": {
                            "next": "https://graph.facebook.com/v25.0/me/adaccounts?access_token=stale&after=abc"
                        },
                    }
                ),
                ScriptedResponse(json={"data": [{"account_id": "2"}]}),
            ]
        ) as network:
            list_ad_accounts(self._integration())

        # The access token is registered for redaction so it can't be recorded in logged request URLs.
        assert network.session_options == [{"redact_values": ("token",)}]
        # Neither the initial request nor the pagination follow-up may run without a timeout, or a hung
        # Meta connection would pin the web worker (this runs inline in the request path).
        assert len(network.requests_log) == 2
        assert all(request.read_timeout == AD_ACCOUNT_LISTING_TIMEOUT_SECONDS for request in network.requests_log)


_META_ADS_SOURCE_MODULE = "products.warehouse_sources.sources.meta_ads.source"


class TestGetOAuthAccounts:
    def test_maps_ad_accounts_to_accounts(self) -> None:
        listed = [
            {"account_id": "1234567890", "name": "Example Ads", "account_status": 1},
            {"account_id": "9876543210", "name": "Old Ads", "account_status": 101},
        ]
        with (
            mock.patch(f"{_META_ADS_SOURCE_MODULE}.get_integration_by_id"),
            mock.patch(f"{_META_ADS_SOURCE_MODULE}.list_ad_accounts", return_value=listed),
        ):
            accounts = MetaAdsSource().get_oauth_accounts(1, 2)

        assert accounts == [
            IntegrationAccount(value="1234567890", display_name="Example Ads", badges=("Active",)),
            IntegrationAccount(value="9876543210", display_name="Old Ads", badges=("Closed",)),
        ]

    @pytest.mark.parametrize(
        "patched, error, expected_message",
        [
            # Meta refusing to refresh the stored token is a customer-side state (revoked access).
            (
                "get_integration_by_id",
                MetaAdsTokenRefreshError(META_TOKEN_REFRESH_ERROR_MESSAGE),
                META_TOKEN_REFRESH_ERROR_MESSAGE,
            ),
            # Throttling is not a bug, so the user gets a message to retry.
            (
                "list_ad_accounts",
                MetaAdsRateLimitError("Meta is rate limiting requests for this connection."),
                "Meta is rate limiting requests for this connection.",
            ),
        ],
        ids=["token_refresh_error", "rate_limit"],
    )
    def test_customer_side_failures_become_listing_errors(
        self, patched: str, error: Exception, expected_message: str
    ) -> None:
        with (
            mock.patch(f"{_META_ADS_SOURCE_MODULE}.get_integration_by_id"),
            mock.patch(f"{_META_ADS_SOURCE_MODULE}.list_ad_accounts"),
            mock.patch(f"{_META_ADS_SOURCE_MODULE}.{patched}", side_effect=error),
        ):
            with pytest.raises(IntegrationAccountListingError) as exc_info:
                MetaAdsSource().get_oauth_accounts(1, 2)

        assert str(exc_info.value) == expected_message

    def test_unexpected_error_propagates(self) -> None:
        # Only the classified failures become listing errors. Anything else is a bug.
        with (
            mock.patch(f"{_META_ADS_SOURCE_MODULE}.get_integration_by_id"),
            mock.patch(f"{_META_ADS_SOURCE_MODULE}.list_ad_accounts", side_effect=RuntimeError("boom")),
        ):
            with pytest.raises(RuntimeError, match="boom"):
                MetaAdsSource().get_oauth_accounts(1, 2)


def _source_config(
    *, action_attribution_windows: str | None = None, use_unified_attribution_setting: str | None = None
) -> mock.MagicMock:
    config = mock.MagicMock()
    config.account_id = "act_123"
    config.meta_ads_integration_id = 1
    config.sync_lookback_days = None
    config.action_attribution_windows = action_attribution_windows
    config.use_unified_attribution_setting = use_unified_attribution_setting
    return config


def _source_driver(
    monkeypatch: pytest.MonkeyPatch,
    *,
    sync_lookback_days: int | None = 1,
    action_attribution_windows: str | None = None,
    use_unified_attribution_setting: Literal["", "true", "false"] | None = None,
) -> SourceDriver:
    integration = mock.MagicMock()
    integration.access_token = "token"
    monkeypatch.setattr(meta_ads_module, "get_integration", lambda config, team_id: integration)
    config = MetaAdsSourceConfig(
        account_id="act_123",
        meta_ads_integration_id=1,
        sync_lookback_days=sync_lookback_days,
        action_attribution_windows=action_attribution_windows,
        use_unified_attribution_setting=use_unified_attribution_setting,
    )
    return SourceDriver(MetaAdsSource(), config)


class TestEndpointCatalog:
    @pytest.mark.parametrize("endpoint", list(ENDPOINTS))
    def test_every_advertised_endpoint_has_a_resource_schema(self, endpoint: str) -> None:
        # `meta_ads_source` looks the endpoint up by name, so advertising one in `get_schemas`
        # without a `RESOURCE_SCHEMAS` entry only fails at sync time, once a customer selects it.
        assert endpoint in get_meta_ads_schemas()

    @pytest.mark.parametrize("endpoint", list(ENDPOINTS))
    def test_refusable_fields_are_requested_fields(self, endpoint: str) -> None:
        schema = get_meta_ads_schemas()[endpoint]
        assert set(schema.refusable_fields) <= set(schema.field_names)

    def test_resource_the_worker_does_not_know_raises_a_named_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The web pods and the workers deploy separately, so a newly shipped table is selectable in
        # the schema picker about an hour before every worker can resolve it. A bare KeyError there
        # reports as a bug and reaches the customer as raw Python; the named error is classified
        # retryable instead.
        result = _source_driver(monkeypatch).run(
            "ad_stats_by_a_future_breakdown",
            [],
            api_version=META_ADS_API_VERSION_V26,
        )
        assert isinstance(result.raised, UnknownResourceError)
        assert "ad_stats_by_a_future_breakdown" in str(result.raised)


class TestBreakdownStatsSchemas:
    """Insights breakdown tables fan a campaign/day pair out into one row per dimension combination."""

    @pytest.mark.parametrize("endpoint", list(BREAKDOWN_STATS_ENDPOINTS))
    def test_breakdown_dimensions_are_part_of_the_primary_key(self, endpoint: str) -> None:
        schema = get_meta_ads_schemas()[endpoint]
        breakdowns = schema.extra_params["breakdowns"].split(",")
        # A dimension Meta returns as an object stands in the key through a column hoisted out of
        # it, because the JSON string the object is stored as makes the merge key depend on Meta's
        # key ordering.
        keyed = set(schema.primary_keys) | {
            hoisted.source_field for hoisted in schema.hoisted_columns if hoisted.column in schema.primary_keys
        }

        # Without the dimensions in the key, every combination for a campaign/day collapses onto
        # one key: duplicate rows seed the Delta table and each later merge multi-matches them.
        assert set(breakdowns) <= keyed

    @pytest.mark.parametrize(
        "endpoint,level,grain_column",
        [
            (MetaAdsResource.CampaignStatsByCountry, "campaign", "campaign_id"),
            (MetaAdsResource.AdsetStatsByCountry, "adset", "adset_id"),
            (MetaAdsResource.AdStatsByCountry, "ad", "ad_id"),
        ],
    )
    def test_level_sets_its_grain_column_as_key_and_field(self, endpoint: str, level: str, grain_column: str) -> None:
        schema = get_meta_ads_schemas()[endpoint]

        # The grain column is what makes an ad-level table distinct from the campaign-level one:
        # keying an ad breakdown on `campaign_id` (or omitting `ad_id` from the request) would
        # collapse every ad in a campaign onto one row and defeat the point of the finer grain.
        assert schema.extra_params["level"] == level
        assert grain_column in schema.primary_keys
        assert grain_column in schema.field_names

    @pytest.mark.parametrize("endpoint", list(BREAKDOWN_STATS_ENDPOINTS))
    def test_breakdown_dimensions_are_not_requested_as_fields(self, endpoint: str) -> None:
        schema = get_meta_ads_schemas()[endpoint]
        breakdowns = schema.extra_params["breakdowns"].split(",")

        # Meta returns breakdowns as columns automatically and rejects the request outright when
        # they are also listed in `fields`, so the table would 400 on every sync.
        assert set(breakdowns).isdisjoint(schema.field_names)

    @pytest.mark.parametrize("endpoint", list(BREAKDOWN_STATS_ENDPOINTS))
    def test_breakdown_tables_are_off_by_default(self, endpoint: str) -> None:
        schemas = {schema.name: schema for schema in MetaAdsSource().get_schemas(cast(Any, None), team_id=1)}

        # Each breakdown multiplies the daily row count, so a new connection must not pick them
        # up unless the user asks for them.
        assert schemas[endpoint].should_sync_default is False

    @pytest.mark.parametrize("endpoint", [MetaAdsResource.CampaignStatsHourly, MetaAdsResource.AdStatsByLinkUrl])
    def test_tables_without_unique_metric_support_omit_them(self, endpoint: str) -> None:
        # "Hourly breakdowns do not support unique fields, which are any fields prepended with
        # `unique_*`, `reach` or `frequency`" — requesting them stores columns Meta zeroes out.
        # The creative-asset breakdowns split one ad's delivery the same way.
        unique_metrics = {"reach", "frequency", "cpp", "cost_per_unique_click", "unique_clicks", "unique_ctr"}
        schemas = get_meta_ads_schemas()

        assert unique_metrics.isdisjoint(schemas[endpoint].field_names)
        assert unique_metrics <= set(schemas[MetaAdsResource.CampaignStatsByCountry].field_names)


class TestBreakdownStatsRequests:
    def _capture_request(
        self,
        monkeypatch: pytest.MonkeyPatch,
        resource_name: str,
        *,
        action_attribution_windows: str | None = None,
        use_unified_attribution_setting: Literal["", "true", "false"] | None = None,
    ) -> DriveResult:
        result = _source_driver(
            monkeypatch,
            action_attribution_windows=action_attribution_windows,
            use_unified_attribution_setting=use_unified_attribution_setting,
        ).run(
            resource_name,
            always(ScriptedResponse(json={"data": []})),
            api_version=META_ADS_API_VERSION_V26,
        )
        assert result.raised is None
        return result

    @pytest.mark.parametrize("endpoint", list(BREAKDOWN_STATS_ENDPOINTS))
    def test_breakdown_request_is_windowed_and_carries_its_breakdowns(self, monkeypatch, endpoint: str) -> None:
        result = self._capture_request(monkeypatch, endpoint)
        schema = get_meta_ads_schemas()[endpoint]

        # A breakdown table that loses `is_stats` would drop the time window and ask Meta for the
        # whole account history on every sync. Each level (campaign/adset/ad) must send its own
        # `level`, or ad-level breakdowns would silently return campaign-grain rows.
        assert result.requests[0].param("time_range") is not None
        assert result.requests[0].param("breakdowns") == schema.extra_params["breakdowns"]
        assert result.requests[0].param("level") == schema.extra_params["level"]

        fields_param = result.requests[0].param("fields")
        assert fields_param is not None
        requested_fields = set(fields_param.split(","))
        video_fields = {"video_play_actions", "video_thruplay_watched_actions"}
        # Meta rejects the whole request when `region` asks for these, so they must not leak into
        # the field list that every breakdown shares.
        watch_depth_fields = {
            "video_30_sec_watched_actions",
            "video_p25_watched_actions",
            "video_p50_watched_actions",
            "video_p75_watched_actions",
            "video_p95_watched_actions",
            "video_p100_watched_actions",
            "video_avg_time_watched_actions",
        }
        breakdowns = schema.extra_params["breakdowns"]
        if (
            "hourly_stats_aggregated_by_advertiser_time_zone" in breakdowns
            or endpoint == MetaAdsResource.AdStatsByLinkUrl
        ):
            assert (video_fields | watch_depth_fields).isdisjoint(requested_fields)
        elif breakdowns in ("country", "publisher_platform,platform_position,impression_device"):
            assert video_fields | watch_depth_fields <= requested_fields
        else:
            assert video_fields <= requested_fields
            if breakdowns == "region":
                assert watch_depth_fields.isdisjoint(requested_fields)

    def test_non_stats_endpoint_is_not_windowed(self, monkeypatch) -> None:
        result = self._capture_request(monkeypatch, MetaAdsResource.AdCreatives)

        assert result.requests[0].param("time_range") is None
        assert result.requests[0].path.endswith("/act_123/adcreatives")

    @pytest.mark.parametrize("action_attribution_windows", [None, "", "first_touch, 30d_click"])
    def test_attribution_settings_omitted_when_unset(self, monkeypatch, action_attribution_windows: str | None) -> None:
        # Backward compatibility: an existing connection that never set attribution config must
        # produce the same Insights request as before — Meta then applies its own default window.
        # A setting with no value Meta accepts falls back the same way, because Meta rejects the
        # whole request for one unknown window.
        result = self._capture_request(
            monkeypatch, MetaAdsResource.CampaignStats, action_attribution_windows=action_attribution_windows
        )

        assert result.requests[0].param("action_attribution_windows") is None
        assert result.requests[0].param("use_unified_attribution_setting") is None

    @pytest.mark.parametrize(
        "action_attribution_windows, expected",
        [
            ("7d_click, 1d_view", ["7d_click", "1d_view"]),
            ("7D_Click;1d_VIEW", ["7d_click", "1d_view"]),
            ("7d_click 1d_view", ["7d_click", "1d_view"]),
            ('["7d_click", "28d_view"]', ["7d_click", "28d_view"]),
            ("7 day click, 1-day view, 28 days clicks", ["7d_click", "1d_view", "28d_click"]),
            ("7d_click, 7d_click", ["7d_click"]),
            ("dda, 7d_view_first_conversion, skan_click", ["dda", "7d_view_first_conversion", "skan_click"]),
            ("7d_click, last_touch, 2d_click", ["7d_click"]),
        ],
    )
    def test_attribution_settings_threaded_into_stats_request(
        self, monkeypatch, action_attribution_windows: str, expected: list[str]
    ) -> None:
        result = self._capture_request(
            monkeypatch,
            MetaAdsResource.CampaignStats,
            action_attribution_windows=action_attribution_windows,
            use_unified_attribution_setting="true",
        )

        # Windows are sent JSON-encoded (Meta's list-parameter shape), normalized to the values Meta
        # accepts, with unknown ones dropped; the unified-setting flag is passed through verbatim.
        assert json.loads(result.requests[0].param("action_attribution_windows") or "null") == expected
        assert result.requests[0].param("use_unified_attribution_setting") == "true"

    def test_attribution_default_sentinel_leaves_unified_setting_unset(self, monkeypatch) -> None:
        # The "use Meta's default" picker option stores an empty string; it must not be sent as a
        # value, or it would override Meta's default with a blank flag.
        result = self._capture_request(monkeypatch, MetaAdsResource.CampaignStats, use_unified_attribution_setting="")

        assert result.requests[0].param("use_unified_attribution_setting") is None

    def test_attribution_settings_not_sent_on_entity_endpoints(self, monkeypatch) -> None:
        # Entity endpoints (campaigns, ads, ...) aren't Insights calls; Meta rejects attribution
        # params there, so they must only ride on `is_stats` requests.
        result = self._capture_request(
            monkeypatch,
            MetaAdsResource.AdCreatives,
            action_attribution_windows="7d_click",
            use_unified_attribution_setting="true",
        )

        assert result.requests[0].param("action_attribution_windows") is None
        assert result.requests[0].param("use_unified_attribution_setting") is None


class TestHoistedColumns:
    """Scalar columns lifted out of the nested objects the Graph API returns."""

    def _emit_rows(self, monkeypatch, resource_name: str, rows: list[dict]) -> list[dict]:
        result = _source_driver(monkeypatch).run(
            resource_name,
            [ScriptedResponse(json={"data": rows})],
            api_version=META_ADS_API_VERSION_V26,
        )
        assert result.raised is None
        return result.rows

    @pytest.mark.parametrize(
        "endpoint,row,expected",
        [
            (
                MetaAdsResource.Ads,
                {"id": "ad-1", "creative": {"id": "creative-1"}},
                {"creative_id": "creative-1"},
            ),
            (
                MetaAdsResource.Ads,
                {"id": "ad-1"},
                {"creative_id": None},
            ),
            (
                MetaAdsResource.AdStatsByLinkUrl,
                {"ad_id": "ad-1", "link_url_asset": {"id": "asset-1", "website_url": "https://example.com/pricing"}},
                {"link_url": "https://example.com/pricing", "link_url_asset_id": "asset-1"},
            ),
        ],
    )
    def test_nested_objects_become_scalar_columns(self, monkeypatch, endpoint: str, row: dict, expected: dict) -> None:
        # The pipeline stores a nested object as a JSON string. Without these columns an ad has no
        # join key to `ad_creatives`, and spend cannot be grouped by landing page without unpacking
        # JSON, which is the whole reason the breakdown table exists.
        emitted = self._emit_rows(monkeypatch, endpoint, [row])

        assert {column: emitted[0][column] for column in expected} == expected
        # The nested field stays, because it carries more than the hoisted keys.
        assert {column: emitted[0][column] for column in row} == row


class TestSingleObjectEndpoint:
    """`GET /act_<id>` returns the account node itself, not a paged `data` list."""

    def _rows(self, monkeypatch: pytest.MonkeyPatch, response: ScriptedResponse) -> DriveResult:
        return _source_driver(monkeypatch).run(
            MetaAdsResource.AdAccount,
            [response],
            api_version=META_ADS_API_VERSION_V26,
        )

    def test_account_node_is_yielded_as_a_single_row(self, monkeypatch) -> None:
        body = {"id": "act_123", "account_id": "123", "currency": "GBP"}

        # Routing this through the list paginator would read a `data` key that is not there and
        # sync the table empty.
        result = self._rows(monkeypatch, ScriptedResponse(json=body))
        assert result.raised is None
        assert result.items == [[body]]

    def test_permanent_auth_failure_surfaces_the_actionable_message(self, monkeypatch) -> None:
        response = ScriptedResponse(status=400, json={"error": {"code": 190, "message": "Invalid OAuth access token"}})

        result = self._rows(monkeypatch, response)
        assert isinstance(result.raised, Exception)
        assert META_AUTH_ERROR_MESSAGE in str(result.raised)

    def test_field_list_omits_business_field_requiring_ungranted_scope(self) -> None:
        # `business` needs the `business_management` scope, which the Meta OAuth consent never
        # requests (`ads_read` only), so Meta 400s the whole request whenever it's asked for —
        # failing every sync of this table. `business_name` and `business_country_code` are plain
        # fields with no such requirement and must stay.
        field_names = get_meta_ads_schemas()[MetaAdsResource.AdAccount].field_names
        assert "business" not in field_names
        assert {"business_name", "business_country_code"} <= set(field_names)

    def test_field_list_omits_fields_gated_behind_business_management(self) -> None:
        # These four live in the same business_management-gated family as `business` above, but
        # each was pruned only from `AD_ACCOUNT_FIELDS` in meta_ads.py, not from this list — Meta
        # rejects the whole field set when any one field needs a scope beyond `ads_read`, so any
        # one of them sneaking back in fails every sync of this table, not just that field.
        gated_fields = {"owner", "funding_source_details", "is_prepay_account", "tos_accepted"}
        field_names = get_meta_ads_schemas()[MetaAdsResource.AdAccount].field_names
        assert gated_fields.isdisjoint(field_names)


class TestApiVersionDispatch:
    """The resolved source pin must reach the request URL — otherwise a pinned source silently
    syncs against the wrong Graph API version, the drift the pinning framework exists to prevent."""

    def _capture_url(self, monkeypatch, api_version: str) -> str:
        result = _source_driver(monkeypatch).run(
            MetaAdsResource.Campaigns,
            [ScriptedResponse(json={"data": []})],
            api_version=api_version,
        )
        assert result.raised is None
        return result.requests[0].url.split("?", 1)[0]

    @pytest.mark.parametrize("api_version", list(MetaAdsSource.supported_versions))
    def test_resolved_version_reaches_request_url(self, monkeypatch, api_version: str) -> None:
        assert (
            self._capture_url(monkeypatch, api_version) == f"https://graph.facebook.com/{api_version}/act_123/campaigns"
        )

    def test_new_sources_default_to_latest_while_previous_stays_supported(self) -> None:
        assert MetaAdsSource.default_version == META_ADS_API_VERSION_V26
        assert set(MetaAdsSource.supported_versions) == {META_ADS_API_VERSION_V25, META_ADS_API_VERSION_V26}

    def test_v25_is_deprecated_with_vendor_sunset_date(self) -> None:
        # The deprecation metadata (not just membership in `supported_versions`) drives the
        # in-product warning banner and the sunset countdown, so lock in the exact version and date.
        source = MetaAdsSource()
        assert source.get_version_deprecation(META_ADS_API_VERSION_V25) == VersionDeprecation(
            version=META_ADS_API_VERSION_V25, sunset_at=dt.date(2028, 7, 29)
        )
        # The default must never be deprecated — a pinned-off-default warning on every new source
        # would be the drift the framework prevents.
        assert source.get_version_deprecation(META_ADS_API_VERSION_V26) is None


def test_config_reads_an_empty_sync_lookback_days_as_unset() -> None:
    # The connect form submits an optional number field it leaves blank as an empty string.
    config = MetaAdsSourceConfig.from_dict(
        {"account_id": "123", "meta_ads_integration_id": 1, "sync_lookback_days": ""}
    )

    assert config.sync_lookback_days is None
