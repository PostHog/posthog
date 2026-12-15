import threading
from datetime import (
    UTC,
    datetime,
    timedelta,
    timezone as dt_timezone,
)
from uuid import UUID, uuid4

import pytest
from unittest.mock import patch

from django.db import DatabaseError, IntegrityError, connections, transaction
from django.test import override_settings

from posthog.models.deferred_uuid_deletion import (
    CLICKHOUSE_QUEUE_STORE_ID,
    WAREHOUSE_QUEUE_STORE_ID,
    AckResult,
    BatchNotVerified,
    ClaimedBatch,
    ClaimedCutoff,
    ClaimedKey,
    DeferredUuidDeletionEnqueuedBatch,
    DeferredUuidDeletionProducerBatch,
    DeferredUuidDeletionQueueEntry,
    DeferredUuidDeletionSealedKey,
    DeferredUuidDeletionStoreAck,
    DeferredUuidDeletionStoreBatch,
    DeferredUuidDeletionStoreBatchKey,
    OperationClosed,
    OperationExpired,
    OperationIncomplete,
    OperationMismatch,
    OperationNotSealed,
    ProducerBatchCutoffMismatch,
    ProducerBatchMembershipMismatch,
    ProducerBatchSelectionIncomplete,
    RecoveryEvidenceMismatch,
    RecoveryStateConflict,
    SourceClockUnavailable,
    StoreOffline,
    acknowledge_batch,
    begin_operation,
    begin_producer_batch_selection,
    claim_batch,
    claimed_keys_for_batch,
    close_operation,
    close_operations_for_request,
    enqueue_producer_batch,
    ensure_batch_recovery_evidence,
    ensure_store,
    format_rfc3339_utc,
    get_batch_recovery_state,
    operation_id_for_request,
    pending_queue_uuids_by_team,
    pending_queue_uuids_for_request,
    pending_queue_work_for_request,
    persist_batch_prepared_state,
    record_batch_recovery_state,
    register_store,
    seal_operation,
    seal_producer_batch,
    selected_rows_for_batch,
    selection_digest,
    verify_batch,
)

TEAM = 7
OTHER_TEAM = 8
CUTOFF = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)


def _sealed_operation(
    *,
    team_id: int = TEAM,
    batch_ids: tuple[str, ...] = ("events:shard:1",),
    keys_by_batch: dict[str, list[tuple[str, int, UUID]]] | None = None,
    cutoff: datetime = CUTOFF,
    operation_id: UUID | None = None,
    request_id: UUID | None = None,
    expires_at: datetime | None = None,
):
    operation = begin_operation(
        team_id=team_id,
        expected_batch_ids=batch_ids,
        operation_id=operation_id,
        request_id=request_id,
        expires_at=expires_at,
    )
    keys_by_batch = keys_by_batch or {}
    for batch_id in batch_ids:
        batch = begin_producer_batch_selection(operation.operation_id, batch_id)
        if batch.sealed_at is None:
            seal_producer_batch(operation.operation_id, batch_id, keys_by_batch.get(batch_id, []), cutoff)
    return seal_operation(operation.operation_id)


def _enqueued_operation(*, team_id: int = TEAM, uuids: list[UUID] | None = None, batch_ids=("batch-a",)):
    keys = [(batch_id, team_id, value) for batch_id in batch_ids for value in (uuids or [uuid4()])]
    operation = _sealed_operation(
        team_id=team_id,
        batch_ids=batch_ids,
        keys_by_batch={batch_id: [key for key in keys if key[0] == batch_id] for batch_id in batch_ids},
    )
    for batch_id in batch_ids:
        enqueue_producer_batch(operation.operation_id, batch_id)
    return operation


def _claim_and_ack(store_id: str, limit: int = 10_000) -> ClaimedBatch | None:
    claim = claim_batch(store_id, limit)
    if claim is None:
        return None
    verify_batch(store_id, claim.batch_id)
    acknowledge_batch(store_id, claim.batch_id)
    return claim


@pytest.mark.django_db
def test_operation_freezes_expected_batches_and_rejects_changed_retry() -> None:
    operation_id = uuid4()
    request_id = uuid4()
    operation = begin_operation(
        team_id=TEAM,
        expected_batch_ids=["events:shard:1", "events:shard:2"],
        operation_id=operation_id,
        request_id=request_id,
    )
    assert set(
        DeferredUuidDeletionProducerBatch.objects.filter(operation=operation).values_list(
            "original_batch_id", flat=True
        )
    ) == {"events:shard:1", "events:shard:2"}

    same = begin_operation(
        team_id=TEAM,
        expected_batch_ids=["events:shard:1", "events:shard:2"],
        operation_id=operation_id,
        request_id=request_id,
    )
    assert same.pk == operation.pk

    with pytest.raises(OperationMismatch):
        begin_operation(
            team_id=TEAM,
            expected_batch_ids=["events:shard:1"],
            operation_id=operation_id,
            request_id=request_id,
        )
    with pytest.raises(OperationMismatch):
        begin_operation(
            team_id=OTHER_TEAM, expected_batch_ids=["events:shard:1", "events:shard:2"], operation_id=operation_id
        )
    with pytest.raises(OperationMismatch):
        begin_operation(
            team_id=TEAM,
            expected_batch_ids=["events:shard:1", "events:shard:2"],
            operation_id=operation_id,
            request_id=uuid4(),
        )


