"""Column-projection helpers shared by every SQL source.

Semantics:
- `enabled_columns is None` → `SELECT *`, unless the caller first resolves it against the
  source catalog with `resolve_table_projection`.
- `enabled_columns == []` → primary keys + incremental field only.
- PKs + active incremental field are always retained: merges break without PKs,
  incremental can't advance without its cursor field.
- Order: caller's list first, then missing PKs, then incremental field.
- Empty result falls back to `None` so callers emit `SELECT *` instead of `SELECT  FROM`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Generic, TypeVar

import structlog

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.identifiers import IdentifierQuoter
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.types import Column, Table

logger = structlog.get_logger(__name__)

_TColumnValue = TypeVar("_TColumnValue")
_ColumnT = TypeVar("_ColumnT", bound=Column)


def _identity(name: str) -> str:
    """Exact-match fold: source-keyed callers compare names verbatim."""
    return name


def _normalize_for_match(name: str) -> str:
    """Fold a column name into the dlt-normalized namespace for comparison.

    `enabled_columns` / primary keys / incremental fields arrive in the source
    namespace (e.g. Snowflake's uppercase `HOUSEHOLD_ID`), while warehouse
    `DataWarehouseTable.columns` keys are dlt-normalized (snake_cased + lowercased,
    e.g. `household_id`). Matching either side raw drops every column. Normalizing
    both sides lines them up; for already-normalized names it's a no-op.
    """
    try:
        return NamingConvention.normalize_identifier(name)
    except ValueError:
        return name


def compute_projected_columns(
    enabled_columns: list[str] | None,
    primary_keys: list[str] | None = None,
    incremental_field: str | None = None,
) -> list[str] | None:
    """Return ordered column names to project, or `None` for `SELECT *`."""
    if enabled_columns is None:
        return None

    seen: set[str] = set()
    ordered: list[str] = []
    for column in enabled_columns:
        if column not in seen:
            seen.add(column)
            ordered.append(column)
    for column in primary_keys or []:
        if column not in seen:
            seen.add(column)
            ordered.append(column)
    if incremental_field and incremental_field not in seen:
        ordered.append(incremental_field)

    if not ordered:
        return None

    return ordered


def format_projected_select_clause(
    projected_columns: list[str] | None,
    quoter: IdentifierQuoter,
) -> str:
    """Render projection as a SELECT-clause fragment. `None` → `"*"`."""
    if projected_columns is None:
        return "*"
    return ", ".join(quoter.quote(column) for column in projected_columns)


def filter_columns_by_enabled_columns(
    columns: list[tuple[str, str, bool]],
    enabled_columns: list[str] | None,
    primary_keys: list[str] | None,
    incremental_field: str | None = None,
) -> list[tuple[str, str, bool]]:
    """Filter `(name, type, nullable)` tuples to the projection."""
    if enabled_columns is None:
        return columns
    retained: set[str] = set(enabled_columns)
    for pk in primary_keys or []:
        retained.add(pk)
    if incremental_field:
        retained.add(incremental_field)
    return [col for col in columns if col[0] in retained]


def filter_dwh_columns_by_enabled_columns(
    columns: dict[str, _TColumnValue],
    enabled_columns: list[str] | None,
    primary_keys: list[str] | None,
    incremental_field: str | None = None,
    *,
    normalize: bool = True,
    fall_back_to_all_columns: bool = True,
    known_source_columns: Sequence[str] | None = None,
    column_source_names: Mapping[str, str] | None = None,
    ambiguous_storage_columns: Collection[str] | None = None,
) -> dict[str, _TColumnValue]:
    """Filter `DataWarehouseTable.columns`-shaped dict to the projection.

    `enabled_columns` / primary keys / incremental field always arrive in the source
    namespace. `columns` keys differ by caller, which `normalize` selects between:

    - `normalize=True` (warehouse tables): keys are dlt-normalized (snake_cased +
      lowercased), so both sides are folded through `_normalize_for_match` to line up.
      When `column_source_names` (`{storage_name: source_name}`) is provided, exact
      source-to-storage ownership determines which storage column matches each selected
      source name (handling colliding names like Postgres `"Email"` -> `_email` next to
      `email` -> `email`). Without that mapping, any column in a normalization collision
      group fails closed instead of exposing the wrong colliding column.
    - `normalize=False` (direct-postgres callers): keys are raw, case-sensitive source
      names — the same namespace as `enabled_columns`. Match exactly so two columns
      that fold to the same key (Postgres allows `"Foo"` and `"foo"` in one table) stay
      independently selectable instead of collapsing into one match.

    If the projection would empty out an otherwise non-empty table, fall back to all
    columns: an empty `columns` dict leaves the table unqueryable (`SELECT *` returns
    no rows), which is never the intended result of a column selection. This mirrors
    the empty-result fallback in `compute_projected_columns`. The fallback is logged
    so an operator can tell their column selection was bypassed (namespace mismatch,
    stale names after a source rename, or schema drift) rather than silently applied.
    """
    if enabled_columns is None:
        return columns
    if not normalize:
        retained_exact: set[str] = set(enabled_columns)
        for pk in primary_keys or []:
            retained_exact.add(pk)
        if incremental_field:
            retained_exact.add(incremental_field)
        filtered = {name: column for name, column in columns.items() if name in retained_exact}
    else:
        selected_raw: set[str] = {name for name in enabled_columns if isinstance(name, str)}
        for pk in primary_keys or []:
            if isinstance(pk, str):
                selected_raw.add(pk)
        if isinstance(incremental_field, str) and incremental_field:
            selected_raw.add(incremental_field)
        selected_folded: set[str] = {_normalize_for_match(name) for name in selected_raw}

        known_groups: dict[str, set[str]] = {}
        for source_name in known_source_columns or ():
            if isinstance(source_name, str):
                known_groups.setdefault(_normalize_for_match(source_name), set()).add(source_name)
        mapped_groups: dict[str, set[str]] = {}
        for source_name in (column_source_names or {}).values():
            if isinstance(source_name, str):
                mapped_groups.setdefault(_normalize_for_match(source_name), set()).add(source_name)

        colliding_folded: set[str] = {norm for norm, group in known_groups.items() if len(group) > 1} | {
            norm for norm, group in mapped_groups.items() if len(group) > 1
        }

        ambiguous_base_keys: set[str] = set()
        for norm, group in known_groups.items():
            if len(group) > 1 and not group.issubset(selected_raw):
                ambiguous_base_keys.add(norm)
                stripped = norm.lstrip("_")
                if stripped:
                    ambiguous_base_keys.add(stripped)

        if not known_groups:
            storage_groups: dict[str, set[str]] = {}
            for storage_name in columns:
                base = storage_name.lstrip("_")
                if base:
                    storage_groups.setdefault(base, set()).add(storage_name)
            for base, storage_names in storage_groups.items():
                if len(storage_names) > 1 and any(
                    _normalize_for_match(src) == base and src != base for src in selected_raw
                ):
                    ambiguous_base_keys.add(base)

        ambiguous_storage = {name for name in (ambiguous_storage_columns or ()) if isinstance(name, str)}
        filtered = {}
        for storage_name, column in columns.items():
            if storage_name in ambiguous_storage:
                continue
            if column_source_names is not None and storage_name in column_source_names:
                origin = column_source_names[storage_name]
                origin_folded = _normalize_for_match(origin)
                if origin in selected_raw or (
                    origin_folded not in colliding_folded and origin_folded in selected_folded
                ):
                    filtered[storage_name] = column
                continue
            folded_storage = _normalize_for_match(storage_name)
            base_storage = storage_name.lstrip("_")
            if folded_storage in ambiguous_base_keys or (base_storage and base_storage in ambiguous_base_keys):
                continue
            if folded_storage in selected_folded:
                filtered[storage_name] = column

    # A live table reads the source directly, so falling back there would expose the hidden columns.
    if columns and not filtered and fall_back_to_all_columns:
        logger.warning(
            "filter_dwh_columns_by_enabled_columns.empty_projection_fallback",
            enabled_columns=enabled_columns,
            primary_keys=primary_keys,
            incremental_field=incremental_field,
            available_columns=list(columns.keys()),
            normalize=normalize,
        )
        return columns
    return filtered


@frozen
class MaskedStorageNames:
    """Resolved physical storage names for a set of masked source columns."""

    mapped_exact: set[str]
    unmapped_folded: set[str]


def expand_masked_storage_names(
    raw_names: Iterable[str],
    column_source_names: Mapping[str, str] | None = None,
    known_source_columns: Iterable[str] | None = None,
) -> MaskedStorageNames:
    """Resolve raw masked source column names to physical storage column names.

    - ``mapped_exact`` contains exact storage names (and lowercase variants) resolved through
      ``column_source_names``, including ``_``-prefixed collision aliases such as ``_email`` for ``"Email"``.
    - ``unmapped_folded`` contains folded raw names that had no unambiguous entry in
      ``column_source_names``, allowing callers to fail closed on legacy ``_``-prefixed aliases.
    """
    raw_set = {name for name in raw_names if isinstance(name, str)}
    if not raw_set:
        return MaskedStorageNames(mapped_exact=set(), unmapped_folded=set())
    folded_raw = {_normalize_for_match(name) for name in raw_set}
    if not column_source_names:
        return MaskedStorageNames(mapped_exact=set(), unmapped_folded=folded_raw)

    known_groups: dict[str, set[str]] = {}
    for source_name in known_source_columns or ():
        if isinstance(source_name, str):
            known_groups.setdefault(_normalize_for_match(source_name), set()).add(source_name)
    for source_name in column_source_names.values():
        if isinstance(source_name, str):
            known_groups.setdefault(_normalize_for_match(source_name), set()).add(source_name)
    colliding_folded = {folded for folded, group in known_groups.items() if len(group) > 1}

    mapped_exact: set[str] = set()
    matched_raw: set[str] = set()
    matched_folded: set[str] = set()
    for storage_name, source_name in column_source_names.items():
        folded_source = _normalize_for_match(source_name)
        if source_name in raw_set or (folded_source not in colliding_folded and folded_source in folded_raw):
            mapped_exact.add(storage_name)
            mapped_exact.add(storage_name.lower())
            matched_raw.add(source_name)
            matched_folded.add(folded_source)

    unmapped_folded: set[str] = set()
    for name in raw_set:
        folded = _normalize_for_match(name)
        if name in matched_raw or (folded not in colliding_folded and folded in matched_folded):
            continue
        unmapped_folded.add(folded)

    return MaskedStorageNames(mapped_exact=mapped_exact, unmapped_folded=unmapped_folded)


def metadata_uses_storage_aliases(
    schema_metadata: Mapping[str, object] | None,
    column_source_names: Mapping[str, str] | None,
) -> bool:
    """Return True when `schema_metadata["columns"]` holds legacy normalized Arrow names rather than source names."""
    if not isinstance(schema_metadata, Mapping) or not column_source_names:
        return False
    if schema_metadata.get("observed_source_names") is True:
        return False
    raw_columns = schema_metadata.get("columns")
    if not isinstance(raw_columns, list) or not raw_columns:
        return False
    meta_names = {col["name"] for col in raw_columns if isinstance(col, Mapping) and isinstance(col.get("name"), str)}
    if not meta_names:
        return False
    return any(
        storage_name != source_name and storage_name in meta_names and source_name not in meta_names
        for storage_name, source_name in column_source_names.items()
    )


def canonical_source_column_names(
    schema_metadata: Mapping[str, object] | None,
    column_source_names: Mapping[str, str] | None = None,
    ambiguous_storage_columns: Iterable[str] | None = None,
) -> list[str]:
    """Return exact source column names from `schema_metadata`, translating legacy storage aliases when present."""
    raw_columns = schema_metadata.get("columns") if isinstance(schema_metadata, Mapping) else None
    if not isinstance(raw_columns, list):
        return []
    ambiguous = {name for name in (ambiguous_storage_columns or ()) if isinstance(name, str)}
    uses_aliases = metadata_uses_storage_aliases(schema_metadata, column_source_names)
    mapping = column_source_names or {}
    seen: set[str] = set()
    names: list[str] = []
    for col in raw_columns:
        if not isinstance(col, Mapping):
            continue
        raw_name = col.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            continue
        if uses_aliases:
            if raw_name in ambiguous:
                continue
            resolved_name = mapping.get(raw_name, raw_name)
        else:
            resolved_name = raw_name
        if resolved_name not in seen:
            seen.add(resolved_name)
            names.append(resolved_name)
    return names


@frozen
class ResolvedColumnSelection:
    """Result of resolving a saved or submitted column selection to exact source identifiers."""

    columns: list[str]
    rejected_ambiguous: list[str]


def resolve_column_selection_to_source_names(
    selected_columns: Sequence[str],
    *,
    column_source_names: Mapping[str, str] | None,
    known_source_columns: Iterable[str] | None = None,
    ambiguous_storage_columns: Iterable[str] | None = None,
    selection_uses_storage_aliases: bool = False,
) -> ResolvedColumnSelection:
    """Resolve storage-alias entries in a column selection against their snapshot mapping.

    - When `selection_uses_storage_aliases` is True (legacy selections saved from normalized Arrow
      names), every entry is resolved through `column_source_names`; entries in
      `ambiguous_storage_columns` or colliding entries without a mapping are rejected.
    - When `selection_uses_storage_aliases` is False, exact source names in `known_source_columns`
      stay as-is; any storage-only alias (not in `known_source_columns`) is resolved against
      `column_source_names` if unambiguous, or rejected if ambiguous or unresolvable.
    """
    mapping = column_source_names or {}
    ambiguous = {name for name in (ambiguous_storage_columns or ()) if isinstance(name, str)}
    known_source = {name for name in (known_source_columns or ()) if isinstance(name, str)}
    source_values = set(mapping.values())
    all_source_names = known_source | source_values
    renamed_storage_to_source = {
        storage_name: source_name for storage_name, source_name in mapping.items() if storage_name != source_name
    }

    resolved: list[str] = []
    seen: set[str] = set()
    rejected: list[str] = []

    def _add(name: str) -> None:
        if name not in seen:
            seen.add(name)
            resolved.append(name)

    if selection_uses_storage_aliases:
        folded_groups: dict[str, set[str]] = {}
        for source_name in all_source_names:
            folded_groups.setdefault(_normalize_for_match(source_name), set()).add(source_name)
        colliding_folded = {folded for folded, group in folded_groups.items() if len(group) > 1}
        for col in selected_columns:
            if col in ambiguous:
                rejected.append(col)
                continue
            if col in mapping:
                _add(mapping[col])
                continue
            folded = _normalize_for_match(col)
            if (not mapping and (folded in colliding_folded or col.startswith("_"))) or folded in colliding_folded:
                rejected.append(col)
                continue
            _add(col)
        return ResolvedColumnSelection(columns=resolved, rejected_ambiguous=rejected)

    selected_set = set(selected_columns)
    has_storage_only_alias = any(
        col not in all_source_names and (col in renamed_storage_to_source or col in ambiguous)
        for col in selected_columns
    )
    for col in selected_columns:
        if col in ambiguous and col not in all_source_names:
            rejected.append(col)
            continue
        if col in all_source_names:
            if (
                has_storage_only_alias
                and col in renamed_storage_to_source
                and any(
                    other not in all_source_names and renamed_storage_to_source.get(other) == col
                    for other in selected_set
                )
            ):
                rejected.append(col)
                continue
            _add(col)
            continue
        if col in renamed_storage_to_source:
            target = renamed_storage_to_source[col]
            if target in selected_set and target in renamed_storage_to_source:
                rejected.append(col)
                continue
            _add(target)
            continue
        if col.startswith("_") and not mapping:
            base = col.lstrip("_")
            if base and any(_normalize_for_match(src).lstrip("_") == base for src in all_source_names):
                rejected.append(col)
                continue
        _add(col)

    return ResolvedColumnSelection(columns=resolved, rejected_ambiguous=rejected)


def is_storage_column_masked(
    column_name: str,
    mapped_exact: Collection[str],
    unmapped_folded: Collection[str],
) -> bool:
    """Return whether a physical storage column matches a masked source column set."""
    if mapped_exact:
        if column_name in mapped_exact or column_name.lower() in mapped_exact:
            return True
        if not column_name.startswith("__") and _normalize_for_match(column_name) in mapped_exact:
            return True
    if not unmapped_folded:
        return False
    if _normalize_for_match(column_name) in unmapped_folded:
        return True
    if column_name.startswith("_"):
        stripped = column_name.lstrip("_")
        if stripped and _normalize_for_match(stripped) in unmapped_folded:
            return True
    return False


def project_arrow_columns(
    table: Table[_ColumnT],
    retained: list[str] | None,
) -> Table[_ColumnT]:
    """Project a `Table` to retained columns in source order.

    Empty intersection returns the input unchanged so the Arrow schema stays in
    lockstep with `cursor.description` instead of going empty.
    """
    if retained is None:
        return table
    retained_set = set(retained)
    projected = [column for column in table.columns if column.name in retained_set]
    if not projected:
        return table
    return Table(name=table.name, columns=projected, parents=table.parents, alias=table.alias, type=table.type)


@frozen
class TableProjection(Generic[_ColumnT]):
    """The columns a read projects, and the discovered table narrowed to them."""

    enabled_columns: list[str] | None
    table: Table[_ColumnT]


def resolve_table_projection(
    full_table: Table[_ColumnT],
    *,
    enabled_columns: list[str] | None,
    primary_keys: list[str] | None = None,
    incremental_field: str | None = None,
    available_columns: list[str] | None = None,
) -> TableProjection[_ColumnT]:
    """Name the columns a read projects, and narrow `full_table` to them.

    `enabled_columns is None` means the user kept every column. Rendered as `SELECT *`, that
    fails for a source role which holds column grants instead of table grants, because the star
    expands to columns the role may not read. Every catalog a source discovers from already
    hides those columns, so naming them reads what the role holds, and returns the same rows for
    a role that can read the whole table.

    Resolve again on the connection that runs the read. The projection a source resolves while it
    probes row counts and partitions can be minutes old. Naming a column the source dropped inside
    that window fails the read with an error we classify as permanent, which disables the schema,
    where `SELECT *` only returned fewer columns.

    Pass `available_columns` for a source that must keep some discovered columns out of the
    read. An empty catalog keeps the `SELECT *` fallback.
    """
    if enabled_columns is None:
        names = available_columns if available_columns is not None else [column.name for column in full_table.columns]
        enabled_columns = list(names) or None
    projected = compute_projected_columns(enabled_columns, primary_keys, incremental_field)
    return TableProjection(enabled_columns=enabled_columns, table=project_arrow_columns(full_table, projected))


@frozen
class PrunedColumns:
    kept: list[str] | None
    removed: list[str]


def prune_enabled_columns(
    enabled_columns: list[str] | None,
    available_column_names: set[str],
) -> PrunedColumns:
    """Drop `enabled_columns` entries missing from the source."""
    if enabled_columns is None:
        return PrunedColumns(kept=None, removed=[])
    kept: list[str] = []
    removed: list[str] = []
    for column in enabled_columns:
        if column in available_column_names:
            kept.append(column)
        else:
            removed.append(column)
    return PrunedColumns(kept=kept, removed=removed)
