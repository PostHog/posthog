import runpy
from typing import Any

import pytest

from django.core.exceptions import ImproperlyConfigured

from posthog.settings import base_variables, data_stores
from posthog.settings.data_stores import password_file_from_env, secret_fingerprint_keys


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


JSON_SERIALIZER = "django_redis.serializers.json.JSONSerializer"
PLAIN_DATA_SERIALIZER = "posthog.caching.plain_data_pickle_serializer.PlainDataPickleSerializer"
SIGNED_SERIALIZER = "posthog.caching.signed_pickle_serializer.SignedPickleSerializer"
JSON_ALIASES = {
    "warehouse_source_catalog",
    "workflows_email_infrastructure_health",
    "distinct_id_usage_report",
    "data_deletion_stats",
    "vercel_installation_tokens",
}
PLAIN_DATA_ALIASES = {"provisioning", "provisioning_memo"}
SEPARATE_LITERAL_ALIASES = {"flags_dedicated", "ai_gateway_dedicated", "tasks_dedicated", "query_cache"}
NEW_KEY = "n" * 32
OLD_KEY = "o" * 32


def _non_test_settings(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> dict[str, Any]:
    monkeypatch.setattr(base_variables, "TEST", False)
    for name in ("CACHE_SIGNING_KEYS", "CACHE_REQUIRE_SIGNED_OBJECTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://primary/")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return runpy.run_path(data_stores.__file__)


def test_requiring_signed_objects_without_keys_fails_settings_load(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ImproperlyConfigured):
        _non_test_settings(monkeypatch, {"CACHE_REQUIRE_SIGNED_OBJECTS": "true"})


@pytest.mark.parametrize("keys", ["short-key", f"{NEW_KEY},"], ids=["short", "stray_comma"])
def test_a_short_or_empty_signing_key_fails_settings_load(monkeypatch: pytest.MonkeyPatch, keys: str) -> None:
    with pytest.raises(ImproperlyConfigured):
        _non_test_settings(monkeypatch, {"CACHE_SIGNING_KEYS": keys})


def test_every_pickle_cache_alias_signs_and_every_alias_treats_a_refused_value_as_a_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = _non_test_settings(
        monkeypatch,
        {
            "CACHE_SIGNING_KEYS": f"{NEW_KEY},{OLD_KEY}",
            "CACHE_REQUIRE_SIGNED_OBJECTS": "true",
            "FLAGS_REDIS_URL": "redis://flags/",
            "AI_GATEWAY_REDIS_URL": "redis://ai-gateway/",
            "TASKS_REDIS_URL": "redis://tasks/",
            "QUERY_CACHE_REDIS_CLUSTER_URL": "redis://query-cache/",
        },
    )
    caches = loaded["CACHES"]
    serializers = {alias: config["OPTIONS"]["SERIALIZER"] for alias, config in caches.items()}
    client_classes = {config["OPTIONS"]["CLIENT_CLASS"] for config in caches.values()}

    assert loaded["CACHE_SIGNING_KEYS"] == [NEW_KEY, OLD_KEY]
    assert SEPARATE_LITERAL_ALIASES <= set(caches)
    assert {alias for alias, serializer in serializers.items() if serializer == JSON_SERIALIZER} == JSON_ALIASES
    assert {alias for alias, serializer in serializers.items() if serializer == PLAIN_DATA_SERIALIZER} == (
        PLAIN_DATA_ALIASES
    )
    assert {alias for alias, serializer in serializers.items() if serializer == SIGNED_SERIALIZER} == (
        set(caches) - JSON_ALIASES - PLAIN_DATA_ALIASES
    )
    assert client_classes == {"posthog.caching.refused_value_client.RefusedValueAsMissClient"}


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", []),
        ("   ", []),
        (",new", ["new"]),
        ("new, ,old", ["new", "old"]),
    ],
)
def test_blank_fingerprint_key_entries_are_dropped(raw, expected):
    assert secret_fingerprint_keys(raw) == expected
