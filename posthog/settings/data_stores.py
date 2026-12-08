import os
import json
from contextlib import suppress
from pathlib import Path
from typing import Any, Optional

from django.core.exceptions import ImproperlyConfigured

import dj_database_url

from posthog.product_db_config import load_product_db_routes
from posthog.settings.base_variables import DEBUG, IN_EVAL_TESTING, IS_COLLECT_STATIC, TEST
from posthog.settings.utils import get_from_env, get_list, str_to_bool
from posthog.utils import str_to_int_set

# See https://docs.djangoproject.com/en/3.2/ref/settings/#std:setting-DATABASE-DISABLE_SERVER_SIDE_CURSORS
DISABLE_SERVER_SIDE_CURSORS: bool = get_from_env("USING_PGBOUNCER", False, type_cast=str_to_bool)
# See https://docs.djangoproject.com/en/3.2/ref/settings/#std:setting-DATABASE-DISABLE_SERVER_SIDE_CURSORS
DEFAULT_AUTO_FIELD: str = "django.db.models.AutoField"

# Configuration for sqlcommenter
SQLCOMMENTER_WITH_FRAMEWORK: bool = False

# Person table configuration
# Controls which PostgreSQL table the Person model uses.
# Default: "posthog_person" (legacy non-partitioned table)
# For partitioned table: set PERSON_TABLE_NAME=posthog_person_new
# Note: posthog_person_new must exist (created by Rust sqlx migrations)
PERSON_TABLE_NAME: str = os.getenv("PERSON_TABLE_NAME", "posthog_person")


# Database
# https://docs.djangoproject.com/en/2.2/ref/settings/#databases

POSTGRES_ENGINE = "posthog.db_backends.postgresql"


def postgres_config(host: str) -> dict:
    """Generate the config map we need for a postgres database.

    Generally all our postgres databases will need the same config - replicas are identical other than host.

    Parameters:
        host (str): The host to connect to

    Returns:
        dict: The config, to be set in django DATABASES
    """

    return {
        "ENGINE": POSTGRES_ENGINE,
        "NAME": get_from_env("POSTHOG_DB_NAME"),
        "USER": os.getenv("POSTHOG_DB_USER", "postgres"),
        "PASSWORD": os.getenv("POSTHOG_DB_PASSWORD", ""),
        "HOST": host,
        "PORT": os.getenv("POSTHOG_POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 0,
        "DISABLE_SERVER_SIDE_CURSORS": DISABLE_SERVER_SIDE_CURSORS,
        "SSL_OPTIONS": {
            "sslmode": os.getenv("POSTHOG_POSTGRES_SSL_MODE", None),
            "sslrootcert": os.getenv("POSTHOG_POSTGRES_CLI_SSL_CA", None),
            "sslcert": os.getenv("POSTHOG_POSTGRES_CLI_SSL_CRT", None),
            "sslkey": os.getenv("POSTHOG_POSTGRES_CLI_SSL_KEY", None),
        },
        "TEST": {
            "MIRROR": "default",
        },
    }


if TEST or DEBUG:
    PG_HOST: str = os.getenv("PGHOST", "db")
    PG_USER: str = os.getenv("PGUSER", "posthog")
    PG_PASSWORD: str = os.getenv("PGPASSWORD", "posthog")
    PG_PORT: str = os.getenv("PGPORT", "5432")
    PG_DATABASE: str = os.getenv(
        "PGDATABASE",
        # AI evals get their own database, as they fully reuse the DB between runs and only reset once per day, for perf
        "posthog_ai_eval" if IN_EVAL_TESTING else "posthog",
    )
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        f"postgres://{PG_USER}:{PG_PASSWORD}@{PG_HOST}:{PG_PORT}/{PG_DATABASE}",
    )
else:
    DATABASE_URL = os.getenv("DATABASE_URL", "")

if DATABASE_URL:
    DATABASES: dict[str, dict[str, Any]] = {
        "default": dict(dj_database_url.config(default=DATABASE_URL, engine=POSTGRES_ENGINE, conn_max_age=0))
    }

    if DISABLE_SERVER_SIDE_CURSORS:
        DATABASES["default"]["DISABLE_SERVER_SIDE_CURSORS"] = True

elif os.getenv("POSTHOG_DB_NAME"):
    DATABASES = {"default": postgres_config(os.getenv("POSTHOG_POSTGRES_HOST", "localhost"))}

    ssl_configurations = []
    for ssl_option, value in DATABASES["default"]["SSL_OPTIONS"].items():
        if value:
            ssl_configurations.append("{}={}".format(ssl_option, value))

    if ssl_configurations:
        ssl_configuration = "?{}".format("&".join(ssl_configurations))
    else:
        ssl_configuration = ""

    DATABASE_URL = "postgres://{}{}{}{}:{}/{}{}".format(
        DATABASES["default"]["USER"],
        ":" + DATABASES["default"]["PASSWORD"] if DATABASES["default"]["PASSWORD"] else "",
        "@" if DATABASES["default"]["USER"] or DATABASES["default"]["PASSWORD"] else "",
        DATABASES["default"]["HOST"],
        DATABASES["default"]["PORT"],
        DATABASES["default"]["NAME"],
        ssl_configuration,
    )
else:
    raise ImproperlyConfigured(
        f'The environment vars "DATABASE_URL" or "POSTHOG_DB_NAME" are absolutely required to run this software'
    )

DATABASE_ROUTERS: list[str] = []

# Configure the database which will be used as a read replica.
# This should have all the same config as our main writer DB, just use a different host.
# Our database router will point here.
read_host = os.getenv("POSTHOG_POSTGRES_READ_HOST")
if read_host:
    DATABASES["replica"] = postgres_config(read_host)
    DATABASE_ROUTERS.append("posthog.dbrouter.ReplicaRouter")

# lock_timeout for every direct (migration) connection, main and product, so a migration that
# loses a lock race fails fast and bin/migrate retries it, instead of queueing all later
# queries on the table behind it.
_migration_lock_timeout_option = f"-c lock_timeout={os.getenv('MIGRATE_LOCK_TIMEOUT', '20000')}"

# Configure a direct database connection bypassing PgBouncer.
# This allows using PGOPTIONS like lock_timeout which PgBouncer doesn't support.
# Used for migrations: python manage.py migrate --database=default_direct
direct_host = os.getenv("POSTHOG_POSTGRES_DIRECT_HOST")
if direct_host:
    # Copy from default database config (works with both DATABASE_URL and POSTHOG_DB_NAME setups)
    DATABASES["default_direct"] = DATABASES["default"].copy()
    # Override host and port for direct connection (bypassing PgBouncer)
    DATABASES["default_direct"]["HOST"] = direct_host
    DATABASES["default_direct"]["PORT"] = os.getenv("POSTHOG_POSTGRES_DIRECT_PORT", "5432")
    # Disable server-side cursors is not needed for direct connection
    DATABASES["default_direct"]["DISABLE_SERVER_SIDE_CURSORS"] = False
    DATABASES["default_direct"]["OPTIONS"] = {"options": _migration_lock_timeout_option}

# The persons database is not a Django connection. Person/group/cohort data lives behind
# the personhog service and is reached through the personhog client or off-Django psycopg
# (posthog/persons_db.py), never the ORM. PersonDBRouter stays registered solely as a guard
# that raises if a persons-DB model is queried through the ORM while the test block is active
# (see posthog/person_db_router.py); it routes nothing and adds no DATABASES entry.
DATABASE_ROUTERS.insert(0, "posthog.person_db_router.PersonDBRouter")


product_routes = load_product_db_routes(Path(__file__).resolve().parents[2])
configured_product_databases: set[str] = set()
PRODUCT_DB_WRITER_URLS: dict[str, str] = {}


# Per-product SSL for the migration DIRECT_URL only. Runtime writer/reader route
# through PgBouncer (in-cluster, plaintext, no SSL); only the direct migration
# connection reaches Aurora, whose pg_hba requires SSL (hostssl). dj_database_url
# sets only connect_timeout, so set sslmode here. Scoped per product (e.g.
# PRODUCT_DB_<PRODUCT>_SSL_MODE); unset for local dev/test (plain Postgres).
def _apply_product_db_ssl_options(db: str, options: dict) -> None:
    ssl_mode = os.getenv(f"PRODUCT_DB_{db.upper()}_SSL_MODE")
    ssl_root_cert = os.getenv(f"PRODUCT_DB_{db.upper()}_SSL_ROOT_CERT")
    if ssl_mode:
        options["sslmode"] = ssl_mode
    if ssl_root_cert:
        options["sslrootcert"] = ssl_root_cert


