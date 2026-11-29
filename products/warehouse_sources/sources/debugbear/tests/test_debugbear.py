from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from unittest.mock import MagicMock

from requests.exceptions import (
    ConnectionError as RequestsConnectionError,
    HTTPError,
)

from products.warehouse_sources.sources.debugbear._config import DebugbearSourceConfig
from products.warehouse_sources.sources.debugbear.debugbear import (
    _date_only,
    _flatten_page_metrics_item,
    _flatten_rum_metrics,
    _iter_annotations_for_project,
    _iter_page_metrics_for_project,
    _iter_pages,
    _iter_projects,
    _iter_rum_metrics_for_project,
    _iter_rum_page_views_for_project,
    _parse_datetime,
    debugbear_source,
    validate_credentials,
)
from products.warehouse_sources.sources.debugbear.source import DebugbearSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


def _response(json_body: Any, status_code: int = 200) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = json_body
    if status_code >= 400:
        response.raise_for_status.side_effect = HTTPError(f"{status_code} Client Error", response=response)
    else:
        response.raise_for_status.side_effect = None
    return response


class TestFlattenPageMetricsItem:
    def test_missing_analysis_date_returns_none(self) -> None:
        project = {"id": "p1"}
        item = {"page": {"id": "pg1"}, "metrics": {"performance.score": 0.9}}

        assert _flatten_page_metrics_item(project, item) is None


class TestDateOnly:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("2024-01-10T19:06:42.201Z", "2024-01-10"),
            ("2024-01-10", "2024-01-10"),
            ("", None),
        ],
    )
    def test_date_only(self, value: str, expected: str | None) -> None:
        assert _date_only(value) == expected


class TestParseDatetime:
    def test_invalid_string_returns_none(self) -> None:
        assert _parse_datetime("not-a-date") is None

    def test_datetime_passthrough(self) -> None:
        value = datetime(2024, 1, 1, tzinfo=UTC)
        assert _parse_datetime(value) == value


class TestValidateCredentials:
    @pytest.mark.parametrize(
        ("status_code", "expected_valid"),
        [
            (200, True),
        ],
    )
    def test_status_code_mapping(self, status_code: int, expected_valid: bool) -> None:
        with scripted_network(always(ScriptedResponse(status=status_code, json=[]))) as network:
            is_valid, error = validate_credentials("test-key")

        assert {request.path for request in network.requests_log} == {"/api/v1/projects"}
        assert is_valid is expected_valid
        if not expected_valid:
            assert error

    def test_request_exception_is_reported(self) -> None:
        with scripted_network(always(RequestsConnectionError("boom"))) as network:
            is_valid, error = validate_credentials("test-key")

        assert {request.path for request in network.requests_log} == {"/api/v1/projects"}
        assert is_valid is False
        assert "boom" in str(error)


class TestSessionFactory:
    def test_session_disables_redirects_so_api_key_is_not_replayed(self) -> None:
        # The API key rides in a custom `x-api-key` header, which `requests` would replay
        # across a cross-origin redirect — so the tracked session must never follow redirects.
        with scripted_network([ScriptedResponse(json=[])]) as network:
            validate_credentials("test-key")

        assert network.session_options == [{"redact_values": ("test-key",), "allow_redirects": False}]


class TestIterProjects:
    def test_non_list_response_returns_empty(self) -> None:
        session = MagicMock()
        session.get.return_value = _response({"error": "nope"})

        assert _iter_projects(session, {}) == []


