from datetime import UTC, date, datetime
from typing import Any

import pytest

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.mistral_ai._config import MistralAISourceConfig
from products.warehouse_sources.sources.mistral_ai.mistral_ai import (
    MistralAIResumeConfig,
    MistralAIRetryableError,
    MistralAIUnexpectedResponseError,
    _build_base_params,
    _extract_rows,
    _format_created_after,
)
from products.warehouse_sources.sources.mistral_ai.settings import MISTRAL_AI_ENDPOINTS
from products.warehouse_sources.sources.mistral_ai.source import MistralAISource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, route


def _driver() -> SourceDriver:
    return SourceDriver(MistralAISource(), MistralAISourceConfig(api_key="sk-x"))


class TestFormatCreatedAfter:
    @parameterized.expand(
        [
            # created/created_at come back as Unix seconds, so the watermark is usually an int.
            ("unix_int", 1_772_000_000, "2026-02-25T06:13:20Z"),
            ("utc_datetime", datetime(2026, 3, 4, 2, 58, 14, tzinfo=UTC), "2026-03-04T02:58:14Z"),
            ("naive_datetime", datetime(2026, 3, 4, 2, 58, 14), "2026-03-04T02:58:14Z"),
            ("date_value", date(2026, 3, 4), "2026-03-04T00:00:00Z"),
            ("string_passthrough", "2026-03-04T00:00:00Z", "2026-03-04T00:00:00Z"),
        ]
    )
    def test_format(self, _name: str, value: Any, expected: str) -> None:
        assert _format_created_after(value) == expected

    def test_bool_raises(self) -> None:
        # bool is an int subclass; without an explicit guard it would be read as a Unix timestamp.
        with pytest.raises(ValueError):
            _format_created_after(True)


class TestBuildBaseParams:
    def test_batch_jobs_incremental_adds_order_by_and_created_after(self) -> None:
        # order_by=created forces ascending order (API default is -created); dropping it corrupts the
        # ascending watermark. Dropping created_after silently reverts incremental to a full refresh.
        params = _build_base_params(
            MISTRAL_AI_ENDPOINTS["batch_jobs"],
            should_use_incremental_field=True,
            db_incremental_field_last_value=1_772_000_000,
        )
        assert params == {"order_by": "created", "created_after": "2026-02-25T06:13:20Z"}

    @parameterized.expand([("files",), ("agents",), ("libraries",), ("models",)])
    def test_full_refresh_endpoints_send_no_filter(self, endpoint: str) -> None:
        params = _build_base_params(
            MISTRAL_AI_ENDPOINTS[endpoint],
            should_use_incremental_field=True,
            db_incremental_field_last_value=1_772_000_000,
        )
        assert params == {}


class TestExtractRows:
    @parameterized.expand(
        [
            ("wrapped_data", "files", {"data": [{"id": "a"}], "total": 1}, [{"id": "a"}]),
            ("bare_list", "agents", [{"id": "a"}, {"id": "b"}], [{"id": "a"}, {"id": "b"}]),
            # A wrapped endpoint that actually returns a bare array must still sync its rows rather
            # than silently drop them (Mistral's list shapes aren't uniform across endpoints).
            ("bare_list_for_wrapped_endpoint", "models", [{"id": "m"}], [{"id": "m"}]),
            ("empty_wrapped", "files", {"data": []}, []),
            ("empty_bare", "agents", [], []),
        ]
    )
    def test_extract(self, _name: str, endpoint: str, body: Any, expected: list[dict]) -> None:
        assert _extract_rows(MISTRAL_AI_ENDPOINTS[endpoint], body) == expected

    @parameterized.expand(
        [
            # A 2xx with an unreadable shape must raise, not return [] — get_rows treats [] as the
            # end of pagination, so a silent [] finishes a green sync with rows missing.
            ("wrapped_missing_key", "files", {"object": "list"}),
            ("dict_for_bare_endpoint", "agents", {"data": [{"id": "a"}]}),
            ("data_key_not_a_list", "files", {"data": {"nested": "object"}}),
        ]
    )
    def test_extract_raises_on_unexpected_shape(self, _name: str, endpoint: str, body: Any) -> None:
        with pytest.raises(MistralAIUnexpectedResponseError):
            _extract_rows(MISTRAL_AI_ENDPOINTS[endpoint], body)


