"""Where a provider conversation is remembered between sends.

A resolve replies to the message that fired rather than posting beside it, which needs the
handle from that first send. The store holds that handle, and holds what makes a redelivery
safe: no provider offers an idempotency key, so a send a crash left unrecorded repeats on
retry unless the row says it already happened.

An episode normally separates one firing from the next. A source that follows a group across
firings instead keeps one conversation for the group and starts a new root after inactivity.
"""

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

from django.db import models, transaction
from django.utils import timezone

from posthog.dataclasses import frozen

from products.alerts_platform.backend.delivery.transport import MessageHandle
from products.alerts_platform.backend.models import PlatformAlertThread

# How long a send may hold a conversation before another attempt may take it. Long enough to
# cover a provider's own timeout, so a retry that starts while the first attempt is still
# posting waits rather than posting a second copy.
PENDING_CLAIM_TTL = timedelta(minutes=2)

DELIVERED_KEYS_CAP = 20

# Retain deduplication past root expiry, comfortably beyond the delivery workflow's retry window.
EXPIRED_THREAD_RETRY_GRACE = timedelta(days=1)

# How long a group conversation reuses its root after the last confirmed notification.
GROUP_THREAD_INACTIVITY_TTL = timedelta(days=30)

# A group conversation has no episode, but the unique constraint needs a value in that column.
# Only this module writes it. A stored `expires_at` is what marks a row as a group conversation,
# because legacy event emissions also store this date.
_GROUP_EPISODE = datetime(1970, 1, 1, tzinfo=UTC)

LEGACY_EVENTS_PROVIDER = "legacy_events"


@frozen
class ThreadKey:
    """Which conversation a message belongs to.

    `episode_started_at` separates one firing from the next. None means the conversation follows
    its group across firings, and its root is reused until `GROUP_THREAD_INACTIVITY_TTL` passes
    without a confirmed notification.
    """

    configuration_id: str
    grouping_key: str
    provider: str
    channel_target: str
    episode_started_at: datetime | None


@frozen
class ThreadClaim:
    """A conversation held for the duration of one send.

    `handle` is what to reply to, and is None when this send opens the conversation.
    `claimed_at` fences the release: an attempt that outlived the TTL and was superseded must
    not clear its successor's claim or record its own send over the successor's.
    """

    thread_id: str
    evaluation_key: str
    handle: MessageHandle | None
    claimed_at: datetime


class Opening(StrEnum):
    """What an evaluation's message is in a conversation."""

    ROOT = "root"
    REPLY = "reply"
    # Not delivered yet: a send of it holds the conversation, or nothing of it is there.
    WAITING = "waiting"


class ThreadBusy(Exception):
    """Another send holds this conversation and has not finished with it."""


class ThreadStore(Protocol):
    def claim(self, key: ThreadKey, evaluation_key: str) -> ThreadClaim | None:
        """Take the conversation for one send, or None when it already carried this evaluation.

        Raises `ThreadBusy` when another send holds the conversation and the hold is still fresh.
        """
        ...

    def claim_root_edit(self, key: ThreadKey, evaluation_key: str, *, root_evaluation_key: str) -> ThreadClaim | None:
        """Take the conversation to edit the root that `root_evaluation_key` opened.

        None when that root is not the conversation's current one: nothing opened it, or a
        group conversation expired or started a new root. It never creates a conversation.
        Raises `ThreadBusy` like `claim`.
        """
        ...

    def delivered(self, claim: ThreadClaim, handle: MessageHandle | None, *, confirmed: bool = True) -> None:
        """Deduplicate this evaluation. Only a confirmed send extends the thread's life."""
        ...

    def release(self, claim: ThreadClaim, *, root_content: dict[str, Any] | None = None) -> None:
        """Frees the conversation. `root_content` replaces what the opening message shows, after an
        edit that changed it, so later edits keep the change."""
        ...

    def opening(self, key: ThreadKey, evaluation_key: str) -> Opening: ...


