"""The error half of a response.

A `TransportError` is a failure of the service itself. A `SourceError` is a failure in the customer's
system, which the worker classifies before it answers, so Django never matches on driver text. A
`TokenRefreshError` asks Django to refresh an access token and send the call again.
"""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, field_serializer, field_validator

from products.warehouse_sources.backend.connector_gateway.contract.envelope import ContractModel, truncate_utf8


class TokenRefreshRequired(Exception):
    """A connector asked for a new OAuth access token. The service holds no database, so it cannot refresh one.

    The service answers with a `TokenRefreshError`. Django then refreshes the token under the row lock and
    sends the call again one time.
    """

    # An int names an `Integration` row. A str names a Custom source OAuth2 row, whose id is a UUID.
    def __init__(self, integration_id: int | str) -> None:
        super().__init__(f"Integration {integration_id} needs an access token refresh")
        self.integration_id = integration_id


class TransportErrorKind(StrEnum):
    """A failure of the service, not of the customer's system."""

    BUSY = "busy"
    DRAINING = "draining"
    UNAUTHENTICATED = "unauthenticated"
    BAD_REQUEST = "bad_request"
    TIMEOUT = "timeout"
    CHILD_CRASHED = "child_crashed"
    RESOURCE_LIMIT = "resource_limit"
    INTERNAL = "internal"


class SourceErrorCode(StrEnum):
    """What went wrong in the customer's system, classified by the worker.

    `SourceError.user_message` carries the exact text that Django shows today for the case, because most of
    that text comes from the source. The code lets Django branch and count without matching on the text.
    The setup codes that Django decides alone (a reserved name, a billing limit, a duplicate source) are not
    here, because no connector call produces them.
    """

    # The source rejected the credentials, or validation raised (`INVALID_CREDENTIALS_FALLBACK_MESSAGE`).
    INVALID_CREDENTIALS = "invalid_credentials"
    # A credential holds a character the driver cannot encode (`UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE`).
    UNSUPPORTED_CREDENTIAL_CHARACTER = "unsupported_credential_character"
    PERMISSION_DENIED = "permission_denied"
    # The host guard refused the host (`DATABASE_HOST_NOT_ALLOWED_GUIDANCE`, `HostNotAllowedError`).
    HOST_NOT_ALLOWED = "host_not_allowed"
    HOST_UNREACHABLE = "host_unreachable"
    HOST_RESOLUTION_FAILED = "host_resolution_failed"
    # A DNS lookup failed for a reason that can pass (`TemporaryHostResolutionError`). Retryable.
    TEMPORARY_HOST_RESOLUTION = "temporary_host_resolution"
    CONNECTION_TIMEOUT = "connection_timeout"
    SSL_REQUIRED = "ssl_required"
    SSH_TUNNEL_FAILED = "ssh_tunnel_failed"
    # Any other failure to connect, with the message of the source.
    CONNECTION_FAILED = "connection_failed"
    # `_classify_refresh_schemas_error` found no friendlier message ("Could not fetch schemas from source.").
    SCHEMA_DISCOVERY_FAILED = "schema_discovery_failed"
    NO_TABLES_FOUND = "no_tables_found"
    # The source raised `NotImplementedError` (`SOURCE_UNAVAILABLE`).
    SOURCE_UNAVAILABLE = "source_unavailable"
    # The source type has no such capability, for example no webhooks or no preview.
    NOT_SUPPORTED = "not_supported"
    # The call's own input is wrong, for example a manifest that fails validation in a preview.
    INVALID_INPUT = "invalid_input"
    # `IntegrationAccountListingError`, with its message.
    ACCOUNT_LISTING_FAILED = "account_listing_failed"
    CDC_UNSUPPORTED_SOURCE_TYPE = "cdc_unsupported_source_type"
    CDC_REPAIR_FAILED = "cdc_repair_failed"
    CDC_REPAIR_IN_PROGRESS = "cdc_repair_in_progress"
    # An exception that no rule classifies. Django shows its generic message for the call.
    UNEXPECTED = "unexpected"
    # A code from a newer version. The decoder maps an unknown code to it, so `user_message` still applies.
    UNRECOGNIZED = "unrecognized"


def _known_or[E: StrEnum](enum: type[E], value: object, fallback: E) -> object:
    # Returns the member, not the str, because strict validation after this hook takes only a member.
    if isinstance(value, str) and not isinstance(value, enum):
        return enum(value) if value in enum._value2member_map_ else fallback
    return value


class TransportError(ContractModel):
    category: Literal["transport"] = "transport"
    kind: TransportErrorKind
    # Text that is safe to show. It never holds customer data.
    message: str
    # True only when the service rejected the call before any work started, so any action can be retried.
    retry_safe: bool
    # Diagnostics for logs, never shown to a user.
    detail: str = Field(default="", repr=False)

    @field_validator("kind", mode="before")
    @classmethod
    def _unknown_kind_is_internal(cls, value: object) -> object:
        return _known_or(TransportErrorKind, value, TransportErrorKind.INTERNAL)

    @field_serializer("message", "detail")
    def _truncate(self, value: str) -> str:
        return truncate_utf8(value)


class SourceError(ContractModel):
    category: Literal["source"] = "source"
    code: SourceErrorCode
    # The text the web response shows, as Django shows it today.
    user_message: str
    retryable: bool
    # The status of the web response, as today.
    http_status: int = Field(ge=400, le=599)
    # False for an error that Django captures to error tracking, as `_classify_refresh_schemas_error` decides today.
    expected: bool = True
    exception_type: str | None = None
    # The raw driver or exception text. Django logs it and never shows it.
    detail: str = Field(default="", repr=False)

    @field_validator("code", mode="before")
    @classmethod
    def _unknown_code_is_unrecognized(cls, value: object) -> object:
        return _known_or(SourceErrorCode, value, SourceErrorCode.UNRECOGNIZED)

    @field_serializer("user_message", "detail")
    def _truncate(self, value: str) -> str:
        return truncate_utf8(value)


class TokenRefreshError(ContractModel):
    """The connector needs a fresh access token. Django refreshes it and sends the call again one time."""

    category: Literal["token_refresh"] = "token_refresh"
    integration_id: int | str


GatewayError = Annotated[TransportError | SourceError | TokenRefreshError, Field(discriminator="category")]
