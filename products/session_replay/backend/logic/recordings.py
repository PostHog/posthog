"""What other products ask of session replay's recordings and playlists, behind the facade."""

import dataclasses
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Literal

from django.db.models import Count, IntegerField, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

import structlog
from pydantic import JsonValue

from posthog.schema import RecordingsQuery

from posthog.models.team import Team
from posthog.models.user import User
from posthog.taxonomy.property_access import restricted_property_names

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.resources import resource_for_object
from products.event_definitions.backend.facade.enums import PropertyDefinitionType
from products.session_replay.backend.facade.contracts import (
    REPLAY_COLLECTION_QUERY_STATUS_LABEL_PREFIX,
    REPLAY_EXPERIMENT_QUERY_STATUS_LABEL_PREFIX,
    REPLAY_SAVED_FILTER_QUERY_STATUS_LABEL_PREFIX,
    Recording,
    RecordingBlock,
    RecordingViewers,
    ResolvedRecordingsQuery,
    SavedFilterViews,
)
from products.session_replay.backend.logic.playlist_templates import DEFAULT_PLAYLIST_NAMES, DEFAULT_PLAYLISTS
from products.session_replay.backend.logic.recording_contracts import recording_from_model, recording_person
from products.session_replay.backend.models.session_recording import SessionRecording
from products.session_replay.backend.models.session_recording_event import SessionRecordingViewed
from products.session_replay.backend.models.session_recording_playlist import (
    SessionRecordingPlaylist,
    SessionRecordingPlaylistViewed,
)
from products.session_replay.backend.models.session_recording_playlist_item import SessionRecordingPlaylistItem

logger = structlog.get_logger(__name__)

# Bounds the session_ids IN clause a collection-scoped listing sends to ClickHouse, matching the saved-filter
# cap (MAX_SAVED_FILTER_SESSION_IDS_PER_PLAYLIST).
MAX_COLLECTION_SESSION_IDS = 1000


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
    from products.session_replay.backend.recordings.block_listing import (  # noqa: PLC0415 -- keeps the recording-api client off the facade import path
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
    from products.session_replay.backend.logic.playlist_filters import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        convert_playlist_to_recordings_query,
    )

    # Read path: convert legacy filters in memory, never write back to the shared playlist row.
    return convert_playlist_to_recordings_query(playlist, persist_legacy_conversion=False)


def collection_session_ids(team: Team, short_id: str, user: User | None, *, limit: int) -> list[str] | None:
    playlist = _viewable_playlist(team, short_id, "collection", user)
    if playlist is None or user is None:
        return None
    # Legacy items can have a null recording FK (they used the deprecated session_id field), so skip them
    # to keep None out of the ClickHouse IN clause.
    session_ids = list(
        SessionRecordingPlaylistItem.objects.filter(playlist=playlist, recording__isnull=False)
        .exclude(deleted=True)
        .order_by("-created_at")
        .values_list("recording_id", flat=True)[:limit]
    )
    # Viewing a collection doesn't grant access to every recording pinned in it.
    access = recording_viewer_access(team.pk, session_ids, Subject(user_id=user.pk))
    return [session_id for session_id in session_ids if access.get(session_id)]


def _labelled(labels: Collection[str], prefix: str) -> list[str]:
    return [label.removeprefix(prefix) for label in labels if label.startswith(prefix)]


def recordings_result_scopes(labels: Collection[str]) -> list[str]:
    scopes = ["session_recording:read"]
    if _labelled(labels, REPLAY_COLLECTION_QUERY_STATUS_LABEL_PREFIX) or _labelled(
        labels, REPLAY_SAVED_FILTER_QUERY_STATUS_LABEL_PREFIX
    ):
        scopes.append("session_recording_playlist:read")
    if _labelled(labels, REPLAY_EXPERIMENT_QUERY_STATUS_LABEL_PREFIX):
        scopes.append("experiment:read")
    return scopes


