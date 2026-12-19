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
_STORE_NAME_PARTS = (
    "REDIS",
    "KAFKA",
    "CLICKHOUSE",
    "POSTGRES",
    "DATABASE_URL",
    "PERSONS_DB",
    "PRODUCT_DB",
    "TEMPORAL",
    "PERSONHOG",
    "DYNAMODB",
    "CELERY_BROKER",
    "CELERY_RESULT_BACKEND",
    "DUCKGRES",
    "QUERYSERVICE",
    "SNUFFLE",
)
_STORE_NAMES = frozenset(
    {
        "POSTHOG_DB_NAME",
        "POSTHOG_DB_USER",
        "POSTHOG_DB_PASSWORD",
        "AI_RESEARCH_REPLAY_KEY_TABLE",
        "AI_RESEARCH_V4_KEY_TABLE",
    }
)

STORE_DEFAULTS = {
    "DATABASE_URL": f"postgres://none@db.{_NO_HOST}:1/none",
    "PERSONS_DB_WRITER_URL": f"postgres://none@persons-db.{_NO_HOST}:1/none",
    "REDIS_URL": f"redis://redis.{_NO_HOST}:1/",
    "CLICKHOUSE_HOST": f"clickhouse.{_NO_HOST}",
    "CLICKHOUSE_LOGS_CLUSTER_HOST": f"clickhouse-logs.{_NO_HOST}",
    "KAFKA_HOSTS": f"kafka.{_NO_HOST}:1",
    "TEMPORAL_HOST": f"temporal.{_NO_HOST}",
}


def is_store_variable(name: str) -> bool:
    # libpq reads every PG* variable (PGPASSFILE, PGSERVICEFILE, PGSSLKEY, ...) as connection defaults.
    return name.startswith("PG") or name in _STORE_NAMES or any(part in name for part in _STORE_NAME_PARTS)


def set_environment_defaults() -> None:
    for name in [name for name in os.environ if is_store_variable(name)]:
        del os.environ[name]
    os.environ.update(STORE_DEFAULTS)
    # The worker signs nothing with it. A random key passes the base settings' check for the default key.
    os.environ.setdefault("SECRET_KEY", secrets.token_urlsafe(50))
    os.environ["OPT_OUT_CAPTURE"] = "1"
