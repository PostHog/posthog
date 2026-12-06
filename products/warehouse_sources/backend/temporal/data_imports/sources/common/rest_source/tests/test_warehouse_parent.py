import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import Mock, patch

import pyarrow as pa
import deltalake
from parameterized import parameterized

from products.warehouse_sources.backend.facade.models import ExternalDataJob, ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source import warehouse_parent
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.typing import ParentRowFilter
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.warehouse_parent import (
    ParentTableRef,
    ScanPosition,
    WarehouseParentTableNotFoundError,
    iter_parent_pages_from_warehouse,
    iter_parent_pages_with_positions,
    parent_table_id,
    pin_parent_table_version,
    resolve_parent_table_ref,
)


def _write_parent_table(tmp_path: Path) -> str:
    uri = str(tmp_path / "issues")
    # Physical columns are snake_case — the Delta writer normalizes API field names.
    table = pa.table(
        {
            "id": ["1", "2", "3"],
            "last_seen": ["2026-03-01", "2026-03-03", "2026-03-02"],
            "title": ["a", "b", "c"],
        }
    )
    deltalake.write_deltalake(uri, table)
    return uri


def _patched_reader(uri: str, version: int | None = None, **kwargs):
    ref = ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version() if version is None else version)
    with patch.object(warehouse_parent, "delta_storage_options", return_value={}):
        return list(
            iter_parent_pages_from_warehouse(table=ref, parent_name="issues", schema_name="issue_tag_values", **kwargs)
        )


def _patched_positioned_reader(uri: str, version: int | None = None, **kwargs):
    ref = ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version() if version is None else version)
    with patch.object(warehouse_parent, "delta_storage_options", return_value={}):
        return list(
            iter_parent_pages_with_positions(table=ref, parent_name="issues", schema_name="issue_tag_values", **kwargs)
        )


def _write_multi_fragment_table(tmp_path: Path, fragments: int = 3, rows_per_fragment: int = 4) -> str:
    """One Delta table of `fragments` parquet files. Note the scan walks them in sorted-path
    order, and Delta names files by uuid — so fragment 0 is not necessarily the first written."""
    uri = str(tmp_path / "issues_fragmented")
    for fragment in range(fragments):
        ids = [f"f{fragment}r{row}" for row in range(rows_per_fragment)]
        table = pa.table({"id": ids, "last_seen": ["2026-03-01"] * rows_per_fragment})
        deltalake.write_deltalake(uri, table, mode="overwrite" if fragment == 0 else "append")
    return uri


def _patched_resolve(uri: str, snapshot_timestamp=None, row_filter=None):
    parent_schema = SimpleNamespace(
        id="parent-id", normalized_s3_folder_name="issues", folder_path=lambda: "team_1_sentry_x"
    )
    with (
        patch.object(warehouse_parent, "get_schema_if_exists", return_value=parent_schema),
        patch.object(warehouse_parent, "build_delta_table_uri", return_value=uri),
        patch.object(warehouse_parent, "delta_storage_options", return_value={}),
        patch.object(warehouse_parent, "_snapshot_pin_as_of", return_value=snapshot_timestamp),
    ):
        return resolve_parent_table_ref(1, "00000000-0000-0000-0000-000000000000", "issues", row_filter=row_filter)


def test_resolve_parent_table_ref_raises_when_parent_schema_missing() -> None:
    with patch.object(warehouse_parent, "get_schema_if_exists", return_value=None):
        with pytest.raises(WarehouseParentTableNotFoundError, match="does not exist for source"):
            resolve_parent_table_ref(1, "00000000-0000-0000-0000-000000000000", "issues")


@pytest.mark.parametrize(
    "unexpected_error",
    [RuntimeError("s3 connection reset"), ValueError("badly formed hexadecimal UUID string")],
)
def test_resolve_wraps_unexpected_errors_so_callers_can_fall_back(unexpected_error: Exception) -> None:
    # Callers catch only WarehouseParentTableNotFoundError as the fall-back-to-the-API
    # signal; any other exception class escaping resolve fails the whole run instead.
    with patch.object(warehouse_parent, "get_schema_if_exists", side_effect=unexpected_error):
        with pytest.raises(WarehouseParentTableNotFoundError, match="could not be resolved") as exc_info:
            resolve_parent_table_ref(1, "00000000-0000-0000-0000-000000000000", "issues")

    assert exc_info.value.__cause__ is unexpected_error


def test_reader_floors_page_size_to_one(tmp_path: Path) -> None:
    uri = _write_parent_table(tmp_path)

    pages = _patched_reader(uri, columns=["id"], page_size=0)

    assert [len(page) for page in pages] == [1, 1, 1]


