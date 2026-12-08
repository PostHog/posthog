from typing import Any

import pytest
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured

from products.batch_exports.backend.destination_tests.base import Status
from products.batch_exports.backend.facade.contracts import DestinationTestStep, DestinationTestStepResult
from products.warehouse_sources.backend.connector_gateway import destination_checks
from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionArgs,
    ConnectorAction,
    DestinationCheckFailure,
    DestinationCheckResult,
    DestinationTestStatus,
    DestinationTestStepArgs,
    NoArgs,
    ResolvedConfig,
    SourceErrorCode,
    TeamContext,
    build_request,
)
from products.warehouse_sources.backend.connector_gateway.destination_actions import run_destination_action
from products.warehouse_sources.backend.connector_gateway.destination_models import step_from_contract, step_to_contract
from products.warehouse_sources.backend.connector_gateway.source_actions import SourceActionOutcome
from products.warehouse_sources.backend.logic.destination_check_messages import (
    FAILURE_MESSAGES,
    FAILURE_MESSAGES_BY_DESTINATION_TYPE,
    MOTHERDUCK_FAILURE_MESSAGES,
    CheckFailure,
)

CONFIG = {"host": "db.example.com", "port": 5432, "database": "app", "schema": "ph"}
PROBES = "products.warehouse_sources.backend.connector_gateway.destination_checks.DESTINATION_PROBES"
EXECUTE_STEP = "products.batch_exports.backend.facade.api.execute_destination_test_step"


def _call(
    action: ConnectorAction, args: ActionArgs, *, destination_type: str, config: dict[str, Any] | None = None
) -> SourceActionOutcome:
    request = build_request(
        action=action,
        args=args,
        request_id="req-1",
        team=TeamContext(team_id=7, organization_id="org-1", region="us"),
        config=ResolvedConfig(source_type=destination_type, job_inputs=config or CONFIG),
    )
    return run_destination_action(request)


def _check(destination_type: str, failure: str | None) -> tuple[SourceActionOutcome, list[Any]]:
    seen: list[Any] = []

    def probe(config: Any, team_id: int) -> str | None:
        seen.extend([dict(config), team_id])
        return failure

    with patch.dict(destination_checks.DESTINATION_PROBES, {destination_type: probe}):
        outcome = _call(ConnectorAction.DESTINATION_CHECK_CONNECTION, NoArgs(), destination_type=destination_type)
    return outcome, seen


@pytest.mark.parametrize(
    ("destination_type", "messages"),
    [("Postgres", FAILURE_MESSAGES), ("MotherDuck", MOTHERDUCK_FAILURE_MESSAGES)],
)
@pytest.mark.parametrize(
    "failure", [failure for failure in CheckFailure if failure is not CheckFailure.BUSY], ids=lambda f: f.value
)
def test_a_failed_check_is_a_result_with_the_message_that_the_web_process_shows(
    destination_type: str, messages: dict[CheckFailure, str], failure: CheckFailure
) -> None:
    outcome, seen = _check(destination_type, failure.value)

    assert outcome.error is None
    assert outcome.result == DestinationCheckResult(
        failure=DestinationCheckFailure(failure.value), message=messages[failure]
    )
    assert seen == [CONFIG, 7]


@pytest.mark.parametrize("destination_type", ["Postgres", "MotherDuck"])
def test_a_usable_destination_gives_no_failure_and_no_message(destination_type: str) -> None:
    outcome, _ = _check(destination_type, None)

    assert outcome.result == DestinationCheckResult(failure=None, message=None)


def test_the_check_failures_of_the_contract_are_the_failures_of_the_web_process() -> None:
    assert {failure.value for failure in DestinationCheckFailure} == {failure.value for failure in CheckFailure}


def test_a_destination_type_without_a_check_is_invalid_input() -> None:
    outcome = _call(ConnectorAction.DESTINATION_CHECK_CONNECTION, NoArgs(), destination_type="Snowflake")

    assert outcome.error is not None
    assert outcome.error.code == SourceErrorCode.INVALID_INPUT
    assert not outcome.error.expected
    assert "Snowflake" in outcome.error.user_message


def test_a_probe_that_raises_reaches_the_dispatcher_unclassified() -> None:
    def probe(config: Any, team_id: int) -> str | None:
        raise KeyError("password")

    with patch.dict(destination_checks.DESTINATION_PROBES, {"Postgres": probe}):
        with pytest.raises(KeyError):
            _call(ConnectorAction.DESTINATION_CHECK_CONNECTION, NoArgs(), destination_type="Postgres")


STEP = DestinationTestStep(
    name="Create a table",
    description="Create a table in the dataset.",
    result=DestinationTestStepResult(status="Failed", message="Permission denied."),
)


def test_running_a_test_step_uses_the_resolved_config_and_returns_the_step() -> None:
    args = DestinationTestStepArgs(destination_type="BigQuery", config={"dataset_id": "d"}, step=2)

    with patch(EXECUTE_STEP, return_value=STEP) as execute:
        outcome = _call(ConnectorAction.DESTINATION_RUN_TEST_STEP, args, destination_type="BigQuery")

    execute.assert_called_once_with(destination_type="BigQuery", config={"dataset_id": "d"}, step=2)
    assert outcome.error is None
    assert outcome.result is not None
    assert outcome.result == step_to_contract(STEP)
    assert step_from_contract(outcome.result) == STEP


@pytest.mark.parametrize("step", [DestinationTestStep(name="n", description="d", result=None), STEP])
def test_a_test_step_survives_the_contract_models(step: DestinationTestStep) -> None:
    assert step_from_contract(step_to_contract(step)) == step


def test_the_statuses_of_a_test_step_are_the_statuses_of_the_destination_tests() -> None:
    assert {status.value for status in DestinationTestStatus} == {status.value for status in Status}


def test_a_test_step_that_needs_a_store_the_worker_lacks_reaches_the_dispatcher_unclassified() -> None:
    args = DestinationTestStepArgs(destination_type="S3", config={}, step=0)

    with patch(EXECUTE_STEP, side_effect=ImproperlyConfigured("settings.DATABASES is improperly configured")):
        with pytest.raises(ImproperlyConfigured):
            _call(ConnectorAction.DESTINATION_RUN_TEST_STEP, args, destination_type="S3")


def test_the_probe_registry_is_the_set_of_destination_types_with_messages() -> None:

    assert set(destination_checks.DESTINATION_PROBES) == set(FAILURE_MESSAGES_BY_DESTINATION_TYPE)
