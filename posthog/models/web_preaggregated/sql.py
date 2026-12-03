import uuid

from django.conf import settings

from posthog.clickhouse.cluster import ON_CLUSTER_CLAUSE
from posthog.clickhouse.table_engines import MergeTreeEngine, ReplicationScheme


def get_create_clause(table_name: str, replace: bool = False) -> str:
    use_replace = replace or settings.DEBUG
    if use_replace:
        return f"CREATE OR REPLACE TABLE {table_name}"
    return f"CREATE TABLE IF NOT EXISTS {table_name}"


def TABLE_TEMPLATE(table_name, columns, order_by, on_cluster=True, force_unique_zk_path=False, replace=False):
    engine = MergeTreeEngine(table_name, replication_scheme=ReplicationScheme.REPLICATED)
    if force_unique_zk_path:
        engine.set_zookeeper_path_key(str(uuid.uuid4()))

    create_clause = get_create_clause(table_name, replace)

    return f"""
    {create_clause} {ON_CLUSTER_CLAUSE(on_cluster=on_cluster)}
    (
        period_bucket DateTime,
        team_id UInt64,
        host String,
        device_type String,
        {columns}
    ) ENGINE = {engine}
    PARTITION BY toYYYYMMDD(period_bucket)
    ORDER BY {order_by}
    """


def HOURLY_TABLE_TEMPLATE(
    table_name, columns, order_by, ttl=None, on_cluster=True, force_unique_zk_path=False, replace=False
):
    engine = MergeTreeEngine(table_name, replication_scheme=ReplicationScheme.REPLICATED)
    if force_unique_zk_path:
        engine.set_zookeeper_path_key(str(uuid.uuid4()))

    ttl_clause = f"TTL period_bucket + INTERVAL {ttl} DELETE" if ttl else ""

    create_clause = get_create_clause(table_name, replace)

    return f"""
    {create_clause} {ON_CLUSTER_CLAUSE(on_cluster=on_cluster)}
    (
        period_bucket DateTime,
        team_id UInt64,
        host String,
        device_type String,
        {columns}
    ) ENGINE = {engine}
    ORDER BY {order_by}
    PARTITION BY formatDateTime(period_bucket, '%Y%m%d%H')
    {ttl_clause}
    """


def _DROP_TABLE_TEMPLATE(table_name: str):
    return f"DROP TABLE IF EXISTS {table_name} {ON_CLUSTER_CLAUSE()}"


def DROP_WEB_STATS_SQL():
    return _DROP_TABLE_TEMPLATE("web_pre_aggregated_stats")


def DROP_WEB_BOUNCES_SQL():
    return _DROP_TABLE_TEMPLATE("web_pre_aggregated_bounces")


def DROP_WEB_STATS_STAGING_SQL():
    return _DROP_TABLE_TEMPLATE("web_pre_aggregated_stats_staging")


def DROP_WEB_BOUNCES_STAGING_SQL():
    return _DROP_TABLE_TEMPLATE("web_pre_aggregated_bounces_staging")


# Hardcoded production column definitions to match exact table structure
#
# NOTE: These definitions exist because the production destination tables have a different
# column order than what our WEB_STATS_COLUMNS/WEB_BOUNCES_COLUMNS generate. Specifically,
# mat_metadata_loggedIn appears at the END of the production tables (due to migration via
# ALTER TABLE ADD COLUMN), but our code generates it in the middle. For REPLACE PARTITION
# to work, staging and destination tables must have identical column order and types.
#
# Production table schemas extracted from DESCRIBE TABLE commands:
WEB_STATS_V2_PRODUCTION_COLUMNS = """
    pathname String,
    entry_pathname String,
    end_pathname String,
    browser String,
    os String,
    viewport_width Int64,
    viewport_height Int64,
    referring_domain String,
    utm_source String,
    utm_medium String,
    utm_campaign String,
    utm_term String,
    utm_content String,
    country_code String,
    city_name String,
    region_code String,
    region_name String,
    has_gclid Bool,
    has_gad_source_paid_search Bool,
    has_fbclid Bool,
    mat_metadata_backend Nullable(String),
    persons_uniq_state AggregateFunction(uniq, UUID),
    sessions_uniq_state AggregateFunction(uniq, String),
    pageviews_count_state AggregateFunction(sum, UInt64),
    mat_metadata_loggedIn Nullable(Bool)
"""

