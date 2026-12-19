from collections.abc import Callable

from products.session_replay.backend.temporal.delete_recordings.activities import (
    cleanup_session_id_chunks,
    delete_recordings,
    load_recordings_with_person,
    load_recordings_with_query,
    load_recordings_with_team_id,
    load_session_id_chunk,
)
from products.session_replay.backend.temporal.delete_recordings.workflow import (
    DeleteRecordingsWithPersonWorkflow,
    DeleteRecordingsWithQueryWorkflow,
    DeleteRecordingsWithSessionIdsWorkflow,
    DeleteRecordingsWithTeamWorkflow,
)

DELETE_RECORDINGS_WORKFLOWS = [
    DeleteRecordingsWithPersonWorkflow,
    DeleteRecordingsWithTeamWorkflow,
    DeleteRecordingsWithQueryWorkflow,
    DeleteRecordingsWithSessionIdsWorkflow,
]

DELETE_RECORDINGS_ACTIVITIES: list[Callable[..., object]] = [
    load_recordings_with_person,
    load_recordings_with_query,
    load_recordings_with_team_id,
    load_session_id_chunk,
    cleanup_session_id_chunks,
    delete_recordings,
]
