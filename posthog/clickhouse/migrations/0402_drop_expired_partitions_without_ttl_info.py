from django.conf import settings

from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.client.migration_tools import run_sql_with_exceptions
from posthog.run_mode import run_mode

DB = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE

# These partitions are past their own expiry, but TTL can never drop them. Their parts carry no
# delete TTL info (delete_ttl_info_max = 1970-01-01), so ClickHouse never selects them for a
# TTL drop. Dropping the partition does what TTL would have done.
#
# logs34 is partitioned by toDate(original_expiry_timestamp), so every row in these partitions
# expired on that date. log_attributes2 is the retired attribute table: nothing writes or reads
# it, and its TTL is time_bucket + 15 days, so its last three partitions are long expired.
#
# trace_attributes partition 1970-01-01 is NOT dropped here. Its rows have a zero expiry, so no
# retention date says they are expired. That needs its own decision.
#
# DROP PARTITION on a Replicated table replicates to the other replicas, and dropping a
# partition that no longer exists is a no-op, so the statements are safe to re-run and safe in
# a region that does not have these partitions. The drop runs only in cloud.
EXPIRED_PARTITIONS = {
    "logs34": ("2026-05-08", "2026-05-09", "2026-05-10"),
    "log_attributes2": ("2026-04-24", "2026-04-25", "2026-04-26"),
}

operations = (
    [
        run_sql_with_exceptions(
            f"ALTER TABLE {DB}.{table} DROP PARTITION '{partition}' SETTINGS max_partition_size_to_drop = 0",
            node_roles=[NodeRole.LOGS],
        )
        for table, partitions in EXPIRED_PARTITIONS.items()
        for partition in partitions
    ]
    if run_mode().is_deployed_cloud
    else []
)
