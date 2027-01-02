import json
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from unittest import mock

from requests import Request, Response

from products.warehouse_sources.sources.moengage._config import MoEngageSourceConfig
from products.warehouse_sources.sources.moengage.moengage import (
    START_DATE_TOO_OLD_ERROR,
    MoEngageResumeConfig,
    MoEngageSearchPaginator,
    MoEngageStatsPaginator,
    moengage_base_url,
    moengage_source,
    start_date_error,
    validate_credentials,
)
from products.warehouse_sources.sources.moengage.settings import (
    FLOWS_PAGE_SIZE,
    MAX_BACKFILL_DAYS,
    REPORT_WINDOW_DAYS,
    SEARCH_PAGE_SIZE,
    STATS_PAGE_SIZE,
)
from products.warehouse_sources.sources.moengage.source import MoEngageSource
from products.warehouse_sources.sources.sdk import ResumableSourceManager
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network

# RESTClient builds its session via make_tracked_session in the rest_client module; the daily
# report shares one session built in the moengage module instead.
CLIENT_SESSION_PATCH = "products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.rest_client.make_tracked_session"
MOENGAGE_SESSION_PATCH = "products.warehouse_sources.sources.moengage.moengage.make_tracked_session"


def _response(body: dict[str, Any], status: int = 200) -> Response:
    resp = Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode()
    resp.headers["Content-Type"] = "application/json"
    resp.url = "https://api-01.moengage.com/"
    return resp


def _campaigns_page(count: int) -> Response:
    return _response({"data": {"campaigns": [{"id": f"c{i}", "created_at": "2025-01-01"} for i in range(count)]}})


