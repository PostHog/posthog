import typing
import datetime as dt
import collections.abc
from dataclasses import dataclass

import structlog
from dateutil.relativedelta import relativedelta

from products.warehouse_sources.sources.sdk import (
    IncrementalFieldType,
    PartitionFormat,
    PartitionMode,
    ResumableSourceManager,
    SourceResponse,
    credentials_service,
    schema_for_resource,
)
from products.warehouse_sources.sources.sdk.internals import NamingConvention, initial_datetime

from .client import BingAdsClient
from .schemas import DAILY_RETENTION_MONTHS, RESOURCE_SCHEMAS, BingAdsResource
from .utils import DEFAULT_CHUNK_SPAN, BingAdsResumeConfig, fetch_data_in_yearly_chunks

logger = structlog.get_logger()

BING_ADS_REPORT_RETENTION = relativedelta(months=DAILY_RETENTION_MONTHS)


@dataclass(frozen=True)
class BingAdsSchema:
    name: str
    primary_keys: list[str]
    field_names: list[str]
    partition_keys: list[str]
    partition_mode: PartitionMode | None
    partition_format: PartitionFormat | None
    is_stats: bool
    partition_size: int
    filter_field_names: list[tuple[str, IncrementalFieldType]] | None = None
    retention: relativedelta = BING_ADS_REPORT_RETENTION
    chunk_span: relativedelta = DEFAULT_CHUNK_SPAN
    should_sync_default: bool = True


def get_incremental_fields() -> dict[str, list[tuple[str, IncrementalFieldType]]]:
    result: dict[str, list[tuple[str, IncrementalFieldType]]] = {}
    for _resource, contents in RESOURCE_SCHEMAS.items():
        if "filter_field_names" in contents:
            result[contents["resource_name"]] = contents["filter_field_names"]
    return result


def get_schemas() -> dict[str, BingAdsSchema]:
    schemas: dict[str, BingAdsSchema] = {}

    for _, resource_contents in RESOURCE_SCHEMAS.items():
        schema = BingAdsSchema(
            name=resource_contents["resource_name"],
            primary_keys=resource_contents.get("primary_key", []),
            field_names=resource_contents["field_names"].copy(),
            partition_keys=resource_contents.get("partition_keys", []),
            partition_mode=resource_contents.get("partition_mode", None),
            partition_format=resource_contents.get("partition_format", None),
            is_stats=resource_contents.get("is_stats", False),
            filter_field_names=resource_contents.get("filter_field_names", None),
            partition_size=resource_contents.get("partition_size", 1),
            retention=relativedelta(months=resource_contents.get("retention_months", DAILY_RETENTION_MONTHS)),
            chunk_span=relativedelta(months=resource_contents.get("chunk_months", 12)),
            should_sync_default=resource_contents.get("should_sync_default", True),
        )
        schemas[schema.name] = schema

    return schemas


def bing_ads_source(
    account_id: str,
    resource_name: str,
    access_token: str,
    refresh_token: str,
    resumable_source_manager: ResumableSourceManager[BingAdsResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: typing.Any = None,
    incremental_field: str | None = None,
    incremental_field_type: IncrementalFieldType | None = None,
) -> SourceResponse:
    account_id = account_id.strip()
    name = NamingConvention.normalize_identifier(resource_name)
    schema = schema_for_resource(get_schemas(), resource_name)

    # Define generator function for lazy evaluation - dlt will call this when ready to fetch data
    def get_rows() -> collections.abc.Iterator[list[dict]]:
        secrets = credentials_service.get_secrets(
            ["BING_ADS_DEVELOPER_TOKEN", "BING_ADS_CLIENT_ID", "BING_ADS_CLIENT_SECRET"]
        )
        developer_token = secrets["BING_ADS_DEVELOPER_TOKEN"]
        if not developer_token:
            raise ValueError("Bing Ads developer token not configured")

        # Without these the SDK posts a token request omitting client_id, and Microsoft replies with the
        # opaque AADSTS900144 ("request body must contain client_id") — fail fast so it isn't mis-surfaced
        # as a customer "reconnect your integration" error when it's really a missing PostHog config.
        if not secrets["BING_ADS_CLIENT_ID"] or not secrets["BING_ADS_CLIENT_SECRET"]:
            raise ValueError("Bing Ads OAuth application credentials not configured")

        client = BingAdsClient(
            access_token=access_token,
            refresh_token=refresh_token,
            developer_token=developer_token,
            client_id=secrets["BING_ADS_CLIENT_ID"],
            client_secret=secrets["BING_ADS_CLIENT_SECRET"],
        )
        resource = BingAdsResource(resource_name)

        today = dt.date.today()
        # Bing Ads Account IDs are numeric. Users sometimes enter their alphanumeric Account
        # Number (e.g. "X1234567") instead, which can't be parsed into the integer the API
        # expects. Raise a deterministic, actionable error here so it can be flagged
        # non-retryable rather than crashing on a bare int() and retrying forever.
        if not account_id.isdigit():
            raise ValueError(
                "Bing Ads Account ID must be numeric. "
                "Replace it in the source settings with the aid= value from your Microsoft Advertising web app URL."
            )
        account_id_int = int(account_id)

        if schema.is_stats:
            if should_use_incremental_field:
                if incremental_field is None or incremental_field_type is None:
                    raise ValueError("incremental_field and incremental_field_type required for incremental sync")

                is_first_sync = db_incremental_field_last_value is None

                if is_first_sync:
                    start_date = today - schema.retention
                else:
                    last_value = db_incremental_field_last_value

                    if isinstance(last_value, dt.datetime):
                        start_date = last_value.date()
                    elif isinstance(last_value, dt.date):
                        start_date = last_value
                    elif isinstance(last_value, str):
                        start_date = dt.datetime.fromisoformat(last_value).date()
                    else:
                        start_date = initial_datetime.date()

                yield from fetch_data_in_yearly_chunks(
                    client=client,
                    resource=resource,
                    account_id=account_id_int,
                    start_date=start_date,
                    end_date=today,
                    resumable_source_manager=resumable_source_manager,
                    chunk_span=schema.chunk_span,
                )
            else:
                start_date = today - schema.retention
                yield from fetch_data_in_yearly_chunks(
                    client=client,
                    resource=resource,
                    account_id=account_id_int,
                    start_date=start_date,
                    end_date=today,
                    resumable_source_manager=resumable_source_manager,
                    chunk_span=schema.chunk_span,
                )
        else:
            data_pages = client.get_data_by_resource(
                resource=resource,
                account_id=account_id_int,
                start_date=None,
                end_date=None,
            )
            for page in data_pages:
                if page:
                    yield page

    # Pass the function itself (not called) - dlt will invoke it for lazy data fetching
    return SourceResponse(
        name=name,
        items=get_rows,
        partition_mode=schema.partition_mode,
        partition_keys=schema.partition_keys,
        primary_keys=schema.primary_keys,
        partition_format=schema.partition_format,
        partition_size=schema.partition_size,
    )
