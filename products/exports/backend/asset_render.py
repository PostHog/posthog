"""The ExportedAsset side of a render: what a renderer reads before it starts and records when it ends."""

from django.db import close_old_connections, transaction

import structlog
from pydantic import JsonValue

from posthog.ph_client import ph_background_capture

from products.exports.backend.analytics import capture_export_event
from products.exports.backend.facade.contracts import (
    RENDERED_EXPORT_FORMATS,
    AssetRender,
    AssetRenderEvent,
    AssetRenderNotAllowedError,
)
from products.exports.backend.models.exported_asset import ExportedAsset
from products.exports.backend.source_authentication import assert_export_authorization
from products.exports.backend.tasks.failure_handler import (
    FAILURE_TYPE_USER,
    classify_rasterization_failure,
    rasterization_failure_message,
)

logger = structlog.get_logger(__name__)

# Fields cleared when a render succeeds, so a row that failed and was re-rendered doesn't keep
# showing the old reason next to its content.
_FAILURE_FIELDS = ["exception", "exception_type", "failure_type"]


def _load(asset_id: int) -> ExportedAsset:
    # nosemgrep: idor-lookup-without-team -- the id comes from the render workflow's input, never a request
    return ExportedAsset.objects.select_related("team__organization", "created_by").get(pk=asset_id)


def _report(asset: ExportedAsset, event: str, properties: dict[str, JsonValue]) -> None:
    """Report an export lifecycle event through the client suited to a long-lived worker."""
    capture_export_event(asset, event, ph_background_capture(), **properties)


def start_asset_render(asset_id: int) -> AssetRender:
    close_old_connections()
    asset = _load(asset_id)
    try:
        assert_export_authorization(asset)
    except ValueError as error:
        raise AssetRenderNotAllowedError(str(error)) from error
    return AssetRender(
        asset_id=asset.id,
        team_id=asset.team_id,
        export_format=asset.export_format,
        output_format=RENDERED_EXPORT_FORMATS.get(asset.export_format, "mp4"),
        export_context=dict(asset.export_context or {}),
        content_location=asset.content_location,
        is_system=bool(asset.is_system),
    )


def report_asset_render_events(asset_id: int, events: list[AssetRenderEvent]) -> None:
    close_old_connections()
    asset = _load(asset_id)
    for event in events:
        _report(asset, event.event, event.properties)


def complete_asset_render(
    asset_id: int,
    *,
    content_location: str,
    export_context_updates: dict[str, JsonValue],
    system_export_context_updates: dict[str, JsonValue],
    succeeded_properties: dict[str, JsonValue],
) -> None:
    """Store a finished render on the asset and report it; system-only updates never reach a user's asset."""
    close_old_connections()
    # Row lock serializes the JSONB read-modify-write against prep_session_video_asset_activity.
    with transaction.atomic():
        # nosemgrep: idor-lookup-without-team -- the id comes from the render workflow's input, never a request
        asset = (
            ExportedAsset.objects.select_related("team__organization", "created_by")
            .select_for_update(of=("self",))
            .get(pk=asset_id)
        )
        asset.content_location = content_location
        if asset.export_context is None:
            asset.export_context = {}
        asset.export_context.update(export_context_updates)
        # The URLs a session visited stay on system renders, which the exports API never lists to users.
        if asset.is_system:
            asset.export_context.update(system_export_context_updates)
        for failure_field in _FAILURE_FIELDS:
            setattr(asset, failure_field, None)
        asset.save(update_fields=["content_location", "export_context", *_FAILURE_FIELDS])

    _report(asset, "export succeeded", succeeded_properties)


def record_asset_render_failure(asset_id: int, *, error_code: str, error_message: str) -> None:
    """Persist why a render failed and report it, so the asset is a terminal state rather than a gap.

    Without this the row keeps `has_content=False` and no exception forever, which reads identically
    to a render that is still working.
    """
    close_old_connections()
    asset = _load(asset_id)

    if asset.exception:
        # Keep the first reason recorded. A later sweep or retry has less information than whichever
        # attempt actually saw the failure.
        return

    failure_type = classify_rasterization_failure(error_code)

    asset.exception = rasterization_failure_message(error_code)
    asset.exception_type = error_code
    asset.failure_type = failure_type
    asset.save(update_fields=["exception", "exception_type", "failure_type"])

    logger.warning(
        "rasterization_failed",
        asset_id=asset.id,
        error_code=error_code,
        failure_type=failure_type,
        error_message=error_message,
    )

    _report(
        asset,
        "export failed",
        {
            "error": error_message,
            "error_code": error_code,
            "failure_type": failure_type,
            # Named to match what the other export formats report, so failures compare across all of them.
            "is_user_error": failure_type == FAILURE_TYPE_USER,
        },
    )
