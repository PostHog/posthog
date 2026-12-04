from datetime import UTC, datetime, timedelta

from posthog.test.base import BaseTest

from parameterized import parameterized

from products.data_modeling.backend.facade.contracts import SnapshotRunConflictError
from products.data_modeling.backend.logic.snapshot import (
    SNAPSHOT_LOCK_TTL,
    SnapshotConfig,
    begin_snapshot_run,
    finish_snapshot_run,
    needs_history_reset,
    parse_snapshot_config,
    record_history_table,
    renew_snapshot_lock,
)
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery

NOW = datetime(2026, 12, 1, 10, tzinfo=UTC)
CHECK = SnapshotConfig(strategy="check", unique_key=("id",))


class TestSnapshotConfig(BaseTest):
    @parameterized.expand(
        [
            ("absent", None, None),
            ("timestamp_strategy", {"strategy": "timestamp", "unique_key": ["id"]}, None),
            ("no_key", {"strategy": "check", "unique_key": []}, None),
            ("check", {"strategy": "check", "unique_key": ["id", "region"]}, ("id", "region")),
        ]
    )
    def test_parse(self, _name: str, raw: dict | None, unique_key: tuple[str, ...] | None) -> None:
        parsed = parse_snapshot_config(raw)

        assert (parsed.unique_key if parsed else None) == unique_key

    @parameterized.expand(
        [
            ("becomes_a_snapshot", None, CHECK, False),
            ("stops_being_a_snapshot", CHECK, None, True),
            (
                "key_reordered",
                SnapshotConfig(strategy="check", unique_key=("a", "b")),
                SnapshotConfig(strategy="check", unique_key=("b", "a")),
                False,
            ),
            ("key_changed", CHECK, SnapshotConfig(strategy="check", unique_key=("other",)), True),
            ("strategy_changed", CHECK, SnapshotConfig(strategy="timestamp", unique_key=("id",)), True),
        ]
    )
    def test_needs_history_reset(
        self, _name: str, old: SnapshotConfig | None, new: SnapshotConfig | None, expected: bool
    ) -> None:
        assert needs_history_reset(old, new) is expected


class TestSnapshotRunLock(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="customers",
            query={"query": "SELECT 1 AS id"},
            snapshot_config={"strategy": "check", "unique_key": ["id"]},
        )

    def test_retry_of_the_same_job_continues_its_run(self) -> None:
        first = begin_snapshot_run(self.saved_query.id, "job-a", now=NOW)
        retry = begin_snapshot_run(self.saved_query.id, "job-a", now=NOW + timedelta(minutes=5))

        assert (retry.sequence, retry.started_at) == (first.sequence, first.started_at) == (1, NOW)

    def test_another_job_fails_while_the_lock_is_held(self) -> None:
        begin_snapshot_run(self.saved_query.id, "job-a", now=NOW)

        with self.assertRaises(SnapshotRunConflictError):
            begin_snapshot_run(self.saved_query.id, "job-b", now=NOW + timedelta(minutes=1))

    def test_next_job_gets_the_next_sequence_after_release_or_expiry(self) -> None:
        begin_snapshot_run(self.saved_query.id, "job-a", now=NOW)
        finish_snapshot_run(self.saved_query.id, "job-a")
        second = begin_snapshot_run(self.saved_query.id, "job-b", now=NOW + timedelta(hours=1))
        third = begin_snapshot_run(self.saved_query.id, "job-c", now=NOW + timedelta(hours=2))

        assert (second.sequence, third.sequence, third.started_at) == (2, 3, NOW + timedelta(hours=2))

    def test_renewal_keeps_the_lock_past_its_ttl(self) -> None:
        begin_snapshot_run(self.saved_query.id, "job-a", now=NOW)
        renew_snapshot_lock(self.saved_query.id, "job-a", now=NOW + SNAPSHOT_LOCK_TTL - timedelta(minutes=1))

        with self.assertRaises(SnapshotRunConflictError):
            begin_snapshot_run(self.saved_query.id, "job-b", now=NOW + SNAPSHOT_LOCK_TTL + timedelta(minutes=1))

    def test_renewal_fails_once_another_job_holds_the_lock(self) -> None:
        begin_snapshot_run(self.saved_query.id, "job-a", now=NOW)
        begin_snapshot_run(self.saved_query.id, "job-b", now=NOW + SNAPSHOT_LOCK_TTL + timedelta(minutes=1))

        with self.assertRaises(SnapshotRunConflictError):
            renew_snapshot_lock(self.saved_query.id, "job-a")

    def test_history_table_is_recorded_only_by_the_lock_holder(self) -> None:
        begin_snapshot_run(self.saved_query.id, "job-a", now=NOW)
        DataWarehouseSavedQuery.objects.filter(pk=self.saved_query.pk).update(snapshot_state=None)

        assert record_history_table(self.saved_query.id, "job-a", "s3://bucket/history") is False
        self.saved_query.refresh_from_db()
        assert self.saved_query.snapshot_state is None
