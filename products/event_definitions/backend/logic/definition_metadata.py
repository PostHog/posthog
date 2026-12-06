"""Reads and writes the team-scoped definition metadata tables.

Every edit writes them through `update_definition_metadata`.
"""

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from django.db import connection, transaction
from django.db.backends.utils import CursorWrapper
from django.utils import timezone

from posthog.dataclasses import frozen

from products.event_definitions.backend.facade.contracts import (
    DefinitionKind,
    DefinitionMetadata,
    DefinitionMetadataChange,
    DefinitionMetadataWrite,
)
from products.event_definitions.backend.models import (
    EventDefinition,
    EventDefinitionMetadata,
    PropertyDefinition,
    PropertyDefinitionMetadata,
)
from products.event_definitions.backend.models.definition_metadata import DefinitionMetadata as MetadataRow


# The ee definition tables stay in Postgres until a later migration drops them. No foreign key or Django
# cascade reaches them any more, so a definition or team delete clears their rows itself until then.
@frozen
class _RetainedTable:
    table: str
    link_column: str


_RETAINED_EE_TABLES: dict[DefinitionKind, _RetainedTable] = {
    "event": _RetainedTable(table="ee_enterpriseeventdefinition", link_column="eventdefinition_ptr_id"),
    "property": _RetainedTable(table="ee_enterprisepropertydefinition", link_column="propertydefinition_ptr_id"),
}


def _retained_ee_table(cursor: CursorWrapper, kind: DefinitionKind) -> _RetainedTable | None:
    """The retained ee table of this kind, or None once the table is gone."""
    retained = _RETAINED_EE_TABLES[kind]
    cursor.execute("SELECT to_regclass(%s) IS NOT NULL", [retained.table])
    return retained if cursor.fetchone()[0] else None


@contextmanager
def lock_definition_for_delete(kind: DefinitionKind, definition_id: UUID | str) -> Iterator[None]:
    """A transaction for the delete of one definition, which first locks its definition row.

    Django's cascade deletes the metadata row before the definition row: the reverse of the order in
    which `update_definition_metadata` locks them. Locking the definition row first makes the delete wait
    for a running write, and makes a write that starts later wait for the delete, so the two never deadlock.
    It also deletes the definition's row in the retained ee table.
    """
    definition_table = _MODELS[kind].definition_model._meta.db_table
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT 1 FROM {definition_table} WHERE id = %s FOR UPDATE", [str(definition_id)])
        delete_retained_ee_rows(kind, [definition_id])
        yield


def delete_retained_ee_rows(kind: DefinitionKind, definition_ids: Sequence[UUID | str]) -> None:
    """Delete these definitions' rows in the retained ee table. Call it in the transaction that deletes them."""
    if not definition_ids:
        return
    with connection.cursor() as cursor:
        if retained := _retained_ee_table(cursor, kind):
            cursor.execute(
                f"DELETE FROM {retained.table} WHERE {retained.link_column} = ANY(%s::uuid[])",
                [[str(definition_id) for definition_id in definition_ids]],
            )


def delete_retained_ee_rows_for_teams(team_ids: Sequence[int], batch_size: int = 10000) -> None:
    """Delete the rows of the teams' definitions in the retained ee tables, in batches.

    It finds the rows through the definitions, so it runs before the team's definitions are deleted.
    """
    if not team_ids:
        return
    with connection.cursor() as cursor:
        for kind, spec in _MODELS.items():
            retained = _retained_ee_table(cursor, kind)
            if retained is None:
                continue
            table, link_column = retained.table, retained.link_column
            definition_table = spec.definition_model._meta.db_table
            while True:
                cursor.execute(
                    f"""
                    DELETE FROM {table} WHERE ctid IN (
                        SELECT retained.ctid FROM {table} retained
                        JOIN {definition_table} definition ON definition.id = retained.{link_column}
                        WHERE definition.team_id = ANY(%s)
                        LIMIT %s
                    )
                    """,
                    [list(team_ids), batch_size],
                )
                if cursor.rowcount < batch_size:
                    break


@dataclass(frozen=True)
class _MetadataModel:
    model: type[MetadataRow]
    link_column: str
    definition_model: type[EventDefinition] | type[PropertyDefinition]
    # The metadata fields a write may set, with foreign keys by id
    fields: tuple[str, ...]
    # The fields of the definition row that a write may set along with its metadata
    definition_fields: frozenset[str]


_SHARED_FIELDS = ("description", "verified", "verified_at", "verified_by_id", "hidden")

