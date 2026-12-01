"""Reads and writes the team-scoped definition metadata tables, and copies the ee definition columns to them.

The metadata tables are the source of truth: every edit writes them through `update_definition_metadata`.
The copy from the ee tables stays until the ee tables are dropped. It runs only where an ee row is still
saved, and in the `backfill_definition_metadata` command. The copy reads the definition tables only by
primary key, for the team_id, and never writes or locks them.
"""

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import cast
from uuid import UUID

from django.db import connection, transaction
from django.utils import timezone

import structlog

from posthog.exceptions_capture import capture_exception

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

logger = structlog.get_logger(__name__)

_SHARED_COLUMNS = (
    "description",
    "updated_at",
    "updated_by_id",
    "verified",
    "verified_at",
    "verified_by_id",
    "hidden",
)


@dataclass(frozen=True)
class _MetadataCopy:
    metadata_table: str
    link_column: str
    enterprise_table: str
    enterprise_link_column: str
    definition_table: str
    columns: tuple[str, ...]

    def copy_sql(self) -> str:
        insert_columns = ", ".join(self.columns)
        select_columns = ", ".join(f"ee.{column}" for column in self.columns)
        written = ("team_id", *self.columns)
        updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in written)
        current = ", ".join(f"metadata.{column}" for column in written)
        incoming = ", ".join(f"EXCLUDED.{column}" for column in written)
        # FOR SHARE makes a save of one of these ee rows wait until this statement commits, so the copy
        # of an older save never lands after the copy of a newer one. It locks each ee row, in id order,
        # before it writes the metadata row. Every writer must lock in the same order: definition row,
        # then ee row, then metadata row. A save and a bulk edit do. A delete must start with
        # `lock_definition_for_delete`, because Django's cascade deletes the metadata row first.
        # The IS DISTINCT FROM check skips unchanged rows, so the row count of a rerun shows the drift.
        return f"""
            INSERT INTO {self.metadata_table} AS metadata ({self.link_column}, team_id, {insert_columns})
            SELECT ee.{self.enterprise_link_column}, definition.team_id, {select_columns}
            FROM {self.enterprise_table} ee
            JOIN {self.definition_table} definition ON definition.id = ee.{self.enterprise_link_column}
            WHERE ee.{self.enterprise_link_column} = ANY(%s::uuid[])
            ORDER BY ee.{self.enterprise_link_column}
            FOR SHARE OF ee
            ON CONFLICT ({self.link_column}) DO UPDATE SET {updates}
            WHERE ({current}) IS DISTINCT FROM ({incoming})
        """

    def lock_for_delete_sqls(self) -> list[str]:
        """The statements that lock one definition for a delete, in the order to run them."""
        return [
            f"SELECT 1 FROM {self.definition_table} WHERE id = %s FOR UPDATE",
            f"SELECT 1 FROM {self.enterprise_table} WHERE {self.enterprise_link_column} = %s FOR UPDATE",
        ]

    def next_ids_sql(self) -> str:
        return f"""
            SELECT {self.enterprise_link_column} FROM {self.enterprise_table}
            WHERE %s::uuid IS NULL OR {self.enterprise_link_column} > %s::uuid
            ORDER BY {self.enterprise_link_column}
            LIMIT %s
        """


_COPIES: dict[DefinitionKind, _MetadataCopy] = {
    "event": _MetadataCopy(
        metadata_table=EventDefinitionMetadata._meta.db_table,
        link_column="event_definition_id",
        enterprise_table="ee_enterpriseeventdefinition",
        enterprise_link_column="eventdefinition_ptr_id",
        definition_table="posthog_eventdefinition",
        columns=(*_SHARED_COLUMNS, "owner_id", "default_columns"),
    ),
    "property": _MetadataCopy(
        metadata_table=PropertyDefinitionMetadata._meta.db_table,
        link_column="property_definition_id",
        enterprise_table="ee_enterprisepropertydefinition",
        enterprise_link_column="propertydefinition_ptr_id",
        definition_table="posthog_propertydefinition",
        columns=_SHARED_COLUMNS,
    ),
}


def copy_definition_metadata(kind: DefinitionKind, definition_ids: Sequence[UUID | str]) -> int:
    """Copy the ee rows of these definitions to the metadata table. Returns the number of rows that changed."""
    if not definition_ids:
        return 0
    with connection.cursor() as cursor:
        cursor.execute(_COPIES[kind].copy_sql(), [[str(definition_id) for definition_id in definition_ids]])
        return cursor.rowcount


@contextmanager
def lock_definition_for_delete(kind: DefinitionKind, definition_id: UUID | str) -> Iterator[None]:
    """A transaction for the delete of one definition, which first locks its definition row, then its ee row.

    Django's cascade deletes the metadata row, then the ee row, then the definition row: the reverse of
    the order in which a save and the copy lock them. These locks make the delete wait for a running save
    or copy, and make a save or copy that starts later wait for the delete, so the two never deadlock. A
    copy that waited finds no ee row and writes nothing.
    """
    with transaction.atomic():
        with connection.cursor() as cursor:
            for statement in _COPIES[kind].lock_for_delete_sqls():
                cursor.execute(statement, [str(definition_id)])
        yield


# The ids that saves collect inside `batch_definition_metadata_copies`, by kind
_batched_copies: ContextVar[dict[DefinitionKind, list[str]] | None] = ContextVar(
    "definition_metadata_batched_copies", default=None
)


def copy_definition_metadata_on_commit(kind: DefinitionKind, definition_id: UUID | str) -> None:
    """Copy one ee row once its save commits.

    After the commit, the save no longer holds its lock on the definition row, so ingestion never
    waits for the copy. A failed copy must not fail the edit, because the ee row is still the source
    of truth and the backfill repairs the copy.
    """
    batch = _batched_copies.get()
    if batch is not None:
        batch.setdefault(kind, []).append(str(definition_id))
        return
    transaction.on_commit(partial(_copy_and_log_failure, kind, [definition_id]))


@contextmanager
def batch_definition_metadata_copies() -> Iterator[None]:
    """Copy the definitions saved in this block in one statement per kind, not one per save.

    Use it inside the transaction of a bulk edit: the copy runs when that transaction commits. A save
    that rolls back to a savepoint leaves its id in the batch, which is safe, because the copy reads
    the committed ee row.
    """
    batch: dict[DefinitionKind, list[str]] = {}
    token = _batched_copies.set(batch)
    try:
        yield
    finally:
        _batched_copies.reset(token)
    for kind, definition_ids in batch.items():
        transaction.on_commit(partial(_copy_and_log_failure, kind, definition_ids))


def _copy_and_log_failure(kind: DefinitionKind, definition_ids: Sequence[UUID | str]) -> None:
    try:
        # The atomic block keeps a failed statement out of an enclosing transaction, as in tests
        with transaction.atomic():
            copy_definition_metadata(kind, definition_ids)
    except Exception as error:
        logger.exception(
            "definition_metadata_copy_failed",
            kind=kind,
            definition_count=len(definition_ids),
            first_definition_id=str(definition_ids[0]),
        )
        capture_exception(error)


def next_enterprise_definition_ids(kind: DefinitionKind, *, after: str | None, limit: int) -> list[str]:
    """The ids of the ee rows after `after`, in id order, for a resumable backfill."""
    with connection.cursor() as cursor:
        cursor.execute(_COPIES[kind].next_ids_sql(), [after, after, limit])
        return [str(row[0]) for row in cursor.fetchall()]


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
