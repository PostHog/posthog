from datetime import UTC, date, datetime
from typing import Any

import pytest
from unittest import mock

from products.warehouse_sources.sources.sdk import WorkerShuttingDownError
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    UnexpectedRequest,
    always,
    route,
    scripted_network,
)
from products.warehouse_sources.sources.sumo_logic import sumo_logic as sl
from products.warehouse_sources.sources.sumo_logic._config import SumoLogicSourceConfig
from products.warehouse_sources.sources.sumo_logic.settings import SUMO_LOGIC_ENDPOINTS
from products.warehouse_sources.sources.sumo_logic.source import SumoLogicSource
from products.warehouse_sources.sources.sumo_logic.sumo_logic import (
    SumoLogicResumeConfig,
    _message_row,
    _to_epoch_ms,
    base_url,
    validate_credentials,
)


def _response(json_data: Any = None, status: int = 200) -> ScriptedResponse:
    return ScriptedResponse(status=status, json=json_data)


def _driver() -> SourceDriver:
    return SourceDriver(SumoLogicSource(), SumoLogicSourceConfig(access_id="id", access_key="key", deployment="us1"))


class TestBaseUrl:
    @pytest.mark.parametrize(
        ("deployment", "expected"),
        [
            ("us1", "https://api.sumologic.com/api"),
            ("eu", "https://api.eu.sumologic.com/api"),
            ("jp", "https://api.jp.sumologic.com/api"),
            # Unknown / spoofed deployments fall back to the default US1 host.
            ("evil.example.com", "https://api.sumologic.com/api"),
            (None, "https://api.sumologic.com/api"),
        ],
    )
    def test_base_url(self, deployment: Any, expected: str) -> None:
        assert base_url(deployment) == expected


class TestToEpochMs:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (datetime(2026, 1, 1, tzinfo=UTC), 1767225600000),
            (datetime(2026, 1, 1), 1767225600000),  # naive treated as UTC
            (date(2026, 1, 1), 1767225600000),
            (1767225600000, 1767225600000),
            ("2026-01-01T00:00:00", 1767225600000),
        ],
    )
    def test_to_epoch_ms(self, value: Any, expected: int) -> None:
        assert _to_epoch_ms(value) == expected


class TestMessageRow:
    @pytest.mark.parametrize("raw_time", [None, "not-a-number"])
    def test_unparseable_message_time_is_none(self, raw_time: Any) -> None:
        message = {"map": {"_messageid": "-9"}}
        if raw_time is not None:
            message["map"]["_messagetime"] = raw_time
        assert _message_row(message)["message_time"] is None


class TestValidateCredentials:
    @pytest.mark.parametrize(
        ("status_code", "expected_valid"),
        [
            # 403 = genuine key missing the probed capability; must not block source creation.
            (403, True),
        ],
    )
    def test_status_mapping(self, status_code: int, expected_valid: bool) -> None:
        with scripted_network(always(_response({}, status=status_code))):
            is_valid, error = validate_credentials("us1", "id", "key")

        assert is_valid is expected_valid
        if expected_valid:
            assert error is None
        else:
            assert error is not None


