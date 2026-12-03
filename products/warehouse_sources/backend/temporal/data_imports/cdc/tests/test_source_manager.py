import datetime as dt
import contextlib

import pytest
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pyarrow as pa
import pyarrow.parquet as pq
from botocore.exceptions import ClientError
from parameterized import parameterized

from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
    CDC_CHANGE_SEQ_COLUMN,
    CDC_CHANGE_SEQ_PROVENANCE,
    CDC_OP_COLUMN,
    CDC_SEQ_COLUMN,
    CDC_SEQ_PROVENANCE,
    CDC_TIMESTAMP_COLUMN,
    HISTORY_NAMING,
    LEGACY_HISTORY_NAMING,
    TOAST_OMITTED_COLUMN,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.buffer import build_buffer_file_name
from products.warehouse_sources.backend.temporal.data_imports.cdc.lane_position import LanePosition
from products.warehouse_sources.backend.temporal.data_imports.cdc.snapshot_lane import (
    CDC_SNAPSHOT_POSITION_KEY,
    resnapshot_stays_in_buffer,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager import (
    COMPANION_WRITE_MODE,
    CONSOLIDATED_WRITE_MODE,
    CDCLane,
    CDCSourceManager,
    ListingProof,
    ReplayFilter,
    build_output_lanes,
    captures_to_buffer,
    has_batches_in_flight,
    scheduled_sync_consumes_buffer,
    served_lanes,
    serves_buffered_lane,
)

_TEAM_ID = 7
_SCHEMA_ID = "3f7c1f4e-0000-0000-0000-000000000001"
_PREFIX = f"bucket/cdc_producer/{_TEAM_ID}/{_SCHEMA_ID}"

_NOW = dt.datetime(2026, 8, 14, 12, 0, tzinfo=dt.UTC)
# Older than any completed-run start minus the clock-skew margin.
_OLD_MTIME = _NOW - dt.timedelta(hours=2)
_RECENT = _NOW - dt.timedelta(minutes=1)


def _table(ids: list[int], seqs: list[int]) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64())}).append_column(
        pa.field(CDC_SEQ_COLUMN, pa.int64(), metadata=CDC_SEQ_PROVENANCE), pa.array(seqs, pa.int64())
    )


def _ops(
    ids: list[int],
    seqs: list[int],
    ops: list[str] | None = None,
    labels: list[str | None] | None = None,
    omitted: list[list[str] | None] | None = None,
) -> pa.Table:
    """A batch as the lanes see it: keyed rows carrying the position, operation and commit time.

    `label` is the one content column, so two changes to a key can differ. `omitted` is the TOAST
    marker: the columns a row does not carry because the source left them unchanged.
    """
    stamps = pa.array([dt.datetime(2026, 1, 1, tzinfo=dt.UTC)] * len(ids), pa.timestamp("us", tz="UTC"))
    table = (
        _table(ids, seqs)
        .append_column(pa.field("label", pa.string()), pa.array(labels or ["v1"] * len(ids), pa.string()))
        .append_column(pa.field(CDC_OP_COLUMN, pa.string()), pa.array(ops or ["I"] * len(ids), pa.string()))
        .append_column(pa.field(CDC_TIMESTAMP_COLUMN, stamps.type), stamps)
    )
    if omitted is not None:
        table = table.append_column(
            pa.field(TOAST_OMITTED_COLUMN, pa.list_(pa.string())), pa.array(omitted, pa.list_(pa.string()))
        )
    return table


def _held(*rows: tuple[int, str] | tuple[int, str, str]) -> dict:
    """Rows a history table holds at its position, as `read_lane_position` returns them."""
    grouped: dict = {}
    for row in rows:
        row_id, op, label = (*row, "v1")[:3]
        grouped.setdefault((row_id, op), []).append({"id": row_id, "label": label})
    return grouped


_NO_POSITION = LanePosition(position=None, applied={})


def _parquet_bytes(table: pa.Table) -> bytes:
    buf = pa.BufferOutputStream()
    pq.write_table(table, buf)
    return buf.getvalue().to_pybytes()


def _key(start: int, end: int, index: int = 0) -> str:
    return f"{_PREFIX}/{build_buffer_file_name(start, end, index)}"