@pytest.mark.django_db
def test_seal_operation_requires_every_expected_batch_and_sets_retention() -> None:
    operation = begin_operation(team_id=TEAM, expected_batch_ids=["a", "b"])
    begin_producer_batch_selection(operation.operation_id, "a")
    seal_producer_batch(operation.operation_id, "a", [], CUTOFF)
    with pytest.raises(OperationIncomplete, match="b"):
        seal_operation(operation.operation_id)

    begin_producer_batch_selection(operation.operation_id, "b")
    seal_producer_batch(operation.operation_id, "b", [], CUTOFF)
    sealed = seal_operation(operation.operation_id)
    assert sealed.sealed_at is not None
    assert sealed.expires_at is not None
    assert sealed.expires_at - sealed.sealed_at == timedelta(days=90)
    assert seal_operation(operation.operation_id).pk == operation.pk


@pytest.mark.django_db
def test_seal_operation_does_not_precede_a_future_source_cutoff() -> None:
    operation = begin_operation(team_id=TEAM, expected_batch_ids=["a"])
    begin_producer_batch_selection(operation.operation_id, "a")
    future_cutoff = datetime.now(UTC) + timedelta(minutes=5)
    seal_producer_batch(operation.operation_id, "a", [], future_cutoff)

    sealed = seal_operation(operation.operation_id)
    assert sealed.sealed_at == future_cutoff
    assert sealed.expires_at == future_cutoff + timedelta(days=90)


@pytest.mark.django_db
def test_selection_start_blocks_resampling_until_recovered_seal() -> None:
    operation = begin_operation(team_id=TEAM, expected_batch_ids=["a"])
    first = begin_producer_batch_selection(operation.operation_id, "a")
    assert first.started_at is not None
    with pytest.raises(ProducerBatchSelectionIncomplete):
        begin_producer_batch_selection(operation.operation_id, "a")

    key = ("shard-1", TEAM, uuid4())
    recovered = seal_producer_batch(operation.operation_id, "a", [key], CUTOFF)
    assert recovered.sealed_at is not None
    assert recovered.sampled_cutoff == CUTOFF
    assert begin_producer_batch_selection(operation.operation_id, "a").pk == first.pk


@pytest.mark.django_db
def test_sealed_batch_cutoff_and_membership_are_immutable_and_enqueue_requires_operation_seal() -> None:
    operation = begin_operation(team_id=TEAM, expected_batch_ids=["a"])
    begin_producer_batch_selection(operation.operation_id, "a")
    key = ("shard-1", TEAM, uuid4())
    seal_producer_batch(operation.operation_id, "a", [key], CUTOFF)

    with pytest.raises(OperationNotSealed):
        enqueue_producer_batch(operation.operation_id, "a")

    with pytest.raises(ProducerBatchCutoffMismatch):
        seal_producer_batch(operation.operation_id, "a", [key], CUTOFF + timedelta(microseconds=1))
    with pytest.raises(ProducerBatchMembershipMismatch):
        seal_producer_batch(operation.operation_id, "a", [("shard-1", TEAM, uuid4())], CUTOFF)

    sealed = seal_operation(operation.operation_id)
    result = enqueue_producer_batch(sealed.operation_id, "a")
    assert result.result == "inserted"
    assert result.inserted_keys == 1
    assert result.cutoff == CUTOFF

    retry = enqueue_producer_batch(sealed.operation_id, "a")
    assert retry.result == "existing"
    assert retry.inserted_keys == 0
    assert retry.cutoff == CUTOFF
    with pytest.raises(ProducerBatchCutoffMismatch):
        enqueue_producer_batch(sealed.operation_id, "a", sampled_cutoff=CUTOFF + timedelta(microseconds=1))


@pytest.mark.django_db
def test_cutoff_requires_source_clock_and_preserves_utc_microseconds() -> None:
    operation = begin_operation(team_id=TEAM, expected_batch_ids=["a"])
    begin_producer_batch_selection(operation.operation_id, "a")
    with pytest.raises(SourceClockUnavailable):
        seal_producer_batch(operation.operation_id, "a", [], None)
    # A failed seal leaves the batch recoverable with a real source clock.
    non_utc = datetime(2026, 1, 2, 8, 34, 5, 123456, tzinfo=dt_timezone(timedelta(hours=5, minutes=30)))
    sealed = seal_producer_batch(operation.operation_id, "a", [("shard-1", TEAM, uuid4())], non_utc)
    assert sealed.sampled_cutoff == CUTOFF

    operation = seal_operation(operation.operation_id)
    result = enqueue_producer_batch(operation.operation_id, "a")
    assert result.cutoff == CUTOFF
    assert result.cutoff.microsecond == 123456
    assert result.cutoff.tzinfo is not None
    stored = DeferredUuidDeletionEnqueuedBatch.objects.get(operation=operation, original_batch_id="a")
    assert stored.enqueue_cutoff == CUTOFF
    assert stored.enqueue_cutoff.microsecond == 123456
    assert format_rfc3339_utc(stored.enqueue_cutoff) == "2026-01-02T03:04:05.123456Z"


