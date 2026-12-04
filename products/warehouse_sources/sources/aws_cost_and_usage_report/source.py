from typing import Optional, cast

from products.warehouse_sources.sources.aws_cost_and_usage_report._config import AwsCostAndUsageReportSourceConfig
from products.warehouse_sources.sources.aws_cost_and_usage_report.aws_cost_and_usage_report import (
    DELIVERY_IN_PROGRESS,
    ERROR_PREFIX,
    MANIFEST_UNREADABLE,
    NO_EXPORT_NAME,
    VALIDATION_ERROR_MESSAGES,
    WRONG_REGION_CODES,
    WRONG_REGION_MESSAGE,
    CostAndUsageReportResumeConfig,
    aws_cost_and_usage_report_source,
    validate_credentials as validate_cost_and_usage_report_credentials,
)
from products.warehouse_sources.sources.aws_cost_and_usage_report.settings import (
    AWS_SESSION_ACTIONS,
    CARBON_EMISSIONS,
    COST_AND_USAGE,
    COST_OPTIMIZATION_RECOMMENDATIONS,
    ENDPOINT_DESCRIPTIONS,
    ENDPOINTS,
    INCREMENTAL_FIELDS,
    SHOULD_SYNC_DEFAULT,
)
from products.warehouse_sources.sources.sdk import (
    AWS_AUTH_NON_RETRYABLE_ERRORS,
    AWS_FLAT_STORED_SELECTS,
    AwsAuthError,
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
    aws_auth_field,
    build_endpoint_schemas,
    detect,
    resolve_aws_credentials,
)

MISSING_EXPORT_NAME_MESSAGES = {
    CARBON_EMISSIONS: "Enter the carbon emissions export name on the source to sync this table.",
    COST_OPTIMIZATION_RECOMMENDATIONS: "Enter the cost optimization recommendations export name on the source to sync this table.",
}


def export_name_for(config: AwsCostAndUsageReportSourceConfig, endpoint: str) -> str | None:
    """Each table reads its own Data Exports export, in the same bucket and under the same prefix."""
    names = {
        COST_AND_USAGE: config.export_name,
        CARBON_EMISSIONS: config.carbon_emissions_export_name,
        COST_OPTIMIZATION_RECOMMENDATIONS: config.cost_optimization_recommendations_export_name,
    }
    name = names[endpoint]
    return name if name and name.strip("/ ") else None


