from datetime import UTC, date, datetime
from typing import Any

import pytest

from parameterized import parameterized
from requests.exceptions import ConnectionError

from products.warehouse_sources.sources.invoiced._config import InvoicedSourceConfig
from products.warehouse_sources.sources.invoiced.invoiced import (
    INVOICED_BASE_URL,
    PAGE_SIZE,
    InvoicedResumeConfig,
    InvoicedUntrustedURLError,
    _to_unix_timestamp,
    _validate_pagination_url,
    validate_credentials,
)
from products.warehouse_sources.sources.invoiced.source import InvoicedSource
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    scripted_network,
)


class TestToUnixTimestamp:
    @parameterized.expand(
        [
            ("aware_datetime", datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC), 1704164645),
            ("naive_datetime_assumed_utc", datetime(2024, 1, 2, 3, 4, 5), 1704164645),
            ("date", date(2024, 1, 2), 1704153600),
            ("int", 1700000000, 1700000000),
            ("numeric_string", "1700000000", 1700000000),
        ]
    )
    def test_converts_to_epoch_seconds(self, _name: str, value: Any, expected: int) -> None:
        assert _to_unix_timestamp(value) == expected


class TestSourcePagination:
    @staticmethod
    def _driver() -> SourceDriver:
        return SourceDriver(InvoicedSource(), InvoicedSourceConfig(api_key="api-key"))

    def test_incremental_request_includes_updated_after_and_sort(self) -> None:
        result = self._driver().run(
            "invoices",
            [ScriptedResponse(json=[])],
            should_use_incremental_field=True,
            db_incremental_field_last_value=1700000000,
        )

        assert result.raised is None
        assert result.requests[0].param("updated_after") == "1700000000"
        assert result.requests[0].param("sort") == "updated_at asc"
        assert result.requests[0].param("per_page") == str(PAGE_SIZE)

    @parameterized.expand(
        [
            ("tasks", "updated_at asc"),
            ("notes", "updated_at asc"),
            ("credit_balance_adjustments", None),
            ("events", None),
        ]
    )
    def test_endpoint_without_updated_after_ignores_cursor(self, endpoint: str, expected_sort: str | None) -> None:
        # These endpoints document no `updated_after` filter (and only some document `sort`), so a
        # stale cursor must not leak an undocumented param into the request.
        result = self._driver().run(
            endpoint,
            [ScriptedResponse(json=[])],
            should_use_incremental_field=True,
            db_incremental_field_last_value=1700000000,
        )

        assert result.raised is None
        assert result.requests[0].param("updated_after") is None
        assert result.requests[0].param("sort") == expected_sort
        assert result.requests[0].param("per_page") == str(PAGE_SIZE)

    def test_non_list_body_fails_loud(self) -> None:
        result = self._driver().run("customers", [ScriptedResponse(json={"error": "boom"})])

        # List endpoints return a top-level array; a non-list body means the shape changed.
        assert isinstance(result.raised, ValueError)
        assert "list response body" in str(result.raised)

    def test_hostile_upstream_next_url_is_rejected(self) -> None:
        # An upstream Link header pointing at another host must abort before the API key is sent
        # there, and the poisoned URL must not be persisted as resume state.
        result = self._driver().run(
            "customers",
            [
                ScriptedResponse(
                    json=[{"id": 1}],
                    headers={"Link": '<https://evil.example.com/customers>; rel="next"'},
                )
            ],
        )

        assert isinstance(result.raised, InvoicedUntrustedURLError)
        assert result.paths == ["/customers"]
        assert result.saved_states == []

    def test_hostile_resumed_next_url_is_rejected(self) -> None:
        # A poisoned resume state from Redis must never be requested with the API key.
        result = self._driver().run(
            "customers",
            [],
            resume_state=InvoicedResumeConfig(next_url="https://evil.example.com/customers"),
        )

        assert isinstance(result.raised, InvoicedUntrustedURLError)
        assert result.requests == []


