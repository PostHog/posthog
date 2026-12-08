"""The `destination.*` actions: run the connection check or one test step, and answer with the result model.

`destination.check_connection` reads the destination type from `ResolvedConfig.source_type` and the resolved
destination config from `job_inputs`. A failed check is a result, not an error, and its message is the one
that the web process shows. `destination.run_test_step` runs on the config that Django resolved with
`resolve_destination_test_config`, so it reads no integration row and no export.
"""

from collections.abc import Callable

from products.batch_exports.backend.facade import api as batch_exports_api
from products.warehouse_sources.backend.connector_gateway import destination_checks
from products.warehouse_sources.backend.connector_gateway.classification import source_error
from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionRequest,
    ActionResult,
    ConnectorAction,
    DestinationCheckFailure,
    DestinationCheckResult,
    DestinationTestStepArgs,
    NoArgs,
    SourceErrorCode,
)
from products.warehouse_sources.backend.connector_gateway.destination_models import step_to_contract
from products.warehouse_sources.backend.connector_gateway.source_actions import (
    SourceActionOutcome,
    args_of,
    run_action_handlers,
)
from products.warehouse_sources.backend.connector_gateway.source_calls import SourceCallFailed, destination_call
from products.warehouse_sources.backend.logic.destination_check_messages import CheckFailure, failure_message


def run_destination_action(request: ActionRequest) -> SourceActionOutcome:
    return run_action_handlers(request, _HANDLERS, family="destination")


def _check_connection(request: ActionRequest) -> ActionResult:
    args_of(request, NoArgs)
    destination_type = request.config.source_type
    if destination_type not in destination_checks.DESTINATION_PROBES:
        raise SourceCallFailed(
            source_error(
                SourceErrorCode.INVALID_INPUT,
                f"Destination type {destination_type} has no connection check",
                expected=False,
            )
        )
    with destination_call(request) as team_id:
        # nosemgrep: warehouse-source-inputs-go-through-store -- the request carries the config, there is no `ExternalDataSource` row
        config = request.config.job_inputs
        failure = destination_checks.check_connection(destination_type, config, team_id)
    if failure is None:
        return DestinationCheckResult()
    return DestinationCheckResult(
        failure=DestinationCheckFailure(failure),
        message=failure_message(destination_type, CheckFailure(failure)),
    )


def _run_test_step(request: ActionRequest) -> ActionResult:
    args = args_of(request, DestinationTestStepArgs)
    with destination_call(request):
        step = batch_exports_api.execute_destination_test_step(
            destination_type=args.destination_type, config=args.config, step=args.step
        )
    return step_to_contract(step)


_HANDLERS: dict[ConnectorAction, Callable[[ActionRequest], ActionResult]] = {
    ConnectorAction.DESTINATION_CHECK_CONNECTION: _check_connection,
    ConnectorAction.DESTINATION_RUN_TEST_STEP: _run_test_step,
}

__all__ = ["run_destination_action"]
