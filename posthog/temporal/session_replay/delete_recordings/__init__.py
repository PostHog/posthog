from posthog.temporal.session_replay.delete_recordings.activities import (
    cleanup_session_id_chunks,
    delete_recordings,
    load_recordings_with_person,
    load_recordings_with_query,
    load_recordings_with_team_id,
    load_session_id_chunk,
)
from posthog.temporal.session_replay.delete_recordings.workflow import (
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

DELETE_RECORDINGS_ACTIVITIES = [
    load_recordings_with_person,
    load_recordings_with_query,
    load_recordings_with_team_id,
    load_session_id_chunk,
    cleanup_session_id_chunks,
    delete_recordings,
]
