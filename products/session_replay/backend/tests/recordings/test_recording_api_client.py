import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import override_settings

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from products.session_replay.backend.facade.contracts import RecordingApiConfigurationError, RecordingDeletedError
from products.session_replay.backend.recordings.errors import BlockFetchError
from products.session_replay.backend.recordings.recording_api_client import (
    BUSY_RETRIES,
    RecordingApiClient,
    recording_api_client,
)
from products.session_replay.backend.recordings.recording_api_jwt import recording_api_auth_headers

AUTH_HEADERS = {"Authorization": "Bearer test-token"}


@pytest.fixture(autouse=True)
def fixed_recording_api_token():
    # Default to no legacy secret so the header assertions below see only the Bearer token; the
    # rollout tests set INTERNAL_API_SECRET explicitly to exercise dual-send.
    with (
        override_settings(INTERNAL_API_SECRET=""),
        patch(
            "products.session_replay.backend.recordings.recording_api_jwt.mint_recording_api_token",
            return_value="test-token",
        ) as mint,
    ):
        yield mint


class TestRecordingApiClient:
    @pytest.fixture
    def mock_session(self):
        return MagicMock(spec=aiohttp.ClientSession)

    @pytest.fixture
    def client(self, mock_session):
        return RecordingApiClient(mock_session, "http://localhost:6740")

    @pytest.fixture
    def client_with_trailing_slash(self, mock_session):
        return RecordingApiClient(mock_session, "http://localhost:6740/")

    def test_init_strips_trailing_slash(self, client_with_trailing_slash):
        assert client_with_trailing_slash.base_url == "http://localhost:6740"


