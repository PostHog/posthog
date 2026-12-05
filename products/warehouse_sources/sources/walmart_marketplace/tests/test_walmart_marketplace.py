from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    error_message_matches,
    route,
    scripted_network,
)
from products.warehouse_sources.sources.walmart_marketplace._config import WalmartMarketplaceSourceConfig
from products.warehouse_sources.sources.walmart_marketplace.source import WalmartMarketplaceSource
from products.warehouse_sources.sources.walmart_marketplace.walmart_marketplace import (
    WalmartResumeConfig,
    validate_credentials,
)

TOKEN = ScriptedResponse(json={"access_token": "eyJraWQiOiJmYWtl", "token_type": "Bearer", "expires_in": 900})
NOT_FOUND = ScriptedResponse(
    status=404,
    json={"errors": {"error": [{"code": "CONTENT_NOT_FOUND.GMP_ORDER_API", "description": "No orders found"}]}},
)


def _driver() -> SourceDriver:
    return SourceDriver(
        WalmartMarketplaceSource(), WalmartMarketplaceSourceConfig(client_id="client", client_secret="secret")
    )


def _orders(*ids: str, cursor: str | None = None) -> ScriptedResponse:
    meta: dict[str, Any] = {"totalCount": len(ids), "limit": 200}
    if cursor:
        meta["nextCursor"] = cursor
    return ScriptedResponse(
        json={
            "list": {
                "meta": meta,
                "elements": {"order": [{"purchaseOrderId": i, "orderDate": 1717236000000} for i in ids]},
            }
        }
    )


