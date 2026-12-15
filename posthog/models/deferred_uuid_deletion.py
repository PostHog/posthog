"""Durable Postgres queue for deferred UUID deletions.

The queue separates producer selection from store drains. A producer freezes the list of expected
ClickHouse statements, seals each statement's complete UUID membership and query-constant cutoff,
seals the operation, and only then enqueues the batch. Each store claims a fixed batch from one
operation, verifies it against every applicable target, and acknowledges only its claimed keys.
Closure requires every sealed key to be enqueued and acknowledged by every registered store.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid5

from django.db import models, transaction
from django.db.models import CheckConstraint, Count, Exists, F, Max, OuterRef, Q, UniqueConstraint
from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import uuid7

DEFAULT_OPERATION_RETENTION = timedelta(days=90)
CLICKHOUSE_QUEUE_STORE_ID = "clickhouse"
WAREHOUSE_QUEUE_STORE_ID = "warehouse"
REQUIRED_QUEUE_STORE_IDS = (CLICKHOUSE_QUEUE_STORE_ID, WAREHOUSE_QUEUE_STORE_ID)


class DeferredUuidDeletionOperationState(models.TextChoices):
    OPEN = "open", "Open"
    CLOSED = "closed", "Closed"


class DeferredUuidDeletionQueueError(Exception):
    """Base error for queue state that refuses a producer or drain operation."""


class UnknownOperation(DeferredUuidDeletionQueueError):
    pass


class OperationClosed(DeferredUuidDeletionQueueError):
    pass


class OperationExpired(DeferredUuidDeletionQueueError):
    pass


class OperationNotSealed(DeferredUuidDeletionQueueError):
    pass


class OperationAlreadySealed(DeferredUuidDeletionQueueError):
    pass


class OperationIncomplete(DeferredUuidDeletionQueueError):
    pass


class OperationMismatch(DeferredUuidDeletionQueueError):
    pass


class UnknownProducerBatch(DeferredUuidDeletionQueueError):
    pass


class ProducerBatchNotSealed(DeferredUuidDeletionQueueError):
    pass


class ProducerBatchSelectionIncomplete(DeferredUuidDeletionQueueError):
    pass


class ProducerBatchCutoffMismatch(DeferredUuidDeletionQueueError):
    pass


class ProducerBatchMembershipMismatch(DeferredUuidDeletionQueueError):
    pass


class SourceClockUnavailable(DeferredUuidDeletionQueueError):
    pass


class DeferredUuidSelectionTooLarge(DeferredUuidDeletionQueueError):
    pass


class UnknownStore(DeferredUuidDeletionQueueError):
    pass


class StoreOffline(DeferredUuidDeletionQueueError):
    pass


class BatchNotFound(DeferredUuidDeletionQueueError):
    pass


class BatchNotVerified(DeferredUuidDeletionQueueError):
    pass


class RecoveryEvidenceMismatch(DeferredUuidDeletionQueueError):
    pass


class RecoveryStateMissing(DeferredUuidDeletionQueueError):
    pass


class RecoveryStateConflict(DeferredUuidDeletionQueueError):
    pass


@frozen
class EnqueueResult:
    result: Literal["inserted", "existing"]
    cutoff: datetime
    inserted_keys: int


@frozen
class ClaimedKey:
    operation_id: UUID
    original_batch_id: str
    team_id: int
    uuid: UUID


@frozen
class ClaimedCutoff:
    team_id: int
    uuid: UUID
    max_cutoff: datetime


@frozen
class ClaimedBatch:
    store_id: str
    batch_id: int
    operation_id: UUID
    team_id: int
    sealed_at: datetime
    expires_at: datetime
    keys: tuple[ClaimedKey, ...]
    cutoffs: tuple[ClaimedCutoff, ...]

    @property
    def selection_digest(self) -> str:
        return selection_digest(self)


@frozen
class ClaimRef:
    store_id: str
    batch_id: int
    operation_id: UUID
    team_id: int


@frozen
class AckResult:
    acknowledged_keys: int
    newly_acknowledged: int


def normalize_cutoff(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("cutoff must be timezone-aware")
    return value.astimezone(UTC)


def format_cutoff_for_clickhouse(value: datetime) -> str:
    return normalize_cutoff(value).strftime("%Y-%m-%d %H:%M:%S.%f")


def format_rfc3339_utc(value: datetime) -> str:
    return normalize_cutoff(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _digest_field(value: str) -> bytes:
    encoded = value.encode("utf-8")
    return f"{len(encoded)}:".encode("ascii") + encoded + b"\n"


def selection_digest(batch: ClaimedBatch) -> str:
    """Canonical digest of a claimed selection, shared with the warehouse deletion worker."""
    fields = [
        "hoglake-deletion-selection-v1",
        batch.store_id,
        str(batch.batch_id),
        str(batch.operation_id).lower(),
        str(len(batch.keys)),
    ]
    for key in sorted(batch.keys, key=lambda item: (item.team_id, str(item.uuid).lower(), item.original_batch_id)):
        fields.extend([key.original_batch_id, str(key.team_id), str(key.uuid).lower()])
    fields.append(str(len(batch.cutoffs)))
    for cutoff in sorted(batch.cutoffs, key=lambda item: (item.team_id, str(item.uuid).lower())):
        fields.extend([str(cutoff.team_id), str(cutoff.uuid).lower(), format_rfc3339_utc(cutoff.max_cutoff)])
    stream = b"".join(_digest_field(field) for field in fields)
    return f"sha256:{hashlib.sha256(stream).hexdigest()}"


def parse_clickhouse_cutoff(value: object) -> datetime:
    if isinstance(value, datetime):
        return normalize_cutoff(value.replace(tzinfo=UTC) if value.tzinfo is None else value)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return normalize_cutoff(parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed)
    raise SourceClockUnavailable("ClickHouse did not return a source clock cutoff")


def operation_id_for_request(request_id: UUID | str) -> UUID:
    return uuid5(UUID("0e0c6d0e-7a8f-5a3f-9a5a-6d5f4f2a6a10"), str(request_id))


def _uuid(value: UUID | str) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


class DeferredUuidDeletionOperation(TeamScopedRootMixin):
    operation_id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    # Team rows can be gone by the time a drain runs; the queue stores the id directly.
    team_id = models.BigIntegerField(db_index=True)
    request_id = models.UUIDField(null=True, blank=True, db_index=True)
    state = models.CharField(
        max_length=16,
        choices=DeferredUuidDeletionOperationState.choices,
        default=DeferredUuidDeletionOperationState.OPEN,
    )
    created_at = models.DateTimeField(default=timezone.now)
    sealed_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            CheckConstraint(
                name="dud_operation_state_check",
                condition=Q(state__in=["open", "closed"]),
            ),
            CheckConstraint(
                name="dud_operation_expiry_check",
                condition=Q(sealed_at__isnull=True) | Q(expires_at__isnull=True) | Q(expires_at__gt=F("sealed_at")),
            ),
        ]


class DeferredUuidDeletionProducerBatch(models.Model):
    operation = models.ForeignKey(
        DeferredUuidDeletionOperation, on_delete=models.CASCADE, related_name="producer_batches"
    )
    original_batch_id = models.CharField(max_length=255)
    started_at = models.DateTimeField(null=True, blank=True)
    sealed_at = models.DateTimeField(null=True, blank=True)
    sampled_cutoff = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            UniqueConstraint(fields=["operation", "original_batch_id"], name="dud_producer_batch_unique"),
            CheckConstraint(
                name="dud_producer_batch_seal_check",
                condition=(
                    Q(sealed_at__isnull=True, sampled_cutoff__isnull=True)
                    | Q(sealed_at__isnull=False, sampled_cutoff__isnull=False)
                ),
            ),
        ]


class DeferredUuidDeletionSealedKey(TeamScopedRootMixin):
    operation = models.ForeignKey(DeferredUuidDeletionOperation, on_delete=models.CASCADE, related_name="sealed_keys")
    original_batch_id = models.CharField(max_length=255)
    shard_id = models.CharField(max_length=255)
    team_id = models.BigIntegerField()
    uuid = models.UUIDField()

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["operation", "original_batch_id", "shard_id", "team_id", "uuid"],
                name="dud_sealed_key_unique",
            ),
        ]


class DeferredUuidDeletionEnqueuedBatch(models.Model):
    operation = models.ForeignKey(
        DeferredUuidDeletionOperation, on_delete=models.CASCADE, related_name="enqueued_batches"
    )
    original_batch_id = models.CharField(max_length=255)
    enqueue_cutoff = models.DateTimeField()

    class Meta:
        constraints = [
            UniqueConstraint(fields=["operation", "original_batch_id"], name="dud_enqueued_batch_unique"),
            UniqueConstraint(
                fields=["operation", "original_batch_id", "enqueue_cutoff"],
                name="dud_enqueued_batch_cutoff_unique",
            ),
        ]


class DeferredUuidDeletionQueueEntry(TeamScopedRootMixin):
    operation = models.ForeignKey(DeferredUuidDeletionOperation, on_delete=models.CASCADE, related_name="queue_entries")
    original_batch_id = models.CharField(max_length=255)
    team_id = models.BigIntegerField()
    uuid = models.UUIDField()
    enqueue_cutoff = models.DateTimeField()

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["operation", "original_batch_id", "team_id", "uuid"],
                name="dud_queue_entry_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["operation", "team_id", "uuid"], name="dud_queue_entry_group_idx"),
        ]


class DeferredUuidDeletionStore(models.Model):
    store_id = models.CharField(max_length=64, primary_key=True)
    online = models.BooleanField(default=True)


class DeferredUuidDeletionStoreBatch(models.Model):
    store = models.ForeignKey(DeferredUuidDeletionStore, on_delete=models.CASCADE, related_name="batches")
    operation = models.ForeignKey(DeferredUuidDeletionOperation, on_delete=models.PROTECT, related_name="store_batches")
    batch_id = models.BigIntegerField()
    claimed_at = models.DateTimeField()
    verified_at = models.DateTimeField(null=True, blank=True)
    # Store-owned recovery evidence. Retain it until the batch resolves or expires so a retry
    # cannot replace the original table generations or selection proof with new ones.
    recovery_state = models.JSONField(null=True, blank=True)

    class Meta:
        constraints = [
            UniqueConstraint(fields=["store", "batch_id"], name="dud_store_batch_unique"),
        ]


class DeferredUuidDeletionStoreBatchKey(TeamScopedRootMixin):
    store = models.ForeignKey(DeferredUuidDeletionStore, on_delete=models.CASCADE, related_name="batch_keys")
    batch = models.ForeignKey(DeferredUuidDeletionStoreBatch, on_delete=models.CASCADE, related_name="keys")
    operation = models.ForeignKey(
        DeferredUuidDeletionOperation, on_delete=models.CASCADE, related_name="store_batch_keys"
    )
    original_batch_id = models.CharField(max_length=255)
    team_id = models.BigIntegerField()
    uuid = models.UUIDField()

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["store", "operation", "original_batch_id", "team_id", "uuid"],
                name="dud_store_batch_key_store_unique",
            ),
            UniqueConstraint(
                fields=["batch", "operation", "original_batch_id", "team_id", "uuid"],
                name="dud_store_batch_key_batch_unique",
            ),
        ]


class DeferredUuidDeletionStoreBatchCutoff(TeamScopedRootMixin):
    store = models.ForeignKey(DeferredUuidDeletionStore, on_delete=models.CASCADE, related_name="batch_cutoffs")
    batch = models.ForeignKey(DeferredUuidDeletionStoreBatch, on_delete=models.CASCADE, related_name="cutoffs")
    team_id = models.BigIntegerField()
    uuid = models.UUIDField()
    max_cutoff = models.DateTimeField()

    class Meta:
        constraints = [
            UniqueConstraint(fields=["batch", "team_id", "uuid"], name="dud_store_batch_cutoff_unique"),
        ]


class DeferredUuidDeletionStoreAck(TeamScopedRootMixin):
    store = models.ForeignKey(DeferredUuidDeletionStore, on_delete=models.CASCADE, related_name="acks")
    batch = models.ForeignKey(DeferredUuidDeletionStoreBatch, on_delete=models.PROTECT, related_name="acks")
    operation = models.ForeignKey(DeferredUuidDeletionOperation, on_delete=models.CASCADE, related_name="store_acks")
    original_batch_id = models.CharField(max_length=255)
    team_id = models.BigIntegerField()
    uuid = models.UUIDField()
    acknowledged_at = models.DateTimeField()

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["store", "operation", "original_batch_id", "team_id", "uuid"],
                name="dud_store_ack_unique",
            ),
        ]


def _operation(operation_id: UUID | str) -> DeferredUuidDeletionOperation:
    try:
        return DeferredUuidDeletionOperation.objects.unscoped().get(pk=_uuid(operation_id))
    except DeferredUuidDeletionOperation.DoesNotExist as error:
        raise UnknownOperation(str(operation_id)) from error


def _require_active(operation: DeferredUuidDeletionOperation, now: datetime | None = None) -> None:
    if operation.state == DeferredUuidDeletionOperationState.CLOSED:
        raise OperationClosed(str(operation.operation_id))
    moment = now or timezone.now()
    if operation.expires_at is not None and moment >= operation.expires_at:
        raise OperationExpired(str(operation.operation_id))


def _earlier_operation_outstanding(
    operation: DeferredUuidDeletionOperation, store: DeferredUuidDeletionStore, now: datetime
) -> bool:
    earlier = (
        DeferredUuidDeletionOperation.objects.unscoped()
        .filter(team_id=operation.team_id, state=DeferredUuidDeletionOperationState.OPEN)
        .filter(
            Q(created_at__lt=operation.created_at)
            | Q(created_at=operation.created_at, operation_id__lt=operation.operation_id)
        )
        .order_by("created_at", "operation_id")
    )
    acked = DeferredUuidDeletionStoreAck.objects.unscoped().filter(
        store_id=store.store_id,
        operation_id=OuterRef("operation_id"),
        original_batch_id=OuterRef("original_batch_id"),
        team_id=OuterRef("team_id"),
        uuid=OuterRef("uuid"),
    )
    for prior in earlier:
        if prior.sealed_at is None:
            return True
        if prior.expires_at is not None and prior.expires_at <= now:
            return True
        if DeferredUuidDeletionProducerBatch.objects.filter(operation=prior, sealed_at__isnull=True).exists():
            return True
        if (
            DeferredUuidDeletionProducerBatch.objects.filter(operation=prior)
            .filter(
                ~Exists(
                    DeferredUuidDeletionEnqueuedBatch.objects.filter(
                        operation_id=OuterRef("operation_id"),
                        original_batch_id=OuterRef("original_batch_id"),
                    )
                )
            )
            .exists()
        ):
            return True
        queue_entry = DeferredUuidDeletionQueueEntry.objects.unscoped().filter(
            operation_id=OuterRef("operation_id"),
            original_batch_id=OuterRef("original_batch_id"),
            team_id=OuterRef("team_id"),
            uuid=OuterRef("uuid"),
        )
        if (
            DeferredUuidDeletionSealedKey.objects.unscoped()
            .filter(operation=prior)
            .filter(~Exists(queue_entry))
            .exists()
        ):
            return True
        if DeferredUuidDeletionQueueEntry.objects.unscoped().filter(operation=prior).filter(~Exists(acked)).exists():
            return True
    return False


def register_store(store_id: str, *, online: bool = True) -> DeferredUuidDeletionStore:
    store, _ = DeferredUuidDeletionStore.objects.update_or_create(store_id=store_id, defaults={"online": online})
    return store


def ensure_store(store_id: str) -> DeferredUuidDeletionStore:
    store, _ = DeferredUuidDeletionStore.objects.get_or_create(store_id=store_id, defaults={"online": True})
    return store


def begin_operation(
    team_id: int,
    expected_batch_ids: Sequence[str],
    *,
    operation_id: UUID | str | None = None,
    request_id: UUID | str | None = None,
    expires_at: datetime | None = None,
) -> DeferredUuidDeletionOperation:
    batch_ids = list(expected_batch_ids)
    if any(not batch_id for batch_id in batch_ids):
        raise ValueError("producer batch ids must be non-empty")
    if len(set(batch_ids)) != len(batch_ids):
        raise ValueError("producer batch ids must be unique")
    normalized_expiry = normalize_cutoff(expires_at) if expires_at is not None else None
    normalized_request = _uuid(request_id) if request_id is not None else None
    wanted_id = _uuid(operation_id) if operation_id is not None else uuid7()

    with transaction.atomic():
        existing = DeferredUuidDeletionOperation.objects.unscoped().select_for_update().filter(pk=wanted_id).first()
        if existing is not None:
            if existing.team_id != team_id:
                raise OperationMismatch(f"operation {wanted_id} belongs to another team")
            if normalized_request is not None and existing.request_id != normalized_request:
                raise OperationMismatch(f"operation {wanted_id} belongs to another request")
            existing_batches = set(
                DeferredUuidDeletionProducerBatch.objects.filter(operation=existing).values_list(
                    "original_batch_id", flat=True
                )
            )
            if existing_batches != set(batch_ids):
                raise OperationMismatch(f"operation {wanted_id} has a different expected batch list")
            return existing

        operation = DeferredUuidDeletionOperation.objects.unscoped().create(
            operation_id=wanted_id,
            team_id=team_id,
            request_id=normalized_request,
            expires_at=normalized_expiry,
        )
        DeferredUuidDeletionProducerBatch.objects.bulk_create(
            [
                DeferredUuidDeletionProducerBatch(operation=operation, original_batch_id=batch_id)
                for batch_id in batch_ids
            ]
        )
        return operation


def begin_producer_batch_selection(
    operation_id: UUID | str, original_batch_id: str
) -> DeferredUuidDeletionProducerBatch:
    with transaction.atomic():
        operation = (
            DeferredUuidDeletionOperation.objects.unscoped().select_for_update().filter(pk=_uuid(operation_id)).first()
        )
        if operation is None:
            raise UnknownOperation(str(operation_id))
        _require_active(operation)
        batch = (
            DeferredUuidDeletionProducerBatch.objects.select_for_update()
            .filter(operation=operation, original_batch_id=original_batch_id)
            .first()
        )
        if batch is None:
            raise UnknownProducerBatch(original_batch_id)
        if batch.sealed_at is not None:
            return batch
        if operation.sealed_at is not None:
            raise OperationAlreadySealed(str(operation.operation_id))
        if batch.started_at is not None:
            raise ProducerBatchSelectionIncomplete(original_batch_id)
        batch.started_at = timezone.now()
        batch.save(update_fields=["started_at"])
        return batch


def seal_producer_batch(
    operation_id: UUID | str,
    original_batch_id: str,
    keys: Iterable[tuple[str, int, UUID]],
    sampled_cutoff: datetime | None,
) -> DeferredUuidDeletionProducerBatch:
    normalized_keys: set[tuple[str, int, UUID]] = set()
    for shard_id, team_id, uuid in keys:
        normalized_keys.add((str(shard_id), int(team_id), _uuid(uuid)))
    cutoff = normalize_cutoff(sampled_cutoff) if sampled_cutoff is not None else None

    with transaction.atomic():
        operation = (
            DeferredUuidDeletionOperation.objects.unscoped().select_for_update().filter(pk=_uuid(operation_id)).first()
        )
        if operation is None:
            raise UnknownOperation(str(operation_id))
        _require_active(operation)
        batch = (
            DeferredUuidDeletionProducerBatch.objects.select_for_update()
            .filter(operation=operation, original_batch_id=original_batch_id)
            .first()
        )
        if batch is None:
            raise UnknownProducerBatch(original_batch_id)

        if batch.sealed_at is not None:
            if cutoff is None or batch.sampled_cutoff != cutoff:
                raise ProducerBatchCutoffMismatch(original_batch_id)
            existing_keys = set(
                DeferredUuidDeletionSealedKey.objects.unscoped()
                .filter(operation=operation, original_batch_id=original_batch_id)
                .values_list("shard_id", "team_id", "uuid")
            )
            if existing_keys != normalized_keys:
                raise ProducerBatchMembershipMismatch(original_batch_id)
            return batch

        if operation.sealed_at is not None:
            raise OperationAlreadySealed(str(operation.operation_id))
        if cutoff is None:
            raise SourceClockUnavailable(original_batch_id)
        for _, team_id, _ in normalized_keys:
            if team_id != operation.team_id:
                raise OperationMismatch(f"key team {team_id} does not match operation team {operation.team_id}")

        DeferredUuidDeletionSealedKey.objects.unscoped().filter(
            operation=operation, original_batch_id=original_batch_id
        ).delete()
        if normalized_keys:
            DeferredUuidDeletionSealedKey.objects.unscoped().bulk_create(
                [
                    DeferredUuidDeletionSealedKey(
                        operation=operation,
                        original_batch_id=original_batch_id,
                        shard_id=shard_id,
                        team_id=team_id,
                        uuid=uuid,
                    )
                    for shard_id, team_id, uuid in sorted(normalized_keys, key=lambda item: (item[1], item[2], item[0]))
                ],
                batch_size=10_000,
            )
        now = timezone.now()
        batch.started_at = batch.started_at or now
        batch.sealed_at = now
        batch.sampled_cutoff = cutoff
        batch.save(update_fields=["started_at", "sealed_at", "sampled_cutoff"])
        return batch


def seal_operation(operation_id: UUID | str) -> DeferredUuidDeletionOperation:
    with transaction.atomic():
        operation = (
            DeferredUuidDeletionOperation.objects.unscoped().select_for_update().filter(pk=_uuid(operation_id)).first()
        )
        if operation is None:
            raise UnknownOperation(str(operation_id))
        _require_active(operation)
        if operation.sealed_at is not None:
            return operation
        unsealed = list(
            DeferredUuidDeletionProducerBatch.objects.filter(operation=operation, sealed_at__isnull=True)
            .order_by("original_batch_id")
            .values_list("original_batch_id", flat=True)
        )
        if unsealed:
            raise OperationIncomplete(f"unsealed producer batches: {', '.join(unsealed)}")
        now = timezone.now()
        max_sampled_cutoff = DeferredUuidDeletionProducerBatch.objects.filter(operation=operation).aggregate(
            Max("sampled_cutoff")
        )["sampled_cutoff__max"]
        sealed_at = max(now, normalize_cutoff(max_sampled_cutoff)) if max_sampled_cutoff is not None else now
        expires_at = operation.expires_at or sealed_at + DEFAULT_OPERATION_RETENTION
        if expires_at <= sealed_at:
            raise OperationExpired(str(operation.operation_id))
        operation.sealed_at = sealed_at
        operation.expires_at = expires_at
        operation.save(update_fields=["sealed_at", "expires_at"])
        return operation


def enqueue_producer_batch(
    operation_id: UUID | str,
    original_batch_id: str,
    sampled_cutoff: datetime | None = None,
) -> EnqueueResult:
    with transaction.atomic():
        operation = (
            DeferredUuidDeletionOperation.objects.unscoped().select_for_update().filter(pk=_uuid(operation_id)).first()
        )
        if operation is None:
            raise UnknownOperation(str(operation_id))
        _require_active(operation)
        if operation.sealed_at is None:
            raise OperationNotSealed(str(operation.operation_id))
        batch = (
            DeferredUuidDeletionProducerBatch.objects.select_for_update()
            .filter(operation=operation, original_batch_id=original_batch_id)
            .first()
        )
        if batch is None:
            raise UnknownProducerBatch(original_batch_id)
        if batch.sealed_at is None or batch.sampled_cutoff is None:
            raise ProducerBatchNotSealed(original_batch_id)
        if sampled_cutoff is not None and normalize_cutoff(sampled_cutoff) != batch.sampled_cutoff:
            raise ProducerBatchCutoffMismatch(original_batch_id)

        existing = (
            DeferredUuidDeletionEnqueuedBatch.objects.select_for_update()
            .filter(operation=operation, original_batch_id=original_batch_id)
            .first()
        )
        if existing is not None:
            return EnqueueResult(result="existing", cutoff=normalize_cutoff(existing.enqueue_cutoff), inserted_keys=0)

        cutoff = normalize_cutoff(batch.sampled_cutoff)
        DeferredUuidDeletionEnqueuedBatch.objects.create(
            operation=operation,
            original_batch_id=original_batch_id,
            enqueue_cutoff=cutoff,
        )
        sealed_keys = list(
            DeferredUuidDeletionSealedKey.objects.unscoped()
            .filter(operation=operation, original_batch_id=original_batch_id)
            .values_list("team_id", "uuid")
            .distinct()
            .order_by("team_id", "uuid")
        )
        entries = [
            DeferredUuidDeletionQueueEntry(
                operation=operation,
                original_batch_id=original_batch_id,
                team_id=team_id,
                uuid=uuid,
                enqueue_cutoff=cutoff,
            )
            for team_id, uuid in sealed_keys
        ]
        if entries:
            DeferredUuidDeletionQueueEntry.objects.unscoped().bulk_create(entries, batch_size=10_000)
        return EnqueueResult(result="inserted", cutoff=cutoff, inserted_keys=len(entries))


def _batch_ref(store_id: str, batch: DeferredUuidDeletionStoreBatch) -> ClaimedBatch:
    keys = tuple(
        ClaimedKey(
            operation_id=row.operation_id,
            original_batch_id=row.original_batch_id,
            team_id=row.team_id,
            uuid=row.uuid,
        )
        for row in DeferredUuidDeletionStoreBatchKey.objects.unscoped()
        .filter(batch=batch)
        .order_by("team_id", "uuid", "original_batch_id")
    )
    cutoffs = tuple(
        ClaimedCutoff(team_id=row.team_id, uuid=row.uuid, max_cutoff=normalize_cutoff(row.max_cutoff))
        for row in DeferredUuidDeletionStoreBatchCutoff.objects.unscoped()
        .filter(batch=batch)
        .order_by("team_id", "uuid")
    )
    operation = batch.operation
    if operation.sealed_at is None or operation.expires_at is None:
        raise OperationNotSealed(str(operation.operation_id))
    return ClaimedBatch(
        store_id=store_id,
        batch_id=batch.batch_id,
        operation_id=batch.operation_id,
        team_id=operation.team_id,
        sealed_at=normalize_cutoff(operation.sealed_at),
        expires_at=normalize_cutoff(operation.expires_at),
        keys=keys,
        cutoffs=cutoffs,
    )


def claim_batch(store_id: str, limit: int) -> ClaimedBatch | None:
    if limit < 1:
        raise ValueError("batch limit must be positive")
    now = timezone.now()
    with transaction.atomic():
        store = DeferredUuidDeletionStore.objects.select_for_update().filter(pk=store_id).first()
        if store is None:
            raise UnknownStore(store_id)
        if not store.online:
            raise StoreOffline(store_id)

        acked = DeferredUuidDeletionStoreAck.objects.unscoped().filter(
            store=store,
            operation_id=OuterRef("operation_id"),
            original_batch_id=OuterRef("original_batch_id"),
            team_id=OuterRef("team_id"),
            uuid=OuterRef("uuid"),
        )
        open_batch_ids = (
            DeferredUuidDeletionStoreBatchKey.objects.unscoped()
            .filter(store=store)
            .filter(~Exists(acked))
            .order_by("batch_id")
            .values_list("batch_id", flat=True)
            .distinct()
        )
        for batch_pk in open_batch_ids:
            batch = (
                DeferredUuidDeletionStoreBatch.objects.select_for_update()
                .select_related("operation")
                .filter(pk=batch_pk)
                .first()
            )
            if batch is None:
                continue
            # An expired or closed operation cannot be retried. Skip its saved batch so it
            # blocks only its own team through _earlier_operation_outstanding, not every team.
            if batch.operation.state == DeferredUuidDeletionOperationState.CLOSED:
                continue
            if batch.operation.expires_at is not None and batch.operation.expires_at <= now:
                continue
            if _earlier_operation_outstanding(batch.operation, store, now):
                continue
            return _batch_ref(store_id, batch)

        claimed_key = DeferredUuidDeletionStoreBatchKey.objects.unscoped().filter(
            store=store,
            operation_id=OuterRef("operation_id"),
            original_batch_id=OuterRef("original_batch_id"),
            team_id=OuterRef("team_id"),
            uuid=OuterRef("uuid"),
        )
        unclaimed = (
            DeferredUuidDeletionQueueEntry.objects.unscoped()
            .filter(
                operation__state=DeferredUuidDeletionOperationState.OPEN,
                operation__sealed_at__isnull=False,
                operation__expires_at__gt=now,
            )
            .filter(~Exists(claimed_key))
        )
        candidate_ids = list(unclaimed.values_list("operation_id", flat=True).distinct())
        candidates = list(
            DeferredUuidDeletionOperation.objects.unscoped()
            .filter(pk__in=candidate_ids)
            .order_by("created_at", "operation_id")
        )
        chosen = next(
            (candidate for candidate in candidates if not _earlier_operation_outstanding(candidate, store, now)),
            None,
        )
        if chosen is None:
            return None
        operation = (
            DeferredUuidDeletionOperation.objects.unscoped().select_for_update().filter(pk=chosen.operation_id).first()
        )
        if operation is None:
            return None
        _require_active(operation, now)
        if operation.sealed_at is None:
            raise OperationNotSealed(str(operation.operation_id))
        operation_id = operation.operation_id

        team_id = (
            unclaimed.filter(operation_id=operation_id).order_by("team_id").values_list("team_id", flat=True).first()
        )
        if team_id is None:
            return None
        uuids = list(
            unclaimed.filter(operation_id=operation_id, team_id=team_id)
            .order_by("uuid")
            .values_list("uuid", flat=True)
            .distinct()[:limit]
        )
        if not uuids:
            return None
        entries = list(
            unclaimed.filter(
                operation_id=operation_id,
                team_id=team_id,
                uuid__in=uuids,
            ).order_by("team_id", "uuid", "original_batch_id")
        )
        if not entries:
            return None

        batch_id = (
            DeferredUuidDeletionStoreBatch.objects.filter(store=store).aggregate(Max("batch_id"))["batch_id__max"] or 0
        ) + 1
        batch = DeferredUuidDeletionStoreBatch.objects.create(
            store=store,
            operation=operation,
            batch_id=batch_id,
            claimed_at=now,
        )
        DeferredUuidDeletionStoreBatchKey.objects.unscoped().bulk_create(
            [
                DeferredUuidDeletionStoreBatchKey(
                    store=store,
                    batch=batch,
                    operation_id=entry.operation_id,
                    original_batch_id=entry.original_batch_id,
                    team_id=entry.team_id,
                    uuid=entry.uuid,
                )
                for entry in entries
            ],
            batch_size=10_000,
        )
        cutoffs: dict[tuple[int, UUID], datetime] = {}
        for entry in entries:
            cutoff = normalize_cutoff(entry.enqueue_cutoff)
            group = (entry.team_id, entry.uuid)
            current = cutoffs.get(group)
            if current is None or cutoff > current:
                cutoffs[group] = cutoff
        DeferredUuidDeletionStoreBatchCutoff.objects.unscoped().bulk_create(
            [
                DeferredUuidDeletionStoreBatchCutoff(
                    store=store,
                    batch=batch,
                    team_id=team_id_value,
                    uuid=uuid,
                    max_cutoff=cutoff,
                )
                for (team_id_value, uuid), cutoff in sorted(cutoffs.items())
            ],
            batch_size=10_000,
        )
        return _batch_ref(store_id, batch)


def _store_batch(store_id: str, batch_id: int) -> DeferredUuidDeletionStoreBatch:
    batch = (
        DeferredUuidDeletionStoreBatch.objects.select_related("store", "operation")
        .filter(store_id=store_id, batch_id=batch_id)
        .first()
    )
    if batch is None:
        raise BatchNotFound(f"{store_id}:{batch_id}")
    return batch


def ensure_batch_recovery_evidence(
    store_id: str,
    batch_id: int,
    *,
    expected_tables: Sequence[dict[str, str]],
    selection_digest: str,
) -> dict:
    """Persist the first store-specific evidence for a claimed batch and return it.

    A retry must present the same expected table generations and selection digest; anything else
    is a different selection and is refused rather than replacing the original evidence.
    """
    normalized_tables = [
        {"table": str(item["table"]), "table_uuid": str(item["table_uuid"])} for item in expected_tables
    ]
    with transaction.atomic():
        store = DeferredUuidDeletionStore.objects.select_for_update().filter(pk=store_id).first()
        if store is None:
            raise UnknownStore(store_id)
        if not store.online:
            raise StoreOffline(store_id)
        batch = (
            DeferredUuidDeletionStoreBatch.objects.select_for_update()
            .select_related("operation")
            .filter(store=store, batch_id=batch_id)
            .first()
        )
        if batch is None:
            raise BatchNotFound(f"{store_id}:{batch_id}")
        _require_active(batch.operation)
        state = dict(batch.recovery_state or {})
        if state:
            if state.get("expected_tables") != normalized_tables:
                raise RecoveryEvidenceMismatch("expected table generations differ from the saved claim")
            if state.get("selection_digest") != selection_digest:
                raise RecoveryEvidenceMismatch("selection digest differs from the saved claim")
            return state
        state = {
            "expected_tables": normalized_tables,
            "selection_digest": selection_digest,
            "status": "claimed",
            "error_code": None,
            "prepared_attempt": None,
            "recovery": None,
            "version": 0,
        }
        batch.recovery_state = state
        batch.save(update_fields=["recovery_state"])
        return state


def get_batch_recovery_state(store_id: str, batch_id: int) -> dict | None:
    batch = _store_batch(store_id, batch_id)
    return dict(batch.recovery_state) if batch.recovery_state else None


def persist_batch_prepared_state(store_id: str, batch_id: int, *, prepared_attempt: Mapping[str, object]) -> dict:
    """Persist a prepared worker attempt before any commit, idempotently per claimed batch.

    The prepared state may contain object/table identifiers, hashes, paths, counts, snapshots and
    commit metadata, never event row payloads. Once stored it is immutable for this batch; a fresh
    prepare with different state is refused instead of replacing the original attempt.
    """
    normalized = dict(prepared_attempt)
    with transaction.atomic():
        store = DeferredUuidDeletionStore.objects.select_for_update().filter(pk=store_id).first()
        if store is None:
            raise UnknownStore(store_id)
        if not store.online:
            raise StoreOffline(store_id)
        batch = (
            DeferredUuidDeletionStoreBatch.objects.select_for_update()
            .select_related("operation")
            .filter(store=store, batch_id=batch_id)
            .first()
        )
        if batch is None:
            raise BatchNotFound(f"{store_id}:{batch_id}")
        _require_active(batch.operation)
        state = dict(batch.recovery_state or {})
        if not state:
            raise RecoveryStateMissing(f"{store_id}:{batch_id}")
        existing = state.get("prepared_attempt")
        if existing is not None:
            if existing != normalized:
                raise RecoveryEvidenceMismatch("prepared attempt differs from the saved claim")
            return state
        if state.get("status") == "recovery_required":
            raise RecoveryEvidenceMismatch("claim requires recovery before preparing a new attempt")
        state["prepared_attempt"] = normalized
        state["status"] = "prepared"
        state["error_code"] = None
        state["version"] = int(state.get("version", 0)) + 1
        batch.recovery_state = state
        batch.save(update_fields=["recovery_state"])
        return state


def record_batch_recovery_state(
    store_id: str,
    batch_id: int,
    *,
    status: str,
    error_code: str | None,
    expected_status: str,
    expected_version: int,
    recovery: Mapping[str, object] | None = None,
) -> dict:
    """Compare-and-swap the saved recovery state so concurrent workers cannot both win a transition.

    A worker must pass the status and version it observed before acting. The commit boundary is
    only reachable from ``prepared``, and a stale error write cannot overwrite a newer state.
    """
    with transaction.atomic():
        store = DeferredUuidDeletionStore.objects.select_for_update().filter(pk=store_id).first()
        if store is None:
            raise UnknownStore(store_id)
        batch = (
            DeferredUuidDeletionStoreBatch.objects.select_for_update().filter(store=store, batch_id=batch_id).first()
        )
        if batch is None:
            raise BatchNotFound(f"{store_id}:{batch_id}")
        state = dict(batch.recovery_state or {})
        if not state:
            raise RecoveryStateMissing(f"{store_id}:{batch_id}")
        current_status = state.get("status")
        current_version = int(state.get("version", 0))
        if status == "committing" and expected_status != "prepared":
            raise RecoveryStateConflict("committing transition requires expected_status='prepared'")
        if current_status != expected_status:
            raise RecoveryStateConflict(f"expected status {expected_status!r}, found {current_status!r}")
        if current_version != expected_version:
            raise RecoveryStateConflict(f"expected version {expected_version}, found {current_version}")
        state["status"] = status
        state["error_code"] = error_code
        if recovery is not None:
            state["recovery"] = dict(recovery)
        state["version"] = current_version + 1
        batch.recovery_state = state
        batch.save(update_fields=["recovery_state"])
        return state


def verify_batch(store_id: str, batch_id: int) -> DeferredUuidDeletionStoreBatch:
    with transaction.atomic():
        store = DeferredUuidDeletionStore.objects.select_for_update().filter(pk=store_id).first()
        if store is None:
            raise UnknownStore(store_id)
        if not store.online:
            raise StoreOffline(store_id)
        batch = (
            DeferredUuidDeletionStoreBatch.objects.select_for_update()
            .select_related("store", "operation")
            .filter(store=store, batch_id=batch_id)
            .first()
        )
        if batch is None:
            raise BatchNotFound(f"{store_id}:{batch_id}")
        _require_active(batch.operation)
        if batch.verified_at is None:
            batch.verified_at = timezone.now()
            batch.save(update_fields=["verified_at"])
        return batch


def acknowledge_batch(store_id: str, batch_id: int) -> AckResult:
    with transaction.atomic():
        store = DeferredUuidDeletionStore.objects.select_for_update().filter(pk=store_id).first()
        if store is None:
            raise UnknownStore(store_id)
        if not store.online:
            raise StoreOffline(store_id)
        batch = (
            DeferredUuidDeletionStoreBatch.objects.select_for_update()
            .select_related("store", "operation")
            .filter(store=store, batch_id=batch_id)
            .first()
        )
        if batch is None:
            raise BatchNotFound(f"{store_id}:{batch_id}")
        _require_active(batch.operation)
        if batch.verified_at is None:
            raise BatchNotVerified(f"{store_id}:{batch_id}")
        keys = list(
            DeferredUuidDeletionStoreBatchKey.objects.unscoped()
            .filter(batch=batch)
            .order_by("team_id", "uuid", "original_batch_id")
        )
        existing = set(
            DeferredUuidDeletionStoreAck.objects.unscoped()
            .filter(store=batch.store, operation_id=batch.operation_id)
            .values_list("original_batch_id", "team_id", "uuid")
        )
        missing = [key for key in keys if (key.original_batch_id, key.team_id, key.uuid) not in existing]
        now = timezone.now()
        if missing:
            DeferredUuidDeletionStoreAck.objects.unscoped().bulk_create(
                [
                    DeferredUuidDeletionStoreAck(
                        store=batch.store,
                        batch=batch,
                        operation_id=batch.operation_id,
                        original_batch_id=key.original_batch_id,
                        team_id=key.team_id,
                        uuid=key.uuid,
                        acknowledged_at=now,
                    )
                    for key in missing
                ],
                batch_size=10_000,
            )
        if batch.recovery_state:
            state = dict(batch.recovery_state)
            state["status"] = "acknowledged"
            state["error_code"] = None
            state["version"] = int(state.get("version", 0)) + 1
            batch.recovery_state = state
            batch.save(update_fields=["recovery_state"])
        return AckResult(acknowledged_keys=len(keys), newly_acknowledged=len(missing))


def selected_rows_for_batch(store_id: str, batch_id: int) -> tuple[ClaimedCutoff, ...]:
    batch = _store_batch(store_id, batch_id)
    return tuple(
        ClaimedCutoff(team_id=row.team_id, uuid=row.uuid, max_cutoff=normalize_cutoff(row.max_cutoff))
        for row in DeferredUuidDeletionStoreBatchCutoff.objects.unscoped()
        .filter(batch=batch)
        .order_by("team_id", "uuid")
    )


def claimed_keys_for_batch(store_id: str, batch_id: int) -> tuple[ClaimedKey, ...]:
    batch = _store_batch(store_id, batch_id)
    return tuple(
        ClaimedKey(
            operation_id=row.operation_id,
            original_batch_id=row.original_batch_id,
            team_id=row.team_id,
            uuid=row.uuid,
        )
        for row in DeferredUuidDeletionStoreBatchKey.objects.unscoped()
        .filter(batch=batch)
        .order_by("team_id", "uuid", "original_batch_id")
    )


def close_operation(operation_id: UUID | str) -> DeferredUuidDeletionOperation:
    with transaction.atomic():
        operation = (
            DeferredUuidDeletionOperation.objects.unscoped().select_for_update().filter(pk=_uuid(operation_id)).first()
        )
        if operation is None:
            raise UnknownOperation(str(operation_id))
        if operation.state == DeferredUuidDeletionOperationState.CLOSED:
            return operation
        if operation.sealed_at is None:
            raise OperationNotSealed(str(operation.operation_id))

        unenqueued = (
            DeferredUuidDeletionProducerBatch.objects.filter(operation=operation)
            .filter(
                ~Exists(
                    DeferredUuidDeletionEnqueuedBatch.objects.filter(
                        operation_id=OuterRef("operation_id"),
                        original_batch_id=OuterRef("original_batch_id"),
                    )
                )
            )
            .exists()
        )
        if unenqueued:
            raise OperationIncomplete("producer batch has no enqueue record")

        sealed = DeferredUuidDeletionSealedKey.objects.unscoped().filter(operation=operation)
        queue_entry = DeferredUuidDeletionQueueEntry.objects.unscoped().filter(
            operation_id=OuterRef("operation_id"),
            original_batch_id=OuterRef("original_batch_id"),
            team_id=OuterRef("team_id"),
            uuid=OuterRef("uuid"),
        )
        if sealed.filter(~Exists(queue_entry)).exists():
            raise OperationIncomplete("sealed key has no queue entry")

        registered = list(DeferredUuidDeletionStore.objects.order_by("store_id").values_list("store_id", flat=True))
        missing_registrations = [store_id for store_id in REQUIRED_QUEUE_STORE_IDS if store_id not in registered]
        if missing_registrations:
            raise OperationIncomplete(f"required stores not registered: {', '.join(missing_registrations)}")
        store_ids = list(dict.fromkeys([*REQUIRED_QUEUE_STORE_IDS, *registered]))
        missing_stores: list[str] = []
        for store_id in store_ids:
            ack = DeferredUuidDeletionStoreAck.objects.unscoped().filter(
                store_id=store_id,
                operation_id=OuterRef("operation_id"),
                original_batch_id=OuterRef("original_batch_id"),
                team_id=OuterRef("team_id"),
                uuid=OuterRef("uuid"),
            )
            if sealed.filter(~Exists(ack)).exists():
                missing_stores.append(store_id)
        if missing_stores:
            raise OperationIncomplete(f"missing acknowledgments from stores: {', '.join(missing_stores)}")

        operation.state = DeferredUuidDeletionOperationState.CLOSED
        operation.closed_at = timezone.now()
        operation.save(update_fields=["state", "closed_at"])
        return operation


def close_operation_if_empty(operation_id: UUID | str) -> bool:
    with transaction.atomic():
        operation = (
            DeferredUuidDeletionOperation.objects.unscoped().select_for_update().filter(pk=_uuid(operation_id)).first()
        )
        if operation is None:
            raise UnknownOperation(str(operation_id))
        if operation.state == DeferredUuidDeletionOperationState.CLOSED:
            return False
        if operation.sealed_at is None:
            return False
        if DeferredUuidDeletionSealedKey.objects.unscoped().filter(operation=operation).exists():
            return False
    try:
        close_operation(operation_id)
    except OperationIncomplete:
        return False
    return True


def close_operations_for_request(request_id: UUID | str) -> int:
    operation_ids = list(
        DeferredUuidDeletionOperation.objects.unscoped()
        .filter(request_id=_uuid(request_id), state=DeferredUuidDeletionOperationState.OPEN)
        .values_list("operation_id", flat=True)
    )
    closed = 0
    for operation_id in operation_ids:
        try:
            close_operation(operation_id)
        except (OperationIncomplete, OperationNotSealed):
            continue
        closed += 1
    return closed


def _missing_acks_filter(store_ids: Sequence[str]) -> Q:
    condition: Q | None = None
    for store_id in store_ids:
        ack = DeferredUuidDeletionStoreAck.objects.unscoped().filter(
            store_id=store_id,
            operation_id=OuterRef("operation_id"),
            original_batch_id=OuterRef("original_batch_id"),
            team_id=OuterRef("team_id"),
            uuid=OuterRef("uuid"),
        )
        missing = ~Exists(ack)
        condition = missing if condition is None else condition | missing
    assert condition is not None
    return condition


def pending_queue_uuids_for_request(request_id: UUID | str, store_ids: Sequence[str] = REQUIRED_QUEUE_STORE_IDS) -> int:
    return (
        DeferredUuidDeletionQueueEntry.objects.unscoped()
        .filter(operation__request_id=_uuid(request_id))
        .filter(_missing_acks_filter(store_ids))
        .values("team_id", "uuid")
        .distinct()
        .count()
    )


def pending_queue_work_for_request(request_id: UUID | str) -> int:
    pending = pending_queue_uuids_for_request(request_id)
    if pending:
        return pending
    if (
        DeferredUuidDeletionOperation.objects.unscoped()
        .filter(request_id=_uuid(request_id), state=DeferredUuidDeletionOperationState.OPEN)
        .exists()
    ):
        # An open operation with an empty selection is still incomplete evidence.
        return 1
    return 0


def pending_queue_uuids_by_team(store_ids: Sequence[str] = REQUIRED_QUEUE_STORE_IDS) -> dict[int, int]:
    rows = (
        DeferredUuidDeletionQueueEntry.objects.unscoped()
        .filter(_missing_acks_filter(store_ids))
        .values("team_id")
        .annotate(uuids=Count("uuid", distinct=True))
    )
    return {int(row["team_id"]): int(row["uuids"]) for row in rows}
