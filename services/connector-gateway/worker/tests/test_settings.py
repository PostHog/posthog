import pytest

from ..settings import SettingsError, WorkerSettings

TLS_ENV = {
    "CONNECTOR_GATEWAY_JWT_SECRETS": "key",
    "CONNECTOR_GATEWAY_TLS_CERT_FILE": "/tls/tls.crt",
    "CONNECTOR_GATEWAY_TLS_KEY_FILE": "/tls/tls.key",
}


def test_from_env_reads_every_setting() -> None:
    settings = WorkerSettings.from_env(
        {
            "CONNECTOR_GATEWAY_FLIGHT_HOST": "127.0.0.1",
            "CONNECTOR_GATEWAY_FLIGHT_PORT": "9000",
            "CONNECTOR_GATEWAY_HTTP_HOST": "127.0.0.2",
            "CONNECTOR_GATEWAY_HTTP_PORT": "9001",
            "CONNECTOR_GATEWAY_CAPACITY": "8",
            "CONNECTOR_GATEWAY_DRAIN_SECONDS": "12.5",
            "CONNECTOR_GATEWAY_JWT_SECRETS": " new-key , old-key ,",
            "CONNECTOR_GATEWAY_TLS_CERT_FILE": "/tls/tls.crt",
            "CONNECTOR_GATEWAY_TLS_KEY_FILE": "/tls/tls.key",
            "CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE": "/tls/ca.crt",
        }
    )

    assert settings == WorkerSettings(
        flight_host="127.0.0.1",
        flight_port=9000,
        http_host="127.0.0.2",
        http_port=9001,
        capacity=8,
        drain_seconds=12.5,
        jwt_keys=["new-key", "old-key"],
        tls_cert_file="/tls/tls.crt",
        tls_key_file="/tls/tls.key",
        tls_client_ca_file="/tls/ca.crt",
    )
    assert settings.tls_enabled


def test_from_env_defaults() -> None:
    settings = WorkerSettings.from_env({**TLS_ENV, "CONNECTOR_GATEWAY_CAPACITY": ""})

    assert (settings.flight_port, settings.http_port, settings.capacity) == (8815, 8001, 4)


@pytest.mark.parametrize("debug", ["1", "true", "YES"])
def test_insecure_dev_flag_allows_plaintext_with_debug(debug: str) -> None:
    settings = WorkerSettings.from_env(
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_INSECURE_DEV": "1", "DEBUG": debug}
    )

    assert settings.insecure_dev
    assert not settings.tls_enabled


@pytest.mark.parametrize(
    "environ",
    [
        {**TLS_ENV, "CONNECTOR_GATEWAY_JWT_SECRETS": ""},
        {**TLS_ENV, "CONNECTOR_GATEWAY_JWT_SECRETS": " , "},
        {**TLS_ENV, "CONNECTOR_GATEWAY_FLIGHT_PORT": "eighty"},
        {**TLS_ENV, "CONNECTOR_GATEWAY_CAPACITY": "0"},
        {**TLS_ENV, "CONNECTOR_GATEWAY_DRAIN_SECONDS": "-1"},
        {**TLS_ENV, "CONNECTOR_GATEWAY_DRAIN_SECONDS": "inf"},
        {**TLS_ENV, "CONNECTOR_GATEWAY_DRAIN_SECONDS": "nan"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_INSECURE_DEV": "1"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_INSECURE_DEV": "1", "DEBUG": "0"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_TLS_CERT_FILE": "/tls/tls.crt"},
        {
            "CONNECTOR_GATEWAY_JWT_SECRETS": "key",
            "CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE": "/tls/ca.crt",
            "CONNECTOR_GATEWAY_INSECURE_DEV": "1",
            "DEBUG": "1",
        },
    ],
    ids=[
        "no keys",
        "blank keys",
        "port not a number",
        "no capacity",
        "negative drain",
        "infinite drain",
        "drain not a number",
        "no tls",
        "insecure dev without debug",
        "insecure dev with debug off",
        "certificate without key",
        "client ca without certificate",
    ],
)
def test_from_env_rejects(environ: dict[str, str]) -> None:
    with pytest.raises(SettingsError):
        WorkerSettings.from_env(environ)


def test_repr_hides_the_keys() -> None:
    assert "secret-key" not in repr(WorkerSettings.from_env({**TLS_ENV, "CONNECTOR_GATEWAY_JWT_SECRETS": "secret-key"}))
