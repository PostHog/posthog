"""Conversions between the results of the source webhook methods and the contract models of the `webhook.*` actions.

The worker calls the `*_to_contract` functions on what a source returns. The web process calls the
`*_from_contract` functions on what the worker answers, so a view gets the type that the in-process call gives.
"""

from products.warehouse_sources.backend.connector_gateway.contract import (
    ExternalWebhookInfo as ContractWebhookInfo,
    WebhookCreateResult,
    WebhookInfoResult,
    WebhookOutcomeResult,
)
from products.warehouse_sources.backend.connector_gateway.source_models import to_json_object
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSyncResult,
)


def info_to_contract(info: ExternalWebhookInfo | None) -> WebhookInfoResult:
    if info is None:
        return WebhookInfoResult(info=None)
    return WebhookInfoResult(
        info=ContractWebhookInfo(
            exists=info.exists,
            url=info.url,
            enabled_events=None if info.enabled_events is None else list(info.enabled_events),
            status=info.status,
            description=info.description,
            created_at=info.created_at,
            api_version=info.api_version,
            error=info.error,
        )
    )


def info_from_contract(result: WebhookInfoResult) -> ExternalWebhookInfo | None:
    if result.info is None:
        return None
    return ExternalWebhookInfo(**{name: getattr(result.info, name) for name in ContractWebhookInfo.model_fields})


def creation_to_contract(result: WebhookCreationResult) -> WebhookCreateResult:
    return WebhookCreateResult(
        success=result.success,
        error=result.error,
        extra_inputs=to_json_object(result.extra_inputs),
        pending_inputs=list(result.pending_inputs),
    )


def creation_from_contract(result: WebhookCreateResult) -> WebhookCreationResult:
    return WebhookCreationResult(
        success=result.success,
        error=result.error,
        extra_inputs=dict(result.extra_inputs),
        pending_inputs=list(result.pending_inputs),
    )


def sync_to_contract(result: WebhookSyncResult) -> WebhookOutcomeResult:
    return WebhookOutcomeResult(success=result.success, error=result.error)


def sync_from_contract(result: WebhookOutcomeResult) -> WebhookSyncResult:
    return WebhookSyncResult(success=result.success, error=result.error)


def deletion_to_contract(result: WebhookDeletionResult) -> WebhookOutcomeResult:
    return WebhookOutcomeResult(success=result.success, error=result.error)


def deletion_from_contract(result: WebhookOutcomeResult) -> WebhookDeletionResult:
    return WebhookDeletionResult(success=result.success, error=result.error)


def inputs_updated_to_contract(outcome: tuple[bool, str | None]) -> WebhookOutcomeResult:
    success, error = outcome
    return WebhookOutcomeResult(success=bool(success), error=error)


def inputs_updated_from_contract(result: WebhookOutcomeResult) -> tuple[bool, str | None]:
    return result.success, result.error