def _stats_page(campaign_ids: list[str], *, current_page: int | None = 1, total_pages: int | None = 1) -> Response:
    body: dict[str, Any] = {
        "data": {
            campaign_id: [
                {
                    "platforms": {
                        "android": {
                            "locales": {
                                "all_locales": {
                                    "variations": {
                                        "all_variations": {
                                            "performance_stats": {"attempted": 2, "sent": 2, "click": 4},
                                            "delivery_funnel": {"sent": 2},
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            ]
            for campaign_id in campaign_ids
        }
    }
    if current_page is not None:
        body["current_page"] = current_page
    if total_pages is not None:
        body["total_pages"] = total_pages
    return _response(body)


def _make_manager(resume: MoEngageResumeConfig | None = None) -> mock.MagicMock:
    manager = mock.MagicMock(spec=ResumableSourceManager)
    manager.can_resume.return_value = resume is not None
    manager.load_state.return_value = resume
    return manager


def _drive(
    endpoint: str,
    responses: list[Response],
    *,
    manager: mock.MagicMock | None = None,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
    configured_start_date: str | None = None,
    last_synced_at: datetime | None = None,
    db_incremental_field_last_value_before_lookback: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[dict[str, Any]], mock.MagicMock]:
    """Drive ``moengage_source`` with a mocked HTTP session.

    Returns ``(sent_bodies, sent_headers, rows, manager)``. Bodies and headers are copied at
    send time because the paginators mutate the Request in place between pages.
    """
    manager = manager if manager is not None else _make_manager()
    sent_bodies: list[dict[str, Any]] = []
    sent_headers: list[dict[str, str]] = []
    response_iter = iter(responses)

    def fake_send(request: Any, *_args: Any, **_kwargs: Any) -> Response:
        sent_bodies.append(dict(request.json or {}))
        sent_headers.append(dict(request.headers or {}))
        return next(response_iter)

    with mock.patch(CLIENT_SESSION_PATCH) as MockClientSession, mock.patch(MOENGAGE_SESSION_PATCH) as MockMoeSession:
        for factory in (MockClientSession, MockMoeSession):
            session = factory.return_value
            session.headers = {}
            session.prepare_request.side_effect = lambda req: req
            session.send.side_effect = fake_send

        source_response = moengage_source(
            data_center="01",
            workspace_id="ws-1",
            api_key="test-key",
            endpoint=endpoint,
            team_id=1,
            job_id="job-1",
            resumable_source_manager=manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
            configured_start_date=configured_start_date,
            last_synced_at=last_synced_at,
            db_incremental_field_last_value_before_lookback=db_incremental_field_last_value_before_lookback,
        )
        rows = [row for page in cast(Iterable[Any], source_response.items()) for row in page]
    return sent_bodies, sent_headers, rows, manager


def _driver(
    start_date: str | None = None, project_code: str | None = None, flow_teams: str | None = None
) -> SourceDriver:
    return SourceDriver(
        MoEngageSource(),
        MoEngageSourceConfig(
            workspace_id="ws-1",
            api_key="test-key",
            start_date=start_date,
            project_code=project_code,
            flow_teams=flow_teams,
        ),
    )


class TestMoEngageBaseUrl:
    @pytest.mark.parametrize("data_center", ["01.evil.com", "evil.com/", "07", ""])
    def test_rejects_values_outside_the_allowlist(self, data_center: str) -> None:
        # The value is interpolated into the hostname, so an unknown value must never build a URL.
        with pytest.raises(ValueError):
            moengage_base_url(data_center)


class TestMoEngageSearchPaginator:
    def test_set_resume_state_targets_the_saved_page(self) -> None:
        paginator = MoEngageSearchPaginator()
        paginator.set_resume_state({"page": 5})
        request = Request(method="POST", url="https://api-01.moengage.com/v5/campaigns/search", json={})
        paginator.init_request(request)

        assert request.json is not None
        assert request.json["page"] == 5


class TestMoEngageStatsPaginator:
    @pytest.mark.parametrize(
        ("campaign_count", "current_page", "total_pages", "expects_next"),
        [
            (STATS_PAGE_SIZE, 1, 3, True),
            (STATS_PAGE_SIZE, 3, 3, False),
            (0, 1, 1, False),
            # Counters missing from the response: a full page keeps walking, a short page stops,
            # so the walk can never loop on one offset.
            (STATS_PAGE_SIZE, None, None, True),
            (STATS_PAGE_SIZE - 1, None, None, False),
        ],
    )
    def test_termination_follows_page_counters_then_page_size(
        self, campaign_count: int, current_page: int | None, total_pages: int | None, expects_next: bool
    ) -> None:
        paginator = MoEngageStatsPaginator()
        response = _stats_page(
            [f"c{i}" for i in range(campaign_count)], current_page=current_page, total_pages=total_pages
        )
        paginator.update_state(response)

        assert paginator.has_next_page is expects_next

    def test_non_json_body_stops(self) -> None:
        paginator = MoEngageStatsPaginator()
        resp = Response()
        resp.status_code = 200
        resp._content = b"<html>gateway</html>"
        paginator.update_state(resp)

        assert paginator.has_next_page is False

    def test_valid_json_with_the_wrong_shape_raises_instead_of_stopping_silently(self) -> None:
        # A 200 that parses but isn't the documented stats object (e.g. a bare list) is a broken
        # contract, not an empty page; treating it as terminal would let a snapshot replace good
        # data with an incomplete result without ever raising.
        paginator = MoEngageStatsPaginator()
        resp = Response()
        resp.status_code = 200
        resp._content = b"[]"

        with pytest.raises(ValueError, match="Expected a MoEngage stats object response"):
            paginator.update_state(resp)


class TestStartDateError:
    TODAY = date(2025, 6, 15)

    def test_past_the_cap_is_rejected(self) -> None:
        too_old = (self.TODAY - timedelta(days=MAX_BACKFILL_DAYS + 1)).isoformat()

        assert start_date_error(too_old, today=self.TODAY) == START_DATE_TOO_OLD_ERROR


class TestMoEngageSourceCampaigns:
    def test_fresh_run_pages_until_a_short_page_and_checkpoints(self) -> None:
        result = _driver().run(
            "campaigns",
            [ScriptedResponse(json=_campaigns_page(count).json()) for count in (SEARCH_PAGE_SIZE, SEARCH_PAGE_SIZE, 1)],
        )

        assert result.raised is None
        bodies = [request.json() for request in result.requests]
        assert [body["page"] for body in bodies] == [1, 2, 3]
        assert all(body["limit"] == SEARCH_PAGE_SIZE for body in bodies)
        assert all(body["include_child_campaigns"] is True for body in bodies)
        keys = [request.headers["idempotency-key"] for request in result.requests]
        assert len(set(keys)) == len(keys)
        assert len(result.rows) == SEARCH_PAGE_SIZE * 2 + 1
        assert result.saved_states == [
            MoEngageResumeConfig(search_state={"page": 2}),
            MoEngageResumeConfig(search_state={"page": 3}),
        ]
        assert result.committed_states == result.saved_states

    def test_resumes_campaign_search_at_the_saved_page(self) -> None:
        result = _driver().run(
            "campaigns",
            [ScriptedResponse(json=_campaigns_page(1).json())],
            resume_state=MoEngageResumeConfig(search_state={"page": 5}),
        )

        assert result.raised is None
        assert [request.json()["page"] for request in result.requests] == [5]


def _flows_page(flow_ids: list[str], next_cursor: str | None) -> dict[str, Any]:
    return {
        "response_id": "r1",
        "type": "flow",
        "data": {
            "flows": [{"flow_id": flow_id, "name": f"Flow {flow_id}"} for flow_id in flow_ids],
            "has_more": next_cursor is not None,
            "next_cursor": next_cursor,
        },
    }


class TestMoEngageSourceFlows:
    def test_walks_the_body_cursor_until_it_is_null_and_checkpoints(self) -> None:
        result = _driver().run(
            "flows",
            [
                ScriptedResponse(json=_flows_page(["f1", "f2"], "cur-2")),
                ScriptedResponse(json=_flows_page(["f3"], "cur-3")),
                ScriptedResponse(json=_flows_page(["f4"], None)),
            ],
        )

        assert result.raised is None
        assert {(request.method, request.path) for request in result.requests} == {("POST", "/v5/flows/search")}
        bodies = [request.json() for request in result.requests]
        assert [body.get("cursor") for body in bodies] == [None, "cur-2", "cur-3"]
        assert all(body["include_archived"] is True and body["limit"] == FLOWS_PAGE_SIZE for body in bodies)
        assert [row["flow_id"] for row in result.rows] == ["f1", "f2", "f3", "f4"]
        assert result.saved_states == [
            MoEngageResumeConfig(flows_state={"cursor": "cur-2"}),
            MoEngageResumeConfig(flows_state={"cursor": "cur-3"}),
        ]
        assert result.final_state is None

    def test_resumes_flow_search_at_the_saved_cursor(self) -> None:
        result = _driver().run(
            "flows",
            [ScriptedResponse(json=_flows_page(["f9"], None))],
            resume_state=MoEngageResumeConfig(flows_state={"cursor": "cur-9"}),
        )

        assert result.raised is None
        assert [request.json().get("cursor") for request in result.requests] == ["cur-9"]

    @pytest.mark.parametrize(
        ("flow_teams", "expected_teams"),
        [(None, None), (" , ", None), ("Marketing, Growth ,", ["Marketing", "Growth"])],
    )
    def test_sends_team_names_only_when_configured(
        self, flow_teams: str | None, expected_teams: list[str] | None
    ) -> None:
        result = _driver(flow_teams=flow_teams).run("flows", [ScriptedResponse(json=_flows_page(["f1"], None))])

        assert result.raised is None
        assert result.requests[0].json().get("teams") == expected_teams


class TestMoEngageSourceCatalogs:
    @pytest.mark.parametrize(
        ("endpoint", "path", "rows"),
        [
            ("segments", "/v3/custom-segments", [{"id": "s1", "name": "Buyers"}, {"id": "s2", "name": "Churned"}]),
            (
                "subscription_categories",
                "/v5/subscription-categories",
                [{"name": "promotional", "display_name": "Promotional", "channel": "email"}],
            ),
        ],
    )
    def test_reads_the_whole_catalog_from_one_get(self, endpoint: str, path: str, rows: list[dict[str, Any]]) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json={"response_id": "r1", "type": "x", "data": rows})])

        assert result.raised is None
        assert [(request.method, request.path) for request in result.requests] == [("GET", path)]
        assert result.requests[0].headers["moe-appkey"] == "ws-1"
        assert result.rows == rows

    @pytest.mark.parametrize(("project_code", "expected_header"), [(None, None), (" p-1 ", "p-1")])
    def test_subscription_categories_forward_the_portfolio_project_code(
        self, project_code: str | None, expected_header: str | None
    ) -> None:
        result = _driver(project_code=project_code).run(
            "subscription_categories", [ScriptedResponse(json={"data": []})]
        )

        assert result.raised is None
        assert result.requests[0].headers.get("moe-project-code") == expected_header

    @pytest.mark.parametrize(
        ("pages", "expected_ids"),
        [
            ([["a1"], [], ["e1"]], ["a1", "e1"]),
            # A list archived between the ACTIVE and ARCHIVED calls comes back in both responses.
            ([["a1", "a2"], ["a2", "r1"], ["a1"]], ["a1", "a2", "r1"]),
            ([[], [], []], []),
        ],
    )
    def test_coupon_lists_read_every_status_and_keep_each_list_once(
        self, pages: list[list[str]], expected_ids: list[str]
    ) -> None:
        result = _driver().run(
            "coupon_lists",
            [
                ScriptedResponse(json={"data": [{"_id": list_id, "name": f"list-{list_id}"} for list_id in ids]})
                for ids in pages
            ],
        )

        assert result.raised is None
        assert [(request.method, request.path, request.param("status")) for request in result.requests] == [
            ("GET", "/v1/coupon-list", "ACTIVE"),
            ("GET", "/v1/coupon-list", "ARCHIVED"),
            ("GET", "/v1/coupon-list", "EXPIRED"),
        ]
        assert result.requests[0].headers["moe-appkey"] == "ws-1"
        assert [row["_id"] for row in result.rows] == expected_ids


class TestMoEngageSourceDailyReport:
    def test_resume_skips_days_already_yielded(self) -> None:
        today = datetime.now(UTC).date()
        result = _driver().run(
            "daily_campaign_report",
            [ScriptedResponse(json=_stats_page(["c1"]).json())],
            resume_state=MoEngageResumeConfig(report_day_state={"start": today.isoformat()}),
            incremental_field="date",
            db_incremental_field_last_value=today - timedelta(days=5),
        )

        assert result.raised is None
        assert [request.json()["start_date"] for request in result.requests] == [today.isoformat()]

    def test_incremental_run_starts_at_the_previous_sync_minus_the_applied_lookback(self) -> None:
        today = datetime.now(UTC).date()
        stored_watermark = today - timedelta(days=60)
        last_synced_at = datetime.combine(today - timedelta(days=1), datetime.min.time(), tzinfo=UTC)
        sent_bodies, _, _, _ = _drive(
            "daily_campaign_report",
            [_stats_page(["c1"]) for _ in range(6)],
            should_use_incremental_field=True,
            db_incremental_field_last_value=stored_watermark - timedelta(days=4),
            db_incremental_field_last_value_before_lookback=stored_watermark,
            last_synced_at=last_synced_at,
        )

        # The 4-day lookback the pipeline applied to the watermark applies to the last sync too.
        assert [body["start_date"] for body in sent_bodies] == [
            (today - timedelta(days=5 - i)).isoformat() for i in range(6)
        ]

    def test_full_refresh_starts_at_the_configured_date(self) -> None:
        today = datetime.now(UTC).date()
        start = today - timedelta(days=1)
        result = _driver(start.isoformat()).run(
            "daily_campaign_report",
            [ScriptedResponse(json=_stats_page(["c1"]).json()) for _ in range(2)],
        )

        assert result.raised is None
        assert [request.json()["start_date"] for request in result.requests] == [start.isoformat(), today.isoformat()]
        assert result.saved_states == [MoEngageResumeConfig(report_day_state={"start": today.isoformat()})]
        assert result.final_state is None


class TestMoEngageSourceCampaignReport:
    def test_requests_the_trailing_window_and_pages_by_offset(self) -> None:
        today = datetime.now(UTC).date()
        responses = [
            _stats_page([f"c{i}" for i in range(STATS_PAGE_SIZE)], current_page=1, total_pages=2),
            _stats_page(["c10"], current_page=2, total_pages=2),
        ]
        result = _driver().run("campaign_report", [ScriptedResponse(json=response.json()) for response in responses])

        window_start = (today - timedelta(days=REPORT_WINDOW_DAYS - 1)).isoformat()
        assert result.raised is None
        bodies = [request.json() for request in result.requests]
        assert all(body["start_date"] == window_start for body in bodies)
        assert all(body["end_date"] == today.isoformat() for body in bodies)
        assert [body["offset"] for body in bodies] == [0, STATS_PAGE_SIZE]
        assert len(result.rows) == STATS_PAGE_SIZE + 1
        assert result.rows[0]["start_date"] == window_start
        assert result.rows[0]["end_date"] == today.isoformat()

        # The window is anchored to today, so a checkpointed offset from a previous attempt would
        # point into a different result set; this endpoint restarts instead of resuming.
        assert result.saved_states == []


class TestValidateCredentials:
    @pytest.mark.parametrize(
        ("status", "is_valid", "message_fragment"),
        [
            (200, True, None),
        ],
    )
    def test_maps_probe_status_to_user_message(self, status: int, is_valid: bool, message_fragment: str | None) -> None:
        with scripted_network(always(ScriptedResponse(status=status, json={}))) as network:
            ok, message = validate_credentials("01", "ws-1", "key")

        assert {request.path for request in network.requests_log} == {"/v5/campaigns/search"}
        assert ok is is_valid
        if message_fragment is None:
            assert message is None
        else:
            assert message is not None and message_fragment in message.lower()

    def test_connection_failure_reports_the_data_center(self) -> None:
        with scripted_network(always(ConnectionError("boom"))) as network:
            ok, message = validate_credentials("01", "ws-1", "key")

        assert {request.path for request in network.requests_log} == {"/v5/campaigns/search"}
        assert ok is False
        assert message is not None and "data center" in message
