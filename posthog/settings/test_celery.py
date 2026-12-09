import os
import ssl
import importlib
from collections.abc import Iterator

import pytest
from unittest import mock

import redis
from celery import Celery
from celery.backends.redis import RedisBackend
from kombu import Connection

from posthog.settings.data_stores import REDIS_URL

# The settings package re-exports the celery package under this name, so import the module by path.
celery_settings = importlib.import_module("posthog.settings.celery")


@pytest.mark.parametrize(
    "url,expected",
    [
        ("rediss://broker:6379", "rediss://broker:6379?ssl_cert_reqs=required&ssl_check_hostname=true"),
        (
            "rediss://broker:6379/0?socket_timeout=5",
            "rediss://broker:6379/0?socket_timeout=5&ssl_cert_reqs=required&ssl_check_hostname=true",
        ),
        (
            "rediss://broker:6379?ssl_cert_reqs=CERT_REQUIRED",
            "rediss://broker:6379?ssl_cert_reqs=required&ssl_check_hostname=true",
        ),
        (
            "rediss://broker:6379?ssl_cert_reqs=required&ssl_check_hostname=false",
            "rediss://broker:6379?ssl_cert_reqs=required&ssl_check_hostname=false",
        ),
        ("rediss://broker:6379?ssl_cert_reqs=CERT_NONE", "rediss://broker:6379?ssl_cert_reqs=none"),
        ("redis://broker:6379", "redis://broker:6379"),
        (None, None),
    ],
)
def test_with_tls_verification(url: str | None, expected: str | None) -> None:
    assert celery_settings.with_tls_verification(url) == expected


@pytest.fixture
def reload_celery_settings() -> Iterator[None]:
    yield
    importlib.reload(celery_settings)


@pytest.mark.parametrize(
    "env,expected",
    [
        (
            {},
            {
                "CELERY_BROKER_URL": REDIS_URL,
                "CELERY_BROKER_READ_URL": None,
                "CELERY_BROKER_WRITE_URL": None,
                "CELERY_RESULT_BACKEND": REDIS_URL,
                "CELERY_REDBEAT_REDIS_URL": REDIS_URL,
            },
        ),
        (
            {"CELERY_BROKER_REDIS_URL": "rediss://broker:6379"},
            {
                "CELERY_BROKER_URL": "rediss://broker:6379?ssl_cert_reqs=required&ssl_check_hostname=true",
                "CELERY_RESULT_BACKEND": REDIS_URL,
                "CELERY_REDBEAT_REDIS_URL": REDIS_URL,
            },
        ),
        (
            {"CELERY_BROKER_READ_REDIS_URL": "redis://old:6379", "CELERY_BROKER_WRITE_REDIS_URL": "rediss://new:6379"},
            {
                "CELERY_BROKER_URL": REDIS_URL,
                "CELERY_BROKER_READ_URL": "redis://old:6379",
                "CELERY_BROKER_WRITE_URL": "rediss://new:6379?ssl_cert_reqs=required&ssl_check_hostname=true",
            },
        ),
    ],
)
@pytest.mark.usefixtures("reload_celery_settings")
def test_celery_redis_urls(env: dict[str, str], expected: dict[str, str | None]) -> None:
    with mock.patch.dict(os.environ, env):
        importlib.reload(celery_settings)

    assert {name: getattr(celery_settings, name) for name in expected} == expected


@pytest.mark.parametrize(
    "env,expected",
    [
        ({}, None),
        ({"CELERY_BROKER_VISIBILITY_TIMEOUT_SECONDS": "43200"}, {"visibility_timeout": 43200}),
    ],
)
@pytest.mark.usefixtures("reload_celery_settings")
def test_broker_visibility_timeout(env: dict[str, str], expected: dict[str, int] | None) -> None:
    with mock.patch.dict(os.environ, env):
        importlib.reload(celery_settings)

    assert getattr(celery_settings, "CELERY_BROKER_TRANSPORT_OPTIONS", None) == expected


@pytest.mark.parametrize(
    "env,expected",
    [
        ({}, 0),
        ({"CELERY_BROKER_POOL_LIMIT": "10"}, 10),
    ],
)
@pytest.mark.usefixtures("reload_celery_settings")
def test_broker_pool_limit(env: dict[str, str], expected: int) -> None:
    with mock.patch.dict(os.environ, env):
        if not env:
            # patch.dict restores the variable afterwards, so a value exported in the shell can't leak in.
            os.environ.pop("CELERY_BROKER_POOL_LIMIT", None)
        importlib.reload(celery_settings)

    assert celery_settings.CELERY_BROKER_POOL_LIMIT == expected


def test_rewritten_url_verifies_certificate_and_hostname_in_every_client() -> None:
    url = celery_settings.with_tls_verification("rediss://:secret@broker:6379?ssl_cert_reqs=CERT_REQUIRED")
    assert url is not None

    redis_kwargs = redis.Redis.from_url(url).connection_pool.connection_kwargs
    backend = RedisBackend(url=url, app=Celery(set_as_current=False))

    assert (redis_kwargs["ssl_cert_reqs"], redis_kwargs["ssl_check_hostname"]) == ("required", True)
    assert Connection(url).ssl == {"ssl_cert_reqs": ssl.CERT_REQUIRED, "ssl_check_hostname": True}
    assert (backend.connparams["ssl_cert_reqs"], backend.connparams["ssl_check_hostname"]) == (ssl.CERT_REQUIRED, True)
