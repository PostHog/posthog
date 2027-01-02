"""Fixtures other products' tests use to set up exports, without importing the asset model."""

from typing import Any

from ..models.exported_asset import ExportedAsset


def create_exported_asset(
    *, team_id: int, export_format: str, export_context: dict[str, Any], created_by_id: int | None = None
) -> int:
    """Stores an export row directly, without rendering it. `export_format` is a MIME type such as `image/png`."""
    return ExportedAsset.objects.create(
        team_id=team_id, export_format=export_format, export_context=export_context, created_by_id=created_by_id
    ).id
