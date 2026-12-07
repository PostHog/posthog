from typing import Any

import pytest

import requests

from products.warehouse_sources.sources.gemini._config import GeminiSourceConfig
from products.warehouse_sources.sources.gemini.gemini import GeminiResumeConfig, batch_row, validate_credentials
from products.warehouse_sources.sources.gemini.source import GeminiSource
from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    always,
    route,
    scripted_network,
)

API_KEY = "AIza-test-key"

# Google's standard error bodies for an unknown key and for a key without access to the API.
KEY_INVALID = {
    "error": {
        "code": 400,
        "message": "API key not valid. Please pass a valid API key.",
        "status": "INVALID_ARGUMENT",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "API_KEY_INVALID",
                "domain": "googleapis.com",
            }
        ],
    }
}
PERMISSION_DENIED = {
    "error": {"code": 403, "message": "Method doesn't allow unregistered callers.", "status": "PERMISSION_DENIED"}
}


def _driver() -> SourceDriver:
    return SourceDriver(GeminiSource(), GeminiSourceConfig(api_key=API_KEY))


def _page(key: str, *names: str, token: str | None = None, **row: Any) -> ScriptedResponse:
    body: dict[str, Any] = {key: [{"name": name, **row} for name in names]}
    if token is not None:
        body["nextPageToken"] = token
    return ScriptedResponse(json=body)


class TestGeminiLists:
    def test_walks_page_tokens_to_the_last_page_and_saves_each_token_before_its_page(self) -> None:
        result = _driver().run(
            "files",
            [
                _page("files", "files/a", token="t2", createTime="2026-12-01T10:00:00.123456Z"),
                _page("files", "files/b", token="t3", createTime="2026-12-02T10:00:00Z"),
                _page("files", "files/c", createTime="2026-12-03T10:00:00Z"),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/v1/files"] * 3
        assert result.params("pageToken") == [None, "t2", "t3"]
        assert result.params("pageSize") == ["100"] * 3
        assert [row["name"] for row in result.rows] == ["files/a", "files/b", "files/c"]
        assert result.requests[0].headers["x-goog-api-key"] == API_KEY
        assert result.saved_states == [
            GeminiResumeConfig(paginator_state={"cursor": "t2"}),
            GeminiResumeConfig(paginator_state={"cursor": "t3"}),
        ]

    def test_resume_starts_at_the_saved_page_token(self) -> None:
        result = _driver().run(
            "models",
            [_page("models", "models/gemini-2.5-flash")],
            resume_state=GeminiResumeConfig(paginator_state={"cursor": "t2"}),
        )

        assert result.raised is None
        assert result.params("pageToken") == ["t2"]
        assert [row["name"] for row in result.rows] == ["models/gemini-2.5-flash"]

    @pytest.mark.parametrize(
        "endpoint,path,page_size",
        [
            ("models", "/v1/models", "1000"),
            # Explicit context caching has no v1 route.
            ("cached_contents", "/v1beta/cachedContents", "1000"),
            ("batches", "/v1/batches", "100"),
            ("file_search_stores", "/v1/fileSearchStores", "20"),
        ],
    )
    def test_each_table_calls_its_version_and_largest_page_size(self, endpoint: str, path: str, page_size: str) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json={})])

        assert result.raised is None
        assert result.paths == [path]
        assert result.params("pageSize") == [page_size]

    @pytest.mark.parametrize("endpoint", ["files", "cached_contents", "batches", "file_search_stores"])
    def test_an_empty_body_is_a_project_with_no_rows(self, endpoint: str) -> None:
        # Google leaves out an empty list field, so a project with no rows answers `{}`.
        result = _driver().run(endpoint, [ScriptedResponse(json={})])

        assert result.raised is None
        assert result.rows == []

    @pytest.mark.parametrize(
        "status,body,reason", [(400, KEY_INVALID, "Bad Request"), (403, PERMISSION_DENIED, "Forbidden")]
    )
    def test_key_errors_fail_with_the_text_the_non_retryable_map_matches(
        self, status: int, body: dict[str, Any], reason: str
    ) -> None:
        result = _driver().run("models", always(ScriptedResponse(status=status, json=body)))

        assert result.raised is not None
        message = str(result.raised)
        assert f"{status} Client Error: {reason} for url: https://generativelanguage.googleapis.com" in message
        assert API_KEY not in message


class TestGeminiDocuments:
    def test_reads_each_stores_documents_through_every_page_and_keys_them_by_store(self) -> None:
        result = _driver().run(
            "documents",
            route(
                {
                    "/v1/fileSearchStores": [
                        _page("fileSearchStores", "fileSearchStores/s1", token="p2"),
                        _page("fileSearchStores", "fileSearchStores/s2"),
                    ],
                    "/v1/fileSearchStores/s1/documents": [
                        _page("documents", "fileSearchStores/s1/documents/d1", token="d2"),
                        _page("documents", "fileSearchStores/s1/documents/d2"),
                    ],
                    # A store with no documents answers `{}`.
                    "/v1/fileSearchStores/s2/documents": [ScriptedResponse(json={})],
                }
            ),
        )

        assert result.raised is None
        assert [(row["file_search_store"], row["name"]) for row in result.rows] == [
            ("fileSearchStores/s1", "fileSearchStores/s1/documents/d1"),
            ("fileSearchStores/s1", "fileSearchStores/s1/documents/d2"),
        ]
        assert not any(key.startswith("_file_search_stores") for row in result.rows for key in row)
        assert [(r.path, r.param("pageToken")) for r in result.requests] == [
            ("/v1/fileSearchStores", None),
            ("/v1/fileSearchStores/s1/documents", None),
            ("/v1/fileSearchStores/s1/documents", "d2"),
            ("/v1/fileSearchStores", "p2"),
            ("/v1/fileSearchStores/s2/documents", None),
        ]
        assert {r.param("pageSize") for r in result.requests} == {"20"}