def test_reader_caps_page_size(tmp_path: Path) -> None:
    uri = _write_parent_table(tmp_path)

    with patch.object(warehouse_parent, "MAX_PARENT_PAGE_SIZE", 2):
        pages = _patched_reader(uri, columns=["id"], page_size=10_000_000)

    assert [len(page) for page in pages] == [2, 1]


def test_reader_pages_and_rekeys_to_api_field_names(tmp_path: Path) -> None:
    uri = _write_parent_table(tmp_path)

    pages = _patched_reader(uri, columns=["id", "lastSeen"], page_size=2)

    assert [len(page) for page in pages] == [2, 1]
    rows = [row for page in pages for row in page]
    # Keys come back as the API field names, values from the snake_case physical columns,
    # and only the requested columns are present.
    assert {row["id"]: row["lastSeen"] for row in rows} == {
        "1": "2026-03-01",
        "2": "2026-03-03",
        "3": "2026-03-02",
    }
    assert all(set(row) == {"id", "lastSeen"} for row in rows)


@pytest.mark.parametrize(
    "ending,expected_rows,expected_outcome",
    [("drained", 3, "completed"), ("closed", 1, "stopped"), ("raised", 1, "failed")],
)
def test_reader_logs_the_row_count_and_how_the_scan_ended(
    tmp_path: Path, ending: str, expected_rows: int, expected_outcome: str
) -> None:
    # A resumable child checkpoints mid-fan-out and the pipeline closes the generator, so a
    # count logged after the loop would be lost for exactly the runs worth measuring. Only a
    # drained scan carries a full count, and a crash must not read as a clean early stop.
    uri = _write_parent_table(tmp_path)
    ref = ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version())

    with (
        patch.object(warehouse_parent, "delta_storage_options", return_value={}),
        patch.object(warehouse_parent, "logger") as mock_logger,
    ):
        pages = warehouse_parent.iter_parent_pages_from_warehouse(
            table=ref, parent_name="issues", columns=["id"], page_size=1, schema_name="issue_hashes"
        )
        if ending == "drained":
            list(pages)
        else:
            next(pages)
            if ending == "closed":
                pages.close()
            else:
                with pytest.raises(RuntimeError):
                    pages.throw(RuntimeError("consumer blew up"))

    logged = mock_logger.info.call_args
    assert logged.args[0] == "data_imports.fanout_parent_rows_streamed"
    assert logged.kwargs["schema"] == "issue_hashes"
    assert logged.kwargs["rows"] == expected_rows
    assert logged.kwargs["outcome"] == expected_outcome


@pytest.mark.parametrize(
    "raised,expected_type",
    [
        (
            OSError(
                "Generic S3 error: The operation lacked the necessary privileges to complete for path "
                "some/table/part-00000.parquet"
            ),
            warehouse_parent.ObjectStorePermissionDeniedError,
        ),
        (
            OSError("Generic S3 error: Please reduce your request rate"),
            warehouse_parent.TransientObjectStoreError,
        ),
    ],
    ids=["permission_denied", "transient"],
)
def test_reader_classifies_object_store_errors_raised_mid_scan(
    tmp_path: Path, raised: OSError, expected_type: type
) -> None:
    # The table opens fine; the bucket only refuses (or blips on) reading a fragment's actual
    # bytes once the scan is underway. That must come out as the same typed error every other
    # Delta read/write path in this package raises for it, not a raw crash naming the S3 key.
    uri = _write_parent_table(tmp_path)
    failing_fragment = Mock(path="part-00000.parquet")
    failing_fragment.to_batches.side_effect = raised
    fake_dataset = Mock()
    fake_dataset.get_fragments.return_value = [failing_fragment]

    with (
        patch.object(warehouse_parent, "delta_storage_options", return_value={}),
        patch.object(deltalake.DeltaTable, "to_pyarrow_dataset", return_value=fake_dataset),
    ):
        with pytest.raises(expected_type) as exc_info:
            _patched_positioned_reader(uri, columns=["id"], page_size=10)

    assert exc_info.value.__cause__ is raised


def test_reader_classifies_log_segment_race_reopening_pinned_version(tmp_path: Path) -> None:
    # Unlike the mid-scan blips above, the table fails to open at all here: a concurrent
    # full-refresh on the parent schema can purge and rewrite the whole `_delta_log` between
    # `resolve_parent_table_ref` pinning this version and this re-open, leaving the pinned
    # version's log segment with zero readable commits for the moment before the rewrite's first
    # commit lands. delta-rs raises this as TableNotFoundError, not OSError, so it needs its own
    # classifier branch rather than escaping as a raw crash.
    uri = _write_parent_table(tmp_path)
    ref = ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version())
    log_segment_race = deltalake.exceptions.TableNotFoundError("Generic delta kernel error: No files in log segment")

    with (
        patch.object(warehouse_parent, "delta_storage_options", return_value={}),
        patch.object(deltalake, "DeltaTable", side_effect=log_segment_race),
    ):
        with pytest.raises(warehouse_parent.TransientObjectStoreError) as exc_info:
            list(
                iter_parent_pages_with_positions(
                    table=ref, parent_name="issues", columns=["id"], page_size=10, schema_name="issue_tag_values"
                )
            )

    assert exc_info.value.__cause__ is log_segment_race