class TestCredentialRedaction:
    def test_connections_drop_webhook_secrets_but_keep_metadata(self) -> None:
        # A connection's destination URL carries the webhook auth token (Slack/PagerDuty put the
        # secret in the URL itself) and header fields can carry an Authorization credential; a
        # warehouse reader must never see them, only the connection's non-secret metadata.
        result = _driver().run(
            "connections",
            [
                _response(
                    {
                        "data": [
                            {
                                "id": "c1",
                                "name": "prod-alerts",
                                "type": "WebhookConnection",
                                "description": "Slack alerts",
                                "url": "https://hooks.slack.com/services/T00/B00/secret-token",
                                "headers": [{"name": "Authorization", "value": "Bearer secret"}],
                                "customHeaders": {"X-Api-Key": "secret"},
                                "defaultPayload": "{...}",
                            }
                        ],
                        "next": None,
                    }
                )
            ],
        )

        assert result.items == [
            [{"id": "c1", "name": "prod-alerts", "type": "WebhookConnection", "description": "Slack alerts"}]
        ]

    def test_monitors_drop_nested_notification_payload_overrides(self) -> None:
        # A monitor's notification payload overrides live below the top level (under the
        # `notifications` list) and can carry destination credentials, so the shallow key filter
        # can't reach them; they must be stripped while the rest of the notification routing stays.
        result = _driver().run(
            "monitors",
            [
                _response(
                    [
                        {
                            "item": {
                                "id": "m1",
                                "name": "high-errors",
                                "notifications": [
                                    {
                                        "notification": {
                                            "connectionType": "Webhook",
                                            "connectionId": "conn-1",
                                            "payloadOverride": '{"token": "secret"}',
                                            "resolutionPayloadOverride": '{"token": "secret"}',
                                        },
                                        "runForTriggerTypes": ["Critical"],
                                    }
                                ],
                            },
                            "path": "/m/m1",
                        }
                    ]
                )
            ],
        )

        assert result.items == [
            [
                {
                    "id": "m1",
                    "name": "high-errors",
                    "notifications": [
                        {
                            "notification": {"connectionType": "Webhook", "connectionId": "conn-1"},
                            "runForTriggerTypes": ["Critical"],
                        }
                    ],
                    "path": "/m/m1",
                }
            ]
        ]

    @pytest.mark.parametrize(
        ("endpoint", "page", "expected"),
        [
            (
                # A scheduled search's webhook notification can carry the destination credentials in
                # its `payload` override, below the top level.
                "log_searches",
                {
                    "logSearches": [
                        {
                            "id": "ls1",
                            "name": "errors",
                            "schedule": {
                                "scheduleType": "1Hour",
                                "notification": {
                                    "taskType": "WebhookSearchNotificationSyncDefinition",
                                    "webhookId": "wh-1",
                                    "payload": '{"token": "secret"}',
                                },
                            },
                        }
                    ]
                },
                {
                    "id": "ls1",
                    "name": "errors",
                    "schedule": {
                        "scheduleType": "1Hour",
                        "notification": {"taskType": "WebhookSearchNotificationSyncDefinition", "webhookId": "wh-1"},
                    },
                },
            ),
            (
                # The effective configuration YAML of a remotely managed collector can hold exporter
                # credentials.
                "ot_collectors",
                {"data": [{"id": "ot-1", "name": "edge", "effectiveConfig": {"cfg-1": "ZXhwb3J0ZXJzOiB7fQ=="}}]},
                {"id": "ot-1", "name": "edge"},
            ),
        ],
    )
    def test_drops_credential_bearing_fields(
        self, endpoint: str, page: dict[str, Any], expected: dict[str, Any]
    ) -> None:
        result = _driver().run(endpoint, [_response(page)])

        assert result.items == [[expected]]


class TestTokenPagination:
    @pytest.mark.parametrize(
        ("endpoint", "path", "data_key", "token_key"),
        [
            ("users", "/api/v1/users", "data", "next"),
            # Saved log searches return their continuation token under `token`, not `next`.
            ("log_searches", "/api/v1/logSearches", "logSearches", "token"),
            ("metrics_searches", "/api/v2/metricsSearches", "metricsSearches", "next"),
            ("budget_usages", "/api/v1/budgets/usage", "data", "next"),
            ("macros", "/api/v2/macros", "data", "next"),
        ],
    )
    def test_yields_pages_saves_token_after_yield_and_sends_it(
        self, endpoint: str, path: str, data_key: str, token_key: str
    ) -> None:
        result = _driver().run(
            endpoint,
            [
                _response({data_key: [{"id": "r1"}], token_key: "tok-2"}),
                _response({data_key: [{"id": "r2"}], token_key: None}),
            ],
        )

        assert result.items == [[{"id": "r1"}], [{"id": "r2"}]]
        assert [s.token for s in result.saved_states] == ["tok-2"]
        assert result.params("token") == [None, "tok-2"]
        assert [r.path for r in result.requests] == [path, path]

    def test_ot_collectors_page_with_a_post_body(self) -> None:
        page_size = SUMO_LOGIC_ENDPOINTS["ot_collectors"].page_size

        result = _driver().run(
            "ot_collectors",
            [
                _response({"data": [{"id": "ot-1"}], "next": "tok-2"}),
                _response({"data": [{"id": "ot-2"}]}),
            ],
        )

        assert result.items == [[{"id": "ot-1"}], [{"id": "ot-2"}]]
        assert [s.token for s in result.saved_states] == ["tok-2"]
        assert [(r.method, r.path, r.query, r.json()) for r in result.requests] == [
            ("POST", "/api/v1/otCollectors", {}, {"limit": page_size}),
            ("POST", "/api/v1/otCollectors", {}, {"limit": page_size, "next": "tok-2"}),
        ]

    def test_ot_collectors_resume_from_saved_token(self) -> None:
        result = _driver().run(
            "ot_collectors",
            [_response({"data": [{"id": "ot-9"}]})],
            resume_state=SumoLogicResumeConfig(token="tok-9"),
        )

        assert result.requests[0].json()["next"] == "tok-9"
        assert result.items == [[{"id": "ot-9"}]]


