import re
from collections.abc import Mapping
from datetime import date

import dagster
from clickhouse_driver import Client

from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.cluster import ClickhouseCluster
from posthog.dags.common.common import settings_with_log_comment

# The bucket can come from run config and lands inside a quoted SQL literal, so only S3-safe names pass.
BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
PREFIX = re.compile(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*")


def export_day_to_s3_parquet(
    context: dagster.OpExecutionContext,
    cluster: ClickhouseCluster,
    *,
    node_role: NodeRole,
    bucket: str,
    prefix: str,
    day: date,
    select: str,
    query_settings: Mapping[str, int | str] | None = None,
) -> str | None:
    """Writes the rows of `select` to `<prefix>/day=<day>/data.parquet`, replacing any earlier copy.

    The write uses the ClickHouse node's own AWS role. Returns the host that ran it, or None when
    `bucket` is empty, which is how dev and hobby opt out.
    """
    key = f"{prefix}/day={day.isoformat()}/data.parquet"
    if not bucket:
        context.log.warning(f"No export bucket configured for this deployment; skipping {key}")
        return None

    if not BUCKET_NAME.fullmatch(bucket) or not PREFIX.fullmatch(prefix):
        raise ValueError(f"Invalid export bucket {bucket!r} or prefix {prefix!r}")

    url = f"https://{bucket}.s3.amazonaws.com/{key}"
    query = f"INSERT INTO FUNCTION s3('{url}', 'Parquet')\n{select}"
    # Without truncation a re-run fails on the existing object instead of replacing it.
    execute_settings = {**settings_with_log_comment(context), "s3_truncate_on_insert": 1, **(query_settings or {})}

    def run(client: Client) -> str:
        [[hostname]] = client.execute("SELECT hostName()")
        context.log.info(f"Exporting -> {url} on {node_role.value} host {hostname}")
        client.execute(query, settings=execute_settings)
        return hostname

    hostname = cluster.any_host_by_role(run, node_role).result()
    context.log.info(f"Exported {url} on {hostname}")
    return hostname
