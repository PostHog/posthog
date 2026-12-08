"""What a person is told when a destination connection check fails.

The web views and the connector gateway worker both read these, so a check that runs in the worker fails with the
text that the same check in the web process shows. This module must not import Django.
"""

from enum import StrEnum

# The destination types that have a connection check, as `ExternalDataDestination.Type` spells them.
POSTGRES_DESTINATION_TYPE = "Postgres"
MOTHERDUCK_DESTINATION_TYPE = "MotherDuck"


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


FAILURE_MESSAGES_BY_DESTINATION_TYPE: dict[str, dict[CheckFailure, str]] = {
    POSTGRES_DESTINATION_TYPE: FAILURE_MESSAGES,
    MOTHERDUCK_DESTINATION_TYPE: MOTHERDUCK_FAILURE_MESSAGES,
}


def failure_message(destination_type: str, failure: CheckFailure) -> str:
    """The message for a failed check of a destination of this type. It never holds the driver's text."""
    return FAILURE_MESSAGES_BY_DESTINATION_TYPE[destination_type][failure]
