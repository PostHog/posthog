from enum import StrEnum

from posthog.integrations import IntegrationRecord
from posthog.models.integration import MotherDuckIntegration, PostgreSQLIntegration
from posthog.models.integration.postgres import MISSING_CERT_PATH

from products.warehouse_sources.backend.facade.connector_executor import get_executor
from products.warehouse_sources.backend.facade.models import ExternalDataDestination

DEFAULT_DATABASE = "postgres"
DEFAULT_SCHEMA = "public"


class CheckFailure(StrEnum):
    UNREACHABLE = "unreachable"
    AUTHENTICATION = "authentication"
    UNKNOWN_DATABASE = "unknown_database"
    MISSING_PRIVILEGE = "missing_privilege"
    BUSY = "busy"


# The messages never include the driver's error text, because that text can echo the user name,
# the host and parts of the connection string.
FAILURE_MESSAGES: dict[CheckFailure, str] = {
    CheckFailure.UNREACHABLE: (
        "PostHog could not connect to this server. Check the host and port. Then check that the "
        "server accepts connections from PostHog's IP addresses and has an IPv4 address."
    ),
    CheckFailure.AUTHENTICATION: "The server rejected the user name or password. Check them and try again.",
    CheckFailure.UNKNOWN_DATABASE: "The database does not exist on this server. Check the database name and try again.",
    CheckFailure.MISSING_PRIVILEGE: (
        "The user cannot create tables in the schema. Grant the CREATE privilege on the schema, or "
        "on the database if the schema does not exist yet, and try again."
    ),
    CheckFailure.BUSY: "PostHog is already running several connection checks. Wait a minute and try again.",
}


# Failures caused by the destination's database or schema. The rest come from the integration.
CONFIG_FAILURES = frozenset({CheckFailure.UNKNOWN_DATABASE, CheckFailure.MISSING_PRIVILEGE})


class DestinationConnectionCheckError(Exception):
    def __init__(self, failure: CheckFailure, message: str | None = None) -> None:
        super().__init__(message or FAILURE_MESSAGES[failure])
        self.failure = failure


def check_postgres_destination(integration: IntegrationRecord, config: dict[str, str] | None) -> None:
    """Connect to the destination with a short timeout and check that a writer can create tables.

    Raises `DestinationConnectionCheckError`. The writer creates a schema that does not exist yet,
    so a missing schema needs the CREATE privilege on the database instead.
    """
    config = config or {}

    postgres = PostgreSQLIntegration(integration)
    credentials = postgres.credentials()
    authority = postgres.authority()
    tls = postgres.tls()

    failure = get_executor(integration.team_id).destination_check_connection(
        ExternalDataDestination.Type.POSTGRES,
        {
            "host": authority.host,
            "port": authority.port,
            "user": credentials.user,
            "password": credentials.password,
            "ssl_mode": tls.ssl_mode,
            "ssl_root_cert": None if tls.ssl_root_cert == MISSING_CERT_PATH else tls.ssl_root_cert,
            "database": config.get("database") or DEFAULT_DATABASE,
            "schema": config.get("schema") or DEFAULT_SCHEMA,
        },
        integration.team_id,
    )
    if failure is not None:
        raise DestinationConnectionCheckError(CheckFailure(failure))


# Like the Postgres messages, these never include the driver's text.
MOTHERDUCK_FAILURE_MESSAGES: dict[CheckFailure, str] = {
    CheckFailure.UNREACHABLE: "PostHog could not connect to MotherDuck. Check the access token and try again.",
    CheckFailure.AUTHENTICATION: (
        "MotherDuck rejected the access token. Create a new access token in MotherDuck and try again."
    ),
    CheckFailure.UNKNOWN_DATABASE: (
        "The database does not exist in this MotherDuck account. Check the database name and try again."
    ),
    CheckFailure.MISSING_PRIVILEGE: (
        "PostHog cannot create tables in this database. Use a read-write access token and a database you own, "
        "not a share, and try again."
    ),
    CheckFailure.BUSY: "PostHog is already running several connection checks. Wait a minute and try again.",
}


def _motherduck_failure(failure: CheckFailure) -> DestinationConnectionCheckError:
    return DestinationConnectionCheckError(failure, MOTHERDUCK_FAILURE_MESSAGES[failure])


def check_motherduck_destination(integration: IntegrationRecord, config: dict[str, str] | None) -> None:
    """Connect to the destination's MotherDuck database and check that a writer can create tables.

    Raises `DestinationConnectionCheckError`.
    """
    config = config or {}
    token = MotherDuckIntegration(integration).access_token
    if not token:
        raise _motherduck_failure(CheckFailure.AUTHENTICATION)

    failure = get_executor(integration.team_id).destination_check_connection(
        ExternalDataDestination.Type.MOTHERDUCK,
        {
            "access_token": token,
            "database": str(config.get("database") or "").strip(),
            "schema": str(config.get("schema") or "").strip(),
        },
        integration.team_id,
    )
    if failure is not None:
        raise _motherduck_failure(CheckFailure(failure))
