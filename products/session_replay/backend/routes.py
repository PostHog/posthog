from posthog.api.routing import RouterRegistry

from products.session_replay.backend.presentation.views import external_references, playlists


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
