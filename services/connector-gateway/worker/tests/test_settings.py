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
    )


def test_from_env_defaults() -> None:
    settings = WorkerSettings.from_env({"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_CAPACITY": ""})

    assert (settings.flight_port, settings.http_port, settings.capacity) == (8815, 8001, 4)


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": " , "},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_FLIGHT_PORT": "eighty"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_CAPACITY": "0"},
        {"CONNECTOR_GATEWAY_JWT_SECRETS": "key", "CONNECTOR_GATEWAY_DRAIN_SECONDS": "-1"},
    ],
    ids=["no keys", "blank keys", "port not a number", "no capacity", "negative drain"],
)
def test_from_env_rejects(environ: dict[str, str]) -> None:
    with pytest.raises(SettingsError):
        WorkerSettings.from_env(environ)


def test_repr_hides_the_keys() -> None:
    assert "secret-key" not in repr(WorkerSettings(jwt_keys=["secret-key"]))
