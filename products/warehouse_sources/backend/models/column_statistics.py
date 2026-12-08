import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime

from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import CreatedMetaFields, UpdatedMetaFields, UUIDTModel, sane_repr

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import (
    NamingConvention,
    _shorten_identifier,
    fold_column_name,
)


class WarehouseColumnStatistics(TeamScopedRootMixin, CreatedMetaFields, UpdatedMetaFields, UUIDTModel):
    """Per-column data profile for a synced warehouse table, surfaced to the AI agent.

    One row per (table, column). Stats are derived from the Delta transaction log's per-file statistics
    (`num_records`, `null_count`, `min`, `max`) — aggregated across the snapshot's live files, so they
    reflect the whole current table without scanning any data and are correct for full-refresh, append and
    incremental-upsert syncs alike. Unlike [[WarehouseColumnAnnotation]] these are wholly system-owned and
    overwritten on every recompute (never user-edited), so there is no table-level row — `row_count` and
    `computed_at` are denormalised onto every column row.

    `min`/`max` are stored as strings because a column can be int, datetime, decimal, etc.; `column_type`
    records what they were computed against. delta-rs may omit log stats for some types (`has_min_max`
    is then False) and truncates long-string min/max, so treat string bounds as approximate.
    """

    # db_constraint=False on the FKs to hot tables (posthog_team, posthog_user): creating a real FK
    # constraint takes a SHARE ROW EXCLUSIVE lock on the parent, which stalls under write traffic. Team
    # scoping is enforced at the app level by TeamScopedRootMixin, and these are derived rows, so we don't
    # need DB-level referential integrity here. The table FK targets a non-hot table, so it keeps its constraint.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    table = models.ForeignKey(
        "warehouse_sources.DataWarehouseTable", on_delete=models.CASCADE, related_name="column_statistics"
    )
    column_name = models.CharField(max_length=400)
    column_type = models.CharField(max_length=400, blank=True, default="")

    # Denormalised onto every column row — one recompute writes them all atomically.
    row_count = models.BigIntegerField(null=True)
    null_count = models.BigIntegerField(null=True)
    null_fraction = models.FloatField(null=True)
    min_value = models.TextField(null=True, blank=True)
    max_value = models.TextField(null=True, blank=True)
    # False when the Delta log carried no min/max for this column (e.g. nested/binary types).
    has_min_max = models.BooleanField(default=False)

    computed_at = models.DateTimeField(null=True)
    # Delta table version the stats were computed against; provenance + lets us spot staleness.
    computed_for_delta_version = models.BigIntegerField(null=True)
    # How the stats were produced. "delta_log" (a full Add-action scan) or "incremental" (folded commits
    # on top of a prior scan); reserved values for a future scan/sample basis too.
    stats_basis = models.CharField(max_length=32, default="delta_log")
    # When the last full Add-action scan wrote this row. Unlike `computed_at`, an incremental fold
    # leaves this alone, so it anchors how long the folded numbers have gone uncorrected by a full
    # scan. Null on rows written before this field existed; treat null the same as `computed_at`
    # (every row was a full scan before incremental folding existed).
    full_scan_at = models.DateTimeField(null=True)
    # When a run last confirmed these stats are current: every recompute, and a run that found the Delta
    # version unchanged. That skip writes no stats, so `computed_at` does not move; the post-import gate
    # reads this so a quiet table is checked once per recompute interval, not on every sync.
    checked_at = models.DateTimeField(null=True)

    __repr__ = sane_repr("table_id", "column_name", "computed_at")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["table", "column_name"], name="unique_table_column_statistics"),
        ]


COLUMN_STATISTICS_NAME_MAX_LENGTH = 400


def stat_column_storage_key(column_name: str) -> str:
    """Exact storage key for WarehouseColumnStatistics.column_name.

    Preserves physical column identity (including multiple leading underscores such as ``__email``
    or ``___email``) so distinct columns never overwrite one another's statistics row. Names over
    the DB column limit are deterministically shortened with a hash tag of the raw name.
    """
    if len(column_name) <= COLUMN_STATISTICS_NAME_MAX_LENGTH:
        return column_name
    return _shorten_identifier(column_name, column_name, COLUMN_STATISTICS_NAME_MAX_LENGTH)


