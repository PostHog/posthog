"""The Celery task that copies one `posthog_integration` row to the credentials service.

The broker carries ids only. The task reads the row itself, so no secret passes through the queue,
and a late run sends the current row, not the one that was written.
"""

import datetime as dt
from collections import Counter
from collections.abc import Sequence

from django.conf import settings
from django.db import InterfaceError, OperationalError

import structlog
from celery import Task, shared_task
from celery.utils.time import get_exponential_backoff_interval

from posthog.celery_queues import CeleryQueue
from posthog.integrations.backend.service_transport import IntegrationServiceError, IntegrationServiceUnavailable
from posthog.integrations.mirror.client import CONCURRENT_WRITE, MirrorClient, MirrorOrigin, MirrorOutcome, MirrorResult
from posthog.integrations.mirror.metrics import (
    FAILED,
    MIRROR_LAG,
    MIRROR_ROWS,
    MIRROR_TASK_GIVE_UPS,
    MIRROR_TASK_RETRIES,
)
from posthog.integrations.mirror.snapshot import MirrorRow, MirrorUpsert, RefusedRow, read_snapshot
from posthog.integrations.rollout import RolloutUnavailable, dual_write_enabled, fresh_dual_write_enabled
from posthog.scoping_audit import skip_team_scope_audit

logger = structlog.get_logger(__name__)

MAX_RETRIES = 8
RETRY_BACKOFF_SECONDS = 5
MAX_RETRY_DELAY_SECONDS = 600

UNAVAILABLE = "unavailable"
# The primary database dropped the connection or failed over while the task read the row.
DATABASE = "database"
# The key is still held by another mirrored row, whose own task may not have run yet.
KEY_CONFLICT = "key_conflict"


def _send(
    client: MirrorClient, team_id: int, row: MirrorRow, origin: MirrorOrigin, force: bool = False
) -> MirrorResult:
    [result] = client.mirror(team_id, [row], origin=origin, force=force)
    MIRROR_ROWS.labels(kind=row.kind, outcome=result.outcome.value).inc()
    return result


def mirror_row(
    *,
    team_id: int,
    kind: str,
    legacy_id: int,
    origin: MirrorOrigin,
    client: MirrorClient | None = None,
    force: bool = False,
) -> MirrorResult:
    """Mirrors the current state of one row. On a key conflict with another mirrored row, mirrors that row first.

    When the service loses a race on that row, the result is the holder's retryable result.
    Raises `RefusedRow` for a row that the task must not send. Returns a `dual_write_off` result, and sends
    nothing, for an upsert of a kind that the rollout flag does not cover for the team. A delete is always sent.
    """
    row = read_snapshot(team_id=team_id, kind=kind, legacy_id=legacy_id)
    # The current kind of the row, not the queued one: the kind can change before the task runs.
    if isinstance(row, MirrorUpsert) and not dual_write_enabled(team_id, row.kind):
        MIRROR_ROWS.labels(kind=row.kind, outcome=MirrorOutcome.DUAL_WRITE_OFF.value).inc()
        return MirrorResult(legacy_id=legacy_id, outcome=MirrorOutcome.DUAL_WRITE_OFF)
    client = client or MirrorClient()
    result = _send(client, team_id, row, origin, force)
    if (
        isinstance(row, MirrorUpsert)
        and result.outcome == MirrorOutcome.CONFLICT
        and not result.retryable
        and result.conflicting_legacy_id is not None
    ):
        # The stored copy of the key holder is out of date: it changed or lost the key in Django.
        holder = read_snapshot(team_id=team_id, kind=row.kind, legacy_id=result.conflicting_legacy_id)
        # A forced repair forces the holder too: its stale copy can have the same version.
        repaired = _send(client, team_id, holder, MirrorOrigin.REPAIR, force)
        if repaired.retryable:
            return repaired
        result = _send(client, team_id, row, origin, force)
    return result


def _observe_lag(committed_at: str | None) -> None:
    if not committed_at:
        return
    try:
        committed = dt.datetime.fromisoformat(committed_at)
    except ValueError:
        return
    if committed.tzinfo is None:
        return
    MIRROR_LAG.observe(max(0.0, (dt.datetime.now(dt.UTC) - committed).total_seconds()))


def _retry_reason(result: MirrorResult, ids: dict[str, object]) -> tuple[str, str | None] | None:
    """The retry reason and code for a service result, or None when the task is done with the row."""
    if result.retryable:
        return CONCURRENT_WRITE, result.code
    if result.outcome == MirrorOutcome.CONFLICT and result.conflicting_legacy_id is not None:
        return KEY_CONFLICT, None
    # An oversized row is counted and logged by the client. A retry sends the same row, so it does not retry.
    if result.outcome in (MirrorOutcome.CONFLICT, MirrorOutcome.OWNER_MISMATCH, MirrorOutcome.REJECTED):
        logger.warning(
            "integration_mirror_refused",
            **ids,
            outcome=result.outcome.value,
            code=result.code,
            conflicting_legacy_id=result.conflicting_legacy_id,
        )
    return None