# Fail-fast circuit breaker for product databases. When a product DB is
# unreachable, the custom backend raises immediately on connect instead of
# blocking the worker on `connect_timeout`, so one product's outage can't
# exhaust the shared worker pool. See posthog/db_circuit_breaker.py.
PRODUCT_DB_FAIL_OPEN_ENGINE = "posthog.db_backends.failopen"
PRODUCT_DB_CIRCUIT_BREAKER_ENABLED: bool = get_from_env(
    "PRODUCT_DB_CIRCUIT_BREAKER_ENABLED", not TEST, type_cast=str_to_bool
)
PRODUCT_DB_CIRCUIT_BREAKER_FAILURE_THRESHOLD: int = get_from_env(
    "PRODUCT_DB_CIRCUIT_BREAKER_FAILURE_THRESHOLD", 3, type_cast=int
)
PRODUCT_DB_CIRCUIT_BREAKER_COOLDOWN_SECONDS: int = get_from_env(
    "PRODUCT_DB_CIRCUIT_BREAKER_COOLDOWN_SECONDS", 30, type_cast=int
)
PRODUCT_DB_CIRCUIT_BREAKER_PROBE_TIMEOUT_SECONDS: int = get_from_env(
    "PRODUCT_DB_CIRCUIT_BREAKER_PROBE_TIMEOUT_SECONDS", 5, type_cast=int
)
PRODUCT_DB_CIRCUIT_BREAKER_WINDOW_SECONDS: int = get_from_env(
    "PRODUCT_DB_CIRCUIT_BREAKER_WINDOW_SECONDS", 30, type_cast=int
)

for route in product_routes:
    if route.database in configured_product_databases:
        continue

    db = route.database
    writer_env = f"PRODUCT_DB_{db.upper()}_WRITER_URL"
    reader_env = f"PRODUCT_DB_{db.upper()}_READER_URL"
    writer_alias = f"{db}_db_writer"
    reader_alias = f"{db}_db_reader"

    writer_url = os.getenv(writer_env)
    if not writer_url and DEBUG and not TEST:
        writer_url = f"postgres://{PG_USER}:{PG_PASSWORD}@{PG_HOST}:{PG_PORT}/posthog_{db}"
    elif not writer_url and TEST:
        writer_url = f"postgres://{PG_USER}:{PG_PASSWORD}@{PG_HOST}:{PG_PORT}/{PG_DATABASE}_{db}"

    if not writer_url:
        continue

    PRODUCT_DB_WRITER_URLS[db] = writer_url
    DATABASES[writer_alias] = dict(dj_database_url.parse(writer_url, conn_max_age=0))
    DATABASES[writer_alias].setdefault("OPTIONS", {})["connect_timeout"] = 3
    DATABASES[writer_alias]["ENGINE"] = PRODUCT_DB_FAIL_OPEN_ENGINE

    reader_url = os.getenv(reader_env, writer_url)
    DATABASES[reader_alias] = dict(dj_database_url.parse(reader_url, conn_max_age=0))
    DATABASES[reader_alias].setdefault("OPTIONS", {})["connect_timeout"] = 3
    DATABASES[reader_alias]["ENGINE"] = PRODUCT_DB_FAIL_OPEN_ENGINE

    if TEST:
        # Skip the global migration-graph walk during test DB setup. Without
        # `MIGRATE: False`, Django's `create_test_db` calls `migrate --database
        # <alias>` with no app filter, which walks the full ~1300-migration
        # graph for `state_forwards` on every alias — even though
        # `ProductDBRouter.allow_migrate` gates DDL to just the owning product
        # app. The state-machine walk runs regardless of the router and burns
        # ~5 min per affected shard on a fresh test DB.
        #
        # `MIGRATE: False` makes `create_test_db` skip migrations and fall
        # through to `run_syncdb=True`, which creates tables directly from the
        # current model definitions for any app that `allow_migrate` permits.
        # For Django-owned product DBs (`managed=True` models), that yields
        # the same final-schema tables in milliseconds instead of minutes.
        #
        # Reader shares the writer's test database so reads inside a write
        # transaction see uncommitted data.
        DATABASES[writer_alias]["TEST"] = {"MIGRATE": False, "DEPENDENCIES": []}
        DATABASES[reader_alias]["TEST"] = {"MIRROR": writer_alias}

    if DISABLE_SERVER_SIDE_CURSORS:
        DATABASES[writer_alias]["DISABLE_SERVER_SIDE_CURSORS"] = True
        DATABASES[reader_alias]["DISABLE_SERVER_SIDE_CURSORS"] = True

    # Direct connection for migrations (bypasses PgBouncer). Only registered
    # when the env var is explicitly set — in dev/test there's no PgBouncer,
    # so migrations use the writer alias directly.
    direct_env = f"PRODUCT_DB_{db.upper()}_DIRECT_URL"
    direct_url = os.getenv(direct_env)
    if direct_url:
        direct_alias = f"{db}_db_direct"
        DATABASES[direct_alias] = dict(dj_database_url.parse(direct_url, conn_max_age=0))
        DATABASES[direct_alias].setdefault("OPTIONS", {})["connect_timeout"] = 10
        DATABASES[direct_alias]["OPTIONS"]["options"] = _migration_lock_timeout_option
        _apply_product_db_ssl_options(db, DATABASES[direct_alias]["OPTIONS"])
        if DISABLE_SERVER_SIDE_CURSORS:
            DATABASES[direct_alias]["DISABLE_SERVER_SIDE_CURSORS"] = True

    configured_product_databases.add(db)

if configured_product_databases:
    DATABASE_ROUTERS.insert(0, "posthog.product_db_router.ProductDBRouter")

# Opt-in to using the read replica
# Models using this will likely see better query latency, and better performance.
# Immediately reading after writing may not return consistent data if done in <100ms
# Pass in model classnames that should use the read replica

# Note: Regardless of settings, cursor usage will use the default DB unless otherwise specified.
# Database routers route models!
replica_opt_in = os.environ.get("READ_REPLICA_OPT_IN", "")
READ_REPLICA_OPT_IN: list[str] = get_list(replica_opt_in)

# Xdist Settings
# When running concurrent tests, PYTEST_XDIST_WORKER gets set to "gw0" ... "gwN"
# We use this setting to create multiple databases to achieve test isolation
PYTEST_XDIST_WORKER: str | None = os.getenv("PYTEST_XDIST_WORKER")
PYTEST_XDIST_WORKER_NUM: int | None = None
SUFFIX = ""
XDIST_SUFFIX = ""
try:
    if PYTEST_XDIST_WORKER is not None:
        XDIST_SUFFIX = f"_{PYTEST_XDIST_WORKER}"
        PYTEST_XDIST_WORKER_NUM = int("".join([x for x in PYTEST_XDIST_WORKER if x.isdigit()]))
except:
    pass

if IN_EVAL_TESTING:
    # AI evals get their own database, as they fully reuse the DB between runs and only reset once per day, for perf
    SUFFIX = "_ai_eval" + XDIST_SUFFIX
elif TEST:
    SUFFIX = "_test" + XDIST_SUFFIX

# Clickhouse Settings

CLICKHOUSE_TEST_DB: str = "posthog" + SUFFIX

