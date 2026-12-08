from collections.abc import Collection, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import TYPE_CHECKING, Literal, cast

from pydantic import JsonValue

from posthog.schema import ActionsNode, DataWarehouseNode, EventsNode, RecordingsQuery

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.models.team import Team
from posthog.models.user import User
from posthog.paging import Page, PageRequest

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.authorization.backend.facade.contracts import ObjectIds, Subject
from products.session_replay.backend import data_retention
from products.session_replay.backend.facade.contracts import (
    GROUP_KEY_RESOLUTION_MAX_SECONDS,
    BumpStuckCounterInput,
    ConsoleLogsPage,
    ExternalReference,
    MatchedEvents,
    Playlist,
    PlaylistFileSystemEntry,
    PlaylistListFilters,
    PlaylistWithCounts,
    PlaylistWrite,
    RateLimitedRequest,
    RateLimitedView,
    Recording,
    RecordingBlock,
    RecordingBlockReader,
    RecordingsListing,
    RecordingsPage,
    RecordingsSystemStatus,
    RecordingViewers,
    ReplayBlocksToken,
    ReplayMetadata,
    ReplaySummarySeed,
    SavedFilterViews,
    SessionEventsPage,
)
from products.session_replay.backend.logic import external_references, playlists, recordings, replay_summaries
from products.session_replay.backend.recording_deletion_form import (
    RECENT_RUNS,
    describe_query,
    normalize_date_filter,
    session_ids_from_csv,
)
from products.session_replay.backend.recordings.replay_proxy_jwt import mint_replay_proxy_token
from products.session_replay.backend.temporal.rasterize_recording.activities import stuck_counter
from products.session_replay.backend.temporal.rasterize_recording.render_input import rasterization_input_from_context
from products.session_replay.backend.temporal.rasterize_recording.storage_keys import content_location_from_s3_uri

if TYPE_CHECKING:
    from posthog.hogql import ast

    from posthog.models.organization import ProductFeature

    from products.session_replay.backend.models.metadata import RecordingMetadata

from products.session_replay.backend.temporal.rasterize_recording.types import (
    compute_params_fingerprint,
    navigation_from_export_context,
)

__all__ = [
    "RECENT_RUNS",
    "batch_session_exists",
    "bump_stuck_counter",
    "collection_session_ids",
    "commented_session_ids",
    "compute_params_fingerprint",
    "console_logs",
    "content_location_from_s3_uri",
    "create_default_playlists",
    "delete_recordings",
    "describe_query",
    "ensure_recording",
    "fetch_recording_blocks",
    "get_recording",
    "latest_session_event_properties",
    "list_recording_blocks",
    "list_recording_blocks_uncached",
    "list_recordings",
    "list_recordings_payload",
    "listing_rate_limit_error",
    "mark_recordings_viewed",
    "matching_events",
    "navigation_from_export_context",
    "normalize_date_filter",
    "parse_feature_to_entitlement",
    "parse_recordings_query",
    "rasterization_input_from_context",
    "read_stuck_session_ids",
    "recording_access_ref",
    "recording_access_satisfied",
    "recording_block_reader",
    "recording_exists",
    "recording_status_month_to_date",
    "recording_viewer_access",
    "recording_detail",
    "recording_events_page",
    "recording_filter_entities",
    "recording_metadata",
    "recording_viewers",
    "recording_with_metadata",
    "recordings_listing",
    "recordings_metadata",
    "recordings_query_from_filters",
    "recordings_query_from_params",
    "recordings_query_has_event_filters",
    "recordings_viewed_count",
    "replay_blocks_token",
    "replay_proxy_token",
    "retention_period_in_days",
    "retention_violates_entitlement",
    "saved_filter_recordings_query",
    "saved_filter_view_counts",
    "session_id_lower_bound",
    "session_ids_from_csv",
    "shared_recording_data",
    "soon_to_expire_session_counts",
    "store_pinned_recording_metadata",
    "suggest_regex",
    "unmark_recordings_viewed",
    "validate_retention_period",
]