@pytest.mark.django_db
def test_seal_rejects_team_mismatch_and_empty_selection_is_recorded() -> None:
    operation = begin_operation(team_id=TEAM, expected_batch_ids=["a"])
    begin_producer_batch_selection(operation.operation_id, "a")
    with pytest.raises(OperationMismatch):
        seal_producer_batch(operation.operation_id, "a", [("shard-1", OTHER_TEAM, uuid4())], CUTOFF)
    seal_producer_batch(operation.operation_id, "a", [], CUTOFF)
    seal_operation(operation.operation_id)
    result = enqueue_producer_batch(operation.operation_id, "a")
    assert result.inserted_keys == 0
    assert DeferredUuidDeletionEnqueuedBatch.objects.filter(operation=operation, original_batch_id="a").exists()
    assert not DeferredUuidDeletionQueueEntry.objects.unscoped().filter(operation=operation).exists()


@pytest.mark.django_db
def test_append_only_queue_entry_trigger_and_composite_foreign_keys() -> None:
    uuid = uuid4()
    operation = _sealed_operation(
        batch_ids=("a",),
        keys_by_batch={"a": [("shard-1", TEAM, uuid)]},
    )
    enqueue_producer_batch(operation.operation_id, "a")
    entry = DeferredUuidDeletionQueueEntry.objects.unscoped().get(operation=operation, original_batch_id="a")

    with pytest.raises(DatabaseError):
        with transaction.atomic():
            DeferredUuidDeletionQueueEntry.objects.unscoped().filter(pk=entry.pk).update(uuid=uuid4())
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            DeferredUuidDeletionQueueEntry.objects.unscoped().filter(pk=entry.pk).delete()

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            DeferredUuidDeletionQueueEntry.objects.unscoped().create(
                operation=operation,
                original_batch_id="a",
                team_id=TEAM,
                uuid=uuid4(),
                enqueue_cutoff=CUTOFF + timedelta(microseconds=1),
            )

    store = ensure_store(CLICKHOUSE_QUEUE_STORE_ID)
    batch = DeferredUuidDeletionStoreBatch.objects.create(
        store=store, operation=operation, batch_id=1, claimed_at=datetime.now(UTC)
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            DeferredUuidDeletionStoreBatchKey.objects.unscoped().create(
                store=store,
                batch=batch,
                operation=operation,
                original_batch_id="a",
                team_id=TEAM,
                uuid=uuid4(),
            )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            DeferredUuidDeletionStoreAck.objects.unscoped().create(
                store=store,
                batch=batch,
                operation=operation,
                original_batch_id="a",
                team_id=TEAM,
                uuid=uuid4(),
                acknowledged_at=datetime.now(UTC),
            )


@pytest.mark.django_db
def test_claim_is_one_team_with_all_pending_keys_and_max_cutoff() -> None:
    early = CUTOFF
    later = CUTOFF + timedelta(seconds=5)
    uuid_a = uuid4()
    uuid_b = uuid4()
    operation = _sealed_operation(
        batch_ids=("batch-1", "batch-2"),
        keys_by_batch={
            "batch-1": [("shard-1", TEAM, uuid_a)],
            "batch-2": [("shard-1", TEAM, uuid_a), ("shard-1", TEAM, uuid_b)],
        },
        cutoff=early,
    )
    # Seal batch-2 with a later cutoff by constructing a fresh operation for the multi-cutoff case.
    other = _sealed_operation(
        batch_ids=("batch-2",),
        keys_by_batch={"batch-2": [("shard-1", TEAM, uuid_a), ("shard-1", TEAM, uuid_b)]},
        cutoff=later,
    )
    enqueue_producer_batch(operation.operation_id, "batch-1")
    enqueue_producer_batch(operation.operation_id, "batch-2")
    enqueue_producer_batch(other.operation_id, "batch-2")
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    register_store(WAREHOUSE_QUEUE_STORE_ID)

    # The earlier operation is claimed first, with both original batches' keys for uuid_a.
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    assert claim.team_id == TEAM
    assert claim.operation_id == operation.operation_id
    assert len(claim.cutoffs) == 2
    assert {cutoff.uuid for cutoff in claim.cutoffs} == {uuid_a, uuid_b}
    assert {cutoff.max_cutoff for cutoff in claim.cutoffs} == {early}
    assert len(claim.keys) == 3
    assert claim.sealed_at == operation.sealed_at
    assert claim.expires_at == operation.expires_at
    assert claim.selection_digest == selection_digest(claim)
    assert claim.selection_digest.startswith("sha256:")
    assert len(claim.selection_digest) == len("sha256:") + 64

    # The later operation's same UUIDs are a separate batch with the later cutoff.
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    second = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert second is not None
    assert second.operation_id == other.operation_id
    assert {cutoff.max_cutoff for cutoff in second.cutoffs} == {later}


@pytest.mark.django_db
def test_later_arrival_in_same_operation_is_claimed_separately() -> None:
    uuid = uuid4()
    operation = _sealed_operation(
        batch_ids=("batch-1", "batch-2"),
        keys_by_batch={
            "batch-1": [("shard-1", TEAM, uuid)],
            "batch-2": [("shard-1", TEAM, uuid)],
        },
    )
    enqueue_producer_batch(operation.operation_id, "batch-1")
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    first = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert first is not None
    assert len(first.keys) == 1
    assert first.keys[0].original_batch_id == "batch-1"

    # batch-2 is enqueued after the first claim; it must remain pending for a separate batch.
    enqueue_producer_batch(operation.operation_id, "batch-2")
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, first.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, first.batch_id)
    second = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert second is not None
    assert second.batch_id != first.batch_id
    assert [key.original_batch_id for key in second.keys] == ["batch-2"]


