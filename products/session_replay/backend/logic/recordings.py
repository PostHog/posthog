"""What other products ask of session replay's recordings and playlists, behind the facade."""

import dataclasses
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Literal

from django.db import IntegrityError, transaction
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

from pydantic import JsonValue

from posthog.schema import RecordingsQuery

from posthog.models.team import Team
from posthog.models.user import User

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.resources import resource_for_object
from products.session_replay.backend.facade.contracts import (
    Recording,
    RecordingBlock,
    RecordingNotFoundError,
    RecordingViewers,
    SavedFilterViews,
)
from products.session_replay.backend.logic.recording_contracts import recording_from_model, recording_person
from products.session_replay.backend.models.session_recording import SessionRecording
from products.session_replay.backend.models.session_recording_event import SessionRecordingViewed
from products.session_replay.backend.models.session_recording_playlist import (
    SessionRecordingPlaylist,
    SessionRecordingPlaylistViewed,
)
from products.session_replay.backend.models.session_recording_playlist_item import SessionRecordingPlaylistItem
from products.session_replay.backend.playlist_templates import DEFAULT_PLAYLIST_NAMES, DEFAULT_PLAYLISTS


def recording_viewer_access(team_id: int, session_ids: Collection[str], subject: Subject | None) -> dict[str, bool]:
    rows = list(SessionRecording.objects.filter(team_id=team_id, session_id__in=set(session_ids)))
    if not rows:
        return {}
    allowed = authorization.check(
        [CheckRequest(resource=resource_for_object(row), action=Action.VIEW, subject=subject) for row in rows]
    )
    return {row.session_id: ok for row, ok in zip(rows, allowed, strict=True)}


def recording_access_ref(team_id: int, session_id: str) -> ObjectAccessRef | None:
    recording = SessionRecording.objects.filter(team_id=team_id, session_id=session_id).first()
    if recording is None:
        return None
    return ObjectAccessRef(resource="session_recording", id=str(recording.pk), team_id=team_id, created_by_id=None)


async def list_recording_blocks(team_id: int, session_id: str) -> list[RecordingBlock]:
    from products.session_replay.backend.session_recording_v2_service import (  # noqa: PLC0415 -- keeps the recording-api client off the facade import path
        list_blocks_async,
    )

    return await list_blocks_async(SessionRecording(session_id=session_id, team_id=team_id))


def create_default_playlists(team_id: int) -> None:
    for playlist in DEFAULT_PLAYLISTS:
        SessionRecordingPlaylist.objects.create(
            team_id=team_id,
            name=str(playlist["name"]),
            filters=playlist["filters"],
            description=str(playlist.get("description", "")),
            type="filters",
        )


def store_pinned_recording_metadata(team: Team, session_ids: list[str]) -> None:
    from products.session_replay.backend.queries.session_replay_events import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        SessionReplayEvents,
    )

    found = SessionReplayEvents().get_session_timestamps(session_ids, team)
    for recording in SessionRecording.objects.filter(
        team_id=team.id, session_id__in=list(found), start_time__isnull=True
    ):
        timestamps = found[recording.session_id]
        recording.start_time = timestamps.min_timestamp
        # Match the 30-day default ClickHouse applies to recordings with no stored retention.
        recording.retention_period_days = timestamps.retention_period_days or 30
        recording.save(update_fields=["start_time", "retention_period_days"])


def _viewable_playlist(
    team: Team, short_id: str, playlist_type: str, user: User | None
) -> SessionRecordingPlaylist | None:
    playlist = SessionRecordingPlaylist.objects.filter(
        team=team, short_id=short_id, deleted=False, type=playlist_type
    ).first()
    # Mirror the object-level viewer access the playlist API enforces; an unviewable playlist reads as missing.
    if playlist is None or user is None or user.is_anonymous:
        return None
    if not authorization.check(
        resource=resource_for_object(playlist), action=Action.VIEW, subject=Subject(user_id=user.pk)
    ):
        return None
    return playlist


def saved_filter_recordings_query(team: Team, short_id: str, user: User | None) -> RecordingsQuery | None:
    playlist = _viewable_playlist(team, short_id, "filters", user)
    if playlist is None:
        return None
    from products.session_replay.backend.playlist_filters import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        convert_playlist_to_recordings_query,
    )

    # Read path: convert legacy filters in memory, never write back to the shared playlist row.
    return convert_playlist_to_recordings_query(playlist, persist_legacy_conversion=False)


