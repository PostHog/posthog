from posthog.api import sharing
from posthog.api.routing import RouterRegistry

from products.session_replay.backend.presentation.session_recording_api import SessionRecordingViewSet
from products.session_replay.backend.presentation.session_recording_external_reference_api import (
    SessionRecordingExternalReferenceViewSet,
)
from products.session_replay.backend.presentation.session_recording_playlist_api import SessionRecordingPlaylistViewSet


def register_routes(routers: RouterRegistry) -> None:
    recordings_router = routers.projects.register(
        r"session_recordings", SessionRecordingViewSet, "project_session_recordings", ["team_id"]
    )
    # SharingConfigurationViewSet is core, but session replay owns the sub-route under its recordings.
    recordings_router.register(
        r"sharing",
        sharing.SharingConfigurationViewSet,
        "project_recording_sharing",
        ["team_id", "recording_id"],
    )
    routers.projects.register(
        r"session_recording_external_references",
        SessionRecordingExternalReferenceViewSet,
        "project_session_recording_external_references",
        ["team_id"],
    )
    routers.projects.register(
        r"session_recording_playlists",
        SessionRecordingPlaylistViewSet,
        "project_session_recording_playlist",
        ["team_id"],
    )
