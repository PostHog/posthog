import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol
from urllib import parse
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue, model_validator

from posthog.constants import UserType
from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum

if TYPE_CHECKING:
    from posthog.schema import MatchedRecordingEvent, QueryTiming, RecordingsQuery

    from posthog.hogql import ast

# Retry envelope for the Node rasterize activity (scheduled in workflow._run). Shared so the relayed
# recording-api token's TTL (rasterize.py) is derived from the same numbers and can't silently drift.
RASTERIZE_RENDER_TIMEOUT: timedelta = timedelta(minutes=30)


RASTERIZE_RENDER_MAX_ATTEMPTS: int = 2


# Envelope for the whole workflow: the render's retry budget plus room for the prep and finalize
# activities and queue wait. The exports API uses this both as the workflow's execution_timeout and
# as the age at which it reports an export stuck, so the two can't drift and start calling a render
# that is still legitimately working a failure. A tighter caller timeout silently converts the second
# render attempt into an untyped WorkflowExecutionTimeout, bypassing error-code-based failure
# classification downstream.
RASTERIZE_WORKFLOW_TIMEOUT: timedelta = RASTERIZE_RENDER_TIMEOUT * RASTERIZE_RENDER_MAX_ATTEMPTS + timedelta(minutes=15)


# execution_timeout that funds exactly one render attempt plus prep/finalize headroom, for callers
# with their own phase budget (the replay_vision sweep and evaluation). It still exceeds the render
# start-to-close, so a fast first failure leaves room to schedule a retry that fits the budget.
RASTERIZE_WORKFLOW_SINGLE_ATTEMPT_TIMEOUT: timedelta = RASTERIZE_RENDER_TIMEOUT + timedelta(minutes=10)


class RasterizationActivityInput(BaseModel, frozen=True):
    """Input sent to the Node.js rasterize-recording activity.

    Built by build_rasterization_input from the ExportedAsset's export_context.
    Field names use snake_case to match the TypeScript RasterizeRecordingInput interface.
    """

    session_id: str
    team_id: int
    # Team-scoped read token the rasterizer relays to recording-api (it cannot mint its own).
    # Defaults to "" so a workflow that recorded build_rasterization_input's result under an older
    # release (before this field existed) still deserializes on replay instead of failing validation.
    recording_api_token: str = ""
    # Renders this JSONL object instead of the team's recording. Internal callers only: build_rasterization_input
    # never reads it from export_context, which users can write through the exports API.
    source_s3_uri: str | None = None
    s3_bucket: str
    s3_key_prefix: str
    playback_speed: float = 4
    recording_fps: int = 24
    trim: float | None = None
    max_virtual_time: float | None = None
    show_metadata_footer: bool = False
    viewport_width: int | None = None
    viewport_height: int | None = None
    start_offset_s: float | None = None
    end_offset_s: float | None = None
    output_format: Literal["mp4", "webm", "gif"] = "mp4"
    skip_inactivity: bool = True
    mouse_tail: bool = True


class RasterizeRecordingInputs(BaseModel, frozen=True):
    """Input to the RasterizeRecordingWorkflow: an ExportedAsset to render, or a render with none behind it."""

    exported_asset_id: int | None = None
    # A render the caller built itself, for recordings with no ExportedAsset (the Replay Vision labeling
    # benchmark). The workflow then skips the asset steps: preparing, finalizing and recording failures.
    render_input: RasterizationActivityInput | None = None
    product: Literal["session_replay", "replay_vision", "replay_vision_benchmark"] = "session_replay"

    @model_validator(mode="after")
    def _one_render_target(self) -> "RasterizeRecordingInputs":
        if (self.exported_asset_id is None) == (self.render_input is None):
            raise ValueError("pass exactly one of exported_asset_id and render_input")
        return self


class InactivityPeriod(BaseModel, frozen=True):
    ts_from_s: float
    ts_to_s: float | None = None
    active: bool = True
    recording_ts_from_s: float | None = None
    recording_ts_to_s: float | None = None


class NavigationChange(BaseModel, frozen=True):
    video_s: float
    session_s: float
    # The recording's own window id, the same `$window_id` its analytics events carry.
    window_id: str
    # The number the footer shows for the window, `WINDOW: <n> of ...`.
    window_number: int
    url: str