def collection_session_ids(team: Team, short_id: str, user: User | None, *, limit: int) -> list[str] | None:
    playlist = _viewable_playlist(team, short_id, "collection", user)
    if playlist is None:
        return None
    # Legacy items can have a null recording FK (they used the deprecated session_id field), so skip them
    # to keep None out of the ClickHouse IN clause.
    return list(
        SessionRecordingPlaylistItem.objects.filter(playlist=playlist, recording__isnull=False)
        .exclude(deleted=True)
        .order_by("-created_at")
        .values_list("recording_id", flat=True)[:limit]
    )


def recordings_viewed_count(team_id: int) -> int:
    return SessionRecordingViewed.objects.filter(team_id=team_id).count()


def saved_filter_view_counts(
    period_start: datetime, period_end: datetime, *, team_id_start: int | None, team_id_end: int | None
) -> list[SavedFilterViews]:
    # A filtered Count over the reverse relation joins every view a playlist ever had before the
    # period filter applies. This subquery reads only the period's rows through the
    # (playlist, viewed_at) index.
    views_in_period = (
        SessionRecordingPlaylistViewed.objects.filter(
            playlist_id=OuterRef("id"), viewed_at__gt=period_start, viewed_at__lte=period_end
        )
        .order_by()
        .values("playlist_id")
        .annotate(count=Count("id"))
        .values("count")
    )
    playlists = SessionRecordingPlaylist.objects.all()
    if team_id_start is not None:
        playlists = playlists.filter(team_id__gte=team_id_start)
    if team_id_end is not None:
        playlists = playlists.filter(team_id__lt=team_id_end)
    rows = (
        playlists.exclude(
            (Q(name__isnull=True) | Q(name="Unnamed") | Q(name=""))
            & (
                Q(derived_name__isnull=True)
                | Q(derived_name="(Untitled)")
                | Q(derived_name="Unnamed")
                | Q(derived_name="")
            )
        )
        .exclude(deleted=True)
        .exclude(name__in=DEFAULT_PLAYLIST_NAMES)
        .exclude(type="collection")
        .exclude(type__isnull=True)
        .annotate(
            view_count=Coalesce(Subquery(views_in_period, output_field=IntegerField()), 0),
        )
        .values("team_id", "name", "short_id", "view_count")
        .order_by("-view_count")
    )
    return [
        SavedFilterViews(
            team_id=row["team_id"], name=row["name"], short_id=row["short_id"], view_count=row["view_count"]
        )
        for row in rows
    ]


def team_recordings(team_id: int, session_ids: Collection[str]) -> dict[str, SessionRecording]:
    """The team's existing rows for these sessions, keyed by session id."""
    return {
        row.session_id: row
        for row in SessionRecording.objects.filter(team_id=team_id, session_id__in=list(dict.fromkeys(session_ids)))
    }


def get_or_create_recordings(team_id: int, session_ids: Collection[str]) -> dict[str, SessionRecording]:
    """The team's rows for these sessions, keyed by session id, created for sessions the team recorded.

    A session with no row is created only when ClickHouse holds a recording of it for this team.
    Sessions the team never recorded, and sessions whose row belongs to another team, are left out.
    """
    from products.session_replay.backend.queries.session_replay_events import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        SessionReplayEvents,
    )

    rows = team_recordings(team_id, session_ids)
    missing = [session_id for session_id in dict.fromkeys(session_ids) if session_id not in rows]
    if not missing:
        return rows

    recorded = SessionReplayEvents().batch_exists(missing, Team.objects.get(pk=team_id))
    for session_id in missing:
        if not recorded.get(session_id, False):
            continue
        try:
            with transaction.atomic():
                rows[session_id] = SessionRecording.objects.create(team_id=team_id, session_id=session_id)
        except IntegrityError:
            # session_id is unique across all teams, so the conflicting row can belong to another team.
            # A concurrent request of this team can also have created it, and then the row is ours to use.
            existing = SessionRecording.objects.filter(team_id=team_id, session_id=session_id).first()
            if existing is not None:
                rows[session_id] = existing
    return rows


def get_or_create_recording(team_id: int, session_id: str) -> SessionRecording:
    """The team's row for the session, created if the team recorded it. Raises RecordingNotFoundError otherwise."""
    recording = get_or_create_recordings(team_id, [session_id]).get(session_id)
    if recording is None:
        raise RecordingNotFoundError(session_id)
    return recording


def ensure_recording(team_id: int, session_id: str) -> None:
    """Persist the recording's row if it has none yet; sharing and exports link to it by session id.

    Raises RecordingNotFoundError when the team has no recording of the session.
    """
    get_or_create_recording(team_id, session_id)


