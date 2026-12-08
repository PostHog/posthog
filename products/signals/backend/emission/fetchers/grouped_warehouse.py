from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import structlog

from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.workload import Workload
from posthog.models import Team

from products.signals.backend.emission.fetchers.data_warehouse import escape_table_name
from products.signals.backend.emission.registry import SignalSourceTableConfig
from products.signals.backend.github_recovery import SIGNAL_BACKLOG_WINDOW
from products.signals.backend.models import SignalEmissionRecord

logger = structlog.get_logger(__name__)

# The ledger drops groups that already produced a signal. If the query read only `max_records` groups,
# the noisiest recurring groups would fill the result on every sync and starve new groups ranked below
# them. One aggregation reads up to this many groups, and the ledger filter keeps the first new ones.
# A second aggregation per page would scan the same window again for every page of known groups.
GROUP_SCAN_LIMIT = 10_000
# Bounds the `source_id IN (...)` list of each ledger lookup.
LEDGER_LOOKUP_BATCH = 1_000

# The fetcher reads a fixed trailing window of event time and ignores `last_synced_at`.
# That value is the start time of the previous sync job, so a cursor on it would skip rows that a
# page-capped sync left for the next one, and rows that the source indexed late.
# The ledger plus the weekly fingerprint make a second read of the same rows safe.
# The window covers a page-capped sync that resumes on the next run and late-indexed rows.
GROUPED_WINDOW_DAYS = SIGNAL_BACKLOG_WINDOW.days


def week_period(value: Any) -> str:
    """ISO year and week of a timestamp, or an empty string when it cannot be read.

    Fingerprints carry the period so a group that stays noisy, or returns after a fix, can emit once
    per ISO week instead of once ever.
    """
    text = "" if value is None else str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    iso = parsed.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def already_emitted_source_ids(team: Team, config: SignalSourceTableConfig, source_ids: Sequence[str]) -> set[str]:
    """The `source_ids` that already produced a signal for this team and source.

    The ledger is the idempotence key for a fetcher that reads the same rows on more than one sync.
    """
    return set(
        SignalEmissionRecord.objects.filter(
            team=team,
            source_product=config.source_product,
            source_type=config.source_type,
            source_id__in=source_ids,
        ).values_list("source_id", flat=True)
    )


def grouped_window_clause(config: SignalSourceTableConfig, window_days: int = GROUPED_WINDOW_DAYS) -> str:
    """The WHERE clause that keeps rows of the trailing `window_days` days of event time."""
    partition_expr = (
        f"parseDateTimeBestEffort({config.partition_field})"
        if config.partition_field_is_datetime_string
        else config.partition_field
    )
    return f"{partition_expr} > now() - interval {window_days} day"