def _driver() -> SourceDriver:
    return SourceDriver(InvoicedSource(), InvoicedSourceConfig(api_key="api-key"))


def _link(url: str) -> dict[str, str]:
    return {"Link": f'<{url}>; rel="next"'}


def _customer_fanout_script(child_suffix: str, *, missing_parent: int | None = None):
    customers_page2 = f"{INVOICED_BASE_URL}/customers?per_page=100&page=2"
    child_page2 = f"{INVOICED_BASE_URL}/customers/1/{child_suffix}?per_page=100&page=2"

    def respond(request: RecordedRequest) -> ScriptedResponse:
        page = request.param("page")
        if request.path == "/customers":
            if page == "2":
                return ScriptedResponse(json=[{"id": 2}])
            return ScriptedResponse(json=[{"id": 1}], headers=_link(customers_page2))
        for customer_id in (1, 2):
            if request.path == f"/customers/{customer_id}/{child_suffix}":
                if customer_id == missing_parent:
                    return ScriptedResponse(status=404, json={"type": "invalid_request", "message": "not found"})
                if customer_id == 1 and page != "2":
                    return ScriptedResponse(json=[{"id": 10}], headers=_link(child_page2))
                return ScriptedResponse(json=[{"id": 10 + customer_id}])
        raise AssertionError(f"unexpected request {request.url}")

    return respond


_CUSTOMER_FANOUT_CASES = [
    ("contacts", "contacts"),
    ("pending_line_items", "line_items"),
]


class TestCustomerFanout:
    @parameterized.expand(_CUSTOMER_FANOUT_CASES)
    def test_walks_every_customer_and_child_page(self, endpoint: str, child_suffix: str) -> None:
        result = _driver().run(endpoint, _customer_fanout_script(child_suffix))

        assert result.raised is None
        assert sorted((row["customer_id"], row["id"]) for row in result.rows) == [(1, 10), (1, 11), (2, 12)]

    @parameterized.expand(_CUSTOMER_FANOUT_CASES)
    def test_customer_deleted_mid_sync_is_skipped(self, endpoint: str, child_suffix: str) -> None:
        result = _driver().run(endpoint, _customer_fanout_script(child_suffix, missing_parent=2))

        assert result.raised is None
        assert sorted((row["customer_id"], row["id"]) for row in result.rows) == [(1, 10), (1, 11)]

    @parameterized.expand(
        [
            ("completed_customer", {"completed": ["/customers/1/contacts"], "current": None, "child_state": None}),
            (
                "saved_customer_page",
                {
                    "completed": [],
                    "current": None,
                    "child_state": None,
                    "parent": {"next_url": f"{INVOICED_BASE_URL}/customers?per_page=100&page=2"},
                },
            ),
        ]
    )
    def test_resume_skips_finished_work(self, _name: str, fanout_state: dict[str, Any]) -> None:
        result = _driver().run(
            "contacts",
            _customer_fanout_script("contacts"),
            resume_state=InvoicedResumeConfig(fanout_state=fanout_state),
        )

        assert result.raised is None
        assert [(row["customer_id"], row["id"]) for row in result.rows] == [(2, 12)]
        assert "/customers/1/contacts" not in result.paths

    @parameterized.expand(
        [
            ("foreign_host", "https://evil.example.com/customers/1/contacts?page=2"),
            ("http_downgrade", "http://api.invoiced.com/customers/1/contacts?page=2"),
        ]
    )
    def test_untrusted_child_next_url_is_rejected(self, _name: str, next_url: str) -> None:
        def respond(request: RecordedRequest) -> ScriptedResponse:
            if request.path == "/customers":
                return ScriptedResponse(json=[{"id": 1}])
            return ScriptedResponse(json=[{"id": 10}], headers=_link(next_url))

        result = _driver().run("contacts", respond)

        assert isinstance(result.raised, InvoicedUntrustedURLError)
        assert all(request.origin == INVOICED_BASE_URL for request in result.requests)

    def test_untrusted_resumed_child_url_is_rejected(self) -> None:
        resume = InvoicedResumeConfig(
            fanout_state={
                "completed": [],
                "current": "/customers/1/contacts",
                "child_state": {"next_url": "https://evil.example.com/customers/1/contacts?page=2"},
            }
        )

        result = _driver().run("contacts", _customer_fanout_script("contacts"), resume_state=resume)

        assert isinstance(result.raised, InvoicedUntrustedURLError)
        assert all(request.origin == INVOICED_BASE_URL for request in result.requests)


