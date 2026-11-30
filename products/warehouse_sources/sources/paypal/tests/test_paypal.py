from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from products.warehouse_sources.sources.paypal._config import PayPalSourceConfig
from products.warehouse_sources.sources.paypal.paypal import (
    PayPalResumeConfig,
    check_endpoint_permissions,
    validate_credentials,
)
from products.warehouse_sources.sources.paypal.source import PayPalSource
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    route,
    scripted_network,
)

TOKEN = ScriptedResponse(
    json={
        "scope": "https://uri.paypal.com/services/reporting/search/read",
        "access_token": "A21AAFake",
        "token_type": "Bearer",
        "expires_in": 32400,
    }
)


_TOO_LARGE = {
    "name": "RESULTSET_TOO_LARGE",
    "message": "Result set size is greater than the maximum limit. Change the filter criteria and try again.",
    "debug_id": "fake0debug0id",
}


_INVALID_REQUEST = {
    "name": "INVALID_REQUEST",
    "message": "Request is not well-formed, syntactically incorrect, or violates schema.",
    "debug_id": "fake0debug0id",
}


def _driver() -> SourceDriver:
    return SourceDriver(PayPalSource(), PayPalSourceConfig(client_id="client", client_secret="secret"))


def _paypal_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S-0000")


def _transaction(transaction_id: str) -> dict[str, Any]:
    return {
        "transaction_info": {
            "transaction_id": transaction_id,
            "transaction_event_code": "T0006",
            "transaction_initiation_date": "2024-06-01T10:00:00+0000",
            "transaction_amount": {"currency_code": "USD", "value": "10.00"},
            "fee_amount": {"currency_code": "USD", "value": "-0.59"},
            "transaction_status": "S",
        },
        "payer_info": {"email_address": "buyer@example.com"},
    }


def test_transactions_walk_windows_and_pages_and_stage_the_next_position_before_each_yield() -> None:
    # The second window fails, so the next window's cursor persists only when it was staged before
    # the last page was yielded.
    watermark = datetime.now(UTC) - timedelta(days=10)
    first_window_start: list[str] = []

    def script(request: RecordedRequest) -> ScriptedResponse:
        if request.path.endswith("/v1/oauth2/token"):
            return TOKEN
        start = request.param("start_date")
        assert start is not None
        if not first_window_start:
            first_window_start.append(start)
        if start != first_window_start[0]:
            return ScriptedResponse(status=400, json=_INVALID_REQUEST)
        if request.param("page") == "1":
            return ScriptedResponse(json={"transaction_details": [_transaction("A")], "total_pages": 2, "page": 1})
        return ScriptedResponse(json={"transaction_details": [_transaction("B")], "total_pages": 2, "page": 2})

    result = _driver().run(
        "transactions",
        script,
        incremental_field="transaction_initiation_date",
        db_incremental_field_last_value=watermark,
    )

    assert "(PayPal error: INVALID_REQUEST)" in str(result.raised)
    data_requests = [r for r in result.requests if r.path == "/v1/reporting/transactions"]
    assert [r.param("page") for r in data_requests] == ["1", "2", "1"]
    assert data_requests[0].param("start_date") == watermark.strftime("%Y-%m-%dT%H:%M:%S-0000")
    assert {r.headers["authorization"] for r in data_requests} == {"Bearer A21AAFake"}
    assert {r.param("balance_affecting_records_only") for r in data_requests} == {"N"}
    assert [row["transaction_id"] for row in result.rows] == ["A", "B"]
    assert result.rows[0]["fee_amount"] == {"currency_code": "USD", "value": "-0.59"}
    assert "transaction_info" not in result.rows[0]
    second_window = (watermark + timedelta(days=7)).isoformat()
    assert result.saved_states == [
        PayPalResumeConfig(window_start=watermark.isoformat(), page=2, window_end=second_window),
        PayPalResumeConfig(window_start=second_window, page=1),
    ]
    assert result.committed_states == result.saved_states