def test_resolve_raises_when_parent_has_no_synced_table(tmp_path: Path) -> None:
    with pytest.raises(WarehouseParentTableNotFoundError, match="no synced table"):
        _patched_resolve(str(tmp_path / "does_not_exist"))


def test_resolve_raises_when_parent_required_column_is_masked(tmp_path: Path) -> None:
    uri = _write_parent_table(tmp_path)
    parent_schema = SimpleNamespace(
        id="parent-id",
        normalized_s3_folder_name="issues",
        folder_path=lambda: "team_1_sentry_x",
        masked_columns=["last_seen"],
    )
    with (
        patch.object(warehouse_parent, "get_schema_if_exists", return_value=parent_schema),
        patch.object(warehouse_parent, "build_delta_table_uri", return_value=uri),
        patch.object(warehouse_parent, "delta_storage_options", return_value={}),
        patch.object(warehouse_parent, "_snapshot_pin_as_of", return_value=None),
    ):
        with pytest.raises(WarehouseParentTableNotFoundError, match="masks required column"):
            resolve_parent_table_ref(
                1,
                "00000000-0000-0000-0000-000000000000",
                "issues",
                required_columns=["id", "lastSeen"],
            )


def test_resolve_pins_to_last_completed_snapshot_while_parent_is_syncing() -> None:
    snapshot_committed_at = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    delta_table = Mock()
    delta_table.history.return_value = [
        {"version": 1, "timestamp": int((snapshot_committed_at + timedelta(minutes=2)).timestamp() * 1000)},
        {"version": 0, "timestamp": int(snapshot_committed_at.timestamp() * 1000)},
    ]
    delta_table.version.return_value = 1

    def load_as_version(version: int | datetime) -> None:
        delta_table.version.return_value = 1 if isinstance(version, datetime) else version

    delta_table.load_as_version.side_effect = load_as_version
    with patch.object(warehouse_parent.deltalake, "DeltaTable", return_value=delta_table) as delta_table_class:
        delta_table_class.is_deltatable.return_value = True
        pinned = _patched_resolve(
            "s3://warehouse/issues", snapshot_timestamp=snapshot_committed_at + timedelta(minutes=1)
        )

    assert pinned.version == 0


class TestParentSnapshotCoversThrough(APIBaseTest):
    def _schema_with_completed_job(self) -> tuple[Any, Any, Any, Any]:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type="Sentry",
            job_inputs={"auth_token": "token", "organization_slug": "acme"},
        )
        schema = ExternalDataSchema.objects.create(name="issues", team=self.team, source=source)
        now = datetime.now(UTC)
        started_at, finished_at = now - timedelta(hours=3), now - timedelta(hours=1)
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status="Completed",
            workflow_id="wf-0",
            finished_at=finished_at,
        )
        ExternalDataJob.objects.filter(id=job.id).update(created_at=started_at)
        return source, schema, started_at, finished_at

    def test_coverage_is_when_the_sync_started_not_when_it_finished(self) -> None:
        source, _schema, started_at, finished_at = self._schema_with_completed_job()

        covers_through = warehouse_parent.parent_snapshot_covers_through(self.team.pk, str(source.pk), "issues")

        assert covers_through is not None
        assert abs(covers_through - started_at) < timedelta(seconds=1)
        assert covers_through < finished_at

    def test_none_without_a_completed_sync(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type="Sentry",
            job_inputs={"auth_token": "token", "organization_slug": "acme"},
        )
        ExternalDataSchema.objects.create(name="issues", team=self.team, source=source)

        assert warehouse_parent.parent_snapshot_covers_through(self.team.pk, str(source.pk), "issues") is None

    def test_none_when_the_parent_schema_does_not_exist(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type="Sentry",
            job_inputs={"auth_token": "token", "organization_slug": "acme"},
        )

        assert warehouse_parent.parent_snapshot_covers_through(self.team.pk, str(source.pk), "issues") is None