async def bump_stuck_counter(inputs: BumpStuckCounterInput) -> None:
    """Count one more failed render envelope against a session, so repeat offenders are quarantined."""
    await stuck_counter.bump_stuck_counter(inputs)


def read_stuck_session_ids(team_id: int, session_ids: list[str]) -> set[str]:
    """The sessions among `session_ids` that the rasterizer has quarantined."""
    return stuck_counter.read_stuck_session_ids(team_id, session_ids)


def recording_viewer_access(team_id: int, session_ids: Collection[str], subject: Subject | None) -> dict[str, bool]:
    """Object-level viewer access per session with a recording row. Sessions without one are left out.

    `subject=None` means the principal of the current request.
    """
    return recordings.recording_viewer_access(team_id, session_ids, subject)


def recording_access_ref(team_id: int, session_id: str) -> ObjectAccessRef | None:
    return recordings.recording_access_ref(team_id, session_id)


async def list_recording_blocks(team_id: int, session_id: str) -> list[RecordingBlock]:
    """The recording's blocks; listing keys off the session and team only, so no row is needed."""
    return await recordings.list_recording_blocks(team_id, session_id)


def create_default_playlists(team_id: int) -> None:
    """Create the saved filters every new project starts with."""
    recordings.create_default_playlists(team_id)


def store_pinned_recording_metadata(team: Team, session_ids: list[str]) -> None:
    """Store start_time and retention on pinned recordings so collection counts drop them once they expire."""
    recordings.store_pinned_recording_metadata(team, session_ids)


def saved_filter_recordings_query(team: Team, short_id: str, user: User | None) -> RecordingsQuery | None:
    """The recordings query a saved filter holds, or None when the user can't view it."""
    return recordings.saved_filter_recordings_query(team, short_id, user)


def collection_session_ids(team: Team, short_id: str, user: User | None, *, limit: int) -> list[str] | None:
    """The newest pinned session ids of a collection, or None when the user can't view it."""
    return recordings.collection_session_ids(team, short_id, user, limit=limit)


def validate_retention_period(retention_period: str | None) -> bool:
    return data_retention.validate_retention_period(retention_period)


def parse_feature_to_entitlement(retention_feature: Mapping[str, object] | None) -> str | None:
    """The longest retention period the organization's plan allows, or None when the plan grants none."""
    return data_retention.parse_feature_to_entitlement(cast("ProductFeature | None", retention_feature))


def retention_violates_entitlement(current_retention: str, highest_retention_entitlement: str) -> bool:
    return data_retention.retention_violates_entitlement(current_retention, highest_retention_entitlement)


def recordings_viewed_count(team_id: int) -> int:
    return recordings.recordings_viewed_count(team_id)


def saved_filter_view_counts(
    period_start: datetime, period_end: datetime, *, team_id_start: int | None = None, team_id_end: int | None = None
) -> list[SavedFilterViews]:
    """Each named saved filter with its views in (period_start, period_end], most viewed first."""
    return recordings.saved_filter_view_counts(
        period_start, period_end, team_id_start=team_id_start, team_id_end=team_id_end
    )


def soon_to_expire_session_counts(*, team_id_start: int, team_id_end: int, ttl_threshold: int) -> dict[int, int]:
    """Sessions that expire within ttl_threshold days, per team in [team_id_start, team_id_end). Teams with none are absent."""
    from products.session_replay.backend.queries import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        session_replay_events,
    )

    return session_replay_events.soon_to_expire_session_counts(
        team_id_start=team_id_start, team_id_end=team_id_end, ttl_threshold=ttl_threshold
    )


def recording_status_month_to_date() -> RecordingsSystemStatus:
    from products.session_replay.backend.system_status_queries import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        get_recording_status_month_to_date,
    )

    return get_recording_status_month_to_date()


def batch_session_exists(team: Team, session_ids: list[str]) -> dict[str, bool]:
    """Whether each session has a recording in ClickHouse."""
    from products.session_replay.backend.queries.session_replay_events import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        SessionReplayEvents,
    )

    return SessionReplayEvents().batch_exists(session_ids, team)


