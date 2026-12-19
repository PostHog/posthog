from datetime import UTC, datetime
from typing import Any

import pytest

from products.warehouse_sources.sources.kirora._config import KiroraSourceConfig
from products.warehouse_sources.sources.kirora.kirora import (
    KiroraResumeConfig,
    endpoint_permissions,
    validate_credentials,
)
from products.warehouse_sources.sources.kirora.source import KiroraSource
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    route,
    scripted_network,
)


def _driver() -> SourceDriver:
    return SourceDriver(KiroraSource(), KiroraSourceConfig(api_key="kirora_test"))


def _page(*ids: str, next_cursor: str | None = None, **row: Any) -> ScriptedResponse:
    return ScriptedResponse(
        json={
            "data": [{"id": row_id, **row} for row_id in ids],
            "meta": {"pagination": {"limit": 100, "nextCursor": next_cursor}},
        }
    )


class TestKiroraLists:
    def test_walks_next_cursor_to_the_null_cursor_and_saves_it_before_each_next_page(self) -> None:
        result = _driver().run(
            "contacts",
            [
                _page("a", next_cursor="c2"),
                _page("b", next_cursor="c3"),
                _page("c"),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/v1/contacts"] * 3
        assert result.params("cursor") == [None, "c2", "c3"]
        assert result.params("limit") == ["100"] * 3
        assert [row["id"] for row in result.rows] == ["a", "b", "c"]
        assert result.saved_states == [
            KiroraResumeConfig(paginator_state={"cursor": "c2"}),
            KiroraResumeConfig(paginator_state={"cursor": "c3"}),
        ]
        assert result.requests[0].headers["authorization"] == "Bearer kirora_test"

    def test_resume_starts_at_the_saved_cursor(self) -> None:
        result = _driver().run(
            "campaigns",
            [_page("b")],
            resume_state=KiroraResumeConfig(paginator_state={"cursor": "c2"}),
        )

        assert result.raised is None
        assert result.params("cursor") == ["c2"]
        assert [row["id"] for row in result.rows] == ["b"]

    @pytest.mark.parametrize(
        "endpoint,path,params",
        [
            ("archived_campaigns", "/v1/campaigns", {"archived": "true"}),
            ("sms_suppressions", "/v1/suppressions", {"channel": "sms"}),
        ],
    )
    def test_tables_that_share_a_list_send_their_own_filter(
        self, endpoint: str, path: str, params: dict[str, str]
    ) -> None:
        result = _driver().run(endpoint, [_page("a")])

        assert result.raised is None
        assert result.paths == [path]
        for name, value in params.items():
            assert result.params(name) == [value]

    def test_a_single_page_list_sends_no_cursor_or_limit(self) -> None:
        result = _driver().run("senders", [ScriptedResponse(json={"data": [{"id": "s1"}]})])

        assert result.raised is None
        assert result.params("limit") == [None]
        assert result.rows == [{"id": "s1"}]

    def test_a_body_without_data_fails_instead_of_syncing_nothing(self) -> None:
        result = _driver().run("tags", [ScriptedResponse(json={"error": {"code": "UNEXPECTED"}})])

        assert result.raised is not None
        assert result.rows == []

    @pytest.mark.parametrize("status,reason", [(401, "Unauthorized"), (403, "Forbidden")])
    def test_auth_errors_fail_with_the_text_the_non_retryable_map_matches(self, status: int, reason: str) -> None:
        result = _driver().run(
            "lists",
            always(ScriptedResponse(status=status, json={"error": {"code": "SCOPE_MISSING", "message": "no"}})),
        )

        assert result.raised is not None
        assert f"{status} Client Error: {reason} for url: https://api.kirora.io" in str(result.raised)


class TestKiroraIncremental:
    @pytest.mark.parametrize(
        "endpoint,incremental_field,start_param,last_value,expected",
        [
            ("events", "occurredAt", "occurredAfter", "2026-11-30T10:15:00Z", "2026-11-30T10:15:00.000Z"),
            (
                "messages",
                "createdAt",
                "createdAfter",
                datetime(2026, 11, 30, 10, 15, 0, 123456, tzinfo=UTC),
                "2026-11-30T10:15:00.123Z",
            ),
            ("email_suppressions", "createdAt", "createdAfter", "2026-11-30T10:15:00Z", "2026-11-30T10:15:00.000Z"),
            # No watermark yet: the first incremental run reads everything.
            ("events", "occurredAt", "occurredAfter", None, None),
        ],
    )
    def test_incremental_run_sends_the_watermark_as_the_lower_bound(
        self, endpoint: str, incremental_field: str, start_param: str, last_value: Any, expected: str | None
    ) -> None:
        result = _driver().run(
            endpoint,
            [_page("a")],
            incremental_field=incremental_field,
            db_incremental_field_last_value=last_value,
        )

        assert result.raised is None
        assert result.params(start_param) == [expected]

    def test_full_refresh_sends_no_lower_bound(self) -> None:
        result = _driver().run(
            "messages",
            [_page("a")],
            incremental_field="createdAt",
            should_use_incremental_field=False,
            db_incremental_field_last_value="2026-11-30T10:15:00Z",
        )

        assert result.raised is None
        assert result.params("createdAfter") == [None]


class TestKiroraFormSubmissions:
    @pytest.mark.parametrize(
        "should_use_incremental_field,expected_created_after",
        [(True, "2026-11-30T00:00:00.000Z"), (False, None)],
    )
    def test_reads_each_forms_submissions_through_every_page(
        self, should_use_incremental_field: bool, expected_created_after: str | None
    ) -> None:
        result = _driver().run(
            "form_submissions",
            route(
                {
                    "/v1/forms": [_page("f1", next_cursor="fc2"), _page("f2")],
                    "/v1/forms/f1/submissions": [
                        _page("s1", next_cursor="sc2", formId="f1"),
                        _page("s2", formId="f1"),
                    ],
                    "/v1/forms/f2/submissions": [_page("s1", formId="f2")],
                }
            ),
            incremental_field="createdAt",
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value="2026-11-30T00:00:00Z",
        )

        assert result.raised is None
        assert sorted((row["formId"], row["id"]) for row in result.rows) == [("f1", "s1"), ("f1", "s2"), ("f2", "s1")]

        forms = [r for r in result.requests if r.path == "/v1/forms"]
        submissions = [r for r in result.requests if r.path.endswith("/submissions")]
        assert [r.param("cursor") for r in forms] == [None, "fc2"]
        assert all("createdAfter" not in r.query for r in forms)
        assert [(r.path, r.param("cursor")) for r in submissions] == [
            ("/v1/forms/f1/submissions", None),
            ("/v1/forms/f1/submissions", "sc2"),
            ("/v1/forms/f2/submissions", None),
        ]
        assert {r.param("createdAfter") for r in submissions} == {expected_created_after}
        assert {r.param("limit") for r in submissions} == {"100"}


class TestKiroraValidateCredentials:
    @pytest.mark.parametrize(
        "status,expected",
        [
            (200, (True, None)),
            (
                401,
                (
                    False,
                    "Kirora didn't accept this API key. It may be revoked or expired. Create a new key in Kirora.",
                ),
            ),
            (403, (False, "The Kirora API returned an unexpected status code (403). Try again in a few minutes.")),
            (503, (False, "The Kirora API returned an unexpected status code (503). Try again in a few minutes.")),
        ],
    )
    def test_maps_the_me_response_to_a_message(self, status: int, expected: tuple[bool, str | None]) -> None:
        answer = ScriptedResponse(status=status, json={"data": {"workspace": {}}} if status == 200 else {"error": {}})
        # The tracked session retries a 5xx, so a server error answers every attempt.
        with scripted_network(always(answer) if status >= 500 else [answer]) as network:
            assert validate_credentials("kirora_test") == expected

        request = network.requests_log[0]
        assert request.url == "https://api.kirora.io/v1/me"
        assert request.headers["authorization"] == "Bearer kirora_test"


class TestKiroraEndpointPermissions:
    def test_reports_only_tables_whose_scope_probe_is_forbidden(self) -> None:
        def answer(request: RecordedRequest) -> ScriptedResponse:
            if request.path == "/v1/contacts":
                return ScriptedResponse(status=403, json={"error": {"code": "SCOPE_MISSING"}})
            if request.path == "/v1/events":
                # A throttle is not a missing scope.
                return ScriptedResponse(status=429, headers={"Retry-After": "0"}, json={"error": {}})
            return _page()

        with scripted_network(answer) as network:
            permissions = endpoint_permissions("kirora_test", ["contacts", "form_submissions", "forms", "events"])

        assert permissions == {
            "contacts": "Your API key needs the `contacts:read` scope.",
            "form_submissions": "Your API key needs the `contacts:read` scope.",
            "forms": None,
            "events": None,
        }
        assert {request.path for request in network.requests_log} == {"/v1/contacts", "/v1/forms", "/v1/events"}
        assert {request.param("limit") for request in network.requests_log} == {"1"}

    def test_lists_every_missing_scope_of_a_table(self) -> None:
        with scripted_network(always(ScriptedResponse(status=403, json={"error": {}}))):
            permissions = endpoint_permissions("kirora_test", ["form_submissions"])

        assert permissions == {
            "form_submissions": "Your API key needs the `forms:read` and `contacts:read` scopes.",
        }