@pytest.mark.django_db
def test_claim_limit_and_resume_saved_batch_without_reassigning() -> None:
    uuids = [uuid4() for _ in range(5)]
    _enqueued_operation(uuids=uuids)
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    first = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=2)
    assert first is not None
    assert len(first.cutoffs) == 2
    # A second claim resumes the saved batch before claiming the next groups.
    resumed = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=2)
    assert resumed is not None
    assert resumed.batch_id == first.batch_id
    assert resumed.cutoffs == first.cutoffs
    assert len(DeferredUuidDeletionStoreBatch.objects.filter(store_id=CLICKHOUSE_QUEUE_STORE_ID)) == 1

    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, first.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, first.batch_id)
    second = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=2)
    assert second is not None
    assert second.batch_id == first.batch_id + 1
    assert len(second.cutoffs) == 2
    assert {cutoff.uuid for cutoff in second.cutoffs}.isdisjoint({cutoff.uuid for cutoff in first.cutoffs})


@pytest.mark.django_db
def test_acknowledge_requires_verification_and_only_acks_claimed_keys() -> None:
    _enqueued_operation(uuids=[uuid4(), uuid4()])
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=1)
    assert claim is not None
    with pytest.raises(BatchNotVerified):
        acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    result = acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert result == AckResult(acknowledged_keys=1, newly_acknowledged=1)
    assert (
        DeferredUuidDeletionStoreAck.objects.unscoped()
        .filter(store_id=CLICKHOUSE_QUEUE_STORE_ID, batch__batch_id=claim.batch_id)
        .count()
        == 1
    )
    assert claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=1).batch_id == claim.batch_id + 1


@pytest.mark.django_db
def test_store_offline_blocks_claim_verify_and_ack_under_lock() -> None:
    _enqueued_operation()
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    register_store(CLICKHOUSE_QUEUE_STORE_ID, online=False)
    with pytest.raises(StoreOffline):
        claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    with pytest.raises(StoreOffline):
        verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    register_store(CLICKHOUSE_QUEUE_STORE_ID, online=True)
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    register_store(CLICKHOUSE_QUEUE_STORE_ID, online=False)
    with pytest.raises(StoreOffline):
        acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    register_store(CLICKHOUSE_QUEUE_STORE_ID, online=True)
    assert acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id).newly_acknowledged == 1


@pytest.mark.django_db
def test_earlier_unsealed_operation_blocks_only_same_team() -> None:
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    blocked_team = begin_operation(team_id=TEAM, expected_batch_ids=["a"])
    later_same_team = _enqueued_operation(team_id=TEAM)
    other_team = _enqueued_operation(team_id=OTHER_TEAM)
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    assert claim.operation_id == other_team.operation_id
    assert claim.team_id == OTHER_TEAM
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10) is None
    assert blocked_team.sealed_at is None
    assert later_same_team.sealed_at is not None


@pytest.mark.django_db
def test_partially_enqueued_operation_blocks_later_same_team_until_completed() -> None:
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    partial = _sealed_operation(
        batch_ids=("one", "two"), keys_by_batch={"one": [("s", TEAM, uuid4())], "two": [("s", TEAM, uuid4())]}
    )
    enqueue_producer_batch(partial.operation_id, "one")
    later = _enqueued_operation(team_id=TEAM)
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    assert claim.operation_id == partial.operation_id
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    # The second batch is still not enqueued, so the later operation must wait.
    assert claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10) is None
    enqueue_producer_batch(partial.operation_id, "two")
    second = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert second is not None
    assert second.operation_id == partial.operation_id
    assert later.operation_id != partial.operation_id


@pytest.mark.django_db
def test_expired_open_batch_blocks_its_team_but_not_other_teams() -> None:
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    expired = _sealed_operation(
        team_id=TEAM,
        batch_ids=("a",),
        keys_by_batch={"a": [("s", TEAM, uuid4())]},
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    enqueue_producer_batch(expired.operation_id, "a")
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None and claim.operation_id == expired.operation_id

    other_team = _enqueued_operation(team_id=OTHER_TEAM)
    later_same_team = _enqueued_operation(team_id=TEAM)
    after_expiry = expired.expires_at + timedelta(seconds=1)
    with patch("posthog.models.deferred_uuid_deletion.timezone.now", return_value=after_expiry):
        with pytest.raises(OperationExpired):
            verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
        other_claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
        assert other_claim is not None
        assert other_claim.operation_id == other_team.operation_id
        verify_batch(CLICKHOUSE_QUEUE_STORE_ID, other_claim.batch_id)
        acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, other_claim.batch_id)
        # The expired open batch still blocks its own team's later operation.
        assert claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10) is None
        assert later_same_team.operation_id != expired.operation_id


