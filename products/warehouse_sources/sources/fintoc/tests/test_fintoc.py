import hmac
import json
import time
import hashlib
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from unittest.mock import MagicMock

import pyarrow as pa
from requests import HTTPError, PreparedRequest

from products.warehouse_sources.sources.fintoc.fintoc import (
    FintocAPI,
    FintocResumeState,
    webhook_table,
    webhook_template,
)
from products.warehouse_sources.sources.sdk import RESTClientRetryableError
from products.warehouse_sources.sources.sdk.testing import compile_hog, execute_bytecode


@pytest.mark.parametrize("complete", [False, True])
def test_resume_does_not_restart_completed_pages(
    http_mock: MagicMock,
    manager: MagicMock,
    inputs: MagicMock,
    complete: bool,
) -> None:
    url = "https://api.fintoc.com/v2/customers?starting_after=cus_saved"
    manager.can_resume.return_value = True
    manager.load_state.return_value = FintocResumeState(paginator={"next_url": url}, complete=complete)
    http_mock.return_value = (200, [], {})
    items = FintocAPI("sk_test_example", "2026-02-01").source("customers", [], inputs, manager).items()
    assert list(cast(Iterable[Any], items)) == []
    if complete:
        http_mock.assert_not_called()
    else:
        assert http_mock.call_args.args[0].url == url


@pytest.mark.parametrize("status,retryable", [(401, False), (403, False), (429, True), (500, True)])
def test_http_retry_classification(
    http_mock: MagicMock,
    manager: MagicMock,
    inputs: MagicMock,
    status: int,
    retryable: bool,
) -> None:
    http_mock.return_value = (status, {"error": {"code": "invalid_api_key"}}, {})
    with pytest.raises(RESTClientRetryableError if retryable else HTTPError):
        items = FintocAPI("sk_test_example", "2026-02-01").source("links", [], inputs, manager).items()
        list(cast(Iterable[Any], items))
    assert http_mock.call_count == (5 if retryable else 1)
    manager.save_state.assert_not_called()


@pytest.mark.parametrize(
    "name,path,page_size_param",
    [
        ("transfer_batches", "/v2/transfer_batches", "limit"),
        ("refunds", "/v1/refunds", "per_page"),
        ("payment_links", "/v1/payment_links", "per_page"),
        ("account_numbers", "/v2/account_numbers", "limit"),
    ],
)
def test_top_level_endpoint_walks_link_pages_to_the_end(
    http_mock: MagicMock,
    manager: MagicMock,
    inputs: MagicMock,
    name: str,
    path: str,
    page_size_param: str,
) -> None:
    calls: list[tuple[str, dict[str, list[str]]]] = []

    def respond(request: PreparedRequest) -> tuple[int, object, dict[str, str]]:
        parts = urlsplit(request.url or "")
        query = parse_qs(parts.query)
        calls.append((parts.path, query))
        if "starting_after" not in query:
            return 200, [{"id": "first"}], {"Link": f'<https://api.fintoc.com{path}?starting_after=first>; rel="next"'}
        return 200, [{"id": "last"}], {}

    http_mock.side_effect = respond
    result = FintocAPI("sk_test_example", "2026-02-01").source(name, [], inputs, manager)
    rows = [row for page in cast(Iterable[Any], result.items()) for row in page]
    assert rows == [{"id": "first"}, {"id": "last"}]
    assert [call_path for call_path, _ in calls] == [path, path]
    assert calls[0][1][page_size_param] == ["300"]