_MODELS: dict[DefinitionKind, _MetadataModel] = {
    "event": _MetadataModel(
        model=EventDefinitionMetadata,
        link_column="event_definition_id",
        definition_model=EventDefinition,
        fields=(*_SHARED_FIELDS, "owner_id", "default_columns"),
        definition_fields=frozenset(
            {"enforcement_mode", "primary_property", "scheduled_deletion_at", "ingestion_stopped_at"}
        ),
    ),
    "property": _MetadataModel(
        model=PropertyDefinitionMetadata,
        link_column="property_definition_id",
        definition_model=PropertyDefinition,
        fields=_SHARED_FIELDS,
        definition_fields=frozenset({"property_type", "is_numerical"}),
    ),
}


def _to_contract(row: MetadataRow) -> DefinitionMetadata:
    default_columns = getattr(row, "default_columns", None)
    return DefinitionMetadata(
        definition_id=row.pk,
        description=row.description,
        updated_at=row.updated_at,
        updated_by_id=row.updated_by_id,
        verified=row.verified,
        verified_at=row.verified_at,
        verified_by_id=row.verified_by_id,
        hidden=row.hidden,
        owner_id=getattr(row, "owner_id", None),
        default_columns=tuple(default_columns) if default_columns is not None else None,
    )


def get_definition_metadata(
    kind: DefinitionKind, definition_ids: Sequence[UUID | str], *, using: str | None = None
) -> dict[str, DefinitionMetadata]:
    """The metadata of each of these definitions that has a row, by definition id."""
    if not definition_ids:
        return {}
    queryset = _MODELS[kind].model.all_teams.filter(pk__in=[str(definition_id) for definition_id in definition_ids])
    if using is not None:
        queryset = queryset.using(using)
    return {str(row.pk): _to_contract(row) for row in queryset}


def _apply(
    kind: DefinitionKind, row: MetadataRow, change: DefinitionMetadataChange, *, update_definitions: bool
) -> None:
    """Set a change's metadata fields on its row, after checking that the change may set them."""
    spec = _MODELS[kind]
    unknown = (set(change.metadata) - set(spec.fields)) | (set(change.definition) - spec.definition_fields)
    if unknown:
        raise ValueError(f"Unknown {kind} definition fields: {sorted(unknown)}")
    if change.definition and not update_definitions:
        raise ValueError("A change to definition fields needs update_definitions=True")
    for name, value in change.metadata.items():
        if name == "default_columns" and value is not None:
            value = list(cast(Iterable[str], value))
        setattr(row, name, value)


def update_definition_metadata(
    kind: DefinitionKind,
    definition_ids: Sequence[UUID | str],
    change: Callable[[DefinitionMetadata], DefinitionMetadataChange | None],
    *,
    updated_by_id: int | None,
    update_definitions: bool = False,
) -> list[DefinitionMetadataWrite]:
    """Write the metadata of these definitions, in one transaction. Returns each row written, before and after.

    `change` gets the current metadata of each definition, with the rows locked, and returns what to write,
    or None to leave it. A definition without a metadata row gets one. A definition that doesn't exist is
    skipped. Pass `update_definitions` when a change sets fields of the definition row itself.

    Each definition row is locked first, then its metadata row, both in id order, the order in which a
    delete locks them. A metadata-only write locks the definition row FOR KEY SHARE, which ingestion's
    updates of that row don't wait for. A write that also sets definition fields locks it FOR NO KEY
    UPDATE before it locks anything else, so two such writes can't deadlock on the upgrade.
    """
    spec = _MODELS[kind]
    ids = sorted({str(definition_id) for definition_id in definition_ids})
    if not ids:
        return []
    lock_mode = "FOR NO KEY UPDATE" if update_definitions else "FOR KEY SHARE"
    results: list[DefinitionMetadataWrite] = []
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT id, team_id FROM {spec.definition_model._meta.db_table} "
                f"WHERE id = ANY(%s::uuid[]) ORDER BY id {lock_mode}",
                [ids],
            )
            found = cursor.fetchall()
        if not found:
            return []
        spec.model.all_teams.bulk_create(
            # An empty description, as the ee rows that the app created on first open had
            [
                spec.model(**{spec.link_column: definition_id, "team_id": team_id, "description": ""})
                for definition_id, team_id in found
            ],
            ignore_conflicts=True,
        )
        rows = list(
            spec.model.all_teams.select_for_update()
            .filter(pk__in=[definition_id for definition_id, _ in found])
            .order_by("pk")
        )
        now = timezone.now()
        written: list[MetadataRow] = []
        for row in rows:
            before = _to_contract(row)
            next_change = change(before)
            if next_change is None:
                continue
            _apply(kind, row, next_change, update_definitions=update_definitions)
            row.updated_at = now
            row.updated_by_id = updated_by_id
            written.append(row)
            if next_change.definition:
                spec.definition_model.objects.filter(pk=row.pk).update(**next_change.definition)
            results.append(DefinitionMetadataWrite(before=before, after=_to_contract(row)))
        if written:
            spec.model.all_teams.bulk_update(written, [*spec.fields, "updated_at", "updated_by_id"])
    return results