def validate_recordings_result_access(
    team: Team, user: User, labels: Collection[str], session_ids: Collection[str]
) -> None:
    if not authorization.check(
        resource=Resource(type=ResourceType.SESSION_RECORDING, project_id=team.pk),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    ):
        raise UserAccessControlError("session_recording", "viewer")
    for playlist_type, prefix in (
        ("collection", REPLAY_COLLECTION_QUERY_STATUS_LABEL_PREFIX),
        ("filters", REPLAY_SAVED_FILTER_QUERY_STATUS_LABEL_PREFIX),
    ):
        for short_id in _labelled(labels, prefix):
            if _viewable_playlist(team, short_id, playlist_type, user) is None:
                raise UserAccessControlError("session_recording_playlist", "viewer")
    experiment_ids = _labelled(labels, REPLAY_EXPERIMENT_QUERY_STATUS_LABEL_PREFIX)
    if experiment_ids:
        # Deferred: the experiments facade package imports posthog.api on init, which circles back into this module.
        from products.experiments.backend.facade.replay import validate_experiment_exposure_access  # noqa: PLC0415

        for experiment_id in experiment_ids:
            validate_experiment_exposure_access(team, user, int(experiment_id))
    access = recording_viewer_access(team.pk, session_ids, Subject(user_id=user.pk))
    if not all(access.values()):
        raise UserAccessControlError("session_recording", "viewer")


def resolve_recordings_query(
    team: Team,
    user: User | None,
    *,
    params: Mapping[str, JsonValue],
    saved_filter_id: str | None,
    collection_id: str | None,
) -> ResolvedRecordingsQuery:
    from products.session_replay.backend.logic.recordings_query_params import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        filter_from_params_to_query,
        recordings_query_has_event_filters,
    )

    params_query = filter_from_params_to_query(dict(params))
    query = params_query
    if saved_filter_id:
        saved_query = saved_filter_recordings_query(team, saved_filter_id, user)
        if saved_query is None:
            logger.warning("recordings_query_saved_filter_not_viewable", team_id=team.id)
        else:
            # The saved filter owns the date range and filters; the caller only sets sort and page size.
            query = saved_query.model_copy(
                update={
                    "limit": params_query.limit,
                    "offset": 0,
                    "order": params_query.order,
                    "order_direction": params_query.order_direction,
                }
            )

    if collection_id:
        session_ids = collection_session_ids(team, collection_id, user, limit=MAX_COLLECTION_SESSION_IDS)
        if session_ids is None:
            logger.warning("recordings_query_collection_not_viewable", team_id=team.id)
        else:
            query.session_ids = session_ids

    matching_events_query: dict[str, JsonValue] | None = None
    # The matching events endpoint rejects a query without an event filter, so none is offered then.
    if recordings_query_has_event_filters(query):
        matching_events_query = query.model_dump(mode="json", exclude_none=True)
        # The player sets the session id per recording.
        matching_events_query.pop("session_ids", None)
    return ResolvedRecordingsQuery(query=query, matching_events_query=matching_events_query)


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


def ensure_recording(team_id: int, session_id: str) -> None:
    """Persist the recording's row if it has none yet; sharing and exports link to it by session id."""
    SessionRecording.objects.get_or_create(session_id=session_id, team_id=team_id)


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
    """The recording as the shared and exported player reads it, or None when it has no row and none is created."""
    from products.session_replay.backend.presentation.views.recording_serializers import (  # noqa: PLC0415 -- the serializers pull in DRF and the person API
        SessionRecordingSerializer,
    )

    if create_missing:
        recording, _ = SessionRecording.objects.get_or_create(session_id=session_id, team_id=team_id)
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


def email_restricted(team: Team, user: User | None) -> bool:
    # A run with no signed-in user, such as a shared notebook, can't be checked against that user's access.
    return (
        user is None
        or user.is_anonymous
        or "email" in restricted_property_names(team, user, PropertyDefinitionType.PERSON)
    )