class _FakeS3:
    """Minimal stand-in for the async fsspec client the manager uses."""

    def __init__(
        self,
        files: dict[str, bytes],
        missing_prefix: bool = False,
        mtimes: dict[str, dt.datetime] | None = None,
        missing_keys: set[str] | None = None,
        etags: dict[str, str] | None = None,
        etags_at_delete: dict[str, str] | None = None,
        conflicting_deletes: set[str] | None = None,
    ) -> None:
        self.files = dict(files)
        # Listed but gone by the time the reader opens them, as a concurrent retry leaves things.
        self.missing_keys = missing_keys or set()
        self.removed: list[str] = []
        self.opened: list[str] = []
        self.missing_prefix = missing_prefix
        self.mtimes = mtimes or {}
        self.etags = etags or {}
        # What the store holds after the listing, for a file capture rewrote in between.
        self.etags_at_delete = etags_at_delete or {}
        self.conflicting_deletes = conflicting_deletes or set()

    async def _ls(self, prefix, detail=True, refresh=False):
        # The manager must always bypass the fsspec dircache — capture writes through a different
        # process, so a cached listing could miss its files indefinitely.
        assert refresh, "buffer listings must pass refresh=True"
        if self.missing_prefix:
            raise FileNotFoundError(prefix)
        return [
            {
                "type": "file",
                "Key": key,
                "LastModified": self.mtimes.get(key, _OLD_MTIME),
                "ETag": f'"{self.etags.get(key, "etag-0")}"',
            }
            for key in self.files
        ]

    def _current_etag(self, key):
        return self.etags_at_delete.get(key, self.etags.get(key, "etag-0"))

    def split_path(self, path):
        bucket, _, key = path.partition("/")
        return bucket, key, None

    def invalidate_cache(self, path=None):
        pass

    async def get_s3(self, bucket):
        fake = self

        class _Client:
            async def delete_object(self, Bucket, Key, IfMatch=None):
                full_key = f"{Bucket}/{Key}"
                if full_key in fake.conflicting_deletes:
                    raise ClientError({"Error": {"Code": "ConditionalRequestConflict"}}, "DeleteObject")
                if IfMatch is not None and IfMatch != f'"{fake._current_etag(full_key)}"':
                    raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "DeleteObject")
                fake.removed.append(full_key)
                fake.files.pop(full_key, None)

        return _Client()

    async def _rm(self, key):
        self.removed.append(key)
        self.files.pop(key, None)

    async def open_async(self, key, mode):
        self.opened.append(key)
        if key in self.missing_keys or key not in self.files:
            raise FileNotFoundError(key)
        data = self.files[key]

        @contextlib.asynccontextmanager
        async def _reader():
            handle = AsyncMock()
            handle.read = AsyncMock(return_value=data)
            yield handle

        return _reader()


@contextlib.contextmanager
def _patched(s3: _FakeS3):
    with (
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.aget_s3_client"
        ) as mock_client,
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.get_buffer_prefix",
            return_value=f"s3://{_PREFIX}",
        ),
    ):
        mock_client.return_value.__aenter__ = AsyncMock(return_value=s3)
        mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
        yield


def _manager(*, deletion_floor: int | None = None, proof: ListingProof | None = None) -> CDCSourceManager:
    inputs = MagicMock()
    inputs.team_id = _TEAM_ID
    inputs.schema_id = _SCHEMA_ID
    inputs.reset_pipeline = False
    return CDCSourceManager(
        inputs=inputs, logger=AsyncMock(), deletion_floor=deletion_floor, proof=proof, generation_seen=0
    )


async def _collect(
    s3: _FakeS3, *, deletion_floor: int | None = None, proof: ListingProof | None = None, **kwargs: int
) -> list[pa.Table]:
    manager = _manager(deletion_floor=deletion_floor, proof=proof)
    with _patched(s3), patch.object(CDCSourceManager, "stamp_listing", AsyncMock()):
        return [t async for t in manager.get_items(**kwargs)]


def _schema(**overrides) -> MagicMock:
    schema = MagicMock()
    schema.is_cdc = overrides.get("is_cdc", True)
    schema.cdc_mode = overrides.get("cdc_mode", "streaming")
    schema.cdc_table_mode = overrides.get("cdc_table_mode", "consolidated")
    schema.initial_sync_complete = overrides.get("initial_sync_complete", True)
    schema.sync_type_config = overrides.get("sync_type_config", {})
    schema.source.job_inputs = overrides.get("job_inputs", {})
    schema.primary_key_columns = overrides.get("primary_key_columns", ["id"])
    schema.name = overrides.get("name", "users")
    schema.resolved_s3_folder_name = overrides.get("resolved_s3_folder_name", "users")
    return schema