class TestSnapshotPinAsOf(APIBaseTest):
    def _schema_with_jobs(self, statuses: list[str], finished_at_hours_ago: float = 1.0) -> tuple[Any, dict[int, Any]]:
        """Jobs in the given order, oldest first, all finishing `finished_at_hours_ago` back."""
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type="Sentry",
            job_inputs={"auth_token": "token", "organization_slug": "acme"},
        )
        schema = ExternalDataSchema.objects.create(name="issues", team=self.team, source=source)
        now = datetime.now(UTC)
        finished_at_by_index: dict[int, Any] = {}
        for job_index, job_status in enumerate(statuses):
            created_at = now - timedelta(hours=finished_at_hours_ago, minutes=10 * (len(statuses) - job_index))
            finished_at = now - timedelta(hours=finished_at_hours_ago, minutes=len(statuses) - job_index)
            job = ExternalDataJob.objects.create(
                team=self.team,
                pipeline=source,
                schema=schema,
                status=job_status,
                workflow_id=f"wf-{job_index}",
                finished_at=finished_at,
            )
            # auto_now_add ignores a passed created_at; the newest-job ordering needs it real.
            ExternalDataJob.objects.filter(id=job.id).update(created_at=created_at)
            finished_at_by_index[job_index] = finished_at
        return schema, finished_at_by_index

    @parameterized.expand(
        [
            # A COMPLETED newest job means the latest version is a finished snapshot (plus
            # maintenance commits, which must not be pinned away): no rollback.
            ("no_jobs", [], None),
            ("newest_completed", ["Completed"], None),
            ("completed_after_failure", ["Failed", "Completed"], None),
            # A newest job that is running or died mid-write may have left a torn latest
            # version: roll back to the last completed job's finish time.
            ("newest_running", ["Completed", "Running"], 0),
            ("newest_failed", ["Completed", "Failed"], 0),
            ("newest_billing_limited_after_two", ["Completed", "Completed", "BillingLimitReached"], 1),
        ]
    )
    def test_rolls_back_only_when_the_newest_job_is_not_completed(
        self, _name, statuses, expected_completed_index
    ) -> None:
        schema, finished_at_by_index = self._schema_with_jobs(statuses)

        result = warehouse_parent._snapshot_pin_as_of(self.team.pk, schema.id)

        if expected_completed_index is None:
            assert result is None
        else:
            assert result == finished_at_by_index[expected_completed_index]

    def test_raises_when_rollback_is_needed_but_no_job_ever_completed(self) -> None:
        schema, _ = self._schema_with_jobs(["Failed"])

        with pytest.raises(WarehouseParentTableNotFoundError, match="no completed job"):
            warehouse_parent._snapshot_pin_as_of(self.team.pk, schema.id)

    def test_refuses_a_rollback_older_than_the_vacuum_window(self) -> None:
        # A parent that fails every attempt would otherwise pin children to an ever-older
        # snapshot whose files its retries eventually tombstone and vacuum, and that missing
        # -file error lands inside the reader, past the caller's fallback.
        schema, _ = self._schema_with_jobs(["Completed", "Failed"], finished_at_hours_ago=30)

        with pytest.raises(WarehouseParentTableNotFoundError, match="beyond the window"):
            warehouse_parent._snapshot_pin_as_of(self.team.pk, schema.id)

    def test_ignores_completed_jobs_predating_the_finished_at_column(self) -> None:
        # Postgres sorts NULLs first on a descending order_by, so a legacy NULL row would
        # otherwise mask every newer completed job and disable the feature for old sources.
        schema, finished_at_by_index = self._schema_with_jobs(["Completed", "Completed", "Running"])
        oldest_job = ExternalDataJob.objects.filter(team_id=self.team.pk, schema_id=schema.id).earliest("created_at")
        ExternalDataJob.objects.filter(id=oldest_job.id).update(finished_at=None)

        result = warehouse_parent._snapshot_pin_as_of(self.team.pk, schema.id)

        assert result == finished_at_by_index[1]


def test_reader_stays_on_the_pinned_version_when_the_parent_re_syncs(tmp_path: Path) -> None:
    uri = _write_parent_table(tmp_path)
    pinned = _patched_resolve(uri)

    # The parent's next full refresh overwrites the table while the child is still fanning out.
    deltalake.write_deltalake(
        uri,
        pa.table({"id": ["9"], "last_seen": ["2026-04-01"], "title": ["z"]}),
        mode="overwrite",
    )

    with patch.object(warehouse_parent, "delta_storage_options", return_value={}):
        pages = list(
            iter_parent_pages_from_warehouse(
                table=pinned, parent_name="issues", columns=["id"], page_size=10, schema_name="issue_tag_values"
            )
        )

    assert sorted(row["id"] for page in pages for row in page) == ["1", "2", "3"]


def test_reader_raises_when_requested_columns_missing(tmp_path: Path) -> None:
    uri = _write_parent_table(tmp_path)

    # A partial miss must fail loudly upfront too — a silently dropped column would surface
    # later as an opaque resolve error mid-sync.
    with pytest.raises(
        WarehouseParentTableNotFoundError, match=r"missing requested column\(s\) \['definitely_missing'\]"
    ):
        _patched_reader(uri, columns=["id", "definitely_missing"], page_size=10)


