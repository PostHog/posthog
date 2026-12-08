"""Environment for the connector gateway worker, applied before any base settings module reads it.

The worker has no database, Redis, Kafka, ClickHouse or Temporal access. A pod can inherit store variables from a
shared environment, and some code reads them without going through Django's database or cache settings (raw Redis
clients, Kafka profiles). So this module removes every variable that names a store, then points the main ones at
hosts that cannot resolve. A network policy that denies those hosts is the second layer.

This module imports nothing from `posthog`, because `posthog/settings/__init__.py` runs it first.
"""

import os
import secrets

_NO_HOST = "connector-gateway.invalid"

# A variable whose name holds one of these parts configures a store, its address or its credentials.
# `PERSONS_DB_*` and `PRODUCT_DB_*` hold connection URLs that raw clients open without Django's settings.
_STORE_NAME_PARTS = (
    "REDIS",
    "KAFKA",
    "CLICKHOUSE",
    "POSTGRES",
    "DATABASE_URL",
    "TEMPORAL",
    "PERSONHOG",
    "DYNAMODB",
    "PERSONS_DB",
    "PRODUCT_DB",
)
_STORE_NAMES = frozenset({"POSTHOG_DB_NAME", "POSTHOG_DB_USER", "POSTHOG_DB_PASSWORD"})
# libpq reads every `PG*` variable (PGHOST, PGHOSTADDR, PGSERVICE, PGPASSFILE and the rest) as a connection default.
_LIBPQ_PREFIX = "PG"

STORE_DEFAULTS = {
    "DATABASE_URL": f"postgres://none@db.{_NO_HOST}:1/none",
    "REDIS_URL": f"redis://redis.{_NO_HOST}:1/",
    "CLICKHOUSE_HOST": f"clickhouse.{_NO_HOST}",
    "KAFKA_HOSTS": f"kafka.{_NO_HOST}:1",
    "TEMPORAL_HOST": f"temporal.{_NO_HOST}",
}


def is_store_variable(name: str) -> bool:
    return name in _STORE_NAMES or name.startswith(_LIBPQ_PREFIX) or any(part in name for part in _STORE_NAME_PARTS)


def set_environment_defaults() -> None:
    for name in [name for name in os.environ if is_store_variable(name)]:
        del os.environ[name]
    os.environ.update(STORE_DEFAULTS)
    # The worker signs nothing with it. A random key passes the base settings' check for the default key.
    os.environ.setdefault("SECRET_KEY", secrets.token_urlsafe(50))
    os.environ.setdefault("OPT_OUT_CAPTURE", "1")