@pytest.mark.parametrize(
    "use_incremental,last_value,expected_since",
    [
        (False, datetime(2026, 1, 15, 14, 30, tzinfo=UTC), None),
        (True, None, None),
        (True, datetime(2026, 1, 15, 14, 30, 0, 123456, tzinfo=UTC), "2026-01-15T14:30:00.123Z"),
        (True, "2026-01-15T14:30:00.123Z", "2026-01-15T14:30:00.123Z"),
    ],
)
def test_events_filter_by_creation_time_only_on_incremental_runs(
    http_mock: MagicMock,
    manager: MagicMock,
    inputs: MagicMock,
    use_incremental: bool,
    last_value: Any,
    expected_since: str | None,
) -> None:
    inputs.should_use_incremental_field = use_incremental
    inputs.db_incremental_field_last_value = last_value
    http_mock.return_value = (200, [{"id": "evt_example", "created_at": "2026-01-16T00:00:00.000Z"}], {})
    items = FintocAPI("sk_test_example", "2026-02-01").source("events", [], inputs, manager).items()
    assert len(list(cast(Iterable[Any], items))) == 1
    request = http_mock.call_args.args[0]
    query = parse_qs(urlsplit(request.url).query)
    assert urlsplit(request.url).path == "/v2/events"
    assert query.get("since") == ([expected_since] if expected_since else None)
    assert query["limit"] == ["300"]


def test_movements_fanout_keeps_account_keys_and_tokens_private(
    http_mock: MagicMock,
    manager: MagicMock,
    inputs: MagicMock,
) -> None:
    tokens = ["link_example_token_one", "link_example_token_two"]
    calls: list[tuple[str, dict[str, list[str]]]] = []

    def respond(request: PreparedRequest) -> tuple[int, object, dict[str, str]]:
        parts = urlsplit(request.url or "")
        query = parse_qs(parts.query)
        calls.append((parts.path, query))
        token = query["link_token"][0]
        assert request.headers["Authorization"] == "sk_test_example"
        if parts.path == "/v1/accounts":
            return 200, [{"id": "account_one"}, {"id": "account_two"}], {}
        account = parts.path.split("/")[3]
        if "page" not in query:
            return (
                200,
                [{"id": f"{token[-3:]}_{account}_first"}],
                {"Link": f'<https://api.fintoc.com{parts.path}?page=2&link_token={token}>; rel="next"'},
            )
        return 200, [{"id": f"{token[-3:]}_{account}_last"}], {}

    http_mock.side_effect = respond
    result = FintocAPI("sk_test_example", "2026-02-01").source("movements", tokens, inputs, manager)
    pages = list(cast(Iterable[Any], result.items()))
    assert len(pages) == 8
    assert {row["account_id"] for page in pages for row in page} == {"account_one", "account_two"}
    assert result.primary_keys == ["account_id", "id"]
    assert all("_accounts_id" not in row and "link_token" not in row for page in pages for row in page)
    assert {query["link_token"][0] for _, query in calls} == set(tokens)
    for token in tokens:
        state_calls = manager.with_namespace(hashlib.sha256(token.encode()).hexdigest()).save_state.call_args_list
        assert state_calls
        assert token not in repr(state_calls)
    assert all(
        query["confirmed_only"] == ["false"] for path, query in calls if "movements" in path and "page" not in query
    )


def test_business_account_movements_fan_out_with_api_key_only(
    http_mock: MagicMock,
    manager: MagicMock,
    inputs: MagicMock,
) -> None:
    calls: list[tuple[str, dict[str, list[str]]]] = []

    def respond(request: PreparedRequest) -> tuple[int, object, dict[str, str]]:
        parts = urlsplit(request.url or "")
        query = parse_qs(parts.query)
        calls.append((parts.path, query))
        assert request.headers["Authorization"] == "sk_test_example"
        if parts.path == "/v2/accounts":
            return 200, [{"id": "acc_one"}, {"id": "acc_two"}], {}
        account = parts.path.split("/")[3]
        if "starting_after" not in query:
            return (
                200,
                [{"id": f"mov_{account}_first", "account_id": account}],
                {"Link": f'<https://api.fintoc.com{parts.path}?starting_after=mov_{account}_first>; rel="next"'},
            )
        return 200, [{"id": f"mov_{account}_last", "account_id": account}], {}

    http_mock.side_effect = respond
    result = FintocAPI("sk_test_example", "2026-02-01").source("business_account_movements", [], inputs, manager)
    rows = [row for page in cast(Iterable[Any], result.items()) for row in page]
    assert rows == [
        {"id": f"mov_{account}_{position}", "account_id": account}
        for account in ("acc_one", "acc_two")
        for position in ("first", "last")
    ]
    assert result.primary_keys == ["account_id", "id"]
    assert all("link_token" not in query and "confirmed_only" not in query for _, query in calls)


