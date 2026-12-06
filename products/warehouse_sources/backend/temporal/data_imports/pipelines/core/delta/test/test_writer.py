import os
import json
import random
import tempfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import override_settings

import pyarrow as pa
import deltalake
import pyarrow.compute as pc
import pyarrow.parquet as pq
from parameterized import parameterized
from pytest_mock import MockerFixture

from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    MissingPrimaryKeysException,
    SchemaColumnTypeChangedException,
    evolve_pyarrow_schema,
    first_per_pk_table,
    pyarrow_schema_from_arrow_exportable,
    realign_decimal_buffers,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import PARTITION_KEY
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta import pk_index
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.deltalite_handles import (
    DeltaLiteHandleCache,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    TransientObjectStoreError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.maintenance import DeltaMaintenance
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.memory_governor import (
    GovernorConfig,
    MemoryGovernor,
    reset_governor_for_tests,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.ops import (
    DELTA_TABLE_PROPERTIES,
    ObjectStorePermissionDeniedError,
    ensure_table_properties,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.pk_index import (
    clear_pk_index_mode_cache,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.rss_sampler import RssPeakSampler
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.test.helpers import (
    decimal_array,
    make_local_table_ref,
    make_logger,
    table_is_misaligned,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.writer import (
    DeltaliteFallbackRefusedError,
    DeltaWriter,
    _committed_file_count_change,
    _committed_version,
    _deltalite_write_stats,
    _merge_predicate_ops,
    commit_covers_batch,
    dedupe_incremental_batch,
)

_REPARTITION_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition"
_CONTROLLER_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller"
_WRITER_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.writer"
_OPS_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.ops"


_COMMIT_LAYOUT_CASES: list[tuple[str, list[dict], dict, bool]] = [
    # nested dict layout (older delta-rs / fallback form)
    (
        "nested_dict_exact_match",
        [{"userMetadata": {"run_uuid": "abc", "batch_index": "0"}}],
        {"run_uuid": "abc", "batch_index": "0"},
        True,
    ),
    # delta-rs 1.x flat layout: custom_metadata entries inlined onto the commit dict
    (
        "flat_inlined_exact_match",
        [{"operation": "WRITE", "timestamp": 1, "run_uuid": "abc", "batch_index": "0", "version": 1}],
        {"run_uuid": "abc", "batch_index": "0"},
        True,
    ),
    (
        "flat_missing_one_required_key",
        [{"operation": "WRITE", "run_uuid": "abc", "version": 1}],
        {"run_uuid": "abc", "batch_index": "0"},
        False,
    ),
    # nested JSON-string layout (some delta-rs versions serialize userMetadata as JSON)
    (
        "nested_json_string_exact_match",
        [{"userMetadata": json.dumps({"run_uuid": "abc", "batch_index": "0"})}],
        {"run_uuid": "abc", "batch_index": "0"},
        True,
    ),
    # match is a subset of the metadata — should still match
    (
        "match_is_subset",
        [{"userMetadata": {"run_uuid": "abc", "batch_index": "0", "extra": "field"}}],
        {"run_uuid": "abc"},
        True,
    ),
    # multiple commits, none matching
    (
        "no_match_in_history",
        [
            {"userMetadata": {"run_uuid": "other", "batch_index": "9"}},
            {"userMetadata": {"run_uuid": "abc", "batch_index": "1"}},
        ],
        {"run_uuid": "abc", "batch_index": "0"},
        False,
    ),
    # commits without any custom metadata at all
    (
        "no_metadata_on_any_commit",
        [{"operation": "WRITE"}, {}],
        {"run_uuid": "abc"},
        False,
    ),
    # one commit has invalid JSON userMetadata, the next is a valid match — still found
    (
        "invalid_json_string_skipped_then_match",
        [
            {"userMetadata": "not-valid-json{"},
            {"userMetadata": {"run_uuid": "abc"}},
        ],
        {"run_uuid": "abc"},
        True,
    ),
]


def _make_writer() -> DeltaWriter:
    return DeltaWriter(DeltaTableRef(resource_name="t", job=MagicMock(), logger=make_logger()))


# `deltalite` is a real dependency here (unlike a flag-off rollout, its import always succeeds),
# so every primary-keyed `write()` call below would otherwise drive the real package instead of
# the delta-rs MERGE path most of these tests are actually about. Default it off; the classes that
# exist specifically to exercise deltalite opt back in (`TestDeltaliteWritePath` drives the real
# method directly / fakes the `deltalite` module itself, and `TestNullabilityDriftGuardOrder`
# already sets this mock explicitly in both directions).
_DELTALITE_OPT_IN_CLASSES = {
    "TestDeltaliteWritePath",
    "TestNullabilityDriftGuardOrder",
    "TestDeltaliteHandleReuseInWriter",
}


@pytest.fixture(autouse=True)
def _pk_index_flag_missing():
    # The writer evaluates the pk-index flag once per job; keep that off the network and the database.
    clear_pk_index_mode_cache()
    with patch.object(pk_index, "team_flag_variant", return_value=None):
        yield
    clear_pk_index_mode_cache()


@pytest.fixture(autouse=True)
def _default_deltalite_to_merge_fallback(request: pytest.FixtureRequest):
    cls = request.node.cls
    if cls is not None and cls.__name__ in _DELTALITE_OPT_IN_CLASSES:
        yield
        return
    with patch.object(DeltaWriter, "_write_via_deltalite", AsyncMock(return_value=False)):
        yield


class TestHasCommitWithMetadata:
    @pytest.mark.asyncio
    async def test_returns_false_when_no_delta_table(self):
        writer = _make_writer()
        with patch.object(writer._table, "get_delta_table", AsyncMock(return_value=None)):
            assert await writer.has_commit_with_metadata({"run_uuid": "abc", "batch_index": "0"}) is False

    @parameterized.expand(
        [(name, history, match, expected) for (name, history, match, expected) in _COMMIT_LAYOUT_CASES]
    )
    @pytest.mark.asyncio
    async def test_layout(self, _name: str, history: list[dict], match: dict, expected: bool):
        writer = _make_writer()
        mock_delta = MagicMock()
        mock_delta.history = MagicMock(return_value=history)

        with patch.object(writer._table, "get_delta_table", AsyncMock(return_value=mock_delta)):
            assert await writer.has_commit_with_metadata(match) is expected

    @pytest.mark.asyncio
    async def test_scan_limit_passed_to_history(self):
        writer = _make_writer()
        mock_delta = MagicMock()
        mock_delta.history = MagicMock(return_value=[])

        with patch.object(writer._table, "get_delta_table", AsyncMock(return_value=mock_delta)):
            await writer.has_commit_with_metadata({"k": "v"}, scan_limit=123)

        mock_delta.history.assert_called_once_with(limit=123)

    @parameterized.expand(
        [
            (
                # A bare transient OSError/DeltaError from `history()` must not reach the caller
                # unclassified: idempotency.py's `is_batch_already_processed` only skips
                # `capture_exception` for a `NonReportableError`, so an unwrapped blip here mints a
                # fresh error-tracking issue per retry.
                "transient_connection_timeout",
                OSError("Connection timed out (os error 110)"),
                TransientObjectStoreError,
            ),
            (
                # The transient matcher's "Generic S3 error" needle also prefixes a permanent
                # privilege refusal - checking it before the permission-denied check would wrap a
                # reportable bug as a silently-retried blip instead.
                "permission_denied_prefixed_like_a_generic_s3_error",
                OSError("Generic S3 error: The operation lacked the necessary privileges to complete"),
                ObjectStorePermissionDeniedError,
            ),
        ]
    )
    @pytest.mark.asyncio
    async def test_history_read_error_is_classified_not_raised_raw(
        self, _name: str, error: OSError, expected_type: type[Exception]
    ):
        writer = _make_writer()
        mock_delta = MagicMock()
        mock_delta.history = MagicMock(side_effect=error)

        with patch.object(writer._table, "get_delta_table", AsyncMock(return_value=mock_delta)):
            with pytest.raises(expected_type):
                await writer.has_commit_with_metadata({"k": "v"})


class TestHasBatchBeenCommitted:
    @parameterized.expand(
        [
            ("string_run_uuid_int_batch", "run-123", 5, True),
            ("zero_batch_index", "run-1", 0, False),
            ("member_of_a_set", "run-123", 7, True),
        ]
    )
    @pytest.mark.asyncio
    async def test_finds_the_commit_that_wrote_the_batch(
        self, _name: str, run_uuid: str, batch_index: int, expected: bool
    ):
        # A batch written alone is tagged with its index; one written as part of a set is listed
        # under `batch_indexes`. Missing either lets a redelivery merge the batch a second time.
        writer = _make_writer()
        table = MagicMock()
        table.history.return_value = [
            {"run_uuid": "run-123", "batch_index": "5"},
            {"run_uuid": "run-123", "batch_index": "6", "batch_indexes": "6,7,8"},
        ]
        with patch.object(writer._table, "get_delta_table", AsyncMock(return_value=table)):
            assert await writer.has_batch_been_committed(run_uuid, batch_index) is expected

    @parameterized.expand(
        [
            ("compaction_commits_do_not_use_up_the_window", [("OPTIMIZE", 120)], True),
            ("vacuum_commits_do_not_use_up_the_window", [("VACUUM END", 120)], True),
            ("data_commits_still_close_the_window", [("WRITE", 60)], False),
            ("recent_writes_ahead_of_a_long_compaction", [("WRITE", 49), ("OPTIMIZE", 100)], True),
        ]
    )
    @pytest.mark.asyncio
    async def test_finds_the_batch_behind_later_commits(
        self, _name: str, later: list[tuple[str, int]], expected: bool
    ) -> None:
        commits = [{"operation": operation} for operation, count in later for _ in range(count)] + [
            {"operation": "WRITE", "run_uuid": "run-1", "batch_index": "5"}
        ]
        writer = _make_writer()
        table = MagicMock()
        table.history = MagicMock(side_effect=lambda limit: commits[:limit])
        with patch.object(writer._table, "get_delta_table", AsyncMock(return_value=table)):
            assert await writer.has_batch_been_committed("run-1", 5) is expected
        assert table.history.call_count <= 3

    @pytest.mark.asyncio
    async def test_transient_history_read_error_is_wrapped_not_raised_raw(self):
        # Same guard as has_commit_with_metadata's equivalent test: this is the exact call path the
        # idempotency crash-recovery check (`is_batch_already_processed`) drives on a Redis miss, so a
        # raw transient blip here reaches error tracking as a bug instead of being retried silently.
        writer = _make_writer()
        table = MagicMock()
        table.history = MagicMock(side_effect=OSError("Connection timed out (os error 110)"))

        with patch.object(writer._table, "get_delta_table", AsyncMock(return_value=table)):
            with pytest.raises(TransientObjectStoreError):
                await writer.has_batch_been_committed("run-1", 5)

    @pytest.mark.asyncio
    async def test_permission_denied_history_read_error_is_not_classified_as_transient(self):
        # Same ordering guard as has_commit_with_metadata's equivalent case: a permanent privilege
        # refusal happens to share the "Generic S3 error" prefix the transient matcher accepts, so the
        # permission check must run first or this becomes a silently-retried blip.
        writer = _make_writer()
        table = MagicMock()
        table.history = MagicMock(
            side_effect=OSError("Generic S3 error: The operation lacked the necessary privileges to complete")
        )

        with patch.object(writer._table, "get_delta_table", AsyncMock(return_value=table)):
            with pytest.raises(ObjectStorePermissionDeniedError):
                await writer.has_batch_been_committed("run-1", 5)


class TestWriteToDeltalakeCommitMetadataPassThrough:
    """Covers that commit_metadata is forwarded to deltalake.write_deltalake as CommitProperties."""

    @parameterized.expand(
        [
            ("no_metadata", None, None),
            ("with_metadata", {"run_uuid": "abc", "batch_index": "2"}, {"run_uuid": "abc", "batch_index": "2"}),
        ]
    )
    @pytest.mark.asyncio
    async def test_full_refresh_passes_commit_properties(
        self,
        _name: str,
        commit_metadata: dict[str, str] | None,
        expected_custom_metadata: dict[str, str] | None,
    ):
        import pyarrow as pa

        helper = DeltaTableRef(resource_name="t", job=MagicMock(), logger=make_logger())
        data = pa.table({"id": [1, 2, 3]})
        mock_delta = MagicMock()
        mock_delta.schema = MagicMock(return_value=MagicMock(to_arrow=MagicMock(return_value=data.schema)))

        with (
            patch.object(helper, "get_delta_table", AsyncMock(return_value=mock_delta)),
            patch(f"{_WRITER_MODULE}.evolve_delta_schema", AsyncMock(return_value=mock_delta)),
            patch("deltalake.write_deltalake") as mock_write,
        ):
            await DeltaWriter(helper).write(
                data=data,
                write_type="full_refresh",
                should_overwrite_table=False,
                primary_keys=None,
                commit_metadata=commit_metadata,
            )

            assert mock_write.called
            _, kwargs = mock_write.call_args
            commit_properties = kwargs["commit_properties"]
            if expected_custom_metadata is None:
                assert commit_properties is None
            else:
                assert isinstance(commit_properties, deltalake.CommitProperties)
                assert commit_properties.custom_metadata == expected_custom_metadata


def _create_legacy_delta_table(path: str, *, partitioned: bool = False) -> deltalake.DeltaTable:
    """Seed a Delta table that mimics what the old dlt pipeline created:
    business columns plus NOT NULL _dlt_id and _dlt_load_id."""
    fields: list[pa.Field] = [
        pa.field("id", pa.int64()),
        pa.field("name", pa.string()),
        pa.field("_dlt_id", pa.string(), nullable=False),
        pa.field("_dlt_load_id", pa.string(), nullable=False),
    ]
    if partitioned:
        fields.append(pa.field(PARTITION_KEY, pa.string()))

    data_dict: dict[str, Any] = {
        "id": pa.array([1, 2]),
        "name": pa.array(["a", "b"]),
        "_dlt_id": pa.array(["id1", "id2"]),
        "_dlt_load_id": pa.array(["load1", "load1"]),
    }
    if partitioned:
        data_dict[PARTITION_KEY] = pa.array(["p0", "p0"])

    table = pa.table(data_dict, schema=pa.schema(fields))
    deltalake.write_deltalake(path, table, partition_by=PARTITION_KEY if partitioned else None)
    return deltalake.DeltaTable(path)


def _v3_batch(*, partitioned: bool = False) -> pa.Table:
    """Build an incoming batch the way pipeline_v3 does: no _dlt_* columns."""
    data_dict: dict[str, Any] = {"id": pa.array([3, 4]), "name": pa.array(["c", "d"])}
    if partitioned:
        data_dict[PARTITION_KEY] = pa.array(["p0", "p0"])
    return pa.table(data_dict)


class TestNullabilityDriftGuardOrder:
    """The nullability reset signal guards only the delta-rs MERGE fallback: deltalite
    relaxes a lying non-nullable column in the table metadata and writes, so it must
    receive the batch before the guard fires."""

    def _seed_non_nullable_table(self, path: str) -> deltalake.DeltaTable:
        schema = pa.schema(
            [
                pa.field("id", pa.int64(), nullable=False),
                pa.field("v", pa.int64(), nullable=False),
            ]
        )
        deltalake.write_deltalake(path, pa.table({"id": pa.array([1, 2]), "v": pa.array([1, 1])}, schema=schema))
        return deltalake.DeltaTable(path)

    def _null_carrying_batch(self) -> pa.Table:
        # Deliberately NOT passed through evolve_pyarrow_schema: its non-nullable
        # backfill would replace the nulls with defaults, and the guard exists exactly
        # for batches that bypass that preamble.
        return pa.table({"id": pa.array([2, 3], pa.int64()), "v": pa.array([None, 5], pa.int64())})

    @pytest.mark.asyncio
    async def test_merge_fallback_raises_reset_signal_on_null_in_non_nullable(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        self._seed_non_nullable_table(delta_path)
        helper = make_local_table_ref(delta_path)

        # Force the delta-rs MERGE fallback. deltalite now handles every keyed incremental
        # merge, so this path is only reached when deltalite declines or fails -- and the
        # MERGE would silently store the nulls under a schema that denies them, so the
        # guard must stop it with the reset signal instead.
        with (
            patch.object(DeltaWriter, "_write_via_deltalite", AsyncMock(return_value=False)),
            pytest.raises(SchemaColumnTypeChangedException, match="now contains nulls"),
        ):
            await DeltaWriter(helper).write(
                data=self._null_carrying_batch(),
                write_type="incremental",
                should_overwrite_table=False,
                primary_keys=["id"],
            )

    @pytest.mark.asyncio
    async def test_deltalite_write_bypasses_the_reset_signal(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        self._seed_non_nullable_table(delta_path)
        helper = make_local_table_ref(delta_path)

        # deltalite handled the batch (it relaxes the column itself), so the guard must
        # not fire -- firing here would reset tables deltalite can write fine.
        with patch.object(DeltaWriter, "_write_via_deltalite", AsyncMock(return_value=True)):
            result = await DeltaWriter(helper).write(
                data=self._null_carrying_batch(),
                write_type="incremental",
                should_overwrite_table=False,
                primary_keys=["id"],
            )
        assert result is not None


class TestLyingBatchNullability:
    """A source can declare a column NOT NULL and still send nulls in it (SQL sources build the
    batch schema from the source database's own is_nullable metadata). Every delta path rejects
    such a batch, so the writer has to correct the claim before any of them sees it."""

    def _lying_batch(self) -> pa.Table:
        return pa.table(
            {"id": [1, 2], "v": [None, 5]},
            schema=pa.schema(
                [
                    pa.field("id", pa.int64(), nullable=False),
                    pa.field("v", pa.int64(), nullable=False),
                ]
            ),
        )

    @pytest.mark.asyncio
    async def test_first_sync_creates_the_table_with_nullability_matching_its_data(self, tmp_path: Path) -> None:
        # Without the correction write_deltalake raises DeltaError ("declared as non-nullable but
        # contains null values") and the very first sync of the table fails.
        delta_path = str(tmp_path / "table")
        table_ref = make_local_table_ref(delta_path)

        await DeltaWriter(table_ref).write(
            data=self._lying_batch(),
            write_type="incremental",
            should_overwrite_table=False,
            primary_keys=["id"],
        )

        stored = deltalake.DeltaTable(delta_path)
        stored_schema = pyarrow_schema_from_arrow_exportable(stored.schema())
        assert {field.name: field.nullable for field in stored_schema} == {"id": False, "v": True}
        assert sorted(stored.to_pyarrow_table().column("v").to_pylist(), key=lambda x: (x is not None, x)) == [None, 5]

    @pytest.mark.asyncio
    async def test_incremental_merge_accepts_nulls_the_stored_column_allows(self, tmp_path: Path) -> None:
        # Without the correction delta-rs panics inside create_merge_builder (a pyo3
        # PanicException, not a DeltaError), so the merge cannot even be planned.
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(
            delta_path,
            pa.table(
                {"id": [1, 2], "v": [9, 9]},
                schema=pa.schema(
                    [
                        pa.field("id", pa.int64(), nullable=False),
                        pa.field("v", pa.int64(), nullable=True),
                    ]
                ),
            ),
        )
        table_ref = make_local_table_ref(delta_path)

        await DeltaWriter(table_ref).write(
            data=self._lying_batch(),
            write_type="incremental",
            should_overwrite_table=False,
            primary_keys=["id"],
        )

        stored = deltalake.DeltaTable(delta_path).to_pyarrow_table().to_pydict()
        assert dict(zip(stored["id"], stored["v"])) == {1: None, 2: 5}


class TestLegacyDltTableReconciliation:
    """Pipeline_v3 must handle dlt-created Delta tables with NOT NULL _dlt_* columns."""

    def test_raw_merge_rejects_missing_non_nullable_columns(self, tmp_path: Path) -> None:
        """Baseline: proves delta-rs rejects merges when non-nullable columns are absent
        from the source batch. This is the root cause of the production failures."""
        delta_path = str(tmp_path / "table")
        _create_legacy_delta_table(delta_path)
        batch = _v3_batch()
        dt = deltalake.DeltaTable(delta_path)

        with pytest.raises(Exception, match="(?i)(invalid data|non-nullable|validation|not found)"):
            dt.merge(
                source=batch,
                source_alias="source",
                target_alias="target",
                predicate="source.id = target.id",
            ).when_matched_update_all().when_not_matched_insert_all().execute()

    @pytest.mark.parametrize("partitioned", [False, True], ids=["flat", "partitioned"])
    @pytest.mark.asyncio
    async def test_incremental_merge_into_legacy_table(self, partitioned: bool, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        dt = _create_legacy_delta_table(delta_path, partitioned=partitioned)

        helper = make_local_table_ref(delta_path)
        batch = evolve_pyarrow_schema(_v3_batch(partitioned=partitioned), dt.schema())

        result = await DeltaWriter(helper).write(
            data=batch,
            write_type="incremental",
            should_overwrite_table=False,
            primary_keys=["id"],
        )

        final = result.to_pyarrow_table()
        assert final.num_rows == 4
        assert set(final.column("id").to_pylist()) == {1, 2, 3, 4}

        new_rows = final.filter(pc.is_in(final.column("id"), value_set=pa.array([3, 4])))
        assert all(v == "" for v in new_rows.column("_dlt_id").to_pylist())
        assert all(v == "" for v in new_rows.column("_dlt_load_id").to_pylist())

    @pytest.mark.asyncio
    async def test_append_to_legacy_table(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        dt = _create_legacy_delta_table(delta_path)

        helper = make_local_table_ref(delta_path)
        batch = evolve_pyarrow_schema(_v3_batch(), dt.schema())

        result = await DeltaWriter(helper).write(
            data=batch,
            write_type="append",
            should_overwrite_table=False,
            primary_keys=None,
        )

        final = result.to_pyarrow_table()
        assert final.num_rows == 4
        assert set(final.column("id").to_pylist()) == {1, 2, 3, 4}

    @pytest.mark.asyncio
    async def test_full_refresh_overwrite_on_legacy_table(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        dt = _create_legacy_delta_table(delta_path)

        helper = make_local_table_ref(delta_path)
        batch = evolve_pyarrow_schema(_v3_batch(), dt.schema())

        result = await DeltaWriter(helper).write(
            data=batch,
            write_type="full_refresh",
            should_overwrite_table=True,
            primary_keys=None,
        )

        final = result.to_pyarrow_table()
        assert final.num_rows == 2
        assert all(v == "" for v in final.column("_dlt_id").to_pylist())
        assert all(v == "" for v in final.column("_dlt_load_id").to_pylist())

    @pytest.mark.asyncio
    async def test_v3_native_table_still_merges(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        fields: list[pa.Field] = [pa.field("id", pa.int64()), pa.field("name", pa.string())]
        schema = pa.schema(fields)
        deltalake.write_deltalake(delta_path, pa.table({"id": [1, 2], "name": ["a", "b"]}, schema=schema))

        helper = make_local_table_ref(delta_path)
        batch = pa.table({"id": [3], "name": ["c"]})

        result = await DeltaWriter(helper).write(
            data=batch,
            write_type="incremental",
            should_overwrite_table=False,
            primary_keys=["id"],
        )

        final = result.to_pyarrow_table()
        assert final.num_rows == 3
        assert set(final.column("id").to_pylist()) == {1, 2, 3}

    @pytest.mark.asyncio
    async def test_incremental_merge_raises_when_primary_key_column_missing_from_batch(self, tmp_path: Path) -> None:
        """A configured primary key that no longer matches any column in the batch (e.g. a stale
        persisted key name after the source's schema changed) must fail clearly instead of building
        an empty merge predicate — delta-rs rejects an empty predicate with an opaque
        "sql parser error: Expected: an expression, found: EOF" DeltaError."""
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(delta_path, pa.table({"id": [1, 2], "name": ["a", "b"]}))

        helper = make_local_table_ref(delta_path)
        batch = pa.table({"name": ["c"]})

        with pytest.raises(MissingPrimaryKeysException):
            await DeltaWriter(helper).write(
                data=batch,
                write_type="incremental",
                should_overwrite_table=False,
                primary_keys=["id"],
            )

    @pytest.mark.asyncio
    async def test_incremental_merge_uses_fallback_key_when_primary_missing_from_batch(self, tmp_path: Path) -> None:
        """Some sources emit rows in more than one shape for the same table (e.g. a record
        sub-type that carries no `uuid`, only `id`). Configuring more than one primary key
        candidate must let a batch merge on whichever one it actually has, instead of raising
        MissingPrimaryKeysException just because the first-listed key is absent from this batch."""
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(
            delta_path,
            pa.table(
                {"uuid": ["u1"], "id": [None], "name": ["a"]},
                schema=pa.schema(
                    [
                        pa.field("uuid", pa.string()),
                        pa.field("id", pa.string()),
                        pa.field("name", pa.string()),
                    ]
                ),
            ),
        )

        helper = make_local_table_ref(delta_path)
        batch = pa.table({"id": ["2"], "name": ["b"]})

        result = await DeltaWriter(helper).write(
            data=batch,
            write_type="incremental",
            should_overwrite_table=False,
            primary_keys=["uuid", "id"],
        )

        final = result.to_pyarrow_table()
        assert final.num_rows == 2
        assert set(final.column("name").to_pylist()) == {"a", "b"}


class TestAppendDecimalReconciliation:
    """Appending a decimal column that outgrew decimal128 must reconcile to the stored type.

    A batch whose numeric column exceeds decimal128 is promoted to decimal256, which
    `evolve_pyarrow_schema` renders to text for the Delta write. Arrow emits scientific
    notation for scale-heavy zeros (e.g. '0E-18'), which delta-rs can't parse back into
    the stored decimal — an opaque, infinitely-retrying DeltaError on the append path.
    """

    def _seed_decimal_table(self, delta_path: str) -> deltalake.DeltaTable:
        table = pa.table(
            {"id": pa.array([1], type=pa.int64()), "amount": pa.array([Decimal("1.5")], type=pa.decimal128(38, 10))}
        )
        deltalake.write_deltalake(delta_path, table)
        return deltalake.DeltaTable(delta_path)

    @pytest.mark.asyncio
    async def test_scale_heavy_batch_is_rounded_to_stored_type(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        dt = self._seed_decimal_table(delta_path)
        helper = make_local_table_ref(delta_path)

        # Values fit decimal128's integer budget but carry more scale than the stored column,
        # so they land as decimal256 and evolve renders them to text (the zero as '0E-18').
        batch = evolve_pyarrow_schema(
            pa.table(
                {
                    "id": pa.array([2, 3], type=pa.int64()),
                    "amount": pa.array(
                        [Decimal("0.12345678901234567890"), Decimal("0E-18")], type=pa.decimal256(76, 20)
                    ),
                }
            ),
            dt.schema(),
        )
        assert pa.types.is_string(batch.schema.field("amount").type)

        result = await DeltaWriter(helper).write(
            data=batch, write_type="append", should_overwrite_table=False, primary_keys=None
        )

        final = result.to_pyarrow_table()
        assert final.schema.field("amount").type == pa.decimal128(38, 10)
        assert set(final.column("id").to_pylist()) == {1, 2, 3}
        assert Decimal("0") in final.column("amount").to_pylist()

    @pytest.mark.asyncio
    async def test_integer_overflow_batch_raises_clean_non_retryable(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        dt = self._seed_decimal_table(delta_path)
        helper = make_local_table_ref(delta_path)

        batch = evolve_pyarrow_schema(
            pa.table(
                {
                    "id": pa.array([2, 3], type=pa.int64()),
                    "amount": pa.array([Decimal("1" + "0" * 35 + ".5"), Decimal("0E-18")], type=pa.decimal256(76, 18)),
                }
            ),
            dt.schema(),
        )

        with pytest.raises(SchemaColumnTypeChangedException):
            await DeltaWriter(helper).write(
                data=batch, write_type="append", should_overwrite_table=False, primary_keys=None
            )


class TestFullRefreshDecimalReconciliation:
    """A later batch of a full_refresh (or first incremental) sync infers its own decimal type
    independently of earlier batches, same as the incremental-merge and append-continuation
    paths. Without reconciling to the table's already-established stored type before writing,
    a batch whose inferred scale is wider than the stored column hits delta-rs's merge-schema
    SchemaMismatchError, since schema_mode="merge" can't widen a stored column's scale in place.
    """

    @pytest.mark.asyncio
    async def test_wider_scale_batch_is_rounded_to_stored_type(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        # First batch establishes a narrower-scale decimal column, as independent per-batch
        # inference would.
        deltalake.write_deltalake(
            delta_path,
            pa.table(
                {"id": pa.array([1], type=pa.int64()), "amount": pa.array([Decimal("1.0")], type=pa.decimal128(4, 1))}
            ),
        )
        helper = make_local_table_ref(delta_path)

        # Second batch's own values infer a wider scale.
        batch = pa.table(
            {
                "id": pa.array([2], type=pa.int64()),
                "amount": pa.array([Decimal("2.23456")], type=pa.decimal128(8, 5)),
            }
        )

        result = await DeltaWriter(helper).write(
            data=batch, write_type="full_refresh", should_overwrite_table=False, primary_keys=None
        )

        final = result.to_pyarrow_table()
        assert final.schema.field("amount").type == pa.decimal128(4, 1)
        assert set(final.column("id").to_pylist()) == {1, 2}
        assert Decimal("2.2") in final.column("amount").to_pylist()


class TestSchemaEvolutionNullability:
    """A column added mid-table-lifetime always predates its own addition: every file the
    table already holds was written without it, so `optimize.compact()` must be able to
    treat those rows as null for that column. If schema evolution adds the column as NOT
    NULL — which happens whenever the batch that introduces it has no nulls, since delta-rs
    takes the new field's nullability straight from the incoming Arrow field — compaction
    later fails with "Non-nullable column '<name>' is missing from the physical schema"."""

    @pytest.mark.asyncio
    async def test_compact_survives_a_column_added_by_an_all_non_null_batch(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(delta_path, pa.table({"id": pa.array([1, 2], type=pa.int64())}))

        helper = make_local_table_ref(delta_path)

        # The incoming field is non-nullable because every value in *this* batch is
        # non-null — exactly how upstream Arrow construction infers it, unrelated to
        # whether the column can appear in prior or future batches.
        fields: list[pa.Field] = [pa.field("id", pa.int64()), pa.field("status", pa.string(), nullable=False)]
        batch_schema = pa.schema(fields)
        batch = pa.table(
            {"id": pa.array([3, 4], type=pa.int64()), "status": pa.array(["ok", "ok"])}, schema=batch_schema
        )

        result = await DeltaWriter(helper).write(
            data=batch, write_type="append", should_overwrite_table=False, primary_keys=None
        )
        status_field = next(f for f in result.schema().fields if f.name == "status")
        assert status_field.nullable is True

        table = await helper.get_delta_table()
        assert table is not None
        assert await DeltaMaintenance(helper)._compact(table) is True

        final = result.to_pyarrow_table()
        by_id = dict(zip(final.column("id").to_pylist(), final.column("status").to_pylist()))
        assert by_id == {1: None, 2: None, 3: "ok", 4: "ok"}


class TestIncrementalBatchDeduplication:
    """Duplicate PKs in a source batch must never reach the Delta write.

    `when_not_matched_insert_all` inserts every unmatched source row, so a batch with a
    repeated PK seeds duplicate rows in the table; every later merge then multi-matches
    those rows and the join blows up (the OOM loop seen with sources whose primary keys
    aren't actually unique).
    """

    @parameterized.expand(
        [
            ("unique_key", [{"id": [1, 2, 3], "k2": ["a", "a", "a"]}], ["id"], "last", [0, 1, 2]),
            ("unique_composite_key", [{"id": [1, 1, 2], "k2": ["a", "b", "a"]}], ["id", "k2"], "last", [0, 1, 2]),
            (
                "unique_across_chunks",
                [{"id": [1, 2], "k2": ["a", "a"]}, {"id": [3], "k2": ["a"]}],
                ["id"],
                "last",
                [0, 1, 2],
            ),
            ("null_in_one_composite_part", [{"id": [1, 1], "k2": [None, "a"]}], ["id", "k2"], "last", [0, 1]),
            ("repeated_key_keeps_last", [{"id": [1, 2, 1, 3], "k2": ["a", "a", "a", "a"]}], ["id"], "last", [1, 2, 3]),
            (
                "repeated_key_keeps_first",
                [{"id": [1, 2, 1, 3], "k2": ["a", "a", "a", "a"]}],
                ["id"],
                "first",
                [0, 1, 3],
            ),
            ("repeated_composite_key", [{"id": [1, 1, 1], "k2": ["a", "b", "a"]}], ["id", "k2"], "last", [1, 2]),
            (
                "repeated_across_chunks",
                [{"id": [1, 2], "k2": ["a", "a"]}, {"id": [2, 3], "k2": ["a", "a"]}],
                ["id"],
                "last",
                [0, 2, 3],
            ),
            ("null_keys_are_one_key", [{"id": [None, 1, None], "k2": ["a", "a", "a"]}], ["id"], "last", [1, 2]),
        ]
    )
    def test_first_per_pk_table(
        self,
        _name: str,
        chunks: list[dict[str, list[Any]]],
        keys: list[str],
        keep: Literal["first", "last"],
        kept_positions: list[int],
    ) -> None:
        table = pa.concat_tables(
            [pa.table({**chunk, "pos": range(offset, offset + len(chunk["id"]))}) for offset, chunk in _offsets(chunks)]
        )

        result = first_per_pk_table(table, keys, keep=keep)

        assert result.column("pos").to_pylist() == kept_positions
        # A batch without a repeated key must come back as it is, not as a copy of every row.
        assert (result is table) == (len(kept_positions) == table.num_rows)

    @parameterized.expand([("unique_keys", 0), ("one_repeated_key", 1)])
    def test_dedupe_holds_a_second_copy_only_when_a_key_repeats(self, _name: str, repeats: int) -> None:
        ids = list(range(2_000)) + list(range(repeats))
        table = pa.table({"id": ids, "payload": [f"{i:0>200}" for i in range(len(ids))]})
        before = pa.total_allocated_bytes()

        result = first_per_pk_table(table, ["id"], keep="last")

        copied = pa.total_allocated_bytes() - before
        assert result.num_rows == 2_000
        if repeats:
            assert copied > table.nbytes // 2
        else:
            assert copied < table.nbytes // 10

    @parameterized.expand(
        [
            ("one_partition", ["p0", "p0", "p0", "p0"]),
            ("key_moves_partition", ["p0", "p1", "p0", "p1"]),
            ("every_row_own_partition", ["p0", "p1", "p2", "p3"]),
        ]
    )
    def test_partition_keyed_pass_keeps_the_rows_of_a_key_only_pass(self, _name: str, partitions: list[str]) -> None:
        table = pa.table({"id": [1, 1, 2, 1], PARTITION_KEY: partitions, "pos": [0, 1, 2, 3]})

        key_only, _ = dedupe_incremental_batch(table, ["id"], use_partitioning=False)
        partition_keyed, _ = dedupe_incremental_batch(table, ["id"], use_partitioning=True)
        both, _ = dedupe_incremental_batch(partition_keyed, ["id"], use_partitioning=False)

        assert both.column("pos").to_pylist() == key_only.column("pos").to_pylist() == [2, 3]

    @pytest.mark.asyncio
    async def test_incremental_merge_dedupes_duplicate_source_rows(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(delta_path, pa.table({"id": [1], "name": ["old"]}))

        helper = make_local_table_ref(delta_path)
        # id=2 appears twice in one batch — without dedup both copies get inserted.
        batch = pa.table({"id": [1, 2, 2], "name": ["updated", "first_copy", "second_copy"]})

        result = await DeltaWriter(helper).write(
            data=batch,
            write_type="incremental",
            should_overwrite_table=False,
            primary_keys=["id"],
        )

        final = result.to_pyarrow_table().sort_by("id")
        assert final.column("id").to_pylist() == [1, 2]
        # The last occurrence of a duplicated key carries the freshest data.
        assert final.column("name").to_pylist() == ["updated", "second_copy"]
        cast(AsyncMock, helper._logger.awarning).assert_awaited_once()

    @pytest.mark.asyncio
    async def test_first_sync_append_dedupes_duplicate_source_rows(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")

        helper = make_local_table_ref(delta_path)
        batch = pa.table({"id": [1, 1], "name": ["first_copy", "second_copy"]})

        result = await DeltaWriter(helper).write(
            data=batch,
            write_type="incremental",
            should_overwrite_table=False,
            primary_keys=["id"],
        )

        final = result.to_pyarrow_table()
        assert final.column("id").to_pylist() == [1]
        assert final.column("name").to_pylist() == ["second_copy"]


def _offsets(chunks: list[dict[str, list[Any]]]) -> list[tuple[int, dict[str, list[Any]]]]:
    offsets: list[tuple[int, dict[str, list[Any]]]] = []
    start = 0
    for chunk in chunks:
        offsets.append((start, chunk))
        start += len(chunk["id"])
    return offsets


def _commit_operations(delta_path: str) -> list[str]:
    return [commit["operation"] for commit in deltalake.DeltaTable(delta_path).history()]


class TestCheckpointIntervalProperty:
    """Opening a table replays every commit after the last checkpoint, so a table left on delta-rs's
    default interval pays a long replay on every open. Every table has to carry the short interval:
    new ones from creation, existing ones from their next write."""

    @pytest.mark.parametrize(
        "write_type,primary_keys", [("incremental", ["id"]), ("append", None), ("full_refresh", None)]
    )
    @pytest.mark.asyncio
    async def test_first_sync_creates_the_table_with_the_property(
        self,
        write_type: Literal["incremental", "append", "full_refresh"],
        primary_keys: list[str] | None,
        tmp_path: Path,
    ) -> None:
        delta_path = str(tmp_path / "table")

        await DeltaWriter(make_local_table_ref(delta_path)).write(
            data=pa.table({"id": [1, 2]}),
            write_type=write_type,
            should_overwrite_table=False,
            primary_keys=primary_keys,
        )

        stored = deltalake.DeltaTable(delta_path)
        assert stored.metadata().configuration.get("delta.checkpointInterval") == "25"
        # Set at creation, so no separate metadata commit was needed.
        assert "SET TBLPROPERTIES" not in _commit_operations(delta_path)

    @pytest.mark.asyncio
    async def test_existing_table_gets_the_property_once(self, tmp_path: Path) -> None:
        # A table created before the property existed must pick it up, and a second write must not
        # spend another commit on it: each metadata commit is one more entry in the tail every open replays.
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(delta_path, pa.table({"id": [1]}))
        table_ref = make_local_table_ref(delta_path)

        for value in (2, 3):
            await DeltaWriter(table_ref).write(
                data=pa.table({"id": [value]}),
                write_type="append",
                should_overwrite_table=False,
                primary_keys=None,
            )

        assert deltalake.DeltaTable(delta_path).metadata().configuration.get("delta.checkpointInterval") == "25"
        assert _commit_operations(delta_path).count("SET TBLPROPERTIES") == 1

    @pytest.mark.asyncio
    async def test_a_persistently_failing_commit_is_swallowed_not_propagated(
        self, tmp_path: Path, mocker: MockerFixture
    ) -> None:
        # The data write has already committed by the time this runs, so a property commit that can
        # never succeed (an incompatible backend, an unexpected metadata shape, any bug in this path)
        # must not fail the write call it's attached to.
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(delta_path, pa.table({"id": [1]}))
        table = deltalake.DeltaTable(delta_path)
        mocker.patch.object(type(table.alter), "set_table_properties", side_effect=RuntimeError("boom"), create=True)

        result = await ensure_table_properties(table, make_logger())

        assert result is False

    @pytest.mark.asyncio
    async def test_a_metadata_read_failure_is_swallowed_not_propagated(
        self, tmp_path: Path, mocker: MockerFixture
    ) -> None:
        # The metadata read that decides whether a commit is even needed is in the same best-effort
        # boundary as the commit itself: the data write has already landed either way, so a failure
        # reading metadata must not propagate any more than a failed property commit does above.
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(delta_path, pa.table({"id": [1]}))
        table = deltalake.DeltaTable(delta_path)
        mocker.patch.object(type(table), "metadata", side_effect=RuntimeError("boom"))

        result = await ensure_table_properties(table, make_logger())

        assert result is False


def _rows(ids: list[int], payload_chars: int) -> pa.Table:
    # Random hex does not compress much, so the stored bytes per row stay near the payload size.
    return pa.table({"id": ids, "blob": [os.urandom(payload_chars).hex()[:payload_chars] for _ in ids]})


class TestWideRowTargetFileSize:
    @pytest.mark.parametrize(
        "write_type,primary_keys,payload_chars,existing_target,expected_target",
        [
            ("incremental", ["id"], 4000, None, str(16 * 1024 * 1024)),
            ("incremental", ["id"], 1, None, None),
            ("append", None, 4000, None, None),
            ("full_refresh", None, 4000, None, None),
            ("incremental", ["id"], 4000, str(64 * 1024 * 1024), str(64 * 1024 * 1024)),
        ],
        ids=[
            "wide_merge_table_gets_a_smaller_target",
            "narrow_merge_table_keeps_the_default",
            "wide_append_table_keeps_the_default",
            "wide_full_refresh_table_keeps_the_default",
            "hand_set_target_is_kept",
        ],
    )
    @pytest.mark.asyncio
    async def test_target_after_writes(
        self,
        write_type: Literal["incremental", "append", "full_refresh"],
        primary_keys: list[str] | None,
        payload_chars: int,
        existing_target: str | None,
        expected_target: str | None,
        tmp_path: Path,
    ) -> None:
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(
            delta_path,
            _rows(list(range(20)), payload_chars),
            configuration={"delta.targetFileSize": existing_target} if existing_target else None,
        )
        table_ref = make_local_table_ref(delta_path)

        # Local tables are far below the production size gates, so only those gates are lowered.
        with (
            patch(f"{_OPS_MODULE}.WIDE_ROW_MIN_TABLE_BYTES", 0),
            patch(f"{_OPS_MODULE}.WIDE_ROW_MIN_STORED_BYTES_PER_ROW", 1024),
        ):
            for ids in ([1, 2], [3, 4]):
                await DeltaWriter(table_ref).write(
                    data=_rows(ids, payload_chars),
                    write_type=write_type,
                    should_overwrite_table=False,
                    primary_keys=primary_keys,
                )

        configuration = deltalake.DeltaTable(delta_path).metadata().configuration
        assert configuration.get("delta.targetFileSize") == expected_target
        # The checkpoint property and the target land in one commit, and the second write adds none.
        assert _commit_operations(delta_path).count("SET TBLPROPERTIES") == 1


class TestCreateRaceWithExistingTable:
    """DeltaTable.create() defaults to mode="error", raising "table already exists at that
    location" whenever the destination is non-empty. get_delta_table() can report "no table
    yet" while one already exists there — e.g. a zombie Temporal activity attempt (heartbeat-
    timed-out but still running while its retry starts, same unfenced race this package's
    README documents for repartition) races another writer that already created it. write()
    must tolerate that race instead of failing the sync.
    """

    @pytest.mark.parametrize(
        "write_type,expected_ids",
        [("full_refresh", {2, 3}), ("append", {1, 2, 3})],
        ids=["full_refresh", "append"],
    )
    @pytest.mark.asyncio
    async def test_create_tolerates_a_table_already_created_by_a_racing_writer(
        self, write_type: str, expected_ids: set[int], tmp_path: Path
    ):
        delta_path = str(tmp_path / "table")
        # A concurrent writer (e.g. a zombie retry) has already created the table at this location.
        deltalake.write_deltalake(delta_path, pa.table({"id": [1]}))

        helper = make_local_table_ref(delta_path)
        real_get_delta_table = helper.get_delta_table
        calls = {"n": 0}

        async def flaky_first_check(**kwargs: Any):
            calls["n"] += 1
            return None if calls["n"] == 1 else await real_get_delta_table(**kwargs)

        batch = pa.table({"id": [2, 3]})

        with patch.object(helper, "get_delta_table", AsyncMock(side_effect=flaky_first_check)):
            result = await DeltaWriter(helper).write(
                data=batch,
                write_type=write_type,  # type: ignore[arg-type]
                should_overwrite_table=write_type == "full_refresh",
                primary_keys=None,
            )

        assert set(result.to_pyarrow_table().column("id").to_pylist()) == expected_ids


class TestFirstBatchOnAMissingTable:
    @pytest.mark.parametrize("write_type", ["full_refresh", "append", "incremental"])
    @pytest.mark.asyncio
    async def test_first_batch_probes_once_and_later_reads_see_each_commit(
        self, write_type: Literal["incremental", "full_refresh", "append"], tmp_path: Path
    ) -> None:
        delta_path = str(tmp_path / "table")
        helper = make_local_table_ref(delta_path)

        with patch.object(helper, "_open_delta_table", AsyncMock(side_effect=helper._open_delta_table)) as probe:
            # The loader reads the table before it hands the batch to the writer.
            assert await helper.get_delta_table() is None

            first = await DeltaWriter(helper).write(
                data=pa.table({"id": pa.array([1, 2], pa.int64())}),
                write_type=write_type,
                should_overwrite_table=True,
                primary_keys=["id"],
            )
            assert await helper.get_delta_table() is first
            assert first.version() == deltalake.DeltaTable(delta_path).version()

            await DeltaWriter(helper).write(
                data=pa.table({"id": pa.array([3], pa.int64())}),
                write_type=write_type,
                should_overwrite_table=False,
                primary_keys=["id"],
            )
            current = await helper.get_delta_table()

        assert probe.await_count == 1
        assert current is not None
        assert current.version() == deltalake.DeltaTable(delta_path).version()
        assert set(current.to_pyarrow_table().column("id").to_pylist()) == {1, 2, 3}

    @pytest.mark.parametrize(
        "should_overwrite_table, expected_ids",
        [(False, {1, 2, 9}), (True, {1, 2})],
        ids=["continuation_appends_to_it", "overwrite_replaces_it"],
    )
    @pytest.mark.asyncio
    async def test_table_created_by_another_writer_after_the_probe(
        self, should_overwrite_table: bool, expected_ids: set[int], tmp_path: Path
    ) -> None:
        delta_path = str(tmp_path / "table")
        helper = make_local_table_ref(delta_path)
        assert await helper.get_delta_table() is None
        deltalake.write_deltalake(delta_path, pa.table({"id": pa.array([9], pa.int64())}))

        result = await DeltaWriter(helper).write(
            data=pa.table({"id": pa.array([1, 2], pa.int64())}),
            write_type="incremental",
            should_overwrite_table=should_overwrite_table,
            primary_keys=["id"],
        )

        assert set(result.to_pyarrow_table().column("id").to_pylist()) == expected_ids


class TestUnpartitionedTableWithPartitionKeyColumn:
    """A Delta table can carry `_ph_partition_key` in its schema while its
    partition_columns metadata is empty `[]` — e.g. the SchemaMismatchError fallback in
    DeltaWriter.write rewrites with partition_by=None while the column is still in the
    data, or evolve_pyarrow_schema re-adds the column to a batch headed for an
    unpartitioned table. DeltaWriter.write derives partitioning from column *presence*,
    so it then passes partition_by=_ph_partition_key against a table delta-rs considers
    unpartitioned and raises:
        "Specified table partitioning does not match table partitioning: expected: [], got: [_ph_partition_key]"
    """

    def _seed_unpartitioned_table_with_partition_column(self, delta_path: str) -> None:
        # _ph_partition_key is a plain column; the table is NOT partitioned by it.
        deltalake.write_deltalake(
            delta_path,
            pa.table({"id": pa.array([1, 2]), PARTITION_KEY: pa.array(["p0", "p0"])}),
            partition_by=None,
        )
        dt = deltalake.DeltaTable(delta_path)
        assert dt.metadata().partition_columns == []
        assert PARTITION_KEY in dt.schema().to_arrow().names

    @pytest.mark.parametrize(
        "write_type,primary_keys,should_overwrite,expected_ids",
        [
            # append/incremental keep the existing rows; full_refresh overwrites them. Each
            # routes through a distinct write branch, all of which previously raised against
            # the unpartitioned-but-column-present table.
            ("append", None, False, {1, 2, 3, 4}),
            ("incremental", ["id"], False, {1, 2, 3, 4}),
            ("full_refresh", None, True, {2, 3, 4}),
        ],
        ids=["append", "incremental_merge", "full_refresh_overwrite"],
    )
    @pytest.mark.asyncio
    async def test_write_does_not_partition_unpartitioned_table(
        self,
        write_type: str,
        primary_keys: list[str] | None,
        should_overwrite: bool,
        expected_ids: set[int],
        tmp_path: Path,
    ) -> None:
        delta_path = str(tmp_path / "table")
        self._seed_unpartitioned_table_with_partition_column(delta_path)

        helper = make_local_table_ref(delta_path)
        # id=2 already exists (merge updates it); id=3,4 are new.
        batch = pa.table({"id": pa.array([2, 3, 4]), PARTITION_KEY: pa.array(["p0", "p0", "p0"])})

        result = await DeltaWriter(helper).write(
            data=batch,
            write_type=write_type,  # type: ignore[arg-type]
            should_overwrite_table=should_overwrite,
            primary_keys=primary_keys,
        )

        final = result.to_pyarrow_table()
        assert set(final.column("id").to_pylist()) == expected_ids
        # The table stays unpartitioned — we don't fight its existing layout.
        assert result.metadata().partition_columns == []


class TestWriteMisalignedDecimalEndToEnd:
    """Writes a misaligned-decimal batch through the real delta-rs write path. Without the
    realignment guard, delta-rs would abort the process; with it, the write succeeds."""

    @pytest.mark.parametrize(
        "write_type,should_overwrite",
        [("full_refresh", True), ("append", False), ("incremental", False)],
    )
    @pytest.mark.asyncio
    async def test_write_misaligned_decimal_to_local_delta(
        self, write_type: str, should_overwrite: bool, tmp_path: Path
    ) -> None:
        delta_path = str(tmp_path / "table")
        # Seed the table so incremental/append have an existing target to write into.
        deltalake.write_deltalake(
            delta_path,
            pa.table({"id": pa.array([1, 2]), "amount": decimal_array([5, 6], misaligned=False)}),
        )

        helper = make_local_table_ref(delta_path)
        batch = pa.table({"id": pa.array([3, 4]), "amount": decimal_array([7, 8], misaligned=True)})
        assert table_is_misaligned(batch) is True

        result = await DeltaWriter(helper).write(
            data=batch,
            write_type=write_type,  # type: ignore[arg-type]
            should_overwrite_table=should_overwrite,
            primary_keys=["id"] if write_type == "incremental" else None,
        )

        final = result.to_pyarrow_table()
        amounts = set(final.column("amount").to_pylist())
        if should_overwrite:
            assert set(final.column("id").to_pylist()) == {3, 4}
        else:
            assert {3, 4}.issubset(set(final.column("id").to_pylist()))
            assert {7, 8}.issubset(amounts)


class TestNullSafeMergePredicate:
    """The incremental-merge match must be NULL-safe.

    Regression for the duplicate-accumulation bug found by the deltalite shadow canary: composite
    keys with nullable columns (e.g. GoogleAds report resources keyed on `segments.*`) matched with
    bare `source.c = target.c` never match on NULL (`NULL = NULL` is NULL), so the row is re-inserted
    on every incremental sync and the table silently grows.
    """

    def test_predicate_ops_are_null_safe(self):
        assert _merge_predicate_ops(["id", "seg"]) == [
            "(source.id IS NOT DISTINCT FROM target.id)",
            "(source.seg IS NOT DISTINCT FROM target.seg)",
        ]

    @staticmethod
    def _seed_then_merge(path: Path, predicate_ops: list[str]) -> pa.Table:
        # Seed one row whose composite key has a NULL component, then merge the same key with a new value.
        seed = pa.table(
            {
                "id": pa.array([1], pa.int64()),
                "seg": pa.array([None], pa.string()),
                "val": pa.array(["a"], pa.string()),
            }
        )
        deltalake.write_deltalake(str(path), seed, mode="overwrite")
        source = pa.table(
            {
                "id": pa.array([1], pa.int64()),
                "seg": pa.array([None], pa.string()),
                "val": pa.array(["b"], pa.string()),
            }
        )
        (
            deltalake.DeltaTable(str(path))
            .merge(source=source, source_alias="source", target_alias="target", predicate=" AND ".join(predicate_ops))
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute()
        )
        return deltalake.DeltaTable(str(path)).to_pyarrow_table()

    def test_null_composite_key_row_matches_instead_of_duplicating(self, tmp_path):
        result = self._seed_then_merge(tmp_path / "safe", _merge_predicate_ops(["id", "seg"]))
        assert result.num_rows == 1
        assert result.column("val").to_pylist() == ["b"]

    def test_non_null_key_still_matches(self, tmp_path):
        # The null-safe form must not change behaviour for ordinary (non-NULL) keys.
        seed = pa.table({"id": pa.array([1], pa.int64()), "seg": pa.array(["MOBILE"]), "val": pa.array(["a"])})
        deltalake.write_deltalake(str(tmp_path / "nn"), seed, mode="overwrite")
        source = pa.table({"id": pa.array([1], pa.int64()), "seg": pa.array(["MOBILE"]), "val": pa.array(["b"])})
        (
            deltalake.DeltaTable(str(tmp_path / "nn"))
            .merge(
                source=source,
                source_alias="source",
                target_alias="target",
                predicate=" AND ".join(_merge_predicate_ops(["id", "seg"])),
            )
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute()
        )
        result = deltalake.DeltaTable(str(tmp_path / "nn")).to_pyarrow_table()
        assert result.num_rows == 1
        assert result.column("val").to_pylist() == ["b"]

    def test_bare_equality_duplicates_null_key_row(self, tmp_path):
        # Documents the pre-fix behaviour the null-safe predicate corrects.
        result = self._seed_then_merge(tmp_path / "unsafe", ["source.id = target.id", "source.seg = target.seg"])
        assert result.num_rows == 2


class TestDeltaliteWritePath:
    """deltalite performs every keyed incremental merge, with a hard fallback to the delta-rs MERGE
    so a deltalite failure can never fail a sync."""

    @pytest.fixture(autouse=True)
    def _preload_write_metrics(self):
        # _write_via_deltalite lazily imports the pipeline_v3 metrics module. These tests fake the
        # `deltalite` module via patch.dict(sys.modules, ...), which on exit restores the enter-time
        # snapshot and thus evicts any module first imported *inside* the block. If the metrics module
        # were first loaded there, the next test would re-execute it and hit "Duplicated timeseries" in
        # the global Prometheus registry. Loading it here (at setup, before any patch.dict) keeps it in
        # the snapshot so it survives. Imported at runtime — not module top — to keep the heavy
        # pipeline_v3 chain off collection.
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load import (  # noqa: F401
            metrics,
        )

    def _helper(self) -> DeltaTableRef:
        return DeltaTableRef(resource_name="t", job=MagicMock(team_id=2, schema_id="sch-1"), logger=make_logger())

    async def _call(self, helper: DeltaTableRef) -> bool:
        return await DeltaWriter(helper)._write_via_deltalite(
            existing_delta_table=MagicMock(),
            data=pa.table({"id": pa.array([1], pa.int64())}),
            normalized_primary_keys=["id"],
            use_partitioning=False,
            commit_metadata={"run_uuid": "abc"},
        )

    @pytest.mark.asyncio
    async def test_skips_without_primary_keys(self):
        # No primary keys => nothing to key an upsert on; fall back to the delta-rs MERGE.
        wrote = await DeltaWriter(self._helper())._write_via_deltalite(
            existing_delta_table=MagicMock(),
            data=pa.table({"id": pa.array([1], pa.int64())}),
            normalized_primary_keys=[],
            use_partitioning=False,
            commit_metadata=None,
        )
        assert wrote is False

    def test_write_stats_flattens_scalar_getters_only(self):
        # Enumerates scalar attributes (so future crate fields flow through) and drops methods/non-scalars.
        stats = SimpleNamespace(
            version=7,
            rows_inserted=2,
            files_added=1,
            _private=9,
            pk_index_write_failed=False,
            pk_index_fallbacks={"ordinal": 3, "stale": 1, "nested": {"x": 1}},
        )
        stats.helper = lambda: None  # callable attribute must be ignored
        assert _deltalite_write_stats(stats) == {
            "version": 7,
            "rows_inserted": 2,
            "files_added": 1,
            "pk_index_write_failed": False,
            "pk_index_fallbacks_ordinal": 3,
            "pk_index_fallbacks_stale": 1,
        }

    async def _upsert_through_fake_deltalite(
        self, helper: DeltaTableRef, stats: SimpleNamespace, batches: int = 1
    ) -> MagicMock:
        fake_table = MagicMock()
        fake_table.upsert.return_value = stats
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = fake_table
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={}),
            patch(f"{DeltaWriter.__module__}._delta_table_identity", return_value=None),
        ):
            for _ in range(batches):
                assert await self._call(helper) is True
        return fake_table

    @parameterized.expand(
        [
            ("off", "off", 8, "off", 8),
            ("write", "write", 8, "write", 8),
            ("shadow", "shadow", 8, "shadow", 8),
            ("on", "on", 8, "on", 8),
            ("missing_flag", None, 8, "off", 8),
            ("unknown_variant", "turbo", 8, "off", 8),
            ("flag_error", RuntimeError("flags down"), 8, "off", 8),
            ("partitions_set_back_to_two", "on", 2, "on", 2),
            ("partitions_below_one", "on", 0, "on", 1),
        ]
    )
    @pytest.mark.asyncio
    async def test_every_upsert_of_a_sync_takes_its_pk_index_mode_and_partitions(
        self, _name: str, flag_result: Any, partitions: int, expected_mode: str, expected_partitions: int
    ):
        logger = make_logger()
        helper = DeltaTableRef(
            resource_name="t", job=MagicMock(id="job-1", team_id=2, schema_id="sch-1"), logger=logger
        )
        flag = MagicMock(side_effect=flag_result) if isinstance(flag_result, Exception) else MagicMock()
        flag.return_value = flag_result
        with (
            patch.object(pk_index, "team_flag_variant", flag),
            patch.object(pk_index, "capture_exception"),
            override_settings(DATA_WAREHOUSE_DELTALITE_MAX_PARALLEL_PARTITIONS=partitions),
        ):
            fake_table = await self._upsert_through_fake_deltalite(helper, SimpleNamespace(version=5), batches=3)

        flag.assert_called_once()
        assert [call.kwargs["pk_index"] for call in fake_table.upsert.call_args_list] == [expected_mode] * 3
        assert [call.kwargs["max_parallel_partitions"] for call in fake_table.upsert.call_args_list] == [
            expected_partitions
        ] * 3
        assert "match_across_partitions" not in fake_table.upsert.call_args.kwargs
        # Shadow mode compares every file with the index, so a probe-cache hit must not decide it.
        assert fake_table.upsert.call_args.kwargs.get("use_probe_cache", True) is (expected_mode != "shadow")
        assert ("pk_index_shadow_compared_files" in logger.ainfo.call_args.kwargs) is (expected_mode == "shadow")
        assert logger.ainfo.call_args.kwargs["pk_index_mode"] == expected_mode

    @parameterized.expand([("false_negatives", 2), ("no_false_negatives", 0)])
    @pytest.mark.asyncio
    async def test_forwards_pk_index_stats_to_logs_and_metrics(self, _name: str, false_negatives: int) -> None:
        from prometheus_client import REGISTRY

        def sample(name: str, labels: dict[str, str] | None = None) -> float:
            return REGISTRY.get_sample_value(f"warehouse_load_deltalite_pk_index_{name}", labels or {}) or 0.0

        schema_id = f"sch-{_name}"
        false_negative_counter = "warehouse_load_deltalite_pk_index_shadow_false_negatives_total"
        before_false_negatives = REGISTRY.get_sample_value(false_negative_counter)
        assert before_false_negatives is not None
        before = {
            "skipped": sample("files_total", {"mode": "shadow", "decision": "skipped"}),
            "fallback": sample("fallbacks_total", {"reason": "ordinal"}),
            "write_failed": sample("write_failures_total", {"mode": "shadow"}),
            "false_positives": sample("shadow_false_positives_total"),
        }
        stats = SimpleNamespace(
            version=5,
            files_index_hit=1,
            files_index_skipped=7,
            files_index_unknown=0,
            pk_index_write_failed=True,
            pk_index_shadow_false_negatives=false_negatives,
            pk_index_shadow_false_positives=1,
            pk_index_fallbacks={"ordinal": 3},
        )
        logger = make_logger()
        helper = DeltaTableRef(
            resource_name="t", job=MagicMock(id=f"job-{_name}", team_id=2, schema_id=schema_id), logger=logger
        )
        with patch.object(pk_index, "team_flag_variant", return_value="shadow"):
            await self._upsert_through_fake_deltalite(helper, stats)

        log_kwargs = logger.ainfo.call_args.kwargs
        assert (log_kwargs["team_id"], log_kwargs["schema_id"]) == (2, schema_id)
        assert log_kwargs["pk_index_shadow_false_negatives"] == false_negatives
        assert log_kwargs["pk_index_fallbacks_ordinal"] == 3
        assert log_kwargs["files_index_skipped"] == 7
        assert log_kwargs["pk_index_shadow_compared_files"] == 8
        assert sample("files_total", {"mode": "shadow", "decision": "skipped"}) == before["skipped"] + 7
        assert sample("fallbacks_total", {"reason": "ordinal"}) == before["fallback"] + 3
        assert sample("write_failures_total", {"mode": "shadow"}) == before["write_failed"] + 1
        assert sample("shadow_false_positives_total") == before["false_positives"] + 1
        assert REGISTRY.get_sample_value(false_negative_counter) == before_false_negatives + false_negatives

    def test_unreadable_post_commit_stats_are_ignored(self):
        class UnreadableStats:
            @property
            def version(self) -> int:
                raise RuntimeError("stats unavailable")

            @property
            def files_added(self) -> int:
                raise RuntimeError("stats unavailable")

        stats = UnreadableStats()
        assert _committed_version(stats) is None
        assert _committed_file_count_change(stats) is None

    @parameterized.expand(
        [
            ("row_group_cap_on", 16 * 1024 * 1024, 16 * 1024 * 1024, True),
            ("row_group_cap_off", 0, None, True),
            ("negative_cap_is_off", -1, None, True),
            ("probe_cache_off", 16 * 1024 * 1024, 16 * 1024 * 1024, False),
        ]
    )
    @pytest.mark.asyncio
    async def test_writes_via_deltalite_when_enabled(
        self, _name: str, row_group_cap: int, expected_max_row_group_bytes: int | None, probe_cache: bool
    ):
        logger = make_logger()  # captured so we can inspect the structured log without hitting the typed attr
        helper = DeltaTableRef(resource_name="t", job=MagicMock(team_id=2, schema_id="sch-1"), logger=logger)
        existing = MagicMock()
        existing.version.return_value = 4
        # SimpleNamespace stands in for the pyo3 UpsertStats: predictable scalar getters for the structured log.
        fake_stats = SimpleNamespace(
            version=5, partitions_touched=1, rows_inserted=3, rows_updated=2, rows_copied=10, null_pk_rows=0
        )
        fake_table = MagicMock()
        fake_table.upsert.return_value = fake_stats
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = fake_table
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={"AWS_REGION": "us-east-1"}),
            override_settings(
                DATA_WAREHOUSE_DELTALITE_MAX_ROW_GROUP_BYTES=row_group_cap,
                DATA_WAREHOUSE_DELTALITE_PROBE_CACHE=probe_cache,
            ),
        ):
            wrote = await DeltaWriter(helper)._write_via_deltalite(
                existing_delta_table=existing,
                data=pa.table({"id": pa.array([1], pa.int64())}),
                normalized_primary_keys=["id"],
                use_partitioning=True,
                commit_metadata={"run_uuid": "abc"},
            )
        assert wrote is True
        fake_deltalite.DeltaLiteTable.open.assert_called_once_with("s3://b/t", {"AWS_REGION": "us-east-1"})
        fake_table.upsert.assert_called_once()
        assert fake_table.upsert.call_args.kwargs["max_row_group_bytes"] == expected_max_row_group_bytes
        assert "isolate_source_rows" not in fake_table.upsert.call_args.kwargs
        # The default leaves the argument out, so a deltalite build without it still works.
        assert fake_table.upsert.call_args.kwargs.get("use_probe_cache", True) is probe_cache
        assert ("use_probe_cache" in fake_table.upsert.call_args.kwargs) is not probe_cache
        # PARTITION_KEY is passed as the partition arg when the table is partitioned.
        assert fake_table.upsert.call_args.args[2] == PARTITION_KEY
        # The delta-rs handle is not refreshed on the write path (a log listing per batch); the ref
        # knows the version deltalite reached and catches the handle up on its next read.
        existing.update_incremental.assert_not_called()
        assert helper.latest_known_version(existing) == 5
        # The commit is logged with the UpsertStats fields as structured keys + a duration, so it's parseable.
        logger.ainfo.assert_called_once()
        log_kwargs = logger.ainfo.call_args.kwargs
        assert log_kwargs["version"] == 5
        assert log_kwargs["rows_inserted"] == 3
        assert log_kwargs["partitions_touched"] == 1
        assert "duration_ms" in log_kwargs

    @pytest.mark.parametrize("row_group_cap", [256 * 1024, 0], ids=["row_group_cap_on", "row_group_cap_off"])
    @pytest.mark.asyncio
    async def test_row_group_cap_reaches_the_real_upsert_and_compaction(
        self, row_group_cap: int, tmp_path: Path
    ) -> None:
        payload = random.Random(0).randbytes
        delta_path = str(tmp_path / "table")
        deltalake.write_deltalake(delta_path, pa.table({"id": pa.array([0], pa.int64()), "v": [payload(32 * 1024)]}))
        helper = make_local_table_ref(delta_path)
        batch = pa.table({"id": pa.array(range(1, 49), pa.int64()), "v": [payload(32 * 1024) for _ in range(48)]})

        def row_group_sizes() -> list[int]:
            sizes = []
            for uri in deltalake.DeltaTable(delta_path).file_uris():
                metadata = pq.ParquetFile(uri).metadata
                for index in range(metadata.num_row_groups):
                    row_group = metadata.row_group(index)
                    sizes.append(sum(row_group.column(c).total_compressed_size for c in range(row_group.num_columns)))
            return sizes

        with override_settings(DATA_WAREHOUSE_DELTALITE_MAX_ROW_GROUP_BYTES=row_group_cap):
            wrote = await DeltaWriter(helper)._write_via_deltalite(
                existing_delta_table=deltalake.DeltaTable(delta_path),
                data=batch,
                normalized_primary_keys=["id"],
                use_partitioning=False,
                commit_metadata=None,
            )
            assert wrote is True
            after_upsert = row_group_sizes()
            compacted = await DeltaMaintenance(helper)._compact_with_deltalite(deltalake.DeltaTable(delta_path))
            assert compacted is True
            after_compaction = row_group_sizes()

        batch_bytes = 48 * 32 * 1024
        if row_group_cap:
            # The cap is checked between written batches, so a row group passes it by at most one batch.
            for sizes in (after_upsert, after_compaction):
                assert len(sizes) > 2 and max(sizes) <= 2 * row_group_cap
        else:
            assert max(after_upsert) >= batch_bytes and len(after_compaction) == 1
        assert deltalake.DeltaTable(delta_path).to_pyarrow_table().num_rows == 49

    @pytest.mark.asyncio
    async def test_sizes_the_upsert_by_the_files_it_rewrites(self, tmp_path: Path):
        existing_data = pa.table(
            {"id": pa.array([1, 2, 101], pa.int64()), PARTITION_KEY: ["a", "a", "b"], "v": ["x", "y", "z"]}
        )
        deltalake.write_deltalake(str(tmp_path), existing_data, partition_by=PARTITION_KEY)
        existing = deltalake.DeltaTable(str(tmp_path))
        partition_a_bytes = next(
            size
            for path, size in existing._table.get_add_file_sizes().items()
            if path.startswith(f"{PARTITION_KEY}=a/")
        )
        logger = make_logger()
        helper = DeltaTableRef(resource_name="t", job=MagicMock(team_id=2, schema_id="sch-1"), logger=logger)
        fake_table = MagicMock()
        fake_table.upsert.return_value = SimpleNamespace(version=2, rows_inserted=0, rows_updated=1, rows_copied=1)
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = fake_table
        pod = MagicMock()
        pod.limit_mb.return_value = 30_000.0
        pod.current_mb.return_value = 1_000.0
        governor = MemoryGovernor(
            GovernorConfig(mode="enforce", safety=1.0, reserve_mb=0.0, max_concurrent=15),
            pod,
            rss_sampler=RssPeakSampler(3600.0, read_rss_mb=iter([500.0, 650.0]).__next__),
        )
        reset_governor_for_tests(governor)
        try:
            with (
                patch.dict("sys.modules", {"deltalite": fake_deltalite}),
                patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
                patch.object(helper, "_get_credentials", return_value={}),
                # A fresh open keeps the fake deltalite handle out of the process-wide handle cache.
                patch(f"{DeltaWriter.__module__}._delta_table_identity", return_value=None),
            ):
                wrote = await DeltaWriter(helper)._write_via_deltalite(
                    existing_delta_table=existing,
                    data=pa.table({"id": pa.array([2], pa.int64()), PARTITION_KEY: ["a"], "v": ["w"]}),
                    normalized_primary_keys=["id"],
                    use_partitioning=True,
                    commit_metadata=None,
                )
        finally:
            reset_governor_for_tests(None)
        assert wrote is True
        log_kwargs = logger.ainfo.call_args.kwargs
        assert (log_kwargs["governor_rewrite_files"], log_kwargs["governor_columns"]) == (1, 3)
        assert log_kwargs["governor_rewrite_total_mb"] == round(partition_a_bytes / (1024 * 1024), 1)
        assert log_kwargs["governor_max_row_group_mb"] == round(partition_a_bytes / (1024 * 1024), 1)
        assert log_kwargs["governor_reader_mb"] is not None and log_kwargs["governor_writer_mb"] is not None
        assert log_kwargs["governor_reserved_slots"] is not None and log_kwargs["governor_wait_ms"] == 0
        # (1, 8) is already the widest plan here, so nothing is borrowed.
        assert (log_kwargs["governor_borrow_mpp"], log_kwargs["governor_borrow_applied"]) == (None, False)
        # The measured peak sits next to the prediction, with the concurrency to filter solo runs.
        assert (log_kwargs["governor_peak_rss_mb"], log_kwargs["governor_rss_delta_mb"]) == (650.0, 150.0)
        assert log_kwargs["governor_concurrent_upserts"] == log_kwargs["governor_max_concurrent_upserts"] == 1
        assert "governor_observed_delta_mb" not in log_kwargs
        upsert_kwargs = fake_table.upsert.call_args.kwargs
        assert (upsert_kwargs["max_parallel_partitions"], upsert_kwargs["max_parallel_files"]) == (1, 8)
        assert upsert_kwargs["max_fetch_bytes"] == 128 * 1024 * 1024

    @pytest.mark.asyncio
    async def test_falls_back_when_deltalite_raises(self):
        helper = self._helper()
        fake_table = MagicMock()
        fake_table.upsert.side_effect = RuntimeError("commit conflict, retries exhausted")
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = fake_table
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={}),
        ):
            wrote = await self._call(helper)
        assert wrote is False  # deltalite blew up -> caller falls through to the delta-rs MERGE

    @parameterized.expand(
        [
            ("under_budget", {"a": 100, "b": 200}, None, False, "fallback"),
            ("over_budget", {"a": 100, "b": 900}, None, True, "fallback_refused"),
            ("untouched_partition_is_ignored", {"a": 100, "b": 900}, None, False, "fallback"),
            ("size_unknown", None, RuntimeError("log unreadable"), False, "fallback"),
        ]
    )
    @pytest.mark.asyncio
    async def test_fallback_is_refused_above_the_merge_budget(
        self, name: str, sizes: dict | None, measure_error: Exception | None, refused: bool, outcome: str
    ):
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
            DELTALITE_WRITE_TOTAL,
        )

        helper = self._helper()
        fake_table = MagicMock()
        deltalite_error = RuntimeError("commit conflict, retries exhausted")
        fake_table.upsert.side_effect = deltalite_error
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = fake_table
        touched = ["b"] if name == "over_budget" else ["a"]
        data = pa.table({"id": pa.array([1], pa.int64()), PARTITION_KEY: touched})
        before = DELTALITE_WRITE_TOTAL.labels(outcome=outcome)._value.get()
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={}),
            patch(f"{_REPARTITION_MODULE}.measure_partition_bytes", side_effect=measure_error, return_value=sizes),
            patch(f"{_CONTROLLER_MODULE}.target_partition_bytes", return_value=500),
        ):
            write = DeltaWriter(helper)._write_via_deltalite(
                existing_delta_table=MagicMock(),
                data=data,
                normalized_primary_keys=["id"],
                use_partitioning=True,
                commit_metadata=None,
            )
            if refused:
                with pytest.raises(DeltaliteFallbackRefusedError) as exc_info:
                    await write
                assert exc_info.value.__cause__ is deltalite_error
            else:
                assert await write is False
        assert DELTALITE_WRITE_TOTAL.labels(outcome=outcome)._value.get() == before + 1

    @pytest.mark.asyncio
    async def test_no_size_check_when_deltalite_succeeds(self):
        helper = self._helper()
        fake_table = MagicMock()
        fake_table.upsert.return_value = SimpleNamespace(version=5)
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = fake_table
        existing = MagicMock()
        existing.version.return_value = 4
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={}),
            patch(f"{_REPARTITION_MODULE}.measure_partition_bytes") as measure,
        ):
            wrote = await DeltaWriter(helper)._write_via_deltalite(
                existing_delta_table=existing,
                data=pa.table({"id": pa.array([1], pa.int64())}),
                normalized_primary_keys=["id"],
                use_partitioning=False,
                commit_metadata=None,
            )
        assert wrote is True
        measure.assert_not_called()

    @parameterized.expand([("log",), ("metric",)])
    @pytest.mark.asyncio
    async def test_post_commit_failure_does_not_fall_back(self, failing_step: str):
        # Once the upsert commits, NO post-commit step (log, metric) may raise into the caller — that
        # would return False / bubble up and re-run the MERGE on top of deltalite's commit.
        logger = make_logger()  # set the side effect on the mock before it becomes the typed _logger attr
        existing = MagicMock()
        existing.version.return_value = 4
        if failing_step == "log":
            logger.ainfo.side_effect = RuntimeError("post-commit log boom")
        helper = DeltaTableRef(resource_name="t", job=MagicMock(team_id=2, schema_id="sch-1"), logger=logger)
        fake_table = MagicMock()
        fake_table.upsert.return_value = MagicMock(version=5, rows_inserted=1, rows_updated=0, rows_copied=0)
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = fake_table
        metrics_module = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics"
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={}),
            patch(f"{metrics_module}.DELTALITE_WRITE_TOTAL") as write_total,
        ):
            if failing_step == "metric":
                write_total.labels.side_effect = RuntimeError("post-commit metric boom")
            wrote = await DeltaWriter(helper)._write_via_deltalite(
                existing_delta_table=existing,
                data=pa.table({"id": pa.array([1], pa.int64())}),
                normalized_primary_keys=["id"],
                use_partitioning=False,
                commit_metadata=None,
            )
        assert wrote is True  # committed; the post-commit failure is swallowed
        fake_table.upsert.assert_called_once()
        # The commit is recorded on the ref before any best-effort step, so a failure there cannot
        # leave a later reader on the pre-commit snapshot.
        assert helper.latest_known_version(existing) == 5


class TestWriteAfterDeltaliteCommit:
    """`write` hands back the delta-rs handle without refreshing it after deltalite commits; the ref
    catches the handle up once, on the first read that asks for the current snapshot."""

    @pytest.mark.asyncio
    async def test_write_skips_the_refresh_and_the_next_read_pays_it_once(self, tmp_path: Path) -> None:
        delta_path = str(tmp_path / "table")
        # Created with the table properties already set, so the write's tail makes no commit of its own.
        deltalake.write_deltalake(
            delta_path, pa.table({"id": pa.array([1, 2], pa.int64())}), configuration=DELTA_TABLE_PROPERTIES
        )
        helper = make_local_table_ref(delta_path)

        async def _commit_via_deltalite(**kwargs: Any) -> bool:
            helper.note_deltalite_commit(kwargs["existing_delta_table"].version() + 1)
            return True

        with (
            patch.object(DeltaWriter, "_write_via_deltalite", AsyncMock(side_effect=_commit_via_deltalite)),
            patch.object(deltalake.DeltaTable, "update_incremental") as refresh,
        ):
            returned = await DeltaWriter(helper).write(
                data=pa.table({"id": pa.array([2, 3], pa.int64())}),
                write_type="incremental",
                should_overwrite_table=False,
                primary_keys=["id"],
            )
            # The write path reads only what the commit cannot change, so it pays no log listing.
            refresh.assert_not_called()
            assert helper.latest_known_version(returned) == returned.version() + 1

            # Post-load reads (file list, maintenance) go through the ref and get the current snapshot.
            assert await helper.get_delta_table() is returned
            refresh.assert_called_once()
            await helper.get_delta_table()
            refresh.assert_called_once()


class TestRealignDecimalBuffers:
    """delta-rs aborts the worker on 8-byte-aligned Decimal128 buffers; realign_decimal_buffers
    rebuilds them on pyarrow's 64-byte allocator before any Delta write reaches delta-rs.
    See delta-io/delta-rs#3884."""

    def test_misaligned_decimal_is_realigned(self) -> None:
        table = pa.table({"amount": decimal_array([1, 2, 3, 4], misaligned=True), "id": pa.array([1, 2, 3, 4])})
        assert table_is_misaligned(table) is True

        result = realign_decimal_buffers(table)

        assert table_is_misaligned(result) is False
        # Values and schema are preserved exactly
        assert result.column("amount").to_pylist() == table.column("amount").to_pylist()
        assert result.column("id").to_pylist() == [1, 2, 3, 4]
        assert result.schema == table.schema

    @pytest.mark.parametrize(
        "table",
        [
            pa.table({"amount": decimal_array([1, 2, 3], misaligned=False), "id": pa.array([1, 2, 3])}),
            pa.table({"id": pa.array([1, 2, 3]), "name": pa.array(["a", "b", "c"])}),
        ],
        ids=["already_aligned_decimal", "no_decimal_columns"],
    )
    def test_unmisaligned_table_is_returned_unchanged(self, table: pa.Table) -> None:
        assert table_is_misaligned(table) is False

        result = realign_decimal_buffers(table)

        # No misalignment found → identity return (no needless copy)
        assert result is table

    def test_only_misaligned_columns_are_rebuilt(self) -> None:
        aligned_dec = decimal_array([10, 20], misaligned=False)
        misaligned_dec = decimal_array([30, 40], misaligned=True)
        table = pa.table({"good": aligned_dec, "bad": misaligned_dec, "id": pa.array([1, 2])})

        result = realign_decimal_buffers(table)

        assert table_is_misaligned(result) is False
        assert result.column("good").to_pylist() == [10, 20]
        assert result.column("bad").to_pylist() == [30, 40]
        # The already-aligned column keeps its original buffer (rebuilt only what was broken)
        good_buffer = result.column("good").chunks[0].buffers()[1]
        orig_buffer = aligned_dec.buffers()[1]
        assert good_buffer is not None and orig_buffer is not None
        assert good_buffer.address == orig_buffer.address

    def test_multi_chunk_misaligned_column(self) -> None:
        # The arrays already carry decimal128(10, 2); an explicit type= doesn't match any
        # pyarrow-stubs chunked_array overload for decimal types.
        chunked = pa.chunked_array(
            [decimal_array([1, 2], misaligned=True), decimal_array([3, 4], misaligned=True)],
        )
        table = pa.table({"amount": chunked, "id": pa.array([1, 2, 3, 4])})
        assert table_is_misaligned(table) is True

        result = realign_decimal_buffers(table)

        assert table_is_misaligned(result) is False
        assert result.column("amount").to_pylist() == [1, 2, 3, 4]

    def test_empty_decimal_table(self) -> None:
        table = pa.table({"amount": pa.array([], type=pa.decimal128(10, 2)), "id": pa.array([], type=pa.int64())})

        result = realign_decimal_buffers(table)

        assert result.num_rows == 0
        assert result.schema == table.schema


def _fake_handle(version: int, upsert_error: Exception | None = None) -> MagicMock:
    handle = MagicMock()
    handle.version.return_value = version
    if upsert_error is not None:
        handle.upsert.side_effect = upsert_error
    return handle


class TestDeltaLiteHandleCache:
    """A cached handle that is reused for a table it was not opened on plans a write against files
    that a reset or a repartition swap already removed, so identity is what the cache is about."""

    def _cache(self, opened: list[str], versions: dict[str, int] | None = None, **kwargs: Any) -> DeltaLiteHandleCache:
        def opener(uri: str, storage_options: dict[str, str]) -> MagicMock:
            opened.append(uri)
            return _fake_handle((versions or {}).get(uri, 0))

        return DeltaLiteHandleCache(maxsize=kwargs.pop("maxsize", 4), opener=opener, **kwargs)

    def test_consecutive_leases_on_one_table_open_it_once(self) -> None:
        opened: list[str] = []
        cache = self._cache(opened)

        with cache.lease("s3://b/t", storage_options={}, table_id="tid", table_version=3) as first:
            first.version.return_value = 4
        with cache.lease("s3://b/t", storage_options={}, table_id="tid", table_version=4) as second:
            pass

        assert first is second
        assert opened == ["s3://b/t"]

    @parameterized.expand(
        [
            ("table_recreated", "other-tid", 3, {}),
            ("handle_ahead_of_the_live_log", "tid", 1, {}),
            ("credentials_changed", "tid", 3, {"AWS_SECRET_ACCESS_KEY": "rotated"}),
        ]
    )
    def test_a_handle_that_disagrees_with_the_live_table_is_replaced(
        self, _case: str, table_id: str, table_version: int, storage_options: dict[str, str]
    ) -> None:
        opened: list[str] = []
        cache = self._cache(opened, versions={"s3://b/t": 3})

        with cache.lease("s3://b/t", storage_options={}, table_id="tid", table_version=3) as first:
            pass
        with cache.lease(
            "s3://b/t", storage_options=storage_options, table_id=table_id, table_version=table_version
        ) as second:
            pass

        assert first is not second
        assert opened == ["s3://b/t", "s3://b/t"]

    def test_a_failed_lease_evicts_the_handle(self) -> None:
        opened: list[str] = []
        cache = self._cache(opened)

        with pytest.raises(RuntimeError, match="conflict"):
            with cache.lease("s3://b/t", storage_options={}, table_id="tid", table_version=0):
                raise RuntimeError("conflict retries exhausted")

        assert "s3://b/t" not in cache
        with cache.lease("s3://b/t", storage_options={}, table_id="tid", table_version=0):
            pass
        assert opened == ["s3://b/t", "s3://b/t"]

    def test_handles_are_bounded_by_size_and_idle_time(self) -> None:
        opened: list[str] = []
        now = {"t": 0.0}
        cache = self._cache(opened, maxsize=2, idle_seconds=100.0, clock=lambda: now["t"])

        for uri in ("s3://b/a", "s3://b/b", "s3://b/c"):
            with cache.lease(uri, storage_options={}, table_id="tid", table_version=0):
                pass
        assert "s3://b/a" not in cache and len(cache) == 2

        now["t"] = 101.0
        with cache.lease("s3://b/d", storage_options={}, table_id="tid", table_version=0):
            pass
        assert list(cache._entries) == ["s3://b/d"]

    def test_invalidate_forgets_the_handle(self) -> None:
        opened: list[str] = []
        cache = self._cache(opened)
        with cache.lease("s3://b/t", storage_options={}, table_id="tid", table_version=0):
            pass

        cache.invalidate("s3://b/t")

        assert "s3://b/t" not in cache
        cache.invalidate("s3://b/never-opened")


class TestDeltaliteHandleReuseInWriter:
    _HANDLES = "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.deltalite_handles"

    @pytest.fixture(autouse=True)
    def _preload_write_metrics(self):
        # Same reason as TestDeltaliteWritePath: keep the metrics module out of the sys.modules snapshot.
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load import (  # noqa: F401
            metrics,
        )

    async def _write(self, helper: DeltaTableRef, existing: MagicMock) -> bool:
        return await DeltaWriter(helper)._write_via_deltalite(
            existing_delta_table=existing,
            data=pa.table({"id": pa.array([1], pa.int64())}),
            normalized_primary_keys=["id"],
            use_partitioning=False,
            commit_metadata=None,
        )

    @staticmethod
    def _existing(table_id: str, version: int) -> MagicMock:
        existing = MagicMock()
        existing.metadata.return_value.id = table_id
        existing.version.return_value = version
        return existing

    @pytest.mark.asyncio
    async def test_consecutive_batches_share_one_open(self) -> None:
        # Every batch used to pay a full snapshot load; the handle refreshes itself incrementally.
        helper = DeltaTableRef(resource_name="t", job=MagicMock(team_id=2, schema_id="sch-1"), logger=make_logger())
        fake_table = _fake_handle(4)
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = fake_table
        cache = DeltaLiteHandleCache(maxsize=4)
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch(f"{self._HANDLES}.get_handle_cache", return_value=cache),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={}),
        ):
            assert await self._write(helper, self._existing("tid", 3)) is True
            assert await self._write(helper, self._existing("tid", 4)) is True

        fake_deltalite.DeltaLiteTable.open.assert_called_once_with("s3://b/t", {})
        assert fake_table.upsert.call_count == 2

    @pytest.mark.asyncio
    async def test_a_delta_rs_handle_left_behind_by_deltalite_still_reuses_the_cached_handle(self) -> None:
        # The delta-rs handle is no longer refreshed after a deltalite commit, so on the next batch it
        # still reports the version before that commit. The cached deltalite handle is ahead of it
        # for a good reason; without the noted commit the cache would judge it ahead of the live log
        # and pay a full snapshot load on every batch.
        helper = DeltaTableRef(resource_name="t", job=MagicMock(team_id=2, schema_id="sch-1"), logger=make_logger())
        fake_table = _fake_handle(4)
        fake_table.upsert.return_value = SimpleNamespace(version=4)
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = fake_table
        cache = DeltaLiteHandleCache(maxsize=4)
        existing = self._existing("tid", 3)
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch(f"{self._HANDLES}.get_handle_cache", return_value=cache),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={}),
        ):
            assert await self._write(helper, existing) is True
            assert await self._write(helper, existing) is True

        existing.update_incremental.assert_not_called()
        fake_deltalite.DeltaLiteTable.open.assert_called_once_with("s3://b/t", {})
        assert fake_table.upsert.call_count == 2

    @pytest.mark.asyncio
    async def test_a_failed_upsert_reopens_on_the_next_batch(self) -> None:
        helper = DeltaTableRef(resource_name="t", job=MagicMock(team_id=2, schema_id="sch-1"), logger=make_logger())
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.side_effect = [
            _fake_handle(3, RuntimeError("commit conflict, retries exhausted")),
            _fake_handle(4),
        ]
        cache = DeltaLiteHandleCache(maxsize=4)
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch(f"{self._HANDLES}.get_handle_cache", return_value=cache),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={}),
        ):
            assert await self._write(helper, self._existing("tid", 3)) is False
            assert await self._write(helper, self._existing("tid", 3)) is True

        assert fake_deltalite.DeltaLiteTable.open.call_count == 2

    @pytest.mark.asyncio
    async def test_an_unknown_live_identity_never_reuses_a_handle(self) -> None:
        # Without a table id and version to compare against, reuse cannot be proven safe.
        helper = DeltaTableRef(resource_name="t", job=MagicMock(team_id=2, schema_id="sch-1"), logger=make_logger())
        fake_deltalite = MagicMock()
        fake_deltalite.DeltaLiteTable.open.return_value = _fake_handle(1)
        cache = DeltaLiteHandleCache(maxsize=4)
        with (
            patch.dict("sys.modules", {"deltalite": fake_deltalite}),
            patch(f"{self._HANDLES}.get_handle_cache", return_value=cache),
            patch.object(helper, "_get_delta_table_uri", AsyncMock(return_value="s3://b/t")),
            patch.object(helper, "_get_credentials", return_value={}),
        ):
            assert await self._write(helper, MagicMock()) is True
            assert await self._write(helper, MagicMock()) is True

        assert fake_deltalite.DeltaLiteTable.open.call_count == 2
        assert len(cache) == 0


