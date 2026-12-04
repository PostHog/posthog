from collections.abc import Callable
from functools import partial
from typing import Optional

import dagster
from dagster import DagsterRunStatus, RunsFilter, SkipReason

from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.cluster import ClickhouseCluster


def get_partitions(
    context: dagster.OpExecutionContext | dagster.AssetExecutionContext,
    cluster: ClickhouseCluster,
    table_name: str,
    filter_by_partition_window: bool = False,
    node_role: NodeRole = NodeRole.DATA,
) -> list[str]:
    partition_query = f"SELECT DISTINCT partition FROM system.parts WHERE database = currentDatabase() AND table = '{table_name}' AND active = 1"

    if filter_by_partition_window and context.partition_time_window:
        start_datetime, end_datetime = context.partition_time_window
        start_partition = start_datetime.strftime("%Y%m%d")
        end_partition = end_datetime.strftime("%Y%m%d")
        partition_query += f" AND partition >= '{start_partition}' AND partition < '{end_partition}'"

    partitions_result = cluster.any_host_by_roles(
        lambda client: client.execute(partition_query), node_roles=[node_role]
    ).result()
    context.log.info(f"Found {len(partitions_result)} partitions for {table_name}: {partitions_result}")
    return sorted([partition_row[0] for partition_row in partitions_result if partition_row and len(partition_row) > 0])


def sync_partitions_on_replicas(
    context: dagster.OpExecutionContext | dagster.AssetExecutionContext,
    cluster: ClickhouseCluster,
    target_table: str,
    node_role: NodeRole = NodeRole.DATA,
) -> None:
    context.log.info(f"Syncing replicas for {target_table} on all hosts")
    cluster.map_hosts_by_roles(
        lambda client: client.execute(f"SYSTEM SYNC REPLICA {target_table}"),
        node_roles=[node_role],
    ).result()


def swap_partitions_from_staging(
    context: dagster.OpExecutionContext | dagster.AssetExecutionContext,
    cluster: ClickhouseCluster,
    target_table: str,
    staging_table: str,
    node_role: NodeRole = NodeRole.DATA,
) -> None:
    staging_partitions = get_partitions(
        context, cluster, staging_table, filter_by_partition_window=True, node_role=node_role
    )
    context.log.info(f"Swapping partitions {staging_partitions} from {staging_table} to {target_table}")

    def replace_partition(client, pid):
        return client.execute(f"ALTER TABLE {target_table} REPLACE PARTITION '{pid}' FROM {staging_table}")

    for partition_id in staging_partitions:
        cluster.any_host_by_roles(partial(replace_partition, pid=partition_id), node_roles=[node_role]).result()


def recreate_staging_table(
    context: dagster.OpExecutionContext | dagster.AssetExecutionContext,
    cluster: ClickhouseCluster,
    staging_table: str,
    replace_sql_func: Callable[[], str],
    node_role: NodeRole = NodeRole.DATA,
) -> None:
    """Recreate staging table on all hosts using REPLACE TABLE."""
    context.log.info(f"Recreating staging table {staging_table}")
    # We generate a uuid with force_unique_zk_path=True, which we want to be unique per the cluster
    # so we must get the result statement string here instead of inside the lambda to run the
    # exact command on each host, otherwise we would get a new uuid per host and replication
    # woudn't kick in.
    sql_statement = replace_sql_func()
    cluster.map_hosts_by_roles(lambda client: client.execute(sql_statement), node_roles=[node_role]).result()


def check_for_concurrent_runs(context: dagster.ScheduleEvaluationContext) -> Optional[SkipReason]:
    # Get the schedule name from the context
    schedule_name = context._schedule_name
    if schedule_name is None:
        return SkipReason("Schedule name is unavailable")

    # Get the schedule definition from the repository to find the associated job
    schedule_def = context.repository_def.get_schedule_def(schedule_name)
    job_name = schedule_def.job_name

    run_records = context.instance.get_run_records(
        RunsFilter(
            job_name=job_name,
            statuses=[
                DagsterRunStatus.QUEUED,
                DagsterRunStatus.NOT_STARTED,
                DagsterRunStatus.STARTING,
                DagsterRunStatus.STARTED,
            ],
        )
    )

    if len(run_records) > 0:
        context.log.info(f"Skipping {job_name} due to {len(run_records)} active run(s)")
        return SkipReason(f"Skipping {job_name} run because another run of the same job is already active")

    return None
