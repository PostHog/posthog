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
from django.db.models import Q, QuerySet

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
# A source can hold several schemas with one name, so the names of a request do not bound the rows by themselves.
MAX_LISTED_SCHEMAS = 2000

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
    # An HTTP authorization header with its credentials, such as `Authorization: Basic dXNlcjpwYXNz`.
    re.compile(r"(?i)\bauthorization\b[\"']?\s*[:=]\s*[\"']?(?:basic|bearer|token|digest)\s+[A-Za-z0-9+/=._~-]{8,}"),
    re.compile(_START + r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    # Credentials in a URL, such as `postgres://user:password@host/db` or `postgres://:password@host`.
    re.compile(r"://[^/\s:@]*:[^/\s@]+@"),
    re.compile(r"django-insecure-[A-Za-z0-9!@#$%^&*(=+)_-]{20,}"),
    re.compile(_START + r"gl(?:pat|ptt|dt|rt)-[A-Za-z0-9_-]{20,}"),
)

# A value assigned to a secret-sounding name, such as `SECRET_KEY = ...`, `api_key: ...` or `DB_PASSWORD = "p@ss!w0rd"`.
# The value is either long or quoted. Short unquoted values and quoted phrases with a space stay allowed, so
# "token: refreshed hourly" and `password: "at least 8 characters"` pass.
# The check finds each `:` or `=`, matches the value after it, and reads the name before it by hand from at most
# MAX_SECRET_NAME characters. So its cost grows linearly with the text: a regular expression that searches for the
# name backtracks at every position of a long word run, and a batch of such text cost seconds of CPU.
_SEPARATOR = re.compile(r"[:=]")
_LONG_VALUE = re.compile(r"\s*\\?['\"]?[A-Za-z0-9+/_\-]{12,}")
_QUOTED_VALUE = re.compile(r"\s*\\?['\"][^'\"\s\\]{8,}")
MAX_SECRET_NAME = 64
_SECRET_NAME = re.compile(
    r"(?i)password|passwd|secret|token|(?:api|access|account|private|signing|encryption|master)[_-]?key"
)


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


class TooManyTables(Exception):
    pass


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
        # First, because the other reasons repeat the names that the caller sent.
        if any(_looks_like_secret(text) for text in (hint.description, hint.table_name, hint.column_name)):
            reasons[index] = "The hint holds text that looks like a credential. Remove that text."
            continue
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
        key = (table.name, hint.column_name)
        if key in seen:
            reasons[index] = "An earlier hint in this batch describes the same table and column."
            continue
        seen.add(key)
    return reasons


def _looks_like_secret(text: str) -> bool:
    if any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        return True
    for separator in _SEPARATOR.finditer(text):
        value_start = separator.end()
        if not (_LONG_VALUE.match(text, value_start) or _QUOTED_VALUE.match(text, value_start)):
            continue
        if _SECRET_NAME.search(_name_before(text, separator.start())):
            return True
    return False


def _name_before(text: str, end: int) -> str:
    """The name that a `:` or `=` at ``end`` assigns to. Spaces, one quote and one backslash may separate them."""
    while end > 0 and text[end - 1].isspace():
        end -= 1
    if end > 0 and text[end - 1] in "'\"":
        end -= 1
    if end > 0 and text[end - 1] == "\\":
        end -= 1
    start = end
    while start > 0 and end - start < MAX_SECRET_NAME and (text[start - 1].isalnum() or text[start - 1] in "_-"):
        start -= 1
    return text[start:end]


def save_description_hints(
    *,
    team_id: int,
    source_id: UUID,
    hints: Sequence[DescriptionHint],
    user: User | None,
    checked_tables: Collection[str] | None = None,
) -> int:
    """Store the hints, replacing earlier hints for the same columns, and return how many were stored.

    ``checked_tables`` are the stored table names whose access the caller checked. A hint for any other table is
    refused as unknown, so a table that a refresh brings back between the check and this call is not written.

    Raises ``HintsRefused`` and stores nothing when any hint is refused, and ``TooManyHints`` when the source
    would hold more than ``MAX_HINTS_PER_SOURCE`` hints.
    """
    tables = _source_tables(team_id, source_id, {hint.table_name for hint in hints})
    if checked_tables is not None:
        tables = {name: table for name, table in tables.items() if table.name in checked_tables}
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
        _delete_hints_of_removed_tables(team_id, source_id)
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


def _delete_hints_of_removed_tables(team_id: int, source_id: UUID) -> None:
    """Delete the hints of tables that the source no longer has, so that they stop filling the source's limit.

    A refresh only marks a removed table's schema as deleted, and nothing else deletes its hints.
    """
    live_tables = ExternalDataSchema.objects.filter(team_id=team_id, source_id=source_id, deleted=False).values("name")
    WarehouseCatalogHint.objects.for_team(team_id).filter(source_id=source_id).exclude(
        table_name__in=live_tables
    ).delete()


