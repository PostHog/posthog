"""Session replay's playlists in the file system: their type, and the activity log entries for deleting and restoring them."""

from typing import Any

from posthog.api.file_system.deletion import (
    DeletionContext,
    RestoreContext,
    register_file_system_type,
    register_post_delete_hook,
    register_post_restore_hook,
)
from posthog.helpers.impersonation import is_impersonated
from posthog.models.activity_logging.activity_log import Change
from posthog.models.user import User


def _playlist_post_restore(context: RestoreContext, playlist: Any) -> None:
    # Deferred: the playlist API pulls in the session summary workflow and its LLM client, which
    # registration at app start must not load.
    from products.session_replay.backend.api.session_recording_playlist_api import (  # noqa: PLC0415
        log_playlist_activity,
    )

    organization = context.organization
    if not organization:
        return
    team = context.team
    team_id = getattr(team, "id", None) if team is not None else None
    if not isinstance(team_id, int):
        return
    user = context.user
    if not isinstance(user, User):
        return
    short_id = getattr(playlist, "short_id", None)
    if short_id is None:
        return
    log_playlist_activity(
        activity="restored",
        playlist=playlist,
        playlist_id=playlist.id,
        playlist_short_id=str(short_id),
        organization_id=organization.id,
        team_id=team_id,
        user=user,
        was_impersonated=is_impersonated(context.request),
        changes=[
            Change(
                type="SessionRecordingPlaylist",
                action="changed",
                field="deleted",
                before=True,
                after=False,
            )
        ],
    )


def _playlist_post_delete(context: DeletionContext, playlist: Any) -> None:
    # Deferred: the playlist API pulls in the session summary workflow and its LLM client, which
    # registration at app start must not load.
    from products.session_replay.backend.api.session_recording_playlist_api import (  # noqa: PLC0415
        log_playlist_activity,
    )

    organization = context.organization
    if not organization:
        return

    team = context.team
    team_id = getattr(team, "id", None) if team is not None else None
    if not isinstance(team_id, int):
        return

    user = context.user
    if not isinstance(user, User):
        return

    short_id = getattr(playlist, "short_id", None)
    if short_id is None:
        return

    log_playlist_activity(
        activity="deleted",
        playlist=playlist,
        playlist_id=playlist.id,
        playlist_short_id=str(short_id),
        organization_id=organization.id,
        team_id=team_id,
        user=user,
        was_impersonated=is_impersonated(context.request),
        changes=[
            Change(
                type="SessionRecordingPlaylist",
                action="changed",
                field="deleted",
                before=False,
                after=True,
            )
        ],
    )


def register_playlist_file_system_type() -> None:
    register_file_system_type(
        "session_recording_playlist",
        "replay",
        "SessionRecordingPlaylist",
        lookup_field="short_id",
        undo_message="Send PATCH /api/projects/@current/session_recordings/playlists/{id} with deleted=false.",
    )
    register_post_delete_hook("session_recording_playlist", _playlist_post_delete)
    register_post_restore_hook("session_recording_playlist", _playlist_post_restore)
