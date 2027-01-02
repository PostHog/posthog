from datetime import UTC, date, datetime, timedelta

import pytest
import time_machine
from unittest import mock

import requests

from products.warehouse_sources.sources.openrouter import openrouter
from products.warehouse_sources.sources.openrouter._config import OpenRouterSourceConfig
from products.warehouse_sources.sources.openrouter.openrouter import OpenRouterResumeConfig, _to_date
from products.warehouse_sources.sources.openrouter.settings import ACTIVITY_RETENTION_DAYS
from products.warehouse_sources.sources.openrouter.source import OpenRouterSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, scripted_network


def _response(status_code: int, body: dict | None = None, text: str = "") -> mock.Mock:
    response = mock.Mock(spec=requests.Response)
    response.status_code = status_code
    response.ok = 200 <= status_code < 300
    response.text = text
    response.json.return_value = body or {}
    response.request = None
    if not response.ok:
        response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            f"{status_code} Client Error for url: https://openrouter.ai", response=response
        )
    return response


def _driver() -> SourceDriver:
    return SourceDriver(OpenRouterSource(), OpenRouterSourceConfig(api_key="sk-or-x"))


class TestFetch:
    @pytest.fixture(autouse=True)
    def _instant_retry(self):
        # Zero the tenacity backoff so retry tests don't actually sleep.
        with mock.patch.object(openrouter._fetch.retry, "wait", return_value=0):  # type: ignore[attr-defined]
            yield

    @pytest.mark.parametrize("status_code", [408, 429, 500, 502, 503])
    def test_retries_then_succeeds_on_transient_status(self, status_code):
        session = mock.Mock()
        session.get.side_effect = [_response(status_code), _response(200, {"data": []})]

        result = openrouter._fetch(session, "https://openrouter.ai/api/v1/models", {}, mock.Mock())

        assert result == {"data": []}
        assert session.get.call_count == 2

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404])
    def test_client_errors_raise(self, status_code):
        session = mock.Mock()
        session.get.return_value = _response(status_code, text="nope")

        with pytest.raises(requests.exceptions.HTTPError):
            openrouter._fetch(session, "https://openrouter.ai/api/v1/keys", {}, mock.Mock())


class TestGetKeyInfo:
    def test_returns_data_on_200(self):
        with scripted_network([ScriptedResponse(json={"data": {"is_management_key": True}})]) as network:
            assert openrouter.get_key_info("sk-or-x") == {"is_management_key": True}
        assert network.requests_log[0].path == "/api/v1/key"
        assert network.requests_log[0].headers["authorization"] == "Bearer sk-or-x"

    @pytest.mark.parametrize("status_code", [401, 403, 500])
    def test_returns_none_on_non_200(self, status_code):
        with scripted_network([ScriptedResponse(status=status_code)]) as network:
            assert openrouter.get_key_info("sk-or-x") is None
        assert network.requests_log[0].path == "/api/v1/key"

    def test_validate_credentials_wraps_get_key_info(self):
        with mock.patch.object(openrouter, "get_key_info", return_value={"is_management_key": False}):
            assert openrouter.validate_credentials("sk-or-x") is True
        with mock.patch.object(openrouter, "get_key_info", return_value=None):
            assert openrouter.validate_credentials("sk-or-x") is False


class TestToDate:
    @pytest.mark.parametrize(
        "value,expected",
        [
            ("2026-06-15", date(2026, 6, 15)),
            ("2026-06-15T12:00:00Z", date(2026, 6, 15)),
            (date(2026, 6, 15), date(2026, 6, 15)),
            (datetime(2026, 6, 15, 8, tzinfo=UTC), date(2026, 6, 15)),
            ("not-a-date", None),
            (None, None),
        ],
    )
    def test_coercion(self, value, expected):
        assert _to_date(value) == expected