class TestIterPageMetricsForProject:
    def test_stops_early_once_page_predates_watermark(self) -> None:
        session = MagicMock()
        page1 = [
            {"page": {"id": "pg1"}, "metrics": {"analysis.date": "2024-01-10T00:00:00.000Z"}},
            {"page": {"id": "pg2"}, "metrics": {"analysis.date": "2024-01-08T00:00:00.000Z"}},
        ]
        page2 = [{"page": {"id": "pg1"}, "metrics": {"analysis.date": "2024-01-05T00:00:00.000Z"}}]
        session.get.side_effect = [_response(page1), _response(page2)]
        watermark = datetime(2024, 1, 9, tzinfo=UTC)

        rows = list(_iter_page_metrics_for_project(session, {}, {"id": "proj1"}, stop_when_older_than=watermark))

        # Page 1's newest item (2024-01-10) is after the watermark, so we keep paginating and
        # yield it; page 2's newest item (2024-01-05) already predates the watermark, so its
        # rows are yielded (merge dedupes) but pagination stops there — no third request.
        assert len(rows) == 3
        assert session.get.call_count == 2

    def test_no_backward_progress_stops_pagination(self) -> None:
        session = MagicMock()
        # Every item lands on the same calendar day, so the day-granularity `before`
        # cursor can never move further back — must stop rather than loop forever.
        same_day_page = [
            {"page": {"id": "pg1"}, "metrics": {"analysis.date": "2024-01-05T10:00:00.000Z"}},
            {"page": {"id": "pg2"}, "metrics": {"analysis.date": "2024-01-05T08:00:00.000Z"}},
        ]
        session.get.side_effect = [_response(same_day_page), _response(same_day_page)]

        rows = list(_iter_page_metrics_for_project(session, {}, {"id": "proj1"}, stop_when_older_than=None))

        # Both pages are yielded (merge dedupes the repeat), but a third request never fires.
        assert session.get.call_count == 2
        assert len(rows) == 4

    def test_no_project_id_yields_nothing(self) -> None:
        session = MagicMock()

        rows = list(_iter_page_metrics_for_project(session, {}, {}, stop_when_older_than=None))

        assert rows == []
        session.get.assert_not_called()

    def test_page_with_no_usable_rows_stops(self) -> None:
        session = MagicMock()
        session.get.return_value = _response([{"page": {}, "metrics": {}}])

        rows = list(_iter_page_metrics_for_project(session, {}, {"id": "proj1"}, stop_when_older_than=None))

        assert rows == []
        assert session.get.call_count == 1


def _query(call: Any) -> dict[str, list[str]]:
    return parse_qs(urlparse(call.args[0]).query)


class TestIterPages:
    def test_flattens_pages_out_of_the_projects_listing(self) -> None:
        session = MagicMock()
        session.get.return_value = _response(
            [
                {
                    "id": "p1",
                    "name": "My Project",
                    "pages": [
                        {"id": 999, "name": "Homepage", "url": "https://example.com"},
                        {"name": "No id"},
                        "unexpected",
                    ],
                },
                {"id": "p2", "name": "Empty", "pages": None},
            ]
        )

        rows = list(_iter_pages(session, {}))

        assert rows == [
            {
                "id": "999",
                "name": "Homepage",
                "url": "https://example.com",
                "project_id": "p1",
                "project_name": "My Project",
            }
        ]


class TestFlattenRumMetrics:
    def test_one_row_per_metric_bucket(self) -> None:
        payload = {
            "info": {"groupByTime": "day", "stat": "p75"},
            "lcp": [
                {"date": "2026-04-06T00:00:00.000Z", "count": 2, "value": 1400},
                {"date": "2026-04-07T00:00:00.000Z", "count": 1, "value": 2000},
            ],
            "cls": [{"date": "2026-04-06T00:00:00.000Z", "count": 2, "value": 0.01}],
        }

        rows = list(_flatten_rum_metrics({"project_id": "p1", "project_name": "Proj"}, payload))

        assert rows == [
            {
                "project_id": "p1",
                "project_name": "Proj",
                "metric": "lcp",
                "date": "2026-04-06T00:00:00.000Z",
                "value": 1400,
                "count": 2,
                "stat": "p75",
            },
            {
                "project_id": "p1",
                "project_name": "Proj",
                "metric": "lcp",
                "date": "2026-04-07T00:00:00.000Z",
                "value": 2000,
                "count": 1,
                "stat": "p75",
            },
            {
                "project_id": "p1",
                "project_name": "Proj",
                "metric": "cls",
                "date": "2026-04-06T00:00:00.000Z",
                "value": 0.01,
                "count": 2,
                "stat": "p75",
            },
        ]

    @pytest.mark.parametrize(
        "payload",
        [
            [],
            {"info": {"stat": "p75"}},
            {"lcp": [{"count": 2, "value": 1400}]},
            {"lcp": ["unexpected"]},
        ],
    )
    def test_unusable_payloads_yield_nothing(self, payload: Any) -> None:
        assert list(_flatten_rum_metrics({"project_id": "p1"}, payload)) == []