CLICKHOUSE_HOST: str = os.getenv("CLICKHOUSE_HOST", "clickhouse")
CLICKHOUSE_LOGS_HOST: str = os.getenv("CLICKHOUSE_LOGS_HOST", "clickhouse")
CLICKHOUSE_OFFLINE_CLUSTER_HOST: str | None = os.getenv("CLICKHOUSE_OFFLINE_CLUSTER_HOST", None)
# Where queries from projects on the native events table connect. Unset keeps them on the hosts above.
CLICKHOUSE_EVENTS_ONLINE_HOST: str | None = os.getenv("CLICKHOUSE_EVENTS_ONLINE_HOST", None)
CLICKHOUSE_EVENTS_OFFLINE_HOST: str | None = os.getenv("CLICKHOUSE_EVENTS_OFFLINE_HOST", None)
# Where batch exports that read events_recent or distributed_events_recent connect. Unset keeps them on the hosts above.
CLICKHOUSE_BATCH_EXPORTS_HOST: str | None = os.getenv("CLICKHOUSE_BATCH_EXPORTS_HOST", None)
# Workload that Workload.DEFAULT resolves to in this process. Celery tasks switch to OFFLINE per task.
# Temporal workers and Dagster set OFFLINE so background queries are tagged with where they run.
CLICKHOUSE_DEFAULT_WORKLOAD: str = os.getenv("CLICKHOUSE_DEFAULT_WORKLOAD", "ONLINE")
CLICKHOUSE_MIGRATIONS_HOST: str = os.getenv("CLICKHOUSE_MIGRATIONS_HOST", CLICKHOUSE_HOST)
CLICKHOUSE_ENDPOINTS_HOST: str = os.getenv("CLICKHOUSE_ENDPOINTS_HOST", CLICKHOUSE_HOST)
CLICKHOUSE_USER: str = os.getenv("CLICKHOUSE_USER", "default")
CLICKHOUSE_PASSWORD: str = os.getenv("CLICKHOUSE_PASSWORD", "")
# Path to a file holding the live password. When set, it is read fresh per pool checkout so a
# rotated short-lived token is used without a restart. CLICKHOUSE_PASSWORD is the fallback when
# the file is missing or empty. Per-user files use CLICKHOUSE_<USER>_PASSWORD_FILE.
# Unset by default, and left unset on purpose: the deployment sets it per user only when that user
# is migrated to token auth, so native pools keep using the static password until then.
CLICKHOUSE_PASSWORD_FILE: str | None = os.getenv("CLICKHOUSE_PASSWORD_FILE", None)
CLICKHOUSE_DATABASE: str = CLICKHOUSE_TEST_DB if TEST else os.getenv("CLICKHOUSE_DATABASE", "default")
CLICKHOUSE_CLUSTER: str = os.getenv("CLICKHOUSE_CLUSTER", "posthog")
CLICKHOUSE_MIGRATIONS_CLUSTER: str = os.getenv("CLICKHOUSE_MIGRATIONS_CLUSTER", "posthog_migrations")
CLICKHOUSE_SATELLITE_CLUSTERS: list[str] = [
    s.strip() for s in os.getenv("CLICKHOUSE_SATELLITE_CLUSTERS", "ai_events,aux,ops,sessions").split(",") if s.strip()
]
CLICKHOUSE_CA: str | None = os.getenv("CLICKHOUSE_CA", None)
CLICKHOUSE_SECURE: bool = get_from_env("CLICKHOUSE_SECURE", not TEST and not DEBUG, type_cast=str_to_bool)
CLICKHOUSE_VERIFY: bool = get_from_env("CLICKHOUSE_VERIFY", True, type_cast=str_to_bool)
CLICKHOUSE_ENABLE_STORAGE_POLICY: bool = get_from_env("CLICKHOUSE_ENABLE_STORAGE_POLICY", False, type_cast=str_to_bool)
CLICKHOUSE_SINGLE_SHARD_CLUSTER: str = os.getenv("CLICKHOUSE_SINGLE_SHARD_CLUSTER", "posthog_single_shard")
CLICKHOUSE_WRITABLE_CLUSTER: str = os.getenv("CLICKHOUSE_WRITABLE_CLUSTER", "posthog_writable")
CLICKHOUSE_PRIMARY_REPLICA_CLUSTER: str = os.getenv("CLICKHOUSE_PRIMARY_REPLICA_CLUSTER", "posthog_primary_replica")
CLICKHOUSE_AUX_CLUSTER: str = os.getenv("CLICKHOUSE_AUX_CLUSTER", "aux")
CLICKHOUSE_AI_EVENTS_CLUSTER: str = os.getenv("CLICKHOUSE_AI_EVENTS_CLUSTER", "ai_events")
# The cluster the native-JSON events tables are rolled out on. Named here so the deletion
# registry can say where a storage table lives; whether a given deployment can reach it is
# decided by probing the hosts, not by comparing this against the handle's cluster.
CLICKHOUSE_EVENTS_CLUSTER: str = os.getenv("CLICKHOUSE_EVENTS_CLUSTER", "events")
# The cluster behind CLICKHOUSE_BATCH_EXPORTS_HOST. A client connected to that host names it in ON CLUSTER and
# clusterAllReplicas lookups, because the nodes of that cluster do not run queries of the main cluster.
CLICKHOUSE_BATCH_EXPORTS_CLUSTER: str = os.getenv("CLICKHOUSE_BATCH_EXPORTS_CLUSTER", "batch_exports")
# The cluster that stores sharded_flag_evaluations. The deletion registry builds a handle for it, like the events
# cluster above. Probing the hosts decides whether a deployment can reach it.
CLICKHOUSE_FLAGS_CLUSTER: str = os.getenv("CLICKHOUSE_FLAGS_CLUSTER", "flags")
# CI uses this to run the test suite against both schemas. Production reads use the instance settings.
CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA: bool = TEST and get_from_env(
    "CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA", False, type_cast=str_to_bool
)
# query_log_archive's single data table lives on the OPS cluster; every cluster's
# Distributed read/write tables route to it via this cluster name.
CLICKHOUSE_OPS_CLUSTER: str = os.getenv("CLICKHOUSE_OPS_CLUSTER", "ops")
# In deployed cloud, the live raw_sessions_v3 MergeTree is on this satellite cluster.
CLICKHOUSE_SESSIONS_CLUSTER: str = os.getenv("CLICKHOUSE_SESSIONS_CLUSTER", "sessions")
# Opt-in flag for the multinode ClickHouse smoke-test stack. When true, migrations
# respect their declared NodeRole(s) instead of being collapsed to NodeRole.ALL,
# so a per-cluster topology can actually exercise routing.
MULTINODE_CLICKHOUSE: bool = get_from_env("MULTINODE_CLICKHOUSE", False, type_cast=str_to_bool)
CLICKHOUSE_FALLBACK_CANCEL_QUERY_ON_CLUSTER = get_from_env(
    "CLICKHOUSE_FALLBACK_CANCEL_QUERY_ON_CLUSTER", default=False, type_cast=str_to_bool
)

CLICKHOUSE_USE_HTTP: str = get_from_env("CLICKHOUSE_USE_HTTP", False, type_cast=str_to_bool)
CLICKHOUSE_USE_HTTP_PER_TEAM = set[int]([])
with suppress(Exception):
    as_json = json.loads(os.getenv("CLICKHOUSE_USE_HTTP_PER_TEAM", "[]"))
    CLICKHOUSE_USE_HTTP_PER_TEAM = {int(v) for v in as_json}

QUERYSERVICE_HOST: str = get_from_env("QUERYSERVICE_HOST", CLICKHOUSE_HOST)
QUERYSERVICE_SECURE: bool = get_from_env("QUERYSERVICE_SECURE", CLICKHOUSE_SECURE, type_cast=str_to_bool)
QUERYSERVICE_VERIFY: bool = get_from_env("QUERYSERVICE_VERIFY", CLICKHOUSE_VERIFY, type_cast=str_to_bool)

CLICKHOUSE_CONN_POOL_MIN: int = get_from_env("CLICKHOUSE_CONN_POOL_MIN", 20, type_cast=int)
CLICKHOUSE_CONN_POOL_MAX: int = get_from_env("CLICKHOUSE_CONN_POOL_MAX", 1000, type_cast=int)

# Connection to the autoresearch test cluster, used by the query-performance
# autoresearch proxy. Unset host fails closed at the call site.
CLICKHOUSE_TEST_CLUSTER_HOST: str = os.getenv("CLICKHOUSE_TEST_CLUSTER_HOST", "")
CLICKHOUSE_TEST_CLUSTER_DATABASE: str = os.getenv("CLICKHOUSE_TEST_CLUSTER_DATABASE", "")
CLICKHOUSE_TEST_CLUSTER_USER: str = os.getenv("CLICKHOUSE_TEST_CLUSTER_USER", "")
CLICKHOUSE_TEST_CLUSTER_PASSWORD: str = os.getenv("CLICKHOUSE_TEST_CLUSTER_PASSWORD", "")
CLICKHOUSE_TEST_CLUSTER_SECURE: bool = get_from_env(
    "CLICKHOUSE_TEST_CLUSTER_SECURE", not TEST and not DEBUG, type_cast=str_to_bool
)
CLICKHOUSE_TEST_CLUSTER_CA: str | None = os.getenv("CLICKHOUSE_TEST_CLUSTER_CA", None)
CLICKHOUSE_TEST_CLUSTER_VERIFY: bool = get_from_env("CLICKHOUSE_TEST_CLUSTER_VERIFY", True, type_cast=str_to_bool)

CLICKHOUSE_STABLE_HOST: str = get_from_env("CLICKHOUSE_STABLE_HOST", CLICKHOUSE_HOST)
# If enabled, some queries will use system.cluster table to query each shard
CLICKHOUSE_ALLOW_PER_SHARD_EXECUTION: bool = get_from_env(
    "CLICKHOUSE_ALLOW_PER_SHARD_EXECUTION", False, type_cast=str_to_bool
)

CLICKHOUSE_METRICS_CLUSTER: str = os.getenv("CLICKHOUSE_METRICS_CLUSTER", "metrics")
CLICKHOUSE_LOGS_CLUSTER: str = os.getenv("CLICKHOUSE_LOGS_CLUSTER", "posthog_single_shard")
# The name the logs cluster answers to from the ingestion-events nodes, which host the logs Kafka
# table and the Distributed front that writes into it. Cloud names it the same from both sides, so it
# defaults to CLICKHOUSE_LOGS_CLUSTER; the local multinode stack does not, and sets this explicitly.
CLICKHOUSE_LOGS_WRITE_CLUSTER: str = os.getenv("CLICKHOUSE_LOGS_WRITE_CLUSTER", CLICKHOUSE_LOGS_CLUSTER)


def password_file_from_env(name: str, inherited: str) -> str:
    # A token file wins over a password, so a connection that sets its own password inherits no file.
    return os.getenv(name, "" if name.removesuffix("_FILE") in os.environ else inherited)


