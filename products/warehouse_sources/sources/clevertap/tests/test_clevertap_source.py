from typing import Any

import pytest
import time_machine

from products.warehouse_sources.sources.clevertap._config import ClevertapSourceConfig
from products.warehouse_sources.sources.clevertap.settings import (
    AUTH_ERROR,
    CATALOG_ERROR,
    EXPORT_ERROR,
    PERMISSION_ERROR,
    REPORT_ERROR,
)
from products.warehouse_sources.sources.clevertap.source import ClevertapSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, scripted_network


def config(**overrides: Any) -> ClevertapSourceConfig:
    values: dict[str, Any] = {
        "account_id": "TEST-ACCOUNT",
        "passcode": "fake-passcode",
        "region": "eu1",
        "event_name": "Product Viewed",
        "start_date": "2024-01-01",
        **overrides,
    }
    return ClevertapSourceConfig(**values)


@pytest.mark.parametrize(
    ("status", "body", "schema_name", "expected"),
    [
        (200, {"status": "success", "cursor": "test-cursor"}, None, (True, None)),
        (401, {}, None, (False, AUTH_ERROR)),
        (400, {"status": "fail", "error": "Invalid credentials", "code": 400}, None, (False, AUTH_ERROR)),
        (403, {"status": "fail", "error": "API access has been temporarily suspended"}, None, (True, None)),
        (
            403,
            {"status": "fail", "error": "API access has been temporarily suspended"},
            "events",
            (False, PERMISSION_ERROR),
        ),
        (200, {"status": "fail", "code": 403}, None, (True, None)),
        (400, {}, "events", (False, EXPORT_ERROR)),
        (200, {"status": "success"}, None, (False, "CleverTap did not return an export cursor.")),
    ],
)
@time_machine.travel("2024-01-04T12:00:00Z", tick=False)
def test_credential_probe_maps_vendor_failures_and_uses_a_narrow_window(
    status: int,
    body: dict[str, Any],
    schema_name: str | None,
    expected: tuple[bool, str | None],
) -> None:
    with scripted_network([ScriptedResponse(status=status, json=body)]) as network:
        assert ClevertapSource().validate_credentials(config(), 1, schema_name) == expected
    assert len(network.requests_log) == 1
    request = network.requests_log[0]
    assert request.path == f"/1/{schema_name or 'profiles'}.json"
    assert request.origin == "https://api.clevertap.com"
    assert request.json() == {"event_name": "Product Viewed", "from": 20240103, "to": 20240103}
    assert request.param("batch_size") == "1"


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"region": "https://example.com"}, "Select a supported CleverTap region."),
        ({"start_date": "2024-02-30"}, "Enter the start date in YYYY-MM-DD format."),
        ({"start_date": "2024-01-04"}, "The start date must be before today (UTC)."),
        ({"passcode": "fake\r\nheader"}, "Enter a valid CleverTap account ID and passcode."),
        ({"event_name": " "}, "Enter a CleverTap event name."),
    ],
)
@time_machine.travel("2024-01-04T12:00:00Z", tick=False)
def test_invalid_configuration_is_rejected_before_credentials_leave_the_process(
    override: dict[str, str],
    message: str,
) -> None:
    with scripted_network([]) as network:
        assert ClevertapSource().validate_credentials(config(**override), 1) == (False, message)
    assert network.requests_log == []


@time_machine.travel("2024-01-04T12:00:00Z", tick=False)
def test_unsupported_notification_event_is_rejected_before_export() -> None:
    result = SourceDriver(ClevertapSource(), config(event_name="Notification Sent")).run("events", [])
    assert str(result.raised) == "CleverTap does not export this notification event. Select another event name."
    assert result.requests == []


@pytest.mark.parametrize(
    ("schema_name", "status", "body", "path", "expected"),
    [
        ("message_reports", 200, {"status": "success", "targets": []}, "/1/targets/list.json", (True, None)),
        ("campaign_reports", 401, {}, "/1/targets/list.json", (False, AUTH_ERROR)),
        (
            "content_blocks",
            403,
            {"status": "fail", "error": "Content Blocks isn't enabled on your account."},
            "/v1/contentBlock/list",
            (False, PERMISSION_ERROR),
        ),
        (
            "campaigns",
            400,
            {"status": "fail", "error": "Invalid date range", "code": 400},
            "/1/targets/list.json",
            (False, REPORT_ERROR),
        ),
        ("catalogs", 200, {"content": [], "page": 0, "totalPages": 0}, "/v2/catalogs", (True, None)),
        ("catalog_products", 401, {}, "/v2/catalogs", (False, CATALOG_ERROR)),
    ],
)
@time_machine.travel("2024-01-04T12:00:00Z", tick=False)
def test_report_tables_probe_a_cheap_list_request(
    schema_name: str, status: int, body: dict[str, Any], path: str, expected: tuple[bool, str | None]
) -> None:
    with scripted_network([ScriptedResponse(status=status, json=body)]) as network:
        assert ClevertapSource().validate_credentials(config(), 1, schema_name) == expected
    assert [request.path for request in network.requests_log] == [path]
