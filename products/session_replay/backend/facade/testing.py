from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime
from typing import Any, Optional

from unittest.mock import AsyncMock, MagicMock, patch

from posthog.dataclasses import frozen

from products.session_replay.backend.facade.contracts import Playlist, PlaylistType
from products.session_replay.backend.logic import replay_summaries
from products.session_replay.backend.logic.replay_summaries import (
    INSERT_SINGLE_SESSION_REPLAY as INSERT_SINGLE_SESSION_REPLAY,
)


def produce_replay_summary(
    team_id: int,
    session_id: Optional[str] = None,
    distinct_id: Optional[str] = None,
    first_timestamp: Optional[str | datetime] = None,
    last_timestamp: Optional[str | datetime] = None,
    first_url: Optional[str | None] = "https://not-provided-by-test.com",
    all_urls: list[str] | None = None,
    click_count: Optional[int] = None,
    keypress_count: Optional[int] = None,
    mouse_activity_count: Optional[int] = None,
    active_milliseconds: Optional[float] = None,
    console_log_count: Optional[int] = None,
    console_warn_count: Optional[int] = None,
    console_error_count: Optional[int] = None,
    log_messages: dict[str, list[str]] | None = None,
    snapshot_source: str | None = None,
    snapshot_library: str | None = None,
    kafka_timestamp: Optional[datetime] = None,
    size: Optional[int] = None,
    *,
    ensure_analytics_event_in_session: bool = True,
    block_urls: list[str] | None = None,
    block_first_timestamps: list[datetime] | None = None,
    block_last_timestamps: list[datetime] | None = None,
    retention_period_days: int | None = None,
    is_deleted: bool = False,
) -> None:
    """
    Creates a session replay event in ClickHouse for testing purposes.
    Writes session replay data directly to ClickHouse and creates associated analytics events.
    """
    timestamp = replay_summaries.produce_replay_summary(
        team_id,
        session_id,
        distinct_id,
        first_timestamp,
        last_timestamp,
        first_url,
        all_urls,
        click_count,
        keypress_count,
        mouse_activity_count,
        active_milliseconds,
        console_log_count,
        console_warn_count,
        console_error_count,
        log_messages,
        snapshot_source,
        snapshot_library,
        kafka_timestamp,
        size,
        block_urls=block_urls,
        block_first_timestamps=block_first_timestamps,
        block_last_timestamps=block_last_timestamps,
        retention_period_days=retention_period_days,
        is_deleted=is_deleted,
    )
    if ensure_analytics_event_in_session:
        from posthog.test.base import (  # noqa: PLC0415 -- test-only helpers, loaded only when a caller asks for the event
            _create_event,
            flush_persons_and_events,
        )

        # It's best to also create a random analytics event, since sessions querying does a JOIN with events in
        # any person-ID-on-events mode - sessions without an analytics event are excluded
        _create_event(
            distinct_id=distinct_id or "user",
            event="foobarino",
            properties={"$session_id": session_id or "1"},
            team_id=team_id,
            timestamp=timestamp,
        )
        flush_persons_and_events()


def create_recording_row(*, team_id: int, session_id: str, distinct_id: str | None = None) -> str:
    """Persist a recording's Postgres row and return its id, which object-level access control keys on."""
    from products.session_replay.backend.models.session_recording import (  # noqa: PLC0415 -- keeps models off the testing door's import path
        SessionRecording,
    )

    return str(SessionRecording.objects.create(team_id=team_id, session_id=session_id, distinct_id=distinct_id).id)


