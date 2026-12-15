from datetime import UTC, datetime
from uuid import uuid4

import pytest
from unittest.mock import Mock, patch

from django.test import override_settings

import dagster
from dagster import build_op_context

from posthog.clickhouse.cluster import NodeRole, Query
from posthog.dags.data_deletion_requests import _MAX_DEFERRED_UUID_SELECTION, _select_uuids_with_cutoff
from posthog.dags.deletes import (
    AdhocEventDeletesDictionary,
    DeferredUuidQueueDeletesTable,
    DeleteConfig,
    PendingDeletesDictionary,
    PendingDeletesTable,
    _count_unswept_rows,
    _create_deferred_uuid_queue_dict,
    mark_deletions_verified,
)
from posthog.models.deferred_uuid_deletion import (
    CLICKHOUSE_QUEUE_STORE_ID,
    ClaimRef,
    DeferredUuidDeletionStoreAck,
    DeferredUuidSelectionTooLarge,
    SourceClockUnavailable,
    begin_operation,
    begin_producer_batch_selection,
    claim_batch,
    enqueue_producer_batch,
    ensure_store,
    seal_operation,
    seal_producer_batch,
)
from posthog.models.deletion_targets import EVENTS, TargetPlacement

TEAM = 7
CUTOFF = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)


class _FakeResult:
    def __init__(self, value=None) -> None:
        self._value = value

    def result(self):
        return self._value


class _FakeCluster:
    def __init__(self, *, loaded_count: int = 0) -> None:
        self.loaded_count = loaded_count
        self.populated = None
        self.host_calls: list[object] = []

    def map_all_hosts(self, fn):
        return _FakeResult()

    def any_host_by_role(self, fn, node_role=NodeRole.DATA):
        self.host_calls.append(fn)
        if isinstance(fn, Query):
            if "INSERT INTO" in fn.query:
                self.populated = fn.parameters
            return _FakeResult([])
        if getattr(fn, "__name__", "") == "count_ids":
            return _FakeResult(self.loaded_count)
        return _FakeResult()

    def any_host(self, fn):
        raise AssertionError("legacy adhoc mark must not run in queue mode")


def _make_claimed_operation(request_id=None):
    operation = begin_operation(team_id=TEAM, expected_batch_ids=["batch"], request_id=request_id)
    begin_producer_batch_selection(operation.operation_id, "batch")
    seal_producer_batch(operation.operation_id, "batch", [("shard", TEAM, uuid4())], CUTOFF)
    seal_operation(operation.operation_id)
    enqueue_producer_batch(operation.operation_id, "batch")
    ensure_store(CLICKHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, 10)
    assert claim is not None
    return operation, claim


def test_queue_table_and_dictionary_use_utc_microsecond_datetime64() -> None:
    table = DeferredUuidQueueDeletesTable(token="batch_1")
    assert "created_at DateTime64(6, 'UTC')" in table.create_table_query
    assert "team_id Int64" in table.create_table_query
    assert "uuid UUID" in table.create_table_query
    dictionary = AdhocEventDeletesDictionary(source=table)
    assert "created_at DateTime64(6, 'UTC')" in dictionary.schema
    assert "toDateTime64(max(created_at), 6, 'UTC')" in dictionary.query
    assert "max(is_deleted) = 0" in dictionary.query


@pytest.mark.django_db
@override_settings(DEFERRED_UUID_DELETION_QUEUE_ENABLED=True)
def test_create_deferred_uuid_queue_dict_passes_aware_datetimes_and_checks_loaded_count() -> None:
    operation, claim = _make_claimed_operation()
    cluster = _FakeCluster(loaded_count=len(claim.cutoffs))
    context = Mock()
    context.log = Mock()
    with (
        patch("posthog.dags.deletes.create_on_every_cluster"),
        patch("posthog.dags.deletes.sweep_clusters", return_value=[]),
    ):
        dictionary = _create_deferred_uuid_queue_dict(context, ["sharded_events"], DeleteConfig(), cluster)

    assert cluster.populated is not None
    row = cluster.populated[0]
    assert row["team_id"] == TEAM
    assert row["created_at"] == CUTOFF
    assert row["created_at"].tzinfo is not None
    assert row["created_at"].microsecond == 123456
    assert isinstance(row["created_at"], datetime)
    assert dictionary.queue_claim == ClaimRef(
        store_id=CLICKHOUSE_QUEUE_STORE_ID,
        batch_id=claim.batch_id,
        operation_id=operation.operation_id,
        team_id=TEAM,
    )

    mismatch_cluster = _FakeCluster(loaded_count=0)
    with (
        patch("posthog.dags.deletes.create_on_every_cluster"),
        patch("posthog.dags.deletes.sweep_clusters", return_value=[]),
        pytest.raises(dagster.Failure, match="loaded 0 rows, expected 1"),
    ):
        _create_deferred_uuid_queue_dict(context, ["sharded_events"], DeleteConfig(), mismatch_cluster)