class NullThreadStore:
    """Remembers nothing, so every message is a new one and no send is ever skipped.

    Not a regression where nothing is wired: the platform sends nothing today. It does mean a
    resolve posts beside the message that fired rather than under it, and that a retry after a
    crash sends again.
    """

    def claim(self, key: ThreadKey, evaluation_key: str) -> ThreadClaim | None:
        return ThreadClaim(thread_id="", evaluation_key=evaluation_key, handle=None, claimed_at=timezone.now())

    def claim_root_edit(self, key: ThreadKey, evaluation_key: str, *, root_evaluation_key: str) -> ThreadClaim | None:
        return None

    def delivered(self, claim: ThreadClaim, handle: MessageHandle | None, *, confirmed: bool = True) -> None:
        return None

    def release(self, claim: ThreadClaim, *, root_content: dict[str, Any] | None = None) -> None:
        return None

    def opening(self, key: ThreadKey, evaluation_key: str) -> Opening:
        return Opening.WAITING


class DatabaseThreadStore:
    """`PlatformAlertThread` as the conversation store.

    Three states decide whether a send happens, in this order: already delivered, held by a
    live claim, free. Reading them in any other order would let a retry of an evaluation that
    already landed take a claim it does not need.
    """

    def __init__(self, team_id: int) -> None:
        self._team_id = team_id

    def claim(self, key: ThreadKey, evaluation_key: str) -> ThreadClaim | None:
        with transaction.atomic():
            # Deduplicate and choose the root under the same lock as the claim. A concurrent send
            # can finish between a separate read and update, and the sweeper can delete idle rows.
            now = timezone.now()
            identity = _thread_identity(key)
            thread, _ = self._locked(key).get_or_create(
                defaults={
                    **identity,
                    "team_id": self._team_id,
                    # A group conversation starts expired. Its first confirmed send starts the
                    # lifetime, and a row that never gets one is pruned after the retry grace.
                    "expires_at": now if key.episode_started_at is None else None,
                },
            )
            if evaluation_key == _root_evaluation(thread) or evaluation_key in (thread.delivered_evaluation_keys or []):
                return None
            return self._hold(thread, evaluation_key, now)

    def claim_root_edit(self, key: ThreadKey, evaluation_key: str, *, root_evaluation_key: str) -> ThreadClaim | None:
        with transaction.atomic():
            now = timezone.now()
            thread = self._locked(key).first()
            if thread is None or _root_expired(thread, now) or _root_evaluation(thread) != root_evaluation_key:
                return None
            return self._hold(thread, evaluation_key, now)

    def _locked(self, key: ThreadKey) -> models.QuerySet[PlatformAlertThread]:
        return PlatformAlertThread.objects.for_team(self._team_id).filter(**_thread_identity(key)).select_for_update()

    def _hold(self, thread: PlatformAlertThread, evaluation_key: str, now: datetime) -> ThreadClaim:
        """Records the claim on a row the caller locked."""
        if thread.pending_claimed_at is not None and thread.pending_claimed_at >= now - PENDING_CLAIM_TTL:
            raise ThreadBusy(f"thread {thread.id} is being posted to by another send")
        # `QuerySet.update()` skips `auto_now`, so every write here sets `updated_at` itself.
        PlatformAlertThread.objects.for_team(self._team_id).filter(id=thread.id).update(
            pending_evaluation_key=evaluation_key, pending_claimed_at=now, updated_at=now
        )
        handle = (
            MessageHandle(external_ref=thread.external_ref, root_content=thread.root_message)
            if thread.external_ref and not _root_expired(thread, now)
            else None
        )
        return ThreadClaim(thread_id=str(thread.id), evaluation_key=evaluation_key, handle=handle, claimed_at=now)

    def delivered(self, claim: ThreadClaim, handle: MessageHandle | None, *, confirmed: bool = True) -> None:
        fenced = self._fenced(claim)
        thread = fenced.first()
        if thread is None:
            return
        now = timezone.now()
        delivered = [*(thread.delivered_evaluation_keys or []), claim.evaluation_key][-DELIVERED_KEYS_CAP:]
        fields: dict[str, object] = {
            "delivered_evaluation_keys": delivered,
            "pending_evaluation_key": None,
            "pending_claimed_at": None,
            "updated_at": now,
        }
        if confirmed:
            if thread.expires_at is not None:
                fields["expires_at"] = now + GROUP_THREAD_INACTIVITY_TTL
            if claim.handle is None:
                # A confirmed post without a handle must not revive the old root when its expiry moves.
                fields["external_ref"] = handle.external_ref if handle else {}
                fields["root_message"] = handle.root_content if handle else None
                fields["root_evaluation_key"] = claim.evaluation_key if handle and handle.external_ref else None
        fenced.update(**fields)

    def release(self, claim: ThreadClaim, *, root_content: dict[str, Any] | None = None) -> None:
        fields: dict[str, object] = {"pending_evaluation_key": None, "pending_claimed_at": None}
        if root_content is not None:
            fields["root_message"] = root_content
        self._fenced(claim).update(**fields, updated_at=timezone.now())

    def opening(self, key: ThreadKey, evaluation_key: str) -> Opening:
        """Where this evaluation's message is in the conversation, read without creating one."""
        thread = PlatformAlertThread.objects.for_team(self._team_id).filter(**_thread_identity(key)).first()
        if thread is not None:
            if evaluation_key == _root_evaluation(thread):
                return Opening.REPLY if _root_expired(thread, timezone.now()) else Opening.ROOT
            if evaluation_key in (thread.delivered_evaluation_keys or []):
                return Opening.REPLY
        return Opening.WAITING

    def _fenced(self, claim: ThreadClaim) -> models.QuerySet[PlatformAlertThread]:
        return PlatformAlertThread.objects.for_team(self._team_id).filter(
            id=claim.thread_id, pending_evaluation_key=claim.evaluation_key, pending_claimed_at=claim.claimed_at
        )