class TestIterRumMetricsForProject:
    def test_full_refresh_asks_for_the_backfill_window(self) -> None:
        session = MagicMock()
        session.get.return_value = _response({"info": {"stat": "p75"}, "lcp": []})

        list(_iter_rum_metrics_for_project(session, {}, {"id": "p1"}, since=None))

        requested_from = _parse_datetime(_query(session.get.call_args)["from"][0])
        assert requested_from is not None
        assert abs((datetime.now(UTC) - requested_from) - timedelta(days=365)) < timedelta(minutes=5)

    def test_project_without_id_makes_no_request(self) -> None:
        session = MagicMock()

        assert list(_iter_rum_metrics_for_project(session, {}, {}, since=None)) == []
        session.get.assert_not_called()

    def test_400_response_raises_a_stable_non_retryable_message(self) -> None:
        session = MagicMock()
        session.get.return_value = _response({}, status_code=400)

        with pytest.raises(HTTPError, match="DebugBear rejected the RUM metrics request"):
            list(_iter_rum_metrics_for_project(session, {}, {"id": "p1"}, since=None))


class TestIterRumPageViewsForProject:
    def test_incremental_passes_the_watermark_as_from(self) -> None:
        session = MagicMock()
        session.get.side_effect = [_response([{"date": "2026-04-14T20:30:15.000Z"}]), _response([])]

        list(_iter_rum_page_views_for_project(session, {}, {"id": "p1"}, since=datetime(2026, 4, 14, tzinfo=UTC)))

        assert all(_query(call)["from"] == ["2026-04-14T00:00:00Z"] for call in session.get.call_args_list)

    def test_stops_when_the_oldest_row_does_not_move(self) -> None:
        session = MagicMock()
        page = [{"path": "/", "date": "2026-04-14T20:30:15.000Z"}]
        session.get.side_effect = [_response(page), _response(page)]

        rows = list(_iter_rum_page_views_for_project(session, {}, {"id": "p1"}, since=None))

        assert session.get.call_count == 2
        # The repeat is yielded, but its id matches the first row's so merge collapses them.
        assert len({row["id"] for row in rows}) == 1

    def test_rows_without_a_date_are_skipped(self) -> None:
        session = MagicMock()
        session.get.return_value = _response([{"path": "/"}])

        assert list(_iter_rum_page_views_for_project(session, {}, {"id": "p1"}, since=None)) == []
        assert session.get.call_count == 1


class TestIterAnnotationsForProject:
    def test_reads_a_wrapped_list(self) -> None:
        session = MagicMock()
        session.get.return_value = _response({"annotations": [{"id": "7", "title": "V5 release"}]})

        rows = list(_iter_annotations_for_project(session, {}, {"id": "p1"}))

        assert [row["id"] for row in rows] == ["7"]

    @pytest.mark.parametrize("payload", [{"error": "nope"}, "unexpected"])
    def test_unusable_payloads_yield_nothing(self, payload: Any) -> None:
        session = MagicMock()
        session.get.return_value = _response(payload)

        assert list(_iter_annotations_for_project(session, {}, {"id": "p1"})) == []