def session_id_lower_bound(session_id: str) -> datetime | None:
    """The earliest a UUIDv7 session can have started, from the time its id carries; None for other ids."""
    from products.session_replay.backend.queries.session_replay_events import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        uuidv7_session_lower_bound,
    )

    return uuidv7_session_lower_bound(session_id)


def retention_period_in_days(retention_period: str | None) -> int:
    return data_retention.retention_period_in_days(retention_period)


def recordings_query_from_filters(filters: dict[str, JsonValue]) -> RecordingsQuery:
    """The recordings query that universal recording filters describe."""
    from products.session_replay.backend.playlist_filters import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        convert_filters_to_recordings_query,
    )

    return convert_filters_to_recordings_query(filters)


def recordings_query_from_params(params: Mapping[str, JsonValue]) -> RecordingsQuery:
    from products.session_replay.backend.utils import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        filter_from_params_to_query,
    )

    return filter_from_params_to_query(dict(params))


def recordings_query_has_event_filters(query: RecordingsQuery) -> bool:
    from products.session_replay.backend.utils import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        recordings_query_has_event_filters as has_event_filters,
    )

    return has_event_filters(query)


def ensure_recording(team_id: int, session_id: str) -> None:
    """Persist the recording's row if it has none yet, so a share or export can link to it."""
    recordings.ensure_recording(team_id, session_id)


def recording_access_satisfied(
    team_id: int, session_id: str, subject: Subject | None, required_level: Literal["viewer", "editor"]
) -> bool:
    """Whether the subject may view or edit the recording.

    A recording with no row yet has no object-level rules, so the project's recording access decides.
    `subject=None` means the principal of the current request.
    """
    return recordings.recording_access_satisfied(team_id, session_id, subject, required_level)


def shared_recording_data(
    team_id: int, session_id: str, *, serializer_context: Mapping[str, object], create_missing: bool
) -> dict[str, JsonValue] | None:
    """The recording as the shared and exported player reads it, or None when it has no row and none is created."""
    return recordings.shared_recording_data(
        team_id, session_id, serializer_context=serializer_context, create_missing=create_missing
    )


def list_recordings_payload(*, team: Team, user: User | None, query: RecordingsQuery) -> dict[str, JsonValue]:
    """The recordings list endpoint's response body for a query."""
    return recordings.list_recordings_payload(team=team, user=user, query=query)


def listing_rate_limit_error(request: RateLimitedRequest, view: RateLimitedView) -> str | None:
    """Why the recordings list rate limits refuse this request, or None when they let it through and count it."""
    from products.session_replay.backend.presentation import (  # noqa: PLC0415 -- other products must not import replay presentation, and the facade must not load DRF on import
        rate_limits,
    )

    return rate_limits.get_replay_listing_throttle_error(request, view)


def list_external_references(*, team_id: int, session_id: str) -> list[ExternalReference]:
    """The issues linked to a recording, oldest first."""
    return external_references.list_external_references(team_id=team_id, session_id=session_id)


def create_external_reference(
    *, team_id: int, session_id: str, integration_id: int, config: Mapping[str, JsonValue]
) -> ExternalReference:
    """Create an issue in the integration's tracker that links to the recording, and remember the link.

    Raises `ExternalReferenceRejectedError` when the integration is not an issue tracker of this team
    or the tracker refuses the issue.
    """
    return external_references.create_external_reference(
        team_id=team_id, session_id=session_id, integration_id=integration_id, config=config
    )


def list_playlists(
    *,
    team: Team,
    user: User,
    filters: PlaylistListFilters,
    access: ObjectIds | None,
    page: PageRequest,
) -> Page[PlaylistWithCounts]:
    """One page of the team's playlists merged with the built-in collections, in the requested order.

    `access` lists the saved playlists the viewer may see; None lists them all.
    """
    return playlists.list_playlists(team=team, user=user, filters=filters, access=access, page=page)