class ActivityTimings(BaseModel, frozen=True):
    total_s: float = 0
    setup_s: float = 0
    capture_s: float = 0
    upload_s: float = 0


class RasterizationActivityOutput(BaseModel, frozen=True):
    """Output from the Node.js rasterize-recording activity.

    Field names match the TypeScript RasterizeRecordingOutput interface.
    """

    s3_uri: str
    video_duration_s: float
    playback_speed: float
    show_metadata_footer: bool = False
    # Rows at the bottom of each frame the footer takes; renders from before this was reported used 32.
    footer_height_px: int = 0
    truncated: bool = False
    inactivity_periods: list[InactivityPeriod] = []
    # Empty for renders from before the renderer recorded it.
    navigation: list[NavigationChange] = []
    file_size_bytes: int = 0
    timings: ActivityTimings = ActivityTimings()


# Output destination fields — excluded so bucket/prefix changes don't invalidate caches.
# recording_api_token is per-run and ephemeral, so it must never participate in the cache key.
FINGERPRINT_EXCLUDE: set[str] = {
    "team_id",
    "session_id",
    "source_s3_uri",
    "s3_bucket",
    "s3_key_prefix",
    "recording_api_token",
}


MAX_DELETE_BATCH_SIZE: int = 100


class DeletionProgress(BaseModel):
    """Accumulated state across continue-as-new executions."""

    cursor: str | None = None
    total_found: int = 0
    total_deleted: int = 0
    total_failed: int = 0
    started_at: datetime | None = None


class DeletionConfig(BaseModel):
    deleted_by: str
    dry_run: bool = False
    batch_size: Annotated[int, Field(ge=1, le=MAX_DELETE_BATCH_SIZE)] = MAX_DELETE_BATCH_SIZE
    max_deletions_per_second: float = 30
    reason: str = ""


class RecordingsWithPersonInput(BaseModel):
    distinct_ids: list[str]
    team_id: int
    config: DeletionConfig
    cursor: str | None = None
    page_size: int = 10_000
    progress: DeletionProgress | None = None


class RecordingsWithTeamInput(BaseModel):
    team_id: int
    config: DeletionConfig
    cursor: str | None = None
    page_size: int = 10_000
    progress: DeletionProgress | None = None


@frozen
class DeletionRun:
    workflow_id: str
    run_id: str
    workflow_type: str
    status: str
    started: datetime | None
    closed: datetime | None


@frozen
class DeletionRequest:
    """Who asked for a deletion, why, and under which workflow ID."""

    team_id: int
    workflow_id: str
    reason: str
    dry_run: bool
    requested_by_id: int
    requested_by_email: str


@frozen
class ReplaySummarySeed:
    """Summary metadata for a synthetic recording, written by demo and sample-data generators."""

    session_id: str
    distinct_id: str
    first_timestamp: datetime
    last_timestamp: datetime
    first_url: str | None = None
    click_count: int = 0
    keypress_count: int = 0
    mouse_activity_count: int = 0
    active_milliseconds: int = 0
    console_log_count: int = 0
    console_warn_count: int = 0
    console_error_count: int = 0
    retention_period_days: int | None = None


@frozen
class RecordingFilters:
    date_from: str = ""
    date_to: str = ""
    duration_min: int | None = None
    duration_max: int | None = None
    person_uuid: str = ""
    platform: str = ""

    def is_empty(self) -> bool:
        return (
            not any((self.date_from, self.date_to, self.person_uuid, self.platform))
            and self.duration_min is None
            and self.duration_max is None
        )

    def query(self) -> str:
        """The query string the delete-recordings-with-query workflow reads with parse_qsl."""
        params: list[tuple[str, str]] = []
        if self.date_from:
            params.append(("date_from", self.date_from))
        if self.date_to:
            params.append(("date_to", self.date_to))
        if self.person_uuid:
            params.append(("person_uuid", self.person_uuid))
        properties: list[dict[str, Any]] = []
        if self.duration_min is not None:
            properties.append({"type": "recording", "key": "duration", "operator": "gt", "value": self.duration_min})
        if self.duration_max is not None:
            properties.append({"type": "recording", "key": "duration", "operator": "lt", "value": self.duration_max})
        if self.platform:
            properties.append(
                {"type": "recording", "key": "snapshot_source", "operator": "exact", "value": [self.platform]}
            )
        if properties:
            params.append(("having_predicates", json.dumps(properties)))
        # urlencode escapes "+" and "&", so a date such as 2024-01-01T00:00:00+00:00 reaches the workflow unchanged.
        return parse.urlencode(params)


