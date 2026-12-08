import sys
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from products.warehouse_sources.backend.facade.connector_gateway import (
    ACTIONS,
    ActionArgs,
    ActionRequest,
    ActionResult,
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcPrerequisitesResult,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
    CdcSourceArgs,
    CdcSourceFieldsResult,
    CdcStatusResult,
    ConnectorAction,
    DestinationCheckResult,
    DestinationTestStepArgs,
    DestinationTestStepResult,
    NoArgs,
    NoResult,
    ResolvedConfig,
    SourceError,
    SourceErrorCode,
    TeamContext,
    TokenRefreshError,
    TokenRefreshRequired,
    WebhookArgs,
    WebhookCreateResult,
    WebhookInfoResult,
    WebhookInputsUpdatedArgs,
    WebhookOutcomeResult,
    WebhookSyncEventsArgs,
    build_request,
)

from ..actions import REGISTRY, ActionRegistry, Deadline, families
from ..actions.families import CDC_ACTIONS, DESTINATION_ACTIONS, WEBHOOK_ACTIONS, register_family_handlers
from ..dispatch import InlineDispatcher

DEADLINE = Deadline(expires_at=float("inf"), is_cancelled=lambda: False)
URL = "https://hooks.example.com/w/1"
CDC_SOURCE = {"source_id": "src-1", "cdc_settings": {"cdc_slot_name": "slot"}, "require_ssl": False}

# The args of each action, and a result that its model accepts.
CASES: dict[ConnectorAction, tuple[ActionArgs, ActionResult]] = {
    ConnectorAction.WEBHOOK_GET_INFO: (WebhookArgs(webhook_url=URL), WebhookInfoResult(info=None)),
    ConnectorAction.WEBHOOK_CREATE: (WebhookArgs(webhook_url=URL), WebhookCreateResult(success=True)),
    ConnectorAction.WEBHOOK_SYNC_EVENTS: (
        WebhookSyncEventsArgs(webhook_url=URL, eligible_schema_names=["a"]),
        WebhookOutcomeResult(success=True),
    ),
    ConnectorAction.WEBHOOK_DELETE: (WebhookArgs(webhook_url=URL), WebhookOutcomeResult(success=True)),
    ConnectorAction.WEBHOOK_INPUTS_UPDATED: (
        WebhookInputsUpdatedArgs(webhook_url=URL, inputs={}),
        WebhookOutcomeResult(success=False, error="no"),
    ),
    ConnectorAction.CDC_CHECK_PREREQUISITES: (
        CdcCheckPrerequisitesArgs(management_mode="posthog", tables=[], setup={}),
        CdcPrerequisitesResult(errors=[]),
    ),
    ConnectorAction.CDC_GET_STATUS: (
        CdcSourceArgs(**CDC_SOURCE),
        CdcStatusResult(
            slot_name="slot",
            publication_name="pub",
            slot_exists=True,
            publication_exists=True,
            lag_bytes=0,
            published_tables=[],
        ),
    ),
    ConnectorAction.CDC_SETUP_RESOURCES: (
        CdcSetupResourcesArgs(source_id="src-1", setup={}, require_ssl=False),
        CdcSourceFieldsResult(source_fields={"cdc_slot_name": "slot"}),
    ),
    ConnectorAction.CDC_CLEANUP_RESOURCES: (CdcSourceArgs(**CDC_SOURCE), NoResult()),
    ConnectorAction.CDC_RECREATE_STREAM: (
        CdcRecreateStreamArgs(**CDC_SOURCE, default_schema="public", tables=["public.orders"]),
        CdcSourceFieldsResult(source_fields={"cdc_consistent_point": "0/1"}),
    ),
    ConnectorAction.CDC_ALTER_TABLES: (
        CdcAlterTablesArgs(
            **CDC_SOURCE,
            default_schema="public",
            table_schema="public",
            table="orders",
            add=True,
            active_cdc_tables=[],
        ),
        NoResult(),
    ),
    ConnectorAction.DESTINATION_CHECK_CONNECTION: (NoArgs(), DestinationCheckResult()),
    ConnectorAction.DESTINATION_RUN_TEST_STEP: (
        DestinationTestStepArgs(destination_type="S3", config={"bucket_name": "b"}, step=0),
        DestinationTestStepResult(name="Connect", description="Connect to the bucket", result=None),
    ),
}
FAMILY_ACTIONS = [*WEBHOOK_ACTIONS, *CDC_ACTIONS, *DESTINATION_ACTIONS]
NON_IDEMPOTENT = {
    ConnectorAction.WEBHOOK_CREATE,
    ConnectorAction.WEBHOOK_SYNC_EVENTS,
    ConnectorAction.WEBHOOK_DELETE,
    ConnectorAction.WEBHOOK_INPUTS_UPDATED,
    ConnectorAction.CDC_SETUP_RESOURCES,
    ConnectorAction.CDC_CLEANUP_RESOURCES,
    ConnectorAction.CDC_RECREATE_STREAM,
    ConnectorAction.CDC_ALTER_TABLES,
    ConnectorAction.DESTINATION_CHECK_CONNECTION,
    ConnectorAction.DESTINATION_RUN_TEST_STEP,
}


