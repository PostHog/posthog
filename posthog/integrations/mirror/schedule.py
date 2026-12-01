"""Enqueues the mirror task for a written row after its transaction commits."""

import datetime as dt
from collections.abc import Iterable, Sequence
from functools import partial

from django.conf import settings
from django.db import transaction

import structlog

from posthog.dataclasses import frozen
from posthog.integrations.mirror.metrics import MIRROR_ENQUEUE_FAILURES
from posthog.integrations.mirror.tasks import mirror_integration_row
from posthog.integrations.rollout import ALL_KINDS, dual_write_kinds_for_teams

logger = structlog.get_logger(__name__)

# The GitHub repository cache columns. The mirror does not copy them.
REPOSITORY_CACHE_FIELDS = frozenset({"repository_cache", "repository_cache_updated_at"})


@frozen
class MirrorWrite:
    team_id: int
    kind: str
    legacy_id: int
    deleted: bool


def schedule_mirror(
    team_id: int, kind: str, legacy_id: int, deleted: bool, *, update_fields: Iterable[str] | None = None
) -> None:
    """Enqueues `mirror_integration_row` for the row when the current transaction commits.

    A rollback enqueues nothing. A failure to enqueue is counted and logged, and never reaches the writer.
    """
    schedule_mirror_many(
        [MirrorWrite(team_id=team_id, kind=kind, legacy_id=legacy_id, deleted=deleted)], update_fields=update_fields
    )


def schedule_mirror_many(writes: Sequence[MirrorWrite], *, update_fields: Iterable[str] | None = None) -> None:
    """`schedule_mirror` for many rows, with one rollout lookup for all their teams."""
    if not writes or not settings.CREDENTIALS_SERVICE_URL:
        return
    if update_fields is not None and REPOSITORY_CACHE_FIELDS.issuperset(update_fields):
        return
    transaction.on_commit(partial(_enqueue, tuple(writes)), robust=True)


def _enqueue(writes: tuple[MirrorWrite, ...]) -> None:
    committed_at = dt.datetime.now(dt.UTC).isoformat()
    # A delete skips the flag: a copy left in the service after a disconnect would keep its secrets.
    upsert_teams = {write.team_id for write in writes if not write.deleted}
    kinds: dict[int, frozenset[str]] = {}
    lookup_error: Exception | None = None
    if upsert_teams:
        try:
            kinds = dual_write_kinds_for_teams(upsert_teams)
        except Exception as error:
            lookup_error = error
    for write in writes:
        if not write.deleted:
            if lookup_error is not None:
                _enqueue_failed(write, lookup_error)
                continue
            team_kinds = kinds.get(write.team_id, frozenset())
            if ALL_KINDS not in team_kinds and write.kind not in team_kinds:
                continue
        try:
            mirror_integration_row.apply_async(
                kwargs={
                    "team_id": write.team_id,
                    "kind": write.kind,
                    "legacy_id": write.legacy_id,
                    "deleted": write.deleted,
                    "committed_at": committed_at,
                }
            )
        except Exception as error:
            _enqueue_failed(write, error)


def _enqueue_failed(write: MirrorWrite, error: Exception) -> None:
    MIRROR_ENQUEUE_FAILURES.labels(kind=write.kind).inc()
    logger.warning(
        "integration_mirror_enqueue_failed",
        team_id=write.team_id,
        kind=write.kind,
        legacy_id=write.legacy_id,
        deleted=write.deleted,
        error_type=type(error).__name__,
    )