@frozen
class BumpStuckCounterInput:
    team_id: int
    session_id: str
    # A run whose final failure was a killed worker (heartbeat / start-to-close timeout) quarantines
    # at once: it already took a pod down, and by the next envelope it will take another.
    killed_worker: bool = False


class FinalizeRasterizationInput(BaseModel, frozen=True):
    exported_asset_id: int
    result: RasterizationActivityOutput
    render_fingerprint: str


class RecordRasterizationFailureInput(BaseModel, frozen=True):
    """The renderer's own error code and message, resolved in the workflow before the activity runs.

    The code is the rasterizer's `RasterizationErrorCode`, which Temporal carries as the failure
    type. Without persisting it the reason lives only in workflow history, where neither the user nor
    a failure-rate breakdown can reach it.
    """

    exported_asset_id: int
    error_code: str
    error_message: str


class BuildRasterizationResult(BaseModel, frozen=True):
    activity_input: RasterizationActivityInput | None = None
    cached_output: RasterizationActivityOutput | None = None
    render_fingerprint: str

    @model_validator(mode="after")
    def _exactly_one(self) -> "BuildRasterizationResult":
        if (self.activity_input is None) == (self.cached_output is None):
            raise ValueError("Exactly one of activity_input/cached_output must be set")
        return self


@frozen(kw_only=False, slots=False)
class RecordingBlock:
    key: str
    start_byte: int
    end_byte: int
    start_timestamp: str
    end_timestamp: str
    # recording-api's opaque name for the block, which the player can fetch directly. None for a recording from
    # before encryption.
    ref: str | None = None


VALID_RETENTION_PERIODS: list[str] = ["30d", "90d", "6m", "1y", "5y"]

PLAYLIST_COUNT_REDIS_PREFIX: str = "@posthog/replay/playlist_filters_match_count/"

# Event columns a session batch query reads by default, and the extra ones session summaries need.
DEFAULT_EVENT_FIELDS: list[str] = [
    "event",
    "timestamp",
    "elements_chain_href",
    "elements_chain_texts",
    "elements_chain_elements",
    "properties.$window_id",
    "properties.$current_url",
    "properties.$event_type",
]
EXTRA_SUMMARY_EVENT_FIELDS: list[str] = [
    "elements_chain_ids",
    "elements_chain",
    "properties.$exception_types",
    "properties.$exception_sources",
    "properties.$exception_values",
    "properties.$exception_fingerprint_record",
    "properties.$exception_functions",
    "uuid",
]
DEFAULT_TOTAL_EVENTS_PER_QUERY: int = 10000
MAX_TOTAL_EVENTS_PER_QUERY: int = 50000


@frozen
class RecordingsSystemStatus:
    count: int
    events: str
    size: int


@frozen
class SavedFilterViews:
    team_id: int
    name: str | None
    short_id: str
    view_count: int


class RecordingApiConfigurationError(RuntimeError):
    """The caller cannot reach recording-api because a setting is missing. Retries cannot fix it, so
    callers that tolerate a failed call must still let this one through."""


class RecordingDeletedError(Exception):
    """Raised when attempting to access a recording that has been deleted."""

    def __init__(self, message: str, deleted_at: int | None = None, deleted_by: str | None = None) -> None:
        super().__init__(message)
        self.deleted_at = deleted_at
        self.deleted_by = deleted_by


@frozen
class ExternalReferenceIntegration:
    id: int
    kind: str
    display_name: str


@frozen
class ExternalReference:
    """An issue in an external tracker that links to a recording."""

    id: UUID
    # None when the integration was removed or is no longer one of the issue tracker kinds.
    integration: ExternalReferenceIntegration | None
    external_url: str
    title: str
    issue_id: str
    metadata: dict[str, str]


class ExternalReferenceRejectedError(Exception):
    """The issue could not be created; the message is safe to show to the user."""