def get_playlist(*, team_id: int, short_id: str, include_deleted: bool = False) -> Playlist:
    """A saved playlist or a built-in collection. Raises `PlaylistNotFoundError`."""
    return playlists.get_playlist(team_id=team_id, short_id=short_id, include_deleted=include_deleted)


def playlist_with_counts(*, team: Team, user: User, playlist: Playlist) -> PlaylistWithCounts:
    """The playlist with how many recordings it holds and how many of them the user watched."""
    return playlists.playlist_with_counts(team=team, user=user, playlist=playlist)


def create_playlist(*, team: Team, user: User, was_impersonated: bool, write: PlaylistWrite) -> PlaylistWithCounts:
    """Create a playlist and log the activity. Raises `PlaylistWriteRejectedError`."""
    return playlists.create_playlist(team=team, user=user, was_impersonated=was_impersonated, write=write)


def update_playlist(
    *, team: Team, user: User, was_impersonated: bool, playlist: Playlist, write: PlaylistWrite
) -> PlaylistWithCounts:
    """Update a saved playlist, soft-deleted ones included, and log the changes. Raises `PlaylistWriteRejectedError`."""
    return playlists.update_playlist(
        team=team, user=user, was_impersonated=was_impersonated, playlist=playlist, write=write
    )


def playlist_recordings(
    *, team: Team, user: User, playlist: Playlist, params: Mapping[str, str], limit: int, offset: int
) -> RecordingsPage:
    """One page of a playlist's recordings; a saved filter view also applies the recordings list `params`."""
    return playlists.playlist_recordings(
        team=team, user=user, playlist=playlist, params=params, limit=limit, offset=offset
    )


def add_recording_to_playlist(*, team_id: int, playlist: Playlist, session_id: str) -> None:
    """Pin a recording to a saved playlist the caller read for this team."""
    playlists.add_recording(team_id=team_id, playlist=playlist, session_id=session_id)


def remove_recording_from_playlist(*, team_id: int, playlist: Playlist, session_id: str) -> None:
    """Unpin a recording from a saved playlist the caller read for this team."""
    playlists.remove_recording(team_id=team_id, playlist=playlist, session_id=session_id)


def add_recordings_to_playlist(*, team_id: int, playlist: Playlist, session_ids: list[str]) -> int:
    """Pin recordings to a saved playlist, skipping any that fail. Returns how many were newly pinned."""
    return playlists.add_recordings(team_id=team_id, playlist=playlist, session_ids=session_ids)


def remove_recordings_from_playlist(*, team_id: int, playlist: Playlist, session_ids: list[str]) -> int:
    """Unpin recordings from a saved playlist. Returns how many were pinned before."""
    return playlists.remove_recordings(team_id=team_id, playlist=playlist, session_ids=session_ids)


def mark_playlist_viewed(
    *, team_id: int, user_id: int, playlist: Playlist, viewed_at: datetime
) -> PlaylistFileSystemEntry:
    """Record that the user opened the playlist. Returns its file system entry for the recent views log."""
    return playlists.mark_playlist_viewed(team_id=team_id, user_id=user_id, playlist=playlist, viewed_at=viewed_at)


def get_recording(*, team: Team, session_id: str) -> Recording:
    """The recording's row, or a fresh one when it has none yet. Nothing is read from ClickHouse."""
    return recordings.get_recording(team, session_id)


def recording_with_metadata(*, team: Team, recording: Recording) -> Recording | None:
    """The recording with its ClickHouse metadata, or None when ClickHouse has none."""
    return recordings.recording_with_metadata(team, recording)


def recording_detail(*, team: Team, user: User | None, recording: Recording) -> Recording | None:
    """The recording with its ClickHouse metadata and person, and with whether `user` and other members viewed it
    when a user is given. None when ClickHouse has no metadata."""
    return recordings.recording_detail(team, user, recording)


def recording_viewers(*, team: Team, user: User, session_id: str) -> RecordingViewers:
    return recordings.recording_viewers(team, user, session_id)