@pytest.mark.asyncio
class TestCDCSourceManager:
    async def test_files_are_read_in_position_order_not_listing_order(self):
        # S3 returns keys in arbitrary order; only the filename's position range may order them.
        s3 = _FakeS3(
            {
                _key(300, 399): _parquet_bytes(_table([3], [300])),
                _key(100, 199): _parquet_bytes(_table([1], [100])),
                _key(200, 299): _parquet_bytes(_table([2], [200])),
            }
        )

        tables = await _collect(s3)

        assert len(tables) == 1
        assert tables[0].column(CDC_SEQ_COLUMN).to_pylist() == [100, 200, 300]

    async def test_files_sharing_a_position_range_order_by_file_index(self):
        # One transaction's events share a commit position, so the index is the only tiebreak.
        s3 = _FakeS3(
            {
                _key(100, 100, 2): _parquet_bytes(_table([3], [100])),
                _key(100, 100, 0): _parquet_bytes(_table([1], [100])),
                _key(100, 100, 1): _parquet_bytes(_table([2], [100])),
            }
        )

        tables = await _collect(s3)

        assert tables[0].column("id").to_pylist() == [1, 2, 3]

    async def test_names_that_do_not_match_the_contract_are_ignored(self):
        s3 = _FakeS3(
            {
                f"{_PREFIX}/_delta_log": b"",
                f"{_PREFIX}/whatever.parquet": b"",
                _key(100, 199): _parquet_bytes(_table([1], [100])),
            }
        )

        tables = await _collect(s3)

        assert s3.opened == [_key(100, 199)]
        assert len(tables) == 1

    async def test_a_file_consumed_between_listing_and_read_is_skipped(self):
        s3 = _FakeS3({_key(100, 199): _parquet_bytes(_table([1], [100]))})
        s3.files.pop(_key(100, 199))  # a concurrent run deleted it after our listing

        tables = await _collect(s3)

        assert tables == []

    async def test_a_missing_prefix_yields_nothing(self):
        # Before capture's first write the prefix does not exist; that is a no-op, not a failure.
        assert await _collect(_FakeS3({}, missing_prefix=True)) == []

    async def test_batches_are_cut_at_the_row_limit(self):
        s3 = _FakeS3(
            {
                _key(i * 100, i * 100 + 99): _parquet_bytes(_table(list(range(400)), [i * 100] * 400))
                for i in range(1, 4)
            }
        )

        tables = await _collect(s3, batch_row_limit=500)

        # 400 → under the limit, 800 → cut, then the trailing 400 flushes at the end.
        assert [t.num_rows for t in tables] == [800, 400]

    @pytest.mark.parametrize(
        "files,expected_rows",
        [
            # Each file is small in rows and bytes, so only the fill limit can cut between them.
            ([["D", "D", "I"], ["D", "D", "I"], ["D", "D", "I"]], [3, 3, 3]),
            ([["D", "I", "D"], ["I", "I", "I"], ["D", "D", "I"]], [6, 3]),
            # One file over the limit is cut inside, after its third filled row.
            ([["D", "I", "D", "D", "I", "D", "D"]], [5, 2]),
            ([["U*", "U", "U*", "U*", "U*"]], [4, 1]),
            ([["D", "U*", "I", "D"], ["U*"]], [4, 1]),
            ([["I", "U", "I"], ["I", "I", "U"], ["U", "I", "I"]], [9]),
        ],
        ids=[
            "deletes_across_files",
            "deletes_fit_until_the_third_file",
            "one_file_of_deletes_over_the_limit",
            "toast_omitted_updates",
            "deletes_and_toast_omitted_count_together",
            "no_filled_rows",
        ],
    )
    async def test_batches_are_cut_at_the_rows_the_loader_fills(self, files, expected_rows):
        # "U*" is an UPDATE with a TOAST-omitted column. DELETEs and these rows carry only a key or
        # part of a row, so the loader reads each full stored row back from the Delta table.
        buffer: dict[str, bytes] = {}
        next_id = 0
        for file_number, ops in enumerate(files):
            ids = list(range(next_id, next_id + len(ops)))
            seqs = [(file_number + 1) * 100 + offset for offset in range(len(ops))]
            omitted = [["big"] if op == "U*" else None for op in ops]
            table = _ops(ids, seqs, ops=[op.rstrip("*") for op in ops], omitted=omitted)
            buffer[_key(seqs[0], seqs[-1])] = _parquet_bytes(table)
            next_id += len(ops)

        tables = await _collect(_FakeS3(buffer), batch_fill_limit=3)

        assert [t.num_rows for t in tables] == expected_rows
        assert [row_id for t in tables for row_id in t.column("id").to_pylist()] == list(range(next_id))


class TestServedLanes:
    @parameterized.expand(
        [
            ("consolidated", "consolidated", [CDCLane(resource_name="users", write_mode="incremental_merge")]),
            (
                "cdc_only",
                "cdc_only",
                [CDCLane(resource_name="users_history", write_mode="scd2_append", history=HISTORY_NAMING)],
            ),
            (
                "both",
                "both",
                [
                    CDCLane(resource_name="users", write_mode="incremental_merge"),
                    CDCLane(resource_name="users_history", write_mode="scd2_append", history=HISTORY_NAMING),
                ],
            ),
        ]
    )
    def test_a_table_mode_names_the_tables_its_changes_feed(self, _name, table_mode, expected):
        assert served_lanes(_schema(cdc_table_mode=table_mode), HISTORY_NAMING) == expected

    def test_an_unrecognized_table_mode_feeds_nothing(self):
        # Fail closed: a mode this module cannot write must not reach the buffer at all.
        assert served_lanes(_schema(cdc_table_mode="something_new"), HISTORY_NAMING) == []

    @parameterized.expand(
        [
            ("new_table", HISTORY_NAMING, "public.users_history"),
            ("legacy_table", LEGACY_HISTORY_NAMING, "public.users_cdc"),
        ]
    )
    def test_the_companion_is_named_off_the_schema_not_the_folder(self, _name, history, expected):
        # The consolidated lane follows the snapshot's resolved folder, which diverges from `name`
        # for a row renamed bare to qualified. Following it here would append history into a table
        # no query reads — the companion is keyed on `name`, like its snapshot seed. A legacy history
        # table keeps writing under its own name.
        schema = _schema(name="public.users", resolved_s3_folder_name="users", cdc_table_mode="both")
        assert [lane.resource_name for lane in served_lanes(schema, history)] == ["users", expected]


class TestSnapshotCapture:
    @parameterized.expand(
        [
            ("streaming", {}, True),
            (
                "snapshotting_in_the_buffer",
                {"cdc_mode": "snapshot", "sync_type_config": {"cdc_snapshot_lane": "buffer"}},
                True,
            ),
            ("snapshotting_not_started_yet", {"cdc_mode": "snapshot", "initial_sync_complete": False}, True),
            ("not_cdc", {"is_cdc": False}, False),
            ("unrecognized_table_mode", {"cdc_table_mode": "something_new"}, False),
        ]
    )
    def test_capture_writes_every_table_in_a_mode_the_buffer_serves(self, _name, overrides, captured):
        assert captures_to_buffer(_schema(**overrides)) is captured

    @parameterized.expand(
        [
            ("streaming", {}, True),
            ("streaming_with_its_data_deleted", {"initial_sync_complete": False}, True),
            ("snapshotting_outside_the_buffer", {"cdc_mode": "snapshot", "initial_sync_complete": False}, False),
            (
                "already_in_the_buffer",
                {"cdc_mode": "snapshot", "sync_type_config": {"cdc_snapshot_lane": "buffer"}},
                True,
            ),
        ]
    )
    def test_a_resnapshot_stays_in_the_buffer_only_when_the_buffer_holds_every_change(self, _name, overrides, stays):
        assert resnapshot_stays_in_buffer(_schema(**overrides)) is stays