def test_reader_reports_a_lost_file_of_the_pinned_version_without_its_object_key(tmp_path: Path) -> None:
    uri = _write_multi_fragment_table(tmp_path, fragments=3, rows_per_fragment=1)
    version = deltalake.DeltaTable(uri).version()
    lost = sorted(deltalake.DeltaTable(uri).file_uris())[1]
    Path(lost).unlink()

    with patch.object(warehouse_parent, "logger") as mock_logger:
        with pytest.raises(warehouse_parent.WarehouseParentSnapshotFileMissingError) as exc_info:
            _patched_positioned_reader(uri, columns=["id"], page_size=10)

    assert isinstance(exc_info.value.__cause__, FileNotFoundError)
    assert Path(lost).name not in str(exc_info.value)
    logged = mock_logger.warning.call_args
    assert logged.args[0] == "data_imports.fanout_parent_scan_file_missing"
    assert logged.kwargs["version"] == version
    assert logged.kwargs["fragment_index"] == 1
    assert logged.kwargs["resumed"] is False


def test_reader_streams_multiple_fragments(tmp_path: Path) -> None:
    uri = str(tmp_path / "issues")
    # Two separate Delta commits produce multiple parquet fragments — the streamed scan
    # must walk them all without materializing the table.
    deltalake.write_deltalake(uri, pa.table({"id": ["1", "2"], "last_seen": ["a", "b"]}))
    deltalake.write_deltalake(uri, pa.table({"id": ["3"], "last_seen": ["c"]}), mode="append")

    pages = _patched_reader(uri, columns=["id"], page_size=2)

    rows = sorted(row["id"] for page in pages for row in page)
    assert rows == ["1", "2", "3"]


def _write_parent_table_with_ages(tmp_path: Path, physical: str) -> str:
    uri = str(tmp_path / "issues_aged")
    now = datetime.now(UTC)
    fresh = now - timedelta(days=5)
    old = now - timedelta(days=200)
    last_seen: pa.Array
    if physical == "string":
        last_seen = pa.array([fresh.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), old.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), None])
    elif physical == "string_view":
        # pyarrow's Parquet reader can materialize a written string_view column as
        # string_view again on read, even though the Delta schema still declares it as a
        # plain string — and pyarrow has no `greater_equal`/`array_filter` kernel for
        # string_view, so a pushed-down filter on such a column crashes the scan.
        last_seen = pa.array(
            [fresh.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), old.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), None],
            type=pa.string_view(),
        )
    elif physical == "timestamp_tz":
        last_seen = pa.array([fresh, old, None], type=pa.timestamp("us", tz="UTC"))
    else:
        last_seen = pa.array([fresh.replace(tzinfo=None), old.replace(tzinfo=None), None], type=pa.timestamp("us"))
    table = pa.table({"id": ["fresh", "old", "no_signal"], "last_seen": last_seen})
    deltalake.write_deltalake(uri, table)
    return uri


_LAST_SEEN_FLOOR = ParentRowFilter(field="lastSeen", not_older_than=timedelta(days=90))


@pytest.mark.parametrize("physical", ["string", "string_view", "timestamp_tz", "timestamp_naive"])
def test_row_filter_drops_old_rows_and_keeps_null_ones(tmp_path: Path, physical: str) -> None:
    # The floor must adapt to the column's physical type: the Delta writer stores the API's
    # ISO string either verbatim or parsed, and prod tables carry the parsed form while the
    # test fixtures carry strings. NULL keeps the row, matching the tag-values cutoff.
    uri = _write_parent_table_with_ages(tmp_path, physical)

    pages = _patched_reader(uri, columns=["id"], page_size=10, row_filter=_LAST_SEEN_FLOOR)

    assert {row["id"] for page in pages for row in page} == {"fresh", "no_signal"}


def test_row_filter_streams_everything_when_absent(tmp_path: Path) -> None:
    uri = _write_parent_table_with_ages(tmp_path, "string")

    pages = _patched_reader(uri, columns=["id"], page_size=10)

    assert {row["id"] for page in pages for row in page} == {"fresh", "old", "no_signal"}


@pytest.mark.parametrize(
    "bad_filter,match",
    [
        (ParentRowFilter(field="doesNotExist", not_older_than=timedelta(days=90)), "missing requested column"),
        (ParentRowFilter(field="numComments", not_older_than=timedelta(days=90)), "can't be compared"),
    ],
)
def test_resolve_rejects_unfilterable_tables_so_callers_fall_back(
    tmp_path: Path, bad_filter: ParentRowFilter, match: str
) -> None:
    # The reader is a generator: an unvalidated filter would raise mid-pipeline, past the
    # API fallback. Resolve must reject a missing column and a physical type with no
    # defined time ordering while the fallback is still possible.
    uri = str(tmp_path / "issues_unfilterable")
    deltalake.write_deltalake(uri, pa.table({"id": ["1"], "num_comments": pa.array([3], type=pa.int64())}))

    with pytest.raises(WarehouseParentTableNotFoundError, match=match):
        _patched_resolve(uri, row_filter=bad_filter)


