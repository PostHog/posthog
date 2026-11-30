from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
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
    assert {r.param("createdStartDate") for r in orders} != {None}
    assert {r.headers["wm_sec.access_token"] for r in orders} == {"eyJraWQiOiJmYWtl"}
    assert {r.headers["wm_svc.name"] for r in orders} == {"Walmart Marketplace"}
    assert [row["purchaseOrderId"] for row in result.rows] == ["PO-1", "PO-2"]
    assert result.saved_states[:2] == [
        WalmartResumeConfig(
            "SellerFulfilled", watermark.isoformat(), cursor, window_end=(watermark + timedelta(days=1)).isoformat()
        ),
        WalmartResumeConfig("SellerFulfilled", (watermark + timedelta(days=1)).isoformat()),
    ]


def test_orders_resume_from_the_saved_fulfillment_type_window_and_cursor() -> None:
    window_start = (datetime.now(UTC) - timedelta(hours=2)).replace(microsecond=0)
    window_end = window_start + timedelta(hours=1)
    result = _driver().run(
        "orders",
        route({"/v3/token": [TOKEN], "/v3/orders": [_orders("PO-9"), NOT_FOUND]}),
        resume_state=WalmartResumeConfig(
            "3PLFulfilled", window_start.isoformat(), "?soIndex=7&poIndex=7", window_end=window_end.isoformat()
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
    assert result.committed_states == [WalmartResumeConfig(next_cursor="?sellerId=151&limit=200&offset=200")]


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


def _recon_page(rows: int, offset: int, total: int) -> ScriptedResponse:
    return ScriptedResponse(
        json={
            "reportData": [{"Transaction Type": "Sale", "Amount": "10.00"}] * rows,
            "nextOffset": offset + rows,
            "totalRecords": total,
        }
    )


@pytest.mark.parametrize(
    ("watermark", "expected_dates"),
    [
        (None, ["01012024", "01082024", "01152024"]),
        # The newest report already read is read again.
        (date(2024, 1, 8), ["01082024", "01152024"]),
    ],
)
def test_reconciliation_reports_walk_dates_in_order_and_page_by_offset(
    watermark: date | None, expected_dates: list[str]
) -> None:
    pages = {"01012024": [_recon_page(2, 0, 3), _recon_page(1, 2, 3)]}

    def script(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/v3/token":
            return TOKEN
        if request.path.endswith("/availableReconFiles"):
            return ScriptedResponse(json={"availableApReportDates": ["01152024", "01012024", "01082024"]})
        queue = pages.get(request.param("reportDate") or "")
        return queue.pop(0) if queue else _recon_page(1, 0, 1)

    result = _driver().run(
        "reconciliation_report",
        script,
        incremental_field="report_date",
        should_use_incremental_field=watermark is not None,
        db_incremental_field_last_value=watermark,
    )

    assert result.raised is None
    files = [r for r in result.requests if r.path.endswith("/reconFileJson")]
    assert [r.param("reportDate") for r in files] == (
        ["01012024", "01012024", "01082024", "01152024"] if watermark is None else expected_dates
    )
    assert sorted({row["report_date"] for row in result.rows}) == [f"{d[4:]}-{d[:2]}-{d[2:4]}" for d in expected_dates]
    if watermark is None:
        assert [(row["report_date"], row["row_number"]) for row in result.rows[:3]] == [
            ("2024-01-01", 0),
            ("2024-01-01", 1),
            ("2024-01-01", 2),
        ]
        assert result.saved_states[:2] == [
            WalmartResumeConfig(report_date="01012024", offset=2),
            WalmartResumeConfig(report_date="01082024"),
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
