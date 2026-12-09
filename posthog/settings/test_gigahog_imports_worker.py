import os
import sys
import json
import subprocess
from pathlib import Path

import pytest
from unittest import mock

from django.conf import settings

from posthog.settings.gigahog_imports_worker_env import STORE_DEFAULTS, is_store_variable, set_environment_defaults

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "name,expected",
    [
        ("DATABASE_URL", True),
        ("POSTHOG_POSTGRES_HOST", True),
        ("PGPASSWORD", True),
        ("PGDATABASE", True),
        ("POSTHOG_DB_PASSWORD", True),
        ("POSTHOG_PERSONAL_API_KEY", True),
        ("REDIS_URL", True),
        ("FLAGS_REDIS_URL", True),
        ("QUERY_CACHE_REDIS_CLUSTER_URL", True),
        ("KAFKA_HOSTS", True),
        ("CLICKHOUSE_PASSWORD", True),
        ("PERSONHOG_ADDR", True),
        ("DYNAMODB_ENDPOINT", True),
        ("PERSONS_DB_WRITER_URL", True),
        ("PRODUCT_DB_WAREHOUSE_SOURCES_QUEUE_WRITER_URL", True),
        ("CELERY_BROKER_URL", True),
        ("CELERY_RESULT_BACKEND", True),
        ("DUCKGRES_INTERNAL_SECRET", True),
        ("HOGTOWER_INTERNAL_SECRET", True),
        ("QUERYSERVICE_HOST", True),
        ("SNUFFLE_APM_PASSWORD", True),
        # Temporal, Gigahog, and source bucket config must survive.
        ("TEMPORAL_HOST", False),
        ("TEMPORAL_TASK_QUEUE", False),
        ("GIGAHOG_IMPORTS_TASK_QUEUE", False),
        ("GIGAHOG_URL", False),
        ("GIGAHOG_IMPORTS_TOKEN_URL", False),
        ("GIGAHOG_IMPORTS_ACTOR_TOKEN_FILE", False),
        ("BUCKET_URL", False),
        ("DATAWAREHOUSE_BUCKET", False),
        ("SITE_URL", False),
        ("SECRET_KEY", False),
        ("PATH", False),
    ],
)
def test_is_store_variable(name: str, expected: bool) -> None:
    assert is_store_variable(name) is expected


def test_set_environment_defaults_strips_stores_and_preserves_temporal_and_gigahog() -> None:
    inherited = {
        "REDIS_URL": "redis://inherited-redis:6379/",
        "PGPASSWORD": "inherited-password",
        "HOGTOWER_INTERNAL_SECRET": "secret-token",
        "DUCKGRES_INTERNAL_SECRET": "secret-token",
        "POSTHOG_PERSONAL_API_KEY": "phx_secret",
        "TEMPORAL_HOST": "us-east-1.aws.api.temporal.io",
        "GIGAHOG_URL": "https://gigahog-private.mw-dev.posthog.dev",
        "BUCKET_URL": "s3://posthog-s3-datawarehouse-us-east-1-dev/dlt",
        "SECRET_KEY": "configured-key",
        "TEMPORAL_SECRET_KEY": "configured-temporal-key",
        "OPT_OUT_CAPTURE": "",
    }
    with mock.patch.dict(os.environ, inherited, clear=True):
        set_environment_defaults()
        environment = dict(os.environ)

    assert environment == {
        **STORE_DEFAULTS,
        "TEMPORAL_HOST": "us-east-1.aws.api.temporal.io",
        "GIGAHOG_URL": "https://gigahog-private.mw-dev.posthog.dev",
        "BUCKET_URL": "s3://posthog-s3-datawarehouse-us-east-1-dev/dlt",
        "SECRET_KEY": "configured-key",
        "TEMPORAL_SECRET_KEY": "configured-temporal-key",
        "OPT_OUT_CAPTURE": "1",
    }


def test_default_settings_are_not_gigahog_imports_worker() -> None:
    assert settings.GIGAHOG_IMPORTS_WORKER is False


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
    "worker": settings.GIGAHOG_IMPORTS_WORKER,
    "object_storage": settings.OBJECT_STORAGE_ENABLED,
    "geoip_loads": len(geoip_loads),
    "geoip": posthog.geoip.geoip is not None,
    "orm_error": orm_error,
    "temporal_host": settings.TEMPORAL_HOST,
    "gigahog_url": settings.GIGAHOG_URL,
}))
"""

_INHERITED_STORE_ENV = {
    "DATABASE_URL": "postgres://app:fake-password@inherited-store-db:5432/posthog",
    "POSTHOG_POSTGRES_HOST": "inherited-store-db",
    "PGPASSWORD": "inherited-store-password",
    "REDIS_URL": "redis://inherited-store-redis:6379/",
    "FLAGS_REDIS_URL": "redis://inherited-store-flags-redis:6379/",
    "KAFKA_HOSTS": "inherited-store-kafka:9092",
    "CLICKHOUSE_HOST": "inherited-store-clickhouse",
    "CLICKHOUSE_PASSWORD": "inherited-store-password",
    "PERSONHOG_ADDR": "inherited-store-personhog:50051",
    "PERSONS_DB_WRITER_URL": "postgres://app:fake-password@inherited-store-persons-db:5432/persons",
    "PRODUCT_DB_WAREHOUSE_SOURCES_QUEUE_WRITER_URL": "postgres://app:fake-password@inherited-store-queue-db:5432/q",
    "CELERY_BROKER_URL": "redis://inherited-store-broker:6379/",
    "QUERYSERVICE_HOST": "inherited-store-queryservice",
    "HOGTOWER_INTERNAL_SECRET": "inherited-store-secret",
    "TEMPORAL_HOST": "temporal.example.test",
    "GIGAHOG_URL": "https://gigahog.example.test",
}


def test_gigahog_worker_settings_start_django_without_stores_network_or_geoip() -> None:
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "TMPDIR") if key in os.environ}
    env.update(_INHERITED_STORE_ENV)
    env["OBJECT_STORAGE_ENABLED"] = "1"
    env["DJANGO_SETTINGS_MODULE"] = "posthog.settings.gigahog_imports_worker"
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
        "temporal_host": "temporal.example.test",
        "gigahog_url": "https://gigahog.example.test",
    }