def _thread_identity(key: ThreadKey) -> dict[str, str | datetime]:
    return {
        "configuration_id": key.configuration_id,
        "grouping_key": key.grouping_key,
        "provider": key.provider,
        "channel_target": key.channel_target,
        "episode_started_at": key.episode_started_at or _GROUP_EPISODE,
    }


def _root_evaluation(thread: PlatformAlertThread) -> str | None:
    if not thread.external_ref:
        return None
    # Rows written before the explicit root key stored it at the head of the history.
    return thread.root_evaluation_key or next(iter(thread.delivered_evaluation_keys or []), None)


def _root_expired(thread: PlatformAlertThread, now: datetime) -> bool:
    return thread.expires_at is not None and thread.expires_at <= now


def prune_expired_threads(now: datetime | None = None, *, limit: int = 500) -> int:
    """Delete one cross-team batch of idle TTL rows whose retry grace has elapsed."""
    now = now or timezone.now()
    cutoff = now - EXPIRED_THREAD_RETRY_GRACE
    threads = PlatformAlertThread.objects.unscoped()
    with transaction.atomic():
        # Count recent claims and releases only for physical retention, not for root reuse.
        # A retry may still need a dedup marker recorded on an already-expired row.
        ids = list(
            threads.filter(expires_at__lte=cutoff, updated_at__lte=cutoff)
            .filter(
                models.Q(pending_claimed_at__isnull=True) | models.Q(pending_claimed_at__lt=now - PENDING_CLAIM_TTL)
            )
            .select_for_update(skip_locked=True)
            .order_by("expires_at", "id")
            .values_list("id", flat=True)[:limit]
        )
        count, _ = threads.filter(id__in=ids).delete()
    return count