class TestCommitCoversBatch:
    # A coalesced write names its members under `batch_indexes`; a member's redelivery that only
    # looked at `batch_index` would miss the commit and merge its rows again.

    @parameterized.expand(
        [
            ("flat_single", {"run_uuid": "r", "batch_index": "4"}, 4, True),
            ("flat_member", {"run_uuid": "r", "batch_index": "3", "batch_indexes": "3,4,5"}, 4, True),
            ("flat_not_a_member", {"run_uuid": "r", "batch_index": "3", "batch_indexes": "3,4,5"}, 6, False),
            ("flat_other_run", {"run_uuid": "other", "batch_index": "4"}, 4, False),
            ("nested_json_member", {"userMetadata": json.dumps({"run_uuid": "r", "batch_indexes": "3,4"})}, 4, True),
            ("nested_dict_single", {"userMetadata": {"run_uuid": "r", "batch_index": "4"}}, 4, True),
            ("no_metadata", {"operation": "WRITE"}, 4, False),
        ]
    )
    def test_matches_single_and_set_commits(self, _case: str, commit: dict, batch_index: int, expected: bool):
        assert commit_covers_batch(commit, "r", batch_index) is expected

    @pytest.mark.asyncio
    async def test_has_batch_been_committed_finds_a_member_of_a_set(self):
        helper = MagicMock()
        table = MagicMock()
        table.history.return_value = [{"run_uuid": "r", "batch_index": "3", "batch_indexes": "3,4,5"}]
        helper.get_delta_table = AsyncMock(return_value=table)
        helper.logger = make_logger()

        assert await DeltaWriter(helper).has_batch_been_committed("r", 5) is True
        assert await DeltaWriter(helper).has_batch_been_committed("r", 6) is False


