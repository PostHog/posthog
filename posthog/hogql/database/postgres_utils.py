from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Protocol

from posthog.hogql.database.direct_sql_table import DirectSQLTable
from posthog.hogql.database.lazy_join_tags import FOREIGN_KEY
from posthog.hogql.database.models import ExpressionField, FieldOrTable, LazyJoin, Table
from posthog.hogql.database.utils import get_join_field_chain

from posthog.exceptions_capture import capture_exception

from products.warehouse_sources.backend.facade.sources import NamingConvention
from products.warehouse_sources.backend.facade.types import ExternalDataSourceAccessMethod

if TYPE_CHECKING:
    from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSchema


class DatabaseTableLookup(Protocol):
    def has_table(self, table_name: str | list[str]) -> bool: ...

    def get_table(self, table_name: str | list[str]) -> Table: ...


@dataclasses.dataclass(frozen=True)
class WarehouseForeignKey:
    column: str
    target_table: str
    target_column: str


def _existing_field_blocks_join(
    existing: FieldOrTable | None, overridable_expression_field_ids: set[int] | None
) -> bool:
    """Whether an already-present field stops us from adding a foreign-key join under this name.

    Any existing field blocks by default. The one exception is the deferred build path: it passes the
    ids of the ExpressionField objects that *saved expressions* created (`overridable_expression_field_ids`).
    Because saved expressions are applied before foreign keys there (the reverse of the eager order), a
    saved expression is allowed to be replaced by a foreign key — preserving the eager invariant that a
    saved expression never shadows a join field. Other ExpressionField values (e.g. the id/timestamp
    mappings event modifiers write at build time) are not in the set and keep blocking, matching the
    eager path where those mappings won over foreign keys.
    """
    if existing is None:
        return False
    if (
        overridable_expression_field_ids is not None
        and isinstance(existing, ExpressionField)
        and id(existing) in overridable_expression_field_ids
    ):
        return False
    return True


def add_postgres_foreign_key_lazy_joins(
    hogql_table: Table,
    warehouse_table: DataWarehouseTable,
    database: DatabaseTableLookup,
    schemas: Sequence[ExternalDataSchema],
    overridable_expression_field_ids: set[int] | None = None,
) -> None:
    foreign_keys = _get_foreign_keys_from_schemas(schemas)

    for foreign_key in foreign_keys:
        _add_foreign_key_lazy_join(
            hogql_table=hogql_table,
            warehouse_table=warehouse_table,
            database=database,
            column=foreign_key.column,
            target_table=foreign_key.target_table,
            target_column=foreign_key.target_column,
            overridable_expression_field_ids=overridable_expression_field_ids,
        )

    if foreign_keys:
        return

    # Fallback inference when explicit FK metadata is unavailable.
    # This keeps direct Postgres ergonomics high for common *_id columns.
    if not isinstance(hogql_table.name, str):
        return

    namespace = hogql_table.name.split(".")[:-1]
    columns = warehouse_table.columns or {}

    for column_name in columns.keys():
        if not column_name.endswith("_id") or len(column_name) <= 3:
            continue

        field_name = column_name[:-3]
        if _existing_field_blocks_join(hogql_table.fields.get(field_name), overridable_expression_field_ids):
            continue

        inferred_foreign_key = _find_inferred_foreign_key(
            column=column_name,
            base_name=field_name,
            namespace=namespace,
            hogql_table=hogql_table,
            warehouse_table=warehouse_table,
            database=database,
        )
        if inferred_foreign_key is None:
            continue

        _add_foreign_key_lazy_join(
            hogql_table=hogql_table,
            warehouse_table=warehouse_table,
            database=database,
            column=inferred_foreign_key.column,
            target_table=inferred_foreign_key.target_table,
            target_column=inferred_foreign_key.target_column,
            overridable_expression_field_ids=overridable_expression_field_ids,
        )


def _get_foreign_keys_from_schemas(schemas: Sequence[ExternalDataSchema]) -> list[WarehouseForeignKey]:
    schema_with_foreign_keys = next((schema for schema in schemas if _get_foreign_keys(schema)), None)
    return _get_foreign_keys(schema_with_foreign_keys) if schema_with_foreign_keys is not None else []


def _get_foreign_keys(schema: ExternalDataSchema | None) -> list[WarehouseForeignKey]:
    if schema is None:
        return []

    raw_foreign_keys: Any = schema.foreign_keys
    if raw_foreign_keys is None:
        metadata = schema.sync_type_config.get("schema_metadata") if schema.sync_type_config else None
        if isinstance(metadata, dict):
            raw_foreign_keys = metadata.get("foreign_keys")

    if not isinstance(raw_foreign_keys, list):
        return []

    foreign_keys: list[WarehouseForeignKey] = []
    for foreign_key in raw_foreign_keys:
        if not isinstance(foreign_key, dict):
            continue

        column = foreign_key.get("column")
        target_table = foreign_key.get("target_table")
        target_column = foreign_key.get("target_column")
        if not (isinstance(column, str) and isinstance(target_table, str) and isinstance(target_column, str)):
            continue

        foreign_keys.append(WarehouseForeignKey(column=column, target_table=target_table, target_column=target_column))

    return foreign_keys


