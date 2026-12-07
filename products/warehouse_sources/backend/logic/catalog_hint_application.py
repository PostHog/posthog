"""Apply stored catalog hints to a table after it syncs.

A hint becomes a `code_derived` description. It replaces an AI draft or an older code-derived
description, but never a curated (canonical) or user-written one. The post-import step runs this
before semantic enrichment, so the LLM describes only the columns that the code left undescribed.
"""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from django.db import transaction
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen
from posthog.llm.semantic_enrichment import upsert_column_annotation

from products.warehouse_sources.backend.logic.catalog_hints import waiting_hints
from products.warehouse_sources.backend.models.catalog_hint import WarehouseCatalogHint
from products.warehouse_sources.backend.models.column_annotation import WarehouseColumnAnnotation
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_table_definitions import get_hogql_column_name_mapping
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.sources.common.canonical_descriptions import (
    get_canonical_descriptions_for_source,
)
from products.warehouse_sources.backend.types import (
    WarehouseCatalogHintDropReason,
    WarehouseCatalogHintStatus,
    WarehouseColumnAnnotationDescriptionSource,
)

logger = structlog.get_logger(__name__)

_CODE_DERIVED = WarehouseColumnAnnotationDescriptionSource.CODE_DERIVED


@frozen
class HintOutcome:
    status: WarehouseCatalogHintStatus
    drop_reason: WarehouseCatalogHintDropReason | None = None


@frozen
class AppliedHints:
    applied: int
    dropped: int


def decide(*, column_synced: bool, existing_source: str | None) -> HintOutcome:
    """What to do with one hint, given the synced table and the column's current description source."""
    if not column_synced:
        return HintOutcome(
            status=WarehouseCatalogHintStatus.DROPPED, drop_reason=WarehouseCatalogHintDropReason.COLUMN_NOT_SYNCED
        )
    if existing_source is not None and existing_source not in _CODE_DERIVED.replaceable_sources():
        return HintOutcome(
            status=WarehouseCatalogHintStatus.DROPPED, drop_reason=WarehouseCatalogHintDropReason.OUTRANKED
        )
    return HintOutcome(status=WarehouseCatalogHintStatus.APPLIED)


_MAX_COLUMN_NAME = WarehouseColumnAnnotation._meta.get_field("column_name").max_length or 400


def apply_hints(team_id: int, schema_id: UUID, *, retry_dropped: bool = True) -> AppliedHints:
    schema = (
        ExternalDataSchema.objects.select_related("table", "source")
        .filter(team_id=team_id, id=schema_id, deleted=False)
        .first()
    )
    if schema is None or schema.table is None:
        return AppliedHints(applied=0, dropped=0)
    hints = list(waiting_hints(team_id, schema.source_id, schema.name, retry_dropped=retry_dropped))
    if not hints:
        return AppliedHints(applied=0, dropped=0)

    table = schema.table
    hogql_by_raw = get_hogql_column_name_mapping(table.table_name_without_prefix())
    synced_columns = {column["name"] for column in table.get_user_facing_columns()}
    existing_sources = {
        **_curated_sources(schema, hogql_by_raw),
        **dict(
            WarehouseColumnAnnotation.objects.for_team(team_id)
            .filter(table=table)
            .values_list("column_name", "description_source")
        ),
    }
    now = timezone.now()
    applied = dropped = 0
    for hint in hints:
        # The sync stores each source column in snake case, and a curated source renames some columns
        # (Stripe's `created` is `created_at`), so map the name to the one the synced table uses.
        normalized = NamingConvention.normalize_identifier(hint.column_name) if hint.column_name else ""
        column_name = hogql_by_raw.get(normalized, normalized)
        # Snake case can make a long source name longer than an annotation's column field, which no synced column fits.
        fits = len(column_name) <= _MAX_COLUMN_NAME
        outcome = decide(
            column_synced=column_name == "" or (fits and column_name in synced_columns),
            existing_source=existing_sources.get(column_name),
        )
        settled = _settle(team_id, table, column_name, hint, outcome, now)
        applied += settled == WarehouseCatalogHintStatus.APPLIED
        dropped += settled == WarehouseCatalogHintStatus.DROPPED
    result = AppliedHints(applied=applied, dropped=dropped)
    logger.info(
        "warehouse_catalog_hints.applied",
        team_id=team_id,
        schema_id=str(schema_id),
        applied=result.applied,
        dropped=result.dropped,
    )
    return result


