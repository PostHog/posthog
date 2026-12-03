from django.apps import AppConfig

from products.exports.backend.facade.contracts import RENDERED_EXPORT_FORMATS, AssetRenderRequest
from products.session_replay.backend.facade.contracts import RASTERIZE_WORKFLOW_TIMEOUT


async def _start_exported_recording_render(request: AssetRenderRequest) -> None:
    from products.session_replay.backend.facade.temporal_client import (  # noqa: PLC0415 -- keeps the Temporal client off the setup path
        start_exported_recording_render,
    )

    await start_exported_recording_render(request)


class ReplayConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "products.session_replay.backend"
    label = "replay"

    def ready(self) -> None:
        from products.exports.backend.facade.auth import (  # noqa: PLC0415 -- registration belongs at app population
            register_export_source_access,
        )
        from products.exports.backend.facade.exporters import (  # noqa: PLC0415 -- registration belongs at app population
            register_asset_renderer,
        )
        from products.session_replay.backend.export_access import (  # noqa: PLC0415 -- imports a model, so not before app population
            resolve_recording_access,
        )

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
