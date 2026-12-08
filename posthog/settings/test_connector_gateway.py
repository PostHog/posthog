import os
import sys
import json
import importlib
import subprocess
from pathlib import Path

import pytest
from unittest import mock

from django.conf import settings

from posthog.settings import data_warehouse
from posthog.settings.connector_gateway_env import STORE_DEFAULTS, is_store_variable, set_environment_defaults

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "name,expected",
    [
        ("DATABASE_URL", True),
        ("POSTHOG_POSTGRES_HOST", True),
        ("PGPASSWORD", True),
        ("PGDATABASE", True),
        ("PGHOSTADDR", True),
        ("PGPASSFILE", True),
        ("PGSERVICEFILE", True),
        ("AI_RESEARCH_REPLAY_KEY_TABLE", True),
        ("AI_RESEARCH_V4_KEY_TABLE", True),
        ("POSTHOG_DB_PASSWORD", True),
        ("REDIS_URL", True),
        ("FLAGS_REDIS_URL", True),
        ("KAFKA_HOSTS", True),
        ("CLICKHOUSE_PASSWORD", True),
        ("TEMPORAL_HOST", True),
        ("PERSONHOG_ADDR", True),
        ("DYNAMODB_ENDPOINT", True),
        ("PERSONS_DB_WRITER_URL", True),
        ("PRODUCT_DB_WAREHOUSE_SOURCES_QUEUE_WRITER_URL", True),
        ("CELERY_BROKER_URL", True),
        ("CELERY_RESULT_BACKEND", True),
        ("DUCKGRES_INTERNAL_SECRET", True),
        ("QUERYSERVICE_HOST", True),
        ("SNUFFLE_APM_PASSWORD", True),
        ("SITE_URL", False),
        ("SECRET_KEY", False),
        ("CONNECTOR_GATEWAY_JWT_SECRETS", False),
        ("PATH", False),
    ],
)
def test_is_store_variable(name: str, expected: bool) -> None:
    assert is_store_variable(name) is expected


def test_set_environment_defaults_replaces_inherited_stores_and_keeps_the_rest() -> None:
    inherited = {
        "REDIS_URL": "redis://inherited-redis:6379/",
        "FLAGS_REDIS_URL": "redis://inherited-flags-redis:6379/",
        "PGPASSWORD": "inherited-password",
        "SITE_URL": "https://app.example.com",
        "SECRET_KEY": "configured-key",
        "OPT_OUT_CAPTURE": "",
    }
    with mock.patch.dict(os.environ, inherited, clear=True):
        set_environment_defaults()
        environment = dict(os.environ)

    assert environment == {
        **STORE_DEFAULTS,
        "SITE_URL": "https://app.example.com",
        "SECRET_KEY": "configured-key",
        "OPT_OUT_CAPTURE": "1",
    }


def test_set_environment_defaults_generates_a_secret_key_when_none_is_set() -> None:
    with mock.patch.dict(os.environ, {}, clear=True):
        set_environment_defaults()
        secret_key = os.environ["SECRET_KEY"]

    assert len(secret_key) >= 50


# The GeoIP and hog function template hooks skip their work only in the worker.
def test_default_settings_are_not_the_worker() -> None:
    assert settings.CONNECTOR_GATEWAY_WORKER is False


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", []),
        ("   ", []),
        (",", []),
        ("new-key", ["new-key"]),
        ("new-key, old-key", ["new-key", "old-key"]),
        ("new-key,", ["new-key"]),
        (" , new-key , , old-key ,", ["new-key", "old-key"]),
    ],
)
def test_connector_gateway_jwt_secrets_drop_blank_keys(value: str, expected: list[str]) -> None:
    try:
        with mock.patch.dict(os.environ, {"CONNECTOR_GATEWAY_JWT_SECRETS": value}):
            assert importlib.reload(data_warehouse).CONNECTOR_GATEWAY_JWT_SECRETS == expected
    finally:
        importlib.reload(data_warehouse)