class TestOffsetPagination:
    @pytest.mark.parametrize(
        ("endpoint", "expected_path", "expected_query"),
        [
            ("monitors", "/api/v1/monitors/search", "type:monitor"),
            ("parsers", "/api/v1/parsers/search", "type:parser"),
        ],
    )
    def test_advances_offset_and_terminates_on_short_page(
        self, endpoint: str, expected_path: str, expected_query: str
    ) -> None:
        page_size = SUMO_LOGIC_ENDPOINTS[endpoint].page_size

        result = _driver().run(
            endpoint,
            [
                _response([{"item": {"id": i}, "path": f"/m/{i}"} for i in range(page_size)]),
                _response([{"item": {"id": "last"}, "path": "/m/last"}]),
            ],
        )

        assert len(result.items) == 2
        assert result.items[0][0] == {"id": 0, "path": "/m/0"}
        assert result.items[1] == [{"id": "last", "path": "/m/last"}]
        assert [s.offset for s in result.saved_states] == [page_size]
        assert [r.path for r in result.requests] == [expected_path, expected_path]
        assert result.requests[1].param("offset") == str(page_size)
        assert result.requests[1].param("query") == expected_query


class TestCollectorFanOut:
    def test_rows_carry_collector_id_and_drop_ingestion_url(self) -> None:
        # An HTTP source's `url` is itself a bearer credential for log ingestion, so it must be
        # redacted even though it arrives via the collector fan-out path; the parent collector id
        # is still stitched onto every row.
        result = _driver().run(
            "collector_sources",
            route(
                {
                    "/v1/collectors": [_response({"collectors": [{"id": 1}, {"id": 2}]})],
                    "/v1/collectors/1/sources": [
                        _response(
                            {
                                "sources": [
                                    {
                                        "id": 10,
                                        "name": "s10",
                                        "url": "https://collectors.sumologic.com/receiver/secret",
                                    }
                                ]
                            }
                        )
                    ],
                    "/v1/collectors/2/sources": [_response({"sources": [{"id": 10, "name": "other-s10"}]})],
                }
            ),
        )

        assert result.items == [
            [
                {"id": 10, "name": "s10", "collector_id": 1},
                {"id": 10, "name": "other-s10", "collector_id": 2},
            ]
        ]


class TestSloSliStatuses:
    def test_walks_slo_pages_and_fetches_sli_for_slos_only(self) -> None:
        page_size = SUMO_LOGIC_ENDPOINTS["slos"].page_size
        first_page = [{"item": {"id": "folder-1", "contentType": "Folder"}, "path": "/slos/f"}] + [
            {"item": {"id": f"slo-{i}", "contentType": "Slo"}, "path": f"/slos/{i}"} for i in range(page_size - 1)
        ]
        # The last page holds only a folder, so it needs no SLI request.
        pages = {"0": first_page, str(page_size): [{"item": {"id": "folder-2", "contentType": "Folder"}}]}
        sli_ids: list[list[str]] = []

        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/v1/slos/search"):
                assert request.param("query") == "type:slo"
                return _response(pages[request.param("offset") or "0"])
            if request.path.endswith("/v1/slos/sli"):
                ids = (request.param("ids") or "").split(",")
                sli_ids.append(ids)
                return _response({slo_id: {"status": "Success", "sliPercentage": 99.5} for slo_id in ids})
            raise UnexpectedRequest(f"unexpected request {request.method} {request.url}")

        result = _driver().run("slo_sli_statuses", handler)

        assert result.raised is None
        assert sli_ids == [[f"slo-{i}" for i in range(page_size - 1)]]
        assert len(result.rows) == page_size - 1
        assert result.rows[0] == {"slo_id": "slo-0", "status": "Success", "sliPercentage": 99.5}
        assert [s.offset for s in result.saved_states] == [page_size]

    def test_resumes_from_saved_offset(self) -> None:
        result = _driver().run(
            "slo_sli_statuses",
            route(
                {
                    "/v1/slos/search": [_response([{"item": {"id": "slo-9", "contentType": "Slo"}}])],
                    "/v1/slos/sli": [_response({"slo-9": {"status": "InProgress", "progressPercentage": 40.0}})],
                }
            ),
            resume_state=SumoLogicResumeConfig(offset=200),
        )

        assert result.requests[0].param("offset") == "200"
        assert result.rows == [{"slo_id": "slo-9", "status": "InProgress", "progressPercentage": 40.0}]