def mark_recordings_viewed(*, team: Team, user: User, session_ids: list[str], bulk_viewed: bool) -> int:
    """Returns how many of the recordings the user had not viewed before."""
    return recordings.mark_recordings_viewed(team, user, session_ids, bulk_viewed=bulk_viewed)


def unmark_recordings_viewed(*, team: Team, user: User, session_ids: list[str]) -> int:
    """Returns how many of the recordings the user had viewed."""
    return recordings.unmark_recordings_viewed(team, user, session_ids)


def list_recordings(
    *,
    team: Team,
    user: User | None,
    query: RecordingsQuery,
    allow_event_property_expansion: bool = False,
    bypass_date_window_for_session_ids: bool = False,
    allow_combined_event_filters: bool = False,
) -> RecordingsPage:
    """One page of the recordings that match the query, with their viewers and persons."""
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        recording_listing,
    )

    return recording_listing.list_recordings(
        query,
        user,
        team,
        allow_event_property_expansion=allow_event_property_expansion,
        bypass_date_window_for_session_ids=bypass_date_window_for_session_ids,
        allow_combined_event_filters=allow_combined_event_filters,
    )


def commented_session_ids(*, team: Team, query: RecordingsQuery) -> list[str] | None:
    """The query's session ids narrowed to sessions with a comment that matches its comment filter.

    None leaves the session ids unrestricted; an empty list matches no session.
    """
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        recording_listing,
    )

    return recording_listing.commented_session_ids(team, query)


def parse_recordings_query(params: Mapping[str, JsonValue]) -> RecordingsQuery:
    """The recordings query that query params describe, each value parsed as JSON where it parses.

    Raises pydantic's ValidationError for params that describe no query.
    """
    from products.session_replay.backend.utils import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        query_as_params_to_dict,
    )

    return RecordingsQuery.model_validate(query_as_params_to_dict(dict(params)))


def matching_events(*, team: Team, query: RecordingsQuery) -> MatchedEvents:
    """The events in the query's one session that match its event filters.

    Raises ClickHouseAtCapacity when ClickHouse fails in a way a retry can fix.
    """
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        matching_events as matching,
    )

    return matching.matching_events(team, query)


def recordings_listing(
    *,
    team: Team,
    query: RecordingsQuery,
    user: User | None = None,
    extra_having_predicates: "list[ast.Expr] | None" = None,
    session_ids_to_exclude: list[str] | None = None,
    skip_negative_blocklists: bool = False,
    max_execution_time: int | None = None,
    throw_on_timeout: bool = False,
    events_sample_factor: float | None = None,
    events_timestamp_floor: datetime | None = None,
    resolve_group_properties: ClickHouseUser | None = None,
    group_key_resolution_seconds: int = GROUP_KEY_RESOLUTION_MAX_SECONDS,
    project_exposure_variant: bool = False,
    now: datetime | None = None,
) -> RecordingsListing:
    """The recordings listing query for these filters, built but not run.

    The options are the listing query's own: see `SessionRecordingListFromQuery` for what each one changes.
    """
    from products.session_replay.backend.queries.session_recording_list_from_query import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        SessionRecordingListFromQuery,
    )

    return SessionRecordingListFromQuery(
        team=team,
        query=query,
        user=user,
        extra_having_predicates=extra_having_predicates,
        session_ids_to_exclude=session_ids_to_exclude,
        skip_negative_blocklists=skip_negative_blocklists,
        max_execution_time=max_execution_time,
        throw_on_timeout=throw_on_timeout,
        events_sample_factor=events_sample_factor,
        events_timestamp_floor=events_timestamp_floor,
        resolve_group_properties=resolve_group_properties,
        group_key_resolution_seconds=group_key_resolution_seconds,
        project_exposure_variant=project_exposure_variant,
        now=now,
    )