class TestGetRows:
    def test_unpaginated_endpoint_fetches_once(self) -> None:
        # /v1/models has no pagination; sending page/page_size or looping would be wrong.
        result = _driver().run("models", [ScriptedResponse(json={"data": [{"id": "m1"}, {"id": "m2"}]})])
        assert result.raised is None
        assert result.rows == [{"id": "m1"}, {"id": "m2"}]
        assert result.paths == ["/v1/models"]
        assert result.params("page") == [None]
        assert result.params("page_size") == [None]

    def test_resumes_from_saved_page(self) -> None:
        # Resuming re-runs earlier pages would duplicate (or, with replace, waste) work; page 0 must be skipped.
        result = _driver().run(
            "files",
            [ScriptedResponse(json={"data": [{"id": "f1"}]}), ScriptedResponse(json={"data": []})],
            resume_state=MistralAIResumeConfig(page=1),
        )
        assert result.raised is None
        assert result.rows == [{"id": "f1"}]
        assert result.params("page") == ["1", "2"]
        assert result.params("page_size") == ["100", "100"]
        assert result.saved_states == [MistralAIResumeConfig(page=2)]


class TestFetchPageRetries:
    @parameterized.expand([("rate_limited", 429), ("server_error", 503)])
    def test_retryable_statuses_are_retried(self, _name: str, status: int) -> None:
        result = _driver().run("files", [ScriptedResponse(status=status), ScriptedResponse(json={"data": []})])
        assert result.raised is None
        assert result.rows == []
        assert result.paths == ["/v1/files", "/v1/files"]

    @parameterized.expand([("rate_limited", 429), ("server_error", 503)])
    def test_a_status_that_keeps_failing_raises_the_retryable_error(self, _name: str, status: int) -> None:
        result = _driver().run("files", always(ScriptedResponse(status=status)))
        assert isinstance(result.raised, MistralAIRetryableError)
        assert f"status={status}" in str(result.raised)

    @parameterized.expand([("unauthorized", 401), ("forbidden", 403)])
    def test_client_errors_are_not_retried(self, _name: str, status: int) -> None:
        # A credential error must surface immediately (so get_non_retryable_errors fails the sync),
        # never spin through the retry budget.
        result = _driver().run("files", [ScriptedResponse(status=status, json={"error": "nope"})])
        assert isinstance(result.raised, requests.HTTPError)
        assert result.paths == ["/v1/files"]

    def test_transient_error_reraised_after_cap(self) -> None:
        result = _driver().run("files", always(ConnectionError("reset")))
        assert isinstance(result.raised, requests.ConnectionError)
        assert set(result.paths) == {"/v1/files"}
        assert len(result.requests) >= 5


class TestSourceResponse:
    @parameterized.expand(
        [
            # batch jobs force ascending order (order_by=created), so the watermark can advance per
            # page; fine-tuning has no sort param, so it must persist the watermark only at run end.
            ("models", "created", ["id"], "asc"),
            ("files", "created_at", ["id"], "asc"),
            ("batch_jobs", "created_at", ["id"], "asc"),
            ("fine_tuning_jobs", "created_at", ["id"], "desc"),
        ]
    )
    def test_partitioning_and_keys(
        self, endpoint: str, partition_key: str, primary_keys: list[str], sort_mode: str
    ) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json={"data": []})])
        assert result.raised is None
        response = result.response
        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == primary_keys
        assert response.partition_mode == "datetime"
        assert response.partition_keys == [partition_key]
        assert response.sort_mode == sort_mode


class TestObservabilitySearch:
    @staticmethod
    def _feed(key: str, ids: list[str], cursor: str | None) -> ScriptedResponse:
        return ScriptedResponse(json={key: {"results": [{"trace_id": i} for i in ids], "cursor": cursor}})

    @parameterized.expand([("traces",), ("spans",)])
    def test_incremental_walk_follows_cursor_and_filters_from(self, endpoint: str) -> None:
        result = _driver().run(
            endpoint,
            [self._feed(endpoint, ["t1", "t2"], "c1"), self._feed(endpoint, ["t3"], None)],
            incremental_field="start_time",
            db_incremental_field_last_value=datetime(2026, 3, 4, 2, 58, 14, tzinfo=UTC),
        )

        assert [r["trace_id"] for r in result.rows] == ["t1", "t2", "t3"]
        assert [r.method for r in result.requests] == ["POST", "POST"]
        assert result.params("cursor") == [None, "c1"]
        assert result.params("from") == ["2026-03-04T02:58:14Z", "2026-03-04T02:58:14Z"]
        assert result.saved_states == [MistralAIResumeConfig(cursor="c1")]

    def test_resumes_from_saved_cursor(self) -> None:
        result = _driver().run(
            "traces", [self._feed("traces", ["t3"], None)], resume_state=MistralAIResumeConfig(cursor="c1")
        )

        assert result.params("cursor") == ["c1"]
        assert [r["trace_id"] for r in result.rows] == ["t3"]


