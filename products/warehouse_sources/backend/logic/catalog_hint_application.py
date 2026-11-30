"""Apply stored catalog hints to a table after it syncs.

A hint becomes a `code_derived` description. It replaces an AI draft or an older code-derived
description, but never a curated (canonical) or user-written one. The post-import step runs this
before semantic enrichment, so the LLM describes only the columns that the code left undescribed.
"""

from datetime import datetime
from uuid import UUID

from django.db.models import QuerySet
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen
from posthog.llm.semantic_enrichment import upsert_column_annotation

from products.warehouse_sources.backend.models.catalog_hint import WarehouseCatalogHint
from products.warehouse_sources.backend.models.column_annotation import WarehouseColumnAnnotation
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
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


def _waiting_hints(team_id: int, source_id: UUID, table_name: str) -> QuerySet[WarehouseCatalogHint]:
    # A hint for a column the table did not sync yet is retried, because a later sync can add the column.
    return WarehouseCatalogHint.objects.for_team(team_id).filter(
        source_id=source_id,
        table_name=table_name,
        status__in=[WarehouseCatalogHintStatus.PENDING, WarehouseCatalogHintStatus.DROPPED],
        drop_reason__in=["", WarehouseCatalogHintDropReason.COLUMN_NOT_SYNCED],
    )


def hints_waiting(team_id: int, source_id: UUID, table_name: str) -> bool:
    return _waiting_hints(team_id, source_id, table_name).exists()


def apply_hints(team_id: int, schema_id: UUID) -> AppliedHints:
    schema = (
        ExternalDataSchema.objects.select_related("table").filter(team_id=team_id, id=schema_id, deleted=False).first()
    )
    if schema is None or schema.table is None:
        return AppliedHints(applied=0, dropped=0)
    hints = list(_waiting_hints(team_id, schema.source_id, schema.name))
    if not hints:
        return AppliedHints(applied=0, dropped=0)

    table = schema.table
    synced_columns = {column["name"] for column in table.get_user_facing_columns()}
    existing_sources = dict(
        WarehouseColumnAnnotation.objects.for_team(team_id)
        .filter(table=table)
        .values_list("column_name", "description_source")
    )
    now = timezone.now()
    changed: list[WarehouseCatalogHint] = []
    for hint in hints:
        # The sync stores each source column in snake case, so `userId` is the column `user_id`.
        column_name = NamingConvention.normalize_identifier(hint.column_name) if hint.column_name else ""
        outcome = decide(
            column_synced=column_name == "" or column_name in synced_columns,
            existing_source=existing_sources.get(column_name),
        )
        if outcome.status == WarehouseCatalogHintStatus.APPLIED and not _write(team_id, table, column_name, hint):
            # A curated or user-written description landed after the snapshot above.
            outcome = HintOutcome(
                status=WarehouseCatalogHintStatus.DROPPED, drop_reason=WarehouseCatalogHintDropReason.OUTRANKED
            )
        if _record(hint, outcome, now):
            changed.append(hint)

    WarehouseCatalogHint.objects.for_team(team_id).bulk_update(changed, ["status", "drop_reason", "updated_at"])
    applied = sum(1 for hint in hints if hint.status == WarehouseCatalogHintStatus.APPLIED)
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


def _record(hint: WarehouseCatalogHint, outcome: HintOutcome, now: datetime) -> bool:
    drop_reason = outcome.drop_reason or ""
    if hint.status == outcome.status and hint.drop_reason == drop_reason:
        return False
    hint.status = outcome.status
    hint.drop_reason = drop_reason
    hint.updated_at = now
    return True
