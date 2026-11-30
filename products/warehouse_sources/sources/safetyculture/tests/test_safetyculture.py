from datetime import UTC, date, datetime
from typing import Any, Optional

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.safetyculture._config import SafetyCultureSourceConfig
from products.warehouse_sources.sources.safetyculture.safetyculture import (
    SafetyCultureResumeConfig,
    _format_modified_after,
    check_access,
)
from products.warehouse_sources.sources.safetyculture.settings import ENDPOINTS, SAFETYCULTURE_ENDPOINTS
from products.warehouse_sources.sources.safetyculture.source import SafetyCultureSource
from products.warehouse_sources.sources.sdk import RESTClientRetryableError
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network

BASE_URL = "https://api.safetyculture.io"


def _response(
    items: Optional[list[dict[str, Any]]],
    next_page: Optional[str] = None,
    *,
    raw_body: Any = None,
    status: int = 200,
) -> ScriptedResponse:
    if raw_body is not None:
        body: Any = raw_body
    else:
        body = {"metadata": {"next_page": next_page, "remaining_records": 0}, "data": items or []}
    return ScriptedResponse(status=status, json=body)


def _driver() -> SourceDriver:
    return SourceDriver(SafetyCultureSource(), SafetyCultureSourceConfig(api_token="sc-token"))


class TestFormatModifiedAfter:
    @parameterized.expand(
        [
            ("aware_datetime", datetime(2024, 1, 28, 23, 14, 23, tzinfo=UTC), "2024-01-28T23:14:23.000Z"),
            ("naive_datetime", datetime(2024, 1, 28, 23, 14, 23), "2024-01-28T23:14:23.000Z"),
            ("date", date(2024, 1, 28), "2024-01-28T00:00:00.000Z"),
            ("string_passthrough", "2024-01-28T23:14:23.000Z", "2024-01-28T23:14:23.000Z"),
        ]
    )
    def test_internet_date_time_format(self, _name: str, value: Any, expected: str) -> None:
        # Since 2025-02-01 SafetyCulture rejects timestamps that aren't Internet Date-Time format.
        assert _format_modified_after(value) == expected


class TestInitialRequest:
    @parameterized.expand(
        [
            (
                "inspections_modified_after",
                "inspections",
                "modified_at",
                datetime(2024, 3, 1, tzinfo=UTC),
                {"archived": "both", "completed": "both", "modified_after": "2024-03-01T00:00:00.000Z"},
            ),
            # The watermark is the latest due time, up to a month ahead of the last sync, so the
            # filter rewinds to re-read occurrences whose status can still change.
            (
                "schedule_occurrences_rewinds_datetime_watermark",
                "schedule_occurrences",
                "due_time",
                datetime(2024, 3, 1, 12, 30, tzinfo=UTC),
                {"limit": "1000", "start_date": "2024-01-16T12:30:00.000Z"},
            ),
            (
                "schedule_occurrences_rewinds_string_watermark",
                "schedule_occurrences",
                "due_time",
                "2024-03-01T12:30:00Z",
                {"limit": "1000", "start_date": "2024-01-16T12:30:00.000Z"},
            ),
            (
                "schedule_occurrences_rewinds_naive_watermark_as_utc",
                "schedule_occurrences",
                "due_time",
                datetime(2024, 3, 1, 12, 30),
                {"limit": "1000", "start_date": "2024-01-16T12:30:00.000Z"},
            ),
            # Events never change, so the watermark is sent as is, on the feed's own param.
            (
                "activity_log_events_triggered_after",
                "activity_log_events",
                "event_at",
                "2024-03-01T12:30:00Z",
                {"triggered_after": "2024-03-01T12:30:00Z"},
            ),
            (
                "contractor_companies_modified_after",
                "contractor_companies",
                "modified_at",
                datetime(2024, 3, 1, 12, 30, tzinfo=UTC),
                {"modified_after": "2024-03-01T12:30:00.000Z"},
            ),
        ]
    )
    def test_incremental_first_request_carries_the_watermark_filter(
        self, _name: str, endpoint: str, incremental_field: str, watermark: Any, expected: dict[str, str]
    ) -> None:
        result = _driver().run(
            endpoint,
            [_response([{"id": "a"}])],
            incremental_field=incremental_field,
            db_incremental_field_last_value=watermark,
        )

        assert {name: values[0] for name, values in result.queries[0].items()} == expected

    @parameterized.expand(
        [
            # The issues feed documents no modified_after — a stale watermark must never leak into it.
            ("issues", "modified_at", {}),
            ("action_timeline_items", "modified_at", {}),
            ("training_course_progress", "modified_at", {"completionStatus": "COMPLETION_STATUS_ALL"}),
            # Investigation rows carry `modified_at`, but the feed documents no filter on it.
            ("investigations", "modified_at", {}),
        ]
    )
    def test_full_refresh_endpoint_never_sends_a_watermark(
        self, endpoint: str, incremental_field: str, expected: dict[str, str]
    ) -> None:
        result = _driver().run(
            endpoint,
            [_response([{"id": "a"}])],
            incremental_field=incremental_field,
            db_incremental_field_last_value=datetime(2024, 3, 1, tzinfo=UTC),
        )

        assert {name: values[0] for name, values in result.queries[0].items()} == expected

    def test_schedule_occurrences_without_a_watermark_uses_the_default_window(self) -> None:
        result = _driver().run("schedule_occurrences", [_response([{"id": "a", "target_id": "t"}])])

        assert result.urls[0] == f"{BASE_URL}/scheduling/v1/feed/schedule_occurrences?limit=1000"
        assert {name: values[0] for name, values in result.queries[0].items()} == {"limit": "1000"}


