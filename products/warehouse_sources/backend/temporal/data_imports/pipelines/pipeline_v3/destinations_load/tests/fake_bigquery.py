"""An in-memory stand-in for `bigquery.Client`, holding rows rather than recording calls.

The writer's guarantees are about what the destination table ends up holding after a batch is
re-applied or a finished run is replayed, so a test that only counted calls would not see them.
This fake keeps rows and labels per table and applies the writer's load, copy, delete, merge and
drop-column statements to them, which lets a test assert the table's contents.

It also refuses a `MERGE` whose source matches one target row twice, whose source holds a column
the target does not have, or whose source holds a column as a different type than the target, and
refuses an append load job that sends an existing column as a different type, the way BigQuery
does, so those batches fail here too rather than passing quietly.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import IO, Any

import pyarrow as pa
import pyarrow.parquet as pq
from google.api_core.exceptions import BadRequest, NotFound
from google.cloud import bigquery

Row = dict[str, Any]

_MERGE_TABLES = re.compile(r"MERGE\s+`([^`]+)`\s+T\s+USING\s+`([^`]+)`\s+S\s+ON\s+(.*?)\s+WHEN\s", re.IGNORECASE)
# Read out of the ON clause alone: the UPDATE SET clause has the same `T.x = S.x` shape, and
# taking its columns as keys would make every row look unmatched.
_MERGE_KEYS = re.compile(r"T\.`([^`]+)`\s*=\s*S\.`([^`]+)`")
_DELETE = re.compile(r"DELETE FROM\s+`([^`]+)`\s+WHERE\s+`([^`]+)`\s*=\s*(-?\d+)", re.IGNORECASE)
_DROP_COLUMN = re.compile(
    r"ALTER TABLE\s+`([^`]+)`\s+DROP COLUMN IF EXISTS\s+`([^`]+)`",
    re.IGNORECASE,
)
_ADD_COLUMN = re.compile(r"ALTER TABLE\s+`([^`]+)`\s+(ADD COLUMN IF NOT EXISTS.*)", re.IGNORECASE)
_ADD_COLUMN_CLAUSE = re.compile(r"ADD COLUMN IF NOT EXISTS\s+`([^`]+)`\s+(\w+)", re.IGNORECASE)
_ALTER_COLUMN_TYPE = re.compile(
    r"ALTER TABLE\s+`([^`]+)`\s+ALTER COLUMN\s+`([^`]+)`\s+SET DATA TYPE\s+(\w+)", re.IGNORECASE
)


# NUMERIC's own range: scale 9, 29 integer digits. A decimal column outside it needs BIGNUMERIC
# in the job's `decimal_target_types`, the way real BigQuery's autodetect does.
_NUMERIC_MAX_SCALE = 9
_NUMERIC_MAX_PRECISION = 38


def _autodetected_type(arrow_type: pa.DataType, decimal_target_types: frozenset[str]) -> str:
    # Keyed on width-independent Arrow type families, in the legacy names `SchemaField` reports,
    # the way real BigQuery's autodetect does: a parquet int32 column autodetects as INTEGER
    # exactly like an int64 one.
    if pa.types.is_decimal(arrow_type):
        if arrow_type.scale <= _NUMERIC_MAX_SCALE and arrow_type.precision <= _NUMERIC_MAX_PRECISION:
            return "NUMERIC"
        if "BIGNUMERIC" in decimal_target_types:
            return "BIGNUMERIC"
        raise BadRequest(
            "Error while reading data, error message: The value for column is out of valid NUMERIC range: "
            f"Value will lose precision after scaling down to NUMERIC type; scale: {arrow_type.scale}. Consider "
            "specifying decimal target types to allow a larger range of values."
        )
    if pa.types.is_integer(arrow_type):
        return "INTEGER"
    if pa.types.is_floating(arrow_type):
        return "FLOAT"
    if pa.types.is_boolean(arrow_type):
        return "BOOLEAN"
    return "STRING"


# `get_table` reports a column's type using the legacy names regardless of which standard SQL
# name the DDL that created it used, so a column added as INT64 still comes back as INTEGER.
_REPORTED_TYPE = {"INT64": "INTEGER", "FLOAT64": "FLOAT", "BOOL": "BOOLEAN"}

# INTEGER and BOOLEAN are valid GoogleSQL DDL aliases for INT64 and BOOL, but FLOAT64 has no
# "FLOAT" alias, so real BigQuery rejects an `ADD COLUMN` naming it with "Type not found: FLOAT".
_DDL_TYPES_WITHOUT_ALIAS = {"FLOAT"}


class MergeMultiMatchError(RuntimeError):
    """BigQuery's "UPDATE/MERGE must match at most one source row for each target row"."""


