from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from products.session_replay.backend.facade.contracts import DeletionConfig, DeletionProgress


class RecordingsWithQueryInput(BaseModel):
    query: str
    team_id: int
    config: DeletionConfig
    query_limit: int = 100
    cursor: str | None = None
    progress: DeletionProgress | None = None


class RecordingsWithSessionIdsInput(BaseModel):
    s3_prefix: str
    total_chunks: int
    chunk_size: int
    total_session_ids: int
    team_id: int
    config: DeletionConfig
    source_filename: str | None = None
    progress: DeletionProgress | None = None


class DeleteRecordingsInput(BaseModel):
    team_id: int
    session_ids: list[str]
    deleted_by: str
    dry_run: bool = False


class DeleteRecordingsResult(BaseModel):
    deleted: list[str]
    failed_count: int = 0


class LoadRecordingsPage(BaseModel):
    session_ids: list[str]
    next_cursor: str | None = None


class DeletionCertificate(BaseModel):
    """Certificate documenting the deletion of a collection of recordings."""

    workflow_type: Literal["person", "team", "query", "session_ids"]
    workflow_id: str
    team_id: int
    started_at: datetime
    completed_at: datetime
    dry_run: bool
    reason: str = ""

    # Request metadata (varies by workflow type)
    distinct_ids: list[str] | None = None
    query: str | None = None
    source_filename: str | None = None

    # Summary statistics
    total_recordings_found: int
    total_deleted: int
    total_failed: int


class LoadChunkInput(BaseModel):
    s3_prefix: str
    chunk_index: int


class CleanupChunksInput(BaseModel):
    s3_prefix: str
    total_chunks: int


class LoadRecordingError(Exception):
    pass
