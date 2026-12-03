"""What a product that renders exported assets reads and records, kept light so render workers load little of exports."""

from pydantic import JsonValue

from products.exports.backend import asset_render
from products.exports.backend.facade.contracts import AssetRender, AssetRenderEvent
from products.exports.backend.models.exported_asset import (
    is_valid_session_recording_id as _is_valid_session_recording_id,
)


def start_asset_render(asset_id: int) -> AssetRender:
    """The asset a renderer is about to render, or AssetRenderNotAllowedError when it may no longer be."""
    return asset_render.start_asset_render(asset_id)


def report_asset_render_events(asset_id: int, events: list[AssetRenderEvent]) -> None:
    asset_render.report_asset_render_events(asset_id, events)


def complete_asset_render(
    asset_id: int,
    *,
    content_location: str,
    export_context_updates: dict[str, JsonValue],
    system_export_context_updates: dict[str, JsonValue],
    succeeded_properties: dict[str, JsonValue],
) -> None:
    asset_render.complete_asset_render(
        asset_id,
        content_location=content_location,
        export_context_updates=export_context_updates,
        system_export_context_updates=system_export_context_updates,
        succeeded_properties=succeeded_properties,
    )


def record_asset_render_failure(asset_id: int, *, error_code: str, error_message: str) -> None:
    asset_render.record_asset_render_failure(asset_id, error_code=error_code, error_message=error_message)


def is_valid_session_recording_id(session_recording_id: str) -> bool:
    return _is_valid_session_recording_id(session_recording_id)