CLICKHOUSE_LOGS_CLUSTER_HOST: str = os.getenv("CLICKHOUSE_LOGS_CLUSTER_HOST", "localhost")
CLICKHOUSE_LOGS_CLUSTER_PORT: str = os.getenv("CLICKHOUSE_LOGS_CLUSTER_PORT", "9000")
CLICKHOUSE_LOGS_CLUSTER_USER: str = os.getenv("CLICKHOUSE_LOGS_CLUSTER_USER", "default")
CLICKHOUSE_LOGS_CLUSTER_PASSWORD: str = os.getenv("CLICKHOUSE_LOGS_CLUSTER_PASSWORD", "")
CLICKHOUSE_LOGS_CLUSTER_PASSWORD_FILE: str = os.getenv("CLICKHOUSE_LOGS_CLUSTER_PASSWORD_FILE", "")
CLICKHOUSE_LOGS_CLUSTER_DATABASE: str = (
    CLICKHOUSE_TEST_DB if TEST else os.getenv("CLICKHOUSE_LOGS_DATABASE", CLICKHOUSE_DATABASE)
)
CLICKHOUSE_LOGS_CLUSTER_SECURE: bool = get_from_env(
    "CLICKHOUSE_LOGS_CLUSTER_SECURE", not TEST and not DEBUG, type_cast=str_to_bool
)
# The metrics cluster serves Workload.METRICS reads. Every setting falls back to the logs cluster's, which holds the
# same metrics4 tables, so reads stay on the logs cluster until a deployment sets CLICKHOUSE_METRICS_CLUSTER_HOST.
CLICKHOUSE_METRICS_CLUSTER_HOST: str = os.getenv("CLICKHOUSE_METRICS_CLUSTER_HOST", CLICKHOUSE_LOGS_CLUSTER_HOST)
CLICKHOUSE_METRICS_CLUSTER_PORT: str = os.getenv("CLICKHOUSE_METRICS_CLUSTER_PORT", CLICKHOUSE_LOGS_CLUSTER_PORT)
CLICKHOUSE_METRICS_CLUSTER_USER: str = os.getenv("CLICKHOUSE_METRICS_CLUSTER_USER", CLICKHOUSE_LOGS_CLUSTER_USER)
CLICKHOUSE_METRICS_CLUSTER_PASSWORD: str = os.getenv(
    "CLICKHOUSE_METRICS_CLUSTER_PASSWORD", CLICKHOUSE_LOGS_CLUSTER_PASSWORD
)
CLICKHOUSE_METRICS_CLUSTER_PASSWORD_FILE: str = password_file_from_env(
    "CLICKHOUSE_METRICS_CLUSTER_PASSWORD_FILE", CLICKHOUSE_LOGS_CLUSTER_PASSWORD_FILE
)
CLICKHOUSE_METRICS_CLUSTER_DATABASE: str = (
    CLICKHOUSE_TEST_DB if TEST else os.getenv("CLICKHOUSE_METRICS_DATABASE", CLICKHOUSE_LOGS_CLUSTER_DATABASE)
)
CLICKHOUSE_METRICS_CLUSTER_SECURE: bool = get_from_env(
    "CLICKHOUSE_METRICS_CLUSTER_SECURE", CLICKHOUSE_LOGS_CLUSTER_SECURE, type_cast=str_to_bool
)
CLICKHOUSE_LOGS_ENABLE_STORAGE_POLICY: bool = get_from_env(
    "CLICKHOUSE_LOGS_ENABLE_STORAGE_POLICY", False, type_cast=str_to_bool
)

# Snuffle, the PromQL/LogQL bridge deployed next to the logs cluster, backs the Prometheus- and
# Loki-compatible query endpoints. Leaving the URL empty turns those endpoints off. Snuffle passes
# the Basic credential straight through to ClickHouse, so it defaults to the logs cluster user.
SNUFFLE_APM_URL: str = os.getenv("SNUFFLE_APM_URL", "")
SNUFFLE_APM_USER: str = os.getenv("SNUFFLE_APM_USER", CLICKHOUSE_LOGS_CLUSTER_USER)
SNUFFLE_APM_PASSWORD: str = os.getenv("SNUFFLE_APM_PASSWORD", CLICKHOUSE_LOGS_CLUSTER_PASSWORD)
SNUFFLE_APM_PASSWORD_FILE: str = password_file_from_env(
    "SNUFFLE_APM_PASSWORD_FILE", CLICKHOUSE_LOGS_CLUSTER_PASSWORD_FILE
)
SNUFFLE_APM_TIMEOUT_SECONDS: int = get_from_env("SNUFFLE_APM_TIMEOUT_SECONDS", 60, type_cast=int)
# PromQL goes to the Snuffle next to the metrics cluster. Each setting falls back to the logs Snuffle's, which
# reads the same metrics4 tables, so PromQL stays there until a deployment sets SNUFFLE_METRICS_URL.
SNUFFLE_METRICS_URL: str = os.getenv("SNUFFLE_METRICS_URL", SNUFFLE_APM_URL)
SNUFFLE_METRICS_USER: str = os.getenv("SNUFFLE_METRICS_USER", SNUFFLE_APM_USER)
SNUFFLE_METRICS_PASSWORD: str = os.getenv("SNUFFLE_METRICS_PASSWORD", SNUFFLE_APM_PASSWORD)
SNUFFLE_METRICS_PASSWORD_FILE: str = password_file_from_env("SNUFFLE_METRICS_PASSWORD_FILE", SNUFFLE_APM_PASSWORD_FILE)
# The Prometheus API's upstream timeout. It stays below Grafana's default 30s data source timeout, so a slow query
# returns the proxy's 504 instead of being aborted by the client.
SNUFFLE_METRICS_TIMEOUT_SECONDS: int = get_from_env("SNUFFLE_METRICS_TIMEOUT_SECONDS", 25, type_cast=int)

CLICKHOUSE_KAFKA_NAMED_COLLECTION: str = os.getenv("CLICKHOUSE_KAFKA_NAMED_COLLECTION", "msk_cluster")
CLICKHOUSE_KAFKA_WARPSTREAM_INGESTION_NAMED_COLLECTION: str = os.getenv(
    "CLICKHOUSE_KAFKA_WARPSTREAM_INGESTION_NAMED_COLLECTION", "warpstream_ingestion"
)
CLICKHOUSE_KAFKA_WARPSTREAM_REPLAY_NAMED_COLLECTION: str = os.getenv(
    "CLICKHOUSE_KAFKA_WARPSTREAM_REPLAY_NAMED_COLLECTION", "warpstream_replay"
)
CLICKHOUSE_KAFKA_WARPSTREAM_SHARED_NAMED_COLLECTION: str = os.getenv(
    "CLICKHOUSE_KAFKA_WARPSTREAM_SHARED_NAMED_COLLECTION", "warpstream_shared"
)
CLICKHOUSE_KAFKA_WARPSTREAM_CYCLOTRON_NAMED_COLLECTION: str = os.getenv(
    "CLICKHOUSE_KAFKA_WARPSTREAM_CYCLOTRON_NAMED_COLLECTION", "warpstream_cyclotron"
)

# Per-team settings used for client/pool connection parameters. Note that this takes precedence over any workload-based
# routing. Keys should be strings, not numbers.
try:
    CLICKHOUSE_PER_TEAM_SETTINGS: dict = json.loads(os.getenv("CLICKHOUSE_PER_TEAM_SETTINGS", "{}"))
except Exception:
    CLICKHOUSE_PER_TEAM_SETTINGS = {}

# Per-team settings used for query execution. Keys should be strings, not numbers.
try:
    CLICKHOUSE_PER_TEAM_QUERY_SETTINGS: dict = json.loads(os.getenv("CLICKHOUSE_PER_TEAM_QUERY_SETTINGS", "{}"))
except Exception:
    CLICKHOUSE_PER_TEAM_QUERY_SETTINGS = {}


# Set of teams querying the data before we switched to new limits
API_QUERIES_LEGACY_TEAM_LIST: Optional[set[int]] = None
with suppress(Exception):
    as_json = json.loads(get_from_env("API_QUERIES_LEGACY_TEAM_LIST"))
    API_QUERIES_LEGACY_TEAM_LIST = {int(v) for v in as_json}

# Per-team API /query concurrent limits, e.g. {"2": 7}
API_QUERIES_PER_TEAM: dict[int, int] = {}
with suppress(Exception):
    as_json = json.loads(os.getenv("API_QUERIES_PER_TEAM", "{}"))
    API_QUERIES_PER_TEAM = {int(k): int(v) for k, v in as_json.items()}

# Fleet-wide, unlike ClickHouse's per-node max_concurrent_queries_for_user, so keep it at or below
# that user's per-node value for the bound to mean anything.
CLICKHOUSE_LLM_ANALYTICS_MAX_CONCURRENT_QUERIES: int = get_from_env(
    "CLICKHOUSE_LLM_ANALYTICS_MAX_CONCURRENT_QUERIES", 8, type_cast=int
)

_clickhouse_http_protocol = "http://"
_clickhouse_http_port = "8123"
if CLICKHOUSE_SECURE:
    _clickhouse_http_protocol = "https://"
    _clickhouse_http_port = "8443"

CLICKHOUSE_HTTP_URL: str = f"{_clickhouse_http_protocol}{CLICKHOUSE_HOST}:{_clickhouse_http_port}/"

