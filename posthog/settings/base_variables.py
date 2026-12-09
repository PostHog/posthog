import os
import sys

import structlog

from posthog.settings.utils import assert_debug_not_in_production, get_from_env, str_to_bool

logger = structlog.get_logger(__name__)

# Build paths inside the project like this: os.path.join(BASE_DIR, ...)
BASE_DIR: str = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

IN_UNIT_TESTING: bool = get_from_env("IN_UNIT_TESTING", False, type_cast=str_to_bool)
IN_EVAL_TESTING: bool = get_from_env("IN_EVAL_TESTING", False, type_cast=str_to_bool)
DEBUG: bool = get_from_env("DEBUG", False, type_cast=str_to_bool)
TEST = get_from_env(
    "TEST",
    "test" in sys.argv or "reset_test_clickhouse_db" in sys.argv or sys.argv[0].endswith("pytest"),
    type_cast=str_to_bool,
)
# Interactive shells where startup noise — app-ready logs, third-party deprecation
# warnings — should stay out of the prompt. Matches Django's own subcommand
# resolution (argv[1]; global options come after the subcommand, not before).
# `shell_plus` is intentionally excluded: it has no command override to restore the
# level once the REPL opens, so forcing ERROR would silence its whole session. For
# `dbshell` there is no Python REPL (it execs the DB client), so nothing to restore.
IS_INTERACTIVE_SHELL: bool = len(sys.argv) > 1 and sys.argv[1] in ("shell", "dbshell")
COMMAND_EXEC_AUDIT_ENABLED: bool = get_from_env("COMMAND_EXEC_AUDIT_ENABLED", not TEST, type_cast=str_to_bool)
ORGANIZATION_ACCESS_CACHE_ENABLED: bool = get_from_env(
    "ORGANIZATION_ACCESS_CACHE_ENABLED", not TEST, type_cast=str_to_bool
)
# Kill-switch for routing JSONField (jsonb) decode through orjson (see posthog/helpers/orjson_jsonfield.py).
# Process-wide once applied in ready(), so keep it disable-able via env without a code revert.
JSONFIELD_ORJSON_DECODE: bool = get_from_env("JSONFIELD_ORJSON_DECODE", True, type_cast=str_to_bool)
STATIC_COLLECTION = get_from_env("STATIC_COLLECTION", False, type_cast=str_to_bool)
# Only posthog.settings.connector_gateway turns this on. The worker has no database, Redis or GeoIP database.
CONNECTOR_GATEWAY_WORKER = False
DEMO: bool = get_from_env("DEMO", False, type_cast=str_to_bool)  # Whether this is a managed demo environment
CLOUD_DEPLOYMENT: str | None = get_from_env(
    "CLOUD_DEPLOYMENT",
    optional=True,
)
"""Deployment environment identifier.

Possible values:
- `US` or `EU` for PostHog **Cloud US** and PostHog **Cloud EU**.
- `DEV` for the hosted **dev/staging** environment.
- `LOCAL` or unset for the **local dev** environment.
- `E2E` for **e2e tests**.
- Unset for **self-hosted** environments.
"""
COMPACT_IN_REGION: str = get_from_env("COMPACT_IN_REGION", "US")
SELF_CAPTURE: bool = get_from_env("SELF_CAPTURE", DEBUG and not DEMO, type_cast=str_to_bool)
SELF_CAPTURE_HOST: str = get_from_env("SELF_CAPTURE_HOST", "")
E2E_TESTING: bool = get_from_env(
    "E2E_TESTING", False, type_cast=str_to_bool
)  # whether the app is currently running for E2E tests
OPT_OUT_CAPTURE: bool = get_from_env("OPT_OUT_CAPTURE", False, type_cast=str_to_bool)
BENCHMARK: bool = get_from_env("BENCHMARK", False, type_cast=str_to_bool)
if E2E_TESTING:
    logger.warning(
        "WARNING! Environment variable E2E_TESTING is enabled. This is a security vulnerability unless you are running tests."
    )

