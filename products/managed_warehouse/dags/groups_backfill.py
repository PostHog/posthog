import functools
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from django.utils import timezone

import psycopg
from dagster import (
    AssetExecutionContext,
    DagsterRunStatus,
    DefaultSensorStatus,
    DynamicPartitionsDefinition,
    RunRequest,
    RunsFilter,
    SensorEvaluationContext,
    SensorResult,
    asset,
    define_asset_job,
    sensor,
)
from psycopg import sql

from posthog.hogql.escape_sql import escape_clickhouse_string

from posthog.clickhouse.cluster import NodeRole, Workload
from posthog.clickhouse.query_tagging import tags_context
from posthog.cloud_utils import is_cloud
from posthog.dags.common import JobOwners
from posthog.dags.common.common import ACTIVE_RUN_STATUSES, dagster_tags, settings_with_log_comment
from posthog.dags.events_backfill_to_duckling import (
    DEFAULT_CLICKHOUSE_SETTINGS,
    DUCKLAKE_ALIAS,
    DUCKLING_BACKFILL_CONCURRENCY_TAG,
    PARQUET_WRITER_SETTINGS,
    RETRY_HISTORY_LIMIT,
    TRINO_EXPORT_SETTINGS,
    DucklingBackfillConfig,
    DucklingTarget,
    HoglakeExport,
    TrinoExport,
    _compute_fanout,
    _execute_export_with_retry,
    _export_result,
    _failed_run_retry_due,
    _get_cluster,
    _glob_run_files,
    _merged_clickhouse_settings,
    _open_ducklake_registration,
    _repair_stale_running_statuses,
    _resolve_duckling_target,
    _written_or_raise,
    backfill_through_trino,
    export_glob,
    get_s3_url_for_clickhouse,
    hoglake_days_with_rows,
    hoglake_export_directory,
    hoglake_range_conditions,
    is_full_export_partition,
    parse_partition_key_dates,
    plan_hoglake_full_export,
    schedulable_backfill_team_memberships,
)

from products.data_warehouse.backend.facade.backfill_status import record_backfill_finished, record_backfill_started
from products.data_warehouse.backend.facade.models import ManagedWarehouseBackfillPartition
from products.managed_warehouse.backend.facade.contracts import DuckLakeDayReplacement, DuckLakeTableReplacement
from products.managed_warehouse.backend.facade.metrics import record_duckling_backfill_workload, track_duckling_backfill
from products.managed_warehouse.backend.facade.team_state import (
    list_enabled_backfill_team_memberships,
    resolve_groups_table,
)

if TYPE_CHECKING:
    from clickhouse_driver import Client

GROUPS_DATASET = ManagedWarehouseBackfillPartition.Dataset.GROUPS
GROUPS_JOB_NAME = "duckling_groups_backfill_job"
GROUPS_SNAPSHOT_TAG = "groups_backfill/snapshot"
GROUPS_REFRESH_DATE_TAG = "groups_backfill/refresh_date"
MAX_TEAMS_PER_TICK = 25
MAX_RUN_REQUESTS_PER_TICK = 3
RETRY_BASE_SECONDS = 600
GROUPS_TAGS = {"owner": JobOwners.TEAM_MANAGED_WAREHOUSE.value, **DUCKLING_BACKFILL_CONCURRENCY_TAG}
duckling_groups_partitions_def = DynamicPartitionsDefinition(name="duckling_groups_backfill")
GROUPS_COLUMN_TYPES = {
    "team_id": "BIGINT",
    "group_type_index": "UTINYINT",
    "group_key": "VARCHAR",
    "group_properties": "VARCHAR",
    "created_at": "TIMESTAMP WITH TIME ZONE",
    "_timestamp": "TIMESTAMP WITH TIME ZONE",
    "_inserted_at": "TIMESTAMP WITH TIME ZONE",
}
# Trino has no unsigned types, and add_files refuses any type conversion, so the Trino export casts
# group_type_index to Int16 and the millisecond created_at to microseconds.
GROUPS_TRINO_COLUMN_TYPES = {
    "team_id": "bigint",
    "group_type_index": "smallint",
    "group_key": "varchar",
    "group_properties": "varchar",
    "created_at": "timestamp(6) with time zone",
    "_timestamp": "timestamp(6) with time zone",
    "_inserted_at": "timestamp(6) with time zone",
}


