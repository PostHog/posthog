"""Minimum occurrence gate for warehouse sources whose records carry counts.

A team sets `min_event_count`, `min_user_count`, or both on a source's `SignalSourceConfig.config`. A record
under a minimum is held in `SignalHeldRecord` instead of becoming a signal. The sync window moves past a
held record, so each later sync reads the held records again by id and releases the ones that reached the
minimum. A held record that the source query no longer returns, for example a resolved issue, or that stays
under the minimum for `HOLD_MAX_AGE`, is dropped.

Hold rows for new records are written before the pipeline runs, and rows for released or dropped records are
deleted only after it succeeds, so an activity retry reads the released records again.
"""

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

import structlog
import posthoganalytics

from posthog.event_usage import groups
from posthog.models import Team

from products.signals.backend.contracts import MIN_EVENT_COUNT_KEY, MIN_USER_COUNT_KEY, min_occurrence_problem
from products.signals.backend.emission.fetchers.data_warehouse import SOURCE_IDS_KEY
from products.signals.backend.emission.registry import OccurrenceFields, SignalSourceTableConfig
from products.signals.backend.models import SignalHeldRecord

logger = structlog.get_logger(__name__)

SOURCE_MIN_OCCURRENCES_FLAG = "self-driving-source-min-occurrences"
HOLD_MAX_AGE = timedelta(days=30)
# Bounds the reads each sync makes to check held records again.
MAX_HELD_RECORDS = 2000


@dataclass(frozen=True)
class OccurrenceMinimums:
    min_event_count: int | None = None
    min_user_count: int | None = None

    @property
    def active(self) -> bool:
        return self.min_event_count is not None or self.min_user_count is not None


def minimums_from_config(source_config: Any) -> OccurrenceMinimums:
    """The source's minimums. A stored value the API would reject is ignored, so a bad row holds nothing back."""
    if not isinstance(source_config, dict):
        return OccurrenceMinimums()
    values = {key: source_config.get(key) for key in (MIN_EVENT_COUNT_KEY, MIN_USER_COUNT_KEY)}
    valid = {key: value for key, value in values.items() if min_occurrence_problem(value) is None}
    return OccurrenceMinimums(
        min_event_count=valid.get(MIN_EVENT_COUNT_KEY), min_user_count=valid.get(MIN_USER_COUNT_KEY)
    )


def _count(value: Any) -> int:
    # Warehouse tables can store counts as strings. A missing or unreadable count holds the record.
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def meets_minimums(record: dict[str, Any], fields: OccurrenceFields, minimums: OccurrenceMinimums) -> bool:
    if minimums.min_event_count is not None and _count(record.get(fields.event_count_field)) < minimums.min_event_count:
        return False
    if minimums.min_user_count is not None and _count(record.get(fields.user_count_field)) < minimums.min_user_count:
        return False
    return True


@dataclass
class OccurrenceGateResult:
    records: list[dict[str, Any]]
    held: int = 0
    released: int = 0
    # Hold rows to delete once the pipeline succeeds: released records, and held records the source dropped.
    resolved_ids: set[str] = field(default_factory=set)


def source_min_occurrences_enabled(team: Team) -> bool:
    try:
        org_id = str(team.organization_id)
        return (
            posthoganalytics.feature_enabled(
                SOURCE_MIN_OCCURRENCES_FLAG,
                org_id,
                groups={"organization": org_id},
                group_properties={"organization": {"id": org_id}},
            )
            is True
        )
    except Exception:
        logger.warning("signals_source_min_occurrences_flag_check_failed", exc_info=True)
        return False


def _held_records(team: Team, config: SignalSourceTableConfig):
    return SignalHeldRecord.objects.for_team(team.id).filter(
        source_product=config.source_product, source_type=config.source_type
    )


