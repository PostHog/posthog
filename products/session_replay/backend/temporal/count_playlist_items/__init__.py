from collections.abc import Callable

from products.session_replay.backend.logic.playlist_filters import (
    convert_filters_to_recordings_query,
    convert_playlist_to_recordings_query,
)
from products.session_replay.backend.temporal.count_playlist_items.activities import (
    count_recordings_for_playlist,
    fetch_playlists_to_count,
)
from products.session_replay.backend.temporal.count_playlist_items.workflow import (
    CountAllPlaylistsWorkflow,
    CountPlaylistWorkflow,
)

COUNT_PLAYLIST_ITEMS_WORKFLOWS = [
    CountAllPlaylistsWorkflow,
    CountPlaylistWorkflow,
]

COUNT_PLAYLIST_ITEMS_ACTIVITIES: list[Callable[..., object]] = [
    fetch_playlists_to_count,
    count_recordings_for_playlist,
]

__all__ = [
    "COUNT_PLAYLIST_ITEMS_ACTIVITIES",
    "COUNT_PLAYLIST_ITEMS_WORKFLOWS",
    "convert_filters_to_recordings_query",
    "convert_playlist_to_recordings_query",
]
