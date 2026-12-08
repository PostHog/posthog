from posthog.integrations import IntegrationRecord
from posthog.models.integration import MotherDuckIntegration, PostgreSQLIntegration

from products.warehouse_sources.backend.facade.connector_executor import get_executor
from products.warehouse_sources.backend.facade.destinations import (
    MOTHERDUCK_DESTINATION_TYPE,
    POSTGRES_DESTINATION_TYPE,
    CheckFailure,
    failure_message,
)
from products.warehouse_sources.backend.facade.models import ExternalDataDestination

DEFAULT_DATABASE = "postgres"
DEFAULT_SCHEMA = "public"


# Failures caused by the destination's database or schema. The rest come from the integration.
CONFIG_FAILURES = frozenset({CheckFailure.UNKNOWN_DATABASE, CheckFailure.MISSING_PRIVILEGE})


class DestinationConnectionCheckError(Exception):
    def __init__(self, failure: CheckFailure, message: str | None = None) -> None:
        super().__init__(message or failure_message(POSTGRES_DESTINATION_TYPE, failure))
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
            "ssl_root_cert": tls.ssl_root_cert,
            "database": config.get("database") or DEFAULT_DATABASE,
            "schema": config.get("schema") or DEFAULT_SCHEMA,
        },
        integration.team_id,
    )
    if failure is not None:
        raise DestinationConnectionCheckError(CheckFailure(failure))


def _motherduck_failure(failure: CheckFailure) -> DestinationConnectionCheckError:
    return DestinationConnectionCheckError(failure, failure_message(MOTHERDUCK_DESTINATION_TYPE, failure))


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