class TestPagination:
    def test_follows_next_page_verbatim_and_checkpoints(self) -> None:
        result = _driver().run(
            "users",
            [
                _response([{"id": "a"}], next_page="/feed/users?opaque-cursor=xyz"),
                _response([{"id": "b"}], next_page=None),
            ],
        )

        assert result.rows == [{"id": "a"}, {"id": "b"}]
        # Page 2 targets the server-issued next_page (resolved to the API host), and carries no
        # re-appended query params.
        assert result.urls[1] == f"{BASE_URL}/feed/users?opaque-cursor=xyz"
        assert set(result.queries[1]) == {"opaque-cursor"}
        # State is saved after the first page yields, holding the next page to fetch.
        assert result.saved_states == [SafetyCultureResumeConfig(next_page=f"{BASE_URL}/feed/users?opaque-cursor=xyz")]

    def test_offhost_next_page_rejected_before_send(self) -> None:
        # An absolute, off-host metadata.next_page is followed verbatim, so it must be rejected by the
        # client's host pin before the Bearer token can be replayed to an attacker-controlled host.
        result = _driver().run(
            "users",
            [
                _response([{"id": "a"}], next_page="https://evil.example/feed/users?opaque-cursor=xyz"),
                _response([{"id": "b"}], next_page=None),
            ],
        )

        assert isinstance(result.raised, ValueError)
        assert "disallowed host" in str(result.raised)
        # Only the on-host first page went out; the off-host next_page never reached the network.
        assert len(result.requests) == 1

    @parameterized.expand(
        [
            ("relative_saved_path", "/feed/users?opaque-cursor=xyz"),
            ("absolute_saved_url", f"{BASE_URL}/feed/users?opaque-cursor=xyz"),
        ]
    )
    def test_resumes_from_saved_next_page(self, _name: str, saved: str) -> None:
        # A relative path (historic save) and an absolute URL (new save) both resolve to the same
        # request, and the initial unfiltered page is never fetched.
        result = _driver().run(
            "users",
            [_response([{"id": "b"}], next_page=None)],
            resume_state=SafetyCultureResumeConfig(next_page=saved),
        )

        assert result.rows == [{"id": "b"}]
        assert len(result.requests) == 1
        assert result.urls[0] == f"{BASE_URL}/feed/users?opaque-cursor=xyz"

    def test_a_run_with_no_saved_state_starts_from_the_first_page(self) -> None:
        result = _driver().run("users", [_response([{"id": "a"}], next_page=None)])

        assert result.urls[0] == f"{BASE_URL}/feed/users"

    def test_empty_first_page_yields_nothing_and_no_checkpoint(self) -> None:
        result = _driver().run("users", [_response([], next_page=None)])

        assert result.rows == []
        assert result.saved_states == []

    @parameterized.expand(
        [
            ("null_next_page", {"metadata": {"next_page": None}, "data": [{"id": "a"}]}),
            ("missing_metadata", {"data": [{"id": "a"}]}),
            ("empty_next_page", {"metadata": {"next_page": ""}, "data": [{"id": "a"}]}),
        ]
    )
    def test_terminal_next_page_shapes_stop(self, _name: str, body: dict) -> None:
        result = _driver().run("users", [_response(None, raw_body=body)])

        assert result.rows == [{"id": "a"}]
        assert len(result.requests) == 1
        assert result.saved_states == []


