from typing import Optional, cast

from products.warehouse_sources.sources.framer._config import FramerSourceConfig
from products.warehouse_sources.sources.framer.framer import (
    FRAMER_SDK_VERSION_0_1_29,
    FRAMER_SDK_VERSION_5_1_0,
    framer_source,
    validate_credentials as validate_framer_credentials,
)
from products.warehouse_sources.sources.framer.settings import ENDPOINTS, INCREMENTAL_FIELDS
from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    ReleaseStatus,
    SimpleSource,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_endpoint_schemas,
    detect,
)

FRAMER_BUSY_MESSAGE = (
    "Framer's API was too busy to serve your project, so this sync run did not finish. "
    "This is on Framer's side, and the next sync runs on schedule."
)
FRAMER_NOT_ANSWERING_MESSAGE = (
    "Framer's API stopped responding during this sync, so it did not finish. "
    "This is usually on Framer's side, and the next sync runs on schedule."
)


@SourceRegistry.register
class FramerSource(SimpleSource[FramerSourceConfig]):
    codebase_detection = detect(npm=("framer", "framer-plugin"))

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs
    # Framer has no REST API; the official surface is the `framer-api` SDK's WebSocket
    # protocol, and the pinned version is the SDK release whose message contract we speak
    # (sent as the `sdkVersion` connection parameter).
    supported_versions = (FRAMER_SDK_VERSION_0_1_29, FRAMER_SDK_VERSION_5_1_0)
    default_version = FRAMER_SDK_VERSION_5_1_0
    api_docs_url = "https://www.framer.com/developers/server-api-introduction"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.FRAMER

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "Framer API error UNAUTHORIZED": "Framer rejected the API key for this project. Generate a new API key in the project's Site Settings → General and reconnect.",
            "Framer API error INVALID_REQUEST": "The Framer project URL or ID is invalid. Update the source with your project URL (https://framer.com/projects/...) or project ID.",
            "Invalid Framer project URL or ID": "The Framer project URL or ID is invalid. Update the source with your project URL (https://framer.com/projects/...) or project ID.",
            # Framer's headless loader raises this when a code component the project uses
            # references a module the headless runtime can't resolve — a defect in the
            # project's own code components, not a transient server condition, so it fails
            # identically on every retry until the project is fixed.
            "ensureComponentsInLoader": "A code component in this Framer project references a module Framer's API can't load. Check the project's code components for missing or broken dependencies, then resync.",
        }

    def get_retryable_errors(self) -> set[str]:
        # Transient channel conditions the next Temporal attempt recovers from: a busy
        # headless pool, a concurrent-session collision, a dropped connection, an
        # egress-proxy hiccup, or the server telling us it's overloaded.
        return {
            "Framer API error POOL_EXHAUSTED",
            "Framer API error TOKEN_SESSION_LIMIT",
            "Framer API error TIMEOUT",
            "Framer API error CONNECTION_CLOSED",
            "Framer API error PROXY",
            "Framer API error SERVER_BUSY",
            # The server also reports a dropped connection to its headless browser mid-navigation
            # as a generic `INTERNAL` code, so these are matched on message text rather than
            # code — `INTERNAL` alone is too broad to classify as retryable.
            "Navigation failed: connection",
            "Navigation failed: network",
        }

    def get_retry_exhausted_errors(self) -> dict[str, str]:
        # Without these, a run that outlasts Temporal's retries stores Framer's raw error code.
        return {
            "Framer API error POOL_EXHAUSTED": FRAMER_BUSY_MESSAGE,
            "Framer API error SERVER_BUSY": FRAMER_BUSY_MESSAGE,
            "Framer API error TIMEOUT": FRAMER_NOT_ANSWERING_MESSAGE,
            "Framer API error CONNECTION_CLOSED": FRAMER_NOT_ANSWERING_MESSAGE,
            "Navigation failed: connection": FRAMER_NOT_ANSWERING_MESSAGE,
            "Navigation failed: network": FRAMER_NOT_ANSWERING_MESSAGE,
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.framer.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: FramerSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names)

    def validate_credentials(
        self,
        config: FramerSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_framer_credentials(config.project_url, config.api_key, self.resolve_api_version(api_version))

    def source_for_pipeline(self, config: FramerSourceConfig, inputs: SourceInputs) -> SourceResponse:
        return framer_source(
            project=config.project_url,
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            protocol_version=self.resolve_api_version(inputs.api_version),
            logger=inputs.logger,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.FRAMER,
            category=DataWarehouseSourceCategory.PRODUCTIVITY,
            label="Framer",
            releaseStatus=ReleaseStatus.GA,
            caption="""Sync your Framer site's pages, CMS collections and items, locales, localization groups, redirects, deployments and their issues, branches, and unpublished page changes into the PostHog Data warehouse.

Create an API key in your Framer project under **Site Settings → General**, then paste your project URL (https://framer.com/projects/...) and the API key. API keys are project-specific, so add one source per project.""",
            iconPath="/static/services/framer.png",
            docsUrl="https://posthog.com/docs/cdp/sources/framer",
            keywords=["cms", "website", "landing pages", "site builder"],
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="project_url",
                        label="Project URL or ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="https://framer.com/projects/...",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                ],
            ),
        )
