import os
import sys
import json
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[5]

# Runs in a fresh interpreter, because `django.setup()` runs once per process and the test process
# already runs it with the test settings. Every connection to a host other than this machine fails
# and is recorded, so a source that connects at import time fails the test.
_SCRIPT = """
import os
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

# The image has the GeoIP database and a dev checkout may not, so record the load instead of its result.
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

import posthog.geoip  # noqa: F401
from posthog.models import Team

from products.warehouse_sources.backend.temporal.data_imports.sources import load_all_sources_or_raise

load_all_sources_or_raise()

try:
    Team.objects.first()
    orm_error = None
except ImproperlyConfigured as error:
    orm_error = type(error).__name__

inherited = sorted(
    name for name in dir(settings) if name.isupper() and "inherited-store" in repr(getattr(settings, name))
)
# Raw clients read some store variables from the environment, not from settings.
inherited_env = sorted(name for name, value in os.environ.items() if "inherited-store" in value)

print(json.dumps({
    "attempts": attempts,
    "inherited": inherited,
    "inherited_env": inherited_env,
    "worker": settings.CONNECTOR_GATEWAY_WORKER,
    "geoip_loads": len(geoip_loads),
    "orm_error": orm_error,
}))
"""


# Values a pod could inherit from a shared environment. None of them may reach a setting.
INHERITED_STORE_ENV = {
    "DATABASE_URL": "postgres://app:fake-password@inherited-store-db:5432/posthog",
    "POSTHOG_POSTGRES_HOST": "inherited-store-db",
    "PGPASSWORD": "inherited-store-password",
    "REDIS_URL": "redis://inherited-store-redis:6379/",
    "FLAGS_REDIS_URL": "redis://inherited-store-flags-redis:6379/",
    "KAFKA_HOSTS": "inherited-store-kafka:9092",
    "KAFKA_DEFAULT_HOSTS": "inherited-store-kafka:9092",
    "CLICKHOUSE_HOST": "inherited-store-clickhouse",
    "CLICKHOUSE_PASSWORD": "inherited-store-password",
    "TEMPORAL_HOST": "inherited-store-temporal",
    "PERSONHOG_ADDR": "inherited-store-personhog:50051",
    "PERSONS_DB_WRITER_URL": "postgres://app:fake-password@inherited-store-persons:5432/persons",
    "PRODUCT_DB_WAREHOUSE_SOURCES_QUEUE_WRITER_URL": "postgres://app:fake-password@inherited-store-queue:5432/queue",
    "PGHOSTADDR": "inherited-store-pg-address",
    "PGSERVICE": "inherited-store-pg-service",
}


def test_worker_settings_load_every_source_without_network_or_database() -> None:
    env = {key: value for key, value in os.environ.items() if key not in {"DEBUG", "TEST", "SECRET_KEY"}}
    env.update(INHERITED_STORE_ENV)
    env["DJANGO_SETTINGS_MODULE"] = "posthog.settings.connector_gateway"
    env["PYTHONPATH"] = str(REPO_ROOT)

    completed = subprocess.run(
        [sys.executable, "-c", _SCRIPT], cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=300
    )

    assert completed.returncode == 0, completed.stderr[-4000:]
    report = json.loads(completed.stdout.strip().splitlines()[-1])
    assert report == {
        "attempts": [],
        "inherited": [],
        "inherited_env": [],
        "worker": True,
        "geoip_loads": 0,
        "orm_error": "ImproperlyConfigured",
    }