def _structures_response(results: list[dict[str, Any]], next_page_token: str = "") -> ScriptedResponse:
    return _response(
        None,
        raw_body={"results": results, "next_page_token": next_page_token, "total_count": len(results)},
    )


def _structures_body(structure_type: str, page_token: Optional[str] = None) -> dict[str, Any]:
    page: dict[str, Any] = {"page_size": 100}
    if page_token:
        page["page_token"] = page_token
    return {
        "params": {"query": "", "include_fields": True, "page": page},
        "structure_type": {"system_structure_type": structure_type},
    }


class TestStructures:
    def test_walks_each_structure_type_with_body_page_token(self) -> None:
        result = _driver().run(
            "structures",
            [
                _structures_response([{"structure_uuid": "s1"}], next_page_token="tok-1"),
                _structures_response([{"structure_uuid": "s2"}]),
                # Protobuf JSON drops an empty `results`, so a type with no structures has no key.
                _response(None, raw_body={"next_page_token": ""}),
            ],
        )

        assert result.rows == [{"structure_uuid": "s1"}, {"structure_uuid": "s2"}]
        assert result.urls == [f"{BASE_URL}/structures/v1/structures/search"] * 3
        assert [request.json() for request in result.requests] == [
            _structures_body("SYSTEM_STRUCTURE_TYPE_SITE"),
            _structures_body("SYSTEM_STRUCTURE_TYPE_SITE", "tok-1"),
            _structures_body("SYSTEM_STRUCTURE_TYPE_GROUP"),
        ]
        assert result.saved_states == [
            SafetyCultureResumeConfig(structure_type_index=0, page_token="tok-1"),
            SafetyCultureResumeConfig(structure_type_index=1, page_token=None),
        ]

    def test_repeated_page_token_ends_the_structure_type(self) -> None:
        result = _driver().run(
            "structures",
            [
                _structures_response([{"structure_uuid": "s1"}], next_page_token="tok-1"),
                _structures_response([{"structure_uuid": "s2"}], next_page_token="tok-1"),
                _structures_response([{"structure_uuid": "g1"}]),
            ],
        )

        assert result.rows == [{"structure_uuid": "s1"}, {"structure_uuid": "s2"}, {"structure_uuid": "g1"}]
        assert result.requests[2].json() == _structures_body("SYSTEM_STRUCTURE_TYPE_GROUP")

    def test_resumes_from_saved_structure_type_and_token(self) -> None:
        result = _driver().run(
            "structures",
            [_structures_response([{"structure_uuid": "g2"}])],
            resume_state=SafetyCultureResumeConfig(structure_type_index=1, page_token="tok-g"),
        )

        assert result.rows == [{"structure_uuid": "g2"}]
        assert [request.json() for request in result.requests] == [
            _structures_body("SYSTEM_STRUCTURE_TYPE_GROUP", "tok-g")
        ]

    def test_a_run_with_no_saved_state_starts_from_the_first_structure_type(self) -> None:
        result = _driver().run("structures", [_structures_response([{"structure_uuid": "s1"}])])

        assert result.requests[0].json() == _structures_body("SYSTEM_STRUCTURE_TYPE_SITE")