def recording_access_satisfied(
    team_id: int, session_id: str, subject: Subject | None, required_level: Literal["viewer", "editor"]
) -> bool:
    """Whether the subject has the access level on the recording, or on recordings in the project when it has no row."""
    recording = SessionRecording.objects.filter(team_id=team_id, session_id=session_id).first()
    resource = (
        resource_for_object(recording)
        if recording is not None
        else Resource(type=ResourceType.SESSION_RECORDING, project_id=team_id)
    )
    action = Action.EDIT if required_level == "editor" else Action.VIEW
    return authorization.check(resource=resource, action=action, subject=subject)


def shared_recording_data(
    team_id: int, session_id: str, *, serializer_context: Mapping[str, object], create_missing: bool
) -> dict[str, JsonValue] | None:
    """The recording as the shared and exported player reads it, or None when it has no row and none is created.

    With create_missing, raises RecordingNotFoundError when the team has no recording of the session.
    """
    from products.session_replay.backend.presentation.views.recording_serializers import (  # noqa: PLC0415 -- the serializers pull in DRF and the person API
        SessionRecordingSerializer,
    )

    if create_missing:
        recording = get_or_create_recording(team_id, session_id)
    else:
        found = SessionRecording.objects.filter(team_id=team_id, session_id=session_id).first()
        if found is None:
            return None
        recording = found
    return SessionRecordingSerializer(recording_from_model(recording), context=dict(serializer_context)).data


def list_recordings_payload(*, team: Team, user: User | None, query: RecordingsQuery) -> dict[str, JsonValue]:
    from products.session_replay.backend.presentation.views.recording_serializers import (  # noqa: PLC0415 -- the serializers pull in DRF and the person API
        run_recordings_list_query,
    )

    return run_recordings_list_query(query=query, user=user, team=team)


def get_recording(team: Team, session_id: str) -> Recording:
    model = SessionRecording.objects.filter(team_id=team.id, session_id=session_id).first()
    return recording_from_model(model or SessionRecording(session_id=session_id, team=team))


# Fields a metadata load leaves alone, which the caller may already have loaded onto the recording.
_FIELDS_NOT_IN_METADATA = ("activity_score", "viewed", "viewers", "person", "matches_filters")


def _check_team(team: Team, recording: Recording) -> None:
    if recording.team_id != team.id:
        raise ValueError(f"Recording {recording.session_id} belongs to team {recording.team_id}, not {team.id}")


def recording_with_metadata(team: Team, recording: Recording) -> Recording | None:
    _check_team(team, recording)
    model = SessionRecording(id=recording.id, session_id=recording.session_id, team=team)
    if not model.load_metadata():
        return None
    return dataclasses.replace(
        recording_from_model(model), **{name: getattr(recording, name) for name in _FIELDS_NOT_IN_METADATA}
    )


def recording_detail(team: Team, user: User | None, recording: Recording) -> Recording | None:
    loaded = recording_with_metadata(team, recording)
    if loaded is None:
        return None
    model = SessionRecording(id=loaded.id, session_id=loaded.session_id, team=team, distinct_id=loaded.distinct_id)
    model.load_person()
    person = recording_person(model._person)
    if user is None:
        return dataclasses.replace(loaded, person=person)
    viewers = recording_viewers(team, user, loaded.session_id)
    return dataclasses.replace(loaded, person=person, viewed=viewers.viewed, viewers=viewers.other_viewers)


def recording_viewers(team: Team, user: User, session_id: str) -> RecordingViewers:
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        recording_listing,
    )

    viewed = recording_listing.current_user_viewed([session_id], user, team)
    other_viewers = recording_listing.other_users_viewed([session_id], user, team)
    return RecordingViewers(viewed=session_id in viewed, other_viewers=other_viewers.get(session_id, []))


def mark_recordings_viewed(team: Team, user: User, session_ids: list[str], *, bulk_viewed: bool) -> int:
    # ignore_conflicts skips the recordings the user already viewed, through the unique constraint.
    created = SessionRecordingViewed.objects.bulk_create(
        [
            SessionRecordingViewed(team=team, user=user, session_id=session_id, bulk_viewed=bulk_viewed)
            for session_id in session_ids
        ],
        ignore_conflicts=True,
    )
    return len(created)


def unmark_recordings_viewed(team: Team, user: User, session_ids: list[str]) -> int:
    deleted_count, _ = SessionRecordingViewed.objects.filter(team=team, user=user, session_id__in=session_ids).delete()
    return deleted_count
