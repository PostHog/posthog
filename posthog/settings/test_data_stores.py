import pytest

from posthog.settings.data_stores import password_file_from_env


@pytest.mark.parametrize(
    "env,expected",
    [
        ({}, "/logs-token"),
        ({"CLICKHOUSE_METRICS_CLUSTER_PASSWORD": "static"}, ""),
        ({"CLICKHOUSE_METRICS_CLUSTER_PASSWORD_FILE": "/metrics-token"}, "/metrics-token"),
    ],
)
def test_a_password_file_is_inherited_only_with_the_password(monkeypatch, env, expected):
    monkeypatch.delenv("CLICKHOUSE_METRICS_CLUSTER_PASSWORD", raising=False)
    monkeypatch.delenv("CLICKHOUSE_METRICS_CLUSTER_PASSWORD_FILE", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert password_file_from_env("CLICKHOUSE_METRICS_CLUSTER_PASSWORD_FILE", "/logs-token") == expected