@pytest.mark.django_db
def test_closed_and_expired_operations_reject_retries() -> None:
    operation = _enqueued_operation()
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    register_store(WAREHOUSE_QUEUE_STORE_ID)
    for store_id in (CLICKHOUSE_QUEUE_STORE_ID, WAREHOUSE_QUEUE_STORE_ID):
        claim = _claim_and_ack(store_id)
        assert claim is not None
    closed = close_operation(operation.operation_id)
    assert closed.state == "closed"
    with pytest.raises(OperationClosed):
        enqueue_producer_batch(operation.operation_id, "batch-a")
    with pytest.raises(OperationClosed):
        begin_producer_batch_selection(operation.operation_id, "batch-a")
    assert close_operation(operation.operation_id).state == "closed"

    expiring = _enqueued_operation()
    after_expiry = expiring.expires_at + timedelta(seconds=1)
    with patch("posthog.models.deferred_uuid_deletion.timezone.now", return_value=after_expiry):
        with pytest.raises(OperationExpired):
            enqueue_producer_batch(expiring.operation_id, "batch-a")


@pytest.mark.django_db
def test_close_requires_both_required_stores_and_every_key_acknowledged() -> None:
    operation = _enqueued_operation()
    ensure_store(CLICKHOUSE_QUEUE_STORE_ID)
    # Required warehouse store has not been registered yet.
    with pytest.raises(OperationIncomplete, match="warehouse"):
        close_operation(operation.operation_id)

    ensure_store(WAREHOUSE_QUEUE_STORE_ID)
    claim = _claim_and_ack(CLICKHOUSE_QUEUE_STORE_ID)
    assert claim is not None
    with pytest.raises(OperationIncomplete, match="warehouse"):
        close_operation(operation.operation_id)

    warehouse_claim = _claim_and_ack(WAREHOUSE_QUEUE_STORE_ID)
    assert warehouse_claim is not None
    assert warehouse_claim.batch_id == claim.batch_id
    closed = close_operation(operation.operation_id)
    assert closed.state == "closed"
    assert closed.closed_at is not None


@pytest.mark.django_db
def test_close_empty_selection_requires_both_stores_and_verification_waits_for_closure() -> None:
    request_id = uuid4()
    operation = _sealed_operation(batch_ids=("empty",), request_id=request_id)
    enqueue_producer_batch(operation.operation_id, "empty")
    assert pending_queue_work_for_request(request_id) == 1
    assert close_operations_for_request(request_id) == 0

    ensure_store(CLICKHOUSE_QUEUE_STORE_ID)
    ensure_store(WAREHOUSE_QUEUE_STORE_ID)
    assert close_operations_for_request(request_id) == 1
    assert pending_queue_work_for_request(request_id) == 0
    operation.refresh_from_db()
    assert operation.state == "closed"


@pytest.mark.django_db
def test_pending_counts_require_every_required_store_and_distinguish_uuids() -> None:
    request_id = uuid4()
    uuid_a = uuid4()
    uuid_b = uuid4()
    operation = _sealed_operation(
        batch_ids=("a",),
        keys_by_batch={"a": [("s", TEAM, uuid_a), ("s", TEAM, uuid_b)]},
        request_id=request_id,
    )
    enqueue_producer_batch(operation.operation_id, "a")
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    register_store(WAREHOUSE_QUEUE_STORE_ID)
    assert pending_queue_uuids_for_request(request_id) == 2
    assert pending_queue_uuids_by_team() == {TEAM: 2}

    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    # ClickHouse alone has acknowledged: both UUIDs still wait for the warehouse.
    assert pending_queue_uuids_for_request(request_id) == 2
    assert pending_queue_uuids_by_team() == {TEAM: 2}
    assert pending_queue_work_for_request(request_id) == 2

    warehouse_claim = claim_batch(WAREHOUSE_QUEUE_STORE_ID, limit=10)
    assert warehouse_claim is not None
    verify_batch(WAREHOUSE_QUEUE_STORE_ID, warehouse_claim.batch_id)
    acknowledge_batch(WAREHOUSE_QUEUE_STORE_ID, warehouse_claim.batch_id)
    assert pending_queue_uuids_for_request(request_id) == 0
    assert pending_queue_uuids_by_team() == {}
    # The operation is still open until close_operation runs.
    assert pending_queue_work_for_request(request_id) == 1
    close_operation(operation.operation_id)
    assert pending_queue_work_for_request(request_id) == 0


