from datetime import UTC, date, datetime
from typing import Any, Optional

import pytest
from unittest import mock

from products.warehouse_sources.sources.opsgenie._config import OpsgenieSourceConfig
from products.warehouse_sources.sources.opsgenie.opsgenie import (
    PAGE_SIZE,
    OpsgenieResumeConfig,
    _to_epoch_ms,
    validate_credentials,
)
from products.warehouse_sources.sources.opsgenie.settings import OPSGENIE_ENDPOINTS
from products.warehouse_sources.sources.opsgenie.source import OpsgenieSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network

OPSGENIE_MODULE = "products.warehouse_sources.sources.opsgenie.opsgenie"


def _driver() -> SourceDriver:
    return SourceDriver(OpsgenieSource(), OpsgenieSourceConfig(api_key="key", region="us"))


def _page(items: list[dict[str, Any]], *, has_next: bool = False) -> ScriptedResponse:
    body: dict[str, Any] = {"data": items}
    if has_next:
        body["paging"] = {"next": "https://api.opsgenie.com/v2/alerts?offset=next"}
    return ScriptedResponse(json=body)


class TestToEpochMs:
    @pytest.mark.parametrize(
        "value,expected",
        [
            (datetime(2026, 3, 4, 2, 58, 14, tzinfo=UTC), 1772593094000),
            (datetime(2026, 3, 4, 2, 58, 14), 1772593094000),
            (date(2026, 3, 4), 1772582400000),
            ("2026-03-04T02:58:14Z", 1772593094000),
            ("2026-03-04T02:58:14+00:00", 1772593094000),
            (1772593094000, 1772593094000),
            ("not-a-date", None),
            (None, None),
        ],
    )
    def test_conversion(self, value: Any, expected: Optional[int]) -> None:
        assert _to_epoch_ms(value) == expected


class TestPagination:
    def test_paginates_and_progresses_offset(self) -> None:
        full_page = [{"id": str(i)} for i in range(PAGE_SIZE)]
        result = _driver().run("alerts", [_page(full_page, has_next=True), _page([{"id": "last"}])])

        assert result.raised is None
        assert [row["id"] for row in result.rows] == [*(str(i) for i in range(PAGE_SIZE)), "last"]
        assert result.params("offset") == ["0", str(PAGE_SIZE)]
        assert result.params("limit") == [str(PAGE_SIZE), str(PAGE_SIZE)]
        # State is checkpointed once (the next offset) after the first page; the short final
        # page has no next link, so no further checkpoint is written.
        assert result.saved_states == [OpsgenieResumeConfig(offset=PAGE_SIZE)]

    def test_search_endpoint_incremental_sends_created_at_query(self) -> None:
        result = _driver().run(
            "alerts",
            [_page([{"id": "a"}])],
            should_use_incremental_field=True,
            db_incremental_field_last_value=datetime(2026, 1, 1, tzinfo=UTC),
        )

        assert result.raised is None
        assert result.requests[0].param("query") == "createdAt >= 1767225600000"

    @pytest.mark.parametrize(
        "endpoint,path,body",
        [
            ("teams", "/v2/teams", {"data": [{"id": "t1"}, {"id": "t2"}]}),
            ("maintenance", "/v1/maintenance", {"data": [{"id": "t1"}, {"id": "t2"}]}),
            ("heartbeats", "/v2/heartbeats", {"data": {"heartbeats": [{"name": "t1"}, {"name": "t2"}]}}),
            ("alert_policies", "/v2/policies/alert", {"data": [{"id": "t1"}, {"id": "t2"}]}),
        ],
    )
    def test_single_page_endpoint_reads_rows_under_its_selector(
        self, endpoint: str, path: str, body: dict[str, Any]
    ) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json=body)])

        assert result.raised is None
        assert result.paths == [path]
        assert result.params("limit") == [None]
        assert result.params("offset") == [None]
        key = OPSGENIE_ENDPOINTS[endpoint].primary_keys[0]
        assert [row[key] for row in result.rows] == ["t1", "t2"]

    def test_empty_page_stops_iteration(self) -> None:
        result = _driver().run("alerts", [_page([], has_next=True)])

        assert result.raised is None
        assert result.rows == []
        assert len(result.requests) == 1
        assert result.saved_states == []

    def test_search_cap_reslices_into_new_created_at_window(self) -> None:
        items = [{"id": str(i), "createdAt": "2026-01-02T00:00:00Z"} for i in range(PAGE_SIZE)]
        window_ms = int(datetime(2026, 1, 2, tzinfo=UTC).timestamp() * 1000)

        with mock.patch(f"{OPSGENIE_MODULE}.MAX_SEARCH_RESULTS", PAGE_SIZE):
            result = _driver().run("alerts", [_page(items, has_next=True), _page([{"id": "in-window"}])])

        # The offset resets and the query re-anchors on the last row's createdAt instead of
        # truncating at the 20,000-result cap.
        assert result.raised is None
        assert len(result.rows) == PAGE_SIZE + 1
        assert result.params("offset") == ["0", "0"]
        assert result.requests[1].param("query") == f"createdAt >= {window_ms}"
        assert result.saved_states[-1] == OpsgenieResumeConfig(offset=0, window_start_ms=window_ms)

    def test_search_cap_stops_when_window_cannot_advance(self) -> None:
        window_ms = int(datetime(2026, 1, 2, tzinfo=UTC).timestamp() * 1000)
        items = [{"id": str(i), "createdAt": "2026-01-02T00:00:00Z"} for i in range(PAGE_SIZE)]

        with mock.patch(f"{OPSGENIE_MODULE}.MAX_SEARCH_RESULTS", PAGE_SIZE):
            result = _driver().run(
                "alerts", [_page(items, has_next=True)], resume_state=OpsgenieResumeConfig(0, window_ms)
            )

        # Every row shares the current window's createdAt, so re-slicing would loop on the same
        # page forever — the iterator yields what it has and stops instead.
        assert result.raised is None
        assert len(result.rows) == PAGE_SIZE
        assert len(result.requests) == 1


