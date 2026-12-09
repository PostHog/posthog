import json
import uuid
import datetime as dt

import pytest
from unittest.mock import patch

import requests
import requests_mock

from products.managed_warehouse.backend.temporal import gigahog_client as client_module
from products.managed_warehouse.backend.temporal.gigahog_client import (
    GigahogClient,
    GigahogColumn,
    GigahogConfig,
    GigahogError,
    GigahogFile,
    GigahogTable,
    GigahogTokenError,
)


@pytest.mark.parametrize("api_direct", [False, True])
@pytest.mark.parametrize("oauth_direct", [False, True])
@pytest.mark.parametrize(
    ("requests_ca", "curl_ca", "expected_verify"),
    [("", "", True), ("requests.pem", "curl.pem", "requests.pem"), ("", "curl.pem", "curl.pem")],
)
def test_gigahog_proxy_routing(monkeypatch, api_direct, oauth_direct, requests_ca, curl_ca, expected_verify):
    proxy = "http://proxy.example.test:8080"
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    config = GigahogConfig(
        url="https://api.example.test",
        catalog="imports",
        data_path="s3://test-bucket/imports/",
        token_url="https://auth.example.test/oauth/token",
        client_id=f"writer-{api_direct}-{oauth_direct}-{requests_ca}-{curl_ca}",
        client_secret="test-secret",
        api_direct=api_direct,
        oauth_direct=oauth_direct,
    )
    calls = []

    def send(_adapter, request, *, proxies, verify, **kwargs):
        calls.append((request.url, proxies.get("https"), verify))
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        if request.url == config.token_url:
            payload = {
                "access_token": "test-token",
                "expires_in": 3600,
                "storage": {
                    "access_key_id": "test-key",
                    "secret_access_key": "test-key-secret",
                    "session_token": "test-session",
                    "expiration": (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).isoformat(),
                },
            }
        else:
            assert request.headers["Authorization"] == "Bearer test-token"
            payload = {"name": "team_42"}
            if api_direct:
                response.status_code = 307
                response.headers["Location"] = "https://redirect.example.test/"
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setenv("REQUESTS_CA_BUNDLE", requests_ca)
    monkeypatch.setenv("CURL_CA_BUNDLE", curl_ca)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)

    with GigahogClient(config, team_id=42) as client:
        if api_direct:
            with pytest.raises(GigahogError) as exc:
                client.namespace("team_42")
            assert exc.value.status_code == 307
        else:
            assert client.namespace("team_42").name == "team_42"

    assert calls == [
        (config.token_url, None if oauth_direct else proxy, expected_verify),
        (
            f"{config.url}/v1/catalogs/imports/namespaces/team_42",
            None if api_direct else proxy,
            True if api_direct else expected_verify,
        ),
    ]


@pytest.mark.parametrize(
    "token_url, expected_status",
    [
        ("http://auth.example.test/oauth/token", 0),
        ("https://", 0),
        ("https://[::1/oauth/token", 0),
        ("https://auth.example.test:invalid/oauth/token", 0),
        ("https://auth.example.test:0/oauth/token", 0),
        ("https://auth.example.test/oauth/token", 307),
    ],
)
def test_direct_oauth_rejects_invalid_urls_and_redirects(monkeypatch, token_url, expected_status):
    config = GigahogConfig(
        url="https://api.example.test",
        catalog="imports",
        data_path="s3://test-bucket/imports/",
        token_url=token_url,
        client_id="writer-redirect-test",
        client_secret="test-secret",
        oauth_direct=True,
    )
    calls = []

    def send(_adapter, request, **kwargs):
        calls.append(request.url)
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 307
        response.headers["Location"] = "https://redirect.example.test/"
        response._content = b""
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(GigahogTokenError) as exc:
        with GigahogClient(config, team_id=42) as client:
            client.storage_session()

    assert exc.value.status_code == expected_status
    if expected_status == 0:
        assert exc.value.code == "invalid_token_url"
    assert calls == ([token_url] if expected_status == 307 else [])