IS_COLLECT_STATIC = len(sys.argv) > 1 and sys.argv[1] == "collectstatic"
SERVER_GATEWAY_INTERFACE = get_from_env("SERVER_GATEWAY_INTERFACE", "WSGI", type_cast=str)

# GitHub secret alert relay URL - set in US deployment to forward alerts to EU
GITHUB_SECRET_ALERT_RELAY_URL: str | None = get_from_env("GITHUB_SECRET_ALERT_RELAY_URL", optional=True)

# PostHog's internal US project is also used by callers running in the EU region.
POSTHOG_PROJECT_ID: int = get_from_env("POSTHOG_PROJECT_ID", 2, type_cast=int)
POSTHOG_HOST: str = get_from_env("POSTHOG_HOST", "https://us.posthog.com")
POSTHOG_USER_DELETION_API_KEY: str = get_from_env("POSTHOG_USER_DELETION_API_KEY", "")

# Internal team on PostHog Cloud US that receives `$ai_generation` /
# `$ai_embedding` events emitted by PostHog products (PostHog Desktop,
# background agents, etc). Used by /api/llm_analytics/personal_spend/.
# Override in tests via @override_settings to point at a per-test team.
LLM_ANALYTICS_INTERNAL_TEAM_ID: int = 2

# Shared secret for EU→US personal-spend proxy calls (products/ai_observability).
# Must hold the same value in both regions; unset disables the proxy.
PERSONAL_SPEND_CROSS_REGION_SECRET: str = get_from_env("PERSONAL_SPEND_CROSS_REGION_SECRET", "")

