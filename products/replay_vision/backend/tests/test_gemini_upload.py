import uuid

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import aiohttp
from asgiref.sync import sync_to_async
from google.genai import types
from google.genai.errors import APIError
from parameterized import parameterized
from temporalio.testing import ActivityEnvironment

from posthog.models import Organization, Team

from products.exports.backend.models.exported_asset import ExportedAsset
from products.replay_vision.backend.temporal.activities.call_scanner_provider.provider_activity import (
    call_scanner_provider_activity,
)
from products.replay_vision.backend.temporal.activities.cleanup_gemini_file import cleanup_gemini_file_activity
from products.replay_vision.backend.temporal.activities.upload_video_to_gemini import (
    _write_and_upload,
    upload_video_to_gemini_activity,
)
from products.replay_vision.backend.temporal.errors import FailureKind, ScannerFailureError
from products.replay_vision.backend.temporal.gemini import classify_gemini_error, classify_gemini_file_error
from products.replay_vision.backend.temporal.gemini_cleanup_sweep.constants import (
    REDIS_INDEX_KEY as _GEMINI_REDIS_INDEX_KEY,
    REDIS_KEY_PREFIX as _GEMINI_REDIS_KEY_PREFIX,
)
from products.replay_vision.backend.temporal.types import (
    CallScannerProviderInputs,
    CleanupGeminiFileInputs,
    UploadVideoToGeminiInputs,
)


class TestCleanupGeminiFileActivity:
    @pytest.mark.asyncio
    async def test_deletes_file_and_clears_tracking(self, gemini_redis) -> None:
        await gemini_redis.set(f"{_GEMINI_REDIS_KEY_PREFIX}files/rv-ok", "{}")
        await gemini_redis.zadd(_GEMINI_REDIS_INDEX_KEY, {"files/rv-ok": 0.0})
        fake_client = MagicMock()
        with patch(
            "products.replay_vision.backend.temporal.activities.cleanup_gemini_file.gemini_files_client",
            return_value=fake_client,
        ):
            await cleanup_gemini_file_activity(CleanupGeminiFileInputs(gemini_file_name="files/rv-ok"))
        fake_client.files.delete.assert_called_once_with(name="files/rv-ok")
        assert await gemini_redis.exists(f"{_GEMINI_REDIS_KEY_PREFIX}files/rv-ok") == 0
        assert await gemini_redis.zscore(_GEMINI_REDIS_INDEX_KEY, "files/rv-ok") is None

    @pytest.mark.parametrize("code", [403, 404])
    @pytest.mark.asyncio
    async def test_keeps_tracking_when_the_gateway_refuses_the_delete(self, gemini_redis, code: int) -> None:
        await gemini_redis.set(f"{_GEMINI_REDIS_KEY_PREFIX}files/rv-refused", "{}")
        await gemini_redis.zadd(_GEMINI_REDIS_INDEX_KEY, {"files/rv-refused": 0.0})
        fake_client = MagicMock()
        fake_client.files.delete.side_effect = APIError(
            code=code, response_json={"error": {"code": code, "details": [{"domain": "posthog.com"}]}}
        )
        with patch(
            "products.replay_vision.backend.temporal.activities.cleanup_gemini_file.gemini_files_client",
            return_value=fake_client,
        ):
            await cleanup_gemini_file_activity(CleanupGeminiFileInputs(gemini_file_name="files/rv-refused"))
        assert await gemini_redis.exists(f"{_GEMINI_REDIS_KEY_PREFIX}files/rv-refused") == 1


class TestClassifyGeminiError:
    """An unclassified provider error lands as `internal_error`, which sends the user to support over an outage they
    could just retry. These cases pin the mapping that keeps it out of that bucket."""

    @parameterized.expand(
        [
            ("rate_limited", 429, FailureKind.PROVIDER_TRANSIENT),
            ("server_error", 500, FailureKind.PROVIDER_TRANSIENT),
            ("bad_gateway", 502, FailureKind.PROVIDER_TRANSIENT),
            ("unavailable", 503, FailureKind.PROVIDER_TRANSIENT),
            ("gateway_timeout", 504, FailureKind.PROVIDER_TRANSIENT),
            ("request_timeout", 408, FailureKind.PROVIDER_TRANSIENT),
            ("bad_request", 400, FailureKind.PROVIDER_REJECTED),
            ("permission_denied", 403, FailureKind.PROVIDER_REJECTED),
            ("payload_too_large", 413, FailureKind.PROVIDER_REJECTED),
        ]
    )
    def test_maps_api_error_status_codes(self, _label: str, code: int, expected: FailureKind) -> None:
        assert classify_gemini_error(APIError(code, {"error": {"message": "boom"}})) is expected

    @parameterized.expand(
        [
            ("httpx_connect", httpx.ConnectError("connection reset by peer")),
            ("httpx_read_timeout", httpx.ReadTimeout("timed out")),
            ("aiohttp_disconnected", aiohttp.ServerDisconnectedError()),
        ]
    )
    def test_maps_transport_errors_to_provider_transient(self, _label: str, error: Exception) -> None:
        # These carry no HTTP response, so the status-code mapping can't see them; an unreachable provider is
        # the same user story as a 5xx and must not land as internal_error.
        assert classify_gemini_error(error) is FailureKind.PROVIDER_TRANSIENT

    def test_leaves_non_provider_exceptions_unclassified(self) -> None:
        # Claiming a kind here would be worse than the status quo: a PostHog bug would be blamed on the provider,
        # and for the transient kinds it would burn the retry budget before failing anyway.
        assert classify_gemini_error(ValueError("bad arg")) is None