class TestFetchBlock:
    @pytest.fixture
    def mock_session(self):
        return MagicMock(spec=aiohttp.ClientSession)

    @pytest.fixture
    def client(self, mock_session):
        return RecordingApiClient(mock_session, "http://localhost:6740")

    @pytest.mark.asyncio
    async def test_returns_compressed_bytes_by_default(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.read = AsyncMock(return_value=b"compressed-data")
        mock_response.raise_for_status = MagicMock()
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.get = MagicMock(return_value=mock_response)

        result = await client.fetch_block(
            "key",
            0,
            100,
            "session-123",
            1,
        )

        assert result == b"compressed-data"
        mock_session.get.assert_called_once_with(
            "http://localhost:6740/api/projects/1/recordings/session-123/block",
            params={"key": "key", "start_byte": 0, "end_byte": 100},
            headers=AUTH_HEADERS,
        )

    @pytest.mark.asyncio
    async def test_decompress_passes_param(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.read = AsyncMock(return_value=b'{"type": 3, "data": {}}')
        mock_response.raise_for_status = MagicMock()
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.get = MagicMock(return_value=mock_response)

        result = await client.fetch_block(
            "key",
            0,
            100,
            "session-123",
            1,
            decompress=True,
        )

        assert result == b'{"type": 3, "data": {}}'
        mock_session.get.assert_called_once_with(
            "http://localhost:6740/api/projects/1/recordings/session-123/block",
            params={"key": "key", "start_byte": 0, "end_byte": 100, "decompress": "true"},
            headers=AUTH_HEADERS,
        )

    @pytest.mark.asyncio
    async def test_404_raises_error(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 404
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.get = MagicMock(return_value=mock_response)

        with pytest.raises(BlockFetchError, match="Block not found"):
            await client.fetch_block(
                "key",
                0,
                100,
                "session-123",
                1,
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("call", ["fetch_block", "list_blocks"])
    @pytest.mark.parametrize(
        "body,deleted_at",
        [
            ({"error": "recording_deleted", "deleted_at": 1700000000}, 1700000000),
            ({"error": "recording_deleted", "deleted_at": None}, None),
            (ValueError("not JSON"), None),
        ],
    )
    async def test_410_raises_recording_deleted_error(self, client, mock_session, call, body, deleted_at):
        mock_response = AsyncMock()
        mock_response.status = 410
        mock_response.json = (
            AsyncMock(side_effect=body) if isinstance(body, Exception) else AsyncMock(return_value=body)
        )
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.get = MagicMock(return_value=mock_response)

        with pytest.raises(RecordingDeletedError, match="Recording has been deleted") as exc_info:
            if call == "fetch_block":
                await client.fetch_block("key", 0, 100, "session-123", 1)
            else:
                await client.list_blocks("session-123", 1)
        assert exc_info.value.deleted_at == deleted_at

    @pytest.mark.asyncio
    async def test_client_error_raises_error(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.raise_for_status = MagicMock(
            side_effect=aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=500,
            )
        )
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.get = MagicMock(return_value=mock_response)

        with pytest.raises(BlockFetchError, match="Failed to fetch block from Recording API"):
            await client.fetch_block(
                "key",
                0,
                100,
                "session-123",
                1,
            )


class TestListBlocks:
    @pytest.fixture
    def mock_session(self):
        return MagicMock(spec=aiohttp.ClientSession)

    @pytest.fixture
    def client(self, mock_session):
        return RecordingApiClient(mock_session, "http://localhost:6740")

    @pytest.mark.asyncio
    async def test_returns_blocks(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json = AsyncMock(
            return_value={
                "blocks": [
                    {
                        "key": "path/key1",
                        "start_byte": 0,
                        "end_byte": 100,
                        "start_timestamp": "2024-01-01T00:00:00Z",
                        "end_timestamp": "2024-01-01T00:01:00Z",
                    }
                ]
            }
        )
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.get = MagicMock(return_value=mock_response)

        result = await client.list_blocks("session-123", 1)

        assert result == [
            {
                "key": "path/key1",
                "start_byte": 0,
                "end_byte": 100,
                "start_timestamp": "2024-01-01T00:00:00Z",
                "end_timestamp": "2024-01-01T00:01:00Z",
            }
        ]
        mock_session.get.assert_called_once_with(
            "http://localhost:6740/api/projects/1/recordings/session-123/blocks",
            headers=AUTH_HEADERS,
        )

    @pytest.mark.asyncio
    async def test_404_returns_empty_list(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 404
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.get = MagicMock(return_value=mock_response)

        result = await client.list_blocks("session-123", 1)

        assert result == []

    @pytest.mark.asyncio
    async def test_empty_blocks_response(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json = AsyncMock(return_value={"blocks": []})
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.get = MagicMock(return_value=mock_response)

        result = await client.list_blocks("session-123", 1)

        assert result == []

    @pytest.mark.asyncio
    async def test_server_error_raises(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.raise_for_status = MagicMock(
            side_effect=aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=500,
            )
        )
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.get = MagicMock(return_value=mock_response)

        with pytest.raises(aiohttp.ClientResponseError):
            await client.list_blocks("session-123", 1)


class TestDeleteRecordings:
    @pytest.fixture
    def mock_session(self):
        return MagicMock(spec=aiohttp.ClientSession)

    @pytest.fixture
    def client(self, mock_session):
        return RecordingApiClient(mock_session, "http://localhost:6740")

    @pytest.mark.asyncio
    async def test_successful_delete(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json = AsyncMock(
            return_value=[
                {"sessionId": "s1", "ok": True, "status": "deleted", "deletedAt": 1700000000},
                {"sessionId": "s2", "ok": True, "status": "deleted", "deletedAt": 1700000000},
            ]
        )
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.post = MagicMock(return_value=mock_response)

        result = await client.delete_recordings(["s1", "s2"], 1, deleted_by="test@posthog.com")

        assert result == []
        mock_session.post.assert_called_once_with(
            "http://localhost:6740/api/projects/1/recordings/delete",
            json={"session_ids": ["s1", "s2"], "deleted_by": "test@posthog.com"},
            headers=AUTH_HEADERS,
        )

    @pytest.mark.asyncio
    async def test_partial_failure(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json = AsyncMock(
            return_value=[
                {"sessionId": "s1", "ok": True, "status": "deleted", "deletedAt": 1700000000},
                {"sessionId": "s2", "ok": False, "error": "shred_failed"},
            ]
        )
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.post = MagicMock(return_value=mock_response)

        result = await client.delete_recordings(["s1", "s2"], 1, deleted_by="test@posthog.com")

        assert result == ["s2"]

    @pytest.mark.asyncio
    async def test_http_error_returns_all_as_failed(self, client, mock_session):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.raise_for_status = MagicMock(
            side_effect=aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=500,
            )
        )
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        mock_session.post = MagicMock(return_value=mock_response)

        result = await client.delete_recordings(["s1", "s2"], 1, deleted_by="test@posthog.com")

        assert result == ["s1", "s2"]


class TestRecordingApiClientContextManager:
    @pytest.mark.asyncio
    async def test_raises_error_when_url_not_configured(self):
        with patch("products.session_replay.backend.recordings.recording_api_client.settings") as mock_settings:
            mock_settings.RECORDING_API_URL = None

            with pytest.raises(RuntimeError, match="RECORDING_API_URL is not configured"):
                async with recording_api_client():
                    pass

    @pytest.mark.asyncio
    async def test_raises_error_when_url_is_empty_string(self):
        with patch("products.session_replay.backend.recordings.recording_api_client.settings") as mock_settings:
            mock_settings.RECORDING_API_URL = ""

            with pytest.raises(RuntimeError, match="RECORDING_API_URL is not configured"):
                async with recording_api_client():
                    pass

    @pytest.mark.asyncio
    async def test_creates_client_with_configured_url(self):
        with patch("products.session_replay.backend.recordings.recording_api_client.settings") as mock_settings:
            mock_settings.RECORDING_API_URL = "http://test-api:8080"
            mock_settings.INTERNAL_API_SECRET = ""
            mock_settings.DEBUG = True

            with patch(
                "products.session_replay.backend.recordings.recording_api_client.aiohttp.ClientSession"
            ) as mock_client_session:
                mock_session = AsyncMock()
                mock_session.__aenter__ = AsyncMock(return_value=mock_session)
                mock_session.__aexit__ = AsyncMock(return_value=None)
                mock_client_session.return_value = mock_session

                async with recording_api_client() as client:
                    assert client.base_url == "http://test-api:8080"
                    assert client.session == mock_session

                mock_client_session.assert_called_once()
                call_kwargs = mock_client_session.call_args[1]
                assert call_kwargs["timeout"].total == 30
                assert call_kwargs["timeout"].connect == 5
                # Auth is per-request (Bearer), so the session carries no auth header.
                assert "headers" not in call_kwargs


class TestPerRequestAuthScoping:
    @pytest.fixture
    def mock_session(self):
        return MagicMock(spec=aiohttp.ClientSession)

    @pytest.fixture
    def client(self, mock_session):
        return RecordingApiClient(mock_session, "http://localhost:6740")

    def _ok_get(self, mock_session, payload):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.read = AsyncMock(return_value=b"x")
        mock_response.json = AsyncMock(return_value=payload)
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)
        mock_session.get = MagicMock(return_value=mock_response)
        mock_session.post = MagicMock(return_value=mock_response)

    @pytest.mark.asyncio
    async def test_fetch_block_mints_read_token_for_team(self, client, mock_session, fixed_recording_api_token):
        self._ok_get(mock_session, {})
        await client.fetch_block("key", 0, 1, "session-1", 42)
        fixed_recording_api_token.assert_called_once_with(42, "read")

    @pytest.mark.asyncio
    async def test_list_blocks_mints_read_token_for_team(self, client, mock_session, fixed_recording_api_token):
        self._ok_get(mock_session, {"blocks": []})
        await client.list_blocks("session-1", 42)
        fixed_recording_api_token.assert_called_once_with(42, "read")

    @pytest.mark.asyncio
    async def test_delete_mints_delete_token_for_team(self, client, mock_session, fixed_recording_api_token):
        self._ok_get(mock_session, [])
        await client.delete_recordings(["s1"], 42, deleted_by="t@posthog.com")
        fixed_recording_api_token.assert_called_once_with(42, "delete")


class TestAuthHeaders:
    @override_settings(RECORDING_API_JWT_SECRET="dev-secret", INTERNAL_API_SECRET="internal")
    def test_sends_only_the_bearer_token_when_internal_secret_is_set(self):
        # mint is patched to "test-token" by the autouse fixture.
        assert recording_api_auth_headers(7, "read") == {"Authorization": "Bearer test-token"}


class TestClientPreconditions:
    @pytest.mark.asyncio
    @override_settings(
        RECORDING_API_URL="http://recording-api:6738", RECORDING_API_JWT_SECRET="", INTERNAL_API_SECRET="internal"
    )
    async def test_no_signing_secret_is_a_configuration_error_not_a_401(self):
        # Without a credential the request goes out unauthenticated and comes back 401, which the
        # tolerant listing handlers flatten into "this recording has no blocks".
        with pytest.raises(RecordingApiConfigurationError):
            async with recording_api_client():
                pass

    @pytest.mark.asyncio
    @override_settings(RECORDING_API_URL="", RECORDING_API_JWT_SECRET="dev-secret", INTERNAL_API_SECRET="")
    async def test_missing_url_is_a_configuration_error(self):
        with pytest.raises(RecordingApiConfigurationError):
            async with recording_api_client():
                pass


class TestConnectionRecycling:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("recycle_every,connections", [(0, 1), (5, 2)])
    async def test_recycling_moves_block_fetches_onto_new_connections(self, recycle_every, connections):
        peers: set[int] = set()

        async def block(request: web.Request) -> web.Response:
            assert request.transport is not None
            peers.add(request.transport.get_extra_info("peername")[1])
            return web.Response(body=b"x")

        app = web.Application()
        app.router.add_get("/api/projects/{team}/recordings/{session}/block", block)
        async with TestServer(app) as server:
            with override_settings(RECORDING_API_JWT_SECRET="dev-secret"):
                async with recording_api_client(
                    1, base_url=str(server.make_url("")), recycle_connection_every=recycle_every
                ) as client:
                    for _ in range(10):
                        await client.fetch_block("key", 0, 1, "session-1", 1)

        assert len(peers) == connections


class TestBusyRetry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("busy_responses,expected", [(2, b"block"), (4, BlockFetchError)])
    async def test_busy_recording_api_is_retried(self, busy_responses, expected):
        attempts = 0

        async def block(request: web.Request) -> web.Response:
            nonlocal attempts
            attempts += 1
            if attempts <= busy_responses:
                return web.json_response({"error": "Busy"}, status=503, headers={"Retry-After": "1"})
            return web.Response(body=b"block")

        app = web.Application()
        app.router.add_get("/api/projects/{team}/recordings/{session}/block", block)
        async with TestServer(app) as server:
            with (
                override_settings(RECORDING_API_JWT_SECRET="dev-secret"),
                patch(
                    "products.session_replay.backend.recordings.recording_api_client.BUSY_RETRY_BASE_DELAY_SECONDS", 0
                ),
            ):
                async with recording_api_client(1, base_url=str(server.make_url(""))) as client:
                    if expected is BlockFetchError:
                        with pytest.raises(BlockFetchError):
                            await client.fetch_block("key", 0, 1, "session-1", 1)
                    else:
                        assert await client.fetch_block("key", 0, 1, "session-1", 1) == expected

        assert attempts == min(busy_responses + 1, BUSY_RETRIES + 1)
