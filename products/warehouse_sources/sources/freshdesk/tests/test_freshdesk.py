from datetime import UTC, date, datetime
from typing import Any

import pytest

import requests

from products.warehouse_sources.sources.freshdesk._config import FreshdeskSourceConfig
from products.warehouse_sources.sources.freshdesk.freshdesk import (
    FreshdeskPageCapError,
    FreshdeskResumeConfig,
    _format_updated_since,
    validate_credentials,
)
from products.warehouse_sources.sources.freshdesk.source import FreshdeskSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


def _driver() -> SourceDriver:
    return SourceDriver(FreshdeskSource(), FreshdeskSourceConfig(subdomain="acme", api_key="key"))


class TestFormatUpdatedSince:
    @pytest.mark.parametrize(
        "value, expected",
        [
            (datetime(2026, 3, 4, 2, 58, 14, tzinfo=UTC), "2026-03-04T02:58:14Z"),
            (datetime(2026, 3, 4, 2, 58, 14), "2026-03-04T02:58:14Z"),
            (date(2026, 3, 4), "2026-03-04T00:00:00Z"),
            ("some-cursor", "some-cursor"),
        ],
    )
    def test_format_updated_since(self, value: Any, expected: str) -> None:
        assert _format_updated_since(value) == expected


class TestRequestParams:
    @pytest.mark.parametrize(
        "endpoint, should_use_incremental_field, last_value, param, expected",
        [
            ("contacts", True, datetime(2026, 3, 4, tzinfo=UTC), "_updated_since", "2026-03-04T00:00:00Z"),
            ("contacts", False, None, "_updated_since", None),
            ("tickets", True, datetime(2026, 3, 4, tzinfo=UTC), "updated_since", "2026-03-04T00:00:00Z"),
            # Without `updated_since` Freshdesk lists only the tickets created in the last 30 days.
            ("tickets", True, None, "updated_since", "2000-01-01T00:00:00Z"),
            ("tickets", False, None, "updated_since", "2000-01-01T00:00:00Z"),
        ],
    )
    def test_updated_since_param(
        self,
        endpoint: str,
        should_use_incremental_field: bool,
        last_value: datetime | None,
        param: str,
        expected: str | None,
    ) -> None:
        result = _driver().run(
            endpoint,
            [ScriptedResponse(json=[{"id": 1}])],
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=last_value,
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == [1]
        assert result.requests[0].param(param) == expected

    @pytest.mark.parametrize(
        "endpoint, response",
        [
            ("ticket_forms", [{"id": 1}]),
            ("custom_object_schemas", {"schemas": [{"id": 1}]}),
        ],
    )
    def test_endpoint_without_page_size_param_sends_no_per_page(self, endpoint: str, response: Any) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json=response)])

        assert result.raised is None
        assert [row["id"] for row in result.rows] == [1]
        assert result.requests[0].param("per_page") is None


TICKETS_PAGE_2 = "https://acme.freshdesk.com/api/v2/tickets?per_page=100&page=2"
SURVEYS_PAGE_2 = "https://acme.freshdesk.com/api/v2/customer-satisfaction/surveys?per_page=100&next_token=t2"


