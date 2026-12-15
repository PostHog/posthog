from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from posthog.dataclasses import frozen

SHARDED_EVENT_SOURCE_RECEIPTS_TABLE = "sharded_event_source_receipts"
EVENT_SOURCE_RECEIPTS_TABLE = "event_source_receipts"
EVENT_SOURCE_RECEIPTS_MV = "event_source_receipts_mv"
EVENTS_JSON_SOURCE_RECEIPTS_MV = "events_json_source_receipts_mv"
SOURCE_INSERTED_AT_VERSION = 1
EVENT_SOURCE_RECEIPT_TTL_DAYS = 7
MAX_SOURCE_RECEIPT_LOOKUP_BATCH = 10_000
_MAX_OPAQUE_FIELD_LENGTH = 512
# Increment a target's generation when its physical table is replaced so old receipts stop matching.
EVENT_SOURCE_RECEIPT_TARGET_GENERATIONS = {
    "sharded_events": "sharded_events-v1",
    "sharded_events_json": "sharded_events_json-v1",
}


def _validate_opaque(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_OPAQUE_FIELD_LENGTH or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty opaque string of at most {_MAX_OPAQUE_FIELD_LENGTH} characters")
    return value


def _validate_team_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("team_id must be a positive integer")
    return value


def _normalize_utc_datetime(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _normalize_inserted_at(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return _normalize_utc_datetime(value, "inserted_at")


def _normalize_event_uuid(value: UUID | str) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError as error:
            raise ValueError("event_uuid must be a UUID") from error
    raise TypeError("event_uuid must be a UUID")


@frozen
class SourceReceiptKey:
    team_id: int
    target_generation: str
    source_id: str
    copy_id: str

    def __post_init__(self) -> None:
        _validate_team_id(self.team_id)
        _validate_opaque(self.target_generation, "target_generation")
        _validate_opaque(self.source_id, "source_id")
        _validate_opaque(self.copy_id, "copy_id")


@frozen
class SourceReceipt:
    team_id: int
    target_generation: str
    source_id: str
    copy_id: str
    inserted_at: datetime | None
    recorded_at: datetime
    source_inserted_at_version: int = SOURCE_INSERTED_AT_VERSION

    def __post_init__(self) -> None:
        SourceReceiptKey(
            team_id=self.team_id,
            target_generation=self.target_generation,
            source_id=self.source_id,
            copy_id=self.copy_id,
        )
        if (
            isinstance(self.source_inserted_at_version, bool)
            or not isinstance(self.source_inserted_at_version, int)
            or self.source_inserted_at_version != SOURCE_INSERTED_AT_VERSION
        ):
            raise ValueError(f"unsupported source_inserted_at_version: {self.source_inserted_at_version!r}")
        object.__setattr__(self, "inserted_at", _normalize_inserted_at(self.inserted_at))
        object.__setattr__(self, "recorded_at", _normalize_utc_datetime(self.recorded_at, "recorded_at"))

    @property
    def key(self) -> SourceReceiptKey:
        return SourceReceiptKey(
            team_id=self.team_id,
            target_generation=self.target_generation,
            source_id=self.source_id,
            copy_id=self.copy_id,
        )


@frozen
class SourceReceiptRecord:
    receipt: SourceReceipt
    event_uuid: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.receipt, SourceReceipt):
            raise TypeError("receipt must be a SourceReceipt")
        object.__setattr__(self, "event_uuid", _normalize_event_uuid(self.event_uuid))


class SourceReceiptLookupStatus(StrEnum):
    MATCHED = "matched"
    MISSING = "missing"
    CONFLICTING = "conflicting"


@frozen
class SourceReceiptLookupResult:
    key: SourceReceiptKey
    status: SourceReceiptLookupStatus
    record: SourceReceiptRecord | None = None
    conflicting_records: tuple[SourceReceiptRecord, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.key, SourceReceiptKey):
            raise TypeError("key must be a SourceReceiptKey")
        if not isinstance(self.status, SourceReceiptLookupStatus):
            raise TypeError("status must be a SourceReceiptLookupStatus")
        if self.status is SourceReceiptLookupStatus.MATCHED:
            if self.record is None or self.conflicting_records:
                raise ValueError("a matched result requires exactly one record")
        elif self.status is SourceReceiptLookupStatus.MISSING:
            if self.record is not None or self.conflicting_records:
                raise ValueError("a missing result cannot carry records")
        elif self.record is not None or len(self.conflicting_records) < 2:
            raise ValueError("a conflicting result requires at least two records")

    @property
    def receipt(self) -> SourceReceipt | None:
        return self.record.receipt if self.record is not None else None

    @property
    def event_uuid(self) -> UUID | None:
        return self.record.event_uuid if self.record is not None else None

    @property
    def is_matched(self) -> bool:
        return self.status is SourceReceiptLookupStatus.MATCHED

    @property
    def is_missing(self) -> bool:
        return self.status is SourceReceiptLookupStatus.MISSING

    @property
    def is_conflicting(self) -> bool:
        return self.status is SourceReceiptLookupStatus.CONFLICTING


class SourceReceiptSink(Protocol):
    def record_source_receipts(self, records: Sequence[SourceReceiptRecord]) -> None: ...


def _lookup_placeholders(keys: Sequence[SourceReceiptKey]) -> tuple[str, dict[str, object]]:
    params: dict[str, object] = {}
    tuples: list[str] = []
    for index, key in enumerate(keys):
        params[f"team_id_{index}"] = key.team_id
        params[f"source_id_{index}"] = key.source_id
        params[f"copy_id_{index}"] = key.copy_id
        tuples.append(f"(%(team_id_{index})s, %(source_id_{index})s, %(copy_id_{index})s)")
    return ", ".join(tuples), params


def lookup_source_receipts(
    *,
    target_generation: str,
    target_table: str,
    keys: Sequence[SourceReceiptKey],
    max_batch_size: int = MAX_SOURCE_RECEIPT_LOOKUP_BATCH,
) -> dict[SourceReceiptKey, SourceReceiptLookupResult]:
    from django.conf import settings

    from posthog.clickhouse.client import sync_execute
    from posthog.clickhouse.workload import Workload

    _validate_opaque(target_generation, "target_generation")
    _validate_opaque(target_table, "target_table")
    if isinstance(max_batch_size, bool) or not isinstance(max_batch_size, int) or max_batch_size <= 0:
        raise ValueError("max_batch_size must be a positive integer")

    unique_keys = list(dict.fromkeys(keys))
    if len(unique_keys) > max_batch_size:
        raise ValueError(f"at most {max_batch_size} receipt keys can be looked up at once")
    for key in unique_keys:
        if not isinstance(key, SourceReceiptKey):
            raise TypeError("keys must contain SourceReceiptKey values")
        if key.target_generation != target_generation:
            raise ValueError("all keys must belong to the requested target_generation")
    if not unique_keys:
        return {}

    tuple_placeholders, params = _lookup_placeholders(unique_keys)
    params["target_table"] = target_table
    params["target_generation"] = target_generation
    database = settings.CLICKHOUSE_DATABASE
    query = f"""
        SELECT team_id, target_generation, source_id, copy_id, event_uuid, inserted_at, captured_at,
               _source_inserted_at_version
        FROM {database}.{EVENT_SOURCE_RECEIPTS_TABLE}
        WHERE target_table = %(target_table)s
          AND target_generation = %(target_generation)s
          AND (team_id, source_id, copy_id) IN ({tuple_placeholders})
    """
    rows = sync_execute(query, params, workload=Workload.OFFLINE)

    records_by_key: dict[SourceReceiptKey, dict[tuple[object, ...], SourceReceiptRecord]] = {
        key: {} for key in unique_keys
    }
    for team_id, stored_generation, source_id, copy_id, event_uuid, inserted_at, recorded_at, version in rows:
        if stored_generation != target_generation:
            raise ValueError("receipt target_generation does not match the lookup")
        key = SourceReceiptKey(
            team_id=team_id,
            target_generation=stored_generation,
            source_id=source_id,
            copy_id=copy_id,
        )
        if key not in records_by_key:
            continue
        receipt = SourceReceipt(
            team_id=team_id,
            target_generation=stored_generation,
            source_id=source_id,
            copy_id=copy_id,
            inserted_at=inserted_at,
            recorded_at=recorded_at,
            source_inserted_at_version=version,
        )
        record = SourceReceiptRecord(receipt=receipt, event_uuid=event_uuid)
        identity = (record.receipt.inserted_at, record.receipt.source_inserted_at_version, record.event_uuid)
        existing = records_by_key[key].get(identity)
        if existing is None or record.receipt.recorded_at < existing.receipt.recorded_at:
            records_by_key[key][identity] = record

    results: dict[SourceReceiptKey, SourceReceiptLookupResult] = {}
    for key in unique_keys:
        unique_records = list(records_by_key[key].values())
        if not unique_records:
            results[key] = SourceReceiptLookupResult(key=key, status=SourceReceiptLookupStatus.MISSING)
        elif len(unique_records) == 1:
            results[key] = SourceReceiptLookupResult(
                key=key,
                status=SourceReceiptLookupStatus.MATCHED,
                record=unique_records[0],
            )
        else:
            conflicting_records = tuple(
                sorted(
                    unique_records,
                    key=lambda record: (
                        str(record.event_uuid),
                        record.receipt.inserted_at.isoformat() if record.receipt.inserted_at is not None else "",
                        record.receipt.source_inserted_at_version,
                        record.receipt.recorded_at.isoformat(),
                    ),
                )
            )
            results[key] = SourceReceiptLookupResult(
                key=key,
                status=SourceReceiptLookupStatus.CONFLICTING,
                conflicting_records=conflicting_records,
            )
    return results


def deliver_source_receipts(
    sink: SourceReceiptSink,
    *,
    target_generation: str,
    target_table: str,
    keys: Sequence[SourceReceiptKey],
) -> dict[SourceReceiptKey, SourceReceiptLookupResult]:
    results = lookup_source_receipts(
        target_generation=target_generation,
        target_table=target_table,
        keys=keys,
    )
    matched_records = [
        result.record
        for result in results.values()
        if result.status is SourceReceiptLookupStatus.MATCHED and result.record is not None
    ]
    if matched_records:
        sink.record_source_receipts(matched_records)
    return results


def resolve_target_generation(target_table: str) -> str:
    _validate_opaque(target_table, "target_table")
    try:
        return EVENT_SOURCE_RECEIPT_TARGET_GENERATIONS[target_table]
    except KeyError as error:
        raise ValueError(f"target table {target_table!r} has no source receipt generation") from error


def erase_source_receipts(
    *,
    team_id: int,
    target_generation: str,
    target_table: str | None = None,
    event_uuids: Sequence[UUID | str] | None = None,
) -> None:
    from django.conf import settings

    from posthog.clickhouse.client import sync_execute
    from posthog.clickhouse.cluster import ON_CLUSTER_CLAUSE
    from posthog.clickhouse.workload import Workload

    _validate_team_id(team_id)
    _validate_opaque(target_generation, "target_generation")
    if target_table is not None:
        _validate_opaque(target_table, "target_table")
    normalized_uuids: list[str] | None = None
    if event_uuids is not None:
        normalized_uuids = [str(_normalize_event_uuid(event_uuid)) for event_uuid in event_uuids]
        if not normalized_uuids:
            return

    params: dict[str, object] = {"team_id": team_id, "target_generation": target_generation}
    conditions = ["team_id = %(team_id)s", "target_generation = %(target_generation)s"]
    if target_table is not None:
        params["target_table"] = target_table
        conditions.append("target_table = %(target_table)s")
    if normalized_uuids is not None:
        params["event_uuids"] = normalized_uuids
        conditions.append("event_uuid IN %(event_uuids)s")
    database = settings.CLICKHOUSE_DATABASE
    query = f"""
        DELETE FROM {database}.{SHARDED_EVENT_SOURCE_RECEIPTS_TABLE}
        {ON_CLUSTER_CLAUSE()}
        WHERE {" AND ".join(conditions)}
    """
    sync_execute(query, params, workload=Workload.OFFLINE)
