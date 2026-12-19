from typing import Any

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.browserbase._config import BrowserbaseSourceConfig
from products.warehouse_sources.sources.browserbase.browserbase import BROWSERBASE_BASE_URL, validate_credentials
from products.warehouse_sources.sources.browserbase.source import BrowserbaseSource
from products.warehouse_sources.sources.sdk import RESTClientRetryableError
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network

_REPLAY_PAGE = {"pageId": "0", "url": "/v1/sessions/sess/replays/0", "startTimeMs": 0, "endTimeMs": 121382}


def _driver(api_key: str = "bb_key") -> SourceDriver:
    return SourceDriver(BrowserbaseSource(), BrowserbaseSourceConfig(api_key=api_key))


class TestGetRows:
    @parameterized.expand(
        [
            ("bare_list_endpoint", "sessions", "Required a list response body"),
            ("enveloped_endpoint", "agents", "matched nothing in the response"),
        ]
    )
    def test_unexpected_response_shape_raises(self, _name: str, endpoint: str, message: str) -> None:
        # Browserbase answers either with a bare array or with rows under `data`; neither shape is
        # present here. Raise so the sync fails loudly instead of finishing "successfully" with
        # zero rows.
        result = _driver().run(endpoint, [ScriptedResponse(json={"statusCode": 500})])

        assert isinstance(result.raised, ValueError)
        assert message in str(result.raised)

    def test_api_key_sent_via_header_auth(self) -> None:
        result = _driver("bb_test_key").run("sessions", [ScriptedResponse(json=[{"id": "sess_1"}])])

        assert result.raised is None
        assert result.requests[0].headers["x-bb-api-key"] == "bb_test_key"
        assert result.requests[0].headers["accept"] == "application/json"

    @parameterized.expand([("rate_limited", 429), ("server_error", 500), ("bad_gateway", 503)])
    def test_retryable_status_raises_after_retries(self, _name: str, status_code: int) -> None:
        result = _driver().run("sessions", always(ScriptedResponse(status=status_code, json={"error": "nope"})))

        assert isinstance(result.raised, RESTClientRetryableError)
        # 5 attempts before giving up.
        assert len(result.requests) == 5

    @parameterized.expand([("unauthorized", 401), ("forbidden", 403), ("not_found", 404)])
    def test_client_error_raises_immediately(self, _name: str, status_code: int) -> None:
        result = _driver().run("sessions", [ScriptedResponse(status=status_code, json={"error": "nope"})])

        assert isinstance(result.raised, requests.HTTPError)
        # Client errors are not retried - they can never succeed on retry.
        assert len(result.requests) == 1


class TestKeyRedaction:
    def test_source_session_redacts_key(self) -> None:
        # The API key must be masked in tracked HTTP logs/samples, not left recoverable from a bucket.
        result = _driver("bb_secret").run("sessions", [ScriptedResponse(json=[])])

        assert result.raised is None
        assert result.session_options[0]["redact_values"] == ("bb_secret",)
        # Response bodies carry arbitrary customer userMetadata the scrubbers can't recognise.
        assert result.session_options[0]["capture"] is False

    def test_validate_credentials_redacts_key(self) -> None:
        with scripted_network([ScriptedResponse()]) as network:
            assert validate_credentials("bb_secret") is True

        assert network.session_options[0]["redact_values"] == ("bb_secret",)
        assert network.session_options[0]["capture"] is False


class TestValidateCredentials:
    def test_probes_projects_with_key_header(self) -> None:
        with scripted_network([ScriptedResponse()]) as network:
            assert validate_credentials("bb_key") is True

        assert network.requests_log[0].url == f"{BROWSERBASE_BASE_URL}/projects"
        assert network.requests_log[0].headers["x-bb-api-key"] == "bb_key"


class TestCursorPagination:
    def test_follows_next_cursor_until_it_is_null(self) -> None:
        # Without the cursor wired to `nextCursor`/`cursor` a sync silently stops after one page.
        result = _driver().run(
            "agent_runs",
            [
                ScriptedResponse(json={"data": [{"runId": "run_1"}], "limit": 1000, "nextCursor": "cur_2"}),
                ScriptedResponse(json={"data": [{"runId": "run_2"}], "limit": 1000, "nextCursor": None}),
            ],
        )

        assert result.raised is None
        assert result.rows == [{"runId": "run_1"}, {"runId": "run_2"}]
        assert len(result.requests) == 2
        assert result.params("cursor") == [None, "cur_2"]
        # Ask for the largest page the endpoint allows, so a sync makes as few round trips as it can.
        assert result.params("limit") == ["1000", "1000"]