class TestPagination:
    @pytest.mark.parametrize(
        "endpoint, script, next_url",
        [
            (
                "tickets",
                [
                    ScriptedResponse(json=[{"id": 1}], headers={"Link": f'<{TICKETS_PAGE_2}>; rel="next"'}),
                    ScriptedResponse(json=[{"id": 2}]),
                ],
                TICKETS_PAGE_2,
            ),
            (
                "csat_surveys",
                [
                    ScriptedResponse(json={"data": [{"id": 1}], "paging": {"next": SURVEYS_PAGE_2, "previous": None}}),
                    ScriptedResponse(json={"data": [{"id": 2}], "paging": {"next": None, "previous": SURVEYS_PAGE_2}}),
                ],
                SURVEYS_PAGE_2,
            ),
        ],
    )
    def test_paginates_to_the_last_page_and_saves_state(
        self, endpoint: str, script: list[ScriptedResponse], next_url: str
    ) -> None:
        result = _driver().run(endpoint, script)

        assert result.raised is None
        assert [row["id"] for row in result.rows] == [1, 2]
        assert result.urls[1] == next_url
        # State saved once, after the first (only non-terminal) page.
        assert result.saved_states == [FreshdeskResumeConfig(next_url=next_url)]

    def test_resumes_from_saved_state(self) -> None:
        resume_url = "https://acme.freshdesk.com/api/v2/tickets?per_page=100&page=5"
        result = _driver().run(
            "tickets",
            [ScriptedResponse(json=[{"id": 50}])],
            resume_state=FreshdeskResumeConfig(next_url=resume_url),
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == [50]
        # First request must target the resumed URL, not a freshly-built initial URL.
        assert result.paths[0] == "/api/v2/tickets"
        assert result.requests[0].param("page") == "5"

    @pytest.mark.parametrize("status_code", [401, 403, 404])
    def test_non_retryable_status_raises(self, status_code: int) -> None:
        result = _driver().run("tickets", [ScriptedResponse(status=status_code, json={})])

        assert isinstance(result.raised, requests.HTTPError)
        assert result.paths == ["/api/v2/tickets"]


def _tickets_url(page: int, updated_since: str) -> str:
    return (
        "https://acme.freshdesk.com/api/v2/tickets?per_page=100&order_by=updated_at&order_type=asc"
        f"&updated_since={updated_since}&page={page}"
    )


class TestTicketsPageCap:
    def test_starts_a_new_window_past_the_page_cap(self) -> None:
        resume_url = _tickets_url(300, "2000-01-01T00:00:00Z")
        script = [
            ScriptedResponse(
                json=[{"id": 1, "updated_at": "2026-11-08T04:21:23Z"}, {"id": 2, "updated_at": "2026-11-08T04:21:24Z"}],
                headers={"Link": f'<{_tickets_url(301, "2000-01-01T00:00:00Z")}>; rel="next"'},
            ),
            ScriptedResponse(
                json=[{"id": 2, "updated_at": "2026-11-08T04:21:24Z"}, {"id": 3, "updated_at": "2026-11-09T00:00:00Z"}],
                headers={"Link": f'<{_tickets_url(2, "2026-11-08T04:21:24Z")}>; rel="next"'},
            ),
            ScriptedResponse(json=[{"id": 4, "updated_at": "2026-11-10T00:00:00Z"}]),
        ]

        result = _driver().run("tickets", script, resume_state=FreshdeskResumeConfig(next_url=resume_url))

        assert result.raised is None
        assert [row["id"] for row in result.rows] == [1, 2, 2, 3, 4]
        assert result.requests[1].param("page") is None
        assert result.requests[1].param("updated_since") == "2026-11-08T04:21:24Z"
        assert result.requests[1].param("order_type") == "asc"
        assert result.requests[2].param("page") == "2"
        # The new window is saved, so a resumed run does not go back to page 301.
        assert result.saved_states[0] == FreshdeskResumeConfig(
            next_url="https://acme.freshdesk.com/api/v2/tickets?per_page=100&order_by=updated_at&order_type=asc"
            "&updated_since=2026-11-08T04%3A21%3A24Z"
        )

    @pytest.mark.parametrize(
        "last_row",
        [
            {"id": 2, "updated_at": "2026-11-08T04:21:24Z"},
            {"id": 2, "updated_at": None},
        ],
    )
    def test_raises_when_the_window_cannot_move(self, last_row: dict[str, Any]) -> None:
        window_start = "2026-11-08T04:21:24Z"
        script = [
            ScriptedResponse(json=[last_row], headers={"Link": f'<{_tickets_url(301, window_start)}>; rel="next"'})
        ]

        result = _driver().run(
            "tickets", script, resume_state=FreshdeskResumeConfig(next_url=_tickets_url(300, window_start))
        )

        assert isinstance(result.raised, FreshdeskPageCapError)
        assert len(result.requests) == 1


class TestValidateCredentials:
    def test_connection_error_returns_none(self) -> None:
        with scripted_network(always(requests.ConnectionError("nope"))) as network:
            assert validate_credentials("acme", "key") is None

        assert {request.path for request in network.requests_log} == {"/api/v2/tickets"}


class TestFanout:
    @pytest.mark.parametrize(
        "last_value, expected",
        [
            (datetime(2026, 3, 4, tzinfo=UTC), "2026-03-04T00:00:00Z"),
            # A first sync must walk every ticket, not only those created in the last 30 days.
            (None, "2000-01-01T00:00:00Z"),
        ],
    )
    def test_conversations_incremental_windows_the_parent_walk(
        self, last_value: datetime | None, expected: str
    ) -> None:
        # The child endpoint takes no timestamp filter, so the watermark has to reach the
        # tickets request instead -- otherwise every sync re-walks every ticket.
        result = _driver().run(
            "conversations",
            [ScriptedResponse(json=[{"id": 10}]), ScriptedResponse(json=[{"id": 100}])],
            should_use_incremental_field=True,
            db_incremental_field_last_value=last_value,
        )

        assert result.raised is None
        assert result.requests[0].param("updated_since") == expected
        assert result.requests[0].param("order_type") == "asc"
        # The child request carries no watermark param of its own.
        assert result.requests[1].param("updated_since") is None

    def test_canned_responses_fan_out_from_folders(self) -> None:
        result = _driver().run(
            "canned_responses",
            [ScriptedResponse(json=[{"id": 1}]), ScriptedResponse(json=[{"id": 5, "folder_id": 1}])],
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == [5]
        assert result.paths[1] == "/api/v2/canned_response_folders/1/responses"

    @pytest.mark.parametrize(
        "endpoint, expected_paths",
        [
            (
                "solution_articles",
                [
                    "/api/v2/solutions/categories",
                    "/api/v2/solutions/categories/3/folders",
                    "/api/v2/solutions/folders/4/articles",
                ],
            ),
            (
                "discussion_topics",
                [
                    "/api/v2/discussions/categories",
                    "/api/v2/discussions/categories/3/forums",
                    "/api/v2/discussions/forums/4/topics",
                ],
            ),
            (
                "discussion_comments",
                [
                    "/api/v2/discussions/categories",
                    "/api/v2/discussions/categories/3/forums",
                    "/api/v2/discussions/forums/4/topics",
                    "/api/v2/discussions/topics/5/comments",
                ],
            ),
        ],
    )
    def test_chained_fan_out_walks_every_level(self, endpoint: str, expected_paths: list[str]) -> None:
        parent_ids = [3, 4, 5][: len(expected_paths) - 1]
        script = [ScriptedResponse(json=[{"id": parent_id}]) for parent_id in parent_ids]
        script.append(ScriptedResponse(json=[{"id": 1}]))

        result = _driver().run(endpoint, script)

        assert result.raised is None
        assert [row["id"] for row in result.rows] == [1]
        assert result.paths == expected_paths

    def test_ticket_watchers_become_one_row_per_ticket(self) -> None:
        result = _driver().run(
            "ticket_watchers",
            [
                ScriptedResponse(json=[{"id": 20}, {"id": 21}]),
                ScriptedResponse(json={"watcher_ids": [7001, 7002]}),
                ScriptedResponse(json={"watcher_ids": []}),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/api/v2/tickets", "/api/v2/tickets/20/watchers", "/api/v2/tickets/21/watchers"]
        # The watchers endpoint takes no page-size param.
        assert result.requests[1].param("per_page") is None
        # `ticket_id` is the primary key, and the response does not carry it.
        assert [(row["ticket_id"], row["watcher_ids"]) for row in result.rows] == [(20, [7001, 7002]), (21, [])]

    @pytest.mark.parametrize(
        "endpoint, script, expected_paths, parent_key, parent_value",
        [
            (
                "custom_object_records",
                [
                    ScriptedResponse(json={"schemas": [{"id": 30}]}),
                    ScriptedResponse(
                        json={
                            "records": [{"display_id": "BKG-1"}],
                            "_links": {"next": {"href": "/schemas/30/records?page_size=100&next_token=t2"}},
                        }
                    ),
                    ScriptedResponse(
                        json={
                            "records": [{"display_id": "BKG-2"}],
                            "_links": {"next": {"href": "/schemas/30/records?page_size=100&prev_token=t2&next_token="}},
                        }
                    ),
                ],
                ["/api/v2/custom_objects/schemas"] + ["/api/v2/custom_objects/schemas/30/records"] * 2,
                "schema_id",
                30,
            ),
            (
                "custom_object_records",
                [
                    ScriptedResponse(json={"schemas": [{"id": 30}]}),
                    ScriptedResponse(
                        json={
                            "records": [{"display_id": "BKG-1"}],
                            "_links": {"next": {"href": "/schemas/30/records?page_size=100&next_token=t2"}},
                        }
                    ),
                    ScriptedResponse(json={"records": [{"display_id": "BKG-2"}], "_links": {}}),
                ],
                ["/api/v2/custom_objects/schemas"] + ["/api/v2/custom_objects/schemas/30/records"] * 2,
                "schema_id",
                30,
            ),
            (
                "csat_survey_responses",
                [
                    ScriptedResponse(json={"data": [{"id": "s-1"}], "paging": {"next": None}}),
                    ScriptedResponse(
                        json={
                            "data": [{"id": "r-1"}],
                            "paging": {
                                "next": "https://acme.freshdesk.com/api/v2/customer-satisfaction/surveys/s-1/responses?per_page=100&next_token=t2"
                            },
                        }
                    ),
                    ScriptedResponse(json={"data": [{"id": "r-2", "survey_id": "s-1"}], "paging": {"next": None}}),
                ],
                ["/api/v2/customer-satisfaction/surveys"] + ["/api/v2/customer-satisfaction/surveys/s-1/responses"] * 2,
                "survey_id",
                "s-1",
            ),
        ],
    )
    def test_fan_out_pages_the_child_through_its_body_link(
        self,
        endpoint: str,
        script: list[ScriptedResponse],
        expected_paths: list[str],
        parent_key: str,
        parent_value: Any,
    ) -> None:
        result = _driver().run(endpoint, script)

        assert result.raised is None
        assert result.paths == expected_paths
        assert result.requests[2].param("next_token") == "t2"
        assert len(result.rows) == 2
        # The parent id is part of the child's primary key, so every row must carry it.
        assert {row[parent_key] for row in result.rows} == {parent_value}