class TestActivityRows:
    def test_pulls_each_day_and_saves_state_after_yield(self):
        row = {"date": "2026-06-01", "endpoint_id": "e1"}
        result = _driver().run("activity", [ScriptedResponse(json={"data": [row]})] * ACTIVITY_RETENTION_DAYS)

        assert result.raised is None
        assert result.items == [[row]] * ACTIVITY_RETENTION_DAYS
        assert len(result.requests) == ACTIVITY_RETENTION_DAYS
        assert all(request.param("date") is not None for request in result.requests)
        # State saved once per day, after each yield.
        assert result.saved_states == [OpenRouterResumeConfig(date=day) for day in result.params("date")]

    def test_resume_skips_already_completed_days(self):
        yesterday = datetime.now(UTC).date() - timedelta(days=1)
        already_done = yesterday - timedelta(days=1)

        result = _driver().run(
            "activity",
            [ScriptedResponse(json={"data": []})],
            resume_state=OpenRouterResumeConfig(date=already_done.isoformat()),
            should_use_incremental_field=True,
            db_incremental_field_last_value=(yesterday - timedelta(days=10)).isoformat(),
        )

        # Only the day after the completed bookmark (yesterday) is fetched.
        assert result.raised is None
        assert result.params("date") == [yesterday.isoformat()]


class TestOffsetPagination:
    def test_offset_limit_stops_on_short_page(self):
        # organization_members sends `limit`, so a page shorter than the limit is the last page.
        page1 = [{"id": f"m{i}"} for i in range(100)]
        page2 = [{"id": "m100"}]
        result = _driver().run(
            "organization_members", [ScriptedResponse(json={"data": page1}), ScriptedResponse(json={"data": page2})]
        )

        assert result.raised is None
        assert result.items == [page1, page2]
        assert result.params("offset") == ["0", "100"]
        # State saved after the first full page, not after the short page.
        assert result.saved_states == [OpenRouterResumeConfig(offset=100)]

    @pytest.mark.parametrize(
        "endpoint,include_inactive",
        [("organization_members", [None]), ("end_users", ["true"])],
    )
    def test_offset_limit_endpoints_send_limit(self, endpoint, include_inactive):
        result = _driver().run(endpoint, [ScriptedResponse(json={"data": []})])

        assert result.raised is None
        assert result.params("limit") == ["100"]
        assert result.params("include_inactive") == include_inactive

    @pytest.mark.parametrize("last_page_size,raised", [(499, None), (500, openrouter.OpenRouterPageCapError)])
    def test_session_costs_copy_meta_onto_rows_and_fail_past_max_offset(self, last_page_size, raised):
        meta = {
            "as_of": "2026-08-12T02:00:00.000Z",
            "version": "v1",
            "window_days": 30,
            "window_end_date": "2026-08-11",
        }
        pages = [
            [{"app_slug": f"app{page}", "model_permaslug": f"m{i}", "turn_range": "1-turn"} for i in range(size)]
            for page, size in enumerate([500] * 10 + [last_page_size])
        ]
        # The API rejects an offset above 5000, so a full page there can't prove the dataset is exhausted.
        result = _driver().run("session_costs", [ScriptedResponse(json={"data": rows, "meta": meta}) for rows in pages])

        assert (type(result.raised) if result.raised else None) is raised
        assert result.params("offset") == [str(500 * page) for page in range(11)]
        assert result.params("limit") == ["500"] * 11
        assert result.items == [[{**meta, **row} for row in rows] for rows in pages]

    @pytest.mark.parametrize(
        "page_sizes,expected_offsets",
        [
            ([30], ["0"]),
            ([100, 40], ["0", "100"]),
            # The API rejects an offset above 100, so the walk stops at the top 200 without failing.
            ([100, 100], ["0", "100"]),
        ],
    )
    def test_app_rankings_stop_at_the_leaderboard_cap(self, page_sizes, expected_offsets):
        meta = {"as_of": "2026-05-12T02:00:00Z", "start_date": "2026-04-12", "end_date": "2026-05-11", "version": "v1"}
        pages = [
            [{"app_id": page * 100 + i, "rank": page * 100 + i + 1} for i in range(size)]
            for page, size in enumerate(page_sizes)
        ]
        result = _driver().run("app_rankings", [ScriptedResponse(json={"data": rows, "meta": meta}) for rows in pages])

        assert result.raised is None
        assert result.params("offset") == expected_offsets
        assert result.params("sort") == ["popular"] * len(expected_offsets)
        assert result.items == [[{**meta, **row} for row in rows] for rows in pages]