def test_orders_walk_each_fulfillment_type_and_window_and_keep_the_filters_on_cursor_pages() -> None:
    watermark = (datetime.now(UTC) - timedelta(hours=36)).replace(microsecond=0)
    cursor = "?limit=200&hasMoreElements=true&soIndex=2&poIndex=2&sellerId=8"

    def script(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/v3/token":
            return TOKEN
        if request.param("shipNodeType") != "SellerFulfilled" or request.param(
            "lastModifiedStartDate"
        ) != watermark.strftime("%Y-%m-%dT%H:%M:%SZ"):
            return NOT_FOUND
        return _orders("PO-2") if request.param("soIndex") else _orders("PO-1", cursor=cursor)

    result = _driver().run(
        "orders",
        script,
        incremental_field="orderDate",
        db_incremental_field_last_value=int(watermark.timestamp() * 1000),
    )

    assert result.raised is None
    orders = [r for r in result.requests if r.path == "/v3/orders"]
    assert [(r.param("shipNodeType"), r.param("soIndex")) for r in orders] == [
        ("SellerFulfilled", None),
        ("SellerFulfilled", "2"),
        ("SellerFulfilled", None),
        ("WFSFulfilled", None),
        ("WFSFulfilled", None),
        ("3PLFulfilled", None),
        ("3PLFulfilled", None),
    ]
    # A cursor page keeps the date range the cursor leaves out.
    assert orders[1].param("lastModifiedStartDate") == orders[0].param("lastModifiedStartDate")
    assert orders[1].param("lastModifiedEndDate") == orders[0].param("lastModifiedEndDate")
    # Without a created range, Walmart would only search the last seven days.
    assert all(r.param("createdStartDate") for r in orders)
    assert {r.headers["wm_sec.access_token"] for r in orders} == {"eyJraWQiOiJmYWtl"}
    assert {r.headers["wm_svc.name"] for r in orders} == {"Walmart Marketplace"}
    # The token header would otherwise reach HTTP sample captures unredacted.
    assert [options.get("capture") for options in result.session_options] == [False]
    assert [row["purchaseOrderId"] for row in result.rows] == ["PO-1", "PO-2"]
    assert result.saved_states[:2] == [
        WalmartResumeConfig(
            ship_node_type="SellerFulfilled",
            window_start=watermark.isoformat(),
            next_cursor=cursor,
            window_end=(watermark + timedelta(days=1)).isoformat(),
        ),
        WalmartResumeConfig(ship_node_type="SellerFulfilled", window_start=(watermark + timedelta(days=1)).isoformat()),
    ]


def test_orders_split_a_crowded_window_and_skip_a_refused_fulfillment_type() -> None:
    window_start = (datetime.now(UTC) - timedelta(hours=10)).replace(microsecond=0)

    def script(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/v3/token":
            return TOKEN
        if request.param("shipNodeType") != "SellerFulfilled":
            return ScriptedResponse(
                status=400, json={"errors": {"error": [{"code": "INVALID_REQUEST_PARAM.GMP_ORDER_API"}]}}
            )
        start, end = (
            datetime.strptime(request.param(name) or "", "%Y-%m-%dT%H:%M:%SZ")
            for name in ("createdStartDate", "createdEndDate")
        )
        crowded = end - start > timedelta(hours=6)
        if crowded:
            return ScriptedResponse(
                json={
                    "list": {
                        "meta": {"totalCount": 12_000, "limit": 200},
                        "elements": {"order": [{"purchaseOrderId": "x"}]},
                    }
                }
            )
        return _orders(request.param("createdStartDate") or "")

    result = _driver().run(
        "orders",
        script,
        resume_state=WalmartResumeConfig(ship_node_type="SellerFulfilled", window_start=window_start.isoformat()),
        incremental_field="orderDate",
        should_use_incremental_field=False,
    )

    assert result.raised is None
    orders = [r for r in result.requests if r.path == "/v3/orders"]
    seller = [r for r in orders if r.param("shipNodeType") == "SellerFulfilled"]
    # The crowded window is asked again for its first half, and its rows are never kept.
    assert seller[1].param("createdStartDate") == seller[0].param("createdStartDate")
    assert seller[1].param("createdEndDate") == seller[2].param("createdStartDate")
    assert "x" not in [row["purchaseOrderId"] for row in result.rows]
    assert len(result.rows) == len(seller) - 1
    # Each refused fulfillment type costs one request, not one per window.
    assert [r.param("shipNodeType") for r in orders[len(seller) :]] == ["WFSFulfilled", "3PLFulfilled"]


def test_orders_fail_when_a_minimum_window_is_still_over_the_cap() -> None:
    window_start = (datetime.now(UTC) - timedelta(minutes=30)).replace(microsecond=0)
    over_cap = ScriptedResponse(
        json={
            "list": {
                "meta": {"totalCount": 12_000, "limit": 200, "nextCursor": "?soIndex=200"},
                "elements": {"order": [{"purchaseOrderId": "x"}]},
            }
        }
    )

    result = _driver().run(
        "orders",
        route({"/v3/token": [TOKEN], "/v3/orders": [over_cap]}),
        resume_state=WalmartResumeConfig(ship_node_type="SellerFulfilled", window_start=window_start.isoformat()),
        incremental_field="orderDate",
        should_use_incremental_field=False,
    )

    # Reading the capped window would skip orders and still report success.
    assert "over the 10,000-order cap" in str(result.raised)
    assert result.rows == []
    # No cursor moves past the window.
    assert result.saved_states == []


def test_orders_resume_from_the_saved_fulfillment_type_window_and_cursor() -> None:
    window_start = (datetime.now(UTC) - timedelta(hours=2)).replace(microsecond=0)
    window_end = window_start + timedelta(hours=1)
    result = _driver().run(
        "orders",
        route({"/v3/token": [TOKEN], "/v3/orders": [_orders("PO-9"), NOT_FOUND]}),
        resume_state=WalmartResumeConfig(
            ship_node_type="3PLFulfilled",
            window_start=window_start.isoformat(),
            next_cursor="?soIndex=7&poIndex=7",
            window_end=window_end.isoformat(),
        ),
        incremental_field="orderDate",
        should_use_incremental_field=False,
    )

    assert result.raised is None
    first = result.requests[1]
    assert (first.param("shipNodeType"), first.param("soIndex")) == ("3PLFulfilled", "7")
    assert first.param("createdStartDate") == window_start.strftime("%Y-%m-%dT%H:%M:%SZ")
    # The resumed cursor page keeps the saved window end, then the walk goes on from there.
    assert first.param("createdEndDate") == window_end.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert result.requests[2].param("createdStartDate") == window_end.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert [row["purchaseOrderId"] for row in result.rows] == ["PO-9"]


def test_returns_mint_a_new_token_on_401_and_send_the_modified_filter_on_every_page() -> None:
    result = _driver().run(
        "returns",
        route(
            {
                "/v3/token": [TOKEN, TOKEN],
                "/v3/returns": [
                    ScriptedResponse(
                        status=401, json={"errors": {"error": [{"code": "UNAUTHORIZED.GMP_GATEWAY_API"}]}}
                    ),
                    ScriptedResponse(
                        json={
                            "meta": {"totalCount": 2, "limit": 200, "nextCursor": "?sellerId=151&limit=200&offset=200"},
                            "returnOrders": [{"returnOrderId": "RMA-1"}],
                        }
                    ),
                    ScriptedResponse(
                        json={"meta": {"totalCount": 2, "limit": 200}, "returnOrders": [{"returnOrderId": "RMA-2"}]}
                    ),
                ],
            }
        ),
        incremental_field="returnOrderDate",
        db_incremental_field_last_value="2024-06-01T10:00:00Z",
    )

    assert result.raised is None
    assert result.paths == ["/v3/token", "/v3/returns", "/v3/token", "/v3/returns", "/v3/returns"]
    returns = [r for r in result.requests if r.path == "/v3/returns"]
    assert [r.param("returnLastModifiedStartDate") for r in returns] == ["2024-06-01T10:00:00Z"] * 3
    assert returns[2].param("offset") == "200"
    assert [row["returnOrderId"] for row in result.rows] == ["RMA-1", "RMA-2"]
    [state] = result.committed_states
    assert state.next_cursor == "?sellerId=151&limit=200&offset=200"
    # Walmart rejects a modified start date sent without its end date.
    assert state.window_end is not None
    saved_end = datetime.fromisoformat(state.window_end).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert [r.param("returnLastModifiedEndDate") for r in returns] == [saved_end] * 3


def test_returns_resume_with_the_saved_modified_end_date() -> None:
    result = _driver().run(
        "returns",
        route(
            {
                "/v3/token": [TOKEN],
                "/v3/returns": [ScriptedResponse(json={"meta": {"limit": 200}, "returnOrders": []})],
            }
        ),
        resume_state=WalmartResumeConfig(
            next_cursor="?sellerId=151&limit=200&offset=200", window_end="2024-06-02T08:00:00+00:00"
        ),
        incremental_field="returnOrderDate",
        db_incremental_field_last_value="2024-06-01T10:00:00Z",
    )

    assert result.raised is None
    [request] = [r for r in result.requests if r.path == "/v3/returns"]
    # The offset only points at the same row while the window is the one it was read in.
    assert (request.param("offset"), request.param("returnLastModifiedEndDate")) == ("200", "2024-06-02T08:00:00Z")


def test_a_rejected_request_raises_with_the_walmart_error_code() -> None:
    result = _driver().run(
        "returns",
        route(
            {
                "/v3/token": [TOKEN],
                "/v3/returns": [
                    ScriptedResponse(
                        status=400,
                        json={
                            "errors": {
                                "error": [
                                    {"code": "INVALID_REQUEST_PARAM.GMP_RETURNS_API", "description": "Invalid limit"}
                                ]
                            }
                        },
                    )
                ],
            }
        ),
    )

    assert result.raised is not None
    assert "400 Client Error" in str(result.raised)
    assert "(Walmart error: INVALID_REQUEST_PARAM.GMP_RETURNS_API)" in str(result.raised)


def test_returns_missing_request_param_fails_without_retrying() -> None:
    source = WalmartMarketplaceSource()
    result = _driver().run(
        "returns",
        route(
            {
                "/v3/token": [TOKEN],
                "/v3/returns": [
                    ScriptedResponse(
                        status=400,
                        json={"errors": {"error": [{"code": "MISSING_REQUEST_PARAM.GMP_RETURNS_API"}]}},
                    )
                ],
            }
        ),
    )

    assert result.raised is not None
    assert error_message_matches(str(result.raised), source.get_non_retryable_errors())


def _recon_page(rows: int, next_offset: int) -> ScriptedResponse:
    # `nextOffset` is a byte position and `totalRecords` counts this page only, as Walmart documents.
    return ScriptedResponse(
        json={
            "reportData": [{"Transaction Type": "Sale", "Amount": "10.00"}] * rows,
            "nextOffset": next_offset,
            "totalRecords": rows,
        }
    )


def _recon_script(pages: dict[str, list[ScriptedResponse]]) -> Callable[[RecordedRequest], ScriptedResponse]:
    def script(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/v3/token":
            return TOKEN
        if request.path.endswith("/availableReconFiles"):
            return ScriptedResponse(json={"availableApReportDates": ["01152024", "01012024", "01082024"]})
        return pages[request.param("reportDate") or ""].pop(0)

    return script


def test_reconciliation_reports_walk_dates_in_order_and_page_by_byte_offset() -> None:
    script = _recon_script(
        {
            "01012024": [_recon_page(1000, 250_000), _recon_page(1, 250_400)],
            "01082024": [_recon_page(1, 400)],
            "01152024": [_recon_page(1, 400)],
        }
    )

    result = _driver().run("reconciliation_report", script)

    assert result.raised is None
    files = [r for r in result.requests if r.path.endswith("/reconFileJson")]
    assert [(r.param("reportDate"), r.param("offset")) for r in files] == [
        ("01012024", "0"),
        ("01012024", "250000"),
        ("01082024", "0"),
        ("01152024", "0"),
    ]
    assert [(row["report_date"], row["row_number"]) for row in result.rows[999:1002]] == [
        ("2024-01-01", 999),
        ("2024-01-01", 1000),
        ("2024-01-08", 0),
    ]
    assert result.saved_states[:2] == [
        WalmartResumeConfig(report_date="01012024", offset=250_000, rows_read=1000),
        WalmartResumeConfig(report_date="01082024"),
    ]


def test_reconciliation_reports_read_again_from_the_newest_report_already_read() -> None:
    script = _recon_script({"01082024": [_recon_page(1, 400)], "01152024": [_recon_page(1, 400)]})

    result = _driver().run(
        "reconciliation_report",
        script,
        incremental_field="report_date",
        db_incremental_field_last_value=date(2024, 1, 8),
    )

    assert result.raised is None
    assert [r.param("reportDate") for r in result.requests if r.path.endswith("/reconFileJson")] == [
        "01082024",
        "01152024",
    ]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, (True, None)),
        (401, (False, "Walmart rejected these credentials. Check the client ID and the client secret.")),
        (503, (False, "Walmart returned an unexpected status (503) while checking the credentials.")),
    ],
)
def test_validate_credentials_maps_the_token_response(status: int, expected: tuple[bool, str | None]) -> None:
    body = TOKEN.json if status == 200 else {"error": [{"code": "UNAUTHORIZED.GMP_GATEWAY_API"}]}
    with scripted_network([ScriptedResponse(status=status, json=body)]) as network:
        assert validate_credentials("client", "secret") == expected

    token_request = network.requests_log[0]
    assert token_request.headers["wm_svc.name"] == "Walmart Marketplace"
    assert token_request.headers["authorization"].startswith("Basic ")
    assert len(network.requests_log) == 1
