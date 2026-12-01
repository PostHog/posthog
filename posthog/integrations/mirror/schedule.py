"""Enqueues the mirror task for a written row after its transaction commits."""

import datetime as dt
from collections.abc import Iterable
from functools import partial

from django.conf import settings
from django.db import transaction

import structlog

from posthog.integrations.mirror.gate import mirror_allowed
from posthog.integrations.mirror.metrics import MIRROR_ENQUEUE_FAILURES
from posthog.integrations.mirror.tasks import mirror_integration_row

logger = structlog.get_logger(__name__)

# The GitHub repository cache columns. The mirror does not copy them.
REPOSITORY_CACHE_FIELDS = frozenset({"repository_cache", "repository_cache_updated_at"})


def schedule_mirror(
    team_id: int, kind: str, legacy_id: int, deleted: bool, *, update_fields: Iterable[str] | None = None
) -> None:
    """Enqueues `mirror_integration_row` for the row when the current transaction commits.

    A rollback enqueues nothing. A failure to enqueue is counted and logged, and never reaches the writer.
    """
    if not settings.CREDENTIALS_SERVICE_URL:
        return
    if update_fields is not None and REPOSITORY_CACHE_FIELDS.issuperset(update_fields):
        return
    transaction.on_commit(partial(_enqueue, team_id, kind, legacy_id, deleted), robust=True)


def _enqueue(team_id: int, kind: str, legacy_id: int, deleted: bool) -> None:
    committed_at = dt.datetime.now(dt.UTC).isoformat()
    try:
        if not mirror_allowed(team_id, kind):
            return
        mirror_integration_row.apply_async(
            kwargs={
                "team_id": team_id,
                "kind": kind,
                "legacy_id": legacy_id,
                "deleted": deleted,
                "committed_at": committed_at,
            }
        )
    except Exception as error:
        MIRROR_ENQUEUE_FAILURES.labels(kind=kind).inc()
        logger.warning(
            "integration_mirror_enqueue_failed",
            team_id=team_id,
            kind=kind,
            legacy_id=legacy_id,
            deleted=deleted,
            error_type=type(error).__name__,
        )