@shared_task(bind=True, ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value, max_retries=MAX_RETRIES)
@skip_team_scope_audit
def mirror_integration_row(
    self: Task,
    team_id: int,
    kind: str,
    legacy_id: int,
    deleted: bool,
    committed_at: str | None = None,
    origin: str | None = None,
    force: bool = False,
) -> None:
    if not settings.CREDENTIALS_SERVICE_URL:
        return
    attempt = self.request.retries
    requested = MirrorOrigin(origin) if origin else MirrorOrigin.WRITE
    # Only a write becomes `retry` on a retry. A retried repair or backfill keeps its origin.
    sent_origin = MirrorOrigin.RETRY if attempt and requested == MirrorOrigin.WRITE else requested
    code: str | None
    ids: dict[str, object] = {
        "team_id": team_id,
        "kind": kind,
        "legacy_id": legacy_id,
        "deleted": deleted,
        "attempt": attempt,
    }
    try:
        result = mirror_row(
            team_id=team_id,
            kind=kind,
            legacy_id=legacy_id,
            origin=sent_origin,
            force=force,
        )
    except IntegrationServiceUnavailable as error:
        MIRROR_ROWS.labels(kind=kind, outcome=UNAVAILABLE).inc()
        reason, code = UNAVAILABLE, error.code
    except (OperationalError, InterfaceError) as error:
        MIRROR_ROWS.labels(kind=kind, outcome=DATABASE).inc()
        reason, code = DATABASE, type(error).__name__
    except RefusedRow as error:
        # A retry reads the same row, so it would be refused again.
        MIRROR_ROWS.labels(kind=kind, outcome=error.outcome).inc()
        logger.warning("integration_mirror_refused", **ids, outcome=error.outcome, refused_legacy_id=error.legacy_id)
        return
    except Exception as error:
        # The type and the service code only: a message could quote row content.
        MIRROR_ROWS.labels(kind=kind, outcome=FAILED).inc()
        logger.warning(
            "integration_mirror_failed",
            **ids,
            error_type=type(error).__name__,
            error_code=getattr(error, "code", None),
        )
        return
    else:
        if result.outcome == MirrorOutcome.DUAL_WRITE_OFF:
            return
        _observe_lag(committed_at)
        retry = _retry_reason(result, ids)
        if retry is None:
            return
        reason, code = retry

    if attempt >= self.max_retries:
        # A lost delete does not come back with a later write, so an alert watches `operation="delete"`.
        MIRROR_TASK_GIVE_UPS.labels(reason=reason, kind=kind, operation="delete" if deleted else "upsert").inc()
        logger.warning("integration_mirror_gave_up", **ids, reason=reason, code=code)
        return
    MIRROR_TASK_RETRIES.labels(reason=reason).inc()
    delay = get_exponential_backoff_interval(
        factor=RETRY_BACKOFF_SECONDS, retries=attempt, maximum=MAX_RETRY_DELAY_SECONDS, full_jitter=True
    )
    raise self.retry(countdown=delay)


# The rollout flag evaluation failed, so the task does not know whether the team dual writes the kind.
FLAG_UNAVAILABLE = "flag_unavailable"
# The service code for a request body that it refuses as invalid.
VALIDATION = "validation"


def _send_rows(
    client: MirrorClient, team_id: int, rows: Sequence[MirrorRow], origin: MirrorOrigin, pending: dict[int, str]
) -> list[tuple[MirrorRow, MirrorResult]]:
    """Sends the rows in one request, with each answer. The service checks the whole body before it stores a row,
    so when it refuses the request as invalid, each row goes alone and only the invalid rows are dropped.
    """
    try:
        return list(zip(rows, client.mirror(team_id, rows, origin=origin), strict=True))
    except IntegrationServiceError as error:
        if isinstance(error, IntegrationServiceUnavailable) or error.code != VALIDATION or len(rows) == 1:
            raise
    logger.warning("integration_mirror_batch_invalid", team_id=team_id, rows=len(rows))
    answered: list[tuple[MirrorRow, MirrorResult]] = []
    for row in rows:
        try:
            [result] = client.mirror(team_id, [row], origin=origin)
        except IntegrationServiceUnavailable:
            MIRROR_ROWS.labels(kind=row.kind, outcome=UNAVAILABLE).inc()
            pending[row.legacy_id] = UNAVAILABLE
        except IntegrationServiceError as error:
            # A retry sends the same row, so the row is not retried.
            MIRROR_ROWS.labels(kind=row.kind, outcome=FAILED).inc()
            logger.warning(
                "integration_mirror_row_invalid",
                team_id=team_id,
                kind=row.kind,
                legacy_id=row.legacy_id,
                error_code=error.code,
            )
        else:
            answered.append((row, result))
    return answered