CLICKHOUSE_OFFLINE_HTTP_URL: str = (
    f"{_clickhouse_http_protocol}{CLICKHOUSE_OFFLINE_CLUSTER_HOST}:{_clickhouse_http_port}/"
)

if TEST or DEBUG or os.getenv("CLICKHOUSE_OFFLINE_CLUSTER_HOST", None) is None:
    # When testing, there is no offline cluster.
    # Also in EU, there is no offline cluster.
    CLICKHOUSE_OFFLINE_HTTP_URL = CLICKHOUSE_HTTP_URL

CLICKHOUSE_EVENTS_ONLINE_HTTP_URL: str | None = (
    f"{_clickhouse_http_protocol}{CLICKHOUSE_EVENTS_ONLINE_HOST}:{_clickhouse_http_port}/"
    if CLICKHOUSE_EVENTS_ONLINE_HOST
    else None
)
CLICKHOUSE_EVENTS_OFFLINE_HTTP_URL: str | None = (
    f"{_clickhouse_http_protocol}{CLICKHOUSE_EVENTS_OFFLINE_HOST}:{_clickhouse_http_port}/"
    if CLICKHOUSE_EVENTS_OFFLINE_HOST
    else None
)
CLICKHOUSE_BATCH_EXPORTS_HTTP_URL: str | None = (
    f"{_clickhouse_http_protocol}{CLICKHOUSE_BATCH_EXPORTS_HOST}:{_clickhouse_http_port}/"
    if CLICKHOUSE_BATCH_EXPORTS_HOST
    else None
)

READONLY_CLICKHOUSE_USER: str | None = os.getenv("READONLY_CLICKHOUSE_USER", None)
READONLY_CLICKHOUSE_PASSWORD: str | None = os.getenv("READONLY_CLICKHOUSE_PASSWORD", None)


# A list of tokens for which events should be sent to the historical topic
# TODO: possibly remove this and replace with something that provides the
# separation of concerns between realtime and historical ingestion but without
# needing to have a deploy.
TOKENS_HISTORICAL_DATA = os.getenv("TOKENS_HISTORICAL_DATA", "").split(",")

# The last case happens when someone upgrades Heroku but doesn't have Redis installed yet. Collectstatic gets called before we can provision Redis.
if TEST or DEBUG or IS_COLLECT_STATIC:
    if PYTEST_XDIST_WORKER_NUM is not None:
        REDIS_URL = os.getenv("REDIS_URL", f"redis://redis7/{PYTEST_XDIST_WORKER_NUM}")
    else:
        REDIS_URL = os.getenv("REDIS_URL", "redis://redis7/")
else:
    REDIS_URL = os.getenv("REDIS_URL", "")

if not REDIS_URL and get_from_env("POSTHOG_REDIS_HOST", ""):
    REDIS_URL = "redis://:{}@{}:{}/".format(
        os.getenv("POSTHOG_REDIS_PASSWORD", ""),
        os.getenv("POSTHOG_REDIS_HOST", ""),
        os.getenv("POSTHOG_REDIS_PORT", "6379"),
    )

SESSION_RECORDING_REDIS_URL = REDIS_URL

if get_from_env("POSTHOG_SESSION_RECORDING_REDIS_HOST", ""):
    SESSION_RECORDING_REDIS_URL = "redis://{}:{}/".format(
        os.getenv("POSTHOG_SESSION_RECORDING_REDIS_HOST", ""),
        os.getenv("POSTHOG_SESSION_RECORDING_REDIS_PORT", "6379"),
    )

REPLAY_VISION_REDIS_URL = REDIS_URL

if get_from_env("POSTHOG_REPLAY_VISION_REDIS_HOST", ""):
    REPLAY_VISION_REDIS_URL = "redis://{}:{}/".format(
        os.getenv("POSTHOG_REPLAY_VISION_REDIS_HOST", ""),
        os.getenv("POSTHOG_REPLAY_VISION_REDIS_PORT", "6379"),
    )


if not REDIS_URL:
    raise ImproperlyConfigured(
        "Env var REDIS_URL or POSTHOG_REDIS_HOST is absolutely required to run this software.\n"
        "If upgrading from PostHog 1.0.10 or earlier, see here: "
        "https://posthog.com/docs/deployment/upgrading-posthog#upgrading-from-before-1011"
    )

# Socket timeouts for the central Redis clients (posthog/redis.py). The connect timeout is kept
# small so a dead node fails fast. The read timeout must comfortably exceed the largest server-side
# blocking window on the central client, which is a 15s XREAD BLOCK (notebooks collab_stream);
# 20s leaves margin so blocking stream reads never spuriously time out.
REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS: float = get_from_env("REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS", 3.0, type_cast=float)
REDIS_SOCKET_TIMEOUT_SECONDS: float = get_from_env("REDIS_SOCKET_TIMEOUT_SECONDS", 20.0, type_cast=float)

# Controls whether the ZstdCompressor is used for Redis compression when writing to Redis.
# The ZstdCompressor uses zstd compression and can cope with compressed and uncompressed reading at the same time
USE_REDIS_COMPRESSION = get_from_env("USE_REDIS_COMPRESSION", True, type_cast=str_to_bool)

# AWS ElastiCache supports "reader" endpoints.
# See "Finding a Redis (Cluster Mode Disabled) Cluster's Endpoints (Console)"
# on https://docs.aws.amazon.com/AmazonElastiCache/latest/red-ug/Endpoints.html#Endpoints.Find.Redis
# A reader endpoint distributes read-only connections across all replicas in the cluster.
# ElastiCache manages updating which nodes are used if a replica is failed-over to primary
# so that we don't have to worry about changing config.
REDIS_READER_URL = os.getenv("REDIS_READER_URL", None)

# Ingestion is now using a separate Redis cluster for better resource isolation.
# Django and plugin-server currently communicate via the reload-plugins Redis
# pubsub channel, pushed to when plugin configs change.
# We should move away to a different communication channel and remove this.
PLUGINS_RELOAD_REDIS_URL = os.getenv("PLUGINS_RELOAD_REDIS_URL", REDIS_URL)

CDP_API_URL = get_from_env("CDP_API_URL", "")

if not CDP_API_URL:
    CDP_API_URL = (
        "http://localhost:6738" if DEBUG or TEST else "http://ingestion-cdp-api.posthog.svc.cluster.local"
    )  # localhost is correct — plugin server runs on host in dev

# Shared secret for internal API authentication between Django and Node.js services.
# Only the services that make/serve internal calls get this injected, so a missing value must not
# block startup. Defaults to the public dev secret in DEBUG/TEST; elsewhere it defaults to empty and
# internal API requests fail closed at request time (InternalAPIAuthentication) rather than silently
# running on a known-public value. Stripped at load so a mounted secret's trailing newline can't
# cause a spurious mismatch; get_list already strips the fallbacks.
# Do not add new callers or protected endpoints to this shared secret — mint a scoped JWT (see
# RECORDING_API_JWT_SECRET) or add a dedicated per-purpose secret. See .agents/security.md.
LOCAL_DEV_INTERNAL_API_SECRET = "posthog123"
INTERNAL_API_SECRET = get_from_env(
    "INTERNAL_API_SECRET", LOCAL_DEV_INTERNAL_API_SECRET if DEBUG or TEST else ""
).strip()
# Previous secrets still accepted for verification during zero-downtime rotation, newest first.
# Receivers accept INTERNAL_API_SECRET plus these; senders always send INTERNAL_API_SECRET.
INTERNAL_API_SECRET_FALLBACKS = get_list(os.getenv("INTERNAL_API_SECRET_FALLBACKS", ""))

# Scoped JWT keys for the workflows timing-reschedule sweep (Django mints, the plugin server's
# reschedule_parked route verifies) — a per-purpose secret so this caller never touches
# INTERNAL_API_SECRET. Comma-separated, newest first: the first key signs, the plugin server
# verifies against all. Empty outside dev/test, so the sweep fails closed until provisioned.
# The dev/test value must match the plugin server's default (nodejs/src/cdp/config.ts).
WORKFLOWS_RESCHEDULE_JWT_SECRETS = get_list(
    get_from_env("WORKFLOWS_RESCHEDULE_JWT_SECRET", "local-dev-workflows-reschedule-jwt" if DEBUG or TEST else "")
)

# Scoped JWT keys for the workflows cancel routes (invocations/cancel and batch_jobs/:id/cancel).
# Web mints, the plugin server's cancel routes verify. A dedicated key per the scoped-JWT rule
# (one key per caller/callee surface), so cancel from the web tier never carries the reschedule
# sweep's key, and a leak of one can't forge the other. Comma-separated, newest first: the first
# key signs, the plugin server verifies against all. Empty outside dev/test, so the cancel routes
# fail closed until provisioned. The dev/test value must match the plugin server's default
# (nodejs/src/cdp/config.ts).
WORKFLOWS_CANCEL_JWT_SECRETS = get_list(
    get_from_env("WORKFLOWS_CANCEL_JWT_SECRET", "local-dev-workflows-cancel-jwt" if DEBUG or TEST else "")
)