def test_row_filter_tightens_to_an_absolute_floor(tmp_path: Path) -> None:
    # The incremental caller passes its watermark so the scan stops reading issues it would
    # only discard per row. The tighter of the two floors has to win, or an incremental run
    # keeps paying for the whole snapshot.
    uri = _write_parent_table_with_ages(tmp_path, "string")
    watermark = datetime.now(UTC) - timedelta(days=2)

    pages = _patched_reader(
        uri,
        columns=["id"],
        page_size=10,
        row_filter=ParentRowFilter(field="lastSeen", not_older_than=timedelta(days=90), not_before=watermark),
    )

    # "fresh" is 5 days old, so the watermark excludes it where the 90-day window would not.
    assert {row["id"] for page in pages for row in page} == {"no_signal"}


@parameterized.expand(
    [
        ("relative_only", timedelta(days=90), None, False, -90),
        ("absolute_only", None, timedelta(days=2), False, -2),
        ("absolute_is_tighter", timedelta(days=90), timedelta(days=2), False, -2),
        ("relative_is_tighter", timedelta(days=1), timedelta(days=30), False, -1),
        ("naive_absolute_is_read_as_utc", None, timedelta(days=2), True, -2),
    ]
)
def test_parent_row_filter_floor_picks_the_tighter_bound(
    _name, not_older_than, not_before_ago, naive, expected_days
) -> None:
    now = datetime.now(UTC)
    not_before = None
    if not_before_ago is not None:
        not_before = now - not_before_ago
        if naive:
            not_before = not_before.replace(tzinfo=None)

    floor = ParentRowFilter(field="lastSeen", not_older_than=not_older_than, not_before=not_before).floor(now)

    assert floor == now + timedelta(days=expected_days)


def test_parent_row_filter_rejects_a_filter_with_no_floor() -> None:
    # Silently scanning everything is the failure this whole field exists to prevent.
    with pytest.raises(ValueError, match="not_older_than"):
        ParentRowFilter(field="lastSeen")


def test_positioned_pages_never_span_fragments(tmp_path: Path) -> None:
    # A page that spanned two files would make `position_after` name a row in the wrong one,
    # so a resumed fan-out would re-fetch or skip parents.
    uri = _write_multi_fragment_table(tmp_path, fragments=3, rows_per_fragment=4)

    pages = _patched_positioned_reader(uri, columns=["id"], page_size=10)

    assert [(page.fragment_index, page.row_offset, len(page.rows)) for page in pages] == [
        (0, 0, 4),
        (1, 0, 4),
        (2, 0, 4),
    ]


def test_resume_from_a_position_yields_exactly_the_unconsumed_rows(tmp_path: Path) -> None:
    uri = _write_multi_fragment_table(tmp_path, fragments=3, rows_per_fragment=4)
    version = deltalake.DeltaTable(uri).version()
    everything = [
        row["id"] for page in _patched_positioned_reader(uri, columns=["id"], page_size=10) for row in page.rows
    ]

    # Stop mid-fragment: consumed fragment 0 entirely, then two rows of fragment 1.
    resumed = _patched_positioned_reader(
        uri,
        columns=["id"],
        page_size=10,
        start_position=ScanPosition(fragment_index=1, row_offset=2, table_uri=uri, version=version),
    )

    assert [row["id"] for page in resumed for row in page.rows] == everything[6:]


@pytest.mark.parametrize("page_size", [1, 2, 3, 5])
def test_position_after_a_row_resumes_at_the_next_row(tmp_path: Path, page_size: int) -> None:
    # The contract a resumable fan-out relies on: checkpoint after finishing a parent, restart,
    # and the very next row is the one that never got processed — no gap, no repeat.
    uri = _write_multi_fragment_table(tmp_path, fragments=2, rows_per_fragment=5)
    version = deltalake.DeltaTable(uri).version()
    pages = _patched_positioned_reader(uri, columns=["id"], page_size=page_size)
    flat = [row["id"] for page in pages for row in page.rows]

    for stop_after, expected_remaining in enumerate(range(len(flat) - 1, -1, -1)):
        consumed = 0
        position = None
        for page in pages:
            for index in range(len(page.rows)):
                if consumed == stop_after:
                    position = page.position_after(index, table=ParentTableRef(uri=uri, version=version))
                    break
                consumed += 1
            if position is not None:
                break
        assert position is not None
        resumed = _patched_positioned_reader(uri, columns=["id"], page_size=page_size, start_position=position)
        assert [row["id"] for page in resumed for row in page.rows] == flat[stop_after + 1 :]
        assert len([row for page in resumed for row in page.rows]) == expected_remaining