class FakeTable:
    def __init__(self, types: dict[str, str]) -> None:
        self.types = dict(types)
        self.rows: list[Row] = []
        self.labels: dict[str, str] = {}

    @property
    def columns(self) -> list[str]:
        return list(self.types)

    @property
    def schema(self) -> list[bigquery.SchemaField]:
        return [bigquery.SchemaField(name, field_type) for name, field_type in self.types.items()]

    def add_columns(self, types: dict[str, str]) -> None:
        for column, field_type in types.items():
            if column not in self.types:
                self.types[column] = field_type
                for row in self.rows:
                    row.setdefault(column, None)


class _Job:
    def __init__(self, job_id: str, output_rows: int | None = None) -> None:
        self.job_id = job_id
        self.output_rows = output_rows

    def done(self, *, retry: object) -> bool:
        return True

    def exception(self) -> None:
        return None

    def result(self, *, max_results: int, job_retry: object) -> None:
        return None


class FakeBigQueryClient:
    project = "proj"

    def __init__(self) -> None:
        self.tables: dict[str, FakeTable] = {}
        self.datasets: set[str] = set()
        self.uploaded_bytes: list[int] = []

    # --- what the writer calls -----------------------------------------------------------

    def create_dataset(self, name: str, exists_ok: bool = False) -> None:
        self.datasets.add(name)

    def close(self) -> None:
        pass

    def _get_stored_table(self, ref: str | bigquery.Table) -> FakeTable:
        name = _ref_of(ref)
        if name not in self.tables:
            raise NotFound(f"Not found: Table {name}")
        return self.tables[name]

    def get_table(self, ref: str | bigquery.Table) -> bigquery.Table:
        stored = self._get_stored_table(ref)
        table = bigquery.Table(_ref_of(ref), schema=stored.schema)
        table.labels = dict(stored.labels)
        return bigquery.Table.from_api_repr({**table.to_api_repr(), "location": "europe-west1"})

    def create_table(self, table: bigquery.Table, exists_ok: bool = False) -> bigquery.Table:
        name = _ref_of(table)
        if name in self.tables and not exists_ok:
            raise ValueError(f"Already Exists: Table {name}")
        created = FakeTable({field.name: field.field_type for field in table.schema})
        created.labels = dict(table.labels)
        self.tables.setdefault(name, created)
        return self.get_table(name)

    def update_table(self, table: bigquery.Table, fields: list[str]) -> bigquery.Table:
        if "labels" in fields:
            self._get_stored_table(table).labels = dict(table.labels)
        return table

    def delete_table(self, ref: str, not_found_ok: bool = False) -> None:
        name = _ref_of(ref)
        if name not in self.tables and not not_found_ok:
            raise NotFound(f"Not found: Table {name}")
        self.tables.pop(name, None)

    def load_table_from_file(
        self,
        buffer: IO[bytes],
        ref: str | bigquery.Table,
        job_config: bigquery.LoadJobConfig,
        *,
        rewind: bool = False,
        job_id: str = "load",
        location: str | None = None,
    ) -> _Job:
        if job_config.create_disposition == bigquery.CreateDisposition.CREATE_NEVER:
            self._get_stored_table(ref)
        if rewind:
            buffer.seek(0)
        payload = buffer.read()
        self.uploaded_bytes.append(len(payload))
        data = pq.read_table(pa.BufferReader(payload))
        rows = data.to_pylist()
        decimal_target_types = job_config.decimal_target_types or frozenset({"NUMERIC"})
        types = {field.name: _autodetected_type(field.type, decimal_target_types) for field in data.schema}
        name = _ref_of(ref)

        if job_config.write_disposition == bigquery.WriteDisposition.WRITE_TRUNCATE or name not in self.tables:
            self.tables[name] = FakeTable(types)
        else:
            existing = self.tables[name]
            for column, field_type in types.items():
                if column in existing.types and existing.types[column] != field_type:
                    raise BadRequest(
                        f"Provided Schema does not match Table {name}. Field {column} has changed type "
                        f"from {existing.types[column]} to {field_type}"
                    )
            existing.add_columns(types)

        table = self.tables[name]
        for row in rows:
            table.rows.append({column: row.get(column) for column in table.columns})
        return _Job(job_id, output_rows=len(rows))

    def copy_table(
        self,
        source: str,
        destination: str,
        job_config: bigquery.CopyJobConfig,
        *,
        job_id: str,
        retry: object,
        location: str | None = None,
    ) -> _Job:
        origin = self._get_stored_table(source)
        name = _ref_of(destination)
        # WRITE_TRUNCATE replaces the destination's data and schema but leaves its own labels
        # alone, which is what lets the writer read its marker back after publishing.
        labels = self.tables[name].labels if name in self.tables else {}
        copied = FakeTable(origin.types)
        copied.rows = [dict(row) for row in origin.rows]
        copied.labels = dict(labels)
        self.tables[name] = copied
        return _Job(job_id)

    def query(
        self,
        statement: str,
        *,
        job_config: bigquery.QueryJobConfig | None = None,
        job_id: str = "query",
        location: str | None = None,
        retry: object = None,
        job_retry: object = None,
    ) -> _Job:
        if statement.startswith("DELETE FROM ") and job_config is not None:
            (parameter,) = job_config.query_parameters
            statement = statement.replace(f"@{parameter.name}", str(int(parameter.value)))

        for handler in (self._delete, self._drop_column, self._add_column, self._alter_column_type, self._merge):
            if handler(statement):
                return _Job(job_id)
        raise AssertionError(f"FakeBigQueryClient cannot run: {statement}")

    # --- statement handling ---------------------------------------------------------------

    def _delete(self, statement: str) -> bool:
        match = _DELETE.search(statement)
        if not match:
            return False
        table, column, value = match.group(1), match.group(2), int(match.group(3))
        target = self._get_stored_table(table)
        if column not in target.columns:
            raise BadRequest(f"Unrecognized name: {column}")
        target.rows = [row for row in target.rows if row.get(column) != value]
        return True

    def _drop_column(self, statement: str) -> bool:
        match = _DROP_COLUMN.search(statement)
        if not match:
            return False
        table, column = match.group(1), match.group(2)
        target = self._get_stored_table(table)
        if column in target.columns:
            del target.types[column]
            for row in target.rows:
                row.pop(column, None)
        return True

    def _add_column(self, statement: str) -> bool:
        match = _ADD_COLUMN.search(statement)
        if not match:
            return False
        table = self._get_stored_table(match.group(1))
        additions: dict[str, str] = {}
        for name, field_type in _ADD_COLUMN_CLAUSE.findall(match.group(2)):
            if field_type in _DDL_TYPES_WITHOUT_ALIAS:
                raise BadRequest(f"Type not found: {field_type}")
            additions[name] = _REPORTED_TYPE.get(field_type, field_type)
        table.add_columns(additions)
        return True

    def _alter_column_type(self, statement: str) -> bool:
        match = _ALTER_COLUMN_TYPE.search(statement)
        if not match:
            return False
        table = self._get_stored_table(match.group(1))
        column, field_type = match.group(2), match.group(3)
        table.types[column] = _REPORTED_TYPE.get(field_type, field_type)
        return True

    def _merge(self, statement: str) -> bool:
        tables = _MERGE_TABLES.search(statement)
        if not tables:
            return False

        target = self._get_stored_table(tables.group(1))
        source = self._get_stored_table(tables.group(2))
        keys = [target_key for target_key, _ in _MERGE_KEYS.findall(tables.group(3))]
        # Real BigQuery does not evolve the target's schema for a MERGE: a source column the
        # target lacks fails the query outright, which is what `_evolve_table` exists to avoid.
        for column, field_type in source.types.items():
            if column not in target.types:
                raise BadRequest(f"Name {column} not found inside T")
            if target.types[column] != field_type:
                raise BadRequest(
                    f"Value of type {field_type} cannot be assigned to T.{column}, which has type {target.types[column]}"
                )

        incoming_per_key = Counter(_key_of(row, keys) for row in source.rows)
        for row in target.rows:
            if incoming_per_key[_key_of(row, keys)] > 1:
                raise MergeMultiMatchError("UPDATE/MERGE must match at most one source row for each target row")

        for incoming in source.rows:
            matched = [row for row in target.rows if _key_of(row, keys) == _key_of(incoming, keys)]
            if matched:
                matched[0].update(incoming)
            else:
                target.rows.append({column: incoming.get(column) for column in target.columns})
        return True


def _key_of(row: Row, keys: list[str]) -> tuple:
    return tuple(row.get(key) for key in keys)


def _ref_of(ref: str | bigquery.Table) -> str:
    if isinstance(ref, bigquery.Table):
        return f"{ref.project}.{ref.dataset_id}.{ref.table_id}"
    return ref
