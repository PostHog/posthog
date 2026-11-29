from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import time_machine
from unittest.mock import patch

import requests_mock
from requests.exceptions import HTTPError

from products.warehouse_sources.sources.qdrant._config import QdrantSourceConfig
from products.warehouse_sources.sources.qdrant.qdrant import QdrantResumeConfig, validate_credentials
from products.warehouse_sources.sources.qdrant.source import QdrantSource
from products.warehouse_sources.sources.sdk import RESTClientRetryableError
from products.warehouse_sources.sources.sdk.testing import (
    DriveResult,
    Script,
    ScriptedResponse,
    SourceDriver,
    error_message_matches,
)

ACCOUNT_ID = "00000000-0000-4000-8000-000000000001"
ACCOUNTS_URL = "https://api.cloud.qdrant.io/api/account/v1/accounts"
CLUSTERS_URL = f"https://api.cloud.qdrant.io/api/cluster/v1/accounts/{ACCOUNT_ID}/clusters"
PROVIDERS_PATH = f"/api/platform/v1/accounts/{ACCOUNT_ID}/cloud-providers"
METERINGS_PATH = f"/api/metering/v1/accounts/{ACCOUNT_ID}/meterings"
PACKAGES_PATH = f"/api/booking/v1/accounts/{ACCOUNT_ID}/packages"
HYBRID_ENV = "00000000-0000-4000-8000-0000000000e1"
CLUSTER_A = "00000000-0000-4000-8000-00000000000a"
CLUSTER_B = "00000000-0000-4000-8000-00000000000b"
CLUSTER_C = "00000000-0000-4000-8000-00000000000c"
MONITORING_PATH = f"/api/monitoring/v1/accounts/{ACCOUNT_ID}/cluster"
ALERT = {
    "id": "00000000-0000-4000-8000-0000000000a1",
    "type": "CLUSTER_ALERT_TYPE_DISK_OVERUTILIZED",
    "severity": "CLUSTER_ALERT_SEVERITY_WARNING",
    "title": "Disk usage is high",
    "lastFiringAt": "2026-10-30T08:15:00Z",
    "state": "CLUSTER_ALERT_STATE_FIRING",
}


@pytest.fixture
def config() -> QdrantSourceConfig:
    return QdrantSourceConfig(api_key="fake-management-key", account_id=ACCOUNT_ID)


def drive(config: QdrantSourceConfig, schema_name: str, script: Script, **inputs: Any) -> DriveResult:
    return SourceDriver(QdrantSource(), config).run(schema_name, script, **inputs)


@pytest.mark.parametrize("resume", [None, QdrantResumeConfig(cursor="saved-token")])
@pytest.mark.parametrize("body", [{"items": []}, {}, {"items": [], "nextPageToken": ""}])
def test_resume_and_empty_terminal_page(
    config: QdrantSourceConfig, resume: QdrantResumeConfig | None, body: dict[str, Any]
) -> None:
    result = drive(config, "clusters", [ScriptedResponse(json=body)], resume_state=resume)

    assert result.raised is None
    assert result.rows == []
    assert len(result.requests) == 1
    assert result.paths == [urlsplit(CLUSTERS_URL).path]
    assert result.params("pageSize") == ["100"]
    assert result.params("pageToken") == (["saved-token"] if resume else [None])
    assert result.saved_states == []


def test_empty_page_with_cursor_continues(config: QdrantSourceConfig) -> None:
    result = drive(
        config,
        "clusters",
        [
            ScriptedResponse(json={"items": [], "nextPageToken": "next"}),
            ScriptedResponse(json={"items": [{"id": "last"}]}),
        ],
    )

    assert result.items == [[{"id": "last"}]]
    assert len(result.requests) == 2
    assert result.saved_states == [QdrantResumeConfig(cursor="next")]


def test_repeated_cursor_fails(config: QdrantSourceConfig) -> None:
    result = drive(
        config,
        "clusters",
        [ScriptedResponse(json={"items": [{"id": "first"}], "nextPageToken": "repeated"})],
        resume_state=QdrantResumeConfig(cursor="repeated"),
    )

    assert isinstance(result.raised, ValueError)
    assert "pagination is not advancing" in str(result.raised)
    assert len(result.requests) == 1