class TestContentFolders:
    def _folder(self, folder_id: str, parent_id: str, children: list[dict[str, Any]]) -> ScriptedResponse:
        return _response({"id": folder_id, "name": f"name-{folder_id}", "parentId": parent_id, "children": children})

    @pytest.mark.parametrize(
        ("deleted_folder", "expected_ids", "expect_raise"),
        [
            (None, ["p", "a", "b", "a1"], False),
            # A subfolder deleted after its parent was read is skipped; the walk continues.
            ("a", ["p", "b"], False),
            # The root of the walk missing is a real failure, not a race.
            ("personal", [], True),
        ],
    )
    def test_walks_folder_tree_breadth_first(
        self, deleted_folder: str | None, expected_ids: list[str], expect_raise: bool
    ) -> None:
        folders = {
            "personal": self._folder(
                "p",
                "root",
                [
                    {"id": "a", "itemType": "Folder"},
                    {"id": "dash-1", "itemType": "Dashboard"},
                    {"id": "b", "itemType": "Folder"},
                ],
            ),
            # `p` points back at the personal folder; it must not be read twice.
            "a": self._folder("a", "p", [{"id": "a1", "itemType": "Folder"}, {"id": "p", "itemType": "Folder"}]),
            "b": self._folder("b", "p", [{"id": "search-1", "itemType": "Search"}]),
            "a1": self._folder("a1", "a", []),
        }
        fetched: list[str] = []

        def handler(request: RecordedRequest) -> ScriptedResponse:
            folder_id = request.path.rsplit("/", 1)[-1]
            fetched.append(folder_id)
            if folder_id == deleted_folder:
                return _response({"errors": [{"code": "content:not_found"}]}, status=404)
            if folder_id not in folders:
                raise UnexpectedRequest(f"unexpected request {request.method} {request.url}")
            return folders[folder_id]

        result = _driver().run("content_folders", handler)

        assert [row["id"] for row in result.rows] == expected_ids
        assert all("children" not in row for row in result.rows)
        assert fetched.count("personal") == 1
        if expect_raise:
            assert result.raised is not None
        else:
            assert result.raised is None


class FakeSearchJobApi:
    """Fakes the submit/poll/fetch/delete Search Job flow, recording created jobs and deletions."""

    def __init__(self, message_count_per_job: list[int]) -> None:
        self.message_count_per_job = message_count_per_job
        self.created_jobs: list[dict[str, Any]] = []
        self.deleted_job_ids: list[str] = []
        self.fetched_message_job_ids: list[str] = []

    def _count(self, job_id: str) -> int:
        return self.message_count_per_job[int(job_id) - 1]

    def __call__(self, request: RecordedRequest) -> ScriptedResponse:
        method, path = request.method, request.path
        if method == "POST" and path.endswith("/v1/search/jobs"):
            self.created_jobs.append(request.json())
            return _response({"id": str(len(self.created_jobs))})
        if method == "DELETE":
            self.deleted_job_ids.append(path.rsplit("/", 1)[-1])
            return _response(None, status=204)
        if method == "GET" and path.endswith("/messages"):
            job_id = path.split("/")[-2]
            self.fetched_message_job_ids.append(job_id)
            offset = int(request.param("offset") or 0)
            count = self._count(job_id)
            messages = [
                {"map": {"_messageid": f"{job_id}-{i}", "_messagetime": "1767225600000"}} for i in range(offset, count)
            ]
            return _response({"messages": messages})
        if method == "GET":
            job_id = path.rsplit("/", 1)[-1]
            return _response({"state": "DONE GATHERING RESULTS", "messageCount": self._count(job_id)})
        raise UnexpectedRequest(f"unexpected request {method} {request.url}")


