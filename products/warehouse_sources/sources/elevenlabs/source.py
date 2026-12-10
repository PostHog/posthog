from typing import Optional, cast

from products.warehouse_sources.sources.elevenlabs._config import ElevenLabsSourceConfig
from products.warehouse_sources.sources.elevenlabs.elevenlabs import (
    MISSING_PERMISSION_SYNC_MESSAGE,
    ElevenLabsResumeConfig,
    elevenlabs_source,
    get_endpoint_permissions as get_elevenlabs_endpoint_permissions,
    validate_credentials as validate_elevenlabs_credentials,
)
from products.warehouse_sources.sources.elevenlabs.settings import ELEVENLABS_ENDPOINTS, ENDPOINTS, INCREMENTAL_FIELDS
from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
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
    detect,
)


@SourceRegistry.register
class ElevenLabsSource(ResumableSource[ElevenLabsSourceConfig, ElevenLabsResumeConfig]):
    codebase_detection = detect(
        env=("^ELEVENLABS_", "^ELEVEN_LABS_"),
        npm=(
            "@elevenlabs/elevenlabs-js",
            "elevenlabs",
            "@elevenlabs/client",
            "@elevenlabs/react",
            "@elevenlabs/react-native",
        ),
        pypi=("elevenlabs",),
        swiftpm=("github.com/elevenlabs/elevenlabs-swift-sdk",),
    )

    api_docs_url = "https://elevenlabs.io/docs/api-reference/introduction"
    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.ELEVENLABS

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.ELEVENLABS,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="ElevenLabs",
            releaseStatus=ReleaseStatus.GA,
            caption="""Enter your ElevenLabs API key to sync your ElevenLabs data into the PostHog Data warehouse.

You can create an API key in your [ElevenLabs account settings](https://elevenlabs.io/app/settings/api-keys).

Grant the following read permissions when creating the key:
- **History** (text-to-speech generation history)
- **Conversational AI** (conversations, agents, agent deployments, triage tickets, tools, tool executions, phone numbers, and batch calls)
- **Voices** (voices and voice collections)
- **Models**
- **Workspace** (members and groups)
- **User** (subscription)
- **Workspace analytics** (`workspace_analytics_full_read`, for daily usage)
""",
            iconPath="/static/services/elevenlabs.svg",
            docsUrl="https://posthog.com/docs/cdp/sources/elevenlabs",
            keywords=["ai", "voice", "audio", "text-to-speech", "conversational ai"],
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="sk_...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.elevenlabs.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # 401/402/403 surface as a requests HTTPError when `_fetch_page` calls `raise_for_status()`.
            # Retrying can never satisfy a credential/billing/permission problem, so fail the sync.
            # Match the stable status text and base host, not the per-request path/query.
            "401 Client Error: Unauthorized for url: https://api.elevenlabs.io": "Your ElevenLabs API key is invalid or has been revoked. Create a new key in your ElevenLabs account settings, then reconnect.",
            "402 Client Error: Payment Required for url: https://api.elevenlabs.io": "Your ElevenLabs account is out of credits, or this data needs a plan upgrade. Check your ElevenLabs billing and plan, then reconnect.",
            "403 Client Error: Forbidden for url: https://api.elevenlabs.io": MISSING_PERMISSION_SYNC_MESSAGE,
            # A 401 whose body says `missing_permissions` is raised with this message by a response action.
            MISSING_PERMISSION_SYNC_MESSAGE: MISSING_PERMISSION_SYNC_MESSAGE,
        }

    def get_schemas(
        self,
        config: "ElevenLabsSourceConfig",
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        def _build_schema(endpoint: str) -> SourceSchema:
            endpoint_config = ELEVENLABS_ENDPOINTS[endpoint]
            has_incremental = endpoint_config.incremental_field is not None
            return SourceSchema(
                name=endpoint,
                supports_incremental=has_incremental,
                supports_append=endpoint_config.supports_append,
                incremental_fields=INCREMENTAL_FIELDS.get(endpoint, []),
                should_sync_default=endpoint_config.should_sync_default,
            )

        schemas = [_build_schema(endpoint) for endpoint in ENDPOINTS]
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def validate_credentials(
        self,
        config: "ElevenLabsSourceConfig",
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_elevenlabs_credentials(config.api_key, schema_name)

    def get_endpoint_permissions(
        self, config: "ElevenLabsSourceConfig", team_id: int, endpoints: list[str], api_version: str | None = None
    ) -> dict[str, str | None]:
        return get_elevenlabs_endpoint_permissions(config.api_key, endpoints)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[ElevenLabsResumeConfig]:
        return ResumableSourceManager[ElevenLabsResumeConfig](inputs, ElevenLabsResumeConfig)

    def source_for_pipeline(
        self,
        config: "ElevenLabsSourceConfig",
        resumable_source_manager: ResumableSourceManager[ElevenLabsResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return elevenlabs_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            incremental_field=inputs.incremental_field,
        )
