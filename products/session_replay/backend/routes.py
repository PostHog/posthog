from posthog.api import sharing
from posthog.api.routing import RouterRegistry

from products.session_replay.backend.presentation.views import external_references, playlists, recordings


def register_routes(routers: RouterRegistry) -> None:
    routers.projects.register(
        r"session_recording_external_references",
        external_references.SessionRecordingExternalReferenceViewSet,
        "project_session_recording_external_references",
        ["team_id"],
    )
    routers.projects.register(
        r"session_recording_playlists",
        playlists.SessionRecordingPlaylistViewSet,
        "project_session_recording_playlist",
        ["team_id"],
    )
    project_session_recordings_router = routers.projects.register(
        r"session_recordings",
        recordings.SessionRecordingViewSet,
        "project_session_recordings",
        ["team_id"],
    )
    # SharingConfigurationViewSet is core's, but replay owns the session_recordings/<id>/sharing route.
    project_session_recordings_router.register(
        r"sharing",
        sharing.SharingConfigurationViewSet,
        "project_recording_sharing",
        ["team_id", "recording_id"],
    )