# Scoped JWT keys for the workflow step resume route (a finished task run waking the workflow
# step that dispatched it). The Celery and Temporal workers mint, the plugin server verifies.
# Its own key per the one-key-per-surface rule above. Comma-separated, newest first. Empty
# outside dev/test, in which case the wake falls back to the `$workflow_step_resume` internal
# event. The dev/test value must match the plugin server's default (nodejs/src/cdp/config.ts).
WORKFLOWS_STEP_RESUME_JWT_SECRETS = get_list(
    get_from_env("WORKFLOWS_STEP_RESUME_JWT_SECRET", "local-dev-workflows-step-resume-jwt" if DEBUG or TEST else "")
)

# Scoped JWT keys for the transactional email route (an API call sending one email from a message
# template). The web tier mints, the plugin server verifies. Its own key per the one-key-per-surface
# rule above. Comma-separated, newest first. Empty outside dev/test, so sends fail closed until
# provisioned. The dev/test value must match the plugin server's default (nodejs/src/cdp/config.ts).
WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRETS = get_list(
    get_from_env(
        "WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET",
        "local-dev-workflows-transactional-email-jwt" if DEBUG or TEST else "",
    )
)

# Scoped JWT keys for the plugin server's Liquid validation route. Empty outside dev skips the check, and
# tests leave it empty so a save makes no network call. The dev value must match the plugin server's default.
CDP_LIQUID_VALIDATE_JWT_SECRETS = get_list(
    get_from_env("CDP_LIQUID_VALIDATE_JWT_SECRET", "local-dev-cdp-liquid-validate-jwt" if DEBUG and not TEST else "")
)


# Keys for the HMAC that identifies a secret input value in SecretOriginBinding rows. Django and the
# plugin server must hold the same list. Comma-separated, newest first: the first key writes rows,
# every key finds them. Empty outside dev/test, so no binding is written until provisioned. Rotate
# in two deploys: append the new key, then move it first once every process holds it, because a
# process on the old list cannot find rows written under a key it lacks.
def secret_fingerprint_keys(raw: str) -> list[str]:
    # A stray comma or a blank value must read as no key, never as an empty HMAC key.
    return [key for key in get_list(raw) if key]


CDP_SECRET_FINGERPRINT_KEYS = secret_fingerprint_keys(
    get_from_env("CDP_SECRET_FINGERPRINT_KEYS", "local-dev-cdp-secret-fingerprint-key" if DEBUG or TEST else "")
)

# Signs the tokens a workflow's "Create AI task" action calls back with. The dev/test value
# must match the plugin server's minting default so local workflows work with no setup.
TASKS_CREATE_JWT_SECRETS = get_list(
    get_from_env("TASKS_CREATE_JWT_SECRET", "local-dev-tasks-create-jwt" if DEBUG or TEST else "")
)

# Signs the tokens a workflow's "Run scout" action calls back with. Its own key rather than
# TASKS_CREATE_JWT_SECRETS — see products/workflows/backend/service_jwt.py for why. The dev/test
# value must match the plugin server's minting default.
WORKFLOW_SCOUT_RUN_JWT_SECRETS = get_list(
    get_from_env("WORKFLOW_SCOUT_RUN_JWT_SECRET", "local-dev-workflow-scout-run-jwt" if DEBUG or TEST else "")
)

# Signs the tokens a workflow's "Classify with AI" action calls back with. The dev/test value
# must match the plugin server's minting default.
WORKFLOW_CLASSIFY_JWT_SECRETS = get_list(
    get_from_env("WORKFLOW_CLASSIFY_JWT_SECRET", "local-dev-workflow-classify-jwt" if DEBUG or TEST else "")
)

# Signs the tokens a workflow's Replay Vision step calls back with. Its own
# key for the same reason as the scout one. The dev/test value must match the plugin server's minting default.
WORKFLOW_VISION_REQUEST_JWT_SECRETS = get_list(
    get_from_env("WORKFLOW_VISION_REQUEST_JWT_SECRET", "local-dev-workflow-vision-request-jwt" if DEBUG or TEST else "")
)

# Signs the tokens a workflow's "Add to static cohort" step calls back with. The dev/test value
# must match the plugin server's minting default.
WORKFLOW_ADD_TO_STATIC_COHORT_JWT_SECRETS = get_list(
    get_from_env(
        "WORKFLOW_ADD_TO_STATIC_COHORT_JWT_SECRET",
        "local-dev-workflow-add-to-static-cohort-jwt" if DEBUG or TEST else "",
    )
)

# Signs the tokens a workflow's "Opt out of messages" step calls back with. The dev/test value must match the
# plugin server's minting default.
WORKFLOW_MESSAGE_OPT_OUT_JWT_SECRETS = get_list(
    get_from_env(
        "WORKFLOW_MESSAGE_OPT_OUT_JWT_SECRET",
        "local-dev-workflow-message-opt-out-jwt" if DEBUG or TEST else "",
    )
)

# Signs the tokens a workflow's "Message team member on Slack" step calls back with. The dev/test
# value must match the plugin server's minting default.
WORKFLOW_SLACK_DM_TEAM_MEMBER_JWT_SECRETS = get_list(
    get_from_env(
        "WORKFLOW_SLACK_DM_TEAM_MEMBER_JWT_SECRET",
        "local-dev-workflow-slack-dm-team-member-jwt" if DEBUG or TEST else "",
    )
)

# Verifies the scoped JWTs the CDP worker's conversations ticket actions send to the internal
# ticket route (the worker mints, Django verifies; products/conversations/backend/api/internal.py).
# Comma-separated, newest first. Empty outside dev/test, so the internal route rejects every
# request until the secret is provisioned and the worker stays on its legacy auth path (#82564).
CONVERSATIONS_TICKETS_JWT_SECRETS = get_list(
    get_from_env("CONVERSATIONS_TICKETS_JWT_SECRET", "local-dev-conversations-tickets-jwt" if DEBUG or TEST else "")
)

# Account actions and customer task creation share these keys but require distinct JWT audiences.
# The worker mints, Django verifies. Comma-separated, newest first. Empty outside dev/test,
# so scoped routes fail closed until provisioned. Account actions retain their legacy auth
# fallback (#82564). Customer task creation has no fallback.
# The dev/test value must match the worker's default (nodejs/src/cdp/config.ts).
CUSTOMER_ANALYTICS_ACCOUNTS_JWT_SECRETS = get_list(
    get_from_env(
        "CUSTOMER_ANALYTICS_ACCOUNTS_JWT_SECRET", "local-dev-customer-analytics-accounts-jwt" if DEBUG or TEST else ""
    )
)

EMBEDDING_API_URL = get_from_env("EMBEDDING_API_URL", "")

# Used to generate embeddings on the fly, for use with the document embeddings table
if not EMBEDDING_API_URL:
    EMBEDDING_API_URL = "http://localhost:3305" if DEBUG else "http://embedding-api.posthog.svc.cluster.local"

# Dedicated Redis for feature flags
# This allows feature-flags service to have dedicated Redis for better resource isolation
FLAGS_REDIS_URL = os.getenv("FLAGS_REDIS_URL", None)

QUOTA_LIMITING_REDIS_URL = os.getenv("QUOTA_LIMITING_REDIS_URL", None)
QUOTA_LIMITING_REDIS_CLUSTER_ENABLED = get_from_env("QUOTA_LIMITING_REDIS_CLUSTER_ENABLED", True, type_cast=str_to_bool)

# Dedicated Redis for ai-gateway HyperCache reads. In local dev defaults to the
# sibling ai-gateway's valkey (host port 6381) so the gateway-credential blob is
# published where the gateway reads it — zero config for the gateway e2e
# (see bin/setup-gateway-e2e). Prod sets it explicitly; tests leave it unset.
AI_GATEWAY_REDIS_URL = os.getenv("AI_GATEWAY_REDIS_URL", "redis://localhost:6381" if DEBUG and not TEST else None)

TASKS_REDIS_URL = os.getenv("TASKS_REDIS_URL", None)

# Rust feature flags service URL
# This is used to proxy flag evaluation requests to the Rust feature flags service
FEATURE_FLAGS_SERVICE_URL = os.getenv("FEATURE_FLAGS_SERVICE_URL", "http://localhost:3001")

MCP_SERVER_URL: str = get_from_env("MCP_SERVER_URL", "http://localhost:8787/mcp" if DEBUG and not TEST else "")

# Definitions fleet, which serves remote_config (the eval fleet 404s it). Falls back until set per env.
FEATURE_FLAGS_DEFINITIONS_SERVICE_URL = os.getenv("FEATURE_FLAGS_DEFINITIONS_SERVICE_URL", FEATURE_FLAGS_SERVICE_URL)

# Temporary (Rust remote_config port, phase 2): when true, each Django remote_config response is
# shadow-compared against Rust. Off by default; flip per environment to start/stop without a deploy.
# Delete with remote_config_shadow.py at the phase-3 cutover.
REMOTE_CONFIG_SHADOW_ENABLED = get_from_env("REMOTE_CONFIG_SHADOW_ENABLED", False, type_cast=str_to_bool)