class TestFanOut:
    def test_conversation_entries_stamp_parent_and_skip_deleted_conversations(self) -> None:
        result = _driver().run(
            "conversation_entries",
            route(
                {
                    "/v1/conversations": [
                        ScriptedResponse(json=[{"id": "conv_1"}, {"id": "conv_gone"}]),
                        ScriptedResponse(json=[]),
                    ],
                    "/v1/conversations/conv_1/history": [
                        ScriptedResponse(json={"conversation_id": "conv_1", "entries": [{"id": "e1"}, {"id": "e2"}]})
                    ],
                    "/v1/conversations/conv_gone/history": [ScriptedResponse(status=404, json={"detail": "x"})],
                }
            ),
        )

        assert result.raised is None
        assert result.rows == [{"id": "e1", "conversation_id": "conv_1"}, {"id": "e2", "conversation_id": "conv_1"}]
        assert result.committed_states[-1] == MistralAIResumeConfig(remaining_parent_ids=[])

    def test_library_documents_page_until_has_more_is_false(self) -> None:
        def docs(ids: list[str], has_more: bool) -> ScriptedResponse:
            return ScriptedResponse(
                json={"pagination": {"has_more": has_more}, "data": [{"id": i, "library_id": "lib_1"} for i in ids]}
            )

        result = _driver().run(
            "library_documents",
            route(
                {
                    "/v1/libraries": [
                        ScriptedResponse(json={"data": [{"id": "lib_1"}]}),
                        ScriptedResponse(json={"data": []}),
                    ],
                    "/v1/libraries/lib_1/documents": [docs(["d1"], True), docs(["d2"], False)],
                }
            ),
        )

        assert [r["id"] for r in result.rows] == ["d1", "d2"]
        doc_requests = [r for r in result.requests if r.path.endswith("/documents")]
        assert [r.param("page") for r in doc_requests] == ["0", "1"]
        assert {r.param("sort_order") for r in doc_requests} == {"asc"}

    def test_agent_versions_page_each_agent_until_an_empty_page(self) -> None:
        def versions(agent_id: str, numbers: list[int]) -> ScriptedResponse:
            return ScriptedResponse(json=[{"id": agent_id, "version": n, "name": f"v{n}"} for n in numbers])

        result = _driver().run(
            "agent_versions",
            route(
                {
                    "/v1/agents": [
                        ScriptedResponse(json=[{"id": "ag_1"}, {"id": "ag_2"}, {"id": "ag_gone"}]),
                        ScriptedResponse(json=[]),
                    ],
                    "/v1/agents/ag_1/versions": [versions("ag_1", [0, 1]), versions("ag_1", [2]), versions("ag_1", [])],
                    "/v1/agents/ag_2/versions": [versions("ag_2", [])],
                    "/v1/agents/ag_gone/versions": [ScriptedResponse(status=404, json={"detail": "x"})],
                }
            ),
        )

        assert result.raised is None
        assert [(r["agent_id"], r["version"]) for r in result.rows] == [("ag_1", 0), ("ag_1", 1), ("ag_1", 2)]
        assert result.response is not None
        assert result.response.primary_keys == ["agent_id", "version"]
        version_requests = [r for r in result.requests if r.path == "/v1/agents/ag_1/versions"]
        assert [r.param("page") for r in version_requests] == ["0", "1", "2"]
        # The versions endpoint rejects a page_size above 100.
        assert {r.param("page_size") for r in version_requests} == {"100"}
        assert result.committed_states[-1] == MistralAIResumeConfig(remaining_parent_ids=[])

    def test_resume_skips_enumeration_and_finished_parents(self) -> None:
        result = _driver().run(
            "conversation_entries",
            [ScriptedResponse(json={"conversation_id": "conv_2", "entries": [{"id": "e9"}]})],
            resume_state=MistralAIResumeConfig(remaining_parent_ids=["conv_2"]),
        )

        assert result.paths == ["/v1/conversations/conv_2/history"]
        assert result.rows == [{"id": "e9", "conversation_id": "conv_2"}]