def test_transactions_split_a_window_that_matches_too_many_rows() -> None:
    watermark = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0)

    def script(request: RecordedRequest) -> ScriptedResponse:
        if request.path.endswith("/v1/oauth2/token"):
            return TOKEN
        start, end = (
            datetime.strptime(request.param(name) or "", "%Y-%m-%dT%H:%M:%S-0000")
            for name in ("start_date", "end_date")
        )
        if end - start > timedelta(days=1, hours=12):
            return ScriptedResponse(status=400, json=_TOO_LARGE)
        return ScriptedResponse(json={"transaction_details": [_transaction(str(start))], "total_pages": 1, "page": 1})

    result = _driver().run(
        "transactions",
        script,
        incremental_field="transaction_initiation_date",
        db_incremental_field_last_value=watermark,
    )

    assert result.raised is None
    data_requests = [r for r in result.requests if r.path == "/v1/reporting/transactions"]
    # The crowded window is asked again for its first half, then the walk goes on in halves.
    assert data_requests[1].param("start_date") == data_requests[0].param("start_date") == _paypal_time(watermark)
    assert data_requests[1].param("end_date") == data_requests[2].param("start_date")
    assert len(result.rows) == len(data_requests) - 1


def test_transactions_resume_from_the_saved_window_and_page() -> None:
    window_start = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0)
    result = _driver().run(
        "transactions",
        route(
            {
                "/v1/oauth2/token": [TOKEN],
                "/v1/reporting/transactions": [
                    ScriptedResponse(json={"transaction_details": [_transaction("C")], "total_pages": 3, "page": 3}),
                    ScriptedResponse(json={"transaction_details": [], "total_pages": 0, "page": 1}),
                ],
            }
        ),
        resume_state=PayPalResumeConfig(
            window_start=window_start.isoformat(), page=3, window_end=(window_start + timedelta(hours=1)).isoformat()
        ),
        incremental_field="transaction_initiation_date",
        should_use_incremental_field=False,
    )

    assert result.raised is None
    resumed, following = (r for r in result.requests if r.path == "/v1/reporting/transactions")
    assert (resumed.param("start_date"), resumed.param("page")) == (_paypal_time(window_start), "3")
    # The resumed page keeps the saved end, so it continues the same query.
    assert resumed.param("end_date") == _paypal_time(window_start + timedelta(hours=1))
    assert (following.param("start_date"), following.param("page")) == (
        _paypal_time(window_start + timedelta(hours=1)),
        "1",
    )


def test_an_expired_token_is_minted_again_once() -> None:
    result = _driver().run(
        "balances",
        route(
            {
                "/v1/oauth2/token": [TOKEN, TOKEN],
                "/v1/reporting/balances": [
                    ScriptedResponse(
                        status=401,
                        json={"error": "invalid_token", "error_description": "Token signature verification failed"},
                    ),
                    ScriptedResponse(
                        json={
                            "balances": [
                                {
                                    "currency": "USD",
                                    "primary": True,
                                    "total_balance": {"currency_code": "USD", "value": "1.00"},
                                }
                            ],
                            "account_id": "PAYERID1",
                            "as_of_time": "2024-06-01T00:00:00Z",
                        }
                    ),
                ],
            }
        ),
    )

    assert result.raised is None
    assert result.paths == ["/v1/oauth2/token", "/v1/reporting/balances", "/v1/oauth2/token", "/v1/reporting/balances"]
    assert result.rows == [
        {
            "currency": "USD",
            "primary": True,
            "total_balance": {"currency_code": "USD", "value": "1.00"},
            "account_id": "PAYERID1",
            "as_of_time": "2024-06-01T00:00:00Z",
        }
    ]


