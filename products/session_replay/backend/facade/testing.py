from datetime import UTC, datetime
from typing import Any, Optional
from uuid import uuid4

from django.conf import settings

from dateutil.parser import parse
from dateutil.relativedelta import relativedelta

from posthog.clickhouse.log_entries import INSERT_LOG_ENTRY_SQL
from posthog.kafka_client.client import ClickhouseProducer
from posthog.kafka_client.topics import KAFKA_CLICKHOUSE_SESSION_REPLAY_EVENTS, KAFKA_LOG_ENTRIES
from posthog.models.event.util import format_clickhouse_timestamp
from posthog.utils import cast_timestamp_or_now

from products.session_replay.backend.facade.contracts import Playlist, PlaylistType

INSERT_SINGLE_SESSION_REPLAY = """
INSERT INTO sharded_session_replay_events (
    session_id,
    team_id,
    distinct_id,
    min_first_timestamp,
    max_last_timestamp,
    first_url,
    all_urls,
    click_count,
    keypress_count,
    mouse_activity_count,
    active_milliseconds,
    console_log_count,
    console_warn_count,
    console_error_count,
    snapshot_source,
    snapshot_library,
    snapshot_mode_v2,
    size,
    block_urls,
    block_first_timestamps,
    block_last_timestamps,
    retention_period_days,
    is_deleted,
    _timestamp
)
SELECT
    %(session_id)s,
    %(team_id)s,
    %(distinct_id)s,
    toDateTime64(%(first_timestamp)s, 6, 'UTC'),
    toDateTime64(%(last_timestamp)s, 6, 'UTC'),
    argMinState(cast(%(first_url)s, 'Nullable(String)'), toDateTime64(%(first_timestamp)s, 6, 'UTC')),
    %(all_urls)s,
    %(click_count)s,
    %(keypress_count)s,
    %(mouse_activity_count)s,
    %(active_milliseconds)s,
    %(console_log_count)s,
    %(console_warn_count)s,
    %(console_error_count)s,
    argMinState(cast(%(snapshot_source)s, 'Nullable(String)'), toDateTime64(%(first_timestamp)s, 6, 'UTC')),
    argMinState(cast(%(snapshot_library)s, 'Nullable(String)'), toDateTime64(%(first_timestamp)s, 6, 'UTC')),
    argMinState(cast(NULL, 'Nullable(String)'), toDateTime64(%(first_timestamp)s, 6, 'UTC')),
    %(size)s,
    %(block_urls)s,
    %(block_first_timestamps)s,
    %(block_last_timestamps)s,
    %(retention_period_days)s,
    %(is_deleted)s,
    %(_timestamp)s
"""


def _sensible_first_timestamp(
    first_timestamp: Optional[str | datetime], last_timestamp: Optional[str | datetime]
) -> str:
    """
    Normalise the first timestamp to be used in the session replay summary.
    If it is not provided but there is a last_timestamp, use an hour before that last_timestamp
    Otherwise we use the current time
    """
    sensible_timestamp = None
    if first_timestamp is not None:
        # TRICKY: check it not a string to avoid needing to check if it is a datetime or a Fakedatetime
        if not isinstance(first_timestamp, str):
            sensible_timestamp = first_timestamp.isoformat()
        else:
            sensible_timestamp = first_timestamp
    else:
        if last_timestamp is not None:
            if isinstance(last_timestamp, str):
                last_timestamp = parse(last_timestamp)

            sensible_timestamp = (last_timestamp - relativedelta(seconds=3600)).isoformat()

    return format_clickhouse_timestamp(cast_timestamp_or_now(sensible_timestamp))


def _sensible_last_timestamp(
    first_timestamp: Optional[str | datetime], last_timestamp: Optional[str | datetime]
) -> str:
    """
    Normalise the last timestamp to be used in the session replay summary.
    If it is not provided but there is a first_timestamp, use an hour after that last_timestamp
    Otherwise we use the current time
    """
    sensible_timestamp = None
    if last_timestamp is not None:
        # TRICKY: check it not a string to avoid needing to check if it is a datetime or a Fakedatetime
        if not isinstance(last_timestamp, str):
            sensible_timestamp = last_timestamp.isoformat()
        else:
            sensible_timestamp = last_timestamp
    else:
        if first_timestamp is not None:
            if isinstance(first_timestamp, str):
                first_timestamp = parse(first_timestamp)

            sensible_timestamp = (first_timestamp + relativedelta(seconds=3600)).isoformat()

    return format_clickhouse_timestamp(cast_timestamp_or_now(sensible_timestamp))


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
    if log_messages is None:
        log_messages = {}

    first_timestamp = _sensible_first_timestamp(first_timestamp, last_timestamp)
    last_timestamp = _sensible_last_timestamp(first_timestamp, last_timestamp)

    timestamp = format_clickhouse_timestamp(cast_timestamp_or_now(first_timestamp))
    data: dict[str, Any] = {
        "session_id": session_id or "1",
        "team_id": team_id,
        "distinct_id": distinct_id or "user",
        "first_timestamp": timestamp,
        "last_timestamp": format_clickhouse_timestamp(cast_timestamp_or_now(last_timestamp)),
        "first_url": first_url,
        "all_urls": all_urls or [],
        "click_count": click_count or 0,
        "keypress_count": keypress_count or 0,
        "mouse_activity_count": mouse_activity_count or 0,
        "active_milliseconds": active_milliseconds or 0,
        "console_log_count": console_log_count or 0,
        "console_warn_count": console_warn_count or 0,
        "console_error_count": console_error_count or 0,
        "snapshot_source": snapshot_source,
        "snapshot_library": snapshot_library,
        "size": size or 0,
        "block_urls": block_urls or [],
        "block_first_timestamps": block_first_timestamps or [],
        "block_last_timestamps": block_last_timestamps or [],
        "retention_period_days": retention_period_days or 30,
        "is_deleted": 1 if is_deleted else 0,
    }

    if settings.TEST:
        # we don't want to set _timestamp if we're using a real KafkaProducer
        # and `ClickhouseProducer` does not use kafka when in test mode
        data["_timestamp"] = kafka_timestamp or datetime.now(UTC).timestamp()

    p = ClickhouseProducer()
    # because this is in a test it will write directly using SQL not really with Kafka
    p.produce(
        topic=KAFKA_CLICKHOUSE_SESSION_REPLAY_EVENTS,
        sql=INSERT_SINGLE_SESSION_REPLAY,
        data=data,
    )
    if ensure_analytics_event_in_session:
        from posthog.test.base import (  # noqa: PLC0415 -- test-only helpers, loaded only when a caller asks for the event
            _create_event,
            flush_persons_and_events,
        )

        # It's best to also create a random analytics event, since sessions querying does a JOIN with events in
        # any person-ID-on-events mode - sessions without an analytics event are excluded
        _create_event(
            distinct_id=data["distinct_id"],
            event="foobarino",
            properties={"$session_id": data["session_id"]},
            team_id=team_id,
            timestamp=timestamp,
        )
        flush_persons_and_events()

    for level, messages in log_messages.items():
        for message in messages:
            p.produce(
                topic=KAFKA_LOG_ENTRIES,
                sql=INSERT_LOG_ENTRY_SQL,
                data={
                    "team_id": team_id,
                    "message": message,
                    "level": level,
                    "log_source": "session_replay",
                    "log_source_id": session_id,
                    # TRICKY: this is a hack to make sure the log entry is unique
                    # otherwise ClickHouse will assume that multiple entries
                    # with the same timestamp can be ignored
                    "instance_id": str(uuid4()),
                    "timestamp": timestamp,
                },
            )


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