def _fetch_by_id(
    team: Team,
    config: SignalSourceTableConfig,
    source_ids: list[str],
    context: dict[str, Any],
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for start in range(0, len(source_ids), config.max_records):
        batch = source_ids[start : start + config.max_records]
        records.extend(config.record_fetcher(team, config, {**context, SOURCE_IDS_KEY: batch}))
    return records


def apply_occurrence_gate(
    team: Team,
    config: SignalSourceTableConfig,
    records: list[dict[str, Any]],
    *,
    table_name: str,
    source_config: Any,
    extra: dict[str, Any],
) -> OccurrenceGateResult:
    """Hold the records under the source's minimums, and add the held records that now reach them.

    Blocking database and warehouse I/O. Call `complete_occurrence_gate` after the pipeline succeeds.
    """
    fields = config.occurrence_fields
    if fields is None or not source_min_occurrences_enabled(team):
        return OccurrenceGateResult(records=records)
    minimums = minimums_from_config(source_config)
    held_ids = set(_held_records(team, config).values_list("source_id", flat=True))
    if not minimums.active and not held_ids:
        return OccurrenceGateResult(records=records)

    fetched_ids = {str(record.get(fields.id_field)) for record in records}
    recheck_ids = sorted(held_ids - fetched_ids)
    rechecked = _fetch_by_id(
        team,
        config,
        recheck_ids,
        {"table_name": table_name, "source_config": source_config, "extra": extra},
    )
    passing: list[dict[str, Any]] = []
    below_ids: list[str] = []
    for record in [*records, *rechecked]:
        if meets_minimums(record, fields, minimums):
            passing.append(record)
        else:
            below_ids.append(str(record.get(fields.id_field)))

    now = timezone.now()
    SignalHeldRecord.objects.for_team(team.id).bulk_create(
        [
            SignalHeldRecord(
                team=team,
                source_product=config.source_product,
                source_type=config.source_type,
                source_id=source_id,
                held_at=now,
            )
            for source_id in below_ids
        ],
        ignore_conflicts=True,
    )
    released = sum(1 for record in passing if str(record.get(fields.id_field)) in held_ids)
    result = OccurrenceGateResult(
        records=passing, held=len(below_ids), released=released, resolved_ids=held_ids - set(below_ids)
    )
    logger.info(
        "Applied minimum occurrence gate",
        held=result.held,
        released=result.released,
        dropped=len(result.resolved_ids) - result.released,
        signal_source_product=config.source_product,
        signal_source_type=config.source_type,
        signals_type="data-import-signals",
        **extra,
    )
    _capture_gate(team, config, result)
    return result


def complete_occurrence_gate(team: Team, config: SignalSourceTableConfig, result: OccurrenceGateResult) -> None:
    """Delete the holds the pipeline resolved, expire old holds, and keep the newest `MAX_HELD_RECORDS`."""
    if config.occurrence_fields is None:
        return
    held = _held_records(team, config)
    with transaction.atomic():
        _delete_ids(held, result.resolved_ids)
        held.filter(held_at__lt=timezone.now() - HOLD_MAX_AGE).delete()
        overflow = list(held.order_by("-held_at", "-id").values_list("id", flat=True)[MAX_HELD_RECORDS:])
        if overflow:
            held.filter(id__in=overflow).delete()


def _delete_ids(held, source_ids: Collection[str]) -> None:
    source_ids = list(source_ids)
    for start in range(0, len(source_ids), 1000):
        held.filter(source_id__in=source_ids[start : start + 1000]).delete()


def _capture_gate(team: Team, config: SignalSourceTableConfig, result: OccurrenceGateResult) -> None:
    try:
        posthoganalytics.capture(
            event="signal_source_occurrence_gate_applied",
            distinct_id=str(team.uuid),
            properties={
                "team_id": team.id,
                "organization_id": str(team.organization_id),
                "source_product": config.source_product,
                "source_type": config.source_type,
                "held": result.held,
                "released": result.released,
                "dropped": len(result.resolved_ids) - result.released,
            },
            groups=groups(team.organization, team),
        )
    except Exception:
        logger.exception("Failed to capture signal_source_occurrence_gate_applied", team_id=team.id)