def request_of(action: ConnectorAction) -> ActionRequest:
    source_type = "Postgres" if action.startswith("cdc.") else "Stripe"
    return build_request(
        action=action,
        args=CASES[action][0],
        request_id="req-1",
        team=TeamContext(team_id=7, organization_id="org-1", region="us"),
        config=ResolvedConfig(source_type=source_type, job_inputs={"host": "db.example.com"}),
    )


@dataclass(frozen=True, kw_only=True)
class Outcome:
    """The shape of the product's `SourceActionOutcome`, which loads Django and every source class."""

    result: ActionResult | None
    error: SourceError | None


@pytest.fixture
def product_outcome(monkeypatch: pytest.MonkeyPatch) -> Callable[[Outcome | Exception], None]:
    """Stands in for the product calls. The product's tests run the real ones, so this suite imports only the contract."""

    def install(outcome: Outcome | Exception) -> None:
        def run(request: object) -> Outcome:
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        for name in ("run_webhook_in_product", "run_cdc_in_product", "run_destination_in_product"):
            monkeypatch.setattr(families, name, run)

    return install


def test_the_families_cover_every_action_that_is_not_a_source_action() -> None:
    assert sorted(FAMILY_ACTIONS) == sorted(action for action in ConnectorAction if not action.startswith("source."))
    assert set(FAMILY_ACTIONS) == set(CASES)
    assert (len(WEBHOOK_ACTIONS), len(CDC_ACTIONS), len(DESTINATION_ACTIONS)) == (5, 6, 2)


def test_every_family_action_has_a_handler_and_a_table_entry_that_matches_its_models() -> None:
    assert set(FAMILY_ACTIONS) <= set(REGISTRY.actions())
    for action, (args, result) in CASES.items():
        assert type(args) is ACTIONS[action].args_model
        assert type(result) is ACTIONS[action].result_model
    assert {action for action in FAMILY_ACTIONS if not ACTIONS[action].idempotent} == NON_IDEMPOTENT


def test_a_family_action_cannot_register_twice() -> None:
    registry = ActionRegistry()
    register_family_handlers(registry)

    with pytest.raises(ValueError):
        register_family_handlers(registry)
    assert registry.actions() == sorted(FAMILY_ACTIONS)


def test_the_flight_process_registers_the_handlers_without_loading_django_or_the_sources() -> None:
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]); import worker.actions; "
        "print([name for name in ('django', 'posthog', 'psycopg', 'boto3') if name in sys.modules])"
    )
    service_dir = Path(__file__).resolve().parents[2]

    completed = subprocess.run(
        [sys.executable, "-c", script, str(service_dir)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=service_dir.parents[1],
    )

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert completed.stdout.strip().splitlines()[-1] == "[]"


@pytest.mark.parametrize("action", FAMILY_ACTIONS)
def test_a_result_of_the_product_becomes_the_result_of_the_response(
    product_outcome: Callable[[Outcome | Exception], None], action: ConnectorAction
) -> None:
    result = CASES[action][1]
    product_outcome(Outcome(result=result, error=None))

    response = InlineDispatcher(REGISTRY).dispatch(request_of(action), DEADLINE)

    assert response.ok
    assert response.result == result


@pytest.mark.parametrize("action", FAMILY_ACTIONS)
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            SourceError(
                code=SourceErrorCode.CONNECTION_FAILED,
                user_message="connection to server failed",
                retryable=True,
                http_status=400,
                detail="OperationalError: connection to server failed",
            ),
            id="expected",
        ),
        pytest.param(
            SourceError(
                code=SourceErrorCode.UNEXPECTED,
                user_message="boom",
                retryable=False,
                http_status=500,
                expected=False,
            ),
            id="not_expected",
        ),
    ],
)
def test_a_classified_error_of_the_product_reaches_the_response_as_it_is(
    product_outcome: Callable[[Outcome | Exception], None], action: ConnectorAction, error: SourceError
) -> None:
    product_outcome(Outcome(result=None, error=error))

    response = InlineDispatcher(REGISTRY).dispatch(request_of(action), DEADLINE)

    assert not response.ok
    assert response.error == error


@pytest.mark.parametrize("action", FAMILY_ACTIONS)
def test_a_refresh_request_of_a_connector_reaches_the_response(
    product_outcome: Callable[[Outcome | Exception], None], action: ConnectorAction
) -> None:
    product_outcome(TokenRefreshRequired(5))

    response = InlineDispatcher(REGISTRY).dispatch(request_of(action), DEADLINE)

    assert response.error == TokenRefreshError(integration_id=5)


@pytest.mark.parametrize("action", FAMILY_ACTIONS)
def test_an_unclassified_exception_becomes_the_unexpected_code_without_its_text(
    product_outcome: Callable[[Outcome | Exception], None], action: ConnectorAction
) -> None:
    product_outcome(RuntimeError("password=hunter2"))

    response = InlineDispatcher(REGISTRY).dispatch(request_of(action), DEADLINE)

    assert isinstance(response.error, SourceError)
    assert response.error.code == SourceErrorCode.UNEXPECTED
    assert "hunter2" not in response.error.model_dump_json()