def create_playlist_row(
    *,
    team_id: int,
    name: str | None = None,
    type: PlaylistType | None = None,
    filters: dict[str, Any] | None = None,
    derived_name: str | None = None,
    deleted: bool = False,
    short_id: str | None = None,
    created_by_id: int | None = None,
    last_modified_by_id: int | None = None,
) -> Playlist:
    """Persist a playlist row as given, skipping the validation and activity logging of `create_playlist`."""
    from products.session_replay.backend.logic import (  # noqa: PLC0415 -- keeps models off the testing door's import path
        playlists,
    )
    from products.session_replay.backend.models.session_recording_playlist import (  # noqa: PLC0415 -- keeps models off the testing door's import path
        SessionRecordingPlaylist,
    )

    optional = {"short_id": short_id} if short_id is not None else {}
    playlist = SessionRecordingPlaylist.objects.create(
        team_id=team_id,
        name=name,
        type=type,
        filters=filters or {},
        derived_name=derived_name,
        deleted=deleted,
        created_by_id=created_by_id,
        last_modified_by_id=last_modified_by_id,
        **optional,
    )
    return playlists.get_playlist(team_id=team_id, short_id=playlist.short_id, include_deleted=True)


def add_legacy_playlist_item(*, playlist_id: int, session_id: str) -> None:
    """Pin a session the way old rows did, by session id with no recording row."""
    from products.session_replay.backend.models.session_recording_playlist_item import (  # noqa: PLC0415 -- keeps models off the testing door's import path
        SessionRecordingPlaylistItem,
    )

    SessionRecordingPlaylistItem.objects.create(playlist_id=playlist_id, recording=None, session_id=session_id)


def record_playlist_view(*, team_id: int, user_id: int, playlist_id: int, viewed_at: datetime) -> None:
    """Record that the user opened the playlist at `viewed_at`."""
    from products.session_replay.backend.models.session_recording_playlist import (  # noqa: PLC0415 -- keeps models off the testing door's import path
        SessionRecordingPlaylistViewed,
    )

    view = SessionRecordingPlaylistViewed.objects.create(team_id=team_id, user_id=user_id, playlist_id=playlist_id)
    # viewed_at is auto_now_add, so an explicit time needs an update after the insert.
    SessionRecordingPlaylistViewed.objects.filter(id=view.id).update(viewed_at=viewed_at)


@contextmanager
def stub_group_key_lookup(
    *, keys: list[str] | None = None, side_effect: Callable[..., list[str]] | None = None
) -> Iterator[MagicMock]:
    """Replace the groups-table read behind group property filters with `keys`, or with `side_effect`, which gets
    (team, group_type_index, predicate, ch_user, user, max_seconds) and returns the matching group keys."""
    with patch(
        "products.session_replay.backend.queries.sub_queries.group_key_resolver._query_group_keys",
        return_value=keys,
        side_effect=side_effect,
    ) as lookup:
        yield lookup


@contextmanager
def throttle_recordings_listing(*, retry_after_seconds: int) -> Iterator[None]:
    """Make the recordings listing rate limit refuse every request."""
    throttles = "products.session_replay.backend.presentation.rate_limits"
    with ExitStack() as stack:
        stack.enter_context(patch(f"{throttles}.ListingSustainedRateThrottle.allow_request", return_value=True))
        stack.enter_context(patch(f"{throttles}.ListingBurstRateThrottle.allow_request", return_value=False))
        stack.enter_context(patch(f"{throttles}.ListingBurstRateThrottle.wait", return_value=retry_after_seconds))
        yield


@frozen
class RecordingDeletionStubs:
    temporal_client: MagicMock
    store_session_id_chunks: MagicMock
    discard_session_id_chunks: MagicMock


@contextmanager
def stub_recording_deletion_dependencies() -> Iterator[RecordingDeletionStubs]:
    """Replace the Temporal client and the session-id chunk store behind the staff recording deletion tools.
    `temporal_client.start_workflow` is an AsyncMock."""
    staff = "products.session_replay.backend.temporal.delete_recordings.staff"
    with (
        patch(f"{staff}.sync_connect") as sync_connect,
        patch(f"{staff}.store_session_id_chunks") as store_chunks,
        patch(f"{staff}.discard_session_id_chunks") as discard_chunks,
    ):
        sync_connect.return_value.start_workflow = AsyncMock()
        yield RecordingDeletionStubs(
            temporal_client=sync_connect.return_value,
            store_session_id_chunks=store_chunks,
            discard_session_id_chunks=discard_chunks,
        )
