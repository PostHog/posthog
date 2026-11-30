"""Apply stored catalog hints to a table after it syncs.

A hint becomes a `code_derived` description. It replaces an AI draft or an older code-derived
description, but never a curated (canonical) or user-written one. The post-import step runs this
before semantic enrichment, so the LLM describes only the columns that the code left undescribed.
"""

from datetime import datetime
from uuid import UUID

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


def apply_hints(team_id: int, schema_id: UUID) -> AppliedHints:
    schema = (
        ExternalDataSchema.objects.select_related("table", "source")
        .filter(team_id=team_id, id=schema_id, deleted=False)
        .first()
    )
    if schema is None or schema.table is None:
        return AppliedHints(applied=0, dropped=0)
    hints = list(waiting_hints(team_id, schema.source_id, schema.name))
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
    applied = 0
    for hint in hints:
        # The sync stores each source column in snake case, and a curated source renames some columns
        # (Stripe's `created` is `created_at`), so map the name to the one the synced table uses.
        normalized = NamingConvention.normalize_identifier(hint.column_name) if hint.column_name else ""
        column_name = hogql_by_raw.get(normalized, normalized)
        outcome = decide(
            column_synced=column_name == "" or column_name in synced_columns,
            existing_source=existing_sources.get(column_name),
        )
        if outcome.status == WarehouseCatalogHintStatus.APPLIED and not _write(team_id, table, column_name, hint):
            # A curated or user-written description landed after the snapshot above.
            outcome = HintOutcome(
                status=WarehouseCatalogHintStatus.DROPPED, drop_reason=WarehouseCatalogHintDropReason.OUTRANKED
            )
        _record(hint, outcome, now)
        applied += outcome.status == WarehouseCatalogHintStatus.APPLIED
    result = AppliedHints(applied=applied, dropped=len(hints) - applied)
    logger.info(
        "warehouse_catalog_hints.applied",
        team_id=team_id,
        schema_id=str(schema_id),
        applied=result.applied,
        dropped=result.dropped,
    )
    return result


def _write(team_id: int, table: DataWarehouseTable, column_name: str, hint: WarehouseCatalogHint) -> bool:
    return upsert_column_annotation(
        model=WarehouseColumnAnnotation,
        team_id=team_id,
        owner={"table": table},
        column_name=column_name,
        description=hint.description,
        source=_CODE_DERIVED,
        ai_model=None,
        extra_fields={
            "code_ref": {"path": hint.code_path, "line": hint.code_line, "commit_sha": hint.commit_sha or None}
        },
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


def _record(hint: WarehouseCatalogHint, outcome: HintOutcome, now: datetime) -> None:
    drop_reason = outcome.drop_reason or ""
    if hint.status == outcome.status and hint.drop_reason == drop_reason:
        return
    # The read above is the version this run applied. A hint re-sent since then has a newer updated_at,
    # so it stays pending and the next sync applies its new text.
    WarehouseCatalogHint.objects.for_team(hint.team_id, canonical=True).filter(
        id=hint.id, updated_at=hint.updated_at
    ).update(status=outcome.status, drop_reason=drop_reason, updated_at=now)
