from datetime import UTC, datetime
from typing import Any

import pytest

from products.warehouse_sources.sources.pleo._config import PleoSourceConfig
from products.warehouse_sources.sources.pleo.pleo import PleoResumeConfig, next_cursor
from products.warehouse_sources.sources.pleo.source import PleoSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, scripted_network

API_KEY = "pleo-test-key"
COMPANY_A = "00000000-0000-0000-0000-00000000000a"
COMPANY_B = "00000000-0000-0000-0000-00000000000b"


def _driver() -> SourceDriver:
    return SourceDriver(PleoSource(), PleoSourceConfig(api_key=API_KEY))


def _page(rows: list[dict[str, Any]], end_cursor: str | None = None) -> ScriptedResponse:
    return ScriptedResponse(
        json={"data": rows, "pagination": {"hasNextPage": end_cursor is not None, "endCursor": end_cursor or "LAST"}}
    )


def _companies(*ids: str) -> ScriptedResponse:
    return _page([{"id": company_id, "name": company_id} for company_id in ids])


def _entries(*ids: str) -> list[dict[str, Any]]:
    return [{"id": entry_id, "performedAt": "2026-03-01T10:00:00Z"} for entry_id in ids]


class TestAccountingEntries:
    def test_walks_every_page_of_every_company(self) -> None:
        result = _driver().run(
            "accounting_entries",
            [
                _companies(COMPANY_B, COMPANY_A),
                _page(_entries("a1", "a2"), end_cursor="CURSORA"),
                _page(_entries("a3")),
                _page(_entries("b1")),
            ],
            should_use_incremental_field=False,
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["a1", "a2", "a3", "b1"]
        assert [row["companyId"] for row in result.rows] == [COMPANY_A] * 3 + [COMPANY_B]
        assert result.paths == ["/v1/companies"] + ["/v1/accounting-entries:search"] * 3
        assert result.params("company_id") == [None, COMPANY_A, COMPANY_A, COMPANY_B]
        assert result.params("after") == [None, None, "CURSORA", None]
        assert result.params("sorting_keys")[1:] == ["performedAt"] * 3
        assert [request.json() for request in result.requests[1:]] == [{"includeDeleted": True}] * 3
        assert {request.headers["authorization"] for request in result.requests} == {"Basic cGxlby10ZXN0LWtleTo="}
        assert result.completed_state is None

    def test_incremental_sync_filters_on_performed_at(self) -> None:
        result = _driver().run(
            "accounting_entries",
            [_companies(COMPANY_A), _page(_entries("a1"))],
            should_use_incremental_field=True,
            db_incremental_field_last_value=datetime(2026, 2, 1, 12, 30, tzinfo=UTC),
        )

        assert result.raised is None
        assert result.requests[1].json() == {"includeDeleted": True, "performedAtStart": "2026-02-01T12:30:00Z"}

    def test_resumes_inside_the_saved_company_with_the_saved_window(self) -> None:
        result = _driver().run(
            "accounting_entries",
            [_companies(COMPANY_A, COMPANY_B), _page(_entries("b2"))],
            resume_state=PleoResumeConfig(
                company_id=COMPANY_B, after="CURSORB", performed_at_start="2026-01-01T00:00:00Z"
            ),
            should_use_incremental_field=True,
            db_incremental_field_last_value=datetime(2026, 2, 1, tzinfo=UTC),
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["b2"]
        assert result.params("company_id") == [None, COMPANY_B]
        assert result.params("after") == [None, "CURSORB"]
        assert result.requests[1].json()["performedAtStart"] == "2026-01-01T00:00:00Z"

    def test_a_finished_company_is_skipped_on_resume(self) -> None:
        first = _driver().run(
            "accounting_entries",
            [_companies(COMPANY_A, COMPANY_B), _page(_entries("a1")), RuntimeError("worker stopped")],
            should_use_incremental_field=False,
        )
        assert isinstance(first.raised, RuntimeError)

        second = _driver().run(
            "accounting_entries",
            [_companies(COMPANY_A, COMPANY_B), _page(_entries("b1"))],
            resume_state=first.final_state,
            should_use_incremental_field=False,
        )
        assert [row["id"] for row in second.rows] == ["b1"]
        assert second.params("company_id") == [None, COMPANY_B]

    def test_unauthorized_key_fails_with_the_non_retryable_message(self) -> None:
        result = _driver().run(
            "accounting_entries", [ScriptedResponse(status=401, json={})], should_use_incremental_field=False
        )

        assert result.raised is not None
        assert "401 Client Error: Unauthorized for url: https://external.pleo.io" in str(result.raised)


class TestRequestShaping:
    @pytest.mark.parametrize(
        ("schema", "method", "path", "company_param", "body"),
        [
            ("employees", "GET", "/v2/employees", "companyId", None),
            ("teams", "GET", "/v1/teams", "companyId", None),
            ("tags", "POST", "/v0/tags:search", "company_id", {"includeArchived": True}),
            ("vendors", "POST", "/v1/vendors:search", "company_id", {}),
            ("tax_codes", "POST", "/v0/tax-codes:search", "company_id", {}),
            (
                "accounts",
                "POST",
                "/v1/chart-of-accounts:search",
                None,
                {
                    "companyId": COMPANY_A,
                    "excludeIfAssignedToCategory": False,
                    "excludeIfAssignedToContraAccount": False,
                },
            ),
        ],
    )
    def test_company_tables_send_the_company_where_the_endpoint_reads_it(
        self, schema: str, method: str, path: str, company_param: str | None, body: dict[str, Any] | None
    ) -> None:
        result = _driver().run(
            schema, [_companies(COMPANY_A), _page([{"id": "x1"}])], should_use_incremental_field=False
        )

        assert result.raised is None
        assert result.rows == [{"companyId": COMPANY_A, "id": "x1"}]
        request = result.requests[1]
        assert (request.method, request.path) == (method, path)
        assert request.param("limit") == "100"
        if company_param is not None:
            assert request.param(company_param) == COMPANY_A
        if body is not None:
            assert request.json() == body

    def test_tag_groups_is_read_in_one_request_per_company(self) -> None:
        result = _driver().run(
            "tag_groups",
            [_companies(COMPANY_A, COMPANY_B), _page([{"id": "g1"}], end_cursor="IGNORED"), _page([{"id": "g2"}])],
            should_use_incremental_field=False,
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["g1", "g2"]
        assert result.params("limit") == ["100", None, None]
        assert result.params("include_archived")[1:] == ["true", "true"]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"pagination": {"hasNextPage": True, "endCursor": "NEXT"}}, "NEXT"),
        ({"pagination": {"pageInfo": {"hasNextPage": True, "endCursor": "NEXT"}}}, "NEXT"),
        ({"pagination": {"hasNextPage": False, "endCursor": "NEXT"}}, None),
        ({"pagination": {"hasNextPage": True, "endCursor": ""}}, None),
        ({}, None),
    ],
)
def test_next_cursor(payload: dict[str, Any], expected: str | None) -> None:
    assert next_cursor(payload) == expected


@pytest.mark.parametrize(
    ("status", "valid", "message_part"),
    [
        (200, True, None),
        (401, False, "rejected the API key"),
        (403, False, "companies:read"),
        (400, False, "HTTP 400"),
    ],
)
def test_validate_credentials(status: int, valid: bool, message_part: str | None) -> None:
    with scripted_network([ScriptedResponse(status=status, json={"data": []})]) as network:
        ok, message = PleoSource().validate_credentials(PleoSourceConfig(api_key=API_KEY), team_id=1)

    assert ok is valid
    assert message_part is None or (message is not None and message_part in message)
    assert network.requests_log[0].path == "/v1/companies"
