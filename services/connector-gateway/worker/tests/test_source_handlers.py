import sys
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from products.warehouse_sources.backend.facade.connector_gateway import (
    AccountKind,
    ActionArgs,
    ActionRequest,
    ActionResult,
    ConnectionMetadataArgs,
    ConnectionMetadataResult,
    ConnectorAction,
    DescribeSchemaArgs,
    DescribeSchemaResult,
    DiscoverSchemasArgs,
    DiscoverSchemasResult,
    EndpointPermissionsArgs,
    EndpointPermissionsResult,
    ListAccountsArgs,
    ListAccountsResult,
    PreviewResourceArgs,
    PreviewResourceResult,
    ResolvedConfig,
    SourceError,
    SourceErrorCode,
    TeamContext,
    TokenRefreshError,
    TokenRefreshRequired,
    ValidateArgs,
    ValidateResult,
    build_request,
)

from ..actions import (
    REGISTRY,
    Deadline,
    source as source_handler,
)
from ..actions.source import SOURCE_ACTIONS
from ..dispatch import InlineDispatcher

DEADLINE = Deadline(expires_at=float("inf"), is_cancelled=lambda: False)

RESULTS: dict[ConnectorAction, ActionResult] = {
    ConnectorAction.SOURCE_VALIDATE: ValidateResult(valid=True),
    ConnectorAction.SOURCE_DISCOVER_SCHEMAS: DiscoverSchemasResult(schemas=[]),
    ConnectorAction.SOURCE_DESCRIBE_SCHEMA: DescribeSchemaResult(source_schema=None),
    ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS: EndpointPermissionsResult(permissions={}),
    ConnectorAction.SOURCE_GET_CONNECTION_METADATA: ConnectionMetadataResult(metadata=None),
    ConnectorAction.SOURCE_LIST_ACCOUNTS: ListAccountsResult(accounts=[]),
    ConnectorAction.SOURCE_PREVIEW_RESOURCE: PreviewResourceResult(rows=[], row_count=0, columns=[]),
}


ARGS: dict[ConnectorAction, ActionArgs] = {
    ConnectorAction.SOURCE_VALIDATE: ValidateArgs(),
    ConnectorAction.SOURCE_DISCOVER_SCHEMAS: DiscoverSchemasArgs(),
    ConnectorAction.SOURCE_DESCRIBE_SCHEMA: DescribeSchemaArgs(name="orders", schema_metadata={}),
    ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS: EndpointPermissionsArgs(endpoints=["orders"]),
    ConnectorAction.SOURCE_GET_CONNECTION_METADATA: ConnectionMetadataArgs(),
    ConnectorAction.SOURCE_LIST_ACCOUNTS: ListAccountsArgs(kind=AccountKind.OAUTH, integration_id=4),
    ConnectorAction.SOURCE_PREVIEW_RESOURCE: PreviewResourceArgs(resource_name="users"),
}


def request_of(action: ConnectorAction) -> ActionRequest:
    return build_request(
        action=action,
        args=ARGS[action],
        request_id="req-1",
        team=TeamContext(team_id=7, organization_id="org-1", region="us"),
        config=ResolvedConfig(source_type="Postgres", job_inputs={"host": "db.example.com"}),
    )


@dataclass(frozen=True, kw_only=True)
class Outcome:
    """The shape of the product's `SourceActionOutcome`, which loads Django and every source class."""

    result: ActionResult | None
    error: SourceError | None


@pytest.fixture
def product_outcome(monkeypatch: pytest.MonkeyPatch) -> Callable[[Outcome | Exception], None]:
    """Stands in for the product call. The product's tests run the real one, so this suite imports only the contract."""

    def install(outcome: Outcome | Exception) -> None:
        def run(request: object) -> Outcome:
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(source_handler, "run_in_product", run)

    return install


def test_every_source_action_has_a_handler() -> None:
    assert set(SOURCE_ACTIONS) == set(RESULTS)
    assert set(SOURCE_ACTIONS) <= set(REGISTRY.actions())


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


@pytest.mark.parametrize("action", SOURCE_ACTIONS)
def test_a_result_of_the_product_becomes_the_result_of_the_response(
    product_outcome: Callable[[Outcome | Exception], None], action: ConnectorAction
) -> None:
    product_outcome(Outcome(result=RESULTS[action], error=None))

    response = InlineDispatcher(REGISTRY).dispatch(request_of(action), DEADLINE)

    assert response.ok
    assert response.result == RESULTS[action]


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            SourceError(
                code=SourceErrorCode.INVALID_CREDENTIALS,
                user_message="Could not authenticate with the source. Check the connection credentials.",
                retryable=False,
                http_status=400,
                detail="password authentication failed for user x",
            ),
            id="invalid_credentials",
        ),
        pytest.param(
            SourceError(
                code=SourceErrorCode.TEMPORARY_HOST_RESOLUTION,
                user_message="Could not resolve the source host right now. Try again in a moment.",
                retryable=True,
                http_status=400,
            ),
            id="retryable",
        ),
        pytest.param(
            SourceError(
                code=SourceErrorCode.SCHEMA_DISCOVERY_FAILED,
                user_message="Could not fetch schemas from source.",
                retryable=True,
                http_status=400,
                expected=False,
            ),
            id="not_expected",
        ),
    ],
)
def test_a_classified_error_of_the_product_reaches_the_response_as_it_is(
    product_outcome: Callable[[Outcome | Exception], None], error: SourceError
) -> None:
    product_outcome(Outcome(result=None, error=error))

    response = InlineDispatcher(REGISTRY).dispatch(request_of(ConnectorAction.SOURCE_VALIDATE), DEADLINE)

    assert not response.ok
    assert response.error == error


def test_a_refresh_request_of_a_connector_reaches_the_response(
    product_outcome: Callable[[Outcome | Exception], None],
) -> None:
    product_outcome(TokenRefreshRequired(5))

    response = InlineDispatcher(REGISTRY).dispatch(request_of(ConnectorAction.SOURCE_VALIDATE), DEADLINE)

    assert response.error == TokenRefreshError(integration_id=5)


def test_an_unclassified_exception_becomes_the_unexpected_code_without_its_text(
    product_outcome: Callable[[Outcome | Exception], None],
) -> None:
    product_outcome(RuntimeError("password=hunter2"))

    response = InlineDispatcher(REGISTRY).dispatch(request_of(ConnectorAction.SOURCE_VALIDATE), DEADLINE)

    assert isinstance(response.error, SourceError)
    assert response.error.code == SourceErrorCode.UNEXPECTED
    assert "hunter2" not in response.error.model_dump_json()