class TestGeminiBatches:
    def test_the_sync_writes_the_batch_from_the_operation_metadata(self) -> None:
        operation = {
            "name": "batches/b1",
            "done": True,
            "metadata": {
                "@type": "type.googleapis.com/google.ai.generativelanguage.v1main.GenerateContentBatch",
                "name": "batches/b1",
                "model": "models/gemini-2.5-flash",
                "state": "BATCH_STATE_SUCCEEDED",
                "createTime": "2026-12-01T10:00:00Z",
                "batchStats": {"requestCount": "2", "successfulRequestCount": "2"},
                "inputConfig": {"requests": {"requests": [{"request": {"contents": []}}]}},
                "output": {"inlinedResponses": {"inlinedResponses": [{"response": {}}]}},
            },
            "response": {"@type": "type.googleapis.com/x", "inlinedResponses": {}},
        }
        result = _driver().run("batches", [ScriptedResponse(json={"operations": [operation]})])

        assert result.raised is None
        assert result.rows == [
            {
                "name": "batches/b1",
                "done": True,
                "batch_type": "GenerateContentBatch",
                "model": "models/gemini-2.5-flash",
                "state": "BATCH_STATE_SUCCEEDED",
                "createTime": "2026-12-01T10:00:00Z",
                "batchStats": {"requestCount": "2", "successfulRequestCount": "2"},
                "inputConfig": {},
                "output": {},
            }
        ]

    @pytest.mark.parametrize(
        "operation,expected",
        [
            pytest.param(
                {
                    "name": "batches/b2",
                    "metadata": {
                        "@type": "type.googleapis.com/google.ai.generativelanguage.v1main.EmbedContentBatch",
                        "inputConfig": {"fileName": "files/in"},
                        "output": {"responsesFile": "files/out"},
                    },
                },
                {
                    "name": "batches/b2",
                    "batch_type": "EmbedContentBatch",
                    "inputConfig": {"fileName": "files/in"},
                    "output": {"responsesFile": "files/out"},
                },
                id="file_based_embed_batch_keeps_its_file_names",
            ),
            pytest.param(
                {"name": "batches/b3", "done": False},
                {"name": "batches/b3", "done": False, "batch_type": None},
                id="operation_without_metadata",
            ),
            pytest.param(
                {"name": "batches/b4", "metadata": {"name": "batches/other", "displayName": "nightly", "output": None}},
                {"name": "batches/b4", "displayName": "nightly", "output": None, "batch_type": None},
                id="operation_name_wins_and_null_output_stays",
            ),
        ],
    )
    def test_batch_row_edge_cases(self, operation: dict[str, Any], expected: dict[str, Any]) -> None:
        assert batch_row(operation) == expected


class TestGeminiValidateCredentials:
    @pytest.mark.parametrize(
        "status,body,expected",
        [
            (200, {"models": [{"name": "models/gemini-2.5-flash"}], "nextPageToken": "t"}, (True, None)),
            (
                400,
                KEY_INVALID,
                (
                    False,
                    "Google didn't accept this API key. Check that it is a Gemini API key from Google AI Studio "
                    "and that the key's API restrictions allow the Generative Language API.",
                ),
            ),
            (
                403,
                PERMISSION_DENIED,
                (
                    False,
                    "Google didn't accept this API key. Check that it is a Gemini API key from Google AI Studio "
                    "and that the key's API restrictions allow the Generative Language API.",
                ),
            ),
            (503, {}, (False, "The Gemini API returned an unexpected status code (503). Try again in a few minutes.")),
        ],
    )
    def test_maps_the_one_model_probe_to_a_message(
        self, status: int, body: dict[str, Any], expected: tuple[bool, str | None]
    ) -> None:
        answer = ScriptedResponse(status=status, json=body)
        # The tracked session retries a 5xx, so a server error answers every attempt.
        with scripted_network(always(answer) if status >= 500 else [answer]) as network:
            assert validate_credentials(API_KEY, "v1") == expected

        request = network.requests_log[0]
        assert request.path == "/v1/models"
        assert request.param("pageSize") == "1"
        assert request.headers["x-goog-api-key"] == API_KEY

    def test_an_unreachable_api_is_reported(self) -> None:
        with scripted_network(always(requests.ConnectionError("down"))):
            assert validate_credentials(API_KEY, "v1") == (
                False,
                "Couldn't reach the Gemini API. Try again in a few minutes.",
            )
