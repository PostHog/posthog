"""A project's Wrapped from the first request to the ready script: one row per project and year."""

import asyncio
from datetime import datetime, timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

import structlog
from temporalio.common import WorkflowIDReusePolicy

from posthog.exceptions_capture import capture_exception
from posthog.models import Team, User
from posthog.storage import object_storage
from posthog.temporal.common.client import sync_connect

from ...facade import contracts
from ...facade.enums import WrappedStatus
from ...feature_flags import WRAPPED_YEAR
from ...models import TodayWrapped
from ...temporal.inputs import WRAPPED_WORKFLOW_NAME, ComputeWrappedInputs, wrapped_workflow_id
from .script import script_lines
from .voiceover import audio_key

logger = structlog.get_logger(__name__)

# Temporal ends a run at this age, so a row that still computes after it has no run behind it.
COMPUTING_TIMEOUT = timedelta(minutes=15)
START_LOCK_SECONDS = 30


def get_wrapped(team: Team) -> contracts.Wrapped:
    row = TodayWrapped.objects.for_team(team.id).filter(year=WRAPPED_YEAR).first()
    if row is None:
        return contracts.Wrapped(status=WrappedStatus.NOT_STARTED, year=WRAPPED_YEAR)
    status = current_status(WrappedStatus(row.status), row.created_at, timezone.now())
    return contracts.Wrapped(status=status, year=row.year, script=row.script if status == WrappedStatus.READY else None)


def generate_wrapped(team: Team, user: User) -> contracts.Wrapped:
    row = TodayWrapped.objects.for_team(team.id).filter(year=WRAPPED_YEAR).first()
    if row is None or current_status(WrappedStatus(row.status), row.created_at, timezone.now()) == WrappedStatus.FAILED:
        _start(team, user)
    return get_wrapped(team)


def current_status(stored: WrappedStatus, started_at: datetime, now: datetime) -> WrappedStatus:
    if stored == WrappedStatus.COMPUTING and started_at < now - COMPUTING_TIMEOUT:
        return WrappedStatus.FAILED
    return stored


def _start(team: Team, user: User) -> None:
    if not cache.add(f"today_wrapped:start:{team.id}:{WRAPPED_YEAR}", True, START_LOCK_SECONDS):
        return
    now = timezone.now()
    row, _ = TodayWrapped.objects.for_team(team.id).update_or_create(
        team_id=team.id,
        year=WRAPPED_YEAR,
        defaults={
            "status": WrappedStatus.COMPUTING,
            "script": {},
            "stats": {},
            "requested_by_user_id": user.id,
            "created_at": now,
            "ready_at": None,
        },
    )
    try:
        asyncio.run(
            sync_connect().start_workflow(
                WRAPPED_WORKFLOW_NAME,
                ComputeWrappedInputs(team_id=team.id, wrapped_id=str(row.id)),
                # A restart reuses the row, so the start time tells one attempt's run from the next.
                id=wrapped_workflow_id(team.id, str(row.id), int(now.timestamp())),
                task_queue=settings.GENERAL_PURPOSE_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                execution_timeout=COMPUTING_TIMEOUT,
            )
        )
    except Exception as error:
        logger.exception("today_wrapped_start_failed", wrapped_id=str(row.id))
        capture_exception(error, {"wrapped_id": str(row.id), "product": "today"})
        # No run will ever finish the row, so the person can ask again as soon as the start lock ends.
        mark_failed(team.id, str(row.id))


@transaction.atomic
def finalize(team_id: int, wrapped_id: str) -> None:
    row = (
        TodayWrapped.objects.for_team(team_id)
        .select_for_update()
        .filter(id=wrapped_id, status=WrappedStatus.COMPUTING)
        .first()
    )
    if row is None:
        return
    row.status = WrappedStatus.READY if row.script else WrappedStatus.FAILED
    row.ready_at = timezone.now()
    row.save(update_fields=["status", "ready_at"])


def mark_failed(team_id: int, wrapped_id: str) -> None:
    TodayWrapped.objects.for_team(team_id).filter(id=wrapped_id, status=WrappedStatus.COMPUTING).update(
        status=WrappedStatus.FAILED
    )


def read_audio(team: Team, line: str) -> bytes | None:
    """The recording of one narration line, or None when the ready script has no recording under that key.
    The key is checked against the script, so a caller cannot make the storage path."""
    row = TodayWrapped.objects.for_team(team.id).filter(year=WRAPPED_YEAR, status=WrappedStatus.READY).first()
    if row is None:
        return None
    recorded = {key for key, script_line in script_lines(row.script).items() if script_line.get("audio") == key}
    if line not in recorded:
        return None
    return object_storage.read_bytes(audio_key(team.id, str(row.id), line), missing_ok=True)


def delete_for_teams(team_ids: list[int]) -> None:
    TodayWrapped.objects.unscoped().filter(team_id__in=team_ids).delete()