class TestDailyModelRankings:
    @pytest.fixture(autouse=True)
    def _pinned_clock(self):
        with time_machine.travel("2025-03-15T12:00:00Z", tick=False):
            yield

    @pytest.mark.parametrize(
        "inputs,resume_state,expected_windows",
        [
            # Full refresh walks 30-day windows from the dataset start to yesterday.
            ({}, None, [("2025-01-01", "2025-01-30"), ("2025-01-31", "2025-03-01"), ("2025-03-02", "2025-03-14")]),
            # A watermark before the dataset start reads from the start.
            (
                {"should_use_incremental_field": True, "db_incremental_field_last_value": "2024-06-01"},
                None,
                [("2025-01-01", "2025-01-30"), ("2025-01-31", "2025-03-01"), ("2025-03-02", "2025-03-14")],
            ),
            # An incremental sync re-reads the watermark day.
            (
                {"should_use_incremental_field": True, "db_incremental_field_last_value": date(2025, 3, 10)},
                None,
                [("2025-03-10", "2025-03-14")],
            ),
            ({"should_use_incremental_field": True, "db_incremental_field_last_value": "2025-03-15"}, None, []),
            # A resumed attempt skips the windows that an earlier attempt completed.
            (
                {},
                OpenRouterResumeConfig(date="2025-01-30"),
                [("2025-01-31", "2025-03-01"), ("2025-03-02", "2025-03-14")],
            ),
        ],
    )
    def test_walks_date_windows_oldest_first(self, inputs, resume_state, expected_windows):
        pages = [
            [{"date": end, "model_permaslug": "openai/gpt-4o", "total_tokens": "12"}] for _, end in expected_windows
        ]
        result = _driver().run(
            "daily_model_rankings",
            [ScriptedResponse(json={"data": rows, "meta": {}}) for rows in pages],
            resume_state=resume_state,
            **inputs,
        )

        assert result.raised is None
        assert list(zip(result.params("start_date"), result.params("end_date"))) == expected_windows
        assert result.params("period") == ["day"] * len(expected_windows)
        assert result.items == pages
        assert result.saved_states == [OpenRouterResumeConfig(date=end) for _, end in expected_windows]
        assert result.response is not None
        assert result.response.sort_mode == "asc"

    def test_empty_window_still_advances_the_cursor(self):
        rows = [{"date": "2025-03-14", "model_permaslug": "other", "total_tokens": "5"}]
        result = _driver().run(
            "daily_model_rankings",
            [ScriptedResponse(json={"data": [], "meta": {}}), ScriptedResponse(json={"data": rows, "meta": {}})],
            resume_state=OpenRouterResumeConfig(date="2025-01-30"),
        )

        assert result.raised is None
        assert result.items == [rows]
        assert result.committed_states == [
            OpenRouterResumeConfig(date="2025-03-01"),
            OpenRouterResumeConfig(date="2025-03-14"),
        ]


class TestCursorPagination:
    def test_batches_follow_last_id_until_has_more_is_false(self):
        page1 = [{"id": "b3"}, {"id": "b2"}]
        page2 = [{"id": "b1"}]
        result = _driver().run(
            "batches",
            [
                ScriptedResponse(json={"data": page1, "has_more": True, "last_id": "b2"}),
                ScriptedResponse(json={"data": page2, "has_more": False, "last_id": "b1"}),
            ],
        )

        assert result.raised is None
        assert result.items == [page1, page2]
        assert result.params("after") == [None, "b2"]
        assert result.params("limit") == ["100", "100"]
        assert result.saved_states == [OpenRouterResumeConfig(after="b2")]

    def test_batches_fail_when_page_cap_leaves_pages_unread(self):
        with mock.patch.object(openrouter, "MAX_PAGES", 2):
            result = _driver().run(
                "batches",
                [
                    ScriptedResponse(json={"data": [{"id": "b3"}], "has_more": True, "last_id": "b3"}),
                    ScriptedResponse(json={"data": [{"id": "b2"}], "has_more": True, "last_id": "b2"}),
                ],
            )

        assert isinstance(result.raised, openrouter.OpenRouterPageCapError)

    def test_batches_resume_from_saved_cursor(self):
        result = _driver().run(
            "batches",
            [ScriptedResponse(json={"data": [{"id": "b1"}], "has_more": False, "last_id": "b1"})],
            resume_state=OpenRouterResumeConfig(after="b2"),
        )

        assert result.raised is None
        assert result.params("after") == ["b2"]