@pytest.mark.django_db
def test_claim_and_proof_fields_are_stable_for_the_same_batch() -> None:
    operation = _enqueued_operation()
    register_store(WAREHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(WAREHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    assert claim.team_id == TEAM
    assert claim.sealed_at == operation.sealed_at
    assert claim.expires_at == operation.expires_at
    assert selected_rows_for_batch(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id) == claim.cutoffs
    assert claimed_keys_for_batch(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id) == claim.keys
    assert selection_digest(claim) == claim.selection_digest


@pytest.mark.django_db
def test_selection_digest_matches_canonical_contract_vector() -> None:
    operation_id = UUID("00000000-0000-4000-8000-000000000001")
    uuid_a = UUID("00000000-0000-4000-8000-00000000000a")
    uuid_b = UUID("00000000-0000-4000-8000-00000000000b")
    batch = ClaimedBatch(
        store_id="warehouse",
        batch_id=42,
        operation_id=operation_id,
        team_id=7,
        sealed_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        expires_at=datetime(2026, 4, 1, 0, 0, 0, tzinfo=UTC),
        keys=(
            ClaimedKey(operation_id=operation_id, original_batch_id="batch-b", team_id=7, uuid=uuid_b),
            ClaimedKey(operation_id=operation_id, original_batch_id="batch-a", team_id=7, uuid=uuid_a),
        ),
        cutoffs=(
            ClaimedCutoff(team_id=7, uuid=uuid_b, max_cutoff=datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)),
            ClaimedCutoff(team_id=7, uuid=uuid_a, max_cutoff=datetime(2026, 1, 1, 0, 0, 0, 1, tzinfo=UTC)),
        ),
    )
    # Independent construction of the length-prefixed canonical stream.
    parts = [
        "hoglake-deletion-selection-v1",
        "warehouse",
        "42",
        "00000000-0000-4000-8000-000000000001",
        "2",
        "batch-a",
        "7",
        "00000000-0000-4000-8000-00000000000a",
        "batch-b",
        "7",
        "00000000-0000-4000-8000-00000000000b",
        "2",
        "7",
        "00000000-0000-4000-8000-00000000000a",
        "2026-01-01T00:00:00.000001Z",
        "7",
        "00000000-0000-4000-8000-00000000000b",
        "2026-01-02T03:04:05.123456Z",
    ]
    stream = b"".join(f"{len(part.encode())}:".encode() + part.encode() + b"\n" for part in parts)
    import hashlib

    expected = f"sha256:{hashlib.sha256(stream).hexdigest()}"
    assert selection_digest(batch) == expected
    assert format_rfc3339_utc(datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)) == "2026-01-02T03:04:05.123456Z"


@pytest.mark.django_db
def test_selection_digest_matches_go_golden_vector() -> None:
    operation_id = UUID("0192f5b0-1111-7abc-8def-0123456789ab")
    uuid_a = UUID("11111111-2222-3333-4444-555555555555")
    uuid_b = UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    batch = ClaimedBatch(
        store_id="warehouse",
        batch_id=42,
        operation_id=operation_id,
        team_id=7,
        sealed_at=datetime(2026, 3, 1, 12, 0, 1, tzinfo=UTC),
        expires_at=datetime(2026, 6, 1, tzinfo=UTC),
        keys=(
            ClaimedKey(operation_id=operation_id, original_batch_id="events:shard:1", team_id=7, uuid=uuid_a),
            ClaimedKey(operation_id=operation_id, original_batch_id="events:shard:1", team_id=7, uuid=uuid_b),
            ClaimedKey(operation_id=operation_id, original_batch_id="events:shard:2", team_id=7, uuid=uuid_a),
        ),
        cutoffs=(
            ClaimedCutoff(team_id=7, uuid=uuid_a, max_cutoff=datetime(2026, 3, 1, 12, 0, 0, 123456, tzinfo=UTC)),
            ClaimedCutoff(team_id=7, uuid=uuid_b, max_cutoff=datetime(2026, 3, 1, 12, 0, 0, 654321, tzinfo=UTC)),
        ),
    )
    assert selection_digest(batch) == ("sha256:8a57558e9107295adfc27cf26ee7136c770941c8d4dc5346c79ed492f6b9e9b6")


