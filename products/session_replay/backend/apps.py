from django.apps import AppConfig

from products.exports.backend.facade.contracts import RENDERED_EXPORT_FORMATS, AssetRenderRequest
from products.session_replay.backend.facade.contracts import RASTERIZE_WORKFLOW_TIMEOUT


async def _start_exported_recording_render(request: AssetRenderRequest) -> None:
    from products.session_replay.backend.facade.temporal_client import (  # noqa: PLC0415 -- keeps the Temporal client off the setup path
        start_exported_recording_render,
    )

    await start_exported_recording_render(request)


class ReplayConfig(AppConfig):
    # The models moved in from the posthog app keep its 32-bit primary keys.
    default_auto_field = "django.db.models.AutoField"
    name = "products.session_replay.backend"
    label = "replay"

    def ready(self) -> None:
        from posthog.models.file_system.unfiled_file_saver import (  # noqa: PLC0415 -- registration belongs at app population
            register_mixin_model,
        )

        from products.exports.backend.facade.auth import (  # noqa: PLC0415 -- registration belongs at app population
            register_export_source_access,
        )
        from products.exports.backend.facade.exporters import (  # noqa: PLC0415 -- registration belongs at app population
            register_asset_renderer,
        )
        from products.session_replay.backend.logic.export_access import (  # noqa: PLC0415 -- imports a model, so not before app population
            resolve_recording_access,
        )
        from products.session_replay.backend.logic.file_system import (  # noqa: PLC0415 -- registration belongs at app population
            register_playlist_file_system_type,
        )
        from products.session_replay.backend.models.session_recording_playlist import (  # noqa: PLC0415 -- models load after app population
            SessionRecordingPlaylist,
        )

        register_mixin_model("session_recording_playlist", SessionRecordingPlaylist)
        register_playlist_file_system_type()
        register_asset_renderer(
            export_formats=RENDERED_EXPORT_FORMATS,
            start=_start_exported_recording_render,
            timeout=RASTERIZE_WORKFLOW_TIMEOUT,
        )
        register_export_source_access(
            context_key="session_recording_id",
            resolve=resolve_recording_access,
            resource="session_recording",
            denied_message="You do not have access to this session recording.",
        )