@SourceRegistry.register
class AwsCostAndUsageReportSource(ResumableSource[AwsCostAndUsageReportSourceConfig, CostAndUsageReportResumeConfig]):
    codebase_detection = detect(
        npm=("@aws-sdk/client-bcm-data-exports", "@aws-sdk/client-cost-and-usage-report-service"),
        cargo=("aws-sdk-bcmdataexports", "aws-sdk-costandusagereport"),
        go=(
            "github.com/aws/aws-sdk-go-v2/service/bcmdataexports",
            "github.com/aws/aws-sdk-go-v2/service/costandusagereportservice",
        ),
        maven=("software.amazon.awssdk:bcmdataexports", "software.amazon.awssdk:costandusagereport"),
        rubygems=("aws-sdk-bcmdataexports", "aws-sdk-costandusagereportservice"),
    )

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs
    api_docs_url = "https://docs.aws.amazon.com/cur/latest/userguide/dataexports-export-delivery.html"

    flat_stored_selects = AWS_FLAT_STORED_SELECTS
    aws_session_actions = AWS_SESSION_ACTIONS
    credential_kind = "aws-cost-and-usage-report"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.AWSCOSTANDUSAGEREPORT

    @property
    def connection_host_fields(self) -> list[str]:
        # The region and bucket decide where the signed requests, and so the stored key, are sent.
        return ["aws_region", "bucket"]

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        errors: dict[str, str | None] = {
            **AWS_AUTH_NON_RETRYABLE_ERRORS,
            **{f"{ERROR_PREFIX}: {code}": message for code, message in VALIDATION_ERROR_MESSAGES.items()},
        }
        errors.update({f"{ERROR_PREFIX}: {code}": WRONG_REGION_MESSAGE for code in WRONG_REGION_CODES})
        errors[f"{ERROR_PREFIX}: {NO_EXPORT_NAME}"] = (
            "A table is selected without its export name. Enter the export name on the source, or turn the table off."
        )
        errors["Enter the first billing period as YYYY-MM"] = (
            "The first billing period on the source is not in YYYY-MM form. Fix it and retry the sync."
        )
        return errors

    def get_retryable_errors(self) -> set[str]:
        # An "overwrite" export is being rewritten; the next attempt reads the finished delivery.
        # An unreadable manifest is replaced by the next delivery.
        return {f"{ERROR_PREFIX}: {DELIVERY_IN_PROGRESS}", f"{ERROR_PREFIX}: {MANIFEST_UNREADABLE}"}

    def resume_covers_run(self, *, incremental_or_append: bool, schema_name: str | None = None) -> bool:
        return not incremental_or_append

    def get_resumable_source_manager(
        self, inputs: SourceInputs
    ) -> ResumableSourceManager[CostAndUsageReportResumeConfig]:
        return ResumableSourceManager[CostAndUsageReportResumeConfig](inputs, CostAndUsageReportResumeConfig)

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.aws_cost_and_usage_report.canonical_descriptions import (
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: AwsCostAndUsageReportSourceConfig,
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
            descriptions=ENDPOINT_DESCRIPTIONS,
            should_sync_default=SHOULD_SYNC_DEFAULT,
        )

    def get_endpoint_permissions(
        self,
        config: AwsCostAndUsageReportSourceConfig,
        team_id: int,
        endpoints: list[str],
        api_version: str | None = None,
    ) -> dict[str, str | None]:
        return {
            endpoint: None
            if endpoint not in MISSING_EXPORT_NAME_MESSAGES or export_name_for(config, endpoint)
            else MISSING_EXPORT_NAME_MESSAGES[endpoint]
            for endpoint in endpoints
        }

    def validate_credentials(
        self,
        config: AwsCostAndUsageReportSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        export_name = config.export_name
        if schema_name in MISSING_EXPORT_NAME_MESSAGES:
            export_name = export_name_for(config, schema_name) or ""
            if not export_name:
                return False, MISSING_EXPORT_NAME_MESSAGES[schema_name]
        try:
            credentials = resolve_aws_credentials(config.aws_auth, team_id, AWS_SESSION_ACTIONS)
        except AwsAuthError as error:
            return False, str(error)
        return validate_cost_and_usage_report_credentials(
            credentials,
            config.aws_region,
            config.bucket,
            config.prefix,
            export_name,
            config.first_billing_period,
            endpoint=schema_name if schema_name in MISSING_EXPORT_NAME_MESSAGES else COST_AND_USAGE,
        )

    def source_for_pipeline(
        self,
        config: AwsCostAndUsageReportSourceConfig,
        resumable_source_manager: ResumableSourceManager[CostAndUsageReportResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        if inputs.schema_name not in ENDPOINTS:
            raise ValueError(f"Unknown AWS Cost and Usage Report table: {inputs.schema_name}")
        export_name = export_name_for(config, inputs.schema_name)
        if export_name is None:
            raise ValueError(f"{ERROR_PREFIX}: {NO_EXPORT_NAME} - no export name is set for {inputs.schema_name}")
        # A reset's first attempt reads from the start. Later attempts of the run keep its progress.
        if inputs.reset_pipeline and inputs.activity_attempt == 1:
            resumable_source_manager.clear_state()
        return aws_cost_and_usage_report_source(
            credentials=resolve_aws_credentials(config.aws_auth, inputs.team_id, AWS_SESSION_ACTIONS),
            aws_region=config.aws_region,
            bucket=config.bucket,
            prefix=config.prefix,
            export_name=export_name,
            first_billing_period=config.first_billing_period,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            endpoint=inputs.schema_name,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.AWSCOSTANDUSAGEREPORT,
            category=DataWarehouseSourceCategory.FINANCE___ACCOUNTING,
            label="AWS Cost and Usage Report",
            caption="""Sync the line items of an AWS Data Exports export (Cost and Usage Report 2.0 or FOCUS) from its S3 bucket into the PostHog Data warehouse.

Create the export in the AWS Billing console under **Data Exports**, delivered to S3 as Parquet or gzip CSV. Parquet keeps the column types of the export; gzip CSV takes them from the export's manifest. Then create an IAM user or role with `s3:ListBucket` on the bucket and `s3:GetObject` on the export's prefix. Connect with the IAM role, or paste an access key ID and secret access key.

AWS rewrites a whole billing period on each delivery and restates the previous month for up to two weeks after it ends, so every sync rebuilds the table from the latest delivery of each billing period. Each sync reads every month from the first billing period on, and each read counts as synced rows, so start at the earliest month you need.

To also sync carbon emissions or Cost Optimization Hub recommendations, create a separate export of that table in **Data Exports**, delivered to the same bucket and S3 path prefix, and enter its name below. The carbon emissions table holds every month of the export. The recommendations table holds the latest daily snapshot.""",
            iconPath="/static/services/aws_cost_and_usage_report.png",
            docsUrl="https://posthog.com/docs/cdp/sources/aws-cost-and-usage-report",
            releaseStatus=ReleaseStatus.GA,
            keywords=["aws", "cur", "finops", "cloud spend", "data exports", "focus"],
            fields=cast(
                list[FieldType],
                [
                    aws_auth_field(),
                    SourceFieldInputConfig(
                        name="aws_region",
                        label="Bucket region",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="us-east-1",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="bucket",
                        label="S3 bucket",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="my-billing-exports",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="prefix",
                        sync_setting=True,
                        label="S3 path prefix (as set on the export, empty when none)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="billing/cur",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="export_name",
                        sync_setting=True,
                        label="Export name",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="my-cur-export",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="first_billing_period",
                        sync_setting=True,
                        label="First billing period to sync (YYYY-MM)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="2024-01",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="carbon_emissions_export_name",
                        sync_setting=True,
                        label="Carbon emissions export name (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="my-carbon-export",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="cost_optimization_recommendations_export_name",
                        sync_setting=True,
                        label="Cost optimization recommendations export name (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="my-recommendations-export",
                        secret=False,
                    ),
                ],
            ),
        )