def groups_snapshot_select_sql(
    team_id: int, date: datetime | None = None, *, for_trino: bool = False, conditions: Sequence[str] = ()
) -> str:
    if team_id <= 0:
        raise ValueError("Groups backfill requires a positive team ID")
    date_filter = "".join(f" AND {condition}" for condition in conditions)
    if date is not None:
        start = escape_clickhouse_string(date.strftime("%Y-%m-%d"))
        end = escape_clickhouse_string((date + timedelta(days=1)).strftime("%Y-%m-%d"))
        date_filter += f" AND _timestamp >= toDateTime({start}, 'UTC') AND _timestamp < toDateTime({end}, 'UTC')"
    group_type_index = "toInt16(group_type_index) AS group_type_index" if for_trino else "group_type_index"
    created_at = "toDateTime64(created_at, 6, 'UTC') AS created_at" if for_trino else "created_at"
    return f"""
        SELECT team_id, {group_type_index}, group_key,
            group_properties, {created_at},
            toDateTime64(_timestamp, 6) AS _timestamp,
            now64(6) AS _inserted_at
        FROM groups FINAL
        WHERE team_id = {int(team_id)} {date_filter}
    """


def _export_groups_full_in_day_ranges(
    context: AssetExecutionContext,
    client: "Client",
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    run_id: str,
    settings: dict[str, Any],
) -> HoglakeExport:
    """Export all groups of a hoglake team into the same `full` directory, one query per range of days.

    The groups table is partitioned by UTC day of `_timestamp`, and `add_files` refuses a file that spans two days.
    The partition id joins the UTC day and the bucket in one string, because a tuple would put brackets and quotes in
    the file name.
    """
    directory = hoglake_export_directory(target, "groups", None)
    days = hoglake_days_with_rows(client, "groups", "_timestamp", f"team_id = {int(target.team_id)}", settings)
    plan = plan_hoglake_full_export(config, days)
    written_total = 0
    for query in plan.queries:
        s3_url = get_s3_url_for_clickhouse(
            target.bucket, target.bucket_region, f"{directory}/{run_id}_{query.index:04d}_{{_partition_id}}.parquet"
        )
        select = groups_snapshot_select_sql(
            target.team_id, for_trino=True, conditions=hoglake_range_conditions("_timestamp", query)
        )
        export_sql = f"""
            INSERT INTO FUNCTION s3({escape_clickhouse_string(s3_url)}, 'Parquet')
            PARTITION BY concat(toString(toDate(_timestamp, 'UTC')), '_', toString(cityHash64(group_type_index, group_key) % {plan.files_per_day}))
            {select}
            SETTINGS s3_truncate_on_insert=1, use_hive_partitioning=0
        """
        info = f"team_id={target.team_id}, date=full, days from {query.start or 'the start'} to {query.end or 'now'}"
        context.log.info(f"Exporting groups for {info} ({query.rows} rows, {plan.files_per_day} file(s) per day)")
        written_total += _written_or_raise(_execute_export_with_retry(client, export_sql, settings, info), info)
    return HoglakeExport(s3_glob=f"s3://{target.bucket}/{directory}/{run_id}_*.parquet", rows=written_total)


