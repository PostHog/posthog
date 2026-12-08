"""The request and response envelopes, and one typed subclass of each for every action."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Self, cast

from pydantic import Field, SerializeAsAny, ValidationError, create_model, field_validator, model_validator
from pydantic_core import PydanticCustomError

import products.warehouse_sources.backend.connector_gateway.contract.envelope as envelope
from products.warehouse_sources.backend.connector_gateway.contract.actions.base import ActionArgs, ActionResult
from products.warehouse_sources.backend.connector_gateway.contract.envelope import (
    CONTRACT_VERSION,
    MIN_CONTRACT_VERSION,
    ContractError,
    ContractModel,
    MalformedPayload,
    ResolvedConfig,
    TeamContext,
    UnknownAction,
    UnsupportedContractVersion,
)
from products.warehouse_sources.backend.connector_gateway.contract.errors import GatewayError
from products.warehouse_sources.backend.connector_gateway.contract.table import ACTIONS, ConnectorAction


def check_version(version: int) -> int:
    # Reads the module globals at call time, so a test can move the window.
    low, high = envelope.MIN_CONTRACT_VERSION, envelope.CONTRACT_VERSION
    if not low <= version <= high:
        raise PydanticCustomError(
            "unsupported_contract_version",
            "unsupported contract version {version}, this side reads {low} to {high}",
            {"version": version, "low": low, "high": high},
        )
    return version


class ActionRequest(ContractModel):
    """Build one with `build_request`, which picks the model of the action."""

    contract_version: int = CONTRACT_VERSION
    request_id: str = Field(min_length=1)
    action: ConnectorAction
    team: TeamContext
    config: ResolvedConfig
    args: SerializeAsAny[ActionArgs]
    # The time budget of the call. Above 0 and at most the action's hard cap.
    deadline_seconds: float

    @field_validator("contract_version")
    @classmethod
    def _supported_version(cls, value: int) -> int:
        return check_version(value)

    @model_validator(mode="after")
    def _check_args_and_deadline(self) -> Self:
        spec = ACTIONS[self.action]
        if type(self.args) is not spec.args_model:
            raise PydanticCustomError(
                "invalid_args",
                "{action} takes {model}",
                {"action": self.action.value, "model": spec.args_model.__name__},
            )
        if not 0 < self.deadline_seconds <= spec.max_timeout_seconds:
            raise PydanticCustomError(
                "invalid_deadline",
                "deadline_seconds of {action} must be above 0 and at most {cap}",
                {"action": self.action.value, "cap": spec.max_timeout_seconds},
            )
        return self


class ActionResponse(ContractModel):
    """Build one with `build_response` or `error_response`."""

    contract_version: int = CONTRACT_VERSION
    request_id: str
    # A str, not a `ConnectorAction`, so the service can answer a request for an action it does not know.
    action: str
    ok: bool
    result: SerializeAsAny[ActionResult] | None = None
    error: GatewayError | None = None
    duration_ms: int = Field(ge=0)

    @field_validator("contract_version")
    @classmethod
    def _supported_version(cls, value: int) -> int:
        return check_version(value)

    @model_validator(mode="after")
    def _check_outcome(self) -> Self:
        if not self.ok:
            if self.error is None or self.result is not None:
                raise PydanticCustomError("invalid_response", "a failed response has an error and no result")
            return self
        if self.error is not None or self.result is None:
            raise PydanticCustomError("invalid_response", "a successful response has a result and no error")
        spec = ACTIONS.get(cast(ConnectorAction, self.action))
        if spec is None:
            raise PydanticCustomError("unknown_action", "unknown action {action}", {"action": self.action})
        if type(self.result) is not spec.result_model:
            raise PydanticCustomError(
                "invalid_result",
                "{action} returns {model}",
                {"action": self.action, "model": spec.result_model.__name__},
            )
        return self


def _model_name(action: ConnectorAction, suffix: str) -> str:
    return action.name.title().replace("_", "") + suffix


# One subclass per action narrows `args` and `result` to the action's models, so the decoder builds the
# right model from JSON in one pass.
REQUEST_MODELS: Mapping[ConnectorAction, type[ActionRequest]] = MappingProxyType(
    {
        action: cast(
            type[ActionRequest],
            create_model(_model_name(action, "Request"), __base__=ActionRequest, args=(spec.args_model, ...)),
        )
        for action, spec in ACTIONS.items()
    }
)
RESPONSE_MODELS: Mapping[ConnectorAction, type[ActionResponse]] = MappingProxyType(
    {
        action: cast(
            type[ActionResponse],
            create_model(
                _model_name(action, "Response"),
                __base__=ActionResponse,
                result=(cast(Any, spec.result_model | None), None),
            ),
        )
        for action, spec in ACTIONS.items()
    }
)


def describe_validation_error(error: ValidationError) -> str:
    # Leaves out the input values, which can hold credentials.
    details = error.errors(include_input=False, include_url=False, include_context=False)
    return "; ".join(f"{'.'.join(str(part) for part in item['loc']) or 'body'}: {item['msg']}" for item in details[:5])


def contract_error(error: ValidationError, what: str) -> ContractError:
    types = {item["type"] for item in error.errors(include_input=False, include_url=False)}
    message = f"invalid {what}: {describe_validation_error(error)}"
    if "unsupported_contract_version" in types:
        return UnsupportedContractVersion(message)
    if "unknown_action" in types:
        return UnknownAction(message)
    return MalformedPayload(message)


def build_request(
    *,
    action: ConnectorAction,
    args: ActionArgs,
    request_id: str,
    team: TeamContext,
    config: ResolvedConfig,
    deadline_seconds: float | None = None,
    contract_version: int = CONTRACT_VERSION,
) -> ActionRequest:
    """Build the request of `action`. The deadline defaults to the action's default timeout."""
    model = REQUEST_MODELS.get(action)
    if model is None:
        raise UnknownAction(f"unknown action {action!r}")
    try:
        return model(
            contract_version=contract_version,
            request_id=request_id,
            action=action,
            team=team,
            config=config,
            args=args,
            deadline_seconds=ACTIONS[action].timeout_seconds if deadline_seconds is None else deadline_seconds,
        )
    except ValidationError as error:
        raise contract_error(error, "request") from None


def build_response(
    request: ActionRequest,
    *,
    result: ActionResult | None = None,
    error: GatewayError | None = None,
    duration_ms: int,
) -> ActionResponse:
    """Answer `request` with `result`, or with `error` when the call failed."""
    return _response(
        RESPONSE_MODELS[request.action],
        contract_version=request.contract_version,
        request_id=request.request_id,
        action=request.action.value,
        ok=error is None,
        result=result,
        error=error,
        duration_ms=duration_ms,
    )


def error_response(
    action: str, error: GatewayError, *, request_id: str, duration_ms: int, contract_version: int = CONTRACT_VERSION
) -> ActionResponse:
    """Answer a request that did not decode, so the service has no `ActionRequest` for it."""
    return _response(
        RESPONSE_MODELS.get(cast(ConnectorAction, action), ActionResponse),
        contract_version=max(MIN_CONTRACT_VERSION, min(contract_version, CONTRACT_VERSION)),
        request_id=request_id,
        action=action,
        ok=False,
        error=error,
        duration_ms=duration_ms,
    )


def _response(model: type[ActionResponse], **values: Any) -> ActionResponse:
    try:
        return model(**values)
    except ValidationError as error:
        raise contract_error(error, "response") from None
