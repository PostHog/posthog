"""pgoutput binary protocol decoder.

Parses the binary messages produced by PostgreSQL's pgoutput logical decoding
plugin, as returned by pg_logical_slot_peek_binary_changes(). Converts them
into database-agnostic ChangeEvent objects.

References:
- https://www.postgresql.org/docs/current/protocol-logicalrep-message-formats.html
- https://www.postgresql.org/docs/current/protocol-message-types.html

Message types handled:
  B (Begin)    - Start of a transaction
  C (Commit)   - End of a transaction; yields its buffered or spilled events
  R (Relation) - Schema metadata for a relation (table)
  I (Insert)   - New row
  U (Update)   - Updated row
  D (Delete)   - Deleted row
  T (Truncate) - Table truncated (logged as warning)
"""

from __future__ import annotations

import json
import time
import shutil
import struct
import logging
import tempfile
import threading
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import (
    dataclass,
    field,
    replace as dataclass_replace,
)
from datetime import UTC, datetime
from typing import IO, Any

import orjson
import pyarrow as pa

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.cdc.errors import CDCTransactionTooLargeError
from products.warehouse_sources.backend.temporal.data_imports.cdc.types import ChangeEvent
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.position import PgLSN

logger = logging.getLogger(__name__)

# A transaction's position is its COMMIT end LSN, which pgoutput sends only after the last change,
# so every change of a transaction is held until then. The decoder keeps up to this many changes in
# memory and writes each full chunk to a local temporary file. A bulk INSERT, UPDATE or DELETE then
# costs worker disk, not worker memory, and COMMIT streams the chunks back one at a time.
TX_SPILL_CHUNK_EVENTS = 50_000
# Both bound the temporary file on the worker's local disk: the byte cap covers wide rows, which
# fill the disk long before the change count trips. The orchestration layer classifies
# CDCTransactionTooLargeError as a non-retryable failure.
MAX_TX_BUFFER_EVENTS = 50_000_000
MAX_TX_SPILL_BYTES = 64 * 1024**3
# A transaction must finish inside one capture attempt, which a timeout would retry from the start
# forever, so decoding one that runs past this fails it as too large instead.
MAX_TX_DECODE_SECONDS = 60 * 60
# Every capture on a worker spills to the same scratch volume, which other warehouse activities also
# use. Open spill files together stay under this share of the volume, so concurrent large
# transactions cannot fill it.
WORKER_SPILL_BUDGET_FRACTION = 0.5


class CDCSpillBudgetExhaustedError(Exception):
    """Other transactions on this worker hold the shared spill budget.

    Retryable: the space frees when those transactions commit or fail.
    """


class _WorkerSpillBudget:
    """Bytes held by open spill files across every decoder in this worker process."""

    def __init__(self, limit: int | None = None) -> None:
        self._lock = threading.Lock()
        self._limit = limit
        self._used = 0

    @property
    def limit(self) -> int:
        if self._limit is None:
            self._limit = int(shutil.disk_usage(tempfile.gettempdir()).total * WORKER_SPILL_BUDGET_FRACTION)
        return self._limit

    def reserve(self, size: int) -> bool:
        limit = self.limit
        with self._lock:
            if self._used + size > limit:
                return False
            self._used += size
            return True

    def release(self, size: int) -> None:
        with self._lock:
            self._used -= size


_worker_spill_budget = _WorkerSpillBudget()


class _SpillFile:
    """A transaction's spill file and its share of the worker budget, released together on close."""

    def __init__(self, budget: _WorkerSpillBudget) -> None:
        self.file: IO[bytes] = tempfile.TemporaryFile()
        self.bytes = 0
        self._budget = budget

    def write(self, line: bytes) -> bool:
        if not self._budget.reserve(len(line)):
            return False
        # Counted before the write, so close() releases the reservation even when the write fails.
        self.bytes += len(line)
        self.file.write(line)
        return True

    def close(self) -> None:
        self.file.close()
        self._budget.release(self.bytes)
        self.bytes = 0


# PostgreSQL epoch: 2000-01-01 00:00:00 UTC
# Timestamps in pgoutput are microseconds since this epoch
PG_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
PG_EPOCH_OFFSET_US = int(PG_EPOCH.timestamp() * 1_000_000)

