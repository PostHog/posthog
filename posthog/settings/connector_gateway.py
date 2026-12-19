"""Django settings for the connector gateway worker. Set `DJANGO_SETTINGS_MODULE` to this module.

The worker runs source connection calls for the web process. It has no database, cache, Redis, Kafka,
ClickHouse or Temporal access. `posthog/settings/__init__.py` applies the environment defaults in
`connector_gateway_env` first, so every store points at a host that cannot resolve. The overrides below make an
ORM call fail with `ImproperlyConfigured` instead of trying to connect.
"""

from posthog.settings import *  # noqa: F403

CONNECTOR_GATEWAY_WORKER = True
OBJECT_STORAGE_ENABLED = False

DATABASES = {alias: {**config, "ENGINE": "django.db.backends.dummy"} for alias, config in DATABASES.items()}  # noqa: F405
DATABASE_ROUTERS = []
CACHES = {alias: {"BACKEND": "django.core.cache.backends.dummy.DummyCache"} for alias in CACHES}  # noqa: F405
