import sys
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from products.warehouse_sources.backend.facade.connector_gateway import ConnectorAction, GatewayErrorKind

from ..actions import (
    REGISTRY,
    Deadline,
    source as source_handler,
)
from ..actions.source import SOURCE_ACTIONS
from ..dispatch import InlineDispatcher
from .conftest import build_request

DEADLINE = Deadline(expires_at=float("inf"), is_cancelled=lambda: False)


@dataclass(frozen=True, kw_only=True)
class SourceActionFailure:
    kind: GatewayErrorKind
    message: str
    expected: bool
    exception_type: str | None
    enum_code: str | None


@dataclass(frozen=True, kw_only=True)
class SourceActionResult:
    result: Any
    failure: SourceActionFailure | None


@pytest.fixture
def product_outcome(monkeypatch: pytest.MonkeyPatch) -> Callable[[SourceActionResult], None]:
    """Stands in for the product's `run_source_action`, which loads Django and every source class.

    The product's tests run the real one. Here the handler gets a fixed outcome, so this suite imports only
    the contract, as the CI step that runs it expects.
    """

    def install(outcome: SourceActionResult) -> None:
        monkeypatch.setattr(source_handler, "run_source_action", lambda request: outcome)

    return install


def test_every_source_action_has_a_handler() -> None:
    assert SOURCE_ACTIONS == [action for action in ConnectorAction if str(action).startswith("source.")]
    assert set(SOURCE_ACTIONS) <= set(REGISTRY.actions())
    assert len(SOURCE_ACTIONS) == 9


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
    product_outcome: Callable[[SourceActionResult], None], action: ConnectorAction
) -> None:
    product_outcome(SourceActionResult(result={"seen": str(action)}, failure=None))

    response = InlineDispatcher(REGISTRY).dispatch(build_request(action=action, deadline_seconds=5), DEADLINE)

    assert response.ok
    assert response.result == {"seen": str(action)}


@pytest.mark.parametrize(
    ("failure", "retry_safe"),
    [
        pytest.param(
            SourceActionFailure(
                kind=GatewayErrorKind.SOURCE_ERROR,
                message="password authentication failed",
                expected=True,
                exception_type="psycopg.OperationalError",
                enum_code=None,
            ),
            False,
            id="source_error",
        ),
        pytest.param(
            SourceActionFailure(
                kind=GatewayErrorKind.TOKEN_REFRESH_REQUIRED,
                message="Integration 5 needs an access token refresh",
                expected=True,
                exception_type="TokenRefreshRequired",
                enum_code=None,
            ),
            False,
            id="token_refresh",
        ),
        pytest.param(
            SourceActionFailure(
                kind=GatewayErrorKind.HOST_NOT_ALLOWED,
                message="host resolves to a private address",
                expected=True,
                exception_type="HostNotAllowedError",
                enum_code="host_not_allowed",
            ),
            False,
            id="host_not_allowed",
        ),
    ],
)
def test_a_failure_of_the_product_becomes_the_error_of_the_response(
    product_outcome: Callable[[SourceActionResult], None], failure: SourceActionFailure, retry_safe: bool
) -> None:
    product_outcome(SourceActionResult(result=None, failure=failure))

    response = InlineDispatcher(REGISTRY).dispatch(
        build_request(action=ConnectorAction.SOURCE_GET_SCHEMAS, deadline_seconds=5), DEADLINE
    )

    error: Any = response.error
    assert not response.ok and error is not None
    assert (error.kind, error.message, error.expected, error.exception_type, error.enum_code) == (
        failure.kind,
        failure.message,
        failure.expected,
        failure.exception_type,
        failure.enum_code,
    )
    assert error.retry_safe is retry_safe


@pytest.mark.parametrize(
    ("deadline", "runs"),
    [
        pytest.param(Deadline(expires_at=0.0, is_cancelled=lambda: False), False, id="expired"),
        pytest.param(Deadline(expires_at=float("inf"), is_cancelled=lambda: True), False, id="cancelled"),
        pytest.param(DEADLINE, True, id="open"),
    ],
)
def test_a_call_whose_deadline_has_passed_does_not_start_the_source(
    product_outcome: Callable[[SourceActionResult], None], deadline: Deadline, runs: bool
) -> None:
    product_outcome(SourceActionResult(result={"ran": True}, failure=None))

    response = InlineDispatcher(REGISTRY).dispatch(
        build_request(action=ConnectorAction.SOURCE_GET_SCHEMAS, deadline_seconds=5), deadline
    )

    assert response.ok is runs
    if not runs:
        assert response.error is not None and response.error.kind == GatewayErrorKind.TIMEOUT