def recording_filter_entities(
    *, team: Team, query: RecordingsQuery
) -> list[EventsNode | ActionsNode | DataWarehouseNode]:
    """Every event, action and data warehouse entity the query filters on, negated ones included.

    Raises DRF's ValidationError, TypeError or ValueError for an entity that can't be built.
    """
    from products.session_replay.backend.queries.sub_queries.events_subquery import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        ReplayFiltersEventsSubQuery,
    )

    builder = ReplayFiltersEventsSubQuery(team, query)
    return [*builder.entities, *builder.negated_entities]


def recording_metadata(
    *, team: Team, session_id: str, ch_user: ClickHouseUser = ClickHouseUser.DEFAULT
) -> ReplayMetadata | None:
    """The recording's metadata from session_replay_events, or None when it has none."""
    from products.session_replay.backend.queries.session_replay_events import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        SessionReplayEvents,
    )

    metadata = SessionReplayEvents().get_metadata(session_id=session_id, team=team, ch_user=ch_user)
    return _replay_metadata(metadata)


def recordings_metadata(
    *, team: Team, session_ids: list[str], recordings_min_timestamp: datetime | None = None
) -> dict[str, ReplayMetadata | None]:
    """Each recording's metadata, None for a session id without any."""
    from products.session_replay.backend.queries.session_replay_events import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        SessionReplayEvents,
    )

    by_session_id = SessionReplayEvents().get_group_metadata(
        session_ids, team, recordings_min_timestamp=recordings_min_timestamp
    )
    return {session_id: _replay_metadata(metadata) for session_id, metadata in by_session_id.items()}


def recording_events_page(
    *,
    team: Team,
    session_id: str,
    metadata: ReplayMetadata,
    events_to_ignore: list[str] | None = None,
    extra_fields: list[str] | None = None,
    limit: int | None = None,
    page: int = 0,
    ch_user: ClickHouseUser = ClickHouseUser.DEFAULT,
) -> SessionEventsPage:
    """One page of the analytics events inside the recording's time range."""
    from products.session_replay.backend.queries.session_replay_events import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        SessionReplayEvents,
    )

    return SessionReplayEvents().get_events(
        session_id=session_id,
        team=team,
        start_time=metadata.start_time,
        end_time=metadata.end_time,
        events_to_ignore=events_to_ignore,
        extra_fields=extra_fields,
        limit=limit,
        page=page,
        ch_user=ch_user,
    )


def _replay_metadata(metadata: "RecordingMetadata | None") -> ReplayMetadata | None:
    if metadata is None:
        return None
    return ReplayMetadata(
        start_time=metadata["start_time"],
        end_time=metadata["end_time"],
        duration=metadata["duration"],
        distinct_id=metadata.get("distinct_id"),
        active_seconds=metadata.get("active_seconds"),
        click_count=metadata.get("click_count"),
        keypress_count=metadata.get("keypress_count"),
        mouse_activity_count=metadata.get("mouse_activity_count"),
        console_error_count=metadata.get("console_error_count"),
        first_url=metadata.get("first_url"),
        snapshot_source=metadata.get("snapshot_source"),
    )


def recording_block_reader() -> AbstractAsyncContextManager[RecordingBlockReader]:
    """A reader for recording blocks, for callers that fetch many blocks and handle each failure themselves.

    Raises RecordingApiConfigurationError on entry when recording-api is not configured.
    """
    from products.session_replay.backend.recordings.recording_api_client import (  # noqa: PLC0415 -- keeps the recording-api client off the facade import path
        recording_api_client,
    )

    return recording_api_client()


def latest_session_event_properties(*, team: Team, user: User | None, session_id: str) -> dict[str, JsonValue] | None:
    """The recording-diagnostic properties of the session's latest event, or None when it has no event."""
    from products.session_replay.backend.queries.session_replay_events import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        get_latest_session_event_properties,
    )

    return get_latest_session_event_properties(session_id, team, user)


