import pytest

from products.warehouse_sources.backend.facade.connector_gateway import ACTIONS

from ..settings import DEFAULT_DRAIN_SECONDS, DRAIN_MARGIN_SECONDS, SettingsError, WorkerSettings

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
            "CONNECTOR_GATEWAY_ISOLATION": "inline",
            "CONNECTOR_GATEWAY_FORKSERVERS": "3",
            "CONNECTOR_GATEWAY_LOAD_SOURCES": "false",
            "CONNECTOR_GATEWAY_WARMUPS": "http, ,postgres",
            "CONNECTOR_GATEWAY_CHILD_MEMORY_HEADROOM_MB": "512",
            "CONNECTOR_GATEWAY_CHILD_OPEN_FILES": "128",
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
        isolation="inline",
        forkservers=3,
        load_sources=False,
        warmups=("http", "postgres"),
        child_memory_headroom_mb=512,
        child_open_files=128,
        tls_cert_file="/tls/tls.crt",
        tls_key_file="/tls/tls.key",
        tls_client_ca_file="/tls/ca.crt",
    )
    assert settings.tls_enabled


@pytest.mark.parametrize(
    "warmups, expected",
    [(None, ("http", "postgres")), ("", ())],
    ids=["unset is the default", "empty is none"],
)
def test_from_env_defaults(warmups: str | None, expected: tuple[str, ...]) -> None:
    environ = {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_CAPACITY": ""}
    if warmups is not None:
        environ["CONNECTOR_GATEWAY_WARMUPS"] = warmups

    settings = WorkerSettings.from_env(environ)

    assert (settings.flight_port, settings.http_port, settings.capacity) == (8815, 8001, 4)
    assert (settings.isolation, settings.forkservers, settings.load_sources) == ("forkserver", 1, True)
    assert settings.warmups == expected
    # Plaintext gRPC unless the TLS files are set.
    assert not settings.tls_enabled
    # Draining waits for the longest deadline that any action accepts, plus the margin for the kill and the answer.
    assert settings.drain_seconds == max(spec.max_timeout_seconds for spec in ACTIONS.values()) + DRAIN_MARGIN_SECONDS
    assert settings.drain_seconds == 115


def test_default_drain_covers_the_longest_action_hard_cap() -> None:
    assert DEFAULT_DRAIN_SECONDS > max(spec.max_timeout_seconds for spec in ACTIONS.values())


KEYS_ENV = {"CONNECTOR_GATEWAY_JWT_SECRETS": "key"}
CLIENT_CA_ENV = {"CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE": "/tls/ca.crt"}


@pytest.mark.parametrize(
    "environ, tls_enabled, requires_client_cert",
    [
        (KEYS_ENV, False, False),
        (TLS_ENV, True, False),
        ({**TLS_ENV, **CLIENT_CA_ENV}, True, True),
        # The local-run flag never changes the transport.
        ({**KEYS_ENV, "CONNECTOR_GATEWAY_INSECURE_DEV": "1", "DEBUG": "1"}, False, False),
        ({**TLS_ENV, "CONNECTOR_GATEWAY_INSECURE_DEV": "true", "DEBUG": "YES"}, True, False),
    ],
    ids=["plaintext", "tls", "mutual tls", "insecure dev flag with debug", "insecure dev flag with tls"],
)
def test_transport_follows_the_tls_files(
    environ: dict[str, str], tls_enabled: bool, requires_client_cert: bool
) -> None:
    settings = WorkerSettings.from_env(environ)

    assert settings.tls_enabled is tls_enabled
    assert (settings.tls_client_ca_file is not None) is requires_client_cert


@pytest.mark.parametrize(
    "environ",
    [
        {**TLS_ENV, "CONNECTOR_GATEWAY_JWT_SECRETS": ""},
        {**TLS_ENV, "CONNECTOR_GATEWAY_JWT_SECRETS": " , "},
        {},
        {**TLS_ENV, "CONNECTOR_GATEWAY_FLIGHT_PORT": "eighty"},
        {**TLS_ENV, "CONNECTOR_GATEWAY_CAPACITY": "0"},
        {**TLS_ENV, "CONNECTOR_GATEWAY_DRAIN_SECONDS": "-1"},
        {**TLS_ENV, "CONNECTOR_GATEWAY_DRAIN_SECONDS": "inf"},
        {**TLS_ENV, "CONNECTOR_GATEWAY_DRAIN_SECONDS": "nan"},
        {**KEYS_ENV, "CONNECTOR_GATEWAY_TLS_CERT_FILE": "/tls/tls.crt"},
        {**KEYS_ENV, "CONNECTOR_GATEWAY_TLS_KEY_FILE": "/tls/tls.key"},
        {**KEYS_ENV, **CLIENT_CA_ENV},
        {**KEYS_ENV, "CONNECTOR_GATEWAY_INSECURE_DEV": "1"},
        {**KEYS_ENV, "CONNECTOR_GATEWAY_INSECURE_DEV": "1", "DEBUG": "0"},
        {**KEYS_ENV, "CONNECTOR_GATEWAY_ISOLATION": "thread"},
        {**KEYS_ENV, "CONNECTOR_GATEWAY_FORKSERVERS": "0"},
        {**KEYS_ENV, "CONNECTOR_GATEWAY_LOAD_SOURCES": "maybe"},
        {**KEYS_ENV, "CONNECTOR_GATEWAY_CHILD_OPEN_FILES": "0"},
    ],
    ids=[
        "no keys",
        "blank keys",
        "plaintext without keys",
        "port not a number",
        "no capacity",
        "negative drain",
        "infinite drain",
        "drain not a number",
        "certificate without key",
        "key without certificate",
        "client ca without certificate and key",
        "insecure dev without debug",
        "insecure dev with debug off",
        "unknown isolation",
        "no forkservers",
        "load sources not a boolean",
        "no open files",
    ],
)
def test_from_env_rejects(environ: dict[str, str]) -> None:
    with pytest.raises(SettingsError):
        WorkerSettings.from_env(environ)


def test_repr_hides_the_keys() -> None:
    assert "secret-key" not in repr(WorkerSettings.from_env({**TLS_ENV, "CONNECTOR_GATEWAY_JWT_SECRETS": "secret-key"}))
