from datetime import UTC, date, datetime
from typing import Any

import pytest
import time_machine

from parameterized import parameterized
from requests import HTTPError

from products.warehouse_sources.sources.easybill._config import EasybillSourceConfig
from products.warehouse_sources.sources.easybill.easybill import (
    EasybillResumeConfig,
    date_range_since,
    validate_credentials,
)
from products.warehouse_sources.sources.easybill.settings import EASYBILL_ENDPOINTS
from products.warehouse_sources.sources.easybill.source import EasybillSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, route, scripted_network


def _driver() -> SourceDriver:
    return SourceDriver(EasybillSource(), EasybillSourceConfig(api_key="key"))


def _response(
    items: list[dict[str, Any]] | None,
    *,
    page: int = 1,
    pages: int = 1,
    status: int = 200,
    body_override: dict[str, Any] | None = None,
) -> ScriptedResponse:
    body: dict[str, Any] = (
        body_override
        if body_override is not None
        else {
            "page": page,
            "pages": pages,
            "limit": 1000,
            "total": len(items or []),
            "items": items or [],
        }
    )
    return ScriptedResponse(status=status, json=body)


class TestDateRangeSince:
    @parameterized.expand(
        [
            ("datetime", datetime(2024, 3, 10, 12, 0, tzinfo=UTC), "2024-03-09,2024-03-15"),
            ("date", date(2024, 3, 10), "2024-03-09,2024-03-15"),
            ("iso_string", "2024-03-10T00:00:00+00:00", "2024-03-09,2024-03-15"),
            ("iso_string_z", "2024-03-10T00:00:00Z", "2024-03-09,2024-03-15"),
            ("plain_date_string", "2024-03-10", "2024-03-09,2024-03-15"),
            ("none", None, None),
            ("garbage_string", "not-a-date", None),
        ]
    )
    @time_machine.travel(datetime(2024, 3, 15, 12, tzinfo=UTC), tick=False)
    def test_date_range_since(self, _name: str, value: Any, expected: str | None) -> None:
        assert date_range_since(value) == expected


class TestIncrementalParams:
    @time_machine.travel(datetime(2024, 3, 15, 12, tzinfo=UTC), tick=False)
    def test_documents_incremental_adds_edited_at_range(self) -> None:
        result = _driver().run(
            "Documents",
            [_response([{"id": 1}])],
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2024, 3, 10),
        )

        assert result.raised is None
        assert result.requests[0].param("edited_at") == "2024-03-09,2024-03-15"
        assert result.requests[0].param("limit") == "1000"
        assert result.requests[0].param("page") == "1"

    def test_documents_first_sync_omits_filter(self) -> None:
        result = _driver().run(
            "Documents",
            [_response([{"id": 1}])],
            should_use_incremental_field=True,
            db_incremental_field_last_value=None,
        )

        assert result.raised is None
        assert result.requests[0].param("edited_at") is None

    @parameterized.expand(
        [
            "DocumentPayments",
            "IncomingDocuments",
            "Customers",
            "Positions",
            "Projects",
            "CustomerGroups",
            "TimeTrackings",
            "Tasks",
            "SepaPayments",
        ]
    )
    def test_non_incremental_endpoints_never_filter(self, endpoint: str) -> None:
        result = _driver().run(
            endpoint,
            [_response([{"id": 1}])],
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2024, 3, 10),
        )

        assert result.raised is None
        assert result.requests[0].param("edited_at") is None
        assert result.requests[0].param("date_from_at") is None
        assert result.requests[0].param("created_at") is None


CUSTOMERS_PATH = "/rest/v1/customers"


def _contacts_path(customer_id: int) -> str:
    return f"{CUSTOMERS_PATH}/{customer_id}/contacts"


class TestCustomerContacts:
    def test_reads_contacts_per_customer_and_skips_deleted_customers(self) -> None:
        result = _driver().run(
            "CustomerContacts",
            route(
                {
                    CUSTOMERS_PATH: [
                        _response([{"id": 1}, {"id": 2}], page=1, pages=2),
                        _response([{"id": 3}], page=2, pages=2),
                    ],
                    _contacts_path(1): [
                        _response([{"id": 10}], page=1, pages=2),
                        _response([{"id": 11}], page=2, pages=2),
                    ],
                    _contacts_path(2): [_response(None, status=404, body_override={"message": "not found"})],
                    _contacts_path(3): [_response([{"id": 10}])],
                }
            ),
        )

        assert result.raised is None
        assert [(row["customer_id"], row["id"]) for row in result.rows] == [(1, 10), (1, 11), (3, 10)]
        assert all("_Customers_id" not in row for row in result.rows)
        assert result.response is not None
        assert result.response.primary_keys == ["customer_id", "id"]
        assert [r.param("page") for r in result.requests if r.path == CUSTOMERS_PATH] == ["1", "2"]
        assert [r.param("page") for r in result.requests if r.path == _contacts_path(1)] == ["1", "2"]
        assert {r.param("limit") for r in result.requests} == {"1000"}

    def test_resume_skips_customers_already_read(self) -> None:
        customer_pages = [
            _response([{"id": 1}], page=1, pages=3),
            _response([{"id": 2}], page=2, pages=3),
            _response([{"id": 3}, {"id": 4}], page=3, pages=3),
        ]
        contacts = {_contacts_path(n): [_response([{"id": n * 10}])] for n in range(1, 5)}
        first = _driver().run("CustomerContacts", route({CUSTOMERS_PATH: customer_pages, **contacts}))
        after_customer_3 = next(
            state
            for state in first.saved_states
            if state.fanout_state and _contacts_path(3).removeprefix("/rest/v1") in state.fanout_state["completed"]
        )

        result = _driver().run(
            "CustomerContacts",
            route({CUSTOMERS_PATH: customer_pages[1:], _contacts_path(4): [_response([{"id": 40}])]}),
            resume_state=after_customer_3,
        )

        assert result.raised is None
        assert [r.param("page") for r in result.requests if r.path == CUSTOMERS_PATH] == ["2", "3"]
        assert [row["id"] for row in result.rows] == [40]


