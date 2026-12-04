import random
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from django.conf import settings

import aiohttp
import structlog

from products.session_replay.backend.facade.contracts import RecordingApiConfigurationError, RecordingDeletedError
from products.session_replay.backend.recordings.errors import BlockFetchError, BlockNotFoundError
from products.session_replay.backend.recordings.recording_api_jwt import (
    recording_api_auth_headers,
    recording_api_jwt_enabled,
)

logger = structlog.get_logger(__name__)

# A busy recording-api pod answers 503 when its block bytes in flight are spent, which clears as its reads finish.
BUSY_RETRIES = 3
BUSY_RETRY_BASE_DELAY_SECONDS = 0.5


async def _recording_deleted_error(response: aiohttp.ClientResponse) -> RecordingDeletedError:
    # A 410 means deleted whatever its body says, so a body that is not JSON must not hide the deletion.
    try:
        data = await response.json(content_type=None)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return RecordingDeletedError(
        "Recording has been deleted", deleted_at=data.get("deleted_at"), deleted_by=data.get("deleted_by")
    )


class RecordingApiClient:
    """
    Async client for fetching recording blocks via the Recording API.

    The Recording API handles decryption transparently - encrypted sessions are
    decrypted using KMS, while unencrypted sessions pass through unchanged.
    """

    def __init__(self, session: aiohttp.ClientSession, base_url: str, recycle_connection_every: int = 0):
        self.session = session
        self.base_url = base_url.rstrip("/")
        # Kube-proxy balances per connection, so a pooled connection stays on one pod for good unless it is closed.
        self._recycle_connection_every = recycle_connection_every
        self._block_requests = 0

    async def fetch_block(
        self, key: str, start_byte: int, end_byte: int, session_id: str, team_id: int, *, decompress: bool = False
    ) -> bytes:
        url = f"{self.base_url}/api/projects/{team_id}/recordings/{session_id}/block"
        params: dict[str, str | int] = {"key": key, "start_byte": start_byte, "end_byte": end_byte}
        if decompress:
            params["decompress"] = "true"
        headers = recording_api_auth_headers(team_id, "read")
        self._block_requests += 1
        if self._recycle_connection_every and self._block_requests % self._recycle_connection_every == 0:
            headers = {**headers, "Connection": "close"}

        try:
            for attempt in range(BUSY_RETRIES + 1):
                if attempt:
                    # Kube-proxy balances per connection, so a retry that closes its connection lets the next one reach another pod.
                    headers = {**headers, "Connection": "close"}
                    await asyncio.sleep(BUSY_RETRY_BASE_DELAY_SECONDS * attempt * (0.5 + random.random()))
                async with self.session.get(url, params=params, headers=headers) as response:
                    if response.status != 503:
                        return await self._read_block(response, session_id, team_id)
                    # Closing keeps this connection to the busy pod out of the pool the retry draws from.
                    response.close()
            raise BlockFetchError("Recording API stayed busy")
        except (RecordingDeletedError, BlockFetchError):
            raise
        except aiohttp.ClientError as e:
            logger.exception(
                "recording_api_client.fetch_block_failed",
                url=url,
                session_id=session_id,
                team_id=team_id,
                error=str(e),
                exc_info=False,
            )
            raise BlockFetchError(f"Failed to fetch block from Recording API: {str(e)}")

    @staticmethod
    async def _read_block(response: aiohttp.ClientResponse, session_id: str, team_id: int) -> bytes:
        if response.status == 404:
            raise BlockNotFoundError("Block not found")
        if response.status == 410:
            error = await _recording_deleted_error(response)
            logger.info(
                "recording_api_client.recording_deleted",
                session_id=session_id,
                team_id=team_id,
                deleted_at=error.deleted_at,
                deleted_by=error.deleted_by,
            )
            raise error
        response.raise_for_status()
        return await response.read()

    async def list_blocks(self, session_id: str, team_id: int) -> list[dict]:
        url = f"{self.base_url}/api/projects/{team_id}/recordings/{session_id}/blocks"

        try:
            async with self.session.get(url, headers=recording_api_auth_headers(team_id, "read")) as response:
                if response.status == 404:
                    return []
                if response.status == 410:
                    raise await _recording_deleted_error(response)
                response.raise_for_status()
                data = await response.json()
            return data.get("blocks", [])
        except aiohttp.ClientError as e:
            logger.exception(
                "recording_api_client.list_blocks_failed",
                url=url,
                session_id=session_id,
                team_id=team_id,
                error=str(e),
                exc_info=False,
            )
            raise

    async def delete_recordings(self, session_ids: list[str], team_id: int, deleted_by: str) -> list[str]:
        """
        Delete recordings via the Recording API.

        Returns list of session IDs that failed to delete.
        """
        url = f"{self.base_url}/api/projects/{team_id}/recordings/delete"

        try:
            async with self.session.post(
                url,
                json={"session_ids": session_ids, "deleted_by": deleted_by},
                headers=recording_api_auth_headers(team_id, "delete"),
            ) as response:
                response.raise_for_status()
                data = await response.json()
                return [r["sessionId"] for r in data if not r.get("ok")]
        except aiohttp.ClientError as e:
            logger.exception(
                "recording_api_client.delete_recordings_failed",
                url=url,
                team_id=team_id,
                session_count=len(session_ids),
                error=str(e),
                exc_info=False,
            )
            return session_ids


@asynccontextmanager
async def recording_api_client(
    connection_limit: int = 100, *, base_url: str | None = None, recycle_connection_every: int = 0
) -> AsyncIterator[RecordingApiClient]:
    """
    Async context manager for creating a RecordingApiClient instance.

    Usage:
        async with recording_api_client() as client:
            content = await client.fetch_block(key, start, end, session_id, team_id, decompress=True)
    """
    base_url = settings.RECORDING_API_URL if base_url is None else base_url
    if not base_url:
        raise RecordingApiConfigurationError("RECORDING_API_URL is not configured")

    # Every request mints a token with this secret. Check it once here, so a missing secret raises the
    # same configuration error as a missing URL. The delete-recordings activity treats both settings
    # as the same permanent fault.
    if not recording_api_jwt_enabled():
        raise RecordingApiConfigurationError("RECORDING_API_JWT_SECRET is not configured")

    timeout = aiohttp.ClientTimeout(total=30, connect=5)
    # Authorization is per-request (a team + operation scoped JWT), so no session-level auth header.
    connector = aiohttp.TCPConnector(limit=connection_limit)
    # nosemgrep: aiohttp-missing-trust-env -- internal service call to recording API
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False, connector=connector) as session:
        yield RecordingApiClient(session, base_url, recycle_connection_every)
