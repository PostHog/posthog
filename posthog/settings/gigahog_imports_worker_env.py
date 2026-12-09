"""Environment for the stateless Gigahog import worker, applied before any base settings module reads it.

The worker copies prepared Parquet files into Gigahog using per-job STS sessions and short-lived scoped tokens
obtained via RFC 8693 token exchange with its projected Kubernetes ServiceAccount OIDC token. It has no Postgres,
Redis, Kafka, ClickHouse, Duckgres, or Hogtower internal-secret access; unlike `connector_gateway_env`, it keeps
`TEMPORAL*` (for Temporal Cloud polling), `GIGAHOG*`, and `BUCKET_URL` / `DATAWAREHOUSE_BUCKET*`.

This module imports nothing from `posthog`, because `posthog/settings/__init__.py` runs it first.
"""

import os
import secrets

_NO_HOST = "gigahog-imports-worker.invalid"

# A variable whose name holds one of these parts configures a store or control-plane credential the worker must never
# inherit. TEMPORAL*, GIGAHOG*, BUCKET_URL, DATAWAREHOUSE_BUCKET*, and DATA_WAREHOUSE_S3_REGION are preserved.
_STORE_NAME_PARTS = (
    "REDIS",
    "QUERY_CACHE",
    "KAFKA",
    "CLICKHOUSE",
    "POSTGRES",
    "DATABASE_URL",
    "PERSONS_DB",
    "PRODUCT_DB",
    "PERSONHOG",
    "DYNAMODB",
    "CELERY_BROKER",
    "CELERY_RESULT_BACKEND",
    "DUCKGRES",
    "HOGTOWER",
    "QUERYSERVICE",
    "SNUFFLE",
)
_STORE_NAMES = frozenset(
    {
        "POSTHOG_DB_NAME",
        "POSTHOG_DB_USER",
        "POSTHOG_DB_PASSWORD",
        "POSTHOG_PERSONAL_API_KEY",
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
}


def is_store_variable(name: str) -> bool:
    # libpq reads every PG* variable (PGPASSFILE, PGSERVICEFILE, PGSSLKEY, ...) as connection defaults.
    return name.startswith("PG") or name in _STORE_NAMES or any(part in name for part in _STORE_NAME_PARTS)


def set_environment_defaults() -> None:
    for name in [name for name in os.environ if is_store_variable(name)]:
        del os.environ[name]
    os.environ.update(STORE_DEFAULTS)
    # The worker signs nothing with these keys; random ephemeral keys satisfy Django's startup checks without
    # mounting shared secrets.
    os.environ.setdefault("SECRET_KEY", secrets.token_urlsafe(50))
    os.environ.setdefault("TEMPORAL_SECRET_KEY", secrets.token_urlsafe(50))
    os.environ["OPT_OUT_CAPTURE"] = "1"