class TestUploadFinalizeFailures:
    @parameterized.expand(
        [
            ("missing_file_key", KeyError("file")),
            ("empty_body", TypeError("string indices must be integers, not 'str'")),
            ("status_not_final", ValueError("Failed to upload file: Upload status is not finalized.")),
            ("chunks_not_final", ValueError("All content has been uploaded, but the upload status is not finalized.")),
            (
                "no_upload_url",
                KeyError("Failed to create file. Upload URL did not returned from the create file request."),
            ),
        ]
    )
    def test_maps_sdk_upload_failures_to_provider_transient(self, _label: str, error: Exception) -> None:
        raw_client = MagicMock()
        raw_client.files.upload.side_effect = error
        with pytest.raises(ScannerFailureError) as exc_info:
            _write_and_upload(raw_client, b"mp4", "video/mp4", "wf-1")
        assert exc_info.value.kind is FailureKind.PROVIDER_TRANSIENT
        assert exc_info.value.message == "The AI provider did not finish the video upload"


@pytest.mark.django_db(transaction=True)
class TestUploadedFileNotActive:
    """A file that never reaches ACTIVE takes its kind from the provider's own file error. A kind of
    `provider_rejected` stops Temporal retrying and tells the user to pick a different recording, so only a
    refused input may claim it."""

    @parameterized.expand(
        [
            ("no_error_reported", None, FailureKind.PROVIDER_TRANSIENT),
            ("internal", 13, FailureKind.PROVIDER_TRANSIENT),
            ("unavailable", 14, FailureKind.PROVIDER_TRANSIENT),
            ("invalid_argument", 3, FailureKind.PROVIDER_REJECTED),
            ("unauthenticated", 16, FailureKind.PROVIDER_REJECTED),
        ]
    )
    def test_maps_file_error_codes(self, _label: str, code: int | None, expected: FailureKind) -> None:
        error = types.FileStatus(code=code) if code is not None else None
        assert classify_gemini_file_error(error) is expected

    @staticmethod
    def _team() -> Team:
        org = Organization.objects.create(name="upload-org")
        return Team.objects.create(organization=org, name="upload-team")

    @parameterized.expand(
        [
            ("processing_failure", 13, FailureKind.PROVIDER_TRANSIENT, False),
            ("input_rejection", 3, FailureKind.PROVIDER_REJECTED, True),
        ]
    )
    @pytest.mark.asyncio
    async def test_activity_classifies_a_failed_file(
        self, _label: str, code: int, expected: FailureKind, expected_non_retryable: bool
    ) -> None:
        team = await sync_to_async(self._team)()
        asset = await ExportedAsset.objects.acreate(team=team, export_format="video/mp4", content=b"mp4-bytes")
        failed_file = types.File(
            name="files/abc",
            state=types.FileState.FAILED,
            error=types.FileStatus(code=code, message="the provider quoted 'wf-secret-name' back at us"),
        )
        with patch("products.replay_vision.backend.gemini_client.build_gemini_client") as mock_client:
            mock_client.return_value.files.upload.return_value = failed_file
            mock_client.return_value.aio.aclose = AsyncMock()
            with patch(
                "products.replay_vision.backend.temporal.activities.upload_video_to_gemini.track_uploaded_file",
                AsyncMock(),
            ):
                with pytest.raises(ScannerFailureError) as exc_info:
                    await ActivityEnvironment().run(
                        upload_video_to_gemini_activity, UploadVideoToGeminiInputs(asset_id=asset.id)
                    )

        assert exc_info.value.kind is expected
        # A provider-side processing failure must reach Temporal as retryable.
        assert exc_info.value.non_retryable is expected_non_retryable
        # The provider's message can quote request content, so only the shape of the failure reaches the user.
        assert exc_info.value.message == f"The AI provider could not process the video (error code {code})"


