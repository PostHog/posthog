"""Environment defaults for the connector gateway worker, applied before any base settings module reads them.

The worker has no database, Redis, Kafka, ClickHouse or Temporal access, so each store gets a host that
cannot resolve. This module imports nothing from `posthog`, because `posthog/settings/__init__.py` runs it
first.
"""

import os
import secrets

_NO_HOST = "connector-gateway.invalid"


def set_environment_defaults() -> None:
    os.environ.setdefault("DATABASE_URL", f"postgres://none@db.{_NO_HOST}:1/none")
    os.environ.setdefault("REDIS_URL", f"redis://redis.{_NO_HOST}:1/")
    os.environ.setdefault("CLICKHOUSE_HOST", f"clickhouse.{_NO_HOST}")
    os.environ.setdefault("KAFKA_HOSTS", f"kafka.{_NO_HOST}:1")
    os.environ.setdefault("TEMPORAL_HOST", f"temporal.{_NO_HOST}")
    # The worker signs nothing with it. A random key passes the base settings' check for the default key.
    os.environ.setdefault("SECRET_KEY", secrets.token_urlsafe(50))
    os.environ.setdefault("OPT_OUT_CAPTURE", "1")
