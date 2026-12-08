"""Serializers and endpoints for webhook setup."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Collection, Mapping
from typing import Any

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.utils import action

from products.cdp.backend.facade.api import HogFunctionSerializer
from products.cdp.backend.facade.models import HogFunction
from products.cdp.backend.presentation.serializers import InputsSerializer
from products.data_warehouse.backend.facade.api import (
    delete_webhook_and_hog_function,
    get_or_create_webhook_hog_function,
    get_webhook_url,
    store_webhook_extra_inputs,
    sync_external_data_job_workflow,
)
from products.data_warehouse.backend.facade.contracts import WebhookHogFunctionCreateResult
from products.warehouse_sources.backend.facade.connector_executor import get_executor
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.facade.source_management import (
    Config,
    ExternalWebhookInfo,
    SourceSchema,
    WebhookSource,
    known_source_key,
)

from . import base


class SourceSetupWebhookSerializer(serializers.Serializer):
    success = serializers.BooleanField(
        help_text=(
            "Whether the webhook was registered with the external service. When true, webhook-capable tables "
            "(including webhook-only ones) sync via real-time webhooks; when false, tables fall back to the "
            "polling sync defaults and webhook-only tables stay disabled."
        )
    )
    webhook_url = serializers.CharField(
        allow_null=True, help_text="The PostHog endpoint the external service delivers events to."
    )
    error = serializers.CharField(
        allow_null=True, help_text="Why webhook registration failed (e.g. the credentials lack webhook permissions)."
    )
    pending_inputs = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Webhook input names the user still needs to provide (e.g. a signing secret the external API did not "
            "return on create). Submit them via the update_webhook_inputs endpoint."
        ),
    )


class WebhookHogFunctionSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="ID of the webhook delivery hog function.")
    name = serializers.CharField(help_text="Name of the webhook delivery hog function.")
    enabled = serializers.BooleanField(help_text="Whether the webhook delivery function is enabled.")
    created_at = serializers.CharField(help_text="When the webhook delivery function was created (ISO 8601).")
    status = serializers.DictField(
        child=serializers.JSONField(),
        help_text="Delivery health reported by the pipeline: `state` and `tokens` counters.",
    )


class WebhookExternalStatusSerializer(serializers.Serializer):
    exists = serializers.BooleanField(help_text="Whether the webhook exists on the external service.")
    url = serializers.CharField(allow_null=True, allow_blank=True, help_text="The webhook URL on the external service.")
    enabled_events = serializers.ListField(
        child=serializers.CharField(), allow_null=True, help_text="Events the external webhook is subscribed to."
    )
    status = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        help_text="Delivery health as the external service reports it (e.g. 'enabled').",
    )
    description = serializers.CharField(
        allow_null=True, allow_blank=True, help_text="Description the external service holds for it."
    )
    created_at = serializers.CharField(
        allow_null=True, allow_blank=True, help_text="When the external webhook was created."
    )
    api_version = serializers.CharField(
        allow_null=True, allow_blank=True, help_text="Vendor API version the endpoint delivers at, when pinned."
    )
    error = serializers.CharField(
        allow_null=True, allow_blank=True, help_text="Read error the external service returned, if any."
    )


class WebhookInfoResponseSerializer(serializers.Serializer):
    supports_webhooks = serializers.BooleanField(
        help_text="Whether the source type supports webhooks at all. When false, the other fields are absent."
    )
    exists = serializers.BooleanField(
        help_text="Whether a PostHog webhook delivery function exists for this source yet."
    )
    auto_creation_blocked_reason = serializers.CharField(
        allow_null=True,
        help_text=(
            "Set when the connection's credentials can never create the webhook, so only manual setup is left. "
            "Null means 'not known to be blocked'."
        ),
    )
    hog_function = WebhookHogFunctionSerializer(
        allow_null=True, help_text="The webhook delivery function, present once the webhook exists."
    )
    webhook_url = serializers.CharField(
        allow_null=True, help_text="The PostHog endpoint the external service delivers events to."
    )
    schema_mapping = serializers.DictField(
        child=serializers.CharField(),
        help_text="Resource name to external schema id, as configured on the webhook function.",
    )
    inputs = InputsSerializer(
        required=False,
        help_text="Current webhook function inputs keyed by the source's declared webhook field names.",
    )
    external_status = WebhookExternalStatusSerializer(
        allow_null=True, help_text="Live webhook state as the external service reports it, when it could be read."
    )
    missing_events = serializers.ListField(
        required=False,
        child=serializers.CharField(),
        help_text="Desired provider events not yet on the webhook (manual setup, or created before a new table).",
    )
    missing_inputs = serializers.ListField(
        required=False,
        child=serializers.CharField(),
        help_text="Required webhook field names with no value yet. Deliveries are dropped while any is missing.",
    )


class WebhookInfoBlockedResponseSerializer(serializers.Serializer):
    supports_webhooks = serializers.BooleanField(help_text="Whether the source type supports webhooks. True here.")
    exists = serializers.BooleanField(help_text="Always false: no webhook function exists yet.")
    auto_creation_blocked_reason = serializers.CharField(
        help_text="Why automatic creation can't proceed, so only manual setup is left."
    )


class CreateWebhookResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(help_text="Whether the webhook was created and registered with the source.")
    webhook_url = serializers.CharField(
        allow_null=True, allow_blank=True, help_text="The PostHog endpoint the external service delivers events to."
    )
    error = serializers.CharField(
        allow_null=True, allow_blank=True, help_text="Why creation failed, when success is false."
    )
    pending_inputs = serializers.ListField(
        child=serializers.CharField(),
        help_text="Inputs the external service needs before delivery works. Submit via update_webhook_inputs.",
    )


class UpdateWebhookInputsRequestSerializer(serializers.Serializer):
    inputs = serializers.DictField(
        child=serializers.CharField(),
        help_text=(
            "Webhook input values keyed by the source's declared webhook field names, for example "
            '`{"signing_secret": "..."}`. Only keys the source type declares as webhook fields are accepted, '
            "and a required field cannot be blank."
        ),
    )


class UpdateWebhookInputsResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(help_text="Whether the inputs were saved and pushed to the external service.")


class DeleteWebhookResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(help_text="Whether the webhook delivery function was deleted.")
    external_deleted = serializers.BooleanField(
        help_text=(
            "Whether the webhook was also removed from the external service. False when the source config was "
            "already gone and only the local function was cleaned up, or when the external call failed."
        )
    )
    error = serializers.CharField(
        allow_null=True, allow_blank=True, help_text="Why the external deletion failed, when external_deleted is false."
    )


@dataclasses.dataclass(frozen=True)
class _WebhookRegistration:
    success: bool
    webhook_url: str
    error: str | None
    pending_inputs: list[str]


class ExternalDataSourceWebhookSetupMixin(base.ExternalDataSourceViewSetBase):
    def _auto_register_webhook(
        self,
        source: WebhookSource,
        source_config: Config,
        source_id: str,
        source_schemas: list[SourceSchema],
        permission_errors: Mapping[str, str | None] | None = None,
        only_tables: Collection[str] | None = None,
    ) -> dict | None:
        """Best-effort webhook auto-registration for one-shot setup.

        The source was just created with polling sync defaults (webhook-only tables disabled). If the
        source supports webhook auto-creation and the credentials allow it, register the webhook and
        switch every webhook-capable table to the webhook sync method — unlocking webhook-only tables.
        Failure never breaks setup: the polling defaults stay in place and webhook-only tables remain
        disabled, exactly as if the source didn't support webhooks.
        """
        # Tables marked `should_sync_default=False` need explicit opt-in even when webhook-capable —
        # one-shot setup must not force-enable what the schema picker would leave off (the same
        # contract `build_default_schemas` honors). A table the credentials can't read is excluded
        # for the same reason: a webhook can't deliver rows the connection was denied.
        denied = {name for name, reason in (permission_errors or {}).items() if reason}
        webhook_capable = {
            s.name for s in source_schemas if s.supports_webhooks and s.should_sync_default and s.name not in denied
        }
        if only_tables is not None:
            # The caller chose its tables, so the webhook must not turn on any others.
            webhook_capable &= set(only_tables)
        if not webhook_capable or source.webhook_template is None:
            return None

        instance = ExternalDataSource.objects.get(pk=source_id, team_id=self.team_id)
        # Registration can't succeed on a connection whose grants exclude webhook management, and
        # one-shot setup has no manual-fallback UI to fall back into: leave the polling defaults.
        blocked_reason = self._webhook_creation_blocked_reason(source, instance)
        if blocked_reason is not None:
            return {"success": False, "webhook_url": None, "error": blocked_reason, "pending_inputs": []}

        eligible_schemas = list(
            ExternalDataSchema.objects.filter(source=instance, team_id=self.team_id, name__in=webhook_capable).exclude(
                deleted=True
            )
        )
        if not eligible_schemas:
            return None

        def failure(error: str | None) -> dict:
            return {"success": False, "webhook_url": None, "error": error, "pending_inputs": []}

        try:
            hog_fn_result = get_or_create_webhook_hog_function(
                team=self.team,
                source=source,
                source_id=str(instance.pk),
                eligible_schemas=eligible_schemas,
                config=source_config,
            )
            if hog_fn_result.error or hog_fn_result.hog_function_id is None:
                return failure(hog_fn_result.error)

            registration = self._register_webhook(
                source,
                source_config,
                hog_fn_result,
                api_version=source.resolve_api_version(instance.api_version),
            )
        except Exception as e:
            base.capture_exception(e, {"source_id": source_id, "team_id": self.team_id})
            return failure(str(e))

        if not registration.success:
            # The external registration failed (e.g. credentials can't create webhooks), so the
            # handler would never receive events — remove it and keep the polling defaults.
            hog_function = HogFunction.objects.get(id=hog_fn_result.hog_function_id, team_id=self.team_id)
            hog_function.deleted = True
            hog_function.enabled = False
            hog_function.save(update_fields=["deleted", "enabled"])
            return failure(registration.error)

        for schema in eligible_schemas:
            newly_enabled = not schema.should_sync
            schema.sync_type = ExternalDataSchema.SyncType.WEBHOOK
            schema.should_sync = True
            schema.save(update_fields=["sync_type", "should_sync"])
            if newly_enabled:
                # Webhook-only tables were created disabled, so no sync schedule exists yet. The
                # schedule still matters for webhook schemas: it ingests the buffered webhook events.
                try:
                    sync_external_data_job_workflow(schema, create=True)
                except Exception as e:
                    base.logger.exception(
                        "Could not create sync schedule for webhook schema", exc_info=e, schema_id=str(schema.id)
                    )

        return {
            "success": True,
            "webhook_url": registration.webhook_url,
            "error": None,
            "pending_inputs": list(registration.pending_inputs),
        }

    def _register_webhook(
        self,
        source: WebhookSource,
        config: Config,
        hog_fn_result: WebhookHogFunctionCreateResult,
        api_version: str | None,
    ) -> _WebhookRegistration:
        """Create the external webhook and save any extra inputs (e.g. signing secret) onto the HogFunction."""
        assert hog_fn_result.hog_function_id is not None

        result = get_executor(self.team_id).webhook_create(
            source.source_type, config, self.team_id, hog_fn_result.webhook_url, api_version=api_version
        )
        if result.success and result.extra_inputs:
            store_webhook_extra_inputs(hog_fn_result.hog_function_id, self.team_id, result.extra_inputs)

        return _WebhookRegistration(
            success=result.success,
            webhook_url=hog_fn_result.webhook_url,
            error=result.error,
            pending_inputs=list(result.pending_inputs),
        )

    def _delete_external_webhook(
        self, source: WebhookSource, config: Config, api_version: str | None
    ) -> Callable[[str], tuple[bool, str | None]]:
        """The call that removes the webhook from the external service, for the HogFunction cleanup helper."""
        executor = get_executor(self.team_id)

        def delete_external(webhook_url: str) -> tuple[bool, str | None]:
            result = executor.webhook_delete(
                source.source_type, config, self.team.pk, webhook_url, api_version=api_version
            )
            return result.success, result.error

        return delete_external

    def _compute_missing_webhook_events(
        self,
        source: WebhookSource,
        config: Any,
        instance: ExternalDataSource,
        external_status: ExternalWebhookInfo | None,
    ) -> list[str]:
        """Desired events not yet on the provider webhook — surfaced so manual-webhook users
        (or keys lacking webhook-write scope) know what to add."""
        if not external_status or not external_status.exists or external_status.error:
            return []

        eligible_schema_names = list(
            ExternalDataSchema.objects.filter(
                source=instance,
                team_id=self.team_id,
                sync_type=ExternalDataSchema.SyncType.WEBHOOK,
                should_sync=True,
            )
            .exclude(deleted=True)
            .values_list("name", flat=True)
        )

        desired = source.get_desired_webhook_events(config, eligible_schema_names)
        if not desired:
            return []

        current = set(external_status.enabled_events or [])
        if "*" in current:
            return []

        return sorted(e for e in desired if e not in current)

    def _webhook_creation_blocked_reason(self, source: WebhookSource, instance: ExternalDataSource) -> str | None:
        """Ask the source whether this connection can never create the provider-side webhook.
        Best-effort: an unparseable config or a source-side failure leaves the button offered,
        which is the behavior before the check existed."""
        try:
            source_inputs = SourceInputsStore.load(instance)
            if not source_inputs:
                return None
            return source.webhook_creation_blocked_reason(source.parse_config(source_inputs), self.team_id)
        except Exception as e:
            base.capture_exception(e)
            return None

    @extend_schema(responses=WebhookInfoResponseSerializer)
    @action(methods=["GET"], detail=True)
    def webhook_info(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance: ExternalDataSource = self.get_object()
        source_type = known_source_key(instance.source_type)
        source = base.SourceRegistry.get_source(source_type)

        if not isinstance(source, WebhookSource):
            return Response(
                status=status.HTTP_200_OK,
                data=WebhookInfoResponseSerializer(
                    {
                        "supports_webhooks": False,
                        "exists": False,
                        "auto_creation_blocked_reason": None,
                        "hog_function": None,
                        "webhook_url": None,
                        "schema_mapping": {},
                        "external_status": None,
                    }
                ).data,
            )

        blocked_reason = self._webhook_creation_blocked_reason(source, instance)

        hog_function = HogFunction.objects.filter(
            team=self.team,
            type="warehouse_source_webhook",
            inputs__source_id__value=str(instance.pk),
            deleted=False,
        ).first()

        if not hog_function:
            return Response(
                status=status.HTTP_200_OK,
                data=WebhookInfoResponseSerializer(
                    {
                        "supports_webhooks": True,
                        "exists": False,
                        "auto_creation_blocked_reason": blocked_reason,
                        "hog_function": None,
                        "webhook_url": None,
                        "schema_mapping": {},
                        "inputs": {},
                        "external_status": None,
                        "missing_events": [],
                    }
                ).data,
            )

        webhook_url = get_webhook_url(hog_function.id)

        external_status: ExternalWebhookInfo | None = None
        missing_events: list[str] = []

        try:
            source_inputs = SourceInputsStore.load(instance)
            if source_inputs:
                config = source.parse_config(source_inputs)
                external_status = get_executor(self.team_id).webhook_get_info(
                    source_type,
                    config,
                    self.team_id,
                    webhook_url,
                    api_version=source.resolve_api_version(instance.api_version),
                )
                missing_events = self._compute_missing_webhook_events(source, config, instance, external_status)
        except Exception as e:
            base.capture_exception(e)
            external_status = ExternalWebhookInfo(
                exists=False,
                error="PostHog couldn't read this source's webhook to check its status. Check the source's credentials, then reload.",
            )

        schema_mapping = {}
        if hog_function.inputs:
            schema_mapping = hog_function.inputs.get("schema_mapping", {}).get("value", {})

        webhook_field_names = {f.name for f in (source.get_source_config.webhookFields or [])}
        all_inputs = HogFunctionSerializer(hog_function).data.get("inputs") or {}
        webhook_inputs = {k: v for k, v in all_inputs.items() if k in webhook_field_names}

        return Response(
            status=status.HTTP_200_OK,
            data=WebhookInfoResponseSerializer(
                {
                    "supports_webhooks": True,
                    "exists": True,
                    "auto_creation_blocked_reason": blocked_reason,
                    "hog_function": {
                        "id": str(hog_function.id),
                        "name": hog_function.name,
                        "enabled": hog_function.enabled,
                        "created_at": hog_function.created_at.isoformat(),
                        "status": hog_function.status,
                    },
                    "webhook_url": webhook_url,
                    "schema_mapping": schema_mapping,
                    "inputs": webhook_inputs,
                    "external_status": dataclasses.asdict(external_status) if external_status else None,
                    "missing_events": missing_events,
                    "missing_inputs": source.missing_webhook_inputs(all_inputs),
                }
            ).data,
        )

    @extend_schema(request=None, responses=CreateWebhookResponseSerializer)
    @action(methods=["POST"], detail=True)
    def create_webhook(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance: ExternalDataSource = self.get_object()

        source_inputs = SourceInputsStore.load(instance)
        if not source_inputs:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Source has no configuration"},
            )

        source_type = known_source_key(instance.source_type)
        source = base.SourceRegistry.get_source(source_type)

        if not isinstance(source, WebhookSource):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "This source type does not support webhooks"},
            )

        # A connection known to lack the grant can't be fixed by trying. The hog function is still
        # minted below so manual setup has a URL to paste; only the doomed provider round-trip (one
        # call per repository, for GitHub) is skipped.
        blocked_reason = self._webhook_creation_blocked_reason(source, instance)

        effective_api_version = source.resolve_api_version(instance.api_version)
        try:
            config = source.parse_config(source_inputs)
            source_schemas = get_executor(self.team_id).discover_schemas(
                source_type, config, self.team_id, api_version=effective_api_version
            )
        except ValidationError as e:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Invalid source configuration", "details": getattr(e, "detail", str(e))},
            )
        except Exception as e:
            base.capture_exception(e)
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Failed to load source configuration or schemas"},
            )

        webhook_source_schemas = {s.name: s for s in source_schemas if s.supports_webhooks}

        db_schemas = ExternalDataSchema.objects.filter(
            source=instance,
            team_id=self.team_id,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            should_sync=True,
        ).exclude(deleted=True)

        eligible_schemas = [s for s in db_schemas if s.name in webhook_source_schemas]

        hog_fn_result = get_or_create_webhook_hog_function(
            team=self.team,
            source=source,
            source_id=str(instance.pk),
            eligible_schemas=eligible_schemas,
            config=config,
        )

        if hog_fn_result.error:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": hog_fn_result.error},
            )

        if blocked_reason is not None:
            return Response(
                status=status.HTTP_200_OK,
                data=CreateWebhookResponseSerializer(
                    {
                        "success": False,
                        "webhook_url": hog_fn_result.webhook_url,
                        "error": blocked_reason,
                        "pending_inputs": [],
                    }
                ).data,
            )

        result = self._register_webhook(source, config, hog_fn_result, api_version=effective_api_version)

        return Response(
            status=status.HTTP_200_OK,
            data=CreateWebhookResponseSerializer(
                {
                    "success": result.success,
                    "webhook_url": result.webhook_url,
                    "error": result.error,
                    "pending_inputs": result.pending_inputs,
                }
            ).data,
        )

    @extend_schema(request=UpdateWebhookInputsRequestSerializer, responses=UpdateWebhookInputsResponseSerializer)
    @action(methods=["POST"], detail=True)
    def update_webhook_inputs(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance: ExternalDataSource = self.get_object()

        source_inputs = SourceInputsStore.load(instance)
        if not source_inputs:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Source has no configuration"},
            )

        source_type = known_source_key(instance.source_type)
        source = base.SourceRegistry.get_source(source_type)

        if not isinstance(source, WebhookSource):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "This source type does not support webhooks"},
            )

        inputs = request.data.get("inputs", {})
        if not inputs or not isinstance(inputs, dict):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "No inputs provided"},
            )

        source_config = source.get_source_config
        webhook_fields = source_config.webhookFields or []
        webhook_field_names = {f.name for f in webhook_fields}

        invalid_keys = set(inputs.keys()) - webhook_field_names
        if invalid_keys:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": f"Invalid input keys: {', '.join(invalid_keys)}"},
            )

        required_fields = [f.name for f in webhook_fields if getattr(f, "required", False)]
        blanked_required = [name for name in required_fields if name in inputs and not inputs[name]]
        if blanked_required:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": f"Missing required fields: {', '.join(blanked_required)}"},
            )

        try:
            hog_function = HogFunction.objects.get(
                team=self.team,
                type="warehouse_source_webhook",
                inputs__source_id__value=str(instance.pk),
                deleted=False,
            )
        except HogFunction.DoesNotExist:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "No webhook function found for this source. Create a webhook first."},
            )

        try:
            config = source.parse_config(source_inputs)
        except ValidationError as e:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Invalid source configuration", "details": getattr(e, "detail", str(e))},
            )
        except Exception as e:
            base.capture_exception(e)
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Failed to load source configuration"},
            )

        assert hog_function.inputs is not None
        hog_function.inputs = {
            **hog_function.inputs,
            **{key: {"value": value} for key, value in inputs.items()},
        }
        hog_function.save(update_fields=["inputs", "encrypted_inputs"])

        success, error = get_executor(self.team_id).webhook_inputs_updated(
            source_type,
            config,
            self.team.pk,
            get_webhook_url(hog_function.id),
            inputs,
            api_version=source.resolve_api_version(instance.api_version),
        )
        if not success:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"success": False, "error": error or "Failed to update webhook on the external source."},
            )

        return Response(status=status.HTTP_200_OK, data=UpdateWebhookInputsResponseSerializer({"success": True}).data)

    @extend_schema(request=None, responses=DeleteWebhookResponseSerializer)
    @action(methods=["POST"], detail=True)
    def delete_webhook(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance: ExternalDataSource = self.get_object()

        source_type = known_source_key(instance.source_type)
        source = base.SourceRegistry.get_source(source_type)

        if not isinstance(source, WebhookSource):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "This source type does not support webhooks"},
            )

        # Check that no schemas are still relying on the webhook — deleting it
        # would break their sync pipeline.
        webhook_schemas = ExternalDataSchema.objects.filter(
            source=instance,
            team_id=self.team_id,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            should_sync=True,
        ).exclude(deleted=True)

        if webhook_schemas.exists():
            schema_names = list(webhook_schemas.values_list("name", flat=True))
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={
                    "message": f"Cannot delete webhook while tables are using webhook sync: {', '.join(schema_names)}. Switch them to full refresh, incremental, or disable syncing first.",
                },
            )

        source_inputs = SourceInputsStore.load(instance)
        if not source_inputs:
            # No config means we can't call the external API, but we can still
            # clean up the HogFunction.
            try:
                hog_function = HogFunction.objects.get(
                    team=self.team,
                    type="warehouse_source_webhook",
                    inputs__source_id__value=str(instance.pk),
                    deleted=False,
                )
                hog_function.deleted = True
                hog_function.enabled = False
                hog_function.save(update_fields=["deleted", "enabled"])
            except HogFunction.DoesNotExist:
                pass

            return Response(
                status=status.HTTP_200_OK,
                data=DeleteWebhookResponseSerializer({"success": True, "external_deleted": False}).data,
            )

        try:
            config = source.parse_config(source_inputs)
        except Exception as e:
            base.capture_exception(e)
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Failed to parse source configuration"},
            )

        api_version = source.resolve_api_version(instance.api_version)
        result = delete_webhook_and_hog_function(
            team=self.team,
            source=source,
            config=config,
            source_id=str(instance.pk),
            api_version=api_version,
            delete_external=self._delete_external_webhook(source, config, api_version),
        )

        return Response(
            status=status.HTTP_200_OK,
            data=DeleteWebhookResponseSerializer(
                {
                    "success": result.success,
                    "external_deleted": result.external_deleted,
                    "error": result.error,
                }
            ).data,
        )
