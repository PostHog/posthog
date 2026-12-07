import pytest

from ..settings import SettingsError, WorkerSettings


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
    )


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
    # Draining waits for the slowest action.
    assert settings.drain_seconds == 60


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": " , "},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_FLIGHT_PORT": "eighty"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_CAPACITY": "0"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_DRAIN_SECONDS": "-1"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_ISOLATION": "thread"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_FORKSERVERS": "0"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_LOAD_SOURCES": "maybe"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_CHILD_OPEN_FILES": "0"},
    ],
    ids=[
        "no keys",
        "blank keys",
        "port not a number",
        "no capacity",
        "negative drain",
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
    assert "secret-key" not in repr(WorkerSettings(jwt_keys=["secret-key"]))