def test_table_creation_calls_send_the_wire_shapes_and_read_the_receipt() -> None:
    config = GigahogConfig(
        url="https://api.example.test",
        catalog="imports",
        data_path="s3://test-bucket/imports/",
        token_url="https://auth.example.test/oauth/token",
        client_id="writer-creation-test",
        client_secret="test-secret",
    )
    operation = uuid.uuid4()
    table_uuid = uuid.uuid4()
    base = f"https://api.example.test/v1/catalogs/imports/table-creations/{operation}"

    def receipt(state: str, **extra: object) -> dict[str, object]:
        return {
            "operation_id": str(operation),
            "table_uuid": str(table_uuid),
            "write_path": "s3://test-bucket/imports/org_id=o/team_id=42/t/",
            "state": state,
            **extra,
        }

    table = GigahogTable(
        namespace="team_42",
        name="charges",
        table_uuid=uuid.uuid4(),
        read_snapshot_id=7,
        columns=(GigahogColumn(name="id", type="string"),),
    )
    files = [
        GigahogFile(
            path="s3://test-bucket/imports/org_id=o/team_id=42/t/a.parquet",
            record_count=2,
            file_size_bytes=10,
            footer_size=3,
        )
    ]
    with requests_mock.Mocker() as mocker, patch.dict(client_module._team_credentials, clear=True):
        mocker.post(
            config.token_url,
            json={
                "access_token": "test-token",
                "expires_in": 3600,
                "storage": {
                    "access_key_id": "k",
                    "secret_access_key": "s",
                    "session_token": "t",
                    "expiration": (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).isoformat(),
                },
            },
        )
        mocker.put(base, json=receipt("prepared"))
        mocker.post(f"{base}/commit", json=receipt("committed", snapshot_id=12))
        mocker.post(f"{base}/abort", json=receipt("rejected", reason="client_abort"))
        with GigahogClient(config, team_id=42) as client:
            prepared = client.prepare_table_replacement(table, table.columns, operation_id=operation, message="m")
            published = client.publish_table_creation(operation, files)
            aborted = client.abort_table_creation(operation)

    prepare_request, publish_request, abort_request = mocker.request_history[1:]
    assert (prepare_request.method, prepare_request.json()) == (
        "PUT",
        {
            "namespace": "team_42",
            "name": "charges",
            "columns": [{"name": "id", "type": "string", "nullable": True}],
            "replacement": {"expected_table_uuid": str(table.table_uuid), "read_snapshot": 7},
            "message": "m",
        },
    )
    assert (publish_request.method, publish_request.json()) == (
        "POST",
        {"files": [{"path": files[0].path, "record_count": 2, "file_size_bytes": 10, "footer_size": 3}]},
    )
    assert (abort_request.method, abort_request.body) == ("POST", None)
    assert (prepared.state, prepared.write_path, prepared.snapshot_id) == (
        "prepared",
        "s3://test-bucket/imports/org_id=o/team_id=42/t/",
        None,
    )
    assert (published.state, published.snapshot_id, published.table_uuid) == ("committed", 12, table_uuid)
    assert (aborted.state, aborted.reason) == ("rejected", "client_abort")


def test_token_exchange_reads_projected_actor_token_file(tmp_path):
    actor_file = tmp_path / "actor-token"
    actor_file.write_text("oidc-jwt-token\n", encoding="utf-8")
    config = GigahogConfig(
        url="https://api.example.test",
        catalog="imports-dev",
        data_path="s3://test-bucket/imports/",
        token_url="https://auth.example.test/oauth/token",
        actor_token_file=str(actor_file),
        lease_id="11111111-1111-1111-1111-111111111111",
    )
    with requests_mock.Mocker() as mocker, patch.dict(client_module._team_credentials, clear=True):
        mocker.post(
            config.token_url,
            json={
                "access_token": "lease-scoped-token",
                "expires_in": 900,
                "storage": {
                    "access_key_id": "k",
                    "secret_access_key": "s",
                    "session_token": "t",
                    "expiration": (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).isoformat(),
                },
            },
        )
        mocker.get(
            "https://api.example.test/v1/catalogs/imports-dev/namespaces/team_42",
            json={"name": "team_42"},
        )
        with GigahogClient(config, team_id=42) as client:
            client.namespace("team_42")

    token_request = mocker.request_history[0]
    assert token_request.text is not None
    assert f"grant_type={client_module.GRANT_TYPE_TOKEN_EXCHANGE.replace(':', '%3A')}" in token_request.text
    assert "subject_token=11111111-1111-1111-1111-111111111111" in token_request.text
    assert "actor_token=oidc-jwt-token" in token_request.text
    assert "client_id=" not in token_request.text
    assert "client_secret=" not in token_request.text


def test_token_exchange_missing_actor_token_raises_non_retryable(tmp_path):
    missing_file = tmp_path / "missing-token"
    config = GigahogConfig(
        url="https://api.example.test",
        catalog="imports-dev",
        data_path="s3://test-bucket/imports/",
        token_url="https://auth.example.test/oauth/token",
        actor_token_file=str(missing_file),
        lease_id="11111111-1111-1111-1111-111111111111",
    )
    with patch.dict(client_module._team_credentials, clear=True):
        with GigahogClient(config, team_id=42) as client:
            with pytest.raises(GigahogTokenError) as exc_info:
                client.storage_session()
    assert exc_info.value.code == "missing_actor_token"
    assert exc_info.value.retryable is False


def test_lease_expired_token_error_classification():
    from products.managed_warehouse.backend.temporal.gigahog_register_data_imports import _gigahog_application_error

    expired = GigahogTokenError(400, "invalid_grant", "the import lease has expired")
    assert expired.is_lease_expired is True
    assert expired.retryable is True
    app_err = _gigahog_application_error(expired)
    assert app_err.type == "GigahogLeaseExpired"
    assert app_err.non_retryable is True

    revoked = GigahogTokenError(400, "invalid_grant", "the import lease cannot be redeemed")
    assert revoked.is_lease_expired is False
    assert revoked.retryable is False
    revoked_err = _gigahog_application_error(revoked)
    assert revoked_err.type != "GigahogLeaseExpired"
    assert revoked_err.non_retryable is True


def test_credential_cache_pruning_bounds_entries():
    with patch.dict(client_module._team_credentials, clear=True):
        for i in range(client_module._MAX_CACHED_TEAM_CREDENTIALS + 10):
            client_module._team_credentials[("https://auth", "lease:x", i)] = client_module._TeamCredentials(
                access_token="t",
                storage=client_module.GigahogStorageSession(
                    access_key_id="k", secret_access_key="s", session_token="st", region="us-east-1"
                ),
                expires_at_monotonic=float(i),
                renew_at_monotonic=float(i),
            )
        client_module._prune_expired_credentials(now_monotonic=1000.0)
        assert len(client_module._team_credentials) <= client_module._MAX_CACHED_TEAM_CREDENTIALS