# Bearer token for marking Django -> Rust /flags calls as internal (non-billable).
# When set, internal Django callers (toolbar prep, my_flags, evaluation_reasons) pass this
# as `Authorization: Bearer …` so the Rust service skips per-team billing and quota limits.
# Must match `INTERNAL_REQUEST_TOKEN` in the feature-flags service env.
INTERNAL_REQUEST_TOKEN = os.getenv("INTERNAL_REQUEST_TOKEN", "")

FLAGS_CACHE_TTL = int(os.getenv("FLAGS_CACHE_TTL", str(60 * 60 * 24 * 7)))  # 7 days
FLAGS_CACHE_MISS_TTL = int(os.getenv("FLAGS_CACHE_MISS_TTL", str(60 * 60 * 24)))  # 1 day
LLM_PROMPTS_CACHE_TTL = int(os.getenv("LLM_PROMPTS_CACHE_TTL", str(60 * 60 * 24)))  # 1 day
LLM_PROMPTS_CACHE_MISS_TTL = int(os.getenv("LLM_PROMPTS_CACHE_MISS_TTL", str(60 * 5)))  # 5 minutes
# Label entries resolve a mutable pointer, so they get a short TTL as a hard bound on
# staleness when a cache fill races an invalidation (signals stay the fast path).
LLM_PROMPTS_LABEL_CACHE_TTL = int(os.getenv("LLM_PROMPTS_LABEL_CACHE_TTL", str(60)))  # 1 minute

# Newest first: the first key signs, all keys verify. An empty list preserves the old format.
CACHE_SIGNING_KEYS: list[str] = get_list(os.getenv("CACHE_SIGNING_KEYS", ""))
# Enable after every Django deployment has the key and legacy object reads have subsided.
CACHE_REQUIRE_SIGNED_OBJECTS: bool = get_from_env("CACHE_REQUIRE_SIGNED_OBJECTS", False, type_cast=str_to_bool)
if CACHE_REQUIRE_SIGNED_OBJECTS and not CACHE_SIGNING_KEYS:
    raise ImproperlyConfigured("CACHE_REQUIRE_SIGNED_OBJECTS needs at least one key in CACHE_SIGNING_KEYS.")
CACHE_SIGNING_KEY_MIN_LENGTH = 32
if any(len(key) < CACHE_SIGNING_KEY_MIN_LENGTH for key in CACHE_SIGNING_KEYS):
    raise ImproperlyConfigured(
        f"Every key in CACHE_SIGNING_KEYS needs at least {CACHE_SIGNING_KEY_MIN_LENGTH} characters."
    )

SIGNED_PICKLE_SERIALIZER = "posthog.caching.signed_pickle_serializer.SignedPickleSerializer"
CACHE_CLIENT_CLASS = "posthog.caching.refused_value_client.RefusedValueAsMissClient"

CACHES: dict[str, dict[str, Any]] = {
    "default": {
        # IMPORTANT: If any of these settings change, make sure the
        # feature-flags crate is updated accordingly.
        "BACKEND": "django_redis.cache.RedisCache",
        # the django redis default client can be replica aware
        # if location is an array then the first element is the primary
        # and the rest are replicas
        "LOCATION": REDIS_URL if not REDIS_READER_URL else [REDIS_URL, REDIS_READER_URL],
        "OPTIONS": {
            "CLIENT_CLASS": CACHE_CLIENT_CLASS,
            "COMPRESSOR": "posthog.caching.zstd_compressor.ZstdCompressor",
            "SERIALIZER": SIGNED_PICKLE_SERIALIZER,
        },
        "KEY_PREFIX": "posthog",
    }
}

WAREHOUSE_SOURCE_CATALOG_CACHE_CONFIG = {
    **CACHES["default"],
    "OPTIONS": {
        **CACHES["default"]["OPTIONS"],
        "CONNECTION_FACTORY": "products.warehouse_sources.backend.cache.WarehouseSourceCatalogConnectionFactory",
        "SERIALIZER": "django_redis.serializers.json.JSONSerializer",
        "SOCKET_CONNECT_TIMEOUT": 0.2,
        "SOCKET_TIMEOUT": 0.2,
    },
}
CACHES["warehouse_source_catalog"] = WAREHOUSE_SOURCE_CATALOG_CACHE_CONFIG

WORKFLOWS_EMAIL_INFRASTRUCTURE_HEALTH_CACHE_CONFIG = {
    **CACHES["default"],
    "OPTIONS": {
        **CACHES["default"]["OPTIONS"],
        "SERIALIZER": "django_redis.serializers.json.JSONSerializer",
    },
}
CACHES["workflows_email_infrastructure_health"] = WORKFLOWS_EMAIL_INFRASTRUCTURE_HEALTH_CACHE_CONFIG