class TestPagination:
    def test_paginates_until_last_page(self) -> None:
        result = _driver().run(
            "Customers",
            [
                _response([{"id": 1}], page=1, pages=2),
                _response([{"id": 2}], page=2, pages=2),
            ],
        )

        assert result.raised is None
        assert [r["id"] for r in result.rows] == [1, 2]
        assert result.params("page") == ["1", "2"]
        assert len(result.requests) == 2
        assert result.saved_states == [EasybillResumeConfig(page=2)]

    def test_single_page_makes_one_request(self) -> None:
        result = _driver().run("Customers", [_response([{"id": 1}])])

        assert result.raised is None
        assert [r["id"] for r in result.rows] == [1]
        assert len(result.requests) == 1
        assert result.saved_states == []

    def test_empty_first_page_stops(self) -> None:
        result = _driver().run("Customers", [_response([])])

        assert result.raised is None
        assert result.rows == []
        assert len(result.requests) == 1

    def test_resumes_from_saved_page(self) -> None:
        result = _driver().run(
            "Customers",
            [_response([{"id": 2}], page=2, pages=2)],
            resume_state=EasybillResumeConfig(page=2),
        )

        assert result.raised is None
        assert [r["id"] for r in result.rows] == [2]
        assert result.params("page") == ["2"]
        assert len(result.requests) == 1


class TestSourceResponseShape:
    @parameterized.expand(
        [
            ("Documents", "documents", "created_at"),
            ("IncomingDocuments", "incoming_documents", "created_at"),
            ("Customers", "customers", "created_at"),
            ("TimeTrackings", "time_trackings", "created_at"),
            ("Tasks", "tasks", "created_at"),
            ("SepaPayments", "sepa_payments", "created_at"),
            ("Positions", "positions", None),
            ("Projects", "projects", None),
            ("CustomerGroups", "customer_groups", None),
            ("DocumentPayments", "document_payments", None),
        ]
    )
    def test_response_shape(self, endpoint: str, table_name: str, partition_key: str | None) -> None:
        result = _driver().run(endpoint, [_response([])])
        response = result.response

        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == ["id"]
        assert response.sort_mode == "asc"
        assert EASYBILL_ENDPOINTS[endpoint].table_name == table_name
        if partition_key is None:
            assert response.partition_mode is None
            assert response.partition_keys is None
        else:
            assert response.partition_mode == "datetime"
            assert response.partition_format == "week"
            assert response.partition_keys == [partition_key]


class TestValidateCredentials:
    @parameterized.expand(
        [
            ("ok", 200, True),
        ]
    )
    def test_status_mapping(self, _name: str, status_code: int, expected: bool) -> None:
        with scripted_network([ScriptedResponse(status=status_code)]) as network:
            assert validate_credentials("key") is expected

        assert network.requests_log[0].path == "/rest/v1/customers"
        assert network.requests_log[0].param("limit") == "1"
        assert network.requests_log[0].headers["authorization"] == "Bearer key"


class TestRetryAndErrors:
    @parameterized.expand([("rate_limited", 429), ("server_error", 503)])
    def test_retryable_status_is_retried_then_succeeds(self, _name: str, status_code: int) -> None:
        # easybill enforces a strict per-minute rate limit (10/min on PLUS, 60/min on BUSINESS)
        # returned as 429; the shared client retries on status so one throttle doesn't fail the sync.
        result = _driver().run(
            "Customers",
            [
                _response(None, status=status_code, body_override={"error": "transient"}),
                _response([{"id": 1}]),
            ],
        )

        assert result.raised is None
        assert [r["id"] for r in result.rows] == [1]
        assert len(result.requests) == 2

    def test_client_error_fails_loud(self) -> None:
        result = _driver().run(
            "Customers",
            [_response(None, status=401, body_override={"error": "unauthorized"})],
        )

        assert isinstance(result.raised, HTTPError)


if __name__ == "__main__":
    pytest.main([__file__])
