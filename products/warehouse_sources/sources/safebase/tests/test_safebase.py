from typing import Any

import pytest

from requests.exceptions import HTTPError

from products.warehouse_sources.sources.safebase._config import SafeBaseSourceConfig
from products.warehouse_sources.sources.safebase.safebase import (
    SafeBaseAccountsLimitError,
    SafeBaseResumeConfig,
    validate_credentials,
)
from products.warehouse_sources.sources.safebase.settings import AUTH_ERROR
from products.warehouse_sources.sources.safebase.source import SafeBaseSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, scripted_network

API_KEY = "fake-safebase-key"
FORBIDDEN_BODY = {
    "statusCode": 403,
    "error": "forbidden",
    "message": "Invalid API key / Missing required scope(s): accounts:view",
}


def _driver() -> SourceDriver:
    return SourceDriver(SafeBaseSource(), SafeBaseSourceConfig(api_key=API_KEY))


def _accounts_page(ids: list[str], page: int, total_pages: int) -> dict[str, Any]:
    return {
        "ok": True,
        "result": [{"id": account_id, "name": f"Account {account_id}"} for account_id in ids],
        "pagination": {"pageNumber": page, "pageSize": len(ids), "totalPages": total_pages},
    }


def test_accounts_walk_every_page_and_stop_at_the_last_one() -> None:
    result = _driver().run(
        "accounts",
        [
            ScriptedResponse(json=_accounts_page(["acc-1", "acc-2"], page=1, total_pages=2)),
            ScriptedResponse(json=_accounts_page(["acc-3"], page=2, total_pages=2)),
        ],
    )

    assert result.raised is None
    assert result.paths == ["/api/ext/v1/rest/accounts", "/api/ext/v1/rest/accounts"]
    assert result.params("pageNumber") == ["1", "2"]
    assert result.params("pageSize") == ["100", "100"]
    assert [row["id"] for row in result.rows] == ["acc-1", "acc-2", "acc-3"]
    assert all(request.headers["x-sb-api-key"] == API_KEY for request in result.requests)


@pytest.mark.parametrize(
    ("page", "total_pages", "fails_at_cap"),
    [
        (3, 3, False),
        (500, 500, False),
        (500, 501, True),
    ],
)
def test_accounts_resume_from_the_saved_page_and_fail_past_the_page_cap(
    page: int, total_pages: int, fails_at_cap: bool
) -> None:
    result = _driver().run(
        "accounts",
        [ScriptedResponse(json=_accounts_page(["acc-5"], page=page, total_pages=total_pages))],
        resume_state=SafeBaseResumeConfig(page=page),
    )

    assert result.params("pageNumber") == [str(page)]
    if fails_at_cap:
        assert isinstance(result.raised, SafeBaseAccountsLimitError)
        assert result.rows == []
    else:
        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["acc-5"]


def test_access_requests_read_every_status_in_one_request() -> None:
    result = _driver().run(
        "access_requests",
        [
            ScriptedResponse(
                json={
                    "ok": True,
                    "result": [
                        {"id": "req-1", "email": "first@example.com", "status": "Pending"},
                        {"id": "req-2", "email": "second@example.com", "status": "Approved"},
                    ],
                }
            )
        ],
    )

    assert result.raised is None
    assert result.paths == ["/api/ext/v1/rest/requests"]
    assert result.params("status") == [None]
    assert [row["id"] for row in result.rows] == ["req-1", "req-2"]
    assert result.saved_states == []


def test_sync_fails_on_a_forbidden_key_without_leaking_it() -> None:
    result = _driver().run("access_requests", [ScriptedResponse(status=403, json=FORBIDDEN_BODY)])

    assert isinstance(result.raised, HTTPError)
    assert len(result.requests) == 1
    assert API_KEY not in str(result.raised)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, _accounts_page([], page=1, total_pages=0), (True, None)),
        (403, FORBIDDEN_BODY, (False, AUTH_ERROR)),
        (
            404,
            {"statusCode": 404, "error": "not_found", "message": "Not found"},
            (False, "The SafeBase API returned an unexpected status code (404). Try again in a few minutes."),
        ),
    ],
)
def test_credential_validation_maps_the_probe_status(
    status: int, body: dict[str, Any], expected: tuple[bool, str | None]
) -> None:
    with scripted_network([ScriptedResponse(status=status, json=body)]) as network:
        assert validate_credentials(API_KEY) == expected

    assert len(network.requests_log) == 1
    request = network.requests_log[0]
    assert request.url == "https://app.safebase.io/api/ext/v1/rest/accounts?pageSize=1"
    assert request.headers["x-sb-api-key"] == API_KEY