def _legacy_stat_column_key(column_name: str) -> str | None:
    try:
        return NamingConvention.normalize_identifier(column_name, max_length=COLUMN_STATISTICS_NAME_MAX_LENGTH)
    except ValueError:
        return None


def folded_stat_column_names(names: Iterable[str]) -> set[str]:
    result: set[str] = set()
    for name in names:
        if isinstance(name, str):
            result.add(fold_column_name(name))
            normalized = NamingConvention.normalize_identifier(name, max_length=COLUMN_STATISTICS_NAME_MAX_LENGTH)
            result.add(fold_column_name(normalized))
    return result


def clear_masked_column_bounds(
    team_id: int,
    table_id: uuid.UUID | None,
    masked_columns: list[str] | None,
    *,
    column_source_names: Mapping[str, str] | None = None,
    known_source_columns: Iterable[str] | None = None,
) -> None:
    """Drop the stored min and max of masked columns. They hold plaintext from before the mask."""
    if not masked_columns or table_id is None:
        return
    from products.warehouse_sources.backend.models.table import DataWarehouseTable
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
        expand_masked_storage_names,
        is_storage_column_masked,
    )

    mapped_exact, unmapped_folded = expand_masked_storage_names(
        masked_columns, column_source_names, known_source_columns
    )
    if not (mapped_exact or unmapped_folded):
        return
    masked_stat_keys: set[str] = set()
    for col in mapped_exact | unmapped_folded:
        exact_key = stat_column_storage_key(col)
        masked_stat_keys.add(exact_key)
        legacy_key = _legacy_stat_column_key(col)
        if legacy_key is not None and (
            len(col) > COLUMN_STATISTICS_NAME_MAX_LENGTH or (col in mapped_exact and legacy_key != exact_key)
        ):
            masked_stat_keys.add(legacy_key)
    raw_table_columns = (
        DataWarehouseTable.raw_objects.filter(team_id=team_id, id=table_id).values_list("columns", flat=True).first()
    )
    if isinstance(raw_table_columns, dict):
        for physical_col in raw_table_columns:
            if not isinstance(physical_col, str):
                continue
            if not is_storage_column_masked(physical_col, mapped_exact, unmapped_folded):
                continue
            exact_key = stat_column_storage_key(physical_col)
            masked_stat_keys.add(exact_key)
            legacy_key = _legacy_stat_column_key(physical_col)
            if legacy_key is not None and (
                len(physical_col) > COLUMN_STATISTICS_NAME_MAX_LENGTH or legacy_key != exact_key
            ):
                masked_stat_keys.add(legacy_key)
    statistics = WarehouseColumnStatistics.objects.for_team(team_id).filter(table_id=table_id, has_min_max=True)
    stale = [
        stat_id
        for stat_id, name in statistics.values_list("id", "column_name")
        if name in masked_stat_keys or is_storage_column_masked(name, mapped_exact, unmapped_folded)
    ]
    if stale:
        statistics.filter(id__in=stale).update(min_value=None, max_value=None, has_min_max=False)


def delete_stale_column_statistics(
    team_id: int,
    table_id: uuid.UUID | None,
    retained_columns: Iterable[str],
    *,
    removed_columns: Iterable[str] | None = None,
) -> None:
    """Delete stored column statistics for columns no longer selected or whose key collided with another column."""
    if table_id is None:
        return
    retained_by_key: dict[str, set[str]] = {}
    for col in retained_columns:
        if isinstance(col, str):
            retained_by_key.setdefault(stat_column_storage_key(col), set()).add(col)
    retained_keys = set(retained_by_key.keys())
    ambiguous_keys: set[str] = {key for key, cols in retained_by_key.items() if len(cols) > 1}
    for col in removed_columns or ():
        exact_key = stat_column_storage_key(col)
        if exact_key != col:
            # A >400-char column shares its shortened key with any literal column of that name.
            ambiguous_keys.add(exact_key)
        legacy_key = _legacy_stat_column_key(col)
        if legacy_key is not None and legacy_key != col:
            ambiguous_keys.add(legacy_key)
    statistics = WarehouseColumnStatistics.objects.for_team(team_id).filter(table_id=table_id)
    stale = [
        stat_id
        for stat_id, name in statistics.values_list("id", "column_name")
        if name not in retained_keys or name in ambiguous_keys
    ]
    if stale:
        statistics.filter(id__in=stale).delete()


