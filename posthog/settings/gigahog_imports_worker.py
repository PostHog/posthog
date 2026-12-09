"""Django settings for the stateless Gigahog import worker. Set `DJANGO_SETTINGS_MODULE` to this module.

The worker polls `GIGAHOG_IMPORTS_TASK_QUEUE` on Temporal and runs `copy_and_register_gigahog_data_imports_activity`.
It has no database, cache, Redis, Kafka, ClickHouse, or shared secret access. `posthog/settings/__init__.py` applies
the environment defaults in `gigahog_imports_worker_env` first so inherited store variables are removed and point at
unresolvable hosts; the overrides below ensure any accidental ORM call raises `ImproperlyConfigured`.
"""

from posthog.settings import *  # noqa: F403

GIGAHOG_IMPORTS_WORKER = True
OBJECT_STORAGE_ENABLED = False

DATABASES = {alias: {**config, "ENGINE": "django.db.backends.dummy"} for alias, config in DATABASES.items()}  # noqa: F405
DATABASE_ROUTERS = []
CACHES = {alias: {"BACKEND": "django.core.cache.backends.dummy.DummyCache"} for alias in CACHES}  # noqa: F405