class TestLogSearchJobs:
    ONE_HOUR_MS = 3_600_000

    def test_resumes_from_saved_window_start(self) -> None:
        resume_start = int(datetime.now(UTC).timestamp() * 1000) - 10 * 60 * 1000
        api = FakeSearchJobApi(message_count_per_job=[1])

        _driver().run(
            "logs",
            api,
            resume_state=SumoLogicResumeConfig(log_window_start_ms=resume_start),
            incremental_field="message_time",
            db_incremental_field_last_value=0,
        )

        assert api.created_jobs[0]["from"] == resume_start

    def test_window_at_message_cap_is_split_without_fetching(self) -> None:
        # Job 1 (the full window) hits the cap; jobs 2 and 3 (the halves) fit.
        api = FakeSearchJobApi(message_count_per_job=[2, 1, 1])
        watermark = int(datetime.now(UTC).timestamp() * 1000) - 60 * 60 * 1000

        with mock.patch.object(sl, "SEARCH_JOB_MAX_MESSAGES", 2):
            result = _driver().run(
                "logs",
                api,
                incremental_field="message_time",
                db_incremental_field_last_value=watermark,
            )

        assert len(api.created_jobs) == 3
        first, first_half, second_half = api.created_jobs
        assert first_half["from"] == first["from"]
        assert first_half["to"] == second_half["from"]
        assert second_half["to"] == first["to"]
        # The capped job was deleted without its messages being fetched.
        assert "1" not in api.fetched_message_job_ids
        assert api.deleted_job_ids[0] == "1"
        assert len(result.rows) == 2

    def test_cancelled_job_raises(self) -> None:
        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.method == "POST":
                return _response({"id": "1"})
            return _response({"state": "CANCELLED"})

        result = _driver().run(
            "logs",
            handler,
            incremental_field="message_time",
            db_incremental_field_last_value=int(datetime.now(UTC).timestamp() * 1000) - 60_000,
        )

        assert isinstance(result.raised, ValueError)
        assert "cancelled" in str(result.raised)

    @pytest.mark.parametrize(
        ("shutting_down", "expected_error", "expected_message"),
        [
            (False, sl.SumoLogicRetryableError, "did not complete within 1800s"),
            (True, WorkerShuttingDownError, "import_data_activity"),
        ],
    )
    def test_a_job_that_the_poll_leaves_is_deleted(
        self, shutting_down: bool, expected_error: type[Exception], expected_message: str
    ) -> None:
        deleted: list[str] = []

        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.method == "POST":
                return _response({"id": "7"})
            if request.method == "DELETE":
                deleted.append(request.path)
                return _response(None, status=204)
            return _response({"state": "GATHERING RESULTS"})

        def safe_point() -> None:
            if shutting_down:
                raise WorkerShuttingDownError("activity-1", "import_data_activity", "queue", 1, None, None)

        with scripted_network(handler), pytest.raises(expected_error, match=expected_message):
            fetch = sl._make_fetch(sl._make_session("id", "key"), mock.MagicMock())
            sl._submit_and_poll_search_job(fetch, base_url("us1"), "*", 0, 60_000, mock.MagicMock(), safe_point)

        assert deleted == ["/api/v1/search/jobs/7"]

    def test_watermark_in_future_yields_nothing(self) -> None:
        api = FakeSearchJobApi(message_count_per_job=[])

        result = _driver().run(
            "logs",
            api,
            incremental_field="message_time",
            db_incremental_field_last_value=int(datetime.now(UTC).timestamp() * 1000) + 60 * 60 * 1000,
        )

        assert result.rows == []
        assert api.created_jobs == []


class TestSumoLogicSourceResponse:
    @pytest.mark.parametrize(
        ("endpoint", "expected_pks", "expected_sort_mode", "expect_partition"),
        [
            ("logs", ["_messageid", "_messagetime"], "desc", True),
            ("users", ["id"], "asc", False),
            ("collector_sources", ["collector_id", "id"], "asc", False),
            ("health_events", ["eventId"], "asc", False),
        ],
    )
    def test_source_response_shape(
        self, endpoint: str, expected_pks: list[str], expected_sort_mode: str, expect_partition: bool
    ) -> None:
        response = _driver().run(endpoint, []).response
        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == expected_pks
        assert response.sort_mode == expected_sort_mode
        if expect_partition:
            assert response.partition_mode == "datetime"
            assert response.partition_keys == ["message_time"]
        else:
            assert response.partition_mode is None
            assert response.partition_keys is None