class TestFanOut:
    def test_workspace_members_walk_every_workspace_and_skip_a_deleted_one(self):
        members_page1 = [{"workspace_id": "ws-a", "user_id": f"u{i}"} for i in range(100)]
        members_page2 = [{"workspace_id": "ws-a", "user_id": "u100"}]
        result = _driver().run(
            "workspace_members",
            [
                ScriptedResponse(json={"data": [{"id": "ws-b"}, {"id": "ws-a"}]}),
                ScriptedResponse(json={"data": members_page1}),
                ScriptedResponse(json={"data": members_page2}),
                ScriptedResponse(status=404, json={"error": {"code": 404}}),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/api/v1/workspaces",
            "/api/v1/workspaces/ws-a/members",
            "/api/v1/workspaces/ws-a/members",
            "/api/v1/workspaces/ws-b/members",
        ]
        assert result.params("offset") == ["0", "0", "100", "0"]
        assert result.items == [members_page1, members_page2]
        assert result.saved_states == [
            OpenRouterResumeConfig(parent_id="ws-a", offset=100),
            OpenRouterResumeConfig(parent_id="ws-a"),
            OpenRouterResumeConfig(parent_id="ws-b"),
        ]

    def test_workspace_members_resume_partway_through_a_workspace(self):
        result = _driver().run(
            "workspace_members",
            [
                ScriptedResponse(json={"data": [{"id": "ws-a"}, {"id": "ws-b"}, {"id": "ws-c"}]}),
                ScriptedResponse(json={"data": [{"workspace_id": "ws-b", "user_id": "u100"}]}),
                ScriptedResponse(json={"data": []}),
            ],
            resume_state=OpenRouterResumeConfig(parent_id="ws-b", offset=100),
        )

        assert result.raised is None
        assert result.paths == [
            "/api/v1/workspaces",
            "/api/v1/workspaces/ws-b/members",
            "/api/v1/workspaces/ws-c/members",
        ]
        assert result.params("offset") == ["0", "100", "0"]

    def test_model_endpoints_resume_after_saved_model_and_tag_rows_with_it(self):
        endpoint = {"model_id": "openai/gpt-oss-20b", "tag": "azure"}
        result = _driver().run(
            "model_endpoints",
            [
                ScriptedResponse(json={"data": [{"id": "openai/gpt-oss-20b"}, {"id": "openai/gpt-oss-20b:free"}]}),
                ScriptedResponse(json={"data": {"id": "openai/gpt-oss-20b:free", "endpoints": [endpoint]}}),
            ],
            resume_state=OpenRouterResumeConfig(parent_id="openai/gpt-oss-20b"),
        )

        assert result.raised is None
        assert result.paths == ["/api/v1/models", "/api/v1/models/openai/gpt-oss-20b:free/endpoints"]
        assert result.items == [[{**endpoint, "parent_model_id": "openai/gpt-oss-20b:free"}]]


class TestSingleAndSingleton:
    def test_models_yields_list(self):
        rows = [{"id": "a"}, {"id": "b"}]
        result = _driver().run("models", [ScriptedResponse(json={"data": rows})])
        assert result.raised is None
        assert result.items == [rows]

    def test_task_classifications_copy_snapshot_onto_each_row(self):
        classification = {"tag": "code:general_impl", "usage_share": 0.23, "models": [{"id": "openai/gpt-4.1-mini"}]}
        body = {"data": {"as_of": "2026-06-17", "window_days": 7, "classifications": [classification]}}
        result = _driver().run("task_classifications", [ScriptedResponse(json=body)])

        assert result.raised is None
        assert result.params("window") == ["7d"]
        assert result.items == [[{**classification, "as_of": "2026-06-17", "window_days": 7}]]

    def test_credits_singleton_wrapped_in_list(self):
        row = {"total_credits": 10, "total_usage": 3}
        result = _driver().run("credits", [ScriptedResponse(json={"data": row})])
        assert result.raised is None
        assert result.items == [[row]]


class TestSourceResponse:
    def test_activity_partitions_on_date(self):
        yesterday = datetime.now(UTC).date() - timedelta(days=1)
        result = _driver().run(
            "activity",
            [ScriptedResponse(json={"data": []})],
            should_use_incremental_field=True,
            db_incremental_field_last_value=yesterday.isoformat(),
        )
        assert result.raised is None
        assert result.response is not None
        assert result.response.partition_mode == "datetime"
        assert result.response.partition_keys == ["date"]