@pytest.mark.django_db(transaction=True)
class TestUploadThroughTheGateway:
    @staticmethod
    def _team() -> Team:
        org = Organization.objects.create(name="gateway-upload-org")
        return Team.objects.create(organization=org, name="gateway-upload-team")

    @pytest.mark.asyncio
    async def test_the_upload_runs_on_the_gateway_client_and_closes_it(self) -> None:
        team = await sync_to_async(self._team)()
        asset = await ExportedAsset.objects.acreate(team=team, export_format="video/mp4", content=b"mp4-bytes")
        uri = "https://generativelanguage.googleapis.com/v1beta/files/abc"
        gemini = MagicMock()
        gemini.aclose = AsyncMock()
        gemini.raw.files.upload.return_value = types.File(name="files/abc", state=types.FileState.PROCESSING)
        gemini.raw.files.get.return_value = types.File(
            name="files/abc", state=types.FileState.ACTIVE, uri=uri, mime_type="video/mp4"
        )
        module = "products.replay_vision.backend.temporal.activities.upload_video_to_gemini"
        with (
            patch(f"{module}.replay_gemini_client", return_value=gemini),
            patch(f"{module}.track_uploaded_file", AsyncMock()),
            patch(f"{module}.asyncio.sleep", AsyncMock()),
        ):
            uploaded = await ActivityEnvironment().run(
                upload_video_to_gemini_activity, UploadVideoToGeminiInputs(asset_id=asset.id)
            )

        upload = gemini.raw.files.upload.call_args.kwargs
        assert "http_options" not in upload and upload["config"].http_options is None
        assert upload["config"].mime_type == "video/mp4"
        gemini.raw.files.get.assert_called_once_with(name="files/abc")
        assert (uploaded.file_uri, uploaded.gemini_file_name) == (uri, "files/abc")
        gemini.aclose.assert_awaited_once()


class TestGeminiErrorRedaction:
    """`error_reason` is shown to the user verbatim, and a Gemini error body can quote request content
    (prompt text, file references). The provider-facing activities must surface only the fixed summary."""

    _BODY = {
        "error": {"message": "invalid prompt: 'the user's confidential prompt text'", "status": "INVALID_ARGUMENT"}
    }

    @pytest.mark.asyncio
    async def test_provider_activity_redacts_the_error_body(self) -> None:
        with patch(
            "products.replay_vision.backend.temporal.activities.call_scanner_provider.provider_activity._call_scanner_provider",
            side_effect=APIError(400, self._BODY),
        ):
            with pytest.raises(ScannerFailureError) as exc_info:
                await ActivityEnvironment().run(
                    call_scanner_provider_activity,
                    CallScannerProviderInputs(
                        team_id=1,
                        observation_id=uuid.uuid4(),
                        exported_asset_id=1,
                        file_uri="gemini://files/x",
                        mime_type="video/mp4",
                    ),
                )
        assert exc_info.value.kind is FailureKind.PROVIDER_REJECTED
        assert exc_info.value.message == "The AI provider returned HTTP 400 INVALID_ARGUMENT"

    @pytest.mark.asyncio
    async def test_upload_activity_redacts_the_error_body(self) -> None:
        with patch(
            "products.replay_vision.backend.temporal.activities.upload_video_to_gemini._upload_video",
            side_effect=APIError(
                429, {"error": {"message": "quota for 'wf-secret-name'", "status": "RESOURCE_EXHAUSTED"}}
            ),
        ):
            with pytest.raises(ScannerFailureError) as exc_info:
                await ActivityEnvironment().run(upload_video_to_gemini_activity, UploadVideoToGeminiInputs(asset_id=1))
        assert exc_info.value.kind is FailureKind.PROVIDER_TRANSIENT
        assert exc_info.value.message == "The AI provider returned HTTP 429 RESOURCE_EXHAUSTED"

    @pytest.mark.asyncio
    async def test_provider_activity_classifies_transport_errors_as_transient(self) -> None:
        # A dropped connection has no HTTP response, so it would otherwise escape unclassified and land as
        # internal_error with contact-support copy for what is a retryable provider outage.
        with patch(
            "products.replay_vision.backend.temporal.activities.call_scanner_provider.provider_activity._call_scanner_provider",
            side_effect=httpx.ConnectError("connection reset by peer"),
        ):
            with pytest.raises(ScannerFailureError) as exc_info:
                await ActivityEnvironment().run(
                    call_scanner_provider_activity,
                    CallScannerProviderInputs(
                        team_id=1,
                        observation_id=uuid.uuid4(),
                        exported_asset_id=1,
                        file_uri="gemini://files/x",
                        mime_type="video/mp4",
                    ),
                )
        assert exc_info.value.kind is FailureKind.PROVIDER_TRANSIENT
        assert exc_info.value.message == "PostHog could not reach the AI provider (ConnectError)"