class TestBufferedGating:
    @parameterized.expand(
        [
            ("not_cdc", {"is_cdc": False}),
            ("still_snapshotting", {"cdc_mode": "snapshot"}),
            ("unrecognized_table_mode", {"cdc_table_mode": "something_new"}),
            ("no_table_yet", {"initial_sync_complete": False}),
        ]
    )
    def test_ineligible_schemas_do_not_consume_the_buffer(self, _name, overrides):
        assert serves_buffered_lane(_schema(**overrides)) is False

    @parameterized.expand([("consolidated",), ("cdc_only",), ("both",)])
    def test_every_streaming_table_mode_serves_the_buffered_lane(self, table_mode):
        assert serves_buffered_lane(_schema(cdc_table_mode=table_mode)) is True

    @parameterized.expand(
        [
            ("unrecognized_table_mode", {"cdc_table_mode": "something_new"}),
            ("still_snapshotting", {"cdc_mode": "snapshot"}),
        ]
    )
    def test_the_scheduled_sync_is_not_forced_off_the_flag_for(self, _name, overrides):
        assert scheduled_sync_consumes_buffer(_schema(**overrides)) is False


@pytest.mark.asyncio
class TestBatchesInFlight:
    @parameterized.expand([("batches_pending", 12.5, True), ("queue_drained", None, False)])
    def test_sourcebatch_state_decides(self, _name, age, expected):
        schema = _schema()
        schema.team_id = _TEAM_ID
        schema.id = _SCHEMA_ID
        with (
            patch("products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.psycopg"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.BatchQueue.get_oldest_non_terminal_batch_age_seconds",
                return_value=age,
            ),
        ):
            assert has_batches_in_flight(schema) is expected


