"""Args and results of the `destination.*` actions.

`destination.check_connection` reads the destination type from `ResolvedConfig.source_type`, its integration
from the only snapshot in `ResolvedConfig.integrations`, and the destination config from `job_inputs`.
"""

from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from products.warehouse_sources.backend.connector_gateway.contract.actions.base import ActionArgs, ActionResult
from products.warehouse_sources.backend.connector_gateway.contract.envelope import ContractModel, JsonObject


class DestinationCheckFailure(StrEnum):
    """`presentation.destination_connection_check.CheckFailure`."""

    UNREACHABLE = "unreachable"
    AUTHENTICATION = "authentication"
    UNKNOWN_DATABASE = "unknown_database"
    MISSING_PRIVILEGE = "missing_privilege"
    BUSY = "busy"


class DestinationCheckResult(ActionResult):
    # None when the check passed.
    failure: DestinationCheckFailure | None = None
    # The user-facing message of the failure. It never holds driver text.
    message: str | None = None

    @model_validator(mode="after")
    def _message_only_with_failure(self) -> Self:
        if self.failure is None and self.message is not None:
            raise PydanticCustomError("invalid_result", "a message needs a failure")
        return self


class DestinationTestStepArgs(ActionArgs):
    destination_type: str
    # The output of `resolve_destination_test_config`, with the integration's secrets.
    config: JsonObject = Field(repr=False)
    step: int = Field(ge=0)


class DestinationTestStatus(StrEnum):
    """`batch_exports.destination_tests.base.Status`."""

    PASSED = "Passed"
    FAILED = "Failed"
    SKIPPED = "Skipped"


class DestinationTestOutcome(ContractModel):
    status: DestinationTestStatus
    message: str | None = None


class DestinationTestStepResult(ActionResult):
    """`batch_exports.facade.contracts.DestinationTestStep`."""

    name: str
    description: str
    result: DestinationTestOutcome | None
