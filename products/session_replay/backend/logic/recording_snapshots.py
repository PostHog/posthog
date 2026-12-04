"""Reads a recording's blocks from recording-api for the player, and mints the tokens the player reads them with."""

import asyncio

import structlog

from products.session_replay.backend.facade.contracts import (
    RecordingBlock,
    RecordingBlockFetchError,
    RecordingDeletedError,
    ReplayBlocksToken,
)
from products.session_replay.backend.models.session_recording import SessionRecording
from products.session_replay.backend.recordings.errors import BlockFetchError
from products.session_replay.backend.recordings.recording_api_client import recording_api_client
from products.session_replay.backend.recordings.replay_blocks_jwt import (
    is_direct_blocks_enabled,
    mint_replay_blocks_token,
)
from products.session_replay.backend.recordings.replay_proxy_jwt import mint_replay_proxy_token
from products.session_replay.backend.session_recording_v2_service import list_blocks

logger = structlog.get_logger(__name__)

SNAPSHOT_BLOCK_FETCH_CONCURRENCY = 10


def list_blocks_uncached(team_id: int, session_id: str) -> list[RecordingBlock]:
    return list_blocks(SessionRecording(session_id=session_id, team_id=team_id), use_cache=False)


async def fetch_blocks(
    *,
    team_id: int,
    session_id: str,
    blocks: list[RecordingBlock],
    min_blob_key: int,
    max_blob_key: int,
    decompress: bool,
) -> list[bytes]:
    # One request can name 100 blocks, and recording-api holds each in memory while it serves it.
    concurrency = asyncio.Semaphore(SNAPSHOT_BLOCK_FETCH_CONCURRENCY)

    async with recording_api_client() as api_client:

        async def fetch_single_block(block_index: int) -> tuple[int, bytes | None]:
            try:
                block = blocks[block_index]
                async with concurrency:
                    content = await api_client.fetch_block(
                        block.key,
                        block.start_byte,
                        block.end_byte,
                        session_id,
                        team_id,
                        decompress=decompress,
                    )
                return block_index, content
            except RecordingDeletedError:
                # Let this propagate up to return a 410 response
                raise
            except BlockFetchError:
                logger.exception(
                    "fetch_block_failed",
                    recording_id=session_id,
                    team_id=team_id,
                    block_index=block_index,
                )
                return block_index, None

        tasks = [fetch_single_block(block_index) for block_index in range(min_blob_key, max_blob_key + 1)]
        results = await asyncio.gather(*tasks)

    blocks_data: list[bytes] = []
    block_errors = []

    for block_index, content in results:
        if content is None:
            block_errors.append(block_index)
        else:
            blocks_data.append(content)

    if block_errors:
        raise RecordingBlockFetchError(f"Failed to load blocks {block_errors}")

    return blocks_data


def replay_blocks_token(team_id: int, session_id: str, viewer: str) -> ReplayBlocksToken | None:
    if not is_direct_blocks_enabled(team_id):
        return None
    return mint_replay_blocks_token(team_id, session_id, viewer, "browser")


def replay_proxy_token(team_id: int) -> str | None:
    return mint_replay_proxy_token(team_id)
