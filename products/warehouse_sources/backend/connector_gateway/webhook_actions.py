"""The `webhook.*` actions: run one webhook method of the source inside `source_call`, and answer with the result model.

The worker's handler calls `run_webhook_action` and nothing else of the product. The methods are the ones of
`WebhookSource`, so a webhook call gives the result that the web process gets from the source. A call that
raises comes back as a `SourceError` whose user message is `str(error)`, because the views show that text.
Webhook results can hold a signing secret, so nothing here logs a result.
"""

from collections.abc import Callable

from products.warehouse_sources.backend.connector_gateway.classification import classify_webhook, source_error
from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionRequest,
    ActionResult,
    ConnectorAction,
    SourceErrorCode,
    WebhookArgs,
    WebhookInputsUpdatedArgs,
    WebhookSyncEventsArgs,
)
from products.warehouse_sources.backend.connector_gateway.source_actions import (
    SourceActionOutcome,
    args_of,
    run_action_handlers,
)
from products.warehouse_sources.backend.connector_gateway.source_calls import (
    NOT_IMPLEMENTED_STATUS,
    SourceCall,
    SourceCallFailed,
    source_call,
)
from products.warehouse_sources.backend.connector_gateway.webhook_models import (
    creation_to_contract,
    deletion_to_contract,
    info_to_contract,
    inputs_updated_to_contract,
    sync_to_contract,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookSource

WEBHOOKS_UNSUPPORTED_MESSAGE = "This source type does not support webhooks"


def run_webhook_action(request: ActionRequest) -> SourceActionOutcome:
    return run_action_handlers(request, _HANDLERS, family="webhook")


def _webhook_source(prepared: SourceCall) -> WebhookSource:
    source = prepared.source
    if not isinstance(source, WebhookSource):
        raise SourceCallFailed(
            source_error(
                SourceErrorCode.NOT_SUPPORTED,
                WEBHOOKS_UNSUPPORTED_MESSAGE,
                retryable=False,
                http_status=NOT_IMPLEMENTED_STATUS,
            )
        )
    return source


def _get_info(request: ActionRequest) -> ActionResult:
    args = args_of(request, WebhookArgs)
    with source_call(request, classifier=classify_webhook) as prepared:
        info = _webhook_source(prepared).get_external_webhook_info(
            prepared.config, args.webhook_url, prepared.team_id, api_version=prepared.api_version
        )
    return info_to_contract(info)


def _create(request: ActionRequest) -> ActionResult:
    args = args_of(request, WebhookArgs)
    with source_call(request, classifier=classify_webhook) as prepared:
        created = _webhook_source(prepared).create_webhook(
            prepared.config, args.webhook_url, prepared.team_id, api_version=prepared.api_version
        )
    return creation_to_contract(created)


def _sync_events(request: ActionRequest) -> ActionResult:
    args = args_of(request, WebhookSyncEventsArgs)
    with source_call(request, classifier=classify_webhook) as prepared:
        synced = _webhook_source(prepared).sync_webhook_events(
            prepared.config,
            args.webhook_url,
            prepared.team_id,
            list(args.eligible_schema_names),
            api_version=prepared.api_version,
        )
    return sync_to_contract(synced)


def _delete(request: ActionRequest) -> ActionResult:
    args = args_of(request, WebhookArgs)
    with source_call(request, classifier=classify_webhook) as prepared:
        deleted = _webhook_source(prepared).delete_webhook(
            prepared.config, args.webhook_url, prepared.team_id, api_version=prepared.api_version
        )
    return deletion_to_contract(deleted)


def _inputs_updated(request: ActionRequest) -> ActionResult:
    args = args_of(request, WebhookInputsUpdatedArgs)
    with source_call(request, classifier=classify_webhook) as prepared:
        outcome = _webhook_source(prepared).webhook_inputs_updated(
            prepared.config, args.webhook_url, prepared.team_id, dict(args.inputs), api_version=prepared.api_version
        )
    return inputs_updated_to_contract(outcome)


_HANDLERS: dict[ConnectorAction, Callable[[ActionRequest], ActionResult]] = {
    ConnectorAction.WEBHOOK_GET_INFO: _get_info,
    ConnectorAction.WEBHOOK_CREATE: _create,
    ConnectorAction.WEBHOOK_SYNC_EVENTS: _sync_events,
    ConnectorAction.WEBHOOK_DELETE: _delete,
    ConnectorAction.WEBHOOK_INPUTS_UPDATED: _inputs_updated,
}

__all__ = ["run_webhook_action"]
