import hashlib
from collections.abc import AsyncIterable, Iterable
from typing import TYPE_CHECKING, Any, Optional, cast

import orjson
import pyarrow as pa
from asgiref.sync import async_to_sync

from products.warehouse_sources.sources.attentive import api_client
from products.warehouse_sources.sources.attentive._config import AttentiveSourceConfig
from products.warehouse_sources.sources.attentive.api_client import AttentiveResumeConfig
from products.warehouse_sources.sources.attentive.constants import (
    ATTENTIVE_WEBHOOK_SCHEMA_NAMES,
    RESOURCE_TO_ATTENTIVE_EVENT_TYPE,
    SEGMENTS_INCREMENTAL_FIELD,
    SEGMENTS_SCHEMA_NAME,
)
from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    ExternalWebhookInfo,
    FieldType,
    IncrementalField,
    IncrementalFieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSource,
    WebhookSourceManager,
    WebhookSyncResult,
    detect,
    format_datetime,
)
from products.warehouse_sources.sources.sdk.internals import table_from_py_list

if TYPE_CHECKING:
    from products.warehouse_sources.sources.sdk import HogFunctionTemplateDC


def _webhook_table_transformer(table: pa.Table) -> pa.Table:
    """Add a synthetic ``event_id`` and a ``created_at`` partition column.

    Attentive webhook payloads carry no top-level event id, so we derive a
    stable hash of the full payload — identical retried deliveries dedupe to
    the same row. ``created_at`` (Unix seconds) is derived from Attentive's
    millisecond ``timestamp`` for datetime partitioning.
    """
    rows: list[dict[str, Any]] = []
    for row in table.to_pylist():
        row = dict(row)
        # nosemgrep: python.lang.security.insecure-hash-algorithms-md5.insecure-hash-algorithm-md5
        row["event_id"] = hashlib.md5(orjson.dumps(row, option=orjson.OPT_SORT_KEYS, default=str)).hexdigest()
        timestamp_ms = row.get("timestamp")
        if isinstance(timestamp_ms, int) and not isinstance(timestamp_ms, bool):
            row["created_at"] = timestamp_ms // 1000
        rows.append(row)

    return table_from_py_list(rows)


def _segments_response(
    config: AttentiveSourceConfig,
    resumable_source_manager: ResumableSourceManager[AttentiveResumeConfig],
    inputs: SourceInputs,
) -> SourceResponse:
    last_value = inputs.db_incremental_field_last_value if inputs.should_use_incremental_field else None
    updated_since = format_datetime(last_value, "iso_z") if last_value is not None else None

    return SourceResponse(
        name=inputs.schema_name,
        items=lambda: api_client.iter_segments(config.api_key, updated_since, resumable_source_manager),
        primary_keys=["externalId"],
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="month",
        partition_keys=["created"],
    )