@pytest.mark.parametrize(
    ("watermark_age", "expected_filter_age"),
    [
        (None, None),
        (timedelta(days=3), timedelta(days=3)),
        # PayPal rejects an `update_time_after` older than 180 days.
        (timedelta(days=400), timedelta(days=179)),
    ],
)
def test_disputes_filter_on_update_time_and_follow_the_next_link(
    watermark_age: timedelta | None, expected_filter_age: timedelta | None
) -> None:
    now = datetime.now(UTC)
    next_link = "https://api-m.paypal.com/v1/customer/disputes?page_size=50&next_page_token=tok2"
    result = _driver().run(
        "disputes",
        route(
            {
                "/v1/oauth2/token": [TOKEN],
                "/v1/customer/disputes": [
                    ScriptedResponse(
                        json={
                            "items": [{"dispute_id": "PP-D-1", "create_time": "2024-06-01T00:00:00.000Z"}],
                            "links": [{"href": next_link, "rel": "next", "method": "GET"}],
                        }
                    ),
                    ScriptedResponse(json={"items": [{"dispute_id": "PP-D-2"}], "links": []}),
                ],
            }
        ),
        incremental_field="update_time",
        should_use_incremental_field=watermark_age is not None,
        db_incremental_field_last_value=now - watermark_age if watermark_age else None,
    )

    assert result.raised is None
    disputes = [r for r in result.requests if r.path == "/v1/customer/disputes"]
    assert [r.param("next_page_token") for r in disputes] == [None, "tok2"]
    sent = disputes[0].param("update_time_after")
    if expected_filter_age is None:
        assert sent is None
    else:
        assert sent is not None
        sent_at = datetime.strptime(sent, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        assert abs((now - sent_at) - expected_filter_age) < timedelta(minutes=1)
    assert [row["dispute_id"] for row in result.rows] == ["PP-D-1", "PP-D-2"]
    assert result.saved_states == [PayPalResumeConfig(next_page_token="tok2")]


def test_page_number_listings_walk_to_total_pages() -> None:
    result = _driver().run(
        "plans",
        route(
            {
                "/v1/oauth2/token": [TOKEN],
                "/v1/billing/plans": [
                    ScriptedResponse(json={"plans": [{"id": "P-1"}], "total_items": 2, "total_pages": 2}),
                    ScriptedResponse(json={"plans": [{"id": "P-2"}], "total_items": 2, "total_pages": 2}),
                ],
            }
        ),
    )

    assert result.raised is None
    plans = [r for r in result.requests if r.path == "/v1/billing/plans"]
    assert [r.param("page") for r in plans] == ["1", "2"]
    assert {r.param("total_required") for r in plans} == {"true"}
    assert {r.headers["prefer"] for r in plans} == {"return=representation"}
    assert result.saved_states == [PayPalResumeConfig(page=2)]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, TOKEN.json, (True, None)),
        (
            401,
            {"error": "invalid_client", "error_description": "Client Authentication failed"},
            (False, "PayPal rejected these credentials. Check the client ID, the secret and the environment."),
        ),
        (
            503,
            {"name": "SERVICE_UNAVAILABLE"},
            (False, "PayPal returned an unexpected status (503) while checking the credentials."),
        ),
    ],
)
def test_validate_credentials_maps_the_token_response(
    status: int, body: Any, expected: tuple[bool, str | None]
) -> None:
    with scripted_network([ScriptedResponse(status=status, json=body)]) as network:
        assert validate_credentials("live", "client", "secret") == expected

    # A probe never retries, so a 5xx costs one request.
    assert len(network.requests_log) == 1


def test_endpoint_permissions_report_only_a_403() -> None:
    script = route(
        {
            "/v1/oauth2/token": [TOKEN],
            "/v1/reporting/transactions": [
                ScriptedResponse(
                    status=403,
                    json={"name": "NOT_AUTHORIZED", "message": "Authorization failed due to insufficient permissions."},
                )
            ],
            "/v1/customer/disputes": [ScriptedResponse(status=500, json={"name": "INTERNAL_SERVICE_ERROR"})],
            "/v2/invoicing/invoices": [ScriptedResponse(json={"items": []})],
        }
    )
    with scripted_network(script):
        result = check_endpoint_permissions("live", "client", "secret", ["transactions", "disputes", "invoices"])

    assert result["transactions"] is not None and "Transaction search" in result["transactions"]
    assert result["disputes"] is None
    assert result["invoices"] is None