class TestErrorHandling:
    @parameterized.expand([("rate_limited", 429), ("server_error", 500), ("bad_gateway", 503)])
    def test_retryable_statuses_raise_retryable_after_exhausting(self, _name: str, status: int) -> None:
        result = _driver().run("users", always(_response([{"id": "a"}], status=status)))

        assert isinstance(result.raised, RESTClientRetryableError)
        # Retried before giving up.
        assert len(result.requests) > 1

    @parameterized.expand([("unauthorized", 401), ("forbidden", 403), ("not_found", 404)])
    def test_client_errors_raise_for_status(self, _name: str, status: int) -> None:
        result = _driver().run("users", [_response(None, raw_body={}, status=status)])

        assert isinstance(result.raised, requests.HTTPError)
        # A permanent client error is not retried.
        assert len(result.requests) == 1

    @parameterized.expand(
        [
            ("non_dict_body", [{"id": "a"}]),
            ("non_list_data", {"metadata": {}, "data": {"id": "a"}}),
            ("dict_without_data", {"metadata": {}}),
        ]
    )
    def test_unexpected_200_payload_is_retryable(self, _name: str, body: Any) -> None:
        # A 200 whose body isn't the documented {"metadata", "data": [...]} envelope is retried.
        result = _driver().run("users", always(_response(None, raw_body=body)))

        assert isinstance(result.raised, RESTClientRetryableError)
        assert len(result.requests) > 1

    def test_bearer_token_redacted_from_errors(self) -> None:
        # The framework auth scrubs the token from any raised error message.
        result = _driver().run("users", [_response(None, raw_body={}, status=401)])

        assert isinstance(result.raised, requests.HTTPError)
        assert "sc-token" not in str(result.raised)


class TestCheckAccess:
    @parameterized.expand(
        [
            (403, 403, None),
        ]
    )
    def test_status_mapping(self, status: int, expected_status: int, expected_message: str | None) -> None:
        with scripted_network(always(ScriptedResponse(status=status))):
            assert check_access("sc-token") == (expected_status, expected_message)

    def test_structures_probe_posts_a_scoped_search(self) -> None:
        with scripted_network([ScriptedResponse(json={})]) as network:
            assert check_access("sc-token", "/structures/v1/structures/search", "SYSTEM_STRUCTURE_TYPE_SITE") == (
                200,
                None,
            )

        assert [request.method for request in network.requests_log] == ["POST"]
        assert network.requests_log[0].json() == {
            "structure_type": {"system_structure_type": "SYSTEM_STRUCTURE_TYPE_SITE"},
            "params": {"page": {"page_size": 1}},
        }