def _parse_iso_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def visible_stat_columns_by_table(
    team_id: int,
    stat_rows: Sequence[tuple[uuid.UUID, str, datetime | None]],
) -> tuple[set[tuple[uuid.UUID, str]], set[tuple[uuid.UUID, str]]]:
    """Return ``(excluded_pairs, masked_pairs)`` of ``(table_id, column_name)`` for stored column statistics.

    Enforces exact physical column identity against the table's active projection and discards
    ambiguous legacy rows whose folded key collided with a deselected column (e.g. ``___email``
    collapsing onto ``_email`` under older profiler keys).
    """
    if not stat_rows:
        return set(), set()
    from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
    from products.warehouse_sources.backend.models.table import DataWarehouseTable

    table_ids = {table_id for table_id, _, _ in stat_rows}
    stored_names_by_table: dict[uuid.UUID, set[str]] = {}
    for table_id, col_name, _ in stat_rows:
        stored_names_by_table.setdefault(table_id, set()).add(col_name)

    tables = list(DataWarehouseTable.objects.filter(team_id=team_id, id__in=table_ids))
    if not tables:
        return set(), set()

    schemas_by_table_id: dict[uuid.UUID, list[ExternalDataSchema]] = {}
    for schema in (
        ExternalDataSchema.objects.filter(team_id=team_id, table_id__in=[table.id for table in tables])
        .exclude(deleted=True)
        .only("id", "table_id", "enabled_columns", "masked_columns", "sync_type_config", "deleted")
    ):
        if schema.table_id is not None:
            schemas_by_table_id.setdefault(schema.table_id, []).append(schema)
    unlinked_history = [table for table in tables if table.id not in schemas_by_table_id and table.is_history_table]
    unlinked_retained = [
        table for table in tables if table.id not in schemas_by_table_id and not table.is_history_table
    ]
    if unlinked_history:
        for tid, owners in DataWarehouseTable.owning_schemas_by_history_table_id(unlinked_history).items():
            schemas_by_table_id[tid] = owners
    if unlinked_retained:
        for tid, owners in DataWarehouseTable.owning_schemas_by_retained_table_id(unlinked_retained).items():
            schemas_by_table_id[tid] = owners

    rows_by_table_id: dict[uuid.UUID, list[tuple[str, datetime | None]]] = {}
    for table_id, col_name, computed_at in stat_rows:
        rows_by_table_id.setdefault(table_id, []).append((col_name, computed_at))

    excluded_pairs: set[tuple[uuid.UUID, str]] = set()
    masked_pairs: set[tuple[uuid.UUID, str]] = set()

    for table in tables:
        table.__dict__["_active_external_data_schemas"] = schemas_by_table_id.get(table.id, [])
        is_direct = table.external_data_source is not None and table.external_data_source.is_direct_query
        raw_columns = table.columns or {}
        projection_rows = [] if is_direct else table._owning_schema_projection_rows()
        has_selection_restriction = any(
            (not row.is_deleted or table.external_data_source_id is not None) and row.enabled_columns is not None
            for row in projection_rows
        )
        allowed_columns = (
            raw_columns if is_direct else table._filter_columns_for_active_selection(raw_columns, projection_rows)
        )
        allowed_exact_keys: set[str] | None = (
            {stat_column_storage_key(col) for col in allowed_columns}
            if (raw_columns or has_selection_restriction)
            else None
        )
        mask_state = None if is_direct else table._table_mask_state(projection_rows)

        invalidated_at: datetime | None = None
        mask_rebuilt_at: datetime | None = None
        all_known_physical: set[str] = {col for col in raw_columns if isinstance(col, str)}
        table_key = str(table.id)
        for row in projection_rows:
            inv = _parse_iso_timestamp(row.sync_type_config.get("materialization_invalidated_at"))
            if inv is not None and (invalidated_at is None or inv > invalidated_at):
                invalidated_at = inv
            for key in ("last_mask_rebuild_at", "materialization_invalidated_at"):
                ts = _parse_iso_timestamp(row.sync_type_config.get(key))
                if ts is not None and (mask_rebuilt_at is None or ts > mask_rebuilt_at):
                    mask_rebuilt_at = ts
            raw_by_table = row.sync_type_config.get("column_source_names_by_table_id")
            raw_table_map = raw_by_table.get(table_key) if isinstance(raw_by_table, dict) else None
            if isinstance(raw_table_map, dict):
                for storage_name in raw_table_map:
                    if isinstance(storage_name, str):
                        all_known_physical.add(storage_name)
            raw_ambig_by_table = row.sync_type_config.get("ambiguous_storage_columns_by_table_id")
            raw_table_ambig = raw_ambig_by_table.get(table_key) if isinstance(raw_ambig_by_table, dict) else None
            if isinstance(raw_table_ambig, list):
                for storage_name in raw_table_ambig:
                    if isinstance(storage_name, str):
                        all_known_physical.add(storage_name)
            raw_map = row.sync_type_config.get("column_source_names")
            if isinstance(raw_map, dict):
                for storage_name in raw_map:
                    if isinstance(storage_name, str):
                        all_known_physical.add(storage_name)
            raw_ambig = row.sync_type_config.get("ambiguous_storage_columns")
            if isinstance(raw_ambig, list):
                for storage_name in raw_ambig:
                    if isinstance(storage_name, str):
                        all_known_physical.add(storage_name)

        raw_exact_keys = {stat_column_storage_key(col) for col in raw_columns if isinstance(col, str)}
        raw_exact_key_to_physical: dict[str, set[str]] = {}
        for col in raw_columns:
            if isinstance(col, str):
                raw_exact_key_to_physical.setdefault(stat_column_storage_key(col), set()).add(col)
        exact_key_to_physical: dict[str, set[str]] = {}
        deselected_legacy_collisions: dict[str, set[str]] = {}
        masked_legacy_collisions: dict[str, set[str]] = {}
        masked_exact_stat_keys: set[str] = set()
        if mask_state is not None:
            for masked_name in mask_state.masked | mask_state.pending_masked:
                if len(masked_name) > COLUMN_STATISTICS_NAME_MAX_LENGTH:
                    masked_exact_stat_keys.add(stat_column_storage_key(masked_name))
                    if (legacy_short := _legacy_stat_column_key(masked_name)) is not None:
                        masked_exact_stat_keys.add(legacy_short)
        for col in all_known_physical:
            exact_key = stat_column_storage_key(col)
            exact_key_to_physical.setdefault(exact_key, set()).add(col)
            legacy_key = _legacy_stat_column_key(col)
            if mask_state is not None and mask_state.is_masked_or_pending(col):
                masked_exact_stat_keys.add(exact_key)
                if legacy_key is not None and len(col) > COLUMN_STATISTICS_NAME_MAX_LENGTH:
                    masked_exact_stat_keys.add(legacy_key)
                elif legacy_key is not None and legacy_key != exact_key:
                    masked_legacy_collisions.setdefault(legacy_key, set()).add(exact_key)
            if legacy_key is None or legacy_key == exact_key:
                continue
            if allowed_exact_keys is not None and exact_key not in allowed_exact_keys:
                deselected_legacy_collisions.setdefault(legacy_key, set()).add(exact_key)

        needed_companions: set[str] = set()
        for col_name, _ in rows_by_table_id.get(table.id, ()):
            if col_name in deselected_legacy_collisions:
                needed_companions.update(deselected_legacy_collisions[col_name])
            if col_name in masked_legacy_collisions:
                needed_companions.update(masked_legacy_collisions[col_name])
        stored_names = set(stored_names_by_table.get(table.id, ()))
        missing_companions = needed_companions - stored_names
        if missing_companions:
            # Detail and bounded list reads pass a subset of a table's rows, so check the unique
            # index directly for any colliding companion keys rather than assuming all rows were passed.
            stored_names.update(
                WarehouseColumnStatistics.objects.for_team(team_id)
                .filter(table_id=table.id, column_name__in=missing_companions)
                .values_list("column_name", flat=True)
            )
        for col_name, computed_at in rows_by_table_id.get(table.id, ()):
            if allowed_exact_keys is not None and col_name not in allowed_exact_keys:
                excluded_pairs.add((table.id, col_name))
                continue
            colliding_physical = exact_key_to_physical.get(col_name)
            if colliding_physical and len(colliding_physical) > 1:
                recomputed_single = (
                    len(raw_exact_key_to_physical.get(col_name, ())) == 1
                    and invalidated_at is not None
                    and computed_at is not None
                    and computed_at > invalidated_at
                )
                if not recomputed_single:
                    excluded_pairs.add((table.id, col_name))
                    continue
            colliding_deselected = deselected_legacy_collisions.get(col_name)
            if colliding_deselected:
                all_have_own_rows = colliding_deselected <= stored_names
                recomputed_cleanly = (
                    invalidated_at is not None
                    and computed_at is not None
                    and computed_at > invalidated_at
                    and not (colliding_deselected & raw_exact_keys)
                )
                if not all_have_own_rows and not recomputed_cleanly:
                    excluded_pairs.add((table.id, col_name))
                    continue
            if mask_state is not None:
                if col_name in masked_exact_stat_keys or mask_state.is_masked_or_pending(col_name):
                    masked_pairs.add((table.id, col_name))
                    continue
                colliding_masked = masked_legacy_collisions.get(col_name)
                if colliding_masked:
                    all_have_own_rows = colliding_masked <= stored_names
                    recomputed_cleanly = (
                        mask_rebuilt_at is not None and computed_at is not None and computed_at > mask_rebuilt_at
                    )
                    if not all_have_own_rows and not recomputed_cleanly:
                        masked_pairs.add((table.id, col_name))

    return excluded_pairs, masked_pairs