# Duckgres - URL, internal secret, and PG endpoint for the managed warehouse service
DUCKGRES_API_URL: str | None = get_from_env("DUCKGRES_API_URL", optional=True)
DUCKGRES_INTERNAL_SECRET: str | None = get_from_env("DUCKGRES_INTERNAL_SECRET", optional=True)
DUCKGRES_PG_PORT: int = get_from_env("DUCKGRES_PG_PORT", 5432, type_cast=int)
# Hogtower - URL and internal secret for the managed warehouse management plane. When
# HOGTOWER_API_URL is set, control-plane calls go to hogtower's /api/v2 instead of duckgres.
HOGTOWER_API_URL: str | None = get_from_env("HOGTOWER_API_URL", optional=True)
HOGTOWER_INTERNAL_SECRET: str | None = get_from_env("HOGTOWER_INTERNAL_SECRET", optional=True)
DEV_HOGTOWER_JWT_SIGNING_KEY = "ed25519:liPVmutvEp-YAjBxtHxttojUDUAdzHiScawdNo4EquQ"
HOGTOWER_JWT_SIGNING_KEYS: str = get_from_env(
    "HOGTOWER_JWT_SIGNING_KEYS",
    DEV_HOGTOWER_JWT_SIGNING_KEY if (DEBUG and not TEST) else "",
)
HOGTOWER_CALLER_NAME: str = get_from_env("HOGTOWER_CALLER_NAME", "")
# Hoglake's public endpoints, shown to warehouse owners next to their hoglake credentials:
# the REST catalog URL and hogtower's public OAuth token endpoint the credentials are
# exchanged at. HOGLAKE_OAUTH_TOKEN_URL unset turns hoglake credentials off (501).
HOGLAKE_PUBLIC_URL: str | None = get_from_env("HOGLAKE_PUBLIC_URL", optional=True)
HOGLAKE_OAUTH_TOKEN_URL: str | None = get_from_env("HOGLAKE_OAUTH_TOKEN_URL", optional=True)
# Gigahog holds each team's data imports in namespace `team_<id>` of the imports catalog, under the data path. The
# writer exchanges its hogtower `hlw_` credential at the token URL for a token and an S3 session that cover one team.
# Only organizations with the `managed-warehouse-gigahog-imports` flag write there.
GIGAHOG_URL: str | None = get_from_env("GIGAHOG_URL", optional=True)
GIGAHOG_API_DIRECT: bool = get_from_env("GIGAHOG_API_DIRECT", False, type_cast=str_to_bool)
GIGAHOG_OAUTH_DIRECT: bool = get_from_env("GIGAHOG_OAUTH_DIRECT", False, type_cast=str_to_bool)
GIGAHOG_IMPORTS_CATALOG: str | None = get_from_env("GIGAHOG_IMPORTS_CATALOG", optional=True)
GIGAHOG_IMPORTS_DATA_PATH: str | None = get_from_env("GIGAHOG_IMPORTS_DATA_PATH", optional=True)
GIGAHOG_IMPORTS_TOKEN_URL: str | None = get_from_env("GIGAHOG_IMPORTS_TOKEN_URL", optional=True)
GIGAHOG_IMPORTS_CLIENT_ID: str | None = get_from_env("GIGAHOG_IMPORTS_CLIENT_ID", optional=True)
GIGAHOG_IMPORTS_CLIENT_SECRET: str | None = get_from_env("GIGAHOG_IMPORTS_CLIENT_SECRET", optional=True)
# Push each member's visible projects, with their warehouse access level, to hogtower, which
# mints team-scoped hoglake tokens from its copy. Needs HOGTOWER_API_URL.
HOGTOWER_MEMBER_TEAMS_PUSH_ENABLED: bool = get_from_env(
    "HOGTOWER_MEMBER_TEAMS_PUSH_ENABLED", False, type_cast=str_to_bool
)
# Members' personal, project-scoped hoglake credentials. Off until hogtower vends S3 access
# for them: without it their tokens reach their projects' catalog metadata but no data files.
HOGLAKE_TEAM_CREDENTIALS_ENABLED: bool = get_from_env("HOGLAKE_TEAM_CREDENTIALS_ENABLED", False, type_cast=str_to_bool)
# MANAGED_WAREHOUSE_INGRESS_IPS is the comma-separated address set the shared managed-warehouse
# `dw` load balancer answers on. The warehouse-source host guard exempts a managed warehouse host
# from the private-address check only when every resolved address is in this set, so an empty value
# refuses every managed warehouse host. posthog-cloud-infra owns the values.
MANAGED_WAREHOUSE_INGRESS_IPS: str = get_from_env("MANAGED_WAREHOUSE_INGRESS_IPS", "", type_cast=str)
# MANAGED_WAREHOUSE_TRINO_CANARY_DOMAIN is the domain whose hosts reach the canary Trino lane, for example
# `canary.dw.us.postwh.com`. A canary connection replaces the host of a minted credential with
# `<database label>.<this domain>`. An empty value turns the canary route off.
MANAGED_WAREHOUSE_TRINO_CANARY_DOMAIN: str = get_from_env("MANAGED_WAREHOUSE_TRINO_CANARY_DOMAIN", "", type_cast=str)
MANAGED_WAREHOUSE_CREDENTIAL_CACHE_REDIS_CONNECT_TIMEOUT_SECONDS: float = get_from_env(
    "MANAGED_WAREHOUSE_CREDENTIAL_CACHE_REDIS_CONNECT_TIMEOUT_SECONDS", 0.5, type_cast=float
)
MANAGED_WAREHOUSE_CREDENTIAL_CACHE_REDIS_READ_TIMEOUT_SECONDS: float = get_from_env(
    "MANAGED_WAREHOUSE_CREDENTIAL_CACHE_REDIS_READ_TIMEOUT_SECONDS", 0.5, type_cast=float
)

# Bulk deletion operations can be disabled during database migrations
DISABLE_BULK_DELETES: bool = get_from_env("DISABLE_BULK_DELETES", False, type_cast=str_to_bool)

if DEBUG and not TEST and not IS_INTERACTIVE_SHELL:
    logger.warning(
        [
            "Environment variable DEBUG is set - PostHog is running in DEVELOPMENT MODE!",
            "Be sure to unset DEBUG if this is supposed to be a PRODUCTION ENVIRONMENT!",
        ]
    )

# Hard stop: DEBUG must never run on a deployed cloud env (US/EU/DEV) — it relaxes auth and exposes debug surfaces.
assert_debug_not_in_production(debug=DEBUG, cloud_deployment=CLOUD_DEPLOYMENT, test=TEST)