def _refuse_over_cap(team_id: int, source_id: UUID, keys: set[tuple[str, str]]) -> None:
    # Each distinct column is a new row, and a source whose columns are not listed yet accepts any column name.
    stored = WarehouseCatalogHint.objects.for_team(team_id).filter(source_id=source_id)
    existing = set(stored.filter(table_name__in={table for table, _ in keys}).values_list("table_name", "column_name"))
    if stored.count() + len(keys - existing) > MAX_HINTS_PER_SOURCE:
        raise TooManyHints(
            f"A source holds at most {MAX_HINTS_PER_SOURCE} descriptions. Send descriptions for the tables "
            "people query most."
        )


def source_team_id(team_id: int, source_id: UUID) -> int | None:
    """The team of a live source in the team's project. A project route also serves its child environments' sources."""
    return (
        ExternalDataSource.objects.filter(id=source_id, team__project_id=resolve_effective_team_id(team_id))
        .exclude(deleted=True)
        .values_list("team_id", flat=True)
        .first()
    )


def resolved_table_names(team_id: int, source_id: UUID, names: Iterable[str]) -> set[str]:
    """The stored names of the source's tables that the given names refer to. A name that matches no table adds none."""
    requested = set(names)
    return {table.name for name, table in _source_tables(team_id, source_id, requested).items() if name in requested}


def listed_source_tables(
    team_id: int, names: Mapping[UUID, Collection[str]], *, subject: Subject | None
) -> dict[UUID, dict[str, SourceTable]]:
    """The tables that the given names can refer to in each given source, keyed by every name a table answers to.

    The result holds only the team's live sources and the tables that the subject may view. So a caller cannot
    tell a source or table without access from one that does not exist. ``subject=None`` means the request's user.
    """
    # Only the fields that the access check reads, so no source decrypts its connection settings before the check.
    sources = list(
        ExternalDataSource.objects.select_related(None)
        .only("id", "team_id", "created_by_id")
        .filter(team_id=team_id, id__in=list(names))
        .exclude(deleted=True)
    )
    visible = {source.id for source in _viewable(sources, subject)}
    schemas = _listed_schemas(team_id, {source_id: names[source_id] for source_id in visible})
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
    return _tables_by_name(_listed_schemas(team_id, {source_id: names}))


def _listed_schemas(team_id: int, names: Mapping[UUID, Collection[str]]) -> list[ExternalDataSchema]:
    # Each source looks up only its own names, so the batch size bounds the rows that the query loads.
    by_source = Q()
    for source_id, listed in names.items():
        if listed:
            by_source |= Q(source_id=source_id, name__in=candidate_table_names(listed))
    if not by_source:
        return []
    schemas = list(
        ExternalDataSchema.objects.select_related("table")
        .filter(by_source, team_id=team_id, deleted=False)
        .order_by("id")[: MAX_LISTED_SCHEMAS + 1]
    )
    # An access check on part of the rows could pass a table that a later row locks, so refuse instead of cutting.
    if len(schemas) > MAX_LISTED_SCHEMAS:
        raise TooManyTables(
            f"The named tables match more than {MAX_LISTED_SCHEMAS} source tables. Send fewer tables in each request."
        )
    return schemas


def synced_source_tables(
    team_id: int, names: Mapping[UUID, Collection[str]]
) -> dict[UUID, dict[str, SyncedSourceTable]]:
    """The named tables of each source whose first sync is complete, keyed by the name the source stores them under."""
    from posthog.hogql.database.database import (  # noqa: PLC0415 -- keeps the HogQL database off this module's import path
        get_data_warehouse_table_name,
    )

    schemas = (
        ExternalDataSchema.objects.filter(
            team_id=team_id,
            source_id__in=list(names),
            name__in={name for listed in names.values() for name in listed},
            deleted=False,
            initial_sync_complete=True,
            table__isnull=False,
        )
        .exclude(table__deleted=True)
        .exclude(source__deleted=True)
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


def waiting_hints(
    team_id: int, source_id: UUID, table_name: str, *, retry_dropped: bool = True
) -> QuerySet[WarehouseCatalogHint]:
    """The table's hints that the post-sync step still has to apply.

    With ``retry_dropped``, a hint for a column that the table did not sync is retried, because a sync can add the
    column. Only a sync can, so a send leaves those hints alone.
    """
    hints = WarehouseCatalogHint.objects.for_team(team_id).filter(source_id=source_id, table_name=table_name)
    if not retry_dropped:
        return hints.filter(status=WarehouseCatalogHintStatus.PENDING)
    return hints.filter(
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
