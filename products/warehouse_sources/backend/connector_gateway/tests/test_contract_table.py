import os
import sys
import subprocess
from pathlib import Path

import pytest

from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    CUSTOM_SOURCE_TYPE,
    ActionArgs,
    ActionResult,
    ConnectorAction,
    generate_rust,
    is_idempotent_call,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
# A web request stops at 120 seconds today, so an action that runs longer cannot answer one.
WEB_REQUEST_LIMIT_SECONDS = 120

# These actions change the customer's system, so the router must never send them twice.
NOT_IDEMPOTENT = {
    ConnectorAction.SOURCE_PREVIEW_RESOURCE,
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


@pytest.mark.parametrize("action", list(ConnectorAction))
def test_every_action_has_a_spec_that_fits_in_a_web_request(action: ConnectorAction) -> None:
    spec = ACTIONS[action]

    assert 0 < spec.timeout_seconds <= spec.max_timeout_seconds < WEB_REQUEST_LIMIT_SECONDS
    assert issubclass(spec.args_model, ActionArgs)
    assert issubclass(spec.result_model, ActionResult)


def test_non_idempotent_actions_are_exactly_the_ones_that_change_the_customer_system() -> None:
    assert {action for action, spec in ACTIONS.items() if not spec.idempotent} == NOT_IDEMPOTENT


@pytest.mark.parametrize(
    "action, source_type, expected",
    [
        (ConnectorAction.SOURCE_VALIDATE, "Postgres", True),
        # A Custom source manifest can validate with a POST, so that one call is never sent twice.
        (ConnectorAction.SOURCE_VALIDATE, CUSTOM_SOURCE_TYPE, False),
        (ConnectorAction.SOURCE_DISCOVER_SCHEMAS, CUSTOM_SOURCE_TYPE, True),
        (ConnectorAction.SOURCE_PREVIEW_RESOURCE, CUSTOM_SOURCE_TYPE, False),
        (ConnectorAction.WEBHOOK_CREATE, "Stripe", False),
    ],
)
def test_is_idempotent_call(action: ConnectorAction, source_type: str, expected: bool) -> None:
    assert is_idempotent_call(action, source_type) is expected


# A file under `rust/` outside any crate puts a PR in the universal merge lane, so the router PR that adds
# the crate also checks in the generated table.
@pytest.mark.skipif(
    not (generate_rust.RUST_TABLE_PATH.parents[1] / "Cargo.toml").exists(),
    reason="the router crate and its generated table land in https://github.com/PostHog/posthog/pull/149362",
)
def test_checked_in_rust_table_matches_the_python_table() -> None:
    # Fails when `ACTIONS` changes without a regenerated Rust table. The message names the command to run.
    assert not generate_rust.is_stale(), (
        f"{generate_rust.RUST_TABLE_PATH} is stale. Run `{generate_rust.GENERATE_COMMAND}`."
    )


def test_rust_table_names_every_action_with_its_retry_policy_and_timeouts() -> None:
    rendered = generate_rust.render()

    for action, spec in ACTIONS.items():
        entry = (
            f'        name: "{action.value}",\n'
            f"        idempotent: {str(spec.idempotent).lower()},\n"
            f"        default_timeout_ms: {round(spec.timeout_seconds * 1000):_},\n"
            f"        max_timeout_ms: {round(spec.max_timeout_seconds * 1000):_},\n"
        )
        assert entry in rendered


def test_contract_imports_without_django() -> None:
    env = {key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"}
    code = (
        "import sys\n"
        "import products.warehouse_sources.backend.connector_gateway.contract\n"
        "import products.warehouse_sources.backend.connector_gateway.contract.generate_rust\n"
        "loaded = sorted(name for name in sys.modules if name in ('django', 'posthog') or name.startswith(('django.', 'posthog.')))\n"
        "assert not loaded, loaded\n"
    )

    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
