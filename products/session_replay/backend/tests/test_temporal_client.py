from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.test import SimpleTestCase

from asgiref.sync import async_to_sync

from products.exports.backend.facade.contracts import AssetRenderRequest
from products.session_replay.backend.facade.temporal_client import start_exported_recording_render


class TestStartExportedRecordingRender(SimpleTestCase):
    @patch("products.session_replay.backend.facade.temporal_client.async_connect", new_callable=AsyncMock)
    def test_starts_the_render_without_waiting_for_it(self, mock_async_connect) -> None:
        client = AsyncMock()
        mock_async_connect.return_value = client

        async_to_sync(start_exported_recording_render)(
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
