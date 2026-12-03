"""Store the table and column descriptions that an agent takes from a project's source code.

An agent sends hints right after it connects a source, which is before the first sync. So a hint names
a table the way the source lists it, and a later step applies the hint once the table exists. A hint
is untrusted text, and every later agent query reads it, so the save refuses invented tables and
credential-shaped text.
"""

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from uuid import UUID

from django.db import transaction
from django.db.models import QuerySet

from posthog.dataclasses import frozen
from posthog.models import User
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.models.utils import (
    OAUTH_ACCESS_TOKEN_PREFIX,
    OAUTH_REFRESH_TOKEN_PREFIX,
    PERSONAL_API_KEY_PREFIX,
    SECRET_API_TOKEN_PREFIX,
)

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Subject
from products.authorization.backend.facade.enums import Action
from products.authorization.backend.presentation.resources import resource_for_object
from products.warehouse_sources.backend.models.catalog_hint import WarehouseCatalogHint
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.external_table_definitions import get_hogql_column_name_mapping
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.types import WarehouseCatalogHintDropReason, WarehouseCatalogHintStatus

MAX_HINTS_PER_CALL = 500
MAX_DESCRIPTION_LENGTH = 500
MAX_HINTS_PER_SOURCE = 5000

# `\b` treats `_` as part of a word, so a token right after an underscore (`key_phx_...`) would slip past it.
_START = r"(?<![A-Za-z0-9])"

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        _START
        + "(?:"
        + "|".join(
            re.escape(prefix)
            for prefix in (
                PERSONAL_API_KEY_PREFIX,
                SECRET_API_TOKEN_PREFIX,
                OAUTH_ACCESS_TOKEN_PREFIX,
                OAUTH_REFRESH_TOKEN_PREFIX,
            )
        )
        + r")[A-Za-z0-9]{16,}"
    ),
    re.compile(_START + r"gh[psour]_[A-Za-z0-9]{20,}"),
    re.compile(_START + r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(_START + r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"),
    re.compile(_START + r"[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    # OpenAI and Anthropic keys, such as `sk-proj-...` and `sk-ant-...`.
    re.compile(_START + r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(_START + r"AIza[0-9A-Za-z_-]{35}"),
    re.compile(_START + r"xox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(_START + r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    # Credentials in a URL, such as `postgres://user:password@host/db` or `postgres://:password@host`.
    re.compile(r"://[^/\s:@]*:[^/\s@]+@"),
    re.compile(r"django-insecure-[A-Za-z0-9!@#$%^&*(=+)_-]{20,}"),
    re.compile(_START + r"gl(?:pat|ptt|dt|rt)-[A-Za-z0-9_-]{20,}"),
)

# A long value assigned to a secret-sounding name, such as `SECRET_KEY = ...` or `api_key: ...`. The name is a
# bounded run checked in a second step: one pattern that wraps the secret word in open-ended word runs
# backtracks on long text with no `:` or `=`, and costs a request seconds of CPU. Short values stay allowed,
# so a description such as "token: refreshed hourly" passes.
# The value is a lookahead, so a match does not consume a value that is itself the next name, as in
# `config: SECRET_KEY = ...`.
# The quote after the name covers JSON and Python dictionary keys, and the backslash covers JSON inside a string.
_ASSIGNMENT = re.compile(r"([\w-]{1,64})\\?['\"]?\s*[:=](?=\s*\\?['\"]?[A-Za-z0-9+/_\-]{12,})")
_SECRET_NAME = re.compile(r"(?i)password|passwd|secret|token|(?:api|access|private|signing|encryption|master)[_-]?key")


@frozen
class DescriptionHint:
    table_name: str
    column_name: str
    description: str


@frozen
class SourceTable:
    """A table of the source. ``columns`` is None while the source has not reported the table's columns."""

    name: str
    columns: frozenset[str] | None


@frozen
class SyncedSourceTable:
    """A source table whose first sync is complete, in the names that a HogQL query writes."""

    queryable_key: str
    visible_columns: frozenset[str]
    visible_by_stored: Mapping[str, str]

    def column(self, source_column: str) -> str | None:
        """The queryable name of a source column, or None when the sync did not keep the column."""
        # The sync stores each source column in snake case, and a curated source renames some of them.
        stored = NamingConvention.normalize_identifier(source_column)
        name = self.visible_by_stored.get(stored, stored)
        return name if name in self.visible_columns else None


class HintsRefused(Exception):
    def __init__(self, reasons: dict[int, str]) -> None:
        super().__init__(reasons)
        self.reasons = reasons


class TooManyHints(Exception):
    pass


def candidate_table_names(names: Iterable[str]) -> set[str]:
    """The stored table names that the given names can refer to.

    Discovery can list a table as `public.orders` while the stored table keeps the name `orders`.
    """
    return {candidate for name in names for candidate in (name, name.rsplit(".", 1)[-1])}


def refusals(hints: Sequence[DescriptionHint], tables: Mapping[str, SourceTable]) -> dict[int, str]:
    """Why each refused hint is refused, keyed by its position in the batch.

    ``tables`` maps every name a table answers to onto the table. A hint for a table with unknown columns
    passes the column check.
    """
    reasons: dict[int, str] = {}
    seen: set[tuple[str, str]] = set()
    for index, hint in enumerate(hints):
        table = tables.get(hint.table_name)
        if table is None:
            reasons[index] = (
                f"Table '{hint.table_name}' is not in this source. Use a table name from the source's table list."
            )
            continue
        if hint.column_name and not hint.column_name.strip():
            reasons[index] = (
                "A column name needs a character that is not a space. Leave it empty to describe the table."
            )
            continue
        if hint.column_name and table.columns is not None and hint.column_name not in table.columns:
            reasons[index] = f"Column '{hint.column_name}' is not in table '{hint.table_name}'."
            continue
        if any(_looks_like_secret(text) for text in (hint.description, hint.table_name, hint.column_name)):
            reasons[index] = "The hint holds text that looks like a credential. Remove that text."
            continue
        key = (table.name, hint.column_name)
        if key in seen:
            reasons[index] = "An earlier hint in this batch describes the same table and column."
            continue
        seen.add(key)
    return reasons


def _looks_like_secret(text: str) -> bool:
    if any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        return True
    return any(_SECRET_NAME.search(match.group(1)) for match in _ASSIGNMENT.finditer(text))


def save_description_hints(
    *, team_id: int, source_id: UUID, hints: Sequence[DescriptionHint], user: User | None
) -> int:
    """Store the hints, replacing earlier hints for the same columns, and return how many were stored.

    Raises ``HintsRefused`` and stores nothing when any hint is refused, and ``TooManyHints`` when the source
    would hold more than ``MAX_HINTS_PER_SOURCE`` hints.
    """
    tables = _source_tables(team_id, source_id, {hint.table_name for hint in hints})
    reasons = refusals(hints, tables)
    if reasons:
        raise HintsRefused(reasons)

    # Reads resolve a child environment to its project, and bulk_create skips the save() that would.
    project_team_id = resolve_effective_team_id(team_id)
    rows = [
        WarehouseCatalogHint(
            team_id=project_team_id,
            source_id=source_id,
            created_by=user,
            table_name=tables[hint.table_name].name,
            column_name=hint.column_name,
            description=hint.description,
        )
        for hint in hints
    ]
    with transaction.atomic():
        # Lock the source so that two batches cannot both pass the cap on the same count.
        list(
            ExternalDataSource.objects.select_for_update()
            .filter(id=source_id, team_id=team_id)
            .values_list("id", flat=True)
        )
        _refuse_over_cap(team_id, source_id, {(tables[hint.table_name].name, hint.column_name) for hint in hints})
        WarehouseCatalogHint.objects.for_team(team_id).bulk_create(
            rows,
            update_conflicts=True,
            unique_fields=["source", "table_name", "column_name"],
            # The first sender stays the row's creator, so a later replacement does not rewrite the history.
            # A re-sent hint is pending again, so the next sync applies the new text.
            update_fields=[
                "description",
                "status",
                "drop_reason",
                "updated_at",
            ],
        )
    return len(rows)


def _refuse_over_cap(team_id: int, source_id: UUID, keys: set[tuple[str, str]]) -> None:
    # Each distinct column is a new row, and a source whose columns are not listed yet accepts any column name.
    stored = WarehouseCatalogHint.objects.for_team(team_id).filter(source_id=source_id)
    existing = set(stored.filter(table_name__in={table for table, _ in keys}).values_list("table_name", "column_name"))
    if stored.count() + len(keys - existing) > MAX_HINTS_PER_SOURCE:
        raise TooManyHints(
            f"A source holds at most {MAX_HINTS_PER_SOURCE} descriptions. Send descriptions for the tables "
            "people query most."
        )


def listed_source_tables(
    team_id: int, names: Mapping[UUID, Collection[str]], *, subject: Subject | None
) -> dict[UUID, dict[str, SourceTable]]:
    """The tables that the given names can refer to in each given source, keyed by every name a table answers to.

    The result holds only the team's live sources and the tables that the subject may view. So a caller cannot
    tell a source or table without access from one that does not exist. ``subject=None`` means the request's user.
    """
    sources = list(ExternalDataSource.objects.filter(team_id=team_id, id__in=list(names)).exclude(deleted=True))
    visible = {source.id for source in _viewable(sources, subject)}
    schemas = _listed_schemas(team_id, visible, {name for source_id in visible for name in names[source_id]})
    # A table has its own access rules once it has synced. Before that, the source's rules cover it.
    synced = [schema.table for schema in schemas if schema.table is not None]
    hidden = {table.id for table in synced} - {table.id for table in _viewable(synced, subject)}
    by_source: dict[UUID, list[ExternalDataSchema]] = {source_id: [] for source_id in visible}
    for schema in schemas:
        if schema.table_id not in hidden:
            by_source[schema.source_id].append(schema)
    return {source_id: _tables_by_name(listed) for source_id, listed in by_source.items()}


def _viewable[M: (ExternalDataSource, DataWarehouseTable)](objects: Sequence[M], subject: Subject | None) -> list[M]:
    allowed = authorization.check(
        [CheckRequest(resource=resource_for_object(obj), action=Action.VIEW, subject=subject) for obj in objects]
    )
    return [obj for obj, is_allowed in zip(objects, allowed) if is_allowed]


def _source_tables(team_id: int, source_id: UUID, names: set[str]) -> dict[str, SourceTable]:
    return _tables_by_name(_listed_schemas(team_id, {source_id}, names))


def _listed_schemas(team_id: int, source_ids: Collection[UUID], names: set[str]) -> list[ExternalDataSchema]:
    return list(
        ExternalDataSchema.objects.select_related("table").filter(
            team_id=team_id, source_id__in=source_ids, deleted=False, name__in=candidate_table_names(names)
        )
    )


def synced_table_names(source_ids: Collection[UUID]) -> dict[UUID, set[str]]:
    """The tables of each live source whose first sync is complete, under the names the source stores them.

    A source that is deleted or does not exist has no entry. This reads across teams, for jobs that choose their work.
    """
    # nosemgrep: idor-lookup-without-team -- a background job reads only which sources are live, across teams
    live = ExternalDataSource.objects.filter(id__in=source_ids).exclude(deleted=True).values_list("id", flat=True)
    names: dict[UUID, set[str]] = {source_id: set() for source_id in live}
    for source_id, name in _synced_schemas().filter(source_id__in=list(names)).values_list("source_id", "name"):
        names[source_id].add(name)
    return names


def synced_source_tables(
    team_id: int, names: Mapping[UUID, Collection[str]]
) -> dict[UUID, dict[str, SyncedSourceTable]]:
    """The named tables of each source whose first sync is complete, keyed by the name the source stores them under."""
    from posthog.hogql.database.database import (  # noqa: PLC0415 -- keeps the HogQL database off this module's import path
        get_data_warehouse_table_name,
    )

    schemas = (
        _synced_schemas()
        .filter(
            team_id=team_id, source_id__in=list(names), name__in={name for listed in names.values() for name in listed}
        )
        .select_related("table__external_data_source")
    )
    tables: dict[UUID, dict[str, SyncedSourceTable]] = {source_id: {} for source_id in names}
    for schema in schemas:
        table = schema.table
        if table is None or schema.name not in names[schema.source_id]:
            continue
        tables[schema.source_id][schema.name] = SyncedSourceTable(
            queryable_key=get_data_warehouse_table_name(table.external_data_source, table.name),
            visible_columns=frozenset(column["name"] for column in table.get_user_facing_columns()),
            visible_by_stored=get_hogql_column_name_mapping(table.table_name_without_prefix()),
        )
    return tables


def _synced_schemas() -> QuerySet[ExternalDataSchema]:
    return (
        ExternalDataSchema.objects.filter(deleted=False, initial_sync_complete=True, table__isnull=False)
        .exclude(table__deleted=True)
        .exclude(source__deleted=True)
    )


def _tables_by_name(schemas: Iterable[ExternalDataSchema]) -> dict[str, SourceTable]:
    # Function-local because the `common.sql` package pulls dlt, temporalio and pyarrow into the import path.
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.metadata import (  # noqa: PLC0415
        extract_available_column_names,
    )

    tables: dict[str, SourceTable] = {}
    for schema in schemas:
        columns = extract_available_column_names(schema.schema_metadata)
        table = SourceTable(name=schema.name, columns=frozenset(columns) if columns else None)
        tables[schema.name] = table
        metadata = schema.schema_metadata or {}
        source_schema, source_table = metadata.get("source_schema"), metadata.get("source_table_name")
        if isinstance(source_schema, str) and isinstance(source_table, str):
            tables.setdefault(f"{source_schema}.{source_table}", table)
    return tables


def waiting_hints(team_id: int, source_id: UUID, table_name: str) -> QuerySet[WarehouseCatalogHint]:
    """The table's hints that the post-sync step still has to apply.

    A hint for a column the table did not sync is retried, because a later sync can add the column.
    """
    return WarehouseCatalogHint.objects.for_team(team_id).filter(
        source_id=source_id,
        table_name=table_name,
        status__in=[WarehouseCatalogHintStatus.PENDING, WarehouseCatalogHintStatus.DROPPED],
        drop_reason__in=["", WarehouseCatalogHintDropReason.COLUMN_NOT_SYNCED],
    )


def hints_waiting(team_id: int, source_id: UUID, table_name: str) -> bool:
    return waiting_hints(team_id, source_id, table_name).exists()


def hints_pending(team_id: int, source_id: UUID, table_name: str) -> bool:
    """Whether the table has hints that no post-sync step has looked at since they were sent.

    Unlike ``hints_waiting``, this leaves out hints dropped for a column the sync does not keep, which can
    wait for good, for example a column a person chose not to sync.
    """
    return (
        WarehouseCatalogHint.objects.for_team(team_id)
        .filter(source_id=source_id, table_name=table_name, status=WarehouseCatalogHintStatus.PENDING)
        .exists()
    )