WEB_BOUNCES_V2_PRODUCTION_COLUMNS = """
    entry_pathname String,
    end_pathname String,
    browser String,
    os String,
    viewport_width Int64,
    viewport_height Int64,
    referring_domain String,
    utm_source String,
    utm_medium String,
    utm_campaign String,
    utm_term String,
    utm_content String,
    country_code String,
    city_name String,
    region_code String,
    region_name String,
    has_gclid Bool,
    has_gad_source_paid_search Bool,
    has_fbclid Bool,
    mat_metadata_backend Nullable(String),
    persons_uniq_state AggregateFunction(uniq, UUID),
    sessions_uniq_state AggregateFunction(uniq, String),
    pageviews_count_state AggregateFunction(sum, UInt64),
    bounces_count_state AggregateFunction(sum, UInt64),
    total_session_duration_state AggregateFunction(sum, Int64),
    total_session_count_state AggregateFunction(sum, UInt64),
    mat_metadata_loggedIn Nullable(Bool)
"""

# Production ORDER BY clauses extracted from production tables
# These exclude nullable columns to avoid ClickHouse "Sorting key contains nullable columns" error
WEB_STATS_V2_PRODUCTION_ORDER_BY = """(
    team_id,
    period_bucket,
    host,
    device_type,
    pathname,
    entry_pathname,
    end_pathname,
    browser,
    os,
    viewport_width,
    viewport_height,
    referring_domain,
    utm_source,
    utm_medium,
    utm_campaign,
    utm_term,
    utm_content,
    country_code,
    city_name,
    region_code,
    region_name,
    has_gclid,
    has_gad_source_paid_search,
    has_fbclid
)"""

WEB_BOUNCES_V2_PRODUCTION_ORDER_BY = """(
    team_id,
    period_bucket,
    host,
    device_type,
    entry_pathname,
    end_pathname,
    browser,
    os,
    viewport_width,
    viewport_height,
    referring_domain,
    utm_source,
    utm_medium,
    utm_campaign,
    utm_term,
    utm_content,
    country_code,
    city_name,
    region_code,
    region_name,
    has_gclid,
    has_gad_source_paid_search,
    has_fbclid
)"""


WEB_ANALYTICS_DIMENSIONS = [
    "entry_pathname",
    "end_pathname",
    "browser",
    "os",
    "viewport_width",
    "viewport_height",
    "referring_domain",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "country_code",
    "city_name",
    "region_code",
    "region_name",
    "has_gclid",
    "has_gad_source_paid_search",
    "has_fbclid",
    "mat_metadata_loggedIn",
    "mat_metadata_backend",
]

WEB_STATS_DIMENSIONS = ["pathname", *WEB_ANALYTICS_DIMENSIONS]
WEB_BOUNCES_DIMENSIONS = WEB_ANALYTICS_DIMENSIONS


def get_dimension_columns(dimensions):
    column_definitions = []
    for d in dimensions:
        if d in ["viewport_width", "viewport_height"]:
            column_definitions.append(f"{d} Int64")
        elif d in ["has_gclid", "has_gad_source_paid_search", "has_fbclid", "mat_metadata_loggedIn"]:
            column_definitions.append(f"{d} Bool")
        else:
            column_definitions.append(f"{d} String")
    return ",\n".join(column_definitions)


def get_order_by_clause(dimensions, bucket_column="period_bucket"):
    base_columns = ["team_id", bucket_column, "host", "device_type"]
    all_columns = base_columns + dimensions
    column_list = ",\n    ".join(all_columns)
    return f"(\n    {column_list}\n)"


WEB_STATS_COLUMNS = f"""
    {get_dimension_columns(WEB_STATS_DIMENSIONS)},
    persons_uniq_state AggregateFunction(uniq, UUID),
    sessions_uniq_state AggregateFunction(uniq, String),
    pageviews_count_state AggregateFunction(sum, UInt64),
"""

WEB_BOUNCES_COLUMNS = f"""
    {get_dimension_columns(WEB_BOUNCES_DIMENSIONS)},
    persons_uniq_state AggregateFunction(uniq, UUID),
    sessions_uniq_state AggregateFunction(uniq, String),
    pageviews_count_state AggregateFunction(sum, UInt64),
    bounces_count_state AggregateFunction(sum, UInt64),
    total_session_duration_state AggregateFunction(sum, Int64),
    total_session_count_state AggregateFunction(sum, UInt64)
"""


def WEB_STATS_ORDER_BY_FUNC(bucket_column="period_bucket"):
    return get_order_by_clause(WEB_STATS_DIMENSIONS, bucket_column)


def WEB_BOUNCES_ORDER_BY_FUNC(bucket_column="period_bucket"):
    return get_order_by_clause(WEB_BOUNCES_DIMENSIONS, bucket_column)


def WEB_STATS_SQL(table_name="web_pre_aggregated_stats", on_cluster=False):
    return TABLE_TEMPLATE(table_name, WEB_STATS_COLUMNS, WEB_STATS_ORDER_BY_FUNC("period_bucket"), on_cluster)


def WEB_BOUNCES_SQL(table_name="web_pre_aggregated_bounces", on_cluster=False):
    return TABLE_TEMPLATE(table_name, WEB_BOUNCES_COLUMNS, WEB_BOUNCES_ORDER_BY_FUNC("period_bucket"), on_cluster)