def export_groups_to_duckling_s3(
    context: AssetExecutionContext,
    client: "Client",
    config: DucklingBackfillConfig,
    target: DucklingTarget,
    date: datetime | None = None,
    *,
    run_id: str | None = None,
    for_trino: bool = False,
) -> str | HoglakeExport | None:
    if target.backend == "hoglake":
        path = f"{hoglake_export_directory(target, 'groups', date)}/{run_id or context.run.run_id}_{{_partition_id}}.parquet"
    else:
        period = f"/{date.strftime('%Y-%m-%d')}" if date is not None else ""
        path = f"backfill/groups/{target.team_id}{period}/{run_id or context.run.run_id}/{{_partition_id}}.parquet"
    s3_url = get_s3_url_for_clickhouse(target.bucket, target.bucket_region, path)
    s3_glob = f"s3://{target.bucket}/{path.replace('{_partition_id}', '*')}"
    if config.dry_run:
        context.log.info(f"[DRY RUN] Would export the groups snapshot to {s3_glob}")
        return None

    settings = {
        **DEFAULT_CLICKHOUSE_SETTINGS,
        "max_memory_usage": 100 * 1024**3,
        **settings_with_log_comment(context),
        **(config.clickhouse_settings or {}),
    }
    settings.update(PARQUET_WRITER_SETTINGS)
    if for_trino:
        settings.update(TRINO_EXPORT_SETTINGS)
    if target.backend == "hoglake" and date is None:
        return _export_groups_full_in_day_ranges(
            context, client, config, target, run_id or context.run.run_id, settings
        )
    count_sql = "SELECT count() FROM groups WHERE team_id = %(team_id)s"
    count_params: dict[str, int | str] = {"team_id": target.team_id}
    if date is not None:
        count_sql += " AND _timestamp >= toDateTime(%(date)s, 'UTC') AND _timestamp < toDateTime(%(next_date)s, 'UTC')"
        count_params.update(date=date.strftime("%Y-%m-%d"), next_date=(date + timedelta(days=1)).strftime("%Y-%m-%d"))
    row_count = client.execute(count_sql, count_params, settings=settings)[0][0]
    fanout = _compute_fanout(int(row_count), config.target_rows_per_file, config.max_s3_file_fanout)
    export_sql = f"""
        INSERT INTO FUNCTION s3({escape_clickhouse_string(s3_url)}, 'Parquet')
        PARTITION BY toString(cityHash64(group_type_index, group_key) % {fanout})
        {groups_snapshot_select_sql(target.team_id, date, for_trino=for_trino)}
        SETTINGS s3_truncate_on_insert=1, use_hive_partitioning=0
    """
    # A failed export can leave partial S3 objects; only register files after the whole query succeeds.
    info = f"team_id={target.team_id}, date={date.strftime('%Y-%m-%d') if date is not None else 'full'}"
    written_rows = _execute_export_with_retry(client, export_sql, settings, info)
    return _export_result(target, s3_glob, written_rows)


def ensure_groups_table(
    conn: psycopg.Connection[tuple[object, ...]], table_name: str, config: DucklingBackfillConfig
) -> None:
    table = sql.Identifier(DUCKLAKE_ALIAS, "posthog", table_name)
    if config.delete_tables:
        if table_name == "groups":
            raise ValueError("Cannot drop the shared groups table; use a team snapshot replacement")
        conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table))
    if config.create_tables_if_missing:
        conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(DUCKLAKE_ALIAS, "posthog")))
        columns = sql.SQL(", ").join(
            sql.SQL("{} {}").format(sql.Identifier(name), sql.SQL(column_type))
            for name, column_type in GROUPS_COLUMN_TYPES.items()
        )
        conn.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {} ({})").format(table, columns))
    if not config.skip_schema_validation:
        rows = conn.execute(sql.SQL("DESCRIBE {}").format(table)).fetchall()
        actual = {str(row[0]): str(row[1]) for row in rows}
        # A table converted for Trino holds SMALLINT, and DuckLake accepts this export's UTINYINT files into it.
        if actual.get("group_type_index") == "SMALLINT":
            actual["group_type_index"] = GROUPS_COLUMN_TYPES["group_type_index"]
        if actual != GROUPS_COLUMN_TYPES:
            raise ValueError(f"Groups table schema mismatch: expected {GROUPS_COLUMN_TYPES}, got {actual}")