@pytest.mark.asyncio
class TestReplayFilter:
    """What each lane drops when a run re-reads a buffer its table has partly consumed.

    The two lanes differ only at the position itself: a merge rewrites those rows as upserts,
    while history would keep a second copy, so only the append lane matches them, by content.
    """

    @staticmethod
    def _append(position, applied):
        return ReplayFilter(LanePosition(position=position, applied=applied, key_columns=("id", CDC_OP_COLUMN)))

    def test_nothing_is_dropped_before_a_lane_has_written_anything(self):
        table = _ops([1, 2], [10, 20], ["I", "U"])

        assert self._append(None, {}).apply(table) is table
        assert ReplayFilter(LanePosition(position=None, applied={}, key_columns=())).apply(table) is table

    def test_the_table_rows_are_read_only_once_a_batch_holds_a_row_at_the_position(self):
        loads = 0

        def load():
            nonlocal loads
            loads += 1
            return LanePosition(position=20, applied=_held((2, "I")), key_columns=("id", CDC_OP_COLUMN))

        replay = ReplayFilter(
            LanePosition(position=20, applied={}, key_columns=("id", CDC_OP_COLUMN), load_applied=load)
        )

        assert replay.apply(_ops([3], [30])).column("id").to_pylist() == [3]
        assert loads == 0
        assert replay.apply(_ops([2, 3], [20, 30])).column("id").to_pylist() == [3]
        assert replay.apply(_ops([2], [20])).column("id").to_pylist() == [2]
        assert loads == 1

    def test_rows_below_the_position_are_dropped(self):
        result = ReplayFilter(LanePosition(position=20, applied={}, key_columns=())).apply(
            _ops([1, 2, 3], [10, 20, 30])
        )

        assert result.column(CDC_SEQ_COLUMN).to_pylist() == [20, 30]

    def test_the_merge_lane_keeps_every_row_at_its_position(self):
        result = ReplayFilter(LanePosition(position=20, applied={}, key_columns=())).apply(
            _ops([1, 2, 3], [20, 20, 30])
        )

        assert result.column("id").to_pylist() == [1, 2, 3]

    def test_the_append_lane_drops_only_the_rows_its_table_already_holds(self):
        result = self._append(20, _held((1, "I"), (2, "U"))).apply(
            _ops([1, 2, 3, 4], [20, 20, 20, 30], ["I", "U", "I", "U"])
        )

        assert result.column("id").to_pylist() == [3, 4]

    def test_a_file_that_arrives_late_at_a_consumed_position_still_lands(self):
        # The previous run read every file at position 20 and its table holds those two rows.
        # Capture then wrote another file at the same position, carrying rows nothing has seen.
        result = self._append(20, _held((1, "I"), (2, "I"))).apply(_ops([7, 8], [20, 20], ["I", "I"]))

        assert result.column("id").to_pylist() == [7, 8]

    def test_a_second_change_to_a_key_is_kept_when_the_table_holds_only_the_first(self):
        # One transaction updated key 1 twice, across two buffer files. The first file was applied
        # and then deleted; only the second is read now. Its row shares every key column with the
        # one the table holds, and matching on the key alone would have dropped it for good.
        result = self._append(20, _held((1, "U", "first"))).apply(_ops([1], [20], ["U"], labels=["second"]))

        assert result.column("label").to_pylist() == ["second"]

    def test_a_replayed_row_is_matched_by_its_content(self):
        result = self._append(20, _held((1, "U", "first"))).apply(_ops([1], [20], ["U"], labels=["first"]))

        assert result.num_rows == 0

    def test_a_key_changed_twice_in_one_transaction_spends_one_row_per_match(self):
        result = self._append(20, _held((1, "U", "a"))).apply(_ops([1, 1], [20, 20], ["U", "U"], labels=["a", "b"]))

        assert result.column("label").to_pylist() == ["b"]

    def test_a_delete_rows_nulls_are_unknowns_not_values(self):
        # Under the default replica identity a delete carries only its key; the loader filled the
        # rest from the table before storing it. Comparing the batch's nulls against those values
        # would never match, and the delete would be appended again on every re-read of its file.
        replay = self._append(20, _held((1, "D", "filled-in")))

        result = replay.apply(_ops([1], [20], ["D"], labels=[None]))

        assert result.num_rows == 0

    def test_a_deletes_non_null_column_still_has_to_match(self):
        replay = self._append(20, _held((1, "D", "was-a")))

        result = replay.apply(_ops([1], [20], ["D"], labels=["was-b"]))

        assert result.num_rows == 1

    def test_a_column_that_will_not_cast_compares_by_its_string_form(self):
        # Dropping the column would make a wrong match likelier, and a wrong match is a lost change.
        held = {(1, "U"): [{"id": 1, "label": "v1", "amount": "9.5"}]}
        stored = pa.table({"amount": pa.array(["9.5"], pa.string())})
        schema = _ops([1], [20]).select(["id", "label"]).append_column("amount", stored.column("amount")).schema
        replay = ReplayFilter(
            LanePosition(position=20, applied=held, key_columns=("id", CDC_OP_COLUMN), content_schema=schema)
        )
        differs = _ops([1], [20], ["U"]).append_column("amount", pa.array([[9, 5]], pa.list_(pa.int64())))

        assert replay.apply(differs).num_rows == 1

    def test_a_timestamp_the_batch_carries_as_text_is_parsed_the_way_the_loader_stores_it(self):
        stored = dt.datetime(2026, 9, 18, 18, 4, 16, 103752)
        held = {(1, "I"): [{"id": 1, "label": "v1", "created_at": stored}]}
        schema = (
            _ops([1], [20])
            .select(["id", "label"])
            .append_column("created_at", pa.array([stored], pa.timestamp("us")))
            .schema
        )
        replay = ReplayFilter(
            LanePosition(position=20, applied=held, key_columns=("id", CDC_OP_COLUMN), content_schema=schema)
        )
        as_text = _ops([1], [20], ["I"]).append_column(
            "created_at", pa.array(["2026-09-18 18:04:16.103752+00"], pa.string())
        )

        assert replay.apply(as_text).num_rows == 0

    def test_timestamp_text_the_parser_rejects_is_still_compared_as_text(self):
        held = {(1, "I"): [{"id": 1, "label": "v1", "created_at": None}]}
        schema = (
            _ops([1], [20])
            .select(["id", "label"])
            .append_column("created_at", pa.array([None], pa.timestamp("us")))
            .schema
        )
        replay = ReplayFilter(
            LanePosition(position=20, applied=held, key_columns=("id", CDC_OP_COLUMN), content_schema=schema)
        )
        garbage = _ops([1], [20], ["I"]).append_column("created_at", pa.array(["not-a-date"], pa.string()))

        assert replay.apply(garbage).num_rows == 1

    def test_above_the_cap_the_batch_content_is_never_materialized(self):
        # The table side carried no content, so reading the batch's would cost what the cap avoids.
        replay = ReplayFilter(
            LanePosition(
                position=20, applied={(1, "I"): [{}]}, key_columns=("id", CDC_OP_COLUMN), content_matched=False
            )
        )

        with patch.object(ReplayFilter, "_batch_contents", side_effect=AssertionError("read content")):
            result = replay.apply(_ops([1, 2], [20, 20], ["I", "I"]))

        assert result.column("id").to_pylist() == [2]

    def test_a_toast_omitted_column_is_left_out_of_the_comparison(self):
        # The source left `label` unchanged, so the batch row does not carry it and the table's
        # row does. Comparing it would never match, and the row would be appended a second time.
        replay = self._append(20, _held((1, "U", "unchanged")))

        result = replay.apply(_ops([1], [20], ["U"], labels=[None], omitted=[["label"]]))

        assert result.num_rows == 0

    def test_the_identity_is_spent_across_files_that_share_the_position(self):
        replay = self._append(20, _held((1, "I"), (2, "I")))

        first = replay.apply(_ops([1], [20], ["I"]))
        second = replay.apply(_ops([2, 3], [20, 20], ["I", "I"]))

        assert first.num_rows == 0
        assert second.column("id").to_pylist() == [3]

    def test_rows_past_the_position_are_never_matched(self):
        replay = self._append(20, _held((1, "I")))
        result = replay.apply(_ops([1, 2], [30, 40], ["I", "I"]))

        assert result.column("id").to_pylist() == [1, 2]
        assert replay.rows_skipped == 0

    def test_a_table_missing_a_key_column_keys_the_batch_the_same_way(self):
        # The position reports the columns it actually read. If the filter keyed batch rows by a
        # wider tuple than the table was read with, nothing would ever match and every replayed
        # row would be appended a second time.
        replay = ReplayFilter(
            LanePosition(position=20, applied={("I",): [{"id": 1, "label": "v1"}]}, key_columns=(CDC_OP_COLUMN,))
        )

        result = replay.apply(_ops([1, 2], [20, 20], ["I", "I"]))

        assert result.num_rows == 1

    def test_a_batch_is_cast_to_the_table_types_before_comparing(self):
        # A column the loader widened from date to timestamp reads back as a datetime, and the
        # batch's date is not equal to it. Left uncast, every replayed row would be appended again.
        held = {(1, "I"): [{"id": 1, "label": "v1", "day": dt.datetime(2026, 1, 1)}]}
        stored = pa.table({"day": pa.array([dt.datetime(2026, 1, 1)], pa.timestamp("us"))})
        schema = _ops([1], [20]).select(["id", "label"]).append_column("day", stored.column("day")).schema
        replay = ReplayFilter(
            LanePosition(position=20, applied=held, key_columns=("id", CDC_OP_COLUMN), content_schema=schema)
        )
        batch = _ops([1], [20], ["I"]).append_column("day", pa.array([dt.date(2026, 1, 1)], pa.date32()))

        assert replay.apply(batch).num_rows == 0

    def test_a_source_owned_position_column_is_never_matched(self):
        # The batcher passes a source column literally named _ph_cdc_seq through untouched, so its
        # values are customer data. Matching them against this lane's position would drop rows
        # nothing has written.
        table = pa.table(
            {
                "id": pa.array([1, 2], pa.int64()),
                CDC_SEQ_COLUMN: pa.array([20, 20], pa.int64()),
                CDC_OP_COLUMN: pa.array(["I", "I"], pa.string()),
            }
        )
        replay = self._append(20, _held((1, "I"), (2, "I")))

        assert replay.apply(table) is table

    def test_skipped_rows_are_counted(self):
        replay = self._append(20, _held((2, "I")))
        replay.apply(_ops([1, 2, 3], [10, 20, 20], ["I", "I", "I"]))

        assert replay.rows_skipped == 2

    def test_each_kind_of_drop_reports_its_own_reason(self):
        # `superseded` is the series the loader raised while the position lived there. Reporting
        # the identity drop under the same name would flatten a dashboard onto one number.
        counter = MagicMock()
        replay = ReplayFilter(LanePosition(position=20, applied=_held((2, "I")), key_columns=("id", CDC_OP_COLUMN)))

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager."
            "CDC_SEQ_GUARD_ROWS_DROPPED_TOTAL",
            counter,
        ):
            replay.apply(_ops([1, 2, 3], [10, 20, 20], ["I", "I", "I"]))

        assert [call.kwargs["reason"] for call in counter.labels.call_args_list] == ["superseded", "already_written"]