class GroupedWarehouseRecordFetcher:
    """A record fetcher that collapses a warehouse table into one record per group.

    A group has no single `scope_field` value, so the fetcher rejects a config that sets one.
    """

    def __init__(
        self,
        *,
        select_sql: str,
        group_by_sql: str,
        order_by_sql: str,
        source_id_for: Callable[[dict[str, Any]], str],
        window_days: int | None,
        having_sql: str | None = None,
        from_sql: Callable[[str], str] | None = None,
    ) -> None:
        self._select_sql = select_sql
        self._having_sql = having_sql
        self._group_by_sql = group_by_sql
        self._order_by_sql = order_by_sql
        self._source_id_for = source_id_for
        self._window_days = window_days
        self._from_sql = from_sql

    def __call__(self, team: Team, config: SignalSourceTableConfig, context: dict[str, Any]) -> list[dict[str, Any]]:
        if config.scope_field is not None:
            raise ValueError("The grouped warehouse fetcher does not support scope_field")
        table_name: str = context["table_name"]
        extra: dict[str, Any] = context.get("extra", {})
        window_days = self._window_days
        if window_days is not None and context.get("catching_up", not context.get("last_synced_at")):
            window_days = min(window_days, SIGNAL_BACKLOG_WINDOW.days)
        conditions = [
            *([grouped_window_clause(config, window_days)] if window_days is not None else []),
            *([config.where_clause] if config.where_clause else []),
        ]
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        from_sql = self._from_sql(table_name) if self._from_sql else escape_table_name(table_name)
        # The group columns break ties, so the scan limit cuts the same groups on every sync.
        order_sql = f"{self._order_by_sql}, {self._group_by_sql}"
        having_sql = f"HAVING {self._having_sql}" if self._having_sql else ""
        logger.info(
            "Querying grouped records for signal emission",
            table_name=table_name,
            where_clause=config.where_clause,
            window_days=window_days,
            max_records=config.max_records,
            scan_limit=GROUP_SCAN_LIMIT,
            signals_type="data-import-signals",
            **extra,
        )
        observation = (
            f", max(toDateTime64({config.partition_expression}, 3, 'UTC')) AS _signal_observed_at"
            if window_days is not None
            else ""
        )
        query = f"""
            SELECT {self._select_sql}{observation}
            FROM {from_sql}
            {where_sql}
            GROUP BY {self._group_by_sql}
            {having_sql}
            ORDER BY {order_sql}
            LIMIT {GROUP_SCAN_LIMIT}
        """
        try:
            result = execute_hogql_query(
                query=parse_select(query),
                team=team,
                query_type="EmitSignalsNewRecords",
                bypass_warehouse_access_control=True,
                ch_user=ClickHouseUser.SIGNALS,
                workload=Workload.OFFLINE,
            )
        except Exception as e:
            logger.exception(f"Error querying grouped records: {e}", **extra)
            # Raise so the activity retries instead of leaving a permanent gap in emitted signals.
            raise
        if not result.results or not result.columns:
            return []
        records = [dict(zip(result.columns, row)) for row in result.results]
        new_records: list[dict[str, Any]] = []
        for start in range(0, len(records), LEDGER_LOOKUP_BATCH):
            batch = records[start : start + LEDGER_LOOKUP_BATCH]
            source_ids = [self._source_id_for(record) for record in batch]
            already_emitted = already_emitted_source_ids(team, config, source_ids)
            new_records.extend(
                record for record, source_id in zip(batch, source_ids) if source_id not in already_emitted
            )
            if len(new_records) >= config.max_records:
                break
        return new_records[: config.max_records]


def grouped_warehouse_record_fetcher(
    *,
    select_sql: str,
    group_by_sql: str,
    order_by_sql: str,
    source_id_for: Callable[[dict[str, Any]], str],
    window_days: int | None = GROUPED_WINDOW_DAYS,
    having_sql: str | None = None,
    from_sql: Callable[[str], str] | None = None,
) -> GroupedWarehouseRecordFetcher:
    """Build a fetcher that collapses the recent rows of a warehouse table into one record per group.

    High-volume sources (error spans, error logs) store one row per occurrence, so the generic
    fetcher would emit one signal per occurrence. This fetcher aggregates the rows of the trailing
    `window_days` days of event time once, walks up to `GROUP_SCAN_LIMIT` groups from the noisiest
    down, drops the groups whose `source_id` is already in `SignalEmissionRecord`, and keeps the first
    `max_records` new groups. Pair it with `record_processed_outputs=True` on the config so the pipeline writes that
    ledger.

    The fetcher ignores `last_synced_at`. Re-reading rows is safe because the ledger and the weekly
    fingerprint (see `week_period`) deduplicate groups, so a row that a capped sync skipped or that
    the source indexed late still gets picked up on a later sync.

    `select_sql` aliases must match `config.fields`, because the pipeline builds records from them.
    Ordering comes from `order_by_sql`, not from `config.order_by`.
    `having_sql` filters whole groups, for a rule that depends on the latest row of a group rather than on each row.
    Drop unusable groups in the query rather than in the emitter: a group the emitter skips writes no ledger
    row, so it comes back on every sync and takes one of the `max_records` places.
    The config must not set `scope_field`, because a group has no single scope value.

    `window_days=None` reads the whole table. Use it for a full-refresh snapshot table, such as a site
    audit, that holds only the current state and has no event time. Each sync replaces the table, so
    the ledger and a period in the fingerprint are the only things that keep a group from emitting
    on every sync.

    `from_sql` builds the FROM clause from the table name, for a source whose readable text lives in a
    sibling table that it must join. It gets the raw table name and must escape every name it uses.
    """
    return GroupedWarehouseRecordFetcher(
        select_sql=select_sql,
        group_by_sql=group_by_sql,
        order_by_sql=order_by_sql,
        source_id_for=source_id_for,
        window_days=window_days,
        having_sql=having_sql,
        from_sql=from_sql,
    )