def test_fragment_indexes_survive_a_filter_pruning_files(tmp_path: Path) -> None:
    # Indexes come from the full file list, so a filter that eliminates a whole fragment must
    # not renumber the ones after it — otherwise a stored position points at the wrong file
    # the moment the filter's floor moves.
    uri = str(tmp_path / "issues_pruned")
    now = datetime.now(UTC)
    deltalake.write_deltalake(
        uri,
        pa.table(
            {"id": ["old1", "old2"], "last_seen": [(now - timedelta(days=300)).strftime("%Y-%m-%dT%H:%M:%S")] * 2}
        ),
    )
    deltalake.write_deltalake(
        uri,
        pa.table({"id": ["new1", "new2"], "last_seen": [(now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")] * 2}),
        mode="append",
    )

    unfiltered = _patched_positioned_reader(uri, columns=["id"], page_size=10)
    index_of_new_rows = next(page.fragment_index for page in unfiltered if page.rows[0]["id"].startswith("new"))

    pages = _patched_positioned_reader(uri, columns=["id"], page_size=10, row_filter=_LAST_SEEN_FLOOR)

    assert [row["id"] for page in pages for row in page.rows] == ["new1", "new2"]
    # The surviving fragment keeps the index it has in the unfiltered list, rather than being
    # renumbered to 0 because the older file was pruned away.
    assert [page.fragment_index for page in pages] == [index_of_new_rows]


def test_a_pinned_version_keeps_its_positions_through_a_compaction(tmp_path: Path) -> None:
    # Positions are only meaningful because a pinned version's file list is immutable. Delta
    # compaction rewrites many files into one at a NEW version, so a scan that followed the
    # latest version would find its coordinates renumbered underneath it mid-fan-out.
    uri = _write_multi_fragment_table(tmp_path, fragments=4, rows_per_fragment=3)
    pinned = deltalake.DeltaTable(uri).version()
    before = [row["id"] for page in _patched_positioned_reader(uri, columns=["id"], page_size=10) for row in page.rows]

    deltalake.DeltaTable(uri).optimize.compact()

    assert deltalake.DeltaTable(uri).version() > pinned
    resumed = _patched_positioned_reader(
        uri,
        version=pinned,
        columns=["id"],
        page_size=10,
        start_position=ScanPosition(fragment_index=2, row_offset=0, table_uri=uri, version=pinned),
    )
    assert [row["id"] for page in resumed for row in page.rows] == before[6:]


def _table_with_a_later_commit(tmp_path: Path) -> tuple[str, int, ParentTableRef]:
    uri = _write_parent_table(tmp_path)
    checkpointed = deltalake.DeltaTable(uri).version()
    deltalake.write_deltalake(
        uri, pa.table({"id": ["1"], "last_seen": ["2026-04-01"], "title": ["z"]}), mode="overwrite"
    )
    return uri, checkpointed, ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version())


def test_pin_parent_table_version_reads_the_checkpointed_snapshot(tmp_path: Path) -> None:
    uri, checkpointed, newest = _table_with_a_later_commit(tmp_path)

    with patch.object(warehouse_parent, "delta_storage_options", return_value={}):
        pinned = pin_parent_table_version(newest, checkpointed)

    assert pinned == ParentTableRef(uri=uri, version=checkpointed)
    assert sorted(
        row["id"] for page in _patched_reader(uri, version=checkpointed, columns=["id"], page_size=10) for row in page
    ) == ["1", "2", "3"]


def test_pin_parent_table_version_keeps_the_current_pin(tmp_path: Path) -> None:
    _uri, _checkpointed, newest = _table_with_a_later_commit(tmp_path)

    assert pin_parent_table_version(newest, newest.version) is newest


@pytest.mark.parametrize(
    "rollback,sweep_budget,version_offset",
    [
        (timedelta(0), timedelta(0), 0),
        (warehouse_parent.MAX_SNAPSHOT_ROLLBACK, warehouse_parent.MAX_SNAPSHOT_ROLLBACK, 0),
        (warehouse_parent.MAX_SNAPSHOT_ROLLBACK, warehouse_parent.RESUMED_SWEEP_BUDGET, 5),
    ],
    ids=["outside_the_vacuum_window", "no_retention_left_for_the_sweep", "newer_than_the_table"],
)
def test_pin_parent_table_version_refuses_a_version_it_cannot_vouch_for(
    rollback: timedelta, sweep_budget: timedelta, version_offset: int, tmp_path: Path
) -> None:
    _uri, checkpointed, newest = _table_with_a_later_commit(tmp_path)

    with (
        patch.object(warehouse_parent, "delta_storage_options", return_value={}),
        patch.object(warehouse_parent, "MAX_SNAPSHOT_ROLLBACK", rollback),
        patch.object(warehouse_parent, "RESUMED_SWEEP_BUDGET", sweep_budget),
    ):
        assert pin_parent_table_version(newest, checkpointed + version_offset) is None


def test_pin_parent_table_version_refuses_a_version_whose_log_is_gone(tmp_path: Path) -> None:
    uri, checkpointed, newest = _table_with_a_later_commit(tmp_path)
    deltalake.DeltaTable(uri).create_checkpoint()
    # The commit after the checkpointed version stays, so the history check still passes.
    (Path(uri) / "_delta_log" / f"{checkpointed:020d}.json").unlink()

    with patch.object(warehouse_parent, "delta_storage_options", return_value={}):
        assert pin_parent_table_version(newest, checkpointed) is None


def test_parent_table_id_survives_writes_but_not_a_rebuild(tmp_path: Path) -> None:
    uri, checkpointed, newest = _table_with_a_later_commit(tmp_path)

    with patch.object(warehouse_parent, "delta_storage_options", return_value={}):
        original = parent_table_id(ParentTableRef(uri=uri, version=checkpointed))
        assert original is not None
        assert parent_table_id(newest) == original

        shutil.rmtree(uri)
        rebuilt = ParentTableRef(uri=_write_parent_table(tmp_path), version=0)
        assert parent_table_id(rebuilt) != original


def test_scan_position_matches_only_its_own_table_version_and_filter() -> None:
    # The guard a caller uses before trusting stored state: offsets count emitted rows, so a
    # different table, version or moved filter floor makes the same offset a different row.
    table = ParentTableRef(uri="s3://bucket/table", version=7)
    position = ScanPosition(
        fragment_index=0,
        row_offset=3,
        table_uri="s3://bucket/table",
        version=7,
        filter_fingerprint="last_seen>=2026-05-01",
    )

    assert position.matches(table, "last_seen>=2026-05-01")
    assert not position.matches(table, "last_seen>=2026-06-01")
    assert not position.matches(ParentTableRef(uri="s3://bucket/table", version=8), "last_seen>=2026-05-01")
    assert not position.matches(table, None)
    # Delta versions restart at 0 when a table is recreated, so a position from a different
    # table at the same version number must not pass — it would skip fragments in a table the
    # scan has never read.
    assert not position.matches(ParentTableRef(uri="s3://bucket/rebuilt", version=7), "last_seen>=2026-05-01")


def test_position_after_stamps_the_table_identity_it_was_given(tmp_path: Path) -> None:
    # The guard in `matches` is only worth anything if the positions the scan hands out carry
    # the identity to check. A checkpoint that recorded version alone would pass validation
    # against a rebuilt table sitting at the same version number.
    uri = _write_multi_fragment_table(tmp_path, fragments=2, rows_per_fragment=3)
    ref = ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version())
    page = _patched_positioned_reader(uri, columns=["id"], page_size=10)[0]

    position = page.position_after(0, table=ref)

    assert position.table_uri == uri
    assert position.version == ref.version
    assert position.matches(ref, None)
    assert not position.matches(ParentTableRef(uri=str(tmp_path / "rebuilt"), version=ref.version), None)


def test_the_plain_reader_reraises_even_if_the_scan_swallows_the_exception() -> None:
    # The wrapper hands the consumer's exception to the scan so the outcome is classified
    # correctly. A scan that swallowed it and kept yielding would leave the consumer's error
    # lost, so the wrapper re-raises rather than trusting the scan to do it.
    def _swallowing_scan(**_kwargs):
        try:
            yield warehouse_parent.ParentPage(rows=[{"id": "1"}], fragment_index=0, row_offset=0)
        except BaseException:
            yield warehouse_parent.ParentPage(rows=[{"id": "2"}], fragment_index=0, row_offset=1)

    with patch.object(warehouse_parent, "iter_parent_pages_with_positions", _swallowing_scan):
        pages = warehouse_parent.iter_parent_pages_from_warehouse(
            table=ParentTableRef(uri="s3://bucket/table", version=1),
            parent_name="issues",
            columns=["id"],
            page_size=10,
            schema_name="issue_hashes",
        )
        next(pages)
        with pytest.raises(RuntimeError, match="consumer blew up"):
            pages.throw(RuntimeError("consumer blew up"))


def test_plain_reader_still_yields_bare_pages(tmp_path: Path) -> None:
    # The pre-existing callers take `list[dict]`; the positioned generator is additive.
    uri = _write_multi_fragment_table(tmp_path, fragments=2, rows_per_fragment=3)

    pages = _patched_reader(uri, columns=["id"], page_size=10)
    positioned = _patched_positioned_reader(uri, columns=["id"], page_size=10)

    assert [[row["id"] for row in page] for page in pages] == [[row["id"] for row in page.rows] for page in positioned]
    assert sorted(row["id"] for page in pages for row in page) == ["f0r0", "f0r1", "f0r2", "f1r0", "f1r1", "f1r2"]