class TestOffsetPagination:
    @parameterized.expand([("functions",), ("function_builds",)])
    def test_follows_offset_until_total_is_reached(self, endpoint: str) -> None:
        # Without the offset paginator a sync silently stops after the first 100 rows.
        page = [{"id": f"row_{i}"} for i in range(100)]
        result = _driver().run(
            endpoint,
            [
                ScriptedResponse(json={"data": page, "total": 101}),
                ScriptedResponse(json={"data": [{"id": "row_100"}], "total": 101}),
            ],
        )

        assert result.raised is None
        assert len(result.rows) == 101
        assert result.params("offset") == ["0", "100"]
        assert result.params("limit") == ["100", "100"]


class TestFanout:
    def test_project_usage_yields_one_row_per_project_keyed_by_project(self) -> None:
        # The usage body is a bare object with no id of its own, so without the parent id copied
        # down the table has no key and no way to tell whose usage a row is.
        result = _driver().run(
            "project_usage",
            [
                ScriptedResponse(json=[{"id": "proj_1"}, {"id": "proj_2"}]),
                ScriptedResponse(json={"browserMinutes": 12, "proxyBytes": 345}),
                ScriptedResponse(json={"browserMinutes": 67, "proxyBytes": 890}),
            ],
        )

        assert result.raised is None
        assert result.rows == [
            {"browserMinutes": 12, "proxyBytes": 345, "projectId": "proj_1"},
            {"browserMinutes": 67, "proxyBytes": 890, "projectId": "proj_2"},
        ]
        assert result.urls[1:] == [
            f"{BROWSERBASE_BASE_URL}/projects/proj_1/usage",
            f"{BROWSERBASE_BASE_URL}/projects/proj_2/usage",
        ]

    def test_session_logs_fan_out_binds_the_session_id(self) -> None:
        result = _driver().run(
            "session_logs",
            [
                ScriptedResponse(json=[{"id": "sess_1"}]),
                ScriptedResponse(json=[{"sessionId": "sess_1", "pageId": 1, "method": "Page.navigate"}]),
            ],
        )

        assert result.raised is None
        assert result.rows == [{"sessionId": "sess_1", "pageId": 1, "method": "Page.navigate"}]
        assert result.urls[1] == f"{BROWSERBASE_BASE_URL}/sessions/sess_1/logs"

    @parameterized.expand(
        [
            ("session_logs", None, {"pageId": 1, "method": "Page.navigate", "timestamp": 1}, 410),
            ("downloads", "downloads", {"id": "download_1", "createdAt": "2026-01-01T00:00:00Z"}, 410),
            ("session_replay_pages", "pages", _REPLAY_PAGE, 410),
            # An unrecorded session, or one past recording retention, answers 404 "Replay not found".
            ("session_replay_pages", "pages", _REPLAY_PAGE, 404),
        ]
    )
    def test_session_fanout_skips_sessions_without_data(
        self, endpoint: str, data_selector: str | None, row: dict[str, Any], status: int
    ) -> None:
        body: Any = {data_selector: [dict(row)], "total": 1} if data_selector else [dict(row)]
        result = _driver().run(
            endpoint,
            [
                ScriptedResponse(json=[{"id": "sess_1"}, {"id": "sess_missing"}, {"id": "sess_2"}]),
                ScriptedResponse(json=body),
                ScriptedResponse(status=status, json={"message": "Not available"}),
                ScriptedResponse(json=body),
            ],
        )

        assert result.raised is None
        assert result.rows == [{**row, "sessionId": "sess_1"}, {**row, "sessionId": "sess_2"}]

    def test_session_replay_pages_request_each_session_replay(self) -> None:
        result = _driver().run(
            "session_replay_pages",
            [
                ScriptedResponse(json=[{"id": "sess_1"}]),
                ScriptedResponse(json={"pages": [dict(_REPLAY_PAGE)], "pageCount": 1}),
            ],
        )

        assert result.raised is None
        assert result.rows == [{**_REPLAY_PAGE, "sessionId": "sess_1"}]
        assert result.paths[1] == "/v1/sessions/sess_1/replays"

    def test_function_build_logs_bind_the_build_id_and_skip_expired_builds(self) -> None:
        # Log lines carry no id, so without the build id copied down two builds' identical lines
        # would merge into one row.
        log_line = {"message": "Bundling entrypoint", "timestamp": 1767225600000}
        result = _driver().run(
            "function_build_logs",
            [
                ScriptedResponse(
                    json={"data": [{"id": "build_1"}, {"id": "build_old"}, {"id": "build_2"}], "total": 3}
                ),
                ScriptedResponse(json={"logs": [dict(log_line)], "total": 1}),
                ScriptedResponse(status=404, json={"message": "Build not found"}),
                ScriptedResponse(json={"logs": [dict(log_line)], "total": 1}),
            ],
        )

        assert result.raised is None
        assert result.rows == [{**log_line, "buildId": "build_1"}, {**log_line, "buildId": "build_2"}]
        assert result.paths == [
            "/v1/functions/builds",
            "/v1/functions/builds/build_1/logs",
            "/v1/functions/builds/build_old/logs",
            "/v1/functions/builds/build_2/logs",
        ]

    def test_agent_run_messages_fetch_every_message_of_each_run(self) -> None:
        # Without `all`, the API returns only the first 20 messages of a run. Message ids are only
        # unique within a run, so each row must carry the run id for its key.
        result = _driver().run(
            "agent_run_messages",
            [
                ScriptedResponse(json={"data": [{"runId": "run_1"}], "nextCursor": None}),
                ScriptedResponse(
                    json={
                        "data": [{"id": "m1", "createdAt": "2026-01-01T00:00:00Z", "message": {"role": "assistant"}}],
                        "nextSince": "m1",
                    }
                ),
            ],
        )

        assert result.raised is None
        assert result.rows == [
            {"id": "m1", "createdAt": "2026-01-01T00:00:00Z", "message": {"role": "assistant"}, "runId": "run_1"}
        ]
        assert result.paths[1] == "/v1/agents/runs/run_1/messages"
        assert result.params("all") == [None, "true"]

    def test_downloads_bind_session_id_and_page_by_offset(self) -> None:
        page = [{"id": f"dl_{i}"} for i in range(100)]
        result = _driver().run(
            "downloads",
            [
                ScriptedResponse(json=[{"id": "sess_1"}]),
                ScriptedResponse(json={"downloads": page, "total": 101, "limit": 100, "offset": 0}),
                ScriptedResponse(json={"downloads": [{"id": "dl_100"}], "total": 101, "limit": 100, "offset": 100}),
            ],
        )

        assert result.raised is None
        assert len(result.rows) == 101
        assert {row["sessionId"] for row in result.rows} == {"sess_1"}
        assert result.params("sessionId") == [None, "sess_1", "sess_1"]
        assert result.params("offset") == [None, "0", "100"]

    def test_function_invocations_walk_functions_then_versions(self) -> None:
        # Invocations can only be listed per version, and versions only per function.
        result = _driver().run(
            "function_invocations",
            [
                ScriptedResponse(json={"data": [{"id": "fn_1"}], "total": 1}),
                ScriptedResponse(json={"results": [{"id": "ver_1"}, {"id": "ver_2"}], "total": 2}),
                ScriptedResponse(json={"results": [{"id": "inv_1", "versionId": "ver_1"}], "total": 1}),
                ScriptedResponse(json={"results": [], "total": 0}),
            ],
        )

        assert result.raised is None
        assert result.rows == [{"id": "inv_1", "versionId": "ver_1"}]
        assert result.paths == [
            "/v1/functions",
            "/v1/functions/fn_1/versions",
            "/v1/functions/versions/ver_1/invocations",
            "/v1/functions/versions/ver_2/invocations",
        ]


