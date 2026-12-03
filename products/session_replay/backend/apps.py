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
        from products.exports.backend.facade.exporters import (  # noqa: PLC0415 -- registration belongs at app population
            register_asset_renderer,
        )

        register_asset_renderer(
            export_formats=RENDERED_EXPORT_FORMATS,
            start=_start_exported_recording_render,
            timeout=RASTERIZE_WORKFLOW_TIMEOUT,
        )