def apply_hints_to_synced_tables(team_id: int, source_id: UUID, table_names: Collection[str]) -> AppliedHints:
    """Apply the new hints of the given tables, which a send just named, when the tables synced before they arrived.

    A small table can finish its first sync while the agent still reads the code, and its next sync is hours away.
    The send checked the sender's access to these tables only, so the hints of other tables wait for their sync.
    """
    schema_ids = ExternalDataSchema.objects.filter(
        team_id=team_id,
        source_id=source_id,
        deleted=False,
        initial_sync_complete=True,
        table__isnull=False,
        name__in=set(table_names),
    ).values_list("id", flat=True)
    results = [apply_hints(team_id, schema_id, retry_dropped=False) for schema_id in schema_ids]
    return AppliedHints(
        applied=sum(result.applied for result in results), dropped=sum(result.dropped for result in results)
    )


def _settle(
    team_id: int,
    table: DataWarehouseTable,
    column_name: str,
    hint: WarehouseCatalogHint,
    outcome: HintOutcome,
    now: datetime,
) -> WarehouseCatalogHintStatus | None:
    """Write the description and the hint's status together, or do nothing when the hint changed since it was read.

    Two syncs of one table can run at the same time. Without the lock and the version check, the slower one could
    write the old text over a re-sent hint that the faster one already applied, and no later sync would fix it.
    """
    with transaction.atomic():
        current = (
            WarehouseCatalogHint.objects.for_team(team_id)
            .select_for_update()
            .filter(id=hint.id, updated_at=hint.updated_at)
            .first()
        )
        if current is None:
            return None
        if outcome.status == WarehouseCatalogHintStatus.APPLIED and not _write(team_id, table, column_name, hint):
            # A curated or user-written description landed after the caller read the existing ones.
            outcome = HintOutcome(
                status=WarehouseCatalogHintStatus.DROPPED, drop_reason=WarehouseCatalogHintDropReason.OUTRANKED
            )
        drop_reason = outcome.drop_reason or ""
        if current.status != outcome.status or current.drop_reason != drop_reason:
            WarehouseCatalogHint.objects.for_team(team_id).filter(id=hint.id).update(
                status=outcome.status, drop_reason=drop_reason, updated_at=now
            )
    return outcome.status


def _write(team_id: int, table: DataWarehouseTable, column_name: str, hint: WarehouseCatalogHint) -> bool:
    return upsert_column_annotation(
        model=WarehouseColumnAnnotation,
        team_id=team_id,
        owner={"table": table},
        column_name=column_name,
        description=hint.description,
        source=_CODE_DERIVED,
        ai_model=None,
    )


def _curated_sources(schema: ExternalDataSchema, hogql_by_raw: dict[str, str]) -> dict[str, str]:
    """The columns that a curated description covers, marked canonical.

    Enrichment writes curated descriptions only to columns without one, so a hint written first on a
    table's first sync would keep the curated text out.
    """
    curated = get_canonical_descriptions_for_source(
        schema.source.source_type, table_prefix=schema.source.prefix or ""
    ).get(schema.name, {})
    canonical = WarehouseColumnAnnotationDescriptionSource.CANONICAL
    sources: dict[str, str] = {hogql_by_raw.get(raw, raw): canonical for raw in curated.get("columns") or {}}
    if curated.get("description"):
        sources[""] = canonical
    return sources