class TestSafetyCultureSourceResponse:
    @parameterized.expand([(e,) for e in ENDPOINTS])
    def test_source_response_shape(self, endpoint: str) -> None:
        result = _driver().run(
            endpoint, always(_response(None, raw_body={"metadata": {"next_page": None}, "data": [], "results": []}))
        )

        response = result.response
        assert response is not None
        config = SAFETYCULTURE_ENDPOINTS[endpoint]
        assert response.name == endpoint
        assert response.primary_keys == config.primary_keys
        # These incremental feeds document no row order, so a resumed run must not skip below its cursor.
        unordered = {"schedule_occurrences", "activity_log_events", "contractor_companies"}
        assert response.sort_mode == (None if endpoint in unordered else "asc")
        if config.partition_key:
            assert response.partition_mode == "datetime"
            assert response.partition_format == "month"
            assert response.partition_keys == [config.partition_key]
        else:
            assert response.partition_mode is None
            assert response.partition_keys is None

    @parameterized.expand(
        [
            ("group_users", {"user_id": "user_1", "group_id": "role_1", "organisation_id": "role_org"}),
            ("site_members", {"site_id": "location_1", "member_id": "user_1"}),
            (
                "action_assignees",
                {"id": "aa_1", "action_id": "audit_1", "assignee_id": "user_1", "name": "Ada", "type": "USER"},
            ),
            (
                "issue_assignees",
                {"id": "ia_1", "issue_id": "issue_1", "assignee_id": "user_1", "modified_at": "2024-03-01T00:00:00Z"},
            ),
            (
                "schedule_occurrences",
                {
                    "id": "scheduleitem_1_occurrence_1705338000000_user_1",
                    "target_id": "location_1",
                    "due_time": "2024-01-15T17:00:00Z",
                },
            ),
            ("training_course_progress", {"courseId": "course_1", "userId": "user_1", "progressPercent": 50}),
            ("investigations", {"investigation_id": "inv_1", "title": "Forklift near miss", "status_title": "Open"}),
            (
                "investigation_fields",
                {"investigation_id": "inv_1", "field_id": "fld_1", "field_instance_id": "fldi_1", "content": "Notes"},
            ),
            (
                "investigation_detail_fields",
                {
                    "investigation_id": "inv_1",
                    "detail_field_id": "dfld_1",
                    "detail_field_instance_id": "dfldi_1",
                    "detail_field_type": "site",
                },
            ),
            (
                "investigation_relationships",
                {"investigation_id": "inv_1", "resource_type": "ISSUE", "resource_id": "issue_1"},
            ),
            ("assets_maintenance", {"asset_id": "asset_1", "plan_id": "plan_1", "service_status": "DUE"}),
            ("contractor_companies", {"company_id": "company_1", "company_name": "Example Contractors"}),
            ("contractor_company_members", {"company_id": "company_1", "user_id": "user_1", "user_role": "member"}),
        ]
    )
    def test_join_feed_primary_keys_exist_on_documented_rows(self, endpoint: str, row: dict[str, Any]) -> None:
        # The membership feeds have no `id`, so the default primary key would make every merge fail.
        result = _driver().run(endpoint, [_response([row])])

        assert result.response is not None
        assert result.rows == [row]
        assert result.response.primary_keys
        assert all(row.get(key) for key in result.response.primary_keys)

    @parameterized.expand(
        [
            ("occurrence_missing", "schedule_occurrences", {"id": "occ_1"}, {"id": "occ_1", "target_id": ""}),
            (
                "occurrence_null",
                "schedule_occurrences",
                {"id": "occ_1", "target_id": None},
                {"id": "occ_1", "target_id": ""},
            ),
            (
                "occurrence_empty",
                "schedule_occurrences",
                {"id": "occ_1", "target_id": ""},
                {"id": "occ_1", "target_id": ""},
            ),
            (
                "asset_maintenance_missing_plan",
                "assets_maintenance",
                {"asset_id": "asset_1"},
                {"asset_id": "asset_1", "plan_id": ""},
            ),
        ]
    )
    def test_row_without_an_optional_key_field_gets_a_mergeable_key(
        self, _name: str, endpoint: str, row: dict[str, Any], expected: dict[str, Any]
    ) -> None:
        # A null merge key never matches, so every merge would add the row again.
        result = _driver().run(endpoint, [_response([row])])

        assert result.rows == [expected]

    def test_incremental_endpoints_match_documented_modified_after_support(self) -> None:
        # Only these feeds document a server-side filter on a column their rows carry: five
        # `modified_after` feeds on `modified_at`, schedule occurrences' `start_date` on `due_time`, and
        # activity log events' `triggered_after` on `event_at`.
        # action_assignees, action_timeline_items and training_course_progress accept a modified filter,
        # but their rows carry no modified time for the watermark.
        # Flipping any other endpoint to incremental would ship a full-refresh-cost "incremental" sync.
        incremental = {name for name, config in SAFETYCULTURE_ENDPOINTS.items() if config.supports_incremental}
        assert incremental == {
            "inspections",
            "inspection_items",
            "templates",
            "actions",
            "schedule_occurrences",
            "activity_log_events",
            "contractor_companies",
        }