@pytest.mark.parametrize(
    "schema_name,url,paginated",
    [
        (None, ACCOUNTS_URL, False),
        ("clusters", CLUSTERS_URL, True),
        ("backups", f"https://api.cloud.qdrant.io/api/cluster/backup/v1/accounts/{ACCOUNT_ID}/backups", True),
        (
            "backup_schedules",
            f"https://api.cloud.qdrant.io/api/cluster/backup/v1/accounts/{ACCOUNT_ID}/backup_schedules",
            True,
        ),
        (
            "backup_restores",
            f"https://api.cloud.qdrant.io/api/cluster/backup/v1/accounts/{ACCOUNT_ID}/backup_restores",
            True,
        ),
        ("cloud_providers", f"https://api.cloud.qdrant.io{PROVIDERS_PATH}", False),
        ("cloud_provider_regions", f"https://api.cloud.qdrant.io{PROVIDERS_PATH}", False),
        ("metering_entries", f"https://api.cloud.qdrant.io{METERINGS_PATH}", False),
        ("cluster_usage_metrics", CLUSTERS_URL, True),
        ("cluster_inference_metrics", CLUSTERS_URL, True),
        ("cluster_alerts", CLUSTERS_URL, True),
        ("packages", f"https://api.cloud.qdrant.io{PROVIDERS_PATH}", False),
        ("account_members", f"https://api.cloud.qdrant.io/api/account/v1/accounts/{ACCOUNT_ID}/members", False),
        ("invoices", f"https://api.cloud.qdrant.io/api/billing/v1/accounts/{ACCOUNT_ID}/invoices", False),
    ],
)
def test_credentials_make_one_probe(
    config: QdrantSourceConfig, schema_name: str | None, url: str, paginated: bool
) -> None:
    with requests_mock.Mocker() as http:
        body: dict[str, Any] = {"items": [{"id": ACCOUNT_ID}]} if schema_name is None else {"items": []}
        http.get(url, json=body)
        assert validate_credentials(config, schema_name) == (True, None)
        assert http.call_count == 1
        request = http.request_history[0]
        assert request.headers["Authorization"] == "apikey fake-management-key"
        assert parse_qs(urlsplit(request.url).query) == ({"pageSize": ["1"]} if paginated else {})


@pytest.mark.parametrize(
    "schema_name,script,expected_paths,expected_rows",
    [
        (
            "cloud_provider_regions",
            [
                ScriptedResponse(json={"items": [{"id": "aws"}, {"id": "hybrid"}]}),
                ScriptedResponse(json={"items": [{"id": "us-west-1", "provider": "aws"}]}),
                ScriptedResponse(status=403, json={"code": 7, "message": "permission denied"}),
            ],
            [PROVIDERS_PATH, f"{PROVIDERS_PATH}/aws/regions", f"{PROVIDERS_PATH}/hybrid/regions"],
            [{"id": "us-west-1", "provider": "aws", "cloud_provider_id": "aws"}],
        ),
        (
            "metering_entries",
            [
                ScriptedResponse(json={"items": [{"year": 2026, "month": 9}, {"year": 2026, "month": 10}]}),
                ScriptedResponse(json={"items": [{"billableEntityId": "booking-1", "amountMillicents": "10"}]}),
                ScriptedResponse(json={"items": []}),
            ],
            [METERINGS_PATH, f"{METERINGS_PATH}/2026/9", f"{METERINGS_PATH}/2026/10"],
            [{"billableEntityId": "booking-1", "amountMillicents": "10"}],
        ),
        (
            "cluster_alerts",
            [
                ScriptedResponse(json={"items": [{"id": CLUSTER_A}, {"id": CLUSTER_B}, {"id": CLUSTER_C}]}),
                ScriptedResponse(json={"alerts": [ALERT, {**ALERT, "state": "CLUSTER_ALERT_STATE_RESOLVED"}]}),
                ScriptedResponse(status=404, json={"code": 5, "message": "cluster not found"}),
                ScriptedResponse(json={}),
            ],
            [
                urlsplit(CLUSTERS_URL).path,
                f"{MONITORING_PATH}/{CLUSTER_A}/alerts",
                f"{MONITORING_PATH}/{CLUSTER_B}/alerts",
                f"{MONITORING_PATH}/{CLUSTER_C}/alerts",
            ],
            [
                {**ALERT, "cluster_id": CLUSTER_A},
                {**ALERT, "state": "CLUSTER_ALERT_STATE_RESOLVED", "cluster_id": CLUSTER_A},
            ],
        ),
    ],
)
def test_fanout_binds_parent_rows_into_child_paths(
    config: QdrantSourceConfig,
    schema_name: str,
    script: Script,
    expected_paths: list[str],
    expected_rows: list[dict[str, Any]],
) -> None:
    result = drive(config, schema_name, script)

    assert result.raised is None
    assert result.paths == expected_paths
    assert result.rows == expected_rows


