"""Converts recording rows and the persons loaded onto them into the contracts the facade returns."""

from posthog.models.person.person import Person

from products.session_replay.backend.facade.contracts import Recording, RecordingPerson
from products.session_replay.backend.models.session_recording import SessionRecording


def recording_person(person: Person | None) -> RecordingPerson | None:
    if person is None:
        return None
    return RecordingPerson(
        id=person.pk,
        uuid=person.uuid,
        distinct_ids=list(person.distinct_ids),
        properties=person.properties,
        created_at=person.created_at,
        last_seen_at=person.last_seen_at,
    )


def recording_from_model(recording: SessionRecording) -> Recording:
    return Recording(
        id=recording.pk,
        session_id=recording.session_id,
        team_id=recording.team_id,
        distinct_id=recording.distinct_id,
        duration=recording.duration,
        active_seconds=recording.active_seconds,
        inactive_seconds=recording.inactive_seconds,
        start_time=recording.start_time,
        end_time=recording.end_time,
        click_count=recording.click_count,
        keypress_count=recording.keypress_count,
        mouse_activity_count=recording.mouse_activity_count,
        console_log_count=recording.console_log_count,
        console_warn_count=recording.console_warn_count,
        console_error_count=recording.console_error_count,
        start_url=recording.start_url,
        retention_period_days=recording.retention_period_days,
        expiry_time=recording.expiry_time,
        recording_ttl=recording.recording_ttl,
        snapshot_source=recording.snapshot_source,
        snapshot_library=recording.snapshot_library,
        ongoing=recording.ongoing,
        activity_score=recording.activity_score,
        total_size=recording.total_size,
        event_count=recording.event_count,
        viewed=bool(recording.viewed),
        viewers=recording.viewers,
        person=recording_person(recording._person),
        matches_filters=recording.matches_filters is not False,
    )
