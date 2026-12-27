from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.test import SimpleTestCase

from asgiref.sync import async_to_sync
from parameterized import parameterized

from products.exports.backend.facade.contracts import RENDERED_EXPORT_FORMATS, AssetRenderRequest
from products.exports.backend.facade.exporters import get_asset_renderer


class TestExportedRecordingRenderer(SimpleTestCase):
    @parameterized.expand(sorted(RENDERED_EXPORT_FORMATS))
    @patch("products.session_replay.backend.facade.temporal_client.async_connect", new_callable=AsyncMock)
    def test_the_registered_renderer_starts_the_render_without_waiting_for_it(
        self, export_format: str, mock_async_connect: AsyncMock
    ) -> None:
        client = AsyncMock()
        mock_async_connect.return_value = client
        renderer = get_asset_renderer(export_format)
        assert renderer is not None

        async_to_sync(renderer.start)(
            AssetRenderRequest(
                asset_id=7,
                team_id=3,
                export_context={"session_recording_id": "session_abc"},
                workflow_id="export-video-7",
            )
        )

        client.execute_workflow.assert_not_awaited()
        kwargs = client.start_workflow.await_args.kwargs
        assert (kwargs["id"], kwargs["task_queue"]) == ("export-video-7", settings.SESSION_REPLAY_TASK_QUEUE)