class TestPaymentPlans:
    def test_requests_plans_only_for_invoices_that_have_one(self) -> None:
        def respond(request: RecordedRequest) -> ScriptedResponse:
            if request.path == "/invoices":
                return ScriptedResponse(
                    json=[
                        {"id": 101, "payment_plan": 7},
                        {"id": 102, "payment_plan": None},
                        {"id": 103},
                        {"id": 104, "payment_plan": 8},
                    ]
                )
            if request.path == "/invoices/101/payment_plan":
                return ScriptedResponse(json={"id": 7, "object": "payment_plan", "status": "active"})
            if request.path == "/invoices/104/payment_plan":
                # The invoice listing still showed a plan that was cancelled before this request.
                return ScriptedResponse(status=404, json={"type": "invalid_request", "message": "not found"})
            raise AssertionError(f"unexpected request {request.url}")

        result = _driver().run("payment_plans", respond)

        assert result.raised is None
        assert [(row["invoice_id"], row["id"], row["status"]) for row in result.rows] == [(101, 7, "active")]
        assert result.paths == ["/invoices", "/invoices/101/payment_plan", "/invoices/104/payment_plan"]


class TestValidatePaginationUrl:
    @parameterized.expand(
        [
            ("first_page", f"{INVOICED_BASE_URL}/customers?per_page=100"),
            ("next_page", f"{INVOICED_BASE_URL}/customers?per_page=100&page=2"),
            ("other_endpoint", f"{INVOICED_BASE_URL}/invoices?page=3"),
        ]
    )
    def test_trusted_urls_pass_through(self, _name: str, url: str) -> None:
        assert _validate_pagination_url(url) == url

    @parameterized.expand(
        [
            ("foreign_host", "https://evil.example.com/customers"),
            ("subdomain_lookalike", "https://api.invoiced.com.evil.example.com/customers"),
            ("http_scheme", "http://api.invoiced.com/customers"),
            ("metadata_endpoint", "http://169.254.169.254/latest/meta-data/"),
        ]
    )
    def test_untrusted_urls_raise(self, _name: str, url: str) -> None:
        with pytest.raises(InvoicedUntrustedURLError):
            _validate_pagination_url(url)


class TestValidateCredentials:
    @parameterized.expand([("unauthorized", 401)])
    def test_auth_failure_maps_to_invalid_key(self, _name: str, status_code: int) -> None:
        with scripted_network([ScriptedResponse(status=status_code)]) as network:
            assert validate_credentials("bad-key") == (False, "Invalid Invoiced API key")

        assert network.requests_log[0].path == "/customers"

    def test_unexpected_status_returns_message(self) -> None:
        with scripted_network(always(ScriptedResponse(status=500))) as network:
            ok, message = validate_credentials("key")

        assert ok is False
        assert message == "Invoiced returned HTTP 500"
        assert {request.path for request in network.requests_log} == {"/customers"}

    def test_connection_error_returns_message(self) -> None:
        with scripted_network(always(ConnectionError("boom"))) as network:
            ok, message = validate_credentials("key")

        assert ok is False
        assert message is not None and "Could not connect to Invoiced" in message
        assert {request.path for request in network.requests_log} == {"/customers"}

    def test_probe_disables_redirects_to_protect_api_key(self) -> None:
        # The Basic-auth API key rides on the probe; the session must be built with redirects pinned
        # off so a redirect can't replay it to the redirect target during validation.
        with scripted_network([ScriptedResponse(json=[])]) as network:
            assert validate_credentials("good-key") == (True, None)

        assert network.session_options[0]["allow_redirects"] is False
