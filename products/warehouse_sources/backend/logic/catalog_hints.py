"""Store the table and column descriptions that an agent takes from a project's source code.

An agent sends hints right after it connects a source, which is before the first sync. So a hint names
a table the way the source lists it, and a later step applies the hint once the table exists. A hint
is untrusted text, and every later agent query reads it, so the save refuses invented tables and
credential-shaped text.
"""

import re
from collections.abc import Mapping, Sequence
from uuid import UUID

from django.db import transaction

from posthog.dataclasses import frozen
from posthog.models import User
from posthog.models.utils import (
    OAUTH_ACCESS_TOKEN_PREFIX,
    OAUTH_REFRESH_TOKEN_PREFIX,
    PERSONAL_API_KEY_PREFIX,
    SECRET_API_TOKEN_PREFIX,
)

from products.warehouse_sources.backend.models.catalog_hint import WarehouseCatalogHint
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema

MAX_HINTS_PER_CALL = 500
MAX_DESCRIPTION_LENGTH = 500

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:"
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
    re.compile(r"\bgh[psour]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    # Credentials in a URL, such as `postgres://user:password@host/db`.
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
)


@frozen
class DescriptionHint:
    table_name: str
    column_name: str
    description: str
    code_path: str
    code_line: int | None
    commit_sha: str


class HintsRefused(Exception):
    def __init__(self, reasons: dict[int, str]) -> None:
        super().__init__(reasons)
        self.reasons = reasons


def refusals(hints: Sequence[DescriptionHint], tables: Mapping[str, frozenset[str] | None]) -> dict[int, str]:
    """Why each refused hint is refused, keyed by its position in the batch.

    ``tables`` maps each table name in the source to its column names, or to None when the source has not
    reported the table's columns yet. A hint for a table with unknown columns passes the column check.
    """
    reasons: dict[int, str] = {}
    seen: set[tuple[str, str]] = set()
    for index, hint in enumerate(hints):
        if hint.table_name not in tables:
            reasons[index] = (
                f"Table '{hint.table_name}' is not in this source. Use a table name from the source's table list."
            )
            continue
        columns = tables[hint.table_name]
        if hint.column_name and columns is not None and hint.column_name not in columns:
            reasons[index] = f"Column '{hint.column_name}' is not in table '{hint.table_name}'."
            continue
        if _looks_like_secret(hint.description) or _looks_like_secret(hint.code_path):
            reasons[index] = "The hint holds text that looks like a credential. Remove that text."
            continue
        key = (hint.table_name, hint.column_name)
        if key in seen:
            reasons[index] = "An earlier hint in this batch describes the same table and column."
            continue
        seen.add(key)
    return reasons


def _looks_like_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def save_description_hints(
    *, team_id: int, source_id: UUID, hints: Sequence[DescriptionHint], user: User | None
) -> int:
    """Store the hints, replacing earlier hints for the same columns, and return how many were stored.

    Raises ``HintsRefused`` and stores nothing when any hint is refused.
    """
    reasons = refusals(hints, _source_tables(team_id, source_id))
    if reasons:
        raise HintsRefused(reasons)

    rows = [
        WarehouseCatalogHint(
            team_id=team_id,
            source_id=source_id,
            created_by=user,
            table_name=hint.table_name,
            column_name=hint.column_name,
            description=hint.description,
            code_path=hint.code_path,
            code_line=hint.code_line,
            commit_sha=hint.commit_sha,
        )
        for hint in hints
    ]
    with transaction.atomic():
        WarehouseCatalogHint.objects.for_team(team_id).bulk_create(
            rows,
            update_conflicts=True,
            unique_fields=["source", "table_name", "column_name"],
            update_fields=["description", "code_path", "code_line", "commit_sha", "created_by", "updated_at"],
        )
    return len(rows)


def _source_tables(team_id: int, source_id: UUID) -> dict[str, frozenset[str] | None]:
    # Function-local because the `common.sql` package pulls dlt, temporalio and pyarrow into the import path.
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.metadata import (  # noqa: PLC0415
        extract_available_column_names,
    )

    tables: dict[str, frozenset[str] | None] = {}
    for schema in ExternalDataSchema.objects.filter(team_id=team_id, source_id=source_id, deleted=False).only(
        "name", "sync_type_config"
    ):
        columns = extract_available_column_names(schema.schema_metadata)
        tables[schema.name] = frozenset(columns) if columns else None
    return tables