class TestDebugbearSourceRouting:
    @pytest.mark.parametrize(
        ("endpoint", "name", "primary_keys", "sort_mode", "partition_keys"),
        [
            ("Projects", "projects", ["id"], "asc", None),
            ("Pages", "pages", ["project_id", "id"], "asc", None),
            (
                "PageMetrics",
                "page_metrics",
                ["project_id", "page_id", "analysis_date"],
                "desc",
                ["analysis_date"],
            ),
            ("RumMetrics", "rum_metrics", ["project_id", "metric", "date"], "desc", ["date"]),
            ("RumPageViews", "rum_page_views", ["project_id", "id"], "desc", ["date"]),
            ("Annotations", "annotations", ["project_id", "id"], "asc", None),
            ("QuickTests", "quick_tests", ["project_id", "id"], None, ["createdAt"]),
        ],
    )
    def test_endpoint_routes_to_its_response(
        self,
        endpoint: str,
        name: str,
        primary_keys: list[str],
        sort_mode: str | None,
        partition_keys: list[str] | None,
    ) -> None:
        response = debugbear_source(api_key="key", endpoint=endpoint)

        assert response.name == name
        assert response.primary_keys == primary_keys
        assert response.sort_mode == sort_mode
        assert response.partition_keys == partition_keys

    def test_page_metrics_items_iterates_all_projects(self) -> None:
        driver = SourceDriver(DebugbearSource(), DebugbearSourceConfig(api_key="key"))
        result = driver.run(
            "PageMetrics",
            [
                ScriptedResponse(json=[{"id": "proj1"}, {"id": "proj2"}]),
                ScriptedResponse(
                    json=[{"page": {"id": "pg1"}, "metrics": {"analysis.date": "2024-01-10T00:00:00.000Z"}}]
                ),
                ScriptedResponse(json=[]),
                ScriptedResponse(
                    json=[{"page": {"id": "pg2"}, "metrics": {"analysis.date": "2024-01-11T00:00:00.000Z"}}]
                ),
                ScriptedResponse(json=[]),
            ],
        )

        assert result.raised is None
        assert [row["project_id"] for row in result.rows] == ["proj1", "proj2"]
        assert result.paths == [
            "/api/v1/projects",
            "/api/v1/projects/proj1/pageMetrics",
            "/api/v1/projects/proj1/pageMetrics",
            "/api/v1/projects/proj2/pageMetrics",
            "/api/v1/projects/proj2/pageMetrics",
        ]

    def test_quick_tests_reads_every_project_and_flattens_metrics(self) -> None:
        driver = SourceDriver(DebugbearSource(), DebugbearSourceConfig(api_key="key"))
        result = driver.run(
            "QuickTests",
            [
                ScriptedResponse(json=[{"id": "proj1", "name": "Shop"}, {"id": "proj2", "name": "Blog"}]),
                ScriptedResponse(
                    json={
                        "quickTests": [
                            {
                                "id": 42,
                                "url": "https://shop.example.com/",
                                "device": {"id": "9", "name": "Mobile", "formFactor": "mobile"},
                                "hasFinished": True,
                                "metrics": {"analysis.date": "2026-05-25T02:04:32.978Z", "performance.score": 0.8},
                                "createdAt": "2026-05-25T01:46:21.000Z",
                                "completedAt": "2026-05-25T01:46:43.808Z",
                            },
                            {"url": "https://shop.example.com/no-id", "createdAt": "2026-05-24T00:00:00.000Z"},
                            {
                                "id": "43",
                                "url": "https://shop.example.com/running",
                                "hasFinished": False,
                                "createdAt": "2026-05-26T00:00:00.000Z",
                                "completedAt": None,
                            },
                        ]
                    }
                ),
                ScriptedResponse(json={"quickTests": []}),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/api/v1/projects",
            "/api/v1/project/proj1/quickTests",
            "/api/v1/project/proj2/quickTests",
        ]
        assert result.params("limit") == [None, "1000", "1000"]
        assert result.rows == [
            {
                "id": "42",
                "url": "https://shop.example.com/",
                "device": {"id": "9", "name": "Mobile", "formFactor": "mobile"},
                "hasFinished": True,
                "createdAt": "2026-05-25T01:46:21.000Z",
                "completedAt": "2026-05-25T01:46:43.808Z",
                "analysis_date": "2026-05-25T02:04:32.978Z",
                "performance_score": 0.8,
                "project_id": "proj1",
                "project_name": "Shop",
            },
            {
                "id": "43",
                "url": "https://shop.example.com/running",
                "hasFinished": False,
                "createdAt": "2026-05-26T00:00:00.000Z",
                "completedAt": None,
                "project_id": "proj1",
                "project_name": "Shop",
            },
        ]

    @pytest.mark.parametrize(
        "payload",
        [
            {"error": "nope"},
            "unexpected",
            {"quickTests": ["unexpected", {"url": "https://example.com/"}]},
        ],
    )
    def test_quick_tests_unusable_payloads_yield_nothing(self, payload: Any) -> None:
        driver = SourceDriver(DebugbearSource(), DebugbearSourceConfig(api_key="key"))
        result = driver.run("QuickTests", [ScriptedResponse(json=[{"id": "proj1"}]), ScriptedResponse(json=payload)])

        assert result.raised is None
        assert result.rows == []

    def test_quick_test_metric_does_not_overwrite_a_top_level_field(self) -> None:
        driver = SourceDriver(DebugbearSource(), DebugbearSourceConfig(api_key="key"))
        result = driver.run(
            "QuickTests",
            [
                ScriptedResponse(json=[{"id": "proj1"}]),
                ScriptedResponse(
                    json={"quickTests": [{"id": "1", "url": "https://example.com/", "metrics": {"url": "other"}}]}
                ),
            ],
        )

        assert [row["url"] for row in result.rows] == ["https://example.com/"]