def mirror_rows(
    *,
    team_id: int,
    kind: str,
    legacy_ids: Sequence[int],
    origin: MirrorOrigin,
    client: MirrorClient | None = None,
) -> dict[int, str]:
    """Mirrors many rows of one team in one request, and returns the ids to try again later with the retry reason.

    A row with a key conflict goes through `mirror_row`, which repairs the stale key holder first.
    """
    client = client or MirrorClient()
    rows: list[MirrorRow] = []
    for legacy_id in legacy_ids:
        try:
            rows.append(read_snapshot(team_id=team_id, kind=kind, legacy_id=legacy_id))
        except RefusedRow as error:
            MIRROR_ROWS.labels(kind=kind, outcome=error.outcome).inc()
            logger.warning(
                "integration_mirror_refused", team_id=team_id, kind=kind, legacy_id=legacy_id, outcome=error.outcome
            )
    if not rows:
        return {}

    pending: dict[int, str] = {}
    for row, result in _send_rows(client, team_id, rows, origin, pending):
        MIRROR_ROWS.labels(kind=row.kind, outcome=result.outcome.value).inc()
        if result.outcome == MirrorOutcome.CONFLICT and (result.retryable or result.conflicting_legacy_id is not None):
            try:
                result = mirror_row(
                    team_id=team_id, kind=row.kind, legacy_id=row.legacy_id, origin=origin, client=client
                )
            except RefusedRow as error:
                MIRROR_ROWS.labels(kind=row.kind, outcome=error.outcome).inc()
                continue
            except IntegrationServiceUnavailable:
                # The other rows already have their answers, so only this row is retried.
                MIRROR_ROWS.labels(kind=row.kind, outcome=UNAVAILABLE).inc()
                pending[row.legacy_id] = UNAVAILABLE
                continue
            except (OperationalError, InterfaceError):
                MIRROR_ROWS.labels(kind=row.kind, outcome=DATABASE).inc()
                pending[row.legacy_id] = DATABASE
                continue
        retry = _retry_reason(result, {"team_id": team_id, "kind": row.kind, "legacy_id": row.legacy_id})
        if retry is not None:
            pending[row.legacy_id] = retry[0]
    return pending


@shared_task(bind=True, ignore_result=True, queue=CeleryQueue.INTEGRATIONS.value, max_retries=MAX_RETRIES)
@skip_team_scope_audit
def mirror_integration_rows_batch(self: Task, team_id: int, kind: str, legacy_ids: list[int]) -> None:
    """Mirrors many rows of one team with origin `backfill`. A retry sends only the rows that are still pending.

    It evaluates the rollout flag again past the cache, so a batch that waited in the queue does not send rows
    after the flag was turned off. A failed evaluation retries the batch instead of reading "off".
    """
    if not settings.CREDENTIALS_SERVICE_URL or not legacy_ids:
        return
    attempt = self.request.retries
    ids = {"team_id": team_id, "kind": kind, "rows": len(legacy_ids), "attempt": attempt}
    code: str | None = None
    try:
        if not fresh_dual_write_enabled(team_id, kind):
            MIRROR_ROWS.labels(kind=kind, outcome=MirrorOutcome.DUAL_WRITE_OFF.value).inc(len(legacy_ids))
            return
        pending = mirror_rows(team_id=team_id, kind=kind, legacy_ids=legacy_ids, origin=MirrorOrigin.BACKFILL)
    except RolloutUnavailable:
        MIRROR_ROWS.labels(kind=kind, outcome=FLAG_UNAVAILABLE).inc(len(legacy_ids))
        pending = dict.fromkeys(legacy_ids, FLAG_UNAVAILABLE)
    except IntegrationServiceUnavailable as error:
        MIRROR_ROWS.labels(kind=kind, outcome=UNAVAILABLE).inc(len(legacy_ids))
        pending, code = dict.fromkeys(legacy_ids, UNAVAILABLE), error.code
    except (OperationalError, InterfaceError) as error:
        MIRROR_ROWS.labels(kind=kind, outcome=DATABASE).inc(len(legacy_ids))
        pending, code = dict.fromkeys(legacy_ids, DATABASE), type(error).__name__
    except Exception as error:
        MIRROR_ROWS.labels(kind=kind, outcome=FAILED).inc(len(legacy_ids))
        logger.warning(
            "integration_mirror_batch_failed",
            **ids,
            legacy_ids=list(legacy_ids),
            error_type=type(error).__name__,
            error_code=getattr(error, "code", None),
        )
        return
    if not pending:
        return

    reasons = Counter(pending.values())
    if attempt >= self.max_retries:
        for reason, rows in reasons.items():
            MIRROR_TASK_GIVE_UPS.labels(reason=reason, kind=kind, operation=MirrorOrigin.BACKFILL.value).inc(rows)
        logger.warning(
            "integration_mirror_batch_gave_up", **ids, reasons=dict(reasons), code=code, legacy_ids=list(pending)
        )
        return
    [(reason, _)] = reasons.most_common(1)
    MIRROR_TASK_RETRIES.labels(reason=reason).inc()
    delay = get_exponential_backoff_interval(
        factor=RETRY_BACKOFF_SECONDS, retries=attempt, maximum=MAX_RETRY_DELAY_SECONDS, full_jitter=True
    )
    raise self.retry(args=(), kwargs={"team_id": team_id, "kind": kind, "legacy_ids": list(pending)}, countdown=delay)