@pytest.mark.parametrize("completed_types", [(), ("charge", "refund_adjustment")])
def test_payout_resources_fan_out_over_payout_events_and_resource_types(
    http_mock: MagicMock,
    manager: MagicMock,
    inputs: MagicMock,
    completed_types: tuple[str, ...],
) -> None:
    for resource_type in completed_types:
        done = manager.with_namespace(resource_type)
        done.can_resume.return_value = True
        done.load_state.return_value = FintocResumeState(complete=True)
    calls: list[tuple[str, dict[str, list[str]]]] = []

    def respond(request: PreparedRequest) -> tuple[int, object, dict[str, str]]:
        parts = urlsplit(request.url or "")
        query = parse_qs(parts.query)
        calls.append((parts.path, query))
        if parts.path == "/v2/events":
            return (
                200,
                [
                    {"id": "evt_one", "type": "payout.created", "data": {"id": "po_one", "object": "payout"}},
                    {"id": "evt_two", "type": "payout.created", "data": {"id": "po_two", "object": "payout"}},
                ],
                {},
            )
        payout = parts.path.split("/")[3]
        kind = query["resource_type"][0]
        if "page" not in query:
            return (
                200,
                [{"id": f"{kind}_{payout}_first", "resource_type": "payment_intent"}],
                {"Link": f'<https://api.fintoc.com{parts.path}?page=2&resource_type={kind}>; rel="next"'},
            )
        return 200, [{"id": f"{kind}_{payout}_last", "resource_type": "payment_intent"}], {}

    http_mock.side_effect = respond
    result = FintocAPI("sk_test_example", "2026-02-01").source("payout_resources", [], inputs, manager)
    rows = [row for page in cast(Iterable[Any], result.items()) for row in page]
    kinds = [
        kind for kind in ("payment_intent", "charge", "refund", "refund_adjustment") if kind not in completed_types
    ]
    assert rows == [
        {
            "id": f"{kind}_{payout}_{position}",
            "resource_type": "payment_intent",
            "payout_id": payout,
            "payout_resource_type": kind,
        }
        for kind in kinds
        for payout in ("po_one", "po_two")
        for position in ("first", "last")
    ]
    assert result.primary_keys == ["payout_id", "payout_resource_type", "id"]
    event_calls = [query for path, query in calls if path == "/v2/events"]
    assert len(event_calls) == len(kinds)
    assert all(query["type"] == ["payout.created"] for query in event_calls)
    for kind in kinds:
        assert manager.with_namespace(kind).save_state.call_args.args[0] == FintocResumeState(complete=True)


def test_movements_resume_restores_token_and_skips_finished_accounts(
    http_mock: MagicMock,
    manager: MagicMock,
    inputs: MagicMock,
) -> None:
    token = "link_example_token_one"
    child = manager.with_namespace(hashlib.sha256(token.encode()).hexdigest())
    child.can_resume.return_value = True
    child.load_state.return_value = FintocResumeState(
        paginator={
            "completed": ["/v1/accounts/account_one/movements"],
            "current": "/v1/accounts/account_two/movements",
            "child_state": {"next_url": "https://api.fintoc.com/v1/accounts/account_two/movements?page=2"},
        }
    )
    http_mock.side_effect = [
        (200, [{"id": "account_one"}, {"id": "account_two"}], {}),
        (200, [{"id": "movement_last"}], {}),
    ]
    items = FintocAPI("sk_test_example", "2026-02-01").source("movements", [token], inputs, manager).items()
    pages = list(cast(Iterable[Any], items))
    assert pages == [[{"id": "movement_last", "account_id": "account_two"}]]
    request = http_mock.call_args.args[0]
    assert urlsplit(request.url).path == "/v1/accounts/account_two/movements"
    assert parse_qs(urlsplit(request.url).query) == {"page": ["2"], "link_token": [token]}