@pytest.mark.django_db
def test_recovery_evidence_and_prepared_state_are_immutable_and_survive_claim_resume() -> None:
    operation = _enqueued_operation()
    register_store(WAREHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(WAREHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    expected = [
        {"table": "events", "table_uuid": str(uuid4())},
        {"table": "events_tails", "table_uuid": str(uuid4())},
    ]
    evidence = ensure_batch_recovery_evidence(
        WAREHOUSE_QUEUE_STORE_ID,
        claim.batch_id,
        expected_tables=expected,
        selection_digest=claim.selection_digest,
    )
    assert evidence["status"] == "claimed"
    assert evidence["expected_tables"] == expected

    with pytest.raises(RecoveryEvidenceMismatch):
        ensure_batch_recovery_evidence(
            WAREHOUSE_QUEUE_STORE_ID,
            claim.batch_id,
            expected_tables=[expected[1], expected[0]],
            selection_digest=claim.selection_digest,
        )
    with pytest.raises(RecoveryEvidenceMismatch):
        ensure_batch_recovery_evidence(
            WAREHOUSE_QUEUE_STORE_ID,
            claim.batch_id,
            expected_tables=expected,
            selection_digest="sha256:" + "0" * 64,
        )

    prepared = {"idempotency_key": str(uuid4()), "commit_request": {"read_snapshot": 3}, "uploads": []}
    state = persist_batch_prepared_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id, prepared_attempt=prepared)
    assert state["status"] == "prepared"
    assert state["prepared_attempt"] == prepared
    assert (
        persist_batch_prepared_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id, prepared_attempt=prepared)[
            "prepared_attempt"
        ]
        == prepared
    )
    with pytest.raises(RecoveryEvidenceMismatch):
        persist_batch_prepared_state(
            WAREHOUSE_QUEUE_STORE_ID, claim.batch_id, prepared_attempt={**prepared, "idempotency_key": str(uuid4())}
        )

    state = record_batch_recovery_state(
        WAREHOUSE_QUEUE_STORE_ID,
        claim.batch_id,
        status="recovery_required",
        error_code="commit_ambiguous",
        recovery={"receipt": None, "uploads": prepared["uploads"]},
        expected_status="prepared",
        expected_version=int(state["version"]),
    )
    assert state["status"] == "recovery_required"
    assert state["prepared_attempt"] == prepared
    assert state["recovery"] == {"receipt": None, "uploads": []}
    assert get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id) == state
    assert claim_batch(WAREHOUSE_QUEUE_STORE_ID, limit=10).batch_id == claim.batch_id

    verify_batch(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    acknowledge_batch(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    acknowledged = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert acknowledged is not None
    assert acknowledged["status"] == "acknowledged"
    assert acknowledged["error_code"] is None
    assert acknowledged["prepared_attempt"] == prepared
    assert operation.pk == claim.operation_id


@pytest.mark.django_db(transaction=True)
def test_concurrent_committing_transition_has_one_winner_and_rejects_stale_error_write() -> None:
    _enqueued_operation()
    register_store(WAREHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(WAREHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    ensure_batch_recovery_evidence(
        WAREHOUSE_QUEUE_STORE_ID,
        claim.batch_id,
        expected_tables=[
            {"table": "events", "table_uuid": str(uuid4())},
            {"table": "events_tails", "table_uuid": str(uuid4())},
        ],
        selection_digest=claim.selection_digest,
    )
    prepared = persist_batch_prepared_state(
        WAREHOUSE_QUEUE_STORE_ID,
        claim.batch_id,
        prepared_attempt={"has_work": True, "idempotency_key": str(uuid4())},
    )
    prepared_version = int(prepared["version"])
    barrier = threading.Barrier(2)
    outcomes: list[object] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            observed = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
            assert observed is not None
            assert observed["status"] == "prepared"
            barrier.wait(timeout=10)
            outcomes.append(
                record_batch_recovery_state(
                    WAREHOUSE_QUEUE_STORE_ID,
                    claim.batch_id,
                    status="committing",
                    error_code=None,
                    expected_status="prepared",
                    expected_version=int(observed["version"]),
                )
            )
        except RecoveryStateConflict as error:
            outcomes.append(error)
        except BaseException as error:
            errors.append(error)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    winners = [outcome for outcome in outcomes if isinstance(outcome, dict)]
    conflicts = [outcome for outcome in outcomes if isinstance(outcome, RecoveryStateConflict)]
    assert len(winners) == 1
    assert len(conflicts) == 1
    winner = winners[0]
    assert winner["status"] == "committing"
    assert int(winner["version"]) == prepared_version + 1

    winner_error = record_batch_recovery_state(
        WAREHOUSE_QUEUE_STORE_ID,
        claim.batch_id,
        status="recovery_required",
        error_code="commit_ambiguous",
        recovery={"receipt": None},
        expected_status="committing",
        expected_version=prepared_version + 1,
    )
    assert winner_error["version"] == prepared_version + 2

    with pytest.raises(RecoveryStateConflict):
        record_batch_recovery_state(
            WAREHOUSE_QUEUE_STORE_ID,
            claim.batch_id,
            status="recovery_required",
            error_code="stale_owner",
            recovery={"receipt": "stale"},
            expected_status="prepared",
            expected_version=prepared_version,
        )
    current = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert current is not None
    assert current["status"] == "recovery_required"
    assert current["error_code"] == "commit_ambiguous"
    assert current["recovery"] == {"receipt": None}
    assert current["version"] == prepared_version + 2


@pytest.mark.django_db
def test_operation_id_for_request_is_stable_and_domain_separated() -> None:
    request_id = uuid4()
    assert operation_id_for_request(request_id) == operation_id_for_request(str(request_id))
    assert operation_id_for_request(request_id) != operation_id_for_request(uuid4())
    assert operation_id_for_request(request_id) != request_id


@pytest.mark.django_db
@override_settings(DEFERRED_UUID_DELETION_QUEUE_ENABLED=True)
def test_verify_queued_request_does_not_promote_after_clickhouse_only_ack() -> None:
    from posthog.models.data_deletion_request import (
        DataDeletionRequest,
        RequestStatus,
        RequestType,
        verify_queued_request,
    )

    request = DataDeletionRequest.objects.create(
        team_id=TEAM,
        request_type=RequestType.HOGQL_EVENT_REMOVAL,
        hogql_query="SELECT uuid FROM events",
        execution_mode="deferred",
        status=RequestStatus.QUEUED,
    )
    operation = _sealed_operation(
        batch_ids=("hogql",),
        keys_by_batch={"hogql": [("hogql", TEAM, uuid4())]},
        request_id=request.pk,
    )
    enqueue_producer_batch(operation.operation_id, "hogql")
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    register_store(WAREHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)

    with patch("posthog.models.data_deletion_request._count_via_sync_execute", return_value=0):
        outcome = verify_queued_request(request)
    assert outcome.remaining > 0
    assert outcome.promoted is False
    request.refresh_from_db()
    assert request.status == RequestStatus.QUEUED

    warehouse_claim = claim_batch(WAREHOUSE_QUEUE_STORE_ID, limit=10)
    assert warehouse_claim is not None
    verify_batch(WAREHOUSE_QUEUE_STORE_ID, warehouse_claim.batch_id)
    acknowledge_batch(WAREHOUSE_QUEUE_STORE_ID, warehouse_claim.batch_id)
    close_operation(operation.operation_id)
    with patch("posthog.models.data_deletion_request._count_via_sync_execute", return_value=0):
        outcome = verify_queued_request(request)
    assert outcome.remaining == 0
    assert outcome.promoted is True
    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED


@pytest.mark.django_db
@override_settings(DEFERRED_UUID_DELETION_QUEUE_ENABLED=True)
def test_verify_queued_request_waits_for_empty_selection_closure() -> None:
    from posthog.models.data_deletion_request import (
        DataDeletionRequest,
        RequestStatus,
        RequestType,
        verify_queued_request,
    )

    request = DataDeletionRequest.objects.create(
        team_id=TEAM,
        request_type=RequestType.HOGQL_EVENT_REMOVAL,
        hogql_query="SELECT uuid FROM events WHERE false",
        execution_mode="deferred",
        status=RequestStatus.QUEUED,
    )
    operation = _sealed_operation(batch_ids=("hogql",), request_id=request.pk)
    enqueue_producer_batch(operation.operation_id, "hogql")
    with patch("posthog.models.data_deletion_request._count_via_sync_execute", return_value=0):
        outcome = verify_queued_request(request)
    assert outcome.remaining == 1
    assert outcome.promoted is False

    ensure_store(CLICKHOUSE_QUEUE_STORE_ID)
    ensure_store(WAREHOUSE_QUEUE_STORE_ID)
    with patch("posthog.models.data_deletion_request._count_via_sync_execute", return_value=0):
        outcome = verify_queued_request(request)
    assert outcome.remaining == 0
    assert outcome.promoted is True


@pytest.mark.django_db
@override_settings(DEFERRED_UUID_DELETION_QUEUE_ENABLED=True)
def test_verify_queued_request_closes_fully_acked_operation_left_open_after_ack() -> None:
    from posthog.models.data_deletion_request import (
        DataDeletionRequest,
        RequestStatus,
        RequestType,
        verify_queued_request,
    )

    request = DataDeletionRequest.objects.create(
        team_id=TEAM,
        request_type=RequestType.HOGQL_EVENT_REMOVAL,
        hogql_query="SELECT uuid FROM events",
        execution_mode="deferred",
        status=RequestStatus.QUEUED,
    )
    operation = _sealed_operation(
        batch_ids=("hogql",),
        keys_by_batch={"hogql": [("hogql", TEAM, uuid4())]},
        request_id=request.pk,
    )
    enqueue_producer_batch(operation.operation_id, "hogql")
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    register_store(WAREHOUSE_QUEUE_STORE_ID)
    for store_id in (CLICKHOUSE_QUEUE_STORE_ID, WAREHOUSE_QUEUE_STORE_ID):
        claim = claim_batch(store_id, limit=10)
        assert claim is not None
        verify_batch(store_id, claim.batch_id)
        acknowledge_batch(store_id, claim.batch_id)
    operation.refresh_from_db()
    assert operation.state == "open"
    assert pending_queue_work_for_request(request.pk) == 1

    with patch("posthog.models.data_deletion_request._count_via_sync_execute", return_value=0):
        outcome = verify_queued_request(request)
    assert outcome.remaining == 0
    assert outcome.promoted is True
    operation.refresh_from_db()
    assert operation.state == "closed"


@pytest.mark.django_db
def test_close_operations_for_request_leaves_incomplete_operations_open() -> None:
    request_id = uuid4()
    operation = _sealed_operation(
        batch_ids=("hogql",),
        keys_by_batch={"hogql": [("hogql", TEAM, uuid4())]},
        request_id=request_id,
    )
    enqueue_producer_batch(operation.operation_id, "hogql")
    register_store(CLICKHOUSE_QUEUE_STORE_ID)
    register_store(WAREHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, limit=10)
    assert claim is not None
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, claim.batch_id)

    assert close_operations_for_request(request_id) == 0
    operation.refresh_from_db()
    assert operation.state == "open"


@pytest.mark.django_db
def test_enqueued_operation_has_no_sealed_keys_before_enqueue_evidence() -> None:
    operation = _sealed_operation(batch_ids=("a",), keys_by_batch={"a": [("s", TEAM, uuid4())]})
    assert DeferredUuidDeletionSealedKey.objects.unscoped().filter(operation=operation).exists()
    assert not DeferredUuidDeletionQueueEntry.objects.unscoped().filter(operation=operation).exists()
    assert DeferredUuidDeletionProducerBatch.objects.filter(operation=operation).exists()