@SourceRegistry.register
class AttentiveSource(
    ResumableSource[AttentiveSourceConfig, AttentiveResumeConfig],
    WebhookSource[AttentiveSourceConfig],
):
    codebase_detection = detect(
        script_hosts=("cdn.attn.tv",),
        npm=("@attentive-mobile/attentive-react-native-sdk",),
        cocoapods=("ATTNSDKFramework", "attentive-ios-sdk"),
        maven=("com.attentive:attentive-android-sdk",),
        swiftpm=("github.com/attentive-mobile/attentive-ios-sdk",),
    )

    api_docs_url = "https://docs.attentive.com"

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.ATTENTIVE

    @property
    def webhook_template(self) -> Optional["HogFunctionTemplateDC"]:
        from products.warehouse_sources.sources.attentive.webhook_template import template

        return template

    @property
    def webhook_resource_map(self) -> dict[str, str]:
        return RESOURCE_TO_ATTENTIVE_EVENT_TYPE

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.ATTENTIVE,
            category=DataWarehouseSourceCategory.MARKETING___EMAIL,
            label="Attentive",
            caption=(
                "Connect your Attentive account using a private app API key (Marketplace > Create app). "
                "Event tables are populated from webhook events as they happen, so history before the "
                "connection date is not backfilled. The segments table is read from the API and needs "
                "the Segments read permission."
            ),
            iconPath="/static/services/attentive.com.png",
            docsUrl="https://posthog.com/docs/cdp/sources/attentive",
            releaseStatus=ReleaseStatus.GA,
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="Attentive private app API key",
                        secret=True,
                    ),
                ],
            ),
            webhookSetupCaption=(
                "PostHog tries to register the webhook for you using your API key. Attentive doesn't "
                "return the signing key in the API response, so you still need to copy it from the "
                "webhook's settings in Attentive and paste it below."
                "\n\n**Manual setup** (only needed if auto-registration failed):\n\n"
                "1. In Attentive, go to **Marketplace** > your private app > **Webhooks**\n"
                "2. Paste the webhook URL shown below into the **Destination URL** field\n"
                "3. Select the events you want to track (SMS, email, custom attributes)\n"
                "4. Save the webhook\n\n"
                "Then copy the webhook's **signing key** into the field below."
            ),
            webhookFields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="signing_secret",
                        label="Signing key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="Attentive webhook signing key",
                        secret=True,
                    ),
                ],
            ),
        )

    def validate_credentials(
        self,
        config: AttentiveSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return api_client.validate_credentials(config.api_key)

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.attentive.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            api_client.SEGMENTS_PERMISSION_ERROR: None,
            "401 Client Error: Unauthorized": api_client.API_KEY_REJECTED_ERROR,
            "403 Client Error: Forbidden": api_client.WEBHOOKS_PERMISSION_ERROR,
        }

    def get_schemas(
        self,
        config: AttentiveSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        # The event tables are webhook-only: Attentive's REST API has no list
        # endpoints for them, so append/full-refresh toggles don't apply.
        schemas = [
            SourceSchema(
                name=name,
                supports_incremental=False,
                supports_append=False,
                supports_webhooks=True,
                webhook_only=True,
                incremental_fields=[],
            )
            for name in ATTENTIVE_WEBHOOK_SCHEMA_NAMES
        ]
        schemas.append(
            SourceSchema(
                name=SEGMENTS_SCHEMA_NAME,
                # Needs the beta segments:read scope, which source creation does not check.
                should_sync_default=False,
                supports_incremental=True,
                supports_append=False,
                incremental_fields=[
                    IncrementalField(
                        label=SEGMENTS_INCREMENTAL_FIELD,
                        type=IncrementalFieldType.DateTime,
                        field=SEGMENTS_INCREMENTAL_FIELD,
                        field_type=IncrementalFieldType.DateTime,
                    )
                ],
            )
        )
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def resume_covers_run(self, *, incremental_or_append: bool, schema_name: str | None = None) -> bool:
        # Only the segments table pages by a saved cursor. The webhook tables never save one.
        return schema_name == SEGMENTS_SCHEMA_NAME

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[AttentiveResumeConfig]:
        return ResumableSourceManager[AttentiveResumeConfig](inputs, AttentiveResumeConfig)

    def get_webhook_source_manager(self, inputs: SourceInputs) -> WebhookSourceManager:
        return WebhookSourceManager(inputs, inputs.logger)

    def create_webhook(
        self, config: AttentiveSourceConfig, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookCreationResult:
        return api_client.create_webhook(
            api_key=config.api_key,
            webhook_url=webhook_url,
            resource_names=list(RESOURCE_TO_ATTENTIVE_EVENT_TYPE.keys()),
        )

    def webhook_inputs_updated(
        self,
        config: AttentiveSourceConfig,
        webhook_url: str,
        team_id: int,
        inputs: dict[str, Any],
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        # The webhook is disabled right after creation so Attentive doesn't
        # fire events at PostHog before we can verify them with the signing
        # key. Now that the user has provided the key, enable the webhook.
        if not inputs.get("signing_secret"):
            return True, None
        return api_client.enable_webhook(config.api_key, webhook_url)

    def get_desired_webhook_events(
        self, config: AttentiveSourceConfig, eligible_schema_names: list[str]
    ) -> list[str] | None:
        return [
            RESOURCE_TO_ATTENTIVE_EVENT_TYPE[name]
            for name in eligible_schema_names
            if name in RESOURCE_TO_ATTENTIVE_EVENT_TYPE
        ]

    def sync_webhook_events(
        self,
        config: AttentiveSourceConfig,
        webhook_url: str,
        team_id: int,
        eligible_schema_names: list[str],
        api_version: str | None = None,
    ) -> WebhookSyncResult:
        return api_client.sync_webhook_events(config.api_key, webhook_url, eligible_schema_names)

    def get_external_webhook_info(
        self, config: AttentiveSourceConfig, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> ExternalWebhookInfo | None:
        return api_client.get_external_webhook_info(config.api_key, webhook_url)

    def delete_webhook(
        self, config: AttentiveSourceConfig, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookDeletionResult:
        return api_client.delete_webhook(config.api_key, webhook_url)

    def source_for_pipeline(
        self,
        config: AttentiveSourceConfig,
        resumable_source_manager: ResumableSourceManager[AttentiveResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        if inputs.schema_name == SEGMENTS_SCHEMA_NAME:
            return _segments_response(config, resumable_source_manager, inputs)

        webhook_source_manager = self.get_webhook_source_manager(inputs)
        webhook_enabled = async_to_sync(webhook_source_manager.webhook_enabled)(webhook_only=True)

        def items() -> Iterable[Any] | AsyncIterable[Any]:
            if webhook_enabled:
                return webhook_source_manager.get_items(table_transformer=_webhook_table_transformer)
            return iter([])

        return SourceResponse(
            items=items,
            primary_keys=["event_id"],
            name=inputs.schema_name,
            sort_mode="asc",
            partition_count=1,
            partition_size=1,
            partition_mode="datetime",
            partition_format="week",
            partition_keys=["created_at"],
            webhook_only=True,
            supports_resume=False,
        )