class TestDeleteWhere:
    _SEED = pa.table(
        {
            "_file_name": ["a.csv", "a.csv", "b.csv", "it's.csv", "c.csv", None],
            "id": [1, 2, 3, 4, 5, 6],
        }
    )

    @parameterized.expand(
        [
            ("in_one_commit", 1000, 1),
            ("in_a_commit_per_two_values", 2, 2),
        ]
    )
    @pytest.mark.asyncio
    async def test_deletes_the_rows_of_the_named_values_only(
        self, _name: str, chunk_size: int, expected_commits: int
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deltalake.write_deltalake(tmp, self._SEED)
            writer = DeltaWriter(make_local_table_ref(tmp))
            before_commit = MagicMock()

            deleted = await writer.delete_where(
                "_file_name",
                ["b.csv", "it's.csv", "a.csv", "not_in_the_table.csv"],
                chunk_size=chunk_size,
                commit_metadata={"replace_scope_run": "run-1"},
                before_commit=before_commit,
            )

            rows = deltalake.DeltaTable(tmp).to_pyarrow_table().sort_by("id").to_pydict()
            assert deleted == 4
            assert rows == {"_file_name": ["c.csv", None], "id": [5, 6]}
            locations = await writer.value_locations("_file_name")
            assert locations is not None and locations.values == {"c.csv"}
            deletes = [c for c in deltalake.DeltaTable(tmp).history() if c["operation"] == "DELETE"]
            assert len(deletes) == expected_commits == before_commit.call_count
            # A delete that carried a batch tag would make a redelivered batch skip its own write.
            assert not any(commit_covers_batch(commit, "run-1", 0) for commit in deletes)

    @pytest.mark.asyncio
    async def test_a_delete_retried_after_a_conflict_checks_ownership_again(self) -> None:
        async def retry_once(table: Any, operation_fn: Any, *args: Any, **kwargs: Any) -> Any:
            operation_fn()
            return operation_fn()

        with tempfile.TemporaryDirectory() as tmp:
            deltalake.write_deltalake(tmp, self._SEED)
            writer = DeltaWriter(make_local_table_ref(tmp))
            before_commit = MagicMock()

            with patch(f"{_WRITER_MODULE}.execute_with_conflict_retry", side_effect=retry_once):
                await writer.delete_where("_file_name", ["a.csv"], before_commit=before_commit)

            assert before_commit.call_count == 2

    @parameterized.expand([("no_table", False), ("no_such_column", True)])
    @pytest.mark.asyncio
    async def test_value_locations_are_unknown_without_the_column(self, _name: str, table_exists: bool) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            if table_exists:
                deltalake.write_deltalake(tmp, pa.table({"id": [1]}))
            assert await DeltaWriter(make_local_table_ref(tmp)).value_locations("_file_name") is None

    @pytest.mark.asyncio
    async def test_value_locations_name_the_partitions_of_each_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # A file from before the column existed must read as nulls, not fail the scan.
            deltalake.write_deltalake(tmp, pa.table({"id": [0], "week": ["w0"]}), partition_by=["week"])
            deltalake.write_deltalake(
                tmp,
                pa.table(
                    {
                        "id": [1, 2, 3, 4],
                        "week": ["w1", "w2", "w2", None],
                        "_file_name": ["a.csv", "a.csv", "b.csv", "b.csv"],
                    }
                ),
                partition_by=["week"],
                mode="append",
                schema_mode="merge",
            )

            locations = await DeltaWriter(make_local_table_ref(tmp)).value_locations("_file_name")

            assert locations is not None
            assert locations.partition_columns == ("week",)
            assert locations.partitions_by_value == {
                "a.csv": frozenset({("w1",), ("w2",)}),
                "b.csv": frozenset({("w2",), (None,)}),
            }
            assert locations.files_read == 4

    @parameterized.expand(
        [
            (
                "one_partition_column",
                ["week"],
                {"week": ["w1", "w2", "w2", "w3", None, None]},
                [["a.csv"], ["c.csv"]],
            ),
            (
                "two_partition_columns",
                ["week", "region"],
                {"week": ["w1", "w2", "w2", "w3", None, None], "region": ["eu", "us", "eu", None, "us", "eu"]},
                [["a.csv"], ["c.csv"]],
            ),
            (
                "unpartitioned",
                [],
                {},
                [["a.csv"], ["c.csv"]],
            ),
            (
                "one_commit_for_all_values",
                ["week"],
                {"week": ["w1", "w2", "w2", "w3", None, None]},
                [["a.csv", "c.csv"]],
            ),
        ]
    )
    @pytest.mark.asyncio
    async def test_a_delete_scoped_by_locations_removes_the_named_values_from_every_partition(
        self,
        _name: str,
        partition_by: list[str],
        partition_values: dict[str, list[str | None]],
        commits: list[list[str]],
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # "a.csv" and "c.csv" each sit in two partitions, one of them a null partition value.
            seed = pa.table(
                {
                    "_file_name": ["a.csv", "a.csv", "b.csv", "c.csv", "c.csv", "b.csv"],
                    "id": [1, 2, 3, 4, 5, 6],
                    **{name: pa.array(values, pa.string()) for name, values in partition_values.items()},
                }
            )
            deltalake.write_deltalake(tmp, seed, partition_by=partition_by or None)
            writer = DeltaWriter(make_local_table_ref(tmp))
            locations = await writer.value_locations("_file_name")
            assert locations is not None

            deleted = await writer.delete_where(
                "_file_name",
                ["a.csv", "c.csv", "not_in_the_table.csv"],
                locations=locations,
                chunk_size=len(commits[0]),
            )

            rows = deltalake.DeltaTable(tmp).to_pyarrow_table(columns=["_file_name", "id"]).sort_by("id").to_pydict()
            assert deleted == 4
            assert rows == {"_file_name": ["b.csv", "b.csv"], "id": [3, 6]}
            deletes = [c for c in deltalake.DeltaTable(tmp).history() if c["operation"] == "DELETE"]
            assert len(deletes) == len(commits)

    @pytest.mark.asyncio
    async def test_a_delete_scoped_by_locations_reads_only_the_partitions_of_its_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deltalake.write_deltalake(
                tmp,
                pa.table(
                    {"_file_name": [f"{week}.csv" for week in range(20)], "week": [f"w{week}" for week in range(20)]}
                ),
                partition_by=["week"],
            )
            writer = DeltaWriter(make_local_table_ref(tmp))
            locations = await writer.value_locations("_file_name")
            assert locations is not None
            delete = MagicMock(wraps=deltalake.DeltaTable.delete)

            with patch.object(deltalake.DeltaTable, "delete", autospec=True, side_effect=delete):
                await writer.delete_where("_file_name", ["3.csv"], locations=locations)

            assert delete.call_args.args[1] == """"_file_name" IN ('3.csv') AND ("week" IN ('w3'))"""
            assert deltalake.DeltaTable(tmp).to_pyarrow_table().num_rows == 19

    @pytest.mark.asyncio
    async def test_a_delete_of_values_the_table_does_not_hold_makes_no_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deltalake.write_deltalake(tmp, self._SEED)
            writer = DeltaWriter(make_local_table_ref(tmp))
            locations = await writer.value_locations("_file_name")

            assert await writer.delete_where("_file_name", ["gone.csv"], locations=locations) == 0
            assert [c for c in deltalake.DeltaTable(tmp).history() if c["operation"] == "DELETE"] == []