class PlaylistType(LabeledStrEnum):
    COLLECTION = "collection", "Collection"
    FILTERS = "filters", "Filters"


@frozen
class PlaylistUser:
    """The user fields a playlist response shows for its creator and last editor."""

    id: int
    uuid: UUID
    distinct_id: str | None
    type: UserType
    first_name: str
    last_name: str
    email: str
    is_email_verified: bool | None
    hedgehog_config: dict[str, JsonValue] | None
    role_at_organization: str | None


@frozen
class Playlist:
    id: int
    # None for a built-in collection, which belongs to no project.
    team_id: int | None
    short_id: str
    name: str | None
    derived_name: str | None
    description: str
    pinned: bool
    deleted: bool
    filters: JsonValue
    type: PlaylistType | None
    created_at: datetime | None
    created_by_id: int | None
    created_by: PlaylistUser | None
    last_modified_at: datetime | None
    last_modified_by: PlaylistUser | None
    # Built-in collections have no row: their contents are derived per request, and they cannot be changed.
    is_synthetic: bool


@frozen
class PlaylistWithCounts(Playlist):
    # Keyed "collection" and "saved_filters"; a count that could not be read stays None.
    recordings_counts: dict[str, dict[str, int | bool | None]]


@frozen
class PlaylistListFilters:
    """The list's query params. Each narrows the rows and the built-in collections the way the API documents."""

    order: str | None = None
    # Only playlists the viewer created.
    created_by_viewer: bool = False
    created_by: int | None = None
    type: str | None = None
    # "synthetic" keeps only built-in collections, "custom" only saved rows.
    collection_type: str | None = None
    pinned: bool = False
    date_from: str | None = None
    date_to: str | None = None
    search: str | None = None
    session_recording_id: str | None = None


@frozen
class PlaylistWrite:
    """A create or update. Only the fields in `fields_set` are written."""

    fields_set: frozenset[str]
    name: str | None = None
    derived_name: str | None = None
    description: str = ""
    pinned: bool = False
    deleted: bool = False
    filters: JsonValue = None
    type: PlaylistType | None = None
    create_in_folder: str | None = None


@frozen
class PlaylistFileSystemEntry:
    """The playlist's file system entry, which the recent views log keys on."""

    base_folder: str
    type: str
    ref: str
    name: str
    href: str
    meta: dict[str, JsonValue]
    should_delete: bool
    surface: str


class PlaylistNotFoundError(LookupError):
    """No playlist of the team has this short id."""


class PlaylistWriteRejectedError(ValueError):
    """The write breaks a playlist rule; the message is safe to show to the user."""


class MatchingEventsQueryRejectedError(ValueError):
    """The query cannot be matched against one session; the message is safe to show to the user."""


@frozen
class RecordingPerson:
    """The person a recording belongs to, with the fields the recordings API shows."""

    id: int
    uuid: UUID
    distinct_ids: list[str]
    properties: dict[str, JsonValue]
    created_at: datetime
    last_seen_at: datetime | None


@frozen
class Recording:
    """A recording as the recordings API shows it: its Postgres row, or a fresh one when it has none yet,
    with whatever ClickHouse metadata, viewers and person the caller loaded."""

    # A recording with no row gets a fresh id, which no access rule or share names.
    id: UUID
    session_id: str
    team_id: int
    distinct_id: str | None = None
    duration: int | None = None
    active_seconds: int | None = None
    inactive_seconds: int | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    click_count: int | None = None
    keypress_count: int | None = None
    mouse_activity_count: int | None = None
    console_log_count: int | None = None
    console_warn_count: int | None = None
    console_error_count: int | None = None
    start_url: str | None = None
    retention_period_days: int | None = None
    expiry_time: datetime | None = None
    recording_ttl: int | None = None
    snapshot_source: str | None = "web"
    snapshot_library: str | None = None
    ongoing: bool | None = None
    activity_score: float | None = None
    total_size: int | None = None
    event_count: int | None = None
    viewed: bool = False
    # None when nobody loaded the other viewers, which the API shows as null rather than an empty list.
    viewers: list[str] | None = None
    # None when the person was not loaded or has no row; the API then shows a placeholder for the distinct id.
    person: RecordingPerson | None = None
    # False when the recording was asked for by id and is listed although it does not match the filters.
    matches_filters: bool = True