@pytest.mark.django_db
def test_survivor_counts_are_limited_to_the_claimed_team() -> None:
    cluster = Mock()
    cluster.any_host_by_role.return_value = _FakeResult([])
    pending = PendingDeletesDictionary(source=PendingDeletesTable(timestamp=datetime(2026, 9, 1, tzinfo=UTC)))
    adhoc = AdhocEventDeletesDictionary(source=DeferredUuidQueueDeletesTable(token="batch_1"))
    captured: list[tuple[str, dict]] = []

    def fake_count_through(context, runner, table, params, max_execution_time, predicate):
        captured.append((predicate, params))
        return 0

    with (
        patch(
            "posthog.dags.deletes.resolve_placements", return_value=[TargetPlacement(target=EVENTS, cluster=cluster)]
        ),
        patch("posthog.dags.deletes._present_document_embedding_tables", return_value=[]),
        patch("posthog.dags.deletes._count_through", side_effect=fake_count_through),
    ):
        counts = _count_unswept_rows(Mock(), cluster, [EVENTS], pending, adhoc, 30, verification_team_id=TEAM)

    assert counts == {EVENTS.read_table: 0}
    assert len(captured) == 1
    predicate, params = captured[0]
    assert "team_id = %(verification_team_id)s" in predicate
    assert params["verification_team_id"] == TEAM


@pytest.mark.django_db
def test_mark_deletions_verified_queue_mode_acks_and_skips_legacy_mark() -> None:
    operation, claim = _make_claimed_operation()
    cluster = _FakeCluster()
    pending = PendingDeletesDictionary(source=PendingDeletesTable(timestamp=datetime(2026, 9, 1, tzinfo=UTC)))
    adhoc = AdhocEventDeletesDictionary(
        source=DeferredUuidQueueDeletesTable(token="batch_1"),
        queue_claim=ClaimRef(
            store_id=CLICKHOUSE_QUEUE_STORE_ID,
            batch_id=claim.batch_id,
            operation_id=operation.operation_id,
            team_id=TEAM,
        ),
    )
    with patch("posthog.dags.deletes._count_unswept_rows", return_value={"events": 0}):
        resources = mark_deletions_verified(build_op_context(), [], DeleteConfig(), cluster, pending, adhoc)

    assert resources.adhoc_event_deletes_dictionary is adhoc
    assert (
        DeferredUuidDeletionStoreAck.objects.unscoped()
        .filter(store_id=CLICKHOUSE_QUEUE_STORE_ID, operation=operation)
        .exists()
    )


@pytest.mark.django_db
def test_mark_deletions_verified_queue_mode_refuses_survivors_without_ack() -> None:
    operation, claim = _make_claimed_operation()
    cluster = _FakeCluster()
    pending = PendingDeletesDictionary(source=PendingDeletesTable(timestamp=datetime(2026, 9, 1, tzinfo=UTC)))
    adhoc = AdhocEventDeletesDictionary(
        source=DeferredUuidQueueDeletesTable(token="batch_1"),
        queue_claim=ClaimRef(
            store_id=CLICKHOUSE_QUEUE_STORE_ID,
            batch_id=claim.batch_id,
            operation_id=operation.operation_id,
            team_id=TEAM,
        ),
    )
    with (
        patch("posthog.dags.deletes._count_unswept_rows", return_value={"events": 1}),
        pytest.raises(dagster.Failure, match="verification failed"),
    ):
        mark_deletions_verified(build_op_context(), [], DeleteConfig(), cluster, pending, adhoc)
    assert not DeferredUuidDeletionStoreAck.objects.unscoped().filter(operation=operation).exists()


def test_select_uuids_with_cutoff_bounds_group_array_and_rejects_truncated_or_missing_clock() -> None:
    uuid_a = uuid4()
    uuid_b = uuid4()
    client = Mock()
    client.execute.return_value = [[CUTOFF, 2, [str(uuid_a), str(uuid_b)]]]
    cutoff, selected = _select_uuids_with_cutoff(client, "sharded_events", ("team_id = %(team_id)s", {"team_id": TEAM}))
    assert cutoff == CUTOFF
    assert selected == [uuid_a, uuid_b]
    sql = client.execute.call_args.args[0]
    assert "now64(3, 'UTC')" in sql
    assert f"groupArray({_MAX_DEFERRED_UUID_SELECTION})(uuid)" in sql
    assert "count() AS total" in sql
    assert client.execute.call_args.args[1] == {"team_id": TEAM}
    assert client.execute.call_args.kwargs["settings"] == {"max_execution_time": 1800}

    client.execute.return_value = [[CUTOFF, _MAX_DEFERRED_UUID_SELECTION + 1, [str(uuid_a)]]]
    with pytest.raises(DeferredUuidSelectionTooLarge):
        _select_uuids_with_cutoff(client, "sharded_events", ("team_id = %(team_id)s", {"team_id": TEAM}))

    client.execute.return_value = []
    with pytest.raises(SourceClockUnavailable):
        _select_uuids_with_cutoff(client, "sharded_events", ("team_id = %(team_id)s", {"team_id": TEAM}))


def test_select_uuids_with_cutoff_accepts_naive_utc_clock_without_losing_microseconds() -> None:
    naive = datetime(2026, 1, 2, 3, 4, 5, 123456)
    client = Mock()
    client.execute.return_value = [[naive, 0, []]]
    cutoff, selected = _select_uuids_with_cutoff(client, "sharded_events", ("team_id = %(team_id)s", {"team_id": TEAM}))
    assert cutoff == CUTOFF
    assert cutoff.tzinfo is not None
    assert selected == []
