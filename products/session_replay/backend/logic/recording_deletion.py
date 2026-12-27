"""Deletes recordings through recording-api, which shreds their encryption keys."""

import asyncio

import structlog

from products.ai_training.backend.facade.api import queue_training_deletion
from products.session_replay.backend.recordings.recording_api_client import recording_api_client

logger = structlog.get_logger(__name__)


def delete_recordings(team_id: int, session_ids: list[str], deleted_by: str) -> list[str]:
    """Returns the session ids that failed to delete."""
    queue_training_deletion(team_id, "session", session_ids)

    async def _delete_all() -> list[str]:
        async with recording_api_client() as storage:
            return await storage.delete_recordings(session_ids, team_id, deleted_by=deleted_by)

    try:
        return asyncio.run(_delete_all())
    except Exception as e:
        logger.exception(
            "recording_api_delete_error",
            error=str(e),
            team_id=team_id,
            session_count=len(session_ids),
        )
        return session_ids
