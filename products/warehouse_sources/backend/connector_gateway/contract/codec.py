"""Bytes to models and back, and the routing headers that go with a request.

The decoders check the size on the raw bytes before they parse, then the version, then the action, and
only then the rest of the body, because another version or action can have a different shape.
"""

from collections.abc import Mapping

from pydantic import ValidationError, field_validator
from pydantic_core import PydanticSerializationError

from products.warehouse_sources.backend.connector_gateway.contract.envelope import (
    HEADER_ACTION,
    HEADER_DEADLINE_MS,
    HEADER_IDEMPOTENT,
    HEADER_REQUEST_ID,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    ContractModel,
    MalformedPayload,
    PayloadTooLarge,
    RoutingMismatch,
    UnknownAction,
)
from products.warehouse_sources.backend.connector_gateway.contract.messages import (
    REQUEST_MODELS,
    RESPONSE_MODELS,
    ActionRequest,
    ActionResponse,
    check_version,
    contract_error,
)
from products.warehouse_sources.backend.connector_gateway.contract.table import ConnectorAction, is_idempotent_call


class _Head(ContractModel):
    contract_version: int
    action: str | None = None

    @field_validator("contract_version")
    @classmethod
    def _supported_version(cls, value: int) -> int:
        return check_version(value)


def encode_request(request: ActionRequest) -> bytes:
    return _dump(request, limit=MAX_REQUEST_BYTES, what="request")


def decode_request(data: bytes) -> ActionRequest:
    head = _head(data, limit=MAX_REQUEST_BYTES, what="request")
    if head.action is None:
        raise MalformedPayload("invalid request: action: Field required")
    model = REQUEST_MODELS.get(ConnectorAction(head.action)) if head.action in REQUEST_MODELS else None
    if model is None:
        raise UnknownAction(f"unknown action {head.action!r}")
    return _parse(model, data, what="request")


def encode_response(response: ActionResponse) -> bytes:
    return _dump(response, limit=MAX_RESPONSE_BYTES, what="response")


def decode_response(data: bytes) -> ActionResponse:
    head = _head(data, limit=MAX_RESPONSE_BYTES, what="response")
    model = RESPONSE_MODELS[ConnectorAction(head.action)] if head.action in RESPONSE_MODELS else ActionResponse
    return _parse(model, data, what="response")


def routing_headers(request: ActionRequest) -> dict[str, str]:
    """The headers the router reads. The caller adds `authorization` with its token."""
    return {
        HEADER_ACTION: request.action.value,
        HEADER_IDEMPOTENT: "true" if is_idempotent_call(request.action, request.config.source_type) else "false",
        HEADER_REQUEST_ID: request.request_id,
        HEADER_DEADLINE_MS: str(round(request.deadline_seconds * 1000)),
    }


def check_routing_headers(request: ActionRequest, headers: Mapping[str, str]) -> None:
    """Raise `RoutingMismatch` when the headers the router acted on do not describe this body.

    The service runs it before dispatch. The team check against the token claims is the service's job too.
    """
    lowered = {name.lower(): value for name, value in headers.items()}
    if lowered.get(HEADER_ACTION) != request.action.value:
        raise RoutingMismatch(f"the {HEADER_ACTION} header does not match the body")
    if lowered.get(HEADER_REQUEST_ID) != request.request_id:
        raise RoutingMismatch(f"the {HEADER_REQUEST_ID} header does not match the body")
    # A header may lower the retry policy for one call, but never raise it above the table.
    if lowered.get(HEADER_IDEMPOTENT) == "true" and not is_idempotent_call(request.action, request.config.source_type):
        raise RoutingMismatch(f"the {HEADER_IDEMPOTENT} header allows a retry that the action table forbids")


def _dump(value: ActionRequest | ActionResponse, *, limit: int, what: str) -> bytes:
    try:
        data = value.model_dump_json().encode("utf-8")
    # An unpaired surrogate in a str field cannot encode as UTF-8.
    except (PydanticSerializationError, UnicodeEncodeError, ValueError) as error:
        raise MalformedPayload(f"{what} is not JSON serializable: {type(error).__name__}") from None
    if len(data) > limit:
        raise PayloadTooLarge(f"{what} is {len(data)} bytes, the limit is {limit}")
    return data


def _head(data: bytes, *, limit: int, what: str) -> _Head:
    if len(data) > limit:
        raise PayloadTooLarge(f"{what} is {len(data)} bytes, the limit is {limit}")
    try:
        head = _Head.model_validate_json(data, strict=True)
    except ValidationError as error:
        raise contract_error(error, what) from None
    return head


def _parse[M: ContractModel](model: type[M], data: bytes, *, what: str) -> M:
    try:
        return model.model_validate_json(data, strict=True)
    except ValidationError as error:
        raise contract_error(error, what) from None