@time_machine.travel("2026-10-31T12:00:00Z", tick=False)
@pytest.mark.parametrize(
    "inputs,expected_since",
    [
        ({}, "2026-10-24T12:00:00Z"),
        (
            {"incremental_field": "timestamp", "db_incremental_field_last_value": "2026-10-31T10:00:00Z"},
            "2026-10-31T09:00:00Z",
        ),
        (
            {"incremental_field": "timestamp", "db_incremental_field_last_value": "2026-01-01T00:00:00Z"},
            "2026-10-24T12:00:00Z",
        ),
    ],
)
def test_cluster_usage_metrics_explode_per_cluster(
    config: QdrantSourceConfig, inputs: dict[str, Any], expected_since: str
) -> None:
    point = {"timestamp": "2026-10-31T11:00:00Z", "value": 0.5}
    result = drive(
        config,
        "cluster_usage_metrics",
        [
            ScriptedResponse(json={"items": [{"id": CLUSTER_A}, {"id": CLUSTER_B}]}),
            ScriptedResponse(json={"cpu": [point], "rps": [], "nodes": [{"nodeId": "node-0", "ram": [point]}]}),
            ScriptedResponse(status=404, json={"code": 5, "message": "cluster not found"}),
        ],
        **inputs,
    )

    assert result.raised is None
    assert result.paths == [
        urlsplit(CLUSTERS_URL).path,
        f"/api/monitoring/v1/accounts/{ACCOUNT_ID}/cluster/{CLUSTER_A}/usage-metrics",
        f"/api/monitoring/v1/accounts/{ACCOUNT_ID}/cluster/{CLUSTER_B}/usage-metrics",
    ]
    assert result.params("since") == [None, expected_since, expected_since]
    assert result.params("until") == [None, "2026-10-31T12:00:00Z", "2026-10-31T12:00:00Z"]
    assert result.response is not None and result.response.supports_resume is False
    assert result.rows == [
        {"cluster_id": CLUSTER_A, "node_id": "", "metric": "cpu", **point},
        {"cluster_id": CLUSTER_A, "node_id": "node-0", "metric": "ram", **point},
    ]


def test_packages_fan_out_over_every_provider_region(config: QdrantSourceConfig) -> None:
    result = drive(
        config,
        "packages",
        [
            ScriptedResponse(json={"items": [{"id": "aws"}, {"id": "hybrid"}]}),
            ScriptedResponse(json={"items": [{"id": "us-east-1", "provider": "aws"}]}),
            ScriptedResponse(json={"items": [{"id": "pkg-1", "name": "small"}]}),
            ScriptedResponse(json={"items": [{"id": HYBRID_ENV, "provider": "openshift"}]}),
            ScriptedResponse(json={"items": [{"id": "pkg-1", "name": "small"}]}),
        ],
    )

    assert result.raised is None
    assert result.paths == [
        PROVIDERS_PATH,
        f"{PROVIDERS_PATH}/aws/regions",
        PACKAGES_PATH,
        f"{PROVIDERS_PATH}/hybrid/regions",
        PACKAGES_PATH,
    ]
    package_queries = [query for query, path in zip(result.queries, result.paths) if path == PACKAGES_PATH]
    statuses = ("PACKAGE_STATUS_ACTIVE", "PACKAGE_STATUS_DEACTIVATED")
    assert package_queries == [
        {"cloudProviderId": ("aws",), "cloudProviderRegionId": ("us-east-1",), "statuses": statuses},
        {"cloudProviderId": ("hybrid",), "cloudProviderRegionId": (HYBRID_ENV,), "statuses": statuses},
    ]
    assert result.rows == [
        {"id": "pkg-1", "name": "small", "cloud_provider_id": "aws", "cloud_provider_region_id": "us-east-1"},
        {"id": "pkg-1", "name": "small", "cloud_provider_id": "hybrid", "cloud_provider_region_id": HYBRID_ENV},
    ]


@time_machine.travel("2026-10-31T12:00:00Z", tick=False)
@pytest.mark.parametrize(
    "inputs,expected_since",
    [
        ({}, "2026-10-24T00:00:00Z"),
        (
            {"incremental_field": "timestamp", "db_incremental_field_last_value": "2026-10-31T00:00:00Z"},
            "2026-10-31T00:00:00Z",
        ),
    ],
)
def test_cluster_inference_metrics_explode_per_model(
    config: QdrantSourceConfig, inputs: dict[str, Any], expected_since: str
) -> None:
    point = {"timestamp": "2026-10-31T00:00:00Z", "value": 1200}
    result = drive(
        config,
        "cluster_inference_metrics",
        [
            ScriptedResponse(json={"items": [{"id": CLUSTER_A}, {"id": CLUSTER_B}]}),
            ScriptedResponse(json={"models": [{"inferenceModelId": "model-1", "values": [point]}]}),
            ScriptedResponse(json={}),
        ],
        **inputs,
    )

    assert result.raised is None
    assert result.params("since") == [None, expected_since, expected_since]
    assert result.params("interval") == [None, "INFERENCE_METRICS_INTERVAL_DAY", "INFERENCE_METRICS_INTERVAL_DAY"]
    assert result.rows == [{"cluster_id": CLUSTER_A, "inference_model_id": "model-1", **point}]