# Authorization cache reads must use the writer. Reading membership versions and values from
# different replicas can otherwise make a revoked membership appear valid after invalidation.
CACHES["organization_access"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# Cohort dependency reads must see the writes made earlier in the same request: the create path
# writes the new cohort's keys and then reads them back before responding, and a replica-lag miss
# there rescans every cohort of the team inside the request.
CACHES["cohort_dependencies"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# The inbound webhook dedup lease must read what it wrote: the fence in `release()` compares a
# holder token against the value the primary holds, and a replica that still serves the previous
# token would let a run delete a mark a newer run owns.
CACHES["ingress_dedup"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

CACHES["task_artifact_preview"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# Survey site snapshot polls must read the render claim and asset pointer they wrote, or they start duplicate renders.
CACHES["survey_site_snapshot"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# Destination replay claims must read what they wrote: a replica that still serves an
# expired or released claim would let a second sender queue the same replay.
CACHES["cdp_invocation_replay"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# The signup throttle reads its per-IP history, changes it and writes it back under a lock. A lagging
# replica would hand it a stale history, and the write-back would erase another request's reservation.
CACHES["signup_throttle"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# Metrics dashboard tiles wait for one loader to write the variable options and hold a lock while it runs.
# A replica that lags would hide the result and the lock, so another tile would run the same query again.
CACHES["metrics_variable_options"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# Prometheus API usage is deduplicated with SETNX after a query has already succeeded. Short socket
# deadlines keep a stalled Redis from holding the query response; the event is skipped instead.
CACHES["metrics_prometheus_usage"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
    "OPTIONS": {
        **CACHES["default"]["OPTIONS"],
        "SOCKET_CONNECT_TIMEOUT": 0.2,
        "SOCKET_TIMEOUT": 0.2,
    },
}

# Warehouse destination connect tokens are polled right after they are written, and completion claims a
# token with SETNX. A lagging replica would report a fresh token as expired, so read from the writer.
CACHES["warehouse_destination_connect"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# A PostHog Admin result is read once, right after the operation stores it. A lagging replica would report it
# as already shown, and a result can hold a password that the control plane returns only once.
CACHES["admin_console_results"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# The Distinct ID usage report caches ClickHouse rows that staff reload during incidents. JSON, so a read never
# unpickles a value someone with Redis write access placed under the key.
CACHES["distinct_id_usage_report"] = {
    **CACHES["default"],
    "OPTIONS": {**CACHES["default"]["OPTIONS"], "SERIALIZER": "django_redis.serializers.json.JSONSerializer"},
}

# A data deletion stats fetch holds a lease with an owner token. The worker must read the lease the console just
# wrote, and a lagging replica would make it skip a valid fetch as superseded.
CACHES["data_deletion_stats"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
    "OPTIONS": {**CACHES["default"]["OPTIONS"], "SERIALIZER": "django_redis.serializers.json.JSONSerializer"},
}

# AEO prompt suggestion jobs are polled right after the job is created. A lagging replica would report a new
# job as unknown, and the client treats that as expired, so read from the writer.
CACHES["aeo_prompt_suggestions"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}


# Anonymous requests read the provisioning caches one small key at a time, so a stalled Redis must fail them in
# about a second instead of holding a worker for the central client's blocking-read deadline.
PROVISIONING_REDIS_SOCKET_TIMEOUT_SECONDS = 1.0


def provisioning_caches(default: dict[str, Any], primary_location: str) -> dict[str, dict[str, Any]]:
    # Provisioning reads these caches before authentication, so the serializer refuses classes. Other aliases on
    # the same URL set other socket deadlines, so the factory keeps these on pools with their own deadlines.
    options = {
        **default.get("OPTIONS", {}),
        "SERIALIZER": "posthog.caching.plain_data_pickle_serializer.PlainDataPickleSerializer",
        "CONNECTION_FACTORY": "posthog.caching.deadline_keyed_connection_factory.DeadlineKeyedConnectionFactory",
        "SOCKET_CONNECT_TIMEOUT": PROVISIONING_REDIS_SOCKET_TIMEOUT_SECONDS,
        "SOCKET_TIMEOUT": PROVISIONING_REDIS_SOCKET_TIMEOUT_SECONDS,
    }
    return {
        # A partner redeems an auth code, a consent state or a deep link within seconds of the mint. A lagging
        # replica reports it as missing, which fails the request or forwards it to the other region, so read from
        # the writer.
        "provisioning": {**default, "LOCATION": primary_location, "OPTIONS": options},
        # A replica miss on the bearer memo only costs a database lookup, so it keeps default's replica reads.
        "provisioning_memo": {**default, "OPTIONS": options},
    }


CACHES.update(provisioning_caches(CACHES["default"], REDIS_URL))

# Batch reservations and the transactional email throttles read and write throttle history here. A read from
# a lagging replica would miss the units that an earlier send charged and let a batch past its limit.
# Keep default's key prefix and primary: other throttles count single requests through default and must see
# the units their batches reserved here.
CACHES["throttle_history"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
}

# The `@current` dedupe runs inside the request, so a stalled Redis must drop an event, not hold a worker.
CACHES["current_alias_usage"] = {
    **CACHES["default"],
    "OPTIONS": {**CACHES["default"]["OPTIONS"], "SOCKET_CONNECT_TIMEOUT": 0.1, "SOCKET_TIMEOUT": 0.1},
}

# A Slack frustration GIF is optional, so a stalled Redis must not hold the thread reply.
CACHES["slack_app_frustration_gif"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
    "OPTIONS": {**CACHES["default"]["OPTIONS"], "SOCKET_CONNECT_TIMEOUT": 0.2, "SOCKET_TIMEOUT": 0.2},
}

# A pending WorkOS Radar login attempt is read when the session signs in, seconds after the password step wrote it.
# Read from the writer, and give up fast, so the optional report never holds a login.
CACHES["radar_login_attempt"] = {
    **CACHES["default"],
    "LOCATION": REDIS_URL,
    "OPTIONS": {**CACHES["default"]["OPTIONS"], "SOCKET_CONNECT_TIMEOUT": 0.2, "SOCKET_TIMEOUT": 0.2},
}

# Vercel installation tokens only save a token request, so a stalled Redis must cost that request, not hold the call.
# The entry is an encrypted string, so JSON keeps pickle out of the read.
CACHES["vercel_installation_tokens"] = {
    **CACHES["default"],
    "OPTIONS": {
        **CACHES["default"]["OPTIONS"],
        "SERIALIZER": "django_redis.serializers.json.JSONSerializer",
        "SOCKET_CONNECT_TIMEOUT": 0.2,
        "SOCKET_TIMEOUT": 0.2,
    },
}

# Dedicated cache for the feature flags service (if configured)
# Django only writes to this cache (never reads), so no reader URL needed
if FLAGS_REDIS_URL:
    from posthog.caching.flags_redis_cache import FLAGS_DEDICATED_CACHE_ALIAS

    CACHES[FLAGS_DEDICATED_CACHE_ALIAS] = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": FLAGS_REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": CACHE_CLIENT_CLASS,
            "COMPRESSOR": "posthog.caching.zstd_compressor.ZstdCompressor",
            "SERIALIZER": SIGNED_PICKLE_SERIALIZER,
        },
        "KEY_PREFIX": "posthog",
    }

# Dedicated cache for the ai-gateway service (if configured)
if AI_GATEWAY_REDIS_URL:
    from posthog.caching.ai_gateway_redis_cache import AI_GATEWAY_DEDICATED_CACHE_ALIAS

    CACHES[AI_GATEWAY_DEDICATED_CACHE_ALIAS] = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": AI_GATEWAY_REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": CACHE_CLIENT_CLASS,
            "COMPRESSOR": "posthog.caching.zstd_compressor.ZstdCompressor",
            "SERIALIZER": SIGNED_PICKLE_SERIALIZER,
        },
        "KEY_PREFIX": "posthog",
    }

if TASKS_REDIS_URL:
    from posthog.caching.tasks_redis_cache import TASKS_DEDICATED_CACHE_ALIAS

    CACHES[TASKS_DEDICATED_CACHE_ALIAS] = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": TASKS_REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": CACHE_CLIENT_CLASS,
            "COMPRESSOR": "posthog.caching.zstd_compressor.ZstdCompressor",
            "SERIALIZER": SIGNED_PICKLE_SERIALIZER,
        },
        "KEY_PREFIX": "posthog",
    }

QUERY_CACHE_REDIS_CLUSTER_URL: str | None = os.getenv("QUERY_CACHE_REDIS_CLUSTER_URL", None)
ERROR_TRACKING_EVENT_PROPERTIES_REDIS_URL: str | None = os.getenv("ERROR_TRACKING_EVENT_PROPERTIES_REDIS_URL", None)

if QUERY_CACHE_REDIS_CLUSTER_URL:
    CACHES["query_cache"] = {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": QUERY_CACHE_REDIS_CLUSTER_URL,
        "OPTIONS": {
            "CLIENT_CLASS": CACHE_CLIENT_CLASS,
            "CONNECTION_FACTORY": "posthog.caching.redis_cluster_connection_factory.RedisClusterConnectionFactory",
            "COMPRESSOR": "posthog.caching.zstd_compressor.ZstdCompressor",
            "SERIALIZER": SIGNED_PICKLE_SERIALIZER,
        },
        "KEY_PREFIX": "posthog",
    }
else:
    CACHES["query_cache"] = CACHES["default"]

if TEST:
    CACHES["default"] = {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    CACHES["warehouse_source_catalog"] = CACHES["default"]
    CACHES["workflows_email_infrastructure_health"] = CACHES["default"]
    CACHES["query_cache"] = CACHES["default"]
    CACHES["organization_access"] = CACHES["default"]
    CACHES["cohort_dependencies"] = CACHES["default"]
    CACHES["ingress_dedup"] = CACHES["default"]
    CACHES["task_artifact_preview"] = CACHES["default"]
    CACHES["cdp_invocation_replay"] = CACHES["default"]
    CACHES["survey_site_snapshot"] = CACHES["default"]
    CACHES["metrics_variable_options"] = CACHES["default"]
    CACHES["warehouse_destination_connect"] = CACHES["default"]
    CACHES["aeo_prompt_suggestions"] = CACHES["default"]
    CACHES["signup_throttle"] = CACHES["default"]
    CACHES["throttle_history"] = CACHES["default"]
    CACHES["provisioning"] = CACHES["default"]
    CACHES["provisioning_memo"] = CACHES["default"]
    CACHES["admin_console_results"] = CACHES["default"]
    CACHES["distinct_id_usage_report"] = CACHES["default"]
    CACHES["data_deletion_stats"] = CACHES["default"]
    CACHES["current_alias_usage"] = CACHES["default"]
    CACHES["slack_app_frustration_gif"] = CACHES["default"]
    CACHES["vercel_installation_tokens"] = CACHES["default"]
    CACHES["radar_login_attempt"] = CACHES["default"]

# Cache timeout for materialized columns metadata (in seconds)
MATERIALIZED_COLUMNS_CACHE_TIMEOUT: int = get_from_env("MATERIALIZED_COLUMNS_CACHE_TIMEOUT", 900, type_cast=int)
# Default on in TEST: the schema-introspection query behind materialized-column lookups otherwise runs
# hundreds of times per suite, and the test cache backend is process-local (LocMem) with all column
# mutations invalidating the key (see ee/clickhouse/materialized_columns/columns.py).
MATERIALIZED_COLUMNS_USE_CACHE: bool = get_from_env("MATERIALIZED_COLUMNS_USE_CACHE", TEST, type_cast=str_to_bool)

# Limiting event_list API, saving ClickHouse, 0 - disabled, 1 - migration period, 2 - enabled.
PATCH_EVENT_LIST_MAX_OFFSET: int = get_from_env("PATCH_EVENT_LIST_MAX_OFFSET", 0, type_cast=int)
PATCH_EVENT_LIST_MAX_OFFSET_PER_TEAM: set[int] = get_from_env(
    "PATCH_EVENT_LIST_MAX_OFFSET_PER_TEAM", default=set[int]([]), type_cast=str_to_int_set
)

CLICKHOUSE_EVENT_LIST_MAX_THREADS: int = get_from_env("CLICKHOUSE_EVENT_LIST_MAX_THREADS", 50, type_cast=int)

CLICKHOUSE_ACCOUNT_USERS_MAX_THREADS: int | None = get_from_env(
    "CLICKHOUSE_ACCOUNT_USERS_MAX_THREADS", optional=True, type_cast=int
)
if CLICKHOUSE_ACCOUNT_USERS_MAX_THREADS is not None and CLICKHOUSE_ACCOUNT_USERS_MAX_THREADS <= 0:
    raise ImproperlyConfigured("CLICKHOUSE_ACCOUNT_USERS_MAX_THREADS must be a positive integer.")

WAREHOUSE_SOURCES_QUEUE_PARTITION_DATABASE_URL: str = os.getenv("WAREHOUSE_SOURCES_QUEUE_PARTITION_DATABASE_URL", "")
WAREHOUSE_SOURCES_QUEUE_PARTITION_SLACK_WEBHOOK_URL: str = os.getenv(
    "WAREHOUSE_SOURCES_QUEUE_PARTITION_SLACK_WEBHOOK_URL", ""
)
