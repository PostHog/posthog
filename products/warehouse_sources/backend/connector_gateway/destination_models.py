"""Conversions between the results of the destination calls and the contract models of the `destination.*` actions."""

from products.batch_exports.backend.facade.contracts import DestinationTestStep, DestinationTestStepResult
from products.warehouse_sources.backend.connector_gateway.contract import (
    DestinationTestOutcome,
    DestinationTestStatus,
    DestinationTestStepResult as ContractTestStep,
)


def step_to_contract(step: DestinationTestStep) -> ContractTestStep:
    outcome = None
    if step.result is not None:
        outcome = DestinationTestOutcome(status=DestinationTestStatus(step.result.status), message=step.result.message)
    return ContractTestStep(name=step.name, description=step.description, result=outcome)


def step_from_contract(step: ContractTestStep) -> DestinationTestStep:
    result = None
    if step.result is not None:
        result = DestinationTestStepResult(status=step.result.status.value, message=step.result.message)
    return DestinationTestStep(name=step.name, description=step.description, result=result)