def test_account_members_flatten_user(config: QdrantSourceConfig) -> None:
    user = {"id": "user-1", "email": "member@example.com", "createdAt": "2026-01-01T00:00:00Z"}
    result = drive(
        config,
        "account_members",
        [ScriptedResponse(json={"items": [{"accountMember": user, "isOwner": True}, {"accountMember": user}]})],
    )

    assert result.raised is None
    assert result.rows == [{**user, "isOwner": True}, {**user, "isOwner": False}]


@pytest.mark.parametrize("body", [{"items": []}, {"items": [{"id": "another-account"}]}])
def test_credentials_reject_unavailable_account(config: QdrantSourceConfig, body: dict[str, Any]) -> None:
    with requests_mock.Mocker() as http:
        http.get(ACCOUNTS_URL, json=body)
        valid, message = validate_credentials(config)
        assert not valid
        assert message is not None and "cannot access this account" in message


@pytest.mark.parametrize(
    "field,value,message",
    [
        ("account_id", "../another-account", "valid Qdrant account ID"),
        ("account_id", "https://example.com", "valid Qdrant account ID"),
        ("api_key", "", "Cloud Management Key"),
        ("api_key", "fake\r\nkey", "Cloud Management Key"),
        ("api_key", "fake\u200bkey", "Cloud Management Key"),
    ],
)
def test_invalid_credentials_do_not_send_requests(
    config: QdrantSourceConfig, field: str, value: str, message: str
) -> None:
    setattr(config, field, value)
    with requests_mock.Mocker() as http:
        valid, error = validate_credentials(config)
        assert not valid
        assert error is not None and message in error
        assert not http.called


@pytest.mark.parametrize("status,expected", [(401, "Cloud Management Key"), (403, "permission"), (404, "account ID")])
def test_credentials_map_http_errors(config: QdrantSourceConfig, status: int, expected: str) -> None:
    with requests_mock.Mocker() as http:
        http.get(ACCOUNTS_URL, status_code=status, json={"code": status, "message": "authentication failed"})
        valid, message = validate_credentials(config)
        assert not valid
        assert message is not None and expected in message
        assert http.call_count == 1


@pytest.mark.parametrize("status", [400, 401, 403])
def test_sync_http_errors_are_not_retried(config: QdrantSourceConfig, status: int) -> None:
    result = drive(
        config,
        "clusters",
        [ScriptedResponse(status=status, json={"code": status, "message": "authentication failed"})],
    )

    assert isinstance(result.raised, HTTPError)
    assert len(result.requests) == 1
    assert error_message_matches(str(result.raised), QdrantSource().get_non_retryable_errors()) == (
        status in (401, 403)
    )


@pytest.mark.parametrize("status", [429, 500])
def test_transient_probe_errors_remain_retryable(config: QdrantSourceConfig, status: int) -> None:
    with (
        requests_mock.Mocker() as http,
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.rest_client.RESTClient._send_request.retry.sleep"
        ),
    ):
        http.get(ACCOUNTS_URL, status_code=status, json={"code": status}, headers={"Retry-After": "0"})
        with pytest.raises(RESTClientRetryableError):
            validate_credentials(config)
        assert http.call_count > 1


def test_other_probe_error_propagates(config: QdrantSourceConfig) -> None:
    with requests_mock.Mocker() as http:
        http.get(ACCOUNTS_URL, status_code=400, json={"code": 400})
        with pytest.raises(HTTPError):
            validate_credentials(config)


def test_invalid_sync_settings_fail_before_request(config: QdrantSourceConfig) -> None:
    unknown_table = drive(config, "unknown", [])
    assert isinstance(unknown_table.raised, ValueError)
    assert "Unknown Qdrant table" in str(unknown_table.raised)
    assert unknown_table.requests == []

    config.account_id = "../account"
    bad_account = drive(config, "clusters", [])
    assert isinstance(bad_account.raised, ValueError)
    assert "valid Qdrant account ID" in str(bad_account.raised)
    assert bad_account.requests == []