def delete_groups_partition_data(
    conn: psycopg.Connection[tuple[object, ...]],
    target: DucklingTarget,
    table_name: str,
    date: datetime | None = None,
) -> None:
    query = sql.SQL("DELETE FROM {} WHERE team_id = %s").format(sql.Identifier(DUCKLAKE_ALIAS, "posthog", table_name))
    params: tuple[object, ...] = (target.team_id,)
    if date is not None:
        query += sql.SQL(" AND _timestamp >= %s AND _timestamp < %s")
        params += (date.strftime("%Y-%m-%d"), (date + timedelta(days=1)).strftime("%Y-%m-%d"))
    conn.execute(query, params)


def register_groups_files_with_duckling(
    context: AssetExecutionContext,
    conn: psycopg.Connection[tuple[object, ...]],
    table_name: str,
    s3_glob: str,
) -> int:
    files = _glob_run_files(conn, s3_glob)
    if not files:
        context.log.info(f"No groups files produced for {s3_glob}, nothing to register")
        return 0
    context.log.info(f"Registering {len(files)} groups file(s) with DuckLake from {s3_glob}")
    for path in files:
        conn.execute(
            "CALL ducklake_add_data_files(%s, %s, %s, schema => 'posthog', allow_missing => true)",
            (DUCKLAKE_ALIAS, table_name, path),
        )
    return len(files)


def _report_groups_backfill(
    context: AssetExecutionContext,
    config: DucklingBackfillConfig,
    *,
    team_id: int,
    mode: str,
    table_name: str,
    files_registered: int,
    partitions_exported: int,
) -> None:
    context.add_output_metadata(
        {
            "team_id": team_id,
            "partition_key": context.partition_key,
            "export_mode": mode,
            "groups_table": table_name,
            "files_registered": files_registered,
            "partitions_exported": partitions_exported,
        }
    )
    if not config.dry_run and not config.skip_ducklake_registration:
        record_duckling_backfill_workload(
            team_id=team_id,
            dataset=GROUPS_DATASET,
            mode=mode,
            files_registered=files_registered,
            partitions_exported=partitions_exported,
        )