# Common Postgres type OIDs for basic type casting
_OID_BOOL = 16
_OID_INT2 = 21
_OID_INT4 = 23
_OID_INT8 = 20
_OID_FLOAT4 = 700
_OID_FLOAT8 = 701
_OID_TEXT = 25
_OID_VARCHAR = 1043
_OID_NUMERIC = 1700
_OID_JSON = 114
_OID_JSONB = 3802
_OID_BYTEA = 17
_OID_BPCHAR = 1042
_OID_UUID = 2950
# Array type OID -> element type OID, for the arrays a snapshot writes as a JSON list.
_ARRAY_ELEMENT_OIDS = {
    1000: _OID_BOOL,
    1005: _OID_INT2,
    1007: _OID_INT4,
    1016: _OID_INT8,
    1021: _OID_FLOAT4,
    1022: _OID_FLOAT8,
    1009: _OID_TEXT,
    1015: _OID_VARCHAR,
    1014: _OID_BPCHAR,
    2951: _OID_UUID,
}


@dataclass
class RelationColumn:
    """A single column within a Relation message."""

    flags: int  # 1 = part of the key
    name: str
    type_oid: int
    type_modifier: int


_REPLICA_IDENTITY_FULL = ord("f")


@frozen
class Relation:
    """Cached relation (table) metadata from an R message."""

    relation_id: int
    schema_name: str
    table_name: str
    # pg_class.relreplident sent as one character: d=default, n=nothing, f=full, i=index.
    replica_identity: int
    columns: list[RelationColumn] = field(default_factory=list)
    # Arrow type per column, derived once from the column OIDs. Stamped onto every
    # ChangeEvent so the batcher types all-null micro-batches consistently.
    column_arrow_types: dict[str, pa.DataType] = field(default_factory=dict)

    @property
    def qualified_name(self) -> str:
        """`schema.table` — matches the qualified `ExternalDataSchema.name` the CDC
        extraction activity keys on. Emitting the bare table name silently dropped
        every change for qualified (multi-schema-era) schemas."""
        return f"{self.schema_name}.{self.table_name}"


