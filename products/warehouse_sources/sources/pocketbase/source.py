from typing import Optional, cast

from products.warehouse_sources.sources.pocketbase._config import PocketBaseSourceConfig
from products.warehouse_sources.sources.pocketbase.pocketbase import (
    BAD_REQUEST_ERROR,
    INCREMENTAL_FIELD_ERROR,
    NOT_FOUND_ERROR,
    NOT_SUPERUSER_ERROR,
    REDIRECT_ERROR,
    TOKEN_REJECTED_ERROR,
    URL_NOT_ALLOWED_ERROR,
    PocketBaseClient,
    PocketBaseConfigError,
    PocketBaseResumeConfig,
    is_syncable,
    iter_records,
)
from products.warehouse_sources.sources.sdk import (
    DataWarehouseSourceCategory,
    FieldType,
    IncrementalFieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceInputs,
    SourceKey,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_incremental_fields,
    detect,
    source_key,
)

SOURCE_KEY = "PocketBase"

CAPTION = """Connect your self-hosted PocketBase instance (v0.23 or later) to pull the records of its collections into the PostHog Data warehouse.

Enter the URL of your instance, for example `https://pocketbase.example.com`, and a **superuser auth token**. To make a long-lived token, open the PocketBase dashboard, go to **Collections > _superusers**, select a superuser, and choose **Impersonate** in the record menu. Set a long duration, then copy the token.

PostHog lists each base and auth collection as a table. It skips view collections and the system collections whose names start with `_`, and it never reads password or hidden fields. Collections with an autodate field, such as `updated`, can sync incrementally."""

INVALID_TOKEN_MESSAGE = (
    "PocketBase rejected the auth token. It can be expired, or the superuser's password changed. "
    "Make a new superuser token, then reconnect."
)
NOT_SUPERUSER_MESSAGE = (
    "This token does not belong to a superuser. Make the token from a record in the _superusers collection."
)
REDIRECT_MESSAGE = "Your PocketBase URL redirects to another address. Enter the final https URL of your instance."
UNREACHABLE_MESSAGE = "Could not reach a PocketBase instance at that URL. Check the URL, then try again."


@SourceRegistry.register
class PocketBaseSource(ResumableSource[PocketBaseSourceConfig, PocketBaseResumeConfig]):
    codebase_detection = detect(
        env=("^(NEXT_PUBLIC_|VITE_|PUBLIC_|EXPO_PUBLIC_)?POCKETBASE_URL$",),
        npm=("pocketbase",),
        pub=("pocketbase",),
        go=("github.com/pocketbase/pocketbase",),
    )

    # PocketBase serves one unversioned REST API under /api. Superusers authenticate with the
    # `Authorization: <token>` header (https://pocketbase.io/docs/authentication/).
    api_docs_url = "https://pocketbase.io/docs/api-records/"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def credential_kind(self) -> str | None:
        return "pocketbase"

    @property
    def connection_host_fields(self) -> list[str]:
        # The auth token is sent to this URL, so changing it must require the token again.
        return ["instance_url"]

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.DATABASES,
            keywords=["pocket base"],
            label="PocketBase",
            caption=CAPTION,
            releaseStatus=ReleaseStatus.BETA,
            iconPath="/static/warehouse-sources/pocketbase/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/pocketbase",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="instance_url",
                        label="Instance URL",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="https://pocketbase.example.com",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="auth_token",
                        label="Superuser auth token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            TOKEN_REJECTED_ERROR: INVALID_TOKEN_MESSAGE,
            NOT_SUPERUSER_ERROR: NOT_SUPERUSER_MESSAGE,
            REDIRECT_ERROR: REDIRECT_MESSAGE,
            NOT_FOUND_ERROR: "PocketBase can't find this collection. It may have been renamed or deleted.",
            BAD_REQUEST_ERROR: "PocketBase rejected the request for this collection. Check that its fields did not change, then sync again.",
            INCREMENTAL_FIELD_ERROR: "This collection can no longer sync incrementally on the chosen field. Pick another field or use a full refresh.",
            URL_NOT_ALLOWED_ERROR: None,
        }

    def validate_credentials(
        self,
        config: PocketBaseSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        try:
            client = PocketBaseClient(config.instance_url, config.auth_token)
        except PocketBaseConfigError as error:
            return False, str(error)
        except Exception:
            return False, UNREACHABLE_MESSAGE

        status = client.validation_status()
        if status == 200:
            return True, None
        if status == 401:
            return False, INVALID_TOKEN_MESSAGE
        if status == 403:
            return False, NOT_SUPERUSER_MESSAGE
        if status is not None and 300 <= status < 400:
            return False, REDIRECT_MESSAGE
        return False, UNREACHABLE_MESSAGE

    def get_schemas(
        self,
        config: PocketBaseSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        client = PocketBaseClient(config.instance_url, config.auth_token)
        schemas = []
        for collection in client.list_collections():
            if not is_syncable(collection) or (names is not None and collection.name not in names):
                continue
            incremental_fields = build_incremental_fields(
                [(name, IncrementalFieldType.DateTime, True) for name in collection.incremental_fields]
            )
            schemas.append(
                SourceSchema(
                    name=collection.name,
                    supports_incremental=bool(incremental_fields),
                    # The incremental read includes the watermark, so an append sync would add those rows again.
                    supports_append=False,
                    incremental_fields=incremental_fields,
                    columns=[
                        (field.name, field.type, not field.required or field.type in ("date", "autodate"))
                        for field in collection.selectable_fields
                    ],
                    detected_primary_keys=["id"],
                )
            )
        return schemas

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[PocketBaseResumeConfig]:
        return ResumableSourceManager[PocketBaseResumeConfig](inputs, PocketBaseResumeConfig)

    def source_for_pipeline(
        self,
        config: PocketBaseSourceConfig,
        resumable_source_manager: ResumableSourceManager[PocketBaseResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        client = PocketBaseClient(config.instance_url, config.auth_token)
        collection = client.get_collection(inputs.schema_name)

        incremental_field = inputs.incremental_field if inputs.should_use_incremental_field else None
        watermark = inputs.db_incremental_field_last_value if incremental_field else None
        partition_field = collection.partition_field

        return SourceResponse(
            name=inputs.schema_name,
            items=lambda: iter_records(client, collection, incremental_field, watermark, resumable_source_manager),
            primary_keys=["id"],
            # An incremental read sorts by the incremental field, then `id`, on the server.
            sort_mode="asc" if incremental_field else None,
            partition_count=1 if partition_field else None,
            partition_size=1 if partition_field else None,
            partition_mode="datetime" if partition_field else None,
            partition_format="month" if partition_field else None,
            partition_keys=[partition_field] if partition_field else None,
        )