@frozen
class RecordingsPage:
    recordings: list[Recording]
    has_next: bool
    # Absent when the query does not page by cursor, or there is no next page.
    next_cursor: str | None
    timings_header: str


@frozen
class RecordingViewers:
    viewed: bool
    other_viewers: list[str] | None


@frozen
class ResolvedRecordingsQuery:
    # Quoted: the generated query schema is too heavy to import with the contracts.
    query: "RecordingsQuery"
    # The query the player highlights matching events with, None when it holds no event filter to match.
    matching_events_query: dict[str, JsonValue] | None


@frozen
class MatchedEvents:
    # Quoted: the generated query schema is too heavy to import with the contracts.
    events: "list[MatchedRecordingEvent]"
    timings: "list[QueryTiming] | None"


# Ingestion caps each console argument at 2999 characters, but a call with many arguments joins them all.
# Marks a stored recordings list that names people by email, so reading it back by id rechecks email access.
REPLAY_EMAILS_QUERY_STATUS_LABEL = "replay-emails"
REPLAY_RECORDINGS_QUERY_STATUS_LABEL = "replay-recordings"
REPLAY_COLLECTION_QUERY_STATUS_LABEL_PREFIX = "replay-collection:"
REPLAY_SAVED_FILTER_QUERY_STATUS_LABEL_PREFIX = "replay-saved-filter:"
REPLAY_EXPERIMENT_QUERY_STATUS_LABEL_PREFIX = "replay-experiment:"

MAX_CONSOLE_MESSAGE_LENGTH = 3000
MAX_CONSOLE_LOGS_PAGE_SIZE = 500


class ConsoleLogLevel(LabeledStrEnum):
    INFO = "info", "Info"
    WARN = "warn", "Warn"
    ERROR = "error", "Error"


@frozen
class ConsoleLogEntry:
    timestamp: datetime
    level: str
    message: str
    truncated: bool


@frozen
class ConsoleLogsPage:
    results: list[ConsoleLogEntry]
    has_more: bool
    logs_expired: bool


@frozen
class ReplayBlocksToken:
    token: str
    expires_at: datetime


class RecordingBlockFetchError(Exception):
    """At least one of the requested blocks could not be read from recording-api."""


class RegexSuggestionError(Exception):
    """No regex could be suggested; the message is safe to show to the user."""


@frozen
class ReplayMetadata:
    """A recording's time range, owner and activity counts, from session_replay_events."""

    start_time: datetime
    end_time: datetime
    duration: int
    distinct_id: str | None = None
    active_seconds: float | None = None
    click_count: int | None = None
    keypress_count: int | None = None
    mouse_activity_count: int | None = None
    console_error_count: int | None = None
    first_url: str | None = None
    snapshot_source: Literal["web", "mobile"] | None = None


@frozen
class SessionEventsPage:
    """One page of a recording's analytics events."""

    columns: list | None
    rows: list | None
    has_more: bool


@frozen
class SessionRecordingQueryResult:
    results: list
    has_more_recording: bool
    timings: "list[QueryTiming] | None" = None
    next_cursor: str | None = None


GROUP_KEY_RESOLUTION_QUERY_TYPE = "GroupKeyResolutionQuery"

# The group key queries run before the listing query, so all of one listing's lookups share this much time.
GROUP_KEY_RESOLUTION_MAX_SECONDS = 5


class RecordingsListing(Protocol):
    """A recordings listing query built from a `RecordingsQuery`, to run or to compose into a larger query."""

    # Whether any events subquery read a storage-level sample, so counts from it are estimates.
    events_subqueries_sampled: bool

    def run(self) -> SessionRecordingQueryResult: ...

    def get_query(self) -> "ast.SelectQuery": ...

    def excluded_sessions_queries(self, session_ids: list[str]) -> "list[ast.SelectQuery]": ...

    def matches_on_events(self) -> bool: ...


class RecordingBlockReader(Protocol):
    """Reads recording blocks from recording-api over one connection pool."""

    async def fetch_block(
        self, key: str, start_byte: int, end_byte: int, session_id: str, team_id: int, *, decompress: bool = False
    ) -> bytes: ...