# Runs in a fresh interpreter, because `django.setup()` runs once per process and the test process already ran it
# with the test settings. A connection to a host other than this machine fails and is recorded.
_WORKER_SCRIPT = """
import json
import socket

LOCAL = {"127.0.0.1", "::1", "localhost", None}
attempts = []

_connect = socket.socket.connect
_getaddrinfo = socket.getaddrinfo


def connect(self, address):
    host = address[0] if isinstance(address, tuple) else None
    if host not in LOCAL and self.family != socket.AF_UNIX:
        attempts.append(str(host))
        raise OSError("network access is blocked in this test")
    return _connect(self, address)


def getaddrinfo(host, *args, **kwargs):
    if host not in LOCAL:
        attempts.append(str(host))
        raise socket.gaierror("network access is blocked in this test")
    return _getaddrinfo(host, *args, **kwargs)


socket.socket.connect = connect
socket.getaddrinfo = getaddrinfo

from django.contrib.gis import geoip2

geoip_loads = []
_geoip_init = geoip2.GeoIP2.__init__


def geoip_init(self, *args, **kwargs):
    geoip_loads.append(1)
    return _geoip_init(self, *args, **kwargs)


geoip2.GeoIP2.__init__ = geoip_init

import django

django.setup()

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

import posthog.geoip
from posthog.models import Team

try:
    Team.objects.first()
    orm_error = None
except ImproperlyConfigured as error:
    orm_error = type(error).__name__

inherited = sorted(
    name for name in dir(settings) if name.isupper() and "inherited-store" in repr(getattr(settings, name))
)

print(json.dumps({
    "attempts": attempts,
    "inherited": inherited,
    "worker": settings.CONNECTOR_GATEWAY_WORKER,
    "object_storage": settings.OBJECT_STORAGE_ENABLED,
    "geoip_loads": len(geoip_loads),
    "geoip": posthog.geoip.geoip is not None,
    "orm_error": orm_error,
}))
"""

# Values a pod could inherit from a shared environment. None of them may reach a setting.
_INHERITED_STORE_ENV = {
    "DATABASE_URL": "postgres://app:fake-password@inherited-store-db:5432/posthog",
    "POSTHOG_POSTGRES_HOST": "inherited-store-db",
    "PGPASSWORD": "inherited-store-password",
    "REDIS_URL": "redis://inherited-store-redis:6379/",
    "FLAGS_REDIS_URL": "redis://inherited-store-flags-redis:6379/",
    "KAFKA_HOSTS": "inherited-store-kafka:9092",
    "CLICKHOUSE_HOST": "inherited-store-clickhouse",
    "CLICKHOUSE_PASSWORD": "inherited-store-password",
    "TEMPORAL_HOST": "inherited-store-temporal",
    "PERSONHOG_ADDR": "inherited-store-personhog:50051",
    "PERSONS_DB_WRITER_URL": "postgres://app:fake-password@inherited-store-persons-db:5432/persons",
    "PRODUCT_DB_WAREHOUSE_SOURCES_QUEUE_WRITER_URL": "postgres://app:fake-password@inherited-store-queue-db:5432/q",
    "CELERY_BROKER_URL": "redis://inherited-store-broker:6379/",
    "QUERYSERVICE_HOST": "inherited-store-queryservice",
}


def test_worker_settings_start_django_without_stores_network_or_geoip() -> None:
    # A pinned environment, so the result depends on the settings module and not on what the machine sets.
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "TMPDIR") if key in os.environ}
    env.update(_INHERITED_STORE_ENV)
    env["OBJECT_STORAGE_ENABLED"] = "1"
    env["DJANGO_SETTINGS_MODULE"] = "posthog.settings.connector_gateway"
    env["PYTHONPATH"] = str(REPO_ROOT)

    completed = subprocess.run(
        [sys.executable, "-c", _WORKER_SCRIPT], cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=300
    )

    assert completed.returncode == 0, completed.stderr[-4000:]
    report = json.loads(completed.stdout.strip().splitlines()[-1])
    assert report == {
        "attempts": [],
        "inherited": [],
        "worker": True,
        "object_storage": False,
        "geoip_loads": 0,
        "geoip": False,
        "orm_error": "ImproperlyConfigured",
    }