@pytest.mark.asyncio
class TestFloorDeletion:
    """Files every table has settled are deleted before they are read, never after."""

    async def test_files_strictly_below_the_floor_are_deleted_and_never_read(self):
        s3 = _FakeS3({_key(1, 10): _parquet_bytes(_table([1], [10])), _key(21, 30): _parquet_bytes(_table([2], [30]))})
        await _collect(s3, deletion_floor=20)

        assert s3.removed == [_key(1, 10)]
        assert s3.opened == [_key(21, 30)]

    async def test_a_file_at_the_floor_is_kept_until_a_completed_run_proves_it_read(self):
        s3 = _FakeS3({_key(11, 20): _parquet_bytes(_table([1], [20]))})
        await _collect(s3, deletion_floor=20)

        assert s3.removed == []
        assert s3.opened == [_key(11, 20)]

    async def test_a_file_at_the_floor_goes_once_an_older_completed_listing_covers_it(self):
        s3 = _FakeS3({_key(11, 20): _parquet_bytes(_table([1], [20]))})
        await _collect(s3, deletion_floor=20, proof=ListingProof(listed_at=_NOW, tail={}))

        assert s3.removed == [_key(11, 20)]

    async def test_a_trailing_file_stops_being_re_read_once_a_completed_run_proves_it(self):
        """The at-floor file has to go, or an idle merge lane re-stages it every tick.

        Only the append lane drops those rows by identity. The merge lane keeps them on purpose,
        so without this proof an idle schema re-writes and re-bills its last transaction forever.
        """
        s3 = _FakeS3({_key(11, 20): _parquet_bytes(_table([1], [20]))})
        await _collect(s3, deletion_floor=20, proof=ListingProof(listed_at=_NOW, tail={}))

        assert s3.removed == [_key(11, 20)]
        assert s3.opened == []

    @parameterized.expand(
        [
            (
                "listed_with_the_same_etag",
                {build_buffer_file_name(11, 20, 0): "etag-1"},
                _RECENT,
                "etag-1",
                False,
                True,
            ),
            (
                "rewritten_with_an_mtime_that_looks_old",
                {build_buffer_file_name(11, 20, 0): "etag-0"},
                _OLD_MTIME,
                "etag-1",
                False,
                False,
            ),
            ("not_in_the_listing", {}, _RECENT, "etag-1", False, False),
            (
                "rewritten_after_this_runs_listing",
                {build_buffer_file_name(11, 20, 0): "etag-1"},
                _RECENT,
                "etag-2",
                False,
                False,
            ),
            (
                "written_to_during_the_delete",
                {build_buffer_file_name(11, 20, 0): "etag-1"},
                _RECENT,
                "etag-1",
                True,
                False,
            ),
        ]
    )
    async def test_a_file_written_just_before_the_listing_goes_on_the_next_run_only_if_that_listing_read_it(
        self,
        _name: str,
        tail: dict[str, str],
        modified: dt.datetime,
        etag_at_delete: str,
        delete_conflicts: bool,
        deleted: bool,
    ) -> None:
        key = _key(11, 20)
        s3 = _FakeS3(
            {key: _parquet_bytes(_table([1], [20]))},
            mtimes={key: modified},
            etags={key: "etag-1"},
            etags_at_delete={key: etag_at_delete},
            conflicting_deletes={key} if delete_conflicts else None,
        )
        await _collect(s3, deletion_floor=20, proof=ListingProof(listed_at=_NOW, tail=tail))

        assert (s3.removed, s3.opened) == (([key], []) if deleted else ([], [key]))

    async def test_a_listing_records_the_files_at_its_highest_position(self) -> None:
        s3 = _FakeS3(
            {
                _key(1, 10): _parquet_bytes(_table([1], [10])),
                _key(11, 20, 0): _parquet_bytes(_table([2], [20])),
                _key(11, 20, 1): _parquet_bytes(_table([3], [20])),
            },
            etags={_key(11, 20, 0): "etag-a", _key(11, 20, 1): "etag-b"},
        )
        stamp = AsyncMock()
        with _patched(s3), patch.object(CDCSourceManager, "stamp_listing", stamp):
            [t async for t in _manager().get_items()]

        stamp.assert_awaited_once_with(
            ANY,
            {build_buffer_file_name(11, 20, 0): "etag-a", build_buffer_file_name(11, 20, 1): "etag-b"},
        )

    async def test_a_listed_file_that_is_gone_before_the_read_leaves_the_tail(self) -> None:
        s3 = _FakeS3(
            {
                _key(11, 20, 0): _parquet_bytes(_table([2], [20])),
                _key(11, 20, 1): _parquet_bytes(_table([3], [20])),
            },
            etags={_key(11, 20, 0): "etag-a", _key(11, 20, 1): "etag-b"},
            missing_keys={_key(11, 20, 1)},
        )
        stamped: list[dict[str, str]] = []
        stamp = AsyncMock(side_effect=lambda _listed_at, tail: stamped.append(dict(tail)))
        with _patched(s3), patch.object(CDCSourceManager, "stamp_listing", stamp):
            [t async for t in _manager().get_items()]

        first, second = build_buffer_file_name(11, 20, 0), build_buffer_file_name(11, 20, 1)
        assert stamped == [{first: "etag-a", second: "etag-b"}, {first: "etag-a"}]

    async def test_a_tail_too_large_to_store_is_left_out(self) -> None:
        files = {_key(11, 20, index): _parquet_bytes(_table([index], [20])) for index in range(101)}
        s3 = _FakeS3(files, etags={key: f"etag-{key}" for key in files})
        stamp = AsyncMock()
        with _patched(s3), patch.object(CDCSourceManager, "stamp_listing", stamp):
            [t async for t in _manager().get_items()]

        stamp.assert_awaited_once_with(ANY, {})

    async def test_nothing_is_deleted_before_every_lane_has_a_position(self):
        s3 = _FakeS3({_key(1, 10): _parquet_bytes(_table([1], [10]))})
        await _collect(s3, deletion_floor=None, proof=ListingProof(listed_at=_NOW, tail={}))

        assert s3.removed == []