def run_groups_backfill(context: AssetExecutionContext, config: DucklingBackfillConfig) -> None:
    partition_key = context.partition_key
    is_full = is_full_export_partition(partition_key)
    dates: list[datetime | None]
    if is_full:
        team_id = int(partition_key)
        dates = [None]
    else:
        team_id, partition_dates = parse_partition_key_dates(partition_key)
        dates = list(partition_dates)
    groups_snapshot_select_sql(team_id)
    mode = "full" if is_full else "daily"
    target = _resolve_duckling_target(team_id)
    table_name = "groups" if target.backend == "hoglake" else resolve_groups_table(team_id)
    tags = dagster_tags(context)
    registration = _open_ducklake_registration(context, config, target, dataset=GROUPS_DATASET)
    if registration.through_trino:
        result = backfill_through_trino(
            context,
            config,
            target,
            table=table_name,
            column_types=GROUPS_TRINO_COLUMN_TYPES,
            settings=_merged_clickhouse_settings(context, config),
            exports=[
                TrinoExport(
                    label=partition_date.strftime("%Y-%m-%d") if partition_date is not None else "full",
                    replacement=(
                        DuckLakeTableReplacement()
                        if partition_date is None
                        else DuckLakeDayReplacement(column="_timestamp", day=partition_date.date())
                    ),
                    export=functools.partial(
                        export_groups_to_duckling_s3,
                        context=context,
                        config=config,
                        target=target,
                        date=partition_date,
                        for_trino=True,
                    ),
                )
                for partition_date in dates
            ],
        )
        _report_groups_backfill(
            context,
            config,
            team_id=team_id,
            mode=mode,
            table_name=table_name,
            files_registered=result.files_registered,
            partitions_exported=result.partitions_exported,
        )
        return
    session = registration.session
    files_registered = 0
    partitions_exported = 0
    try:
        if session is not None:
            session.run(
                "ensure groups table",
                lambda conn: ensure_groups_table(conn, table_name, config),
                retry_serialization=True,
            )
        for partition_date in dates:
            date_label = partition_date.strftime("%Y-%m-%d") if partition_date is not None else "full"
            if session is not None and config.cleanup_existing_partition_data:

                def delete_groups_partition(
                    conn: psycopg.Connection[tuple[object, ...]], date: datetime | None = partition_date
                ) -> None:
                    delete_groups_partition_data(conn, target, table_name, date)

                session.run(
                    f"delete groups partition {date_label}",
                    delete_groups_partition,
                    retry_serialization=True,
                )

            def export(client: "Client", date: datetime | None = partition_date) -> str | None:
                with tags_context(kind="dagster", dagster=tags):
                    return export_glob(export_groups_to_duckling_s3(context, client, config, target, date))

            s3_glob = (
                _get_cluster()
                .any_host_by_role(
                    fn=export, workload=Workload.OFFLINE if is_cloud() else Workload.DEFAULT, node_role=NodeRole.DATA
                )
                .result()
            )
            if s3_glob is not None:
                partitions_exported += 1
                if session is not None:

                    def register_groups_files(
                        conn: psycopg.Connection[tuple[object, ...]],
                        glob: str = s3_glob,
                        date: datetime | None = partition_date,
                    ) -> int:
                        # Re-clear the partition on replay because an unacknowledged registration may have committed.
                        if config.cleanup_existing_partition_data:
                            delete_groups_partition_data(conn, target, table_name, date)
                        return register_groups_files_with_duckling(context, conn, table_name, glob)

                    files_registered += session.run(
                        f"register groups files {date_label}",
                        register_groups_files,
                        retry_serialization=config.cleanup_existing_partition_data,
                    )
    finally:
        if session is not None:
            session.close()
    _report_groups_backfill(
        context,
        config,
        team_id=team_id,
        mode=mode,
        table_name=table_name,
        files_registered=files_registered,
        partitions_exported=partitions_exported,
    )


@asset(partitions_def=duckling_groups_partitions_def, tags=GROUPS_TAGS)
def duckling_groups_backfill(context: AssetExecutionContext, config: DucklingBackfillConfig) -> None:
    if config.dry_run or config.skip_ducklake_registration:
        context.instance.add_run_tags(context.run.run_id, {GROUPS_SNAPSHOT_TAG: "false"})
        run_groups_backfill(context, config)
        return
    is_full = is_full_export_partition(context.partition_key)
    team_id = int(context.partition_key) if is_full else parse_partition_key_dates(context.partition_key)[0]
    mode = "full" if is_full else "daily"
    run_id = context.run.run_id
    context.instance.add_run_tags(run_id, {GROUPS_SNAPSHOT_TAG: "true"})
    record_backfill_started(team_id=team_id, dataset=GROUPS_DATASET, partition_key=context.partition_key, run_id=run_id)
    with track_duckling_backfill(team_id=team_id, dataset=GROUPS_DATASET, mode=mode):
        try:
            run_groups_backfill(context, config)
        except Exception as error:
            record_backfill_finished(
                team_id=team_id, dataset=GROUPS_DATASET, partition_key=context.partition_key, run_id=run_id, error=error
            )
            raise
        record_backfill_finished(
            team_id=team_id, dataset=GROUPS_DATASET, partition_key=context.partition_key, run_id=run_id
        )


duckling_groups_backfill_job = define_asset_job(
    name=GROUPS_JOB_NAME, selection=["duckling_groups_backfill"], tags=GROUPS_TAGS
)