class TestBrowserbaseSource:
    @parameterized.expand(
        [
            ("sessions", ["id"], "createdAt"),
            ("projects", ["id"], "createdAt"),
            ("agents", ["agentId"], "createdAt"),
            ("agent_runs", ["runId"], "createdAt"),
            # Fan-out children carry no id of their own, so the parent id is part of the key.
            ("project_usage", ["projectId"], None),
            ("session_logs", ["sessionId", "pageId", "method", "timestamp"], None),
            ("agent_run_messages", ["runId", "id"], "createdAt"),
            ("downloads", ["sessionId", "id"], "createdAt"),
            ("functions", ["id"], "createdAt"),
            ("function_invocations", ["id"], "createdAt"),
            ("session_replay_pages", ["sessionId", "pageId"], None),
            ("function_builds", ["id"], "createdAt"),
            ("function_build_logs", ["buildId", "timestamp", "message"], None),
        ]
    )
    def test_source_response_shape(self, endpoint: str, primary_keys: list[str], partition_key: str | None) -> None:
        if endpoint in {"agents", "agent_runs", "agent_run_messages"}:
            body: Any = {"data": [], "nextCursor": None}
        elif endpoint in {"functions", "function_invocations", "function_builds", "function_build_logs"}:
            body = {"data": [], "total": 0}
        else:
            body = []
        result = _driver().run(endpoint, [ScriptedResponse(json=body)])

        assert result.raised is None
        assert result.response is not None
        assert result.response.name == endpoint
        assert result.response.primary_keys == primary_keys
        # Partition on the stable creation timestamp, never updatedAt.
        assert result.response.partition_keys == ([partition_key] if partition_key else None)
        assert result.response.partition_mode == ("datetime" if partition_key else None)