class PgOutputDecoder:
    """Stateful decoder for pgoutput binary messages.

    Maintains a relation cache (updated by R messages) and a transaction
    buffer (events collected between B and C messages, spilled to a temporary
    file past TX_SPILL_CHUNK_EVENTS). Events are only yielded when a Commit
    message is received, because only the Commit carries their position.

    Usage:
        decoder = PgOutputDecoder()
        for lsn_str, xid, data in rows_from_peek:
            events = decoder.decode_message(data, lsn_str)
            for event in events:
                process(event)
    """

    def __init__(self) -> None:
        self._relations: dict[int, Relation] = {}
        self._tx_buffer: list[ChangeEvent] = []
        self._tx_spill: _SpillFile | None = None
        self._tx_started_at = 0.0
        # The spill a committed transaction is still replaying from, so close() can release it.
        self._replay_spill: _SpillFile | None = None
        # Column types are shared per relation, so a spilled line stores an index into this list.
        self._tx_spill_types: list[Mapping[str, pa.DataType] | None] = []
        self._tx_event_count = 0
        self._tx_timestamp: datetime | None = None
        self._truncated_tables: list[str] = []
        # Truncates of the open transaction. They become visible only once its changes are consumed,
        # so a caller that handles truncates mid-transaction never purges ahead of the changes before
        # them.
        self._tx_truncated_tables: list[str] = []
        # Per qualified table name, the key columns whose old values an update reports. Under REPLICA
        # IDENTITY FULL the old row holds every column, and keeping the rest would grow every spilled
        # transaction for values nothing reads.
        self._key_change_columns: dict[str, frozenset[str]] = {}
        self._last_commit_end_lsn: str | None = None

    def decode_message(self, data: bytes, lsn: str) -> Iterable[ChangeEvent]:
        """Decode a single pgoutput binary message.

        Returns the transaction's ChangeEvents on a Commit message and nothing otherwise. Consume
        the result before decoding the next message: a spilled transaction is read back lazily.
        """
        if not data:
            return []

        msg_type = chr(data[0])
        payload = data[1:]

        if msg_type == "B":
            self._handle_begin(payload)
        elif msg_type == "C":
            return self._handle_commit(payload)
        elif msg_type == "R":
            self._handle_relation(payload)
        elif msg_type == "I":
            self._handle_insert(payload, lsn)
        elif msg_type == "U":
            self._handle_update(payload, lsn)
        elif msg_type == "D":
            self._handle_delete(payload, lsn)
        elif msg_type == "T":
            self._handle_truncate(payload)
        else:
            logger.debug("Ignoring unknown pgoutput message type: %s", msg_type)

        return []

    @property
    def truncated_tables(self) -> list[str]:
        """Tables truncated by a transaction whose changes the caller has consumed. Caller should re-snapshot them."""
        return list(self._truncated_tables)

    def clear_truncated_tables(self) -> None:
        self._truncated_tables.clear()

    @property
    def last_commit_end_lsn(self) -> str | None:
        """End LSN of the most recently committed transaction.

        Set even for truncate-only transactions (which yield no ChangeEvents).
        Use this to advance the slot when no DML events were produced.
        """
        return self._last_commit_end_lsn

    # --- Message handlers ---

    def _handle_begin(self, payload: bytes) -> None:
        """B message: final_lsn(8) + timestamp(8) + xid(4)"""
        timestamp_us = struct.unpack("!q", payload[8:16])[0]
        # xid = struct.unpack("!I", payload[16:20])[0]  # not needed

        self._tx_timestamp = _pg_timestamp_to_datetime(timestamp_us)
        self._reset_transaction()
        self._tx_started_at = time.monotonic()

    def _handle_commit(self, payload: bytes) -> Iterable[ChangeEvent]:
        """C message: flags(1) + commit_lsn(8) + end_lsn(8) + timestamp(8)

        Flushes the transaction buffer. Events are stamped with end_lsn — the
        byte immediately after the commit record — so that confirm_position()
        advances past this transaction, not just to its start.
        """
        # end_lsn starts at byte 9: flags(1) + commit_lsn(8)
        end_lsn = PgLSN.from_bytes(payload[9:17]).serialize()
        self._last_commit_end_lsn = end_lsn
        self._check_decode_time()
        spill, tail, types = self._tx_spill, self._tx_buffer, self._tx_spill_types
        truncated = self._tx_truncated_tables
        self._tx_spill = None
        self._reset_transaction()
        self._tx_timestamp = None
        events: Iterable[ChangeEvent]
        if spill is None:
            events = [dataclass_replace(e, position_serialized=end_lsn) for e in tail]
        else:
            # A caller that abandoned the previous replay would otherwise keep its budget share.
            if self._replay_spill is not None:
                self._replay_spill.close()
            self._replay_spill = spill
            events = _replay_spilled_transaction(spill, types, tail, end_lsn)
        if not truncated:
            return events
        return self._publish_truncates_after(events, truncated)

    def _publish_truncates_after(self, events: Iterable[ChangeEvent], truncated: list[str]) -> Iterator[ChangeEvent]:
        yield from events
        self._truncated_tables.extend(truncated)

    def _check_decode_time(self) -> None:
        if time.monotonic() - self._tx_started_at > MAX_TX_DECODE_SECONDS:
            self._reset_transaction()
            raise CDCTransactionTooLargeError(f"Transaction took more than {MAX_TX_DECODE_SECONDS}s to decode")

    def close(self) -> None:
        """Release a spill file left by a read that failed before its transaction committed or finished replaying."""
        self._reset_transaction()
        if self._replay_spill is not None:
            self._replay_spill.close()
            self._replay_spill = None

    def _reset_transaction(self) -> None:
        if self._tx_spill is not None:
            self._tx_spill.close()
        self._tx_spill = None
        self._tx_spill_types = []
        self._tx_buffer = []
        self._tx_event_count = 0
        self._tx_truncated_tables = []

    def _handle_relation(self, payload: bytes) -> None:
        """R message: relation_id(4) + namespace(str) + name(str) + replica_identity(1) + n_cols(2) + columns"""
        offset = 0

        relation_id = struct.unpack("!I", payload[offset : offset + 4])[0]
        offset += 4

        schema_name, offset = _read_cstring(payload, offset)
        table_name, offset = _read_cstring(payload, offset)

        replica_identity = payload[offset]
        offset += 1

        n_cols = struct.unpack("!H", payload[offset : offset + 2])[0]
        offset += 2

        columns: list[RelationColumn] = []
        for _ in range(n_cols):
            flags = payload[offset]
            offset += 1

            col_name, offset = _read_cstring(payload, offset)

            type_oid = struct.unpack("!I", payload[offset : offset + 4])[0]
            offset += 4

            type_modifier = struct.unpack("!i", payload[offset : offset + 4])[0]
            offset += 4

            columns.append(
                RelationColumn(
                    flags=flags,
                    name=col_name,
                    type_oid=type_oid,
                    type_modifier=type_modifier,
                )
            )

        self._relations[relation_id] = Relation(
            relation_id=relation_id,
            schema_name=schema_name,
            table_name=table_name,
            replica_identity=replica_identity,
            columns=columns,
            column_arrow_types={col.name: _arrow_type_for_oid(col.type_oid) for col in columns},
        )

    def _handle_insert(self, payload: bytes, lsn: str) -> None:
        """I message: relation_id(4) + 'N' + tuple_data"""
        relation_id = struct.unpack("!I", payload[0:4])[0]
        # payload[4] should be ord('N') = 78
        tuple_data = payload[5:]

        relation = self._get_relation(relation_id)
        if relation is None:
            return

        columns, omitted = _decode_tuple(tuple_data, relation)

        self._buffer_event(
            ChangeEvent(
                operation="I",
                table_name=relation.qualified_name,
                position_serialized=lsn,
                change_position_serialized=lsn,
                timestamp=self._tx_timestamp or datetime.now(tz=UTC),
                columns=columns,
                column_types=relation.column_arrow_types,
                omitted_columns=frozenset(omitted),
            )
        )

    def _handle_update(self, payload: bytes, lsn: str) -> None:
        """U message: relation_id(4) + ['K'|'O' + old_tuple] + 'N' + new_tuple

        The old tuple is optional (depends on REPLICA IDENTITY setting).
        """
        relation_id = struct.unpack("!I", payload[0:4])[0]
        offset = 4

        relation = self._get_relation(relation_id)
        if relation is None:
            return

        # Optional old key ('K') / old full row ('O', REPLICA IDENTITY FULL)
        old_columns: dict[str, Any] = {}
        marker = chr(payload[offset])
        if marker in ("K", "O"):
            offset += 1
            old_columns, offset = _skip_tuple(payload, offset, relation)
            if marker == "K":
                # The old key tuple sends every column outside the replica identity as NULL, and
                # those NULLs are not the old values.
                key_names = {col.name for col in relation.columns if col.flags & 1}
                old_columns = {name: value for name, value in old_columns.items() if name in key_names}

        # New tuple starts with 'N'
        if chr(payload[offset]) != "N":
            logger.warning("Expected 'N' marker in Update message, got '%s'", chr(payload[offset]))
            return
        offset += 1

        columns, omitted = _decode_tuple(payload[offset:], relation)

        # An unchanged-TOAST column holds its previous value by definition, so any
        # old-tuple value for it (REPLICA IDENTITY FULL) is the current value.
        for col_name in list(omitted):
            if col_name in old_columns:
                columns[col_name] = old_columns[col_name]
                omitted.discard(col_name)

        key_change_columns = self._key_change_columns.get(relation.qualified_name, frozenset())
        previous_values = {
            name: value
            for name, value in old_columns.items()
            if name in key_change_columns and name in columns and columns[name] != value
        }
        # A key column outside the old tuple has no old value, and capture would fill it with the new
        # value, which builds an old key that never existed. The update then stays an upsert.
        if not key_change_columns.issubset(old_columns):
            previous_values = {}
        self._buffer_event(
            ChangeEvent(
                operation="U",
                table_name=relation.qualified_name,
                position_serialized=lsn,
                change_position_serialized=lsn,
                timestamp=self._tx_timestamp or datetime.now(tz=UTC),
                columns=columns,
                column_types=relation.column_arrow_types,
                omitted_columns=frozenset(omitted),
                previous_values=previous_values or None,
            )
        )

    def _handle_delete(self, payload: bytes, lsn: str) -> None:
        """D message: relation_id(4) + 'K'|'O' + old_tuple

        Delete messages include the old key columns (or full row if
        REPLICA IDENTITY FULL). We decode them so the merge-by-PK
        can match the row.
        """
        relation_id = struct.unpack("!I", payload[0:4])[0]
        offset = 4

        relation = self._get_relation(relation_id)
        if relation is None:
            return

        # marker is 'K' (key columns) or 'O' (old full row)
        # marker = chr(payload[offset])
        offset += 1

        columns, omitted = _decode_tuple(payload[offset:], relation)

        self._buffer_event(
            ChangeEvent(
                operation="D",
                table_name=relation.qualified_name,
                position_serialized=lsn,
                change_position_serialized=lsn,
                timestamp=self._tx_timestamp or datetime.now(tz=UTC),
                columns=columns,
                column_types=relation.column_arrow_types,
                omitted_columns=frozenset(omitted),
            )
        )

    def _handle_truncate(self, payload: bytes) -> None:
        """T message: n_relations(4) + option_flags(1) + relation_ids(4*n)"""
        n_relations = struct.unpack("!I", payload[0:4])[0]
        # option_flags = payload[4]  # 1=CASCADE, 2=RESTART IDENTITY
        offset = 5

        for _ in range(n_relations):
            relation_id = struct.unpack("!I", payload[offset : offset + 4])[0]
            offset += 4
            relation = self._relations.get(relation_id)
            if relation:
                logger.warning(
                    "Received TRUNCATE for table %s.%s — marking for re-snapshot",
                    relation.schema_name,
                    relation.table_name,
                )
                self._tx_truncated_tables.append(relation.qualified_name)

    # --- Helpers ---

    def set_key_change_columns(self, columns_by_table: Mapping[str, Iterable[str]]) -> None:
        self._key_change_columns = {table: frozenset(columns) for table, columns in columns_by_table.items()}

    def get_key_columns(self, table_name: str) -> list[str]:
        """Return the column names forming the replica identity key, or [] if there is no usable one.

        Callers key on `ExternalDataSchema.name`, which is qualified (`schema.table`) for every
        source created through the API, so matching only the bare relation name returned [] for all
        of them and made the caller's key-change detection dead code.
        """
        relation = self._find_relation_by_name(table_name)
        if relation is None:
            return []
        # REPLICA IDENTITY FULL flags every column as part of the key. That names no key:
        # merging on every column makes each row version its own key, so updates accumulate instead
        # of replacing. Checked by identity rather than by "all columns flagged", so a table whose
        # declared PK genuinely covers every column still works.
        if relation.replica_identity == _REPLICA_IDENTITY_FULL:
            return []
        return [col.name for col in relation.columns if col.flags & 1]

    def _find_relation_by_name(self, table_name: str) -> Relation | None:
        """Match `schema.table` first, falling back to the bare table name for schema rows that
        predate qualification. Bare matching alone is also ambiguous once two source schemas expose
        the same table name."""
        bare_match: Relation | None = None
        for relation in self._relations.values():
            if relation.qualified_name == table_name:
                return relation
            if bare_match is None and relation.table_name == table_name:
                bare_match = relation
        return bare_match

    def _get_relation(self, relation_id: int) -> Relation | None:
        relation = self._relations.get(relation_id)
        if relation is None:
            logger.warning("Received event for unknown relation_id %d — missing R message?", relation_id)
        return relation

    def _buffer_event(self, event: ChangeEvent) -> None:
        """Buffer a decoded change until COMMIT, guarding against an unbounded transaction."""
        self._tx_event_count += 1
        if self._tx_event_count > MAX_TX_BUFFER_EVENTS:
            self._reset_transaction()
            raise CDCTransactionTooLargeError(
                f"Transaction buffered more than {MAX_TX_BUFFER_EVENTS} changes before COMMIT"
            )
        self._tx_buffer.append(event)
        if len(self._tx_buffer) >= TX_SPILL_CHUNK_EVENTS:
            self._spill_buffer()

    def _spill_buffer(self) -> None:
        """Append the in-memory chunk to the spill file as JSON lines, one change per line.

        Decoded values are only bool, int, float, str or None, so JSON round-trips them exactly.
        """
        self._check_decode_time()
        # A transaction larger than the whole worker budget can never fit, so it fails as too large
        # instead of retrying forever.
        spill_cap = min(MAX_TX_SPILL_BYTES, _worker_spill_budget.limit)
        if self._tx_spill is None:
            self._tx_spill = _SpillFile(_worker_spill_budget)
        type_index = {id(types): i for i, types in enumerate(self._tx_spill_types)}
        for event in self._tx_buffer:
            key = id(event.column_types)
            if key not in type_index:
                type_index[key] = len(self._tx_spill_types)
                self._tx_spill_types.append(event.column_types)
            line = (
                json.dumps(
                    [
                        event.operation,
                        event.table_name,
                        event.timestamp.isoformat(),
                        event.columns,
                        sorted(event.omitted_columns),
                        type_index[key],
                        event.previous_values,
                        event.change_position_serialized,
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
                + b"\n"
            )
            if self._tx_spill.bytes + len(line) > spill_cap:
                self._reset_transaction()
                raise CDCTransactionTooLargeError(f"Transaction spilled more than {spill_cap} bytes before COMMIT")
            if not self._tx_spill.write(line):
                self._reset_transaction()
                raise CDCSpillBudgetExhaustedError(
                    f"Worker spill budget of {_worker_spill_budget.limit} bytes is in use by other transactions"
                )
        self._tx_buffer = []


def _replay_spilled_transaction(
    spill: _SpillFile, types: list[Mapping[str, pa.DataType] | None], tail: list[ChangeEvent], end_lsn: str
) -> Iterator[ChangeEvent]:
    """Yield a spilled transaction in WAL order, one change at a time: the file, then the in-memory tail."""
    try:
        spill.file.seek(0)
        for line in spill.file:
            operation, table_name, timestamp, columns, omitted, type_index, previous_values, change_position = (
                json.loads(line)
            )
            yield ChangeEvent(
                operation=operation,
                table_name=table_name,
                position_serialized=end_lsn,
                timestamp=datetime.fromisoformat(timestamp),
                columns=columns,
                column_types=types[type_index],
                omitted_columns=frozenset(omitted),
                previous_values=previous_values,
                change_position_serialized=change_position,
            )
        for event in tail:
            yield dataclass_replace(event, position_serialized=end_lsn)
    finally:
        spill.close()


def _read_cstring(data: bytes, offset: int) -> tuple[str, int]:
    """Read a null-terminated C string from data starting at offset."""
    end = data.index(0, offset)
    return data[offset:end].decode("utf-8"), end + 1


def _decode_tuple(data: bytes, relation: Relation) -> tuple[dict[str, Any], set[str]]:
    """Decode a pgoutput tuple into (column_name → Python value, unchanged-TOAST column names).

    Tuple format: n_cols(2) + for each column: type_byte + [data]
      - 'n': NULL
      - 'u': unchanged TOAST value — not sent; the column still holds its previous
        value, so it must be tracked separately from NULL or the pipeline would
        overwrite the real value with NULL downstream
      - 't': text value → int32 length + UTF-8 bytes
    """
    offset = 0
    n_cols = struct.unpack("!H", data[offset : offset + 2])[0]
    offset += 2

    columns: dict[str, Any] = {}
    omitted: set[str] = set()

    for i in range(n_cols):
        if i >= len(relation.columns):
            break

        col_meta = relation.columns[i]
        col_type = chr(data[offset])
        offset += 1

        if col_type == "n":
            columns[col_meta.name] = None
        elif col_type == "u":
            omitted.add(col_meta.name)
        elif col_type == "t":
            length = struct.unpack("!I", data[offset : offset + 4])[0]
            offset += 4
            text_value = data[offset : offset + length].decode("utf-8")
            offset += length
            columns[col_meta.name] = _cast_text_value(
                text_value, col_meta.type_oid, snapshot_format=not col_meta.flags & 1
            )
        else:
            logger.warning("Unknown tuple column type '%s' for column %s", col_type, col_meta.name)

    return columns, omitted


def _skip_tuple(data: bytes, offset: int, relation: Relation) -> tuple[dict[str, Any], int]:
    """Skip over a tuple in the payload, returning the new offset.

    Also decodes and returns the tuple data (useful for old key in updates).
    """
    n_cols = struct.unpack("!H", data[offset : offset + 2])[0]
    start = offset
    offset += 2

    for _ in range(n_cols):
        col_type = chr(data[offset])
        offset += 1

        if col_type == "n":
            pass
        elif col_type == "u":
            pass
        elif col_type == "t":
            length = struct.unpack("!I", data[offset : offset + 4])[0]
            offset += 4 + length

    # Decode the tuple we just skipped for return value
    columns, _ = _decode_tuple(data[start:offset], relation)
    return columns, offset


def _arrow_type_for_oid(type_oid: int) -> pa.DataType:
    """Arrow type matching the Python value ``_cast_text_value`` produces for this OID.

    Must stay in lockstep with ``_cast_text_value``: bool→bool_, integers→int64,
    floats→float64, everything else (numeric, json, text, …) stays string. Used to
    type a column the same way in every micro-batch, so an all-null flush is not
    inferred as string and then rejected when merged with a concrete int64 flush.
    """
    if type_oid == _OID_BOOL:
        return pa.bool_()
    elif type_oid in (_OID_INT2, _OID_INT4, _OID_INT8):
        return pa.int64()
    elif type_oid in (_OID_FLOAT4, _OID_FLOAT8):
        return pa.float64()
    else:
        return pa.string()


def _cast_text_value(text: str, type_oid: int, snapshot_format: bool = True) -> Any:
    """Cast a pgoutput text-format value to a Python type based on OID.

    pgoutput always sends values in text format. We cast common types
    to their Python equivalents. Unknown types are left as strings.
    """
    if type_oid == _OID_BOOL:
        return text == "t"
    elif type_oid in (_OID_INT2, _OID_INT4, _OID_INT8):
        return int(text)
    elif type_oid in (_OID_FLOAT4, _OID_FLOAT8):
        return float(text)
    elif type_oid == _OID_NUMERIC:
        # Keep as string to preserve precision (Decimal-like)
        return text
    elif type_oid in (_OID_JSON, _OID_JSONB):
        # Keep as string — let downstream handle JSON parsing
        return text
    elif not snapshot_format:
        # A key column keeps the wire format: the table's stored keys were written in it, and a merge compares
        # keys exactly.
        return text
    elif type_oid == _OID_BYTEA and text.startswith("\\x"):
        # A snapshot writes binary as lowercase hex without the prefix.
        return text[2:]
    elif (element_oid := _ARRAY_ELEMENT_OIDS.get(type_oid)) is not None:
        # A snapshot writes an array with orjson, which writes NaN and Infinity as null.
        return orjson.dumps(_parse_array(text, element_oid)).decode()
    else:
        return text


def _parse_array(text: str, element_oid: int) -> list[Any]:
    """A Postgres array literal such as ``{a,"b c",NULL}`` or ``{{1,2},{3,4}}`` as nested Python lists."""
    if text.startswith("["):
        # Lower bounds other than 1 come as a ``[0:1]=`` prefix.
        text = text[text.index("=") + 1 :]
    position = 0

    def parse_level() -> list[Any]:
        nonlocal position
        position += 1
        items: list[Any] = []
        if text[position] == "}":
            position += 1
            return items
        while True:
            if text[position] == "{":
                items.append(parse_level())
            elif text[position] == '"':
                position += 1
                parts = []
                # Search for the closing quote again only once an escape has moved past it, so a run of
                # escapes stays linear.
                quote = text.index('"', position)
                while True:
                    backslash = text.find("\\", position, quote)
                    if backslash == -1:
                        parts.append(text[position:quote])
                        position = quote + 1
                        break
                    parts.append(text[position:backslash])
                    parts.append(text[backslash + 1])
                    position = backslash + 2
                    if position > quote:
                        quote = text.index('"', position)
                items.append(_cast_text_value("".join(parts), element_oid))
            else:
                end = position
                while text[end] not in ",}":
                    end += 1
                raw = text[position:end]
                position = end
                items.append(None if raw == "NULL" else _cast_text_value(raw, element_oid))
            if text[position] == "}":
                position += 1
                return items
            position += 1

    return parse_level()


def _pg_timestamp_to_datetime(us_since_pg_epoch: int) -> datetime:
    """Convert microseconds since PostgreSQL epoch (2000-01-01) to a datetime."""
    unix_us = us_since_pg_epoch + PG_EPOCH_OFFSET_US
    return datetime.fromtimestamp(unix_us / 1_000_000, tz=UTC)