def _groups_snapshot_run_request(
    context: SensorEvaluationContext, key: str, *, refresh_daily: bool, now: datetime
) -> RunRequest | None:
    full_partition_tags = {"dagster/partition": key}
    successes = context.instance.get_run_records(
        filters=RunsFilter(
            job_name=GROUPS_JOB_NAME,
            tags={**full_partition_tags, GROUPS_SNAPSHOT_TAG: "true"},
            statuses=[DagsterRunStatus.SUCCESS],
        ),
        limit=1,
    )
    if refresh_daily:
        if not successes:
            return None
        if context.instance.get_runs(
            filters=RunsFilter(job_name=GROUPS_JOB_NAME, tags=full_partition_tags, statuses=ACTIVE_RUN_STATUSES),
            limit=1,
        ):
            return None
        key = f"{key}_{(now - timedelta(days=1)).date().isoformat()}"
    elif successes:
        return None
    partition_tags = {"dagster/partition": key}
    if context.instance.get_runs(
        filters=RunsFilter(job_name=GROUPS_JOB_NAME, tags=partition_tags, statuses=ACTIVE_RUN_STATUSES), limit=1
    ):
        return None
    history = context.instance.get_run_records(
        filters=RunsFilter(job_name=GROUPS_JOB_NAME, tags={**partition_tags, GROUPS_SNAPSHOT_TAG: "true"}),
        limit=RETRY_HISTORY_LIMIT,
    )
    latest = history[0] if history else None
    if latest is not None and latest.dagster_run.is_success:
        return None
    if not _failed_run_retry_due(history, now=now, base_seconds=RETRY_BASE_SECONDS):
        return None
    return RunRequest(
        partition_key=key,
        run_key=f"{key}_groups_{latest.dagster_run.run_id if latest else 'new'}",
        tags={
            GROUPS_SNAPSHOT_TAG: "true",
            **({GROUPS_REFRESH_DATE_TAG: key.split("_", 1)[1]} if refresh_daily else {}),
        },
    )


def _groups_snapshot_sensor_result(context: SensorEvaluationContext, *, refresh_daily: bool) -> SensorResult:
    call_site = "groups_daily_backfill_sensor" if refresh_daily else "groups_full_backfill_sensor"
    backfills = sorted(
        schedulable_backfill_team_memberships(
            list_enabled_backfill_team_memberships(call_site), dataset=GROUPS_DATASET
        ),
        key=lambda row: row.team_id,
    )
    if not backfills:
        return SensorResult(run_requests=[])
    _repair_stale_running_statuses(context, GROUPS_DATASET)
    after_team = int(context.cursor or "0")
    candidates = [row for row in backfills if row.team_id > after_team] or backfills
    existing = set(context.instance.get_dynamic_partitions("duckling_groups_backfill"))
    new_partitions: list[str] = []
    requests: list[RunRequest] = []
    now = timezone.now().astimezone(UTC)
    for membership in candidates[:MAX_TEAMS_PER_TICK]:
        after_team = membership.team_id
        key = str(membership.team_id)
        request = _groups_snapshot_run_request(context, key, refresh_daily=refresh_daily, now=now)
        if request is None:
            continue
        if request.partition_key is not None and request.partition_key not in existing:
            new_partitions.append(request.partition_key)
        requests.append(request)
        if len(requests) >= MAX_RUN_REQUESTS_PER_TICK:
            break
    return SensorResult(
        run_requests=requests,
        cursor=str(after_team),
        dynamic_partitions_requests=[duckling_groups_partitions_def.build_add_request(new_partitions)]
        if new_partitions
        else [],
    )


@sensor(job=duckling_groups_backfill_job, minimum_interval_seconds=600, default_status=DefaultSensorStatus.STOPPED)
def duckling_groups_full_backfill_sensor(context: SensorEvaluationContext) -> SensorResult:
    return _groups_snapshot_sensor_result(context, refresh_daily=False)


@sensor(job=duckling_groups_backfill_job, minimum_interval_seconds=600, default_status=DefaultSensorStatus.STOPPED)
def duckling_groups_daily_backfill_sensor(context: SensorEvaluationContext) -> SensorResult:
    return _groups_snapshot_sensor_result(context, refresh_daily=True)
