from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured

from products.warehouse_sources.backend.connector_gateway.classification import classify_webhook
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ActionArgs,
    ActionResult,
    ConnectorAction,
    ResolvedConfig,
    SourceErrorCode,
    TeamContext,
    TokenRefreshRequired,
    WebhookArgs,
    WebhookCreateResult,
    WebhookInfoResult,
    WebhookInputsUpdatedArgs,
    WebhookOutcomeResult,
    WebhookSyncEventsArgs,
    build_request,
)
from products.warehouse_sources.backend.connector_gateway.source_actions import SourceActionOutcome
from products.warehouse_sources.backend.connector_gateway.webhook_actions import (
    WEBHOOKS_UNSUPPORTED_MESSAGE,
    run_webhook_action,
)
from products.warehouse_sources.backend.connector_gateway.webhook_models import (
    creation_from_contract,
    deletion_from_contract,
    info_from_contract,
    inputs_updated_from_contract,
    sync_from_contract,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSource,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import HostNotAllowedError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry

SOURCE_TYPE = "GatewayWebhookFake"
URL = "https://hooks.example.com/w/1"
WEBHOOK_ACTIONS = [action for action in ConnectorAction if str(action).startswith("webhook.")]


class FakeWebhookSource(WebhookSource):
    """Each method returns what it was called with, so that a result shows the arguments the handler passed."""

    source_type = SOURCE_TYPE

    def parse_config(self, job_inputs: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(**job_inputs)

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {}

    @property
    def get_source_config(self) -> Any:
        return None

    @property
    def webhook_template(self) -> Any:
        return None

    @property
    def webhook_resource_map(self) -> dict[str, str]:
        return {}

    def get_webhook_source_manager(self, inputs: Any) -> Any:
        return None

    # The exception that every webhook method raises. A request holds only JSON, so a test sets it here.
    error: Exception | None = None

    def _fail_if_asked(self, config: Any) -> None:
        if self.error is not None:
            raise self.error

    def get_external_webhook_info(
        self, config: Any, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> ExternalWebhookInfo | None:
        self._fail_if_asked(config)
        if getattr(config, "missing", False):
            return None
        return ExternalWebhookInfo(
            exists=True, url=webhook_url, enabled_events=["a"], description=f"{team_id}", api_version=api_version
        )

    def create_webhook(
        self, config: Any, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookCreationResult:
        self._fail_if_asked(config)
        return WebhookCreationResult(
            success=True,
            extra_inputs={"signing_secret": f"{webhook_url}|{team_id}|{api_version}"},
            pending_inputs=["other"],
        )

    def sync_webhook_events(
        self,
        config: Any,
        webhook_url: str,
        team_id: int,
        eligible_schema_names: list[str],
        api_version: str | None = None,
    ) -> WebhookSyncResult:
        self._fail_if_asked(config)
        return WebhookSyncResult(success=False, error=f"{webhook_url}|{team_id}|{eligible_schema_names}|{api_version}")

    def delete_webhook(
        self, config: Any, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookDeletionResult:
        self._fail_if_asked(config)
        return WebhookDeletionResult(success=True, error=f"{webhook_url}|{team_id}|{api_version}")

    def webhook_inputs_updated(
        self, config: Any, webhook_url: str, team_id: int, inputs: dict[str, Any], api_version: str | None = None
    ) -> tuple[bool, str | None]:
        self._fail_if_asked(config)
        return False, f"{webhook_url}|{team_id}|{sorted(inputs.items())}|{api_version}"


class PollingSource:
    source_type = SOURCE_TYPE

    def parse_config(self, job_inputs: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(**job_inputs)

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {}


@pytest.fixture(autouse=True)
def registered_source() -> Iterator[None]:
    with patch.dict(SourceRegistry._sources) as sources:
        sources[SOURCE_TYPE] = FakeWebhookSource()
        yield


def _call(
    action: ConnectorAction, args: ActionArgs, *, error: Exception | None = None, **job_inputs: Any
) -> SourceActionOutcome:
    fake = SourceRegistry._sources[SOURCE_TYPE]
    if isinstance(fake, FakeWebhookSource):
        fake.error = error
    request = build_request(
        action=action,
        args=args,
        request_id="req-1",
        team=TeamContext(team_id=7, organization_id="org-1", region="us"),
        config=ResolvedConfig(source_type=SOURCE_TYPE, job_inputs=job_inputs, api_version="pinned"),
    )
    return run_webhook_action(request)


def _args(action: ConnectorAction) -> ActionArgs:
    model = ACTIONS[action].args_model
    if model is WebhookSyncEventsArgs:
        return WebhookSyncEventsArgs(webhook_url=URL, eligible_schema_names=["a"])
    if model is WebhookInputsUpdatedArgs:
        return WebhookInputsUpdatedArgs(webhook_url=URL, inputs={})
    return WebhookArgs(webhook_url=URL)


@pytest.mark.parametrize(
    ("action", "args", "job_inputs", "convert", "expected"),
    [
        pytest.param(
            ConnectorAction.WEBHOOK_GET_INFO,
            WebhookArgs(webhook_url=URL),
            {},
            lambda r: info_from_contract(r),
            ExternalWebhookInfo(exists=True, url=URL, enabled_events=["a"], description="7", api_version="pinned"),
            id="get_info_uses_the_pin_of_the_config",
        ),
        pytest.param(
            ConnectorAction.WEBHOOK_GET_INFO,
            WebhookArgs(webhook_url=URL),
            {"missing": True},
            lambda r: info_from_contract(r),
            None,
            id="get_info_without_a_webhook",
        ),
        pytest.param(
            ConnectorAction.WEBHOOK_CREATE,
            WebhookArgs(webhook_url=URL),
            {},
            creation_from_contract,
            WebhookCreationResult(
                success=True, extra_inputs={"signing_secret": f"{URL}|7|pinned"}, pending_inputs=["other"]
            ),
            id="create",
        ),
        pytest.param(
            ConnectorAction.WEBHOOK_SYNC_EVENTS,
            WebhookSyncEventsArgs(webhook_url=URL, eligible_schema_names=["a", "b"]),
            {},
            sync_from_contract,
            WebhookSyncResult(success=False, error=f"{URL}|7|['a', 'b']|pinned"),
            id="sync_events",
        ),
        pytest.param(
            ConnectorAction.WEBHOOK_DELETE,
            WebhookArgs(webhook_url=URL),
            {},
            deletion_from_contract,
            WebhookDeletionResult(success=True, error=f"{URL}|7|pinned"),
            id="delete",
        ),
        pytest.param(
            ConnectorAction.WEBHOOK_INPUTS_UPDATED,
            WebhookInputsUpdatedArgs(webhook_url=URL, inputs={"signing_secret": "s"}),
            {},
            inputs_updated_from_contract,
            (False, f"{URL}|7|[('signing_secret', 's')]|pinned"),
            id="inputs_updated",
        ),
    ],
)
def test_a_webhook_action_gives_what_the_source_method_gives_in_process(
    action: ConnectorAction,
    args: ActionArgs,
    job_inputs: dict[str, Any],
    convert: Callable[[Any], Any],
    expected: Any,
) -> None:
    outcome = _call(action, args, **job_inputs)

    assert outcome.error is None and outcome.result is not None
    assert type(outcome.result) is ACTIONS[action].result_model
    assert convert(outcome.result) == expected


def test_every_webhook_action_is_covered_by_the_cases() -> None:
    covered = {
        ConnectorAction.WEBHOOK_GET_INFO,
        ConnectorAction.WEBHOOK_CREATE,
        ConnectorAction.WEBHOOK_SYNC_EVENTS,
        ConnectorAction.WEBHOOK_DELETE,
        ConnectorAction.WEBHOOK_INPUTS_UPDATED,
    }
    assert covered == set(WEBHOOK_ACTIONS)


@pytest.mark.parametrize("action", WEBHOOK_ACTIONS)
@pytest.mark.parametrize(
    ("error", "code", "expected", "status"),
    [
        pytest.param(
            ValueError("The API key cannot manage webhooks"), SourceErrorCode.UNEXPECTED, False, 500, id="any"
        ),
        pytest.param(
            HostNotAllowedError("Database host not allowed"), SourceErrorCode.HOST_NOT_ALLOWED, True, 400, id="host"
        ),
        pytest.param(NotImplementedError("nope"), SourceErrorCode.NOT_SUPPORTED, False, 501, id="not_implemented"),
    ],
)
def test_a_failure_of_a_webhook_call_keeps_the_text_that_the_views_show(
    action: ConnectorAction, error: Exception, code: SourceErrorCode, expected: bool, status: int
) -> None:
    outcome = _call(action, _args(action), error=error)

    assert outcome.result is None and outcome.error is not None
    assert (outcome.error.code, outcome.error.expected, outcome.error.http_status) == (code, expected, status)
    assert outcome.error.user_message == str(error)
    assert outcome.error.exception_type == f"{type(error).__module__}.{type(error).__qualname__}"
    assert outcome.error.detail.endswith(str(error))


def test_an_exception_with_no_text_still_gives_a_message() -> None:
    error = classify_webhook(NotImplementedError(), None)

    assert error.user_message == "NotImplementedError"


@pytest.mark.parametrize("action", WEBHOOK_ACTIONS)
def test_a_token_refresh_that_the_connector_asks_for_is_raised_for_django(action: ConnectorAction) -> None:
    with pytest.raises(TokenRefreshRequired):
        _call(action, _args(action), error=TokenRefreshRequired(5))


@pytest.mark.parametrize("action", WEBHOOK_ACTIONS)
def test_a_call_that_needs_a_store_the_worker_lacks_reaches_the_dispatcher_unclassified(
    action: ConnectorAction,
) -> None:
    with pytest.raises(ImproperlyConfigured):
        _call(action, _args(action), error=ImproperlyConfigured("settings.DATABASES is improperly configured"))


@pytest.mark.parametrize("action", WEBHOOK_ACTIONS)
def test_a_source_without_webhooks_answers_with_the_message_of_the_view(action: ConnectorAction) -> None:
    with patch.dict(SourceRegistry._sources) as sources:
        sources[SOURCE_TYPE] = PollingSource()
        outcome = _call(action, _args(action))

    assert outcome.error is not None
    assert outcome.error.code == SourceErrorCode.NOT_SUPPORTED
    assert outcome.error.user_message == WEBHOOKS_UNSUPPORTED_MESSAGE
    assert outcome.error.http_status == 501


def test_a_result_model_matches_the_action_table_and_hides_the_secrets() -> None:
    outcome = _call(ConnectorAction.WEBHOOK_CREATE, WebhookArgs(webhook_url=URL))

    result: ActionResult | None = outcome.result
    assert isinstance(result, WebhookCreateResult)
    assert "signing_secret" not in repr(result)
    assert isinstance(_call(ConnectorAction.WEBHOOK_GET_INFO, WebhookArgs(webhook_url=URL)).result, WebhookInfoResult)
    assert isinstance(_call(ConnectorAction.WEBHOOK_DELETE, WebhookArgs(webhook_url=URL)).result, WebhookOutcomeResult)