@pytest.mark.asyncio
class TestBuildOutputLanes:
    @staticmethod
    async def _build(schema, positions: list[LanePosition]):
        delta_ref = MagicMock()
        delta_ref.return_value.get_delta_table = AsyncMock(return_value=MagicMock())
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.DeltaTableRef", delta_ref
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.ensure_position_stats",
                AsyncMock(),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.read_lane_position",
                AsyncMock(side_effect=positions),
            ),
        ):
            return await build_output_lanes(schema, MagicMock(), AsyncMock(), HISTORY_NAMING)

    async def test_both_writes_two_tables_in_one_run(self):
        lanes, _ = await self._build(_schema(cdc_table_mode="both"), [_NO_POSITION, _NO_POSITION])

        assert [lane.name for lane in lanes] == ["users", "users_history"]
        assert [lane.cdc_write_mode for lane in lanes] == [CONSOLIDATED_WRITE_MODE, COMPANION_WRITE_MODE]

    @parameterized.expand([("consolidated", "consolidated", "users"), ("cdc_only", "cdc_only", "users_history")])
    async def test_a_single_table_mode_bills_its_only_lane(self, _name, table_mode, expected):
        lanes, _ = await self._build(_schema(cdc_table_mode=table_mode), [_NO_POSITION])

        assert [(lane.name, lane.billable) for lane in lanes] == [(expected, True)]

    async def test_only_the_history_lane_keeps_each_change_position(self):
        # The history table needs it to tell a redelivered change from a new one; the table keeps one row per key.
        lanes, _ = await self._build(_schema(cdc_table_mode="both"), [_NO_POSITION, _NO_POSITION])
        batch = _ops([1, 1], [20, 20], ["I", "U"]).append_column(
            pa.field(CDC_CHANGE_SEQ_COLUMN, pa.int64(), metadata=CDC_CHANGE_SEQ_PROVENANCE), pa.array([21, 22])
        )

        consolidated, history = (lane.transform(batch) for lane in lanes)

        assert CDC_CHANGE_SEQ_COLUMN not in consolidated.column_names
        assert history.column(CDC_CHANGE_SEQ_COLUMN).to_pylist() == [21, 22]

    async def test_both_bills_the_consolidated_lane_only(self):
        lanes, _ = await self._build(_schema(cdc_table_mode="both"), [_NO_POSITION, _NO_POSITION])

        assert [(lane.name, lane.billable) for lane in lanes] == [("users", True), ("users_history", False)]

    async def test_only_the_append_lane_is_asked_for_identity(self):
        # Asserted on the call, not on hand-fed positions: if both lanes asked for identity the
        # merge lane would drop rows at its own position, and a test that feeds the positions in
        # cannot see that.
        reads = AsyncMock(side_effect=[_NO_POSITION, _NO_POSITION])
        stats = AsyncMock()
        delta_ref = MagicMock()
        delta_ref.return_value.get_delta_table = AsyncMock(return_value=MagicMock())
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.DeltaTableRef", delta_ref
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.ensure_position_stats",
                stats,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.read_lane_position", reads
            ),
        ):
            await build_output_lanes(_schema(cdc_table_mode="both"), MagicMock(), AsyncMock(), HISTORY_NAMING)

        merge_keys, append_keys = (call.kwargs["key_columns"] for call in reads.call_args_list)
        assert merge_keys is None
        assert append_keys == ["id", CDC_OP_COLUMN]
        # The history table's own merge predicates on valid_to, so it keeps its pruning too.
        assert HISTORY_NAMING.valid_to in stats.call_args_list[1].args[1]
        assert HISTORY_NAMING.valid_to not in stats.call_args_list[0].args[1]

    async def test_a_lane_with_no_primary_keys_asks_for_no_identity(self):
        # Otherwise the identity is the operation alone, which matches rows the table never held.
        reads = AsyncMock(side_effect=[_NO_POSITION])
        delta_ref = MagicMock()
        delta_ref.return_value.get_delta_table = AsyncMock(return_value=MagicMock())
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.DeltaTableRef", delta_ref
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.ensure_position_stats",
                AsyncMock(),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.read_lane_position", reads
            ),
        ):
            await build_output_lanes(
                _schema(cdc_table_mode="cdc_only", primary_key_columns=[]), MagicMock(), AsyncMock(), HISTORY_NAMING
            )

        assert reads.call_args.kwargs["key_columns"] is None

    async def test_only_the_append_lane_matches_rows_at_the_position(self):
        lanes, _ = await self._build(
            _schema(cdc_table_mode="both"),
            [
                LanePosition(position=20, applied={}),
                LanePosition(
                    position=20,
                    applied=_held((1, "I"), (2, "I"), (3, "I")),
                    key_columns=("id", CDC_OP_COLUMN),
                ),
            ],
        )

        batch = _ops([1, 2, 3, 4], [20, 20, 20, 30], ["I", "I", "I", "I"])
        merged, history = (lane.transform(batch) for lane in lanes)

        assert merged.column("id").to_pylist() == [1, 2, 3, 4]
        assert history.column("id").to_pylist() == [4]
        # Stamped by the lane, not the loader: a loader on the previous release has no SCD2 step
        # and would append these rows with no validity at all.
        assert HISTORY_NAMING.valid_from in history.column_names
        assert HISTORY_NAMING.valid_to in history.column_names
        assert HISTORY_NAMING.valid_from not in merged.column_names

    @parameterized.expand(
        [
            ("seed_only", _NO_POSITION, [51, 4]),
            (
                "buffered_write_landed",
                LanePosition(position=25, applied=_held((51, "I")), key_columns=("id", CDC_OP_COLUMN)),
                [4],
            ),
        ]
    )
    async def test_the_history_lane_skips_changes_the_snapshot_already_holds(self, _name, history_position, expected):
        lanes, floor = await self._build(
            _schema(cdc_table_mode="both", sync_type_config={CDC_SNAPSHOT_POSITION_KEY: 20}),
            [_NO_POSITION, history_position],
        )

        batch = _ops([1, 3, 2, 51, 4], [10, 15, 20, 25, 30], ["U", "D", "U", "I", "U"])
        merged, history = (lane.transform(batch) for lane in lanes)

        assert merged.column("id").to_pylist() == [1, 3, 2, 51, 4]
        assert history.column("id").to_pylist() == expected
        assert floor is None

    async def test_the_floor_is_the_lowest_position_any_table_holds(self):
        _, floor = await self._build(
            _schema(cdc_table_mode="both"),
            [LanePosition(position=50, applied={}), LanePosition(position=20, applied={})],
        )

        assert floor == 20

    async def test_a_seed_only_history_table_settles_the_buffer_its_snapshot_holds(self):
        _, floor = await self._build(
            _schema(cdc_table_mode="cdc_only", sync_type_config={CDC_SNAPSHOT_POSITION_KEY: 20}), [_NO_POSITION]
        )

        assert floor == 21

    async def test_a_lane_with_no_position_holds_the_floor_open(self):
        _, floor = await self._build(
            _schema(cdc_table_mode="both"), [LanePosition(position=50, applied={}), _NO_POSITION]
        )

        assert floor is None
