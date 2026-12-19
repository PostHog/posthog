"""Args and results of the `webhook.*` actions. Every action but `webhook.get_info` changes the vendor's webhook."""

from pydantic import Field

from products.warehouse_sources.backend.connector_gateway.contract.actions.base import ActionArgs, ActionResult
from products.warehouse_sources.backend.connector_gateway.contract.envelope import ContractModel, JsonObject


class WebhookArgs(ActionArgs):
    webhook_url: str


class WebhookSyncEventsArgs(WebhookArgs):
    eligible_schema_names: list[str]


class WebhookInputsUpdatedArgs(WebhookArgs):
    # The webhook inputs the user saved, such as a signing secret.
    inputs: JsonObject = Field(repr=False)


class ExternalWebhookInfo(ContractModel):
    """`common.base.ExternalWebhookInfo`."""

    exists: bool
    url: str | None = None
    enabled_events: list[str] | None = None
    status: str | None = None
    description: str | None = None
    created_at: str | None = None
    api_version: str | None = None
    error: str | None = None


class WebhookInfoResult(ActionResult):
    info: ExternalWebhookInfo | None


class WebhookCreateResult(ActionResult):
    """`common.base.WebhookCreationResult`."""

    success: bool
    error: str | None = None
    # Values the vendor returned on create, such as the webhook signing secret.
    extra_inputs: JsonObject = Field(default_factory=dict, repr=False)
    pending_inputs: list[str] = Field(default_factory=list)


class WebhookOutcomeResult(ActionResult):
    """`WebhookSyncResult`, `WebhookDeletionResult`, and the `(success, error)` of `webhook_inputs_updated`."""

    success: bool
    error: str | None = None
