from typing import Optional, cast

from products.warehouse_sources.sources.apify_dataset._config import ApifyDatasetSourceConfig
from products.warehouse_sources.sources.apify_dataset.apify_dataset import (
    ApifyResumeConfig,
    apify_dataset_source,
    validate_credentials as validate_apify_credentials,
)
from products.warehouse_sources.sources.apify_dataset.settings import (
    ACTOR_BUILDS_ENDPOINT,
    ACTOR_RUNS_ENDPOINT,
    ACTOR_TASKS_ENDPOINT,
    ACTORS_ENDPOINT,
    DATASET_ITEMS_ENDPOINT,
    DATASET_STATISTICS_ENDPOINT,
    DATASETS_ENDPOINT,
    ENDPOINTS,
    INCREMENTAL_FIELDS,
    KEY_VALUE_STORES_ENDPOINT,
    REQUEST_QUEUES_ENDPOINT,
    SCHEDULE_LOGS_ENDPOINT,
    SCHEDULES_ENDPOINT,
    USAGE_MONTHLY_ENDPOINT,
)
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
    build_endpoint_schemas,
    detect,
)


@SourceRegistry.register
class ApifyDatasetSource(ResumableSource[ApifyDatasetSourceConfig, ApifyResumeConfig]):
    codebase_detection = detect(env=("^APIFY_",), npm=("apify-client", "apify"), pypi=("apify-client", "apify"))

    supported_versions = ("v2",)
    default_version = "v2"
    api_docs_url = "https://docs.apify.com/api/v2"

    # `get_schemas` iterates a static endpoint catalog with no I/O, so the table list is safe to render
    # in the public docs without credentials.
    lists_tables_without_credentials = True

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.APIFYDATASET

    @property
    def connection_host_fields(self) -> list[str]:
        # dataset_id selects which Apify dataset the stored token reads from; changing it must
        # require re-entering the secret so a preserved token can't be retargeted at another dataset.
        return ["dataset_id"]

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.APIFYDATASET,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="Apify Dataset",
            releaseStatus=ReleaseStatus.GA,
            caption="""Enter your Apify API token and the ID of the dataset you want to import into the PostHog Data warehouse.

You can create an API token in your [Apify account settings](https://console.apify.com/settings/integrations), and find a dataset ID in the [Apify Console](https://console.apify.com/storage/datasets) (or use the `username~dataset-name` shorthand).

The token needs read access to the dataset's storage. The account-level tables (runs, builds, tasks, schedules, Actors, datasets, request queues, key-value stores and monthly usage) come from the same token.""",
            iconPath="/static/services/apify_dataset.png",
            docsUrl="https://posthog.com/docs/cdp/sources/apify-dataset",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_token",
                        label="API token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="apify_api_...",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="dataset_id",
                        label="Dataset ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="WkzbQMuFYuamGv3YF",
                        secret=False,
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # A bad/expired token or a token without access to the dataset surfaces as a requests
            # HTTPError when `_fetch_page` calls `raise_for_status()`. Retrying can't fix a credential
            # or addressing problem, so stop the sync. Match the stable status text + base host.
            "401 Client Error: Unauthorized for url: https://api.apify.com": "Your Apify API token is invalid or has expired. Create a new token in your Apify account settings, then reconnect.",
            "403 Client Error: Forbidden for url: https://api.apify.com": "Your Apify API token cannot access this dataset. Use a token with read access to the dataset's storage, then reconnect.",
            "404 Client Error: Not Found for url: https://api.apify.com": "The Apify dataset could not be found. Check that the dataset ID is correct and the token can access it.",
        }

    def get_schemas(
        self,
        config: ApifyDatasetSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(
            ENDPOINTS,
            INCREMENTAL_FIELDS,
            names,
            descriptions={
                DATASET_ITEMS_ENDPOINT: "The rows produced by the Apify dataset. Columns are defined by the Actor that produced them. Full refresh only — the whole dataset is re-imported on every sync.",
                ACTOR_RUNS_ENDPOINT: "Every Actor run on the account, with its status, timings, compute usage and the storages it wrote. Syncs incrementally on the run start time.",
                ACTORS_ENDPOINT: "The Actors the account has created or used, with build and run counts. Resolves the actor ID carried on runs and datasets. Full refresh only.",
                DATASETS_ENDPOINT: "The account's datasets, including the unnamed ones an Actor run creates, with item counts and the run that produced them. Full refresh only.",
                USAGE_MONTHLY_ENDPOINT: "Platform usage and spend for the current monthly cycle, one row per day. Full refresh only: the cycle is re-imported on every sync.",
                DATASET_STATISTICS_ENDPOINT: "Field statistics (min, max, null and empty counts) for the configured dataset, one row per field of the Actor's fields schema. Empty when the Actor declares no fields schema. Full refresh only.",
                ACTOR_TASKS_ENDPOINT: "The saved Actor tasks the account created or used, with the Actor each task runs. Resolves the task ID carried on runs. Full refresh only.",
                ACTOR_BUILDS_ENDPOINT: "Every Actor build on the account, with its status, timings, cost and build number. Resolves the build ID carried on runs. Full refresh only.",
                REQUEST_QUEUES_ENDPOINT: "The account's request queues, including the unnamed ones an Actor run crawls from, with total, handled and pending request counts. Full refresh only.",
                SCHEDULES_ENDPOINT: "The account's schedules, with their cron expression, time zone, next and last run times and the Actors or tasks they start. Full refresh only.",
                SCHEDULE_LOGS_ENDPOINT: "The invocation log of each schedule, up to its last 1000 invocations, one row per log message. Full refresh only.",
                KEY_VALUE_STORES_ENDPOINT: "The account's key-value stores, including the unnamed ones an Actor run writes its input and output records to, with access counts and stored size. Full refresh only.",
            },
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.apify_dataset.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def validate_credentials(
        self,
        config: ApifyDatasetSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_apify_credentials(config.api_token, config.dataset_id)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[ApifyResumeConfig]:
        return ResumableSourceManager[ApifyResumeConfig](inputs, ApifyResumeConfig)

    def source_for_pipeline(
        self,
        config: ApifyDatasetSourceConfig,
        resumable_source_manager: ResumableSourceManager[ApifyResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return apify_dataset_source(
            api_token=config.api_token,
            dataset_id=config.dataset_id,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
            should_use_incremental_field=inputs.should_use_incremental_field,
        )