def masked_stat_columns_by_table(team_id: int, table_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, set[str]]:
    """Folded stat column names currently masked (or pending mask) per table ID."""
    if not table_ids:
        return {}
    from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
    from products.warehouse_sources.backend.models.table import DataWarehouseTable

    tables = list(DataWarehouseTable.objects.filter(team_id=team_id, id__in=table_ids))
    if not tables:
        return {}
    schemas_by_table_id: dict[uuid.UUID, list[ExternalDataSchema]] = {}
    for schema in (
        ExternalDataSchema.objects.filter(team_id=team_id, table_id__in=[table.id for table in tables])
        .exclude(deleted=True)
        .only("id", "table_id", "enabled_columns", "masked_columns", "sync_type_config", "deleted")
    ):
        if schema.table_id is not None:
            schemas_by_table_id.setdefault(schema.table_id, []).append(schema)
    unlinked_history = [table for table in tables if table.id not in schemas_by_table_id and table.is_history_table]
    unlinked_retained = [
        table for table in tables if table.id not in schemas_by_table_id and not table.is_history_table
    ]
    if unlinked_history:
        for table_id, owners in DataWarehouseTable.owning_schemas_by_history_table_id(unlinked_history).items():
            schemas_by_table_id[table_id] = owners
    if unlinked_retained:
        for table_id, owners in DataWarehouseTable.owning_schemas_by_retained_table_id(unlinked_retained).items():
            schemas_by_table_id[table_id] = owners

    result: dict[uuid.UUID, set[str]] = {}
    unmapped_states = {}
    for table in tables:
        table.__dict__["_active_external_data_schemas"] = schemas_by_table_id.get(table.id, [])
        mask_state = table._table_mask_state()
        masked = mask_state.masked | mask_state.pending_masked
        if masked:
            result[table.id] = folded_stat_column_names(masked)
        if mask_state.masked_unmapped or mask_state.pending_masked_unmapped:
            unmapped_states[table.id] = mask_state
    if unmapped_states:
        for stat_table_id, stat_col_name in (
            WarehouseColumnStatistics.objects.for_team(team_id)
            .filter(table_id__in=unmapped_states)
            .values_list("table_id", "column_name")
        ):
            if unmapped_states[stat_table_id].is_masked_or_pending(stat_col_name):
                result.setdefault(stat_table_id, set()).add(fold_column_name(stat_col_name))
    return result
