import pytest
from unittest.mock import patch

from products.exports.backend.asset_render import complete_asset_render, start_asset_render
from products.exports.backend.facade.contracts import AssetRenderNotAllowedError
from products.exports.backend.models.exported_asset import ExportedAsset


@pytest.mark.django_db
def test_start_refuses_an_asset_whose_authorization_no_longer_holds(team):
    asset = ExportedAsset.objects.create(
        team=team,
        export_format=ExportedAsset.ExportFormat.MP4,
        export_context={"session_recording_id": "s1"},
    )

    with (
        patch("products.exports.backend.asset_render.close_old_connections"),
        patch(
            "products.exports.backend.asset_render.assert_export_authorization",
            side_effect=ValueError("creator is inactive"),
        ),
    ):
        with pytest.raises(AssetRenderNotAllowedError, match="creator is inactive"):
            start_asset_render(asset.id)


@pytest.mark.django_db
def test_complete_starts_an_export_context_when_the_asset_has_none(team):
    asset = ExportedAsset.objects.create(team=team, export_format=ExportedAsset.ExportFormat.MP4, export_context=None)

    with (
        patch("products.exports.backend.asset_render.close_old_connections"),
        patch("products.exports.backend.asset_render._report"),
    ):
        complete_asset_render(
            asset.id,
            content_location="exports/mp4/video.mp4",
            export_context_updates={"video_duration_s": 10.0, "render_fingerprint": "x"},
            system_export_context_updates={},
            succeeded_properties={},
        )

    asset.refresh_from_db()
    assert asset.content_location == "exports/mp4/video.mp4"
    assert asset.export_context == {"video_duration_s": 10.0, "render_fingerprint": "x"}