def _add_foreign_key_lazy_join(
    *,
    hogql_table: Table,
    warehouse_table: DataWarehouseTable,
    database: DatabaseTableLookup,
    column: str,
    target_table: str,
    target_column: str,
    overridable_expression_field_ids: set[int] | None = None,
) -> None:
    if not column or not target_table or not target_column:
        return

    resolved_target = _resolve_target_table(
        target_table=target_table,
        source_table_name=hogql_table.name if isinstance(hogql_table.name, str) else None,
        database=database,
    )
    if resolved_target is None:
        return

    join_table, target_hogql_table = resolved_target
    column = _queryable_column(hogql_table, column)
    target_column = _queryable_column(target_hogql_table, target_column)

    try:
        from_field = get_join_field_chain(column)
        to_field = get_join_field_chain(target_column)
    except Exception as error:
        capture_exception(error)
        return

    if from_field is None or to_field is None:
        return

    field_name = column[:-3] if column.endswith("_id") and len(column) > 3 else column
    if _existing_field_blocks_join(hogql_table.fields.get(field_name), overridable_expression_field_ids):
        return

    if not _is_same_external_scope(hogql_table, target_hogql_table, warehouse_table):
        return

    # Swapped in, not inserted: the deferred build runs on a catalog other queries may be iterating.
    hogql_table.fields = {
        **hogql_table.fields,
        field_name: LazyJoin(from_field=from_field, to_field=to_field, join_table=join_table, resolver=FOREIGN_KEY),
    }

    target_table_name = target_hogql_table.name if isinstance(target_hogql_table.name, str) else None
    source_table_name = hogql_table.name if isinstance(hogql_table.name, str) else None
    if target_table_name is None or source_table_name is None:
        return

    reverse_field_name = _reverse_foreign_key_field_name(source_table_name, target_table_name)
    if _existing_field_blocks_join(target_hogql_table.fields.get(reverse_field_name), overridable_expression_field_ids):
        return

    target_hogql_table.fields = {
        **target_hogql_table.fields,
        reverse_field_name: LazyJoin(
            from_field=to_field, to_field=from_field, join_table=hogql_table, resolver=FOREIGN_KEY
        ),
    }


def _queryable_column(hogql_table: Table, column: str) -> str:
    """The name under which the table has a column that the source database calls `column`.

    A foreign key keeps the name from the source database. A sync stores the column in snake case, so `teamId`
    becomes `team_id`.
    """
    # A direct connection queries the source's own names, so a different column with the snake case name is not this one.
    if hogql_table.fields.get(column) is not None or isinstance(hogql_table, DirectSQLTable):
        return column
    try:
        synced_column = NamingConvention.normalize_identifier(column)
    except ValueError:
        return column
    return synced_column if hogql_table.fields.get(synced_column) is not None else column


def _resolve_target_table(
    *,
    target_table: str,
    source_table_name: str | None,
    database: DatabaseTableLookup,
) -> tuple[Table | str, Table] | None:
    join_table: Table | str = target_table
    if (
        source_table_name is not None
        and isinstance(join_table, str)
        and "." in source_table_name
        and "." not in join_table
    ):
        join_table = ".".join([*source_table_name.split(".")[:-1], join_table])

    if isinstance(join_table, str):
        if not database.has_table(join_table):
            return None

        return join_table, database.get_table(join_table)

    return join_table, join_table


def _is_same_external_scope(
    source_hogql_table: Table,
    target_hogql_table: Table,
    warehouse_table: DataWarehouseTable,
) -> bool:
    source_table_name = source_hogql_table.name if isinstance(source_hogql_table.name, str) else None
    target_table_name = target_hogql_table.name if isinstance(target_hogql_table.name, str) else None
    if source_table_name is None or target_table_name is None:
        return False

    # noqa keeps the warehouse ORM off this module's import path — only needed when a Database is built.

    source = warehouse_table.external_data_source
    if source is not None and source.access_method == ExternalDataSourceAccessMethod.DIRECT:
        return isinstance(target_hogql_table, DirectSQLTable) and target_hogql_table.external_data_source_id == str(
            source.id
        )

    if "." not in source_table_name or "." not in target_table_name:
        return False

    return source_table_name.rsplit(".", 1)[0] == target_table_name.rsplit(".", 1)[0]


def _reverse_foreign_key_field_name(from_table: str, target_table: str) -> str:
    from_base = from_table.split(".")[-1]
    target_base = target_table.split(".")[-1]

    if from_base.startswith(target_base):
        reverse_name = from_base[len(target_base) :].lstrip("_") or from_base
    else:
        reverse_name = from_base

    if not reverse_name.endswith("s"):
        reverse_name = f"{reverse_name}s"

    return reverse_name


def _find_inferred_foreign_key(
    *,
    column: str,
    base_name: str,
    namespace: list[str],
    hogql_table: Table,
    warehouse_table: DataWarehouseTable,
    database: DatabaseTableLookup,
) -> WarehouseForeignKey | None:
    source_table_name = hogql_table.name if isinstance(hogql_table.name, str) else None

    for candidate in _candidate_target_tables(base_name=base_name, namespace=namespace):
        if not database.has_table(candidate):
            continue

        target_hogql_table = database.get_table(candidate)
        target_table_name = target_hogql_table.name if isinstance(target_hogql_table.name, str) else None
        if source_table_name is not None and target_table_name == source_table_name:
            continue

        if not _is_same_external_scope(hogql_table, target_hogql_table, warehouse_table):
            continue

        target_column = _find_inferred_target_column(column=column, target_hogql_table=target_hogql_table)
        if target_column is None:
            continue

        return WarehouseForeignKey(column=column, target_table=candidate, target_column=target_column)

    return None


def _find_inferred_target_column(*, column: str, target_hogql_table: Table) -> str | None:
    for candidate in (column, "id"):
        if target_hogql_table.fields.get(candidate) is not None:
            return candidate

    return None


def _candidate_target_tables(*, base_name: str, namespace: list[str]) -> list[str]:
    local_candidates = [base_name, f"{base_name}s", f"posthog_{base_name}"]
    scoped_candidates = [".".join([*namespace, candidate]) for candidate in local_candidates] if namespace else []
    return scoped_candidates or local_candidates