def console_logs(
    *,
    team: Team,
    user: User | None,
    session_id: str,
    recording_start: datetime,
    recording_end: datetime,
    now: datetime,
    level: str | None,
    after: datetime | None,
    before: datetime | None,
    limit: int,
    offset: int,
) -> ConsoleLogsPage:
    """One page of the browser console messages logged during the recording, oldest first."""
    from products.session_replay.backend.queries.console_logs import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        get_console_logs,
    )

    return get_console_logs(
        team=team,
        user=user,
        session_id=session_id,
        recording_start=recording_start,
        recording_end=recording_end,
        now=now,
        level=level,
        after=after,
        before=before,
        limit=limit,
        offset=offset,
    )


def recording_exists(*, team: Team, session_id: str) -> bool:
    """Whether ClickHouse has the recording."""
    from products.session_replay.backend.queries.session_replay_events import (  # noqa: PLC0415 -- keeps ClickHouse queries off the facade import path
        SessionReplayEvents,
    )

    return SessionReplayEvents().exists(session_id=session_id, team=team)


def list_recording_blocks_uncached(*, team_id: int, session_id: str) -> list[RecordingBlock]:
    """The recording's blocks, read past the listing cache so a recording deleted a moment ago fails here.

    Raises RecordingDeletedError for a deleted recording.
    """
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps the recording-api client off the facade import path
        recording_snapshots,
    )

    return recording_snapshots.list_blocks_uncached(team_id, session_id)


async def fetch_recording_blocks(
    *,
    team_id: int,
    session_id: str,
    blocks: list[RecordingBlock],
    min_blob_key: int,
    max_blob_key: int,
    decompress: bool,
) -> list[bytes]:
    """The contents of blocks min_blob_key to max_blob_key, in order.

    Raises RecordingDeletedError for a deleted recording, and RecordingBlockFetchError when any block fails.
    """
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps the recording-api client off the facade import path
        recording_snapshots,
    )

    return await recording_snapshots.fetch_blocks(
        team_id=team_id,
        session_id=session_id,
        blocks=blocks,
        min_blob_key=min_blob_key,
        max_blob_key=max_blob_key,
        decompress=decompress,
    )


def replay_blocks_token(*, team_id: int, session_id: str, viewer: str) -> ReplayBlocksToken | None:
    """A token for the player to read the recording's blocks from recording-api as `viewer`.

    None while the team reads blocks through PostHog, or until the signing key is provisioned.
    """
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps the recording-api client off the facade import path
        recording_snapshots,
    )

    return recording_snapshots.replay_blocks_token(team_id, session_id, viewer)


def replay_proxy_token(*, team_id: int) -> str | None:
    """A token for the player's font and script requests to the replay asset proxy, or None without a signing key."""
    return mint_replay_proxy_token(team_id)


def delete_recordings(*, team_id: int, session_ids: list[str], deleted_by: str) -> list[str]:
    """Delete recordings for good through recording-api. Returns the session ids that failed to delete.

    Callers must check that the user has edit access to each recording first, because this does not.
    """
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps the recording-api client off the facade import path
        recording_deletion,
    )

    return recording_deletion.delete_recordings(team_id, session_ids, deleted_by)


def suggest_regex(*, team_id: int, distinct_id: str, description: str) -> JsonValue:
    """A regex for a recordings filter, from a description. Raises RegexSuggestionError."""
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps the LLM client off the facade import path
        ai_regex,
    )

    return ai_regex.suggest_regex(team_id=team_id, distinct_id=distinct_id, description=description)


def seed_replay_summary(*, team_id: int, summary: ReplaySummarySeed) -> None:
    """Write a synthetic recording's summary row, so generated sample data shows up in recordings lists."""
    replay_summaries.produce_replay_summary(
        team_id,
        summary.session_id,
        summary.distinct_id,
        summary.first_timestamp,
        summary.last_timestamp,
        summary.first_url,
        click_count=summary.click_count,
        keypress_count=summary.keypress_count,
        mouse_activity_count=summary.mouse_activity_count,
        active_milliseconds=summary.active_milliseconds,
        console_log_count=summary.console_log_count,
        console_warn_count=summary.console_warn_count,
        console_error_count=summary.console_error_count,
        retention_period_days=summary.retention_period_days,
    )