class TestFanout:
    def test_incident_timeline_walks_each_incidents_cursor(self) -> None:
        result = _driver().run(
            "incident_timeline_entries",
            [
                _page([{"id": "inc-1"}]),
                ScriptedResponse(json={"data": {"entries": [{"id": "e1"}], "nextOffset": "e1"}}),
                ScriptedResponse(json={"data": {"entries": [{"id": "e2"}]}}),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/v1/incidents",
            "/v2/incident-timelines/inc-1/entries",
            "/v2/incident-timelines/inc-1/entries",
        ]
        assert result.requests[0].param("sort") == "createdAt"
        assert result.params("offset") == ["0", None, "e1"]
        assert result.params("limit") == [str(PAGE_SIZE), "20", "20"]
        assert [(row["incident_id"], row["id"]) for row in result.rows] == [("inc-1", "e1"), ("inc-1", "e2")]
        assert result.saved_states == []

    @pytest.mark.parametrize(
        "endpoint,parent_path,child_path,parent_key,text_field",
        [
            ("alert_logs", "/v2/alerts", "/v2/alerts/p1/logs", "alert_id", "log"),
            ("alert_notes", "/v2/alerts", "/v2/alerts/p1/notes", "alert_id", "note"),
            ("incident_logs", "/v1/incidents", "/v1/incidents/p1/logs", "incident_id", "log"),
            ("incident_notes", "/v1/incidents", "/v1/incidents/p1/notes", "incident_id", "note"),
        ],
    )
    def test_child_follows_each_parents_next_link(
        self, endpoint: str, parent_path: str, child_path: str, parent_key: str, text_field: str
    ) -> None:
        next_url = f"https://api.opsgenie.com{child_path}?offset=o1&direction=next&limit=100&order=asc"
        result = _driver().run(
            endpoint,
            [
                _page([{"id": "p1"}]),
                ScriptedResponse(json={"data": [{"offset": "o1", text_field: "first"}], "paging": {"next": next_url}}),
                ScriptedResponse(
                    json={"data": [{"offset": "o2", text_field: "second"}], "paging": {"first": next_url}}
                ),
            ],
        )

        assert result.raised is None
        assert result.paths == [parent_path, child_path, child_path]
        assert result.requests[0].param("sort") == "createdAt"
        assert result.requests[1].param("order") == "asc"
        assert result.requests[1].param("direction") == "next"
        assert result.params("offset") == ["0", None, "o1"]
        assert [(row[parent_key], row["offset"]) for row in result.rows] == [("p1", "o1"), ("p1", "o2")]

    @pytest.mark.parametrize(
        "endpoint,child_row,key_fields,expected_key",
        [
            ("alert_logs", {"offset": "o1", "log": "created"}, ("alert_id", "offset"), ("p2", "o1")),
            ("alert_notes", {"offset": "o1", "note": "rollback started"}, ("alert_id", "offset"), ("p2", "o1")),
            (
                "alert_recipients",
                {"user": {"id": "u1", "username": "a@example.com"}, "state": "action", "method": "Acknowledge"},
                ("alert_id", "user_id", "username"),
                ("p2", "u1", "a@example.com"),
            ),
            ("alert_recipients", {"state": "notactive", "method": ""}, ("alert_id", "user_id"), ("p2", None)),
            ("incident_logs", {"offset": "o1", "log": "Incident resolved"}, ("incident_id", "offset"), ("p2", "o1")),
            ("incident_notes", {"offset": "o1", "note": "paged db team"}, ("incident_id", "offset"), ("p2", "o1")),
            (
                "user_contacts",
                {"id": "c1", "method": "sms", "to": "1-5550100", "status": {"enabled": True}},
                ("user_id", "id", "method"),
                ("p2", "c1", "sms"),
            ),
        ],
    )
    def test_child_skips_parent_deleted_after_listing(
        self,
        endpoint: str,
        child_row: dict[str, Any],
        key_fields: tuple[str, ...],
        expected_key: tuple[Any, ...],
    ) -> None:
        result = _driver().run(
            endpoint,
            [
                _page([{"id": "gone"}, {"id": "p2"}]),
                ScriptedResponse(status=404, json={"message": "Not found"}),
                ScriptedResponse(json={"data": [child_row]}),
            ],
        )

        assert result.raised is None
        assert [tuple(row[field] for field in key_fields) for row in result.rows] == [expected_key]

    def test_alert_logs_refuse_next_link_to_another_host(self) -> None:
        result = _driver().run(
            "alert_logs",
            [
                _page([{"id": "a1"}]),
                ScriptedResponse(
                    json={"data": [{"offset": "o1"}], "paging": {"next": "https://evil.example.com/logs?offset=o1"}}
                ),
            ],
        )

        assert result.raised is not None
        assert [request.origin for request in result.requests] == ["https://api.opsgenie.com"] * 2

    @pytest.mark.parametrize(
        "endpoint,parent_path,child_body,expected",
        [
            (
                "team_members",
                "/v2/teams",
                {
                    "data": {
                        "id": "p1",
                        "members": [{"user": {"id": "u1", "username": "a@example.com"}, "role": "admin"}],
                    }
                },
                {"team_id": "p1", "user_id": "u1", "username": "a@example.com", "role": "admin"},
            ),
            (
                "schedule_on_calls",
                "/v2/schedules",
                {"data": {"_parent": {"id": "p1"}, "onCallRecipients": ["a@example.com"]}},
                {"schedule_id": "p1", "onCallRecipients": ["a@example.com"]},
            ),
        ],
    )
    def test_single_object_child_becomes_keyed_rows(
        self, endpoint: str, parent_path: str, child_body: dict[str, Any], expected: dict[str, Any]
    ) -> None:
        result = _driver().run(endpoint, [_page([{"id": "p1"}]), ScriptedResponse(json=child_body)])

        assert result.raised is None
        assert result.paths[0] == parent_path
        assert result.requests[0].param("limit") is None
        assert len(result.rows) == 1
        assert expected.items() <= result.rows[0].items()

    def test_resume_skips_completed_parents(self) -> None:
        resume = OpsgenieResumeConfig(
            fanout_state={"completed": ["/v2/schedules/s1/rotations"], "current": None, "child_state": None}
        )
        result = _driver().run(
            "schedule_rotations",
            [_page([{"id": "s1"}, {"id": "s2"}]), _page([{"id": "r2"}])],
            resume_state=resume,
        )

        assert result.raised is None
        assert result.paths == ["/v2/schedules", "/v2/schedules/s2/rotations"]
        assert [(row["schedule_id"], row["id"]) for row in result.rows] == [("s2", "r2")]


class TestValidateCredentials:
    @pytest.mark.parametrize(
        "status_code,expected_ok,expected_status",
        [
            (403, False, 403),
            (422, False, 422),
        ],
    )
    def test_status_mapping(self, status_code: int, expected_ok: bool, expected_status: int) -> None:
        response = ScriptedResponse(status=status_code, json={})
        responses = always(response) if status_code == 500 else [response]
        with scripted_network(responses) as network:
            ok, status, _error = validate_credentials("key", "us")

        assert ok is expected_ok
        assert status == expected_status
        assert network.requests_log[0].path == "/v2/users"
        assert network.requests_log[0].param("limit") == "1"


class TestOpsgenieSourceResponse:
    @pytest.mark.parametrize("endpoint", list(OPSGENIE_ENDPOINTS.keys()))
    def test_every_endpoint_builds_a_response(self, endpoint: str) -> None:
        result = _driver().run(endpoint, [_page([])])
        response = result.response

        assert result.raised is None
        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == OPSGENIE_ENDPOINTS[endpoint].primary_keys
        assert callable(response.items)