def test_pagination_cannot_send_credentials_off_origin(
    http_mock: MagicMock, manager: MagicMock, inputs: MagicMock
) -> None:
    http_mock.return_value = (200, [{"id": "first"}], {"Link": '<https://example.com/steal>; rel="next"'})
    with pytest.raises(ValueError, match="disallowed host"):
        items = FintocAPI("sk_test_example", "2026-02-01").source("links", [], inputs, manager).items()
        list(cast(Iterable[Any], items))
    assert http_mock.call_count == 1


def test_webhook_batch_keeps_latest_object_and_ignores_invoice_preview() -> None:
    events: list[dict[str, Any]] = [
        {"created_at": "2026-01-02T00:00:00Z", "data": {"id": "invoice_one", "status": "paid"}},
        {"created_at": "2026-01-01T00:00:00Z", "data": {"id": "invoice_one", "status": "draft"}},
        {"created_at": "2026-01-03T00:00:00Z", "data": {"id": None, "status": "draft"}},
        {"created_at": None, "data": {"id": "invoice_two", "status": "draft"}},
    ]
    assert webhook_table(pa.Table.from_pylist(events)).to_pylist() == [
        {"id": "invoice_one", "status": "paid"},
        {"id": "invoice_two", "status": "draft"},
    ]


@pytest.mark.parametrize(
    "kind,status,delivered",
    [
        ("valid", 200, True),
        ("bad", 400, False),
        ("missing", 400, False),
        ("expired", 400, False),
        ("malformed_timestamp", 400, False),
        ("future", 400, False),
        ("multiple_signatures", 200, True),
        ("unconfigured", 503, False),
        ("unmapped", 200, False),
        ("preview", 200, False),
        ("get", 405, False),
    ],
)
def test_signed_webhook_routing(kind: str, status: int, delivered: bool) -> None:
    data: dict[str, Any] = {"id": "invoice_one", "object": "invoice"}
    body: dict[str, Any] = {
        "created_at": "2026-01-01T00:00:00Z",
        "data": data,
    }
    if kind == "preview":
        data["id"] = None
    payload = json.dumps(body)
    timestamp = str(int(time.time()) + {"expired": -1000, "future": 1000}.get(kind, 0))
    if kind == "malformed_timestamp":
        timestamp = "not-a-number"
    signature = hmac.new(b"test_signing_secret", f"{timestamp}.{payload}".encode(), hashlib.sha256).hexdigest()
    header = f"t={timestamp},v1={signature if kind != 'bad' else 'bad'}"
    if kind == "multiple_signatures":
        header += ",v1=another_signature"
    produce = MagicMock()
    template = webhook_template()
    result = execute_bytecode(
        compile_hog(template.code, template.type),
        {
            "request": {
                "method": "GET" if kind == "get" else "POST",
                "body": body,
                "stringBody": payload,
                "headers": {"fintoc-signature": "" if kind == "missing" else header},
            },
            "inputs": {
                "signing_secret": "" if kind == "unconfigured" else "test_signing_secret",
                "schema_mapping": {} if kind == "unmapped" else {"invoice": "schema_example"},
            },
        },
        functions={"produceToWarehouseWebhooks": produce},
    )
    assert result.result["httpResponse"]["status"] == status
    if delivered:
        produce.assert_called_once_with(body, "schema_example")
    else:
        produce.assert_not_called()
