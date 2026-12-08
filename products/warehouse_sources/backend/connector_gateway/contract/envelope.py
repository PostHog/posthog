"""Versions, limits, headers and the parts of a request that every action shares."""

import math
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue
from pydantic_core import PydanticCustomError

# A side accepts its own version and the one before it, because Django and the service roll out at
# different times. A new optional field needs no bump, because the decoders ignore unknown fields and
# give a missing optional field its default. Bump for a removed, renamed or retyped field, or a new
# required one. A response uses the version of its request.
CONTRACT_VERSION = 1
MIN_CONTRACT_VERSION = max(1, CONTRACT_VERSION - 1)

MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_ERROR_MESSAGE_BYTES = 4 * 1024

HEADER_AUTHORIZATION = "authorization"
HEADER_ACTION = "x-connector-action"
HEADER_IDEMPOTENT = "x-connector-idempotent"
HEADER_REQUEST_ID = "x-request-id"
# The router's remaining time budget for the call, in milliseconds. The service cannot read gRPC's own
# deadline, so the router sends it again in this header.
HEADER_DEADLINE_MS = "x-connector-deadline-ms"

CUSTOM_SOURCE_TYPE = "Custom"


class ContractError(ValueError):
    pass


class UnsupportedContractVersion(ContractError):
    pass


class UnknownAction(ContractError):
    pass


class PayloadTooLarge(ContractError):
    pass


class MalformedPayload(ContractError):
    pass


class RoutingMismatch(ContractError):
    pass


class ContractModel(BaseModel):
    # `extra="ignore"` lets an older side read a body that has fields from a newer version.
    model_config = ConfigDict(frozen=True, extra="ignore", allow_inf_nan=False)


def _reject_non_finite(value: JsonValue) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise PydanticCustomError("finite_number", "Input should be a finite number")
    if isinstance(value, dict):
        for item in value.values():
            _reject_non_finite(item)
    elif isinstance(value, list):
        for item in value:
            _reject_non_finite(item)


def _finite[T: JsonValue](value: T) -> T:
    # pydantic's JSON parser reads NaN, Infinity and 1e309 into a `JsonValue`, and the encoder would write
    # them as null. Rejecting them keeps a round trip exact.
    _reject_non_finite(value)
    return value


JsonObject = Annotated[dict[str, JsonValue], AfterValidator(_finite)]
JsonList = Annotated[list[JsonValue], AfterValidator(_finite)]


class ManagedWarehouseEndpoint(ContractModel):
    """The team's own managed warehouse. The host guard lets a source dial it at a private address.

    The guard allows the dial only when the host is `host`, the port is in `ports`, and every resolved
    address is in `ingress_ips`. Django reads these values from the control plane before the call.
    """

    host: str
    ports: list[int]
    ingress_ips: list[str]


class TeamContext(ContractModel):
    team_id: int
    organization_id: str
    region: str
    managed_warehouse_target: ManagedWarehouseEndpoint | None = None


class IntegrationSnapshot(ContractModel):
    """The values of one integration row that a connector reads, resolved by Django before the call.

    It holds the fields of `FrozenIntegrationRecord` except `team_id` (in `TeamContext`), `created_at`,
    `created_by_id` and `display_name`. A test fails when the two drift apart.
    """

    id: int
    reference: str
    kind: str
    integration_id: str | None
    auth_type: str
    config: JsonObject
    sensitive_config: JsonObject = Field(repr=False)
    # Some connectors read the error of a failed token refresh to tell the user to reconnect.
    errors: str = ""


class CustomOAuth2RefreshError(ContractModel):
    """A token refresh that failed in Django. The connector raises it as the refresh error it would get in Django."""

    # The provider's `error_description` can repeat values from the token request.
    message: str = Field(repr=False)
    error_code: str | None = None
    is_permanent: bool


class CustomOAuth2Snapshot(ContractModel):
    """The values of one Custom source OAuth2 row that a connector reads, resolved by Django before the call.

    The client secret and the refresh token stay in Django. Only Django mints a token, under the row lock,
    so a rotated single-use refresh token is always saved before any connector uses the new access token.
    """

    id: str
    external_data_source_id: str | None = None
    created_by_id: int | None = None
    # The non-secret client config and `refreshed_at`, the unix time of the last mint.
    config: JsonObject
    access_token: str | None = Field(default=None, repr=False)
    # ISO 8601, as the row stores it.
    token_expiry: str | None = None
    refresh_error: CustomOAuth2RefreshError | None = None


class ResolvedConfig(ContractModel):
    # The connector type: a source type, or a destination type for `destination.check_connection`.
    source_type: str
    job_inputs: JsonObject = Field(repr=False)
    integrations: list[IntegrationSnapshot] = Field(default_factory=list, repr=False)
    api_version: str | None = None
    custom_oauth2_integrations: list[CustomOAuth2Snapshot] = Field(default_factory=list, repr=False)


def truncate_utf8(text: str, max_bytes: int = MAX_ERROR_MESSAGE_BYTES) -> str:
    # "replace" turns an unpaired surrogate into "?", so the text is always valid UTF-8 for the reader.
    # "ignore" drops a multi-byte character that the cut splits.
    return text.encode("utf-8", errors="replace")[:max_bytes].decode("utf-8", errors="ignore")
