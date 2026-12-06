"""How many recordings each playlist holds and how many of them the viewer watched."""

import json
from collections import defaultdict
from datetime import timedelta
from typing import Optional

from django.db.models import Count, DurationField, ExpressionWrapper, F, QuerySet, Value
from django.db.models.functions import Coalesce
from django.utils.timezone import now

import structlog
import posthoganalytics

from posthog.models import User
from posthog.models.team.team import Team
from posthog.redis import get_client

from products.session_replay.backend.data_retention import retention_period_in_days
from products.session_replay.backend.facade.contracts import PLAYLIST_COUNT_REDIS_PREFIX, Playlist
from products.session_replay.backend.models import SessionRecordingPlaylist, SessionRecordingPlaylistItem
from products.session_replay.backend.synthetic_playlists import get_synthetic_playlist

logger = structlog.get_logger(__name__)

# A list page merges saved rows with the built-in collections, which have no row.
ListRow = SessionRecordingPlaylist | Playlist


# Chunk size when looking up SessionRecordingViewed with a large session_id IN clause.
CURRENT_USER_VIEWED_CHUNK_SIZE = 5000


# Cap on how many session_ids we consume per saved-filter Redis payload when
# building the cross-playlist watched lookup. Prevents a single oversized cached
# entry from dominating memory.
MAX_SAVED_FILTER_SESSION_IDS_PER_PLAYLIST = 1000


RecordingsCounts = dict[str, int | bool | None]


def _current_user_viewed(session_ids: list[str], user: User, team: Team) -> set[str]:
    from products.session_replay.backend.api import (  # noqa: PLC0415 -- the recordings API imports the facade through presentation, so a module-level import breaks a cold import of the routes
        session_recording_api,
    )

    return session_recording_api.current_user_viewed(session_ids, user, team)


def live_playlist_items(
    items: QuerySet[SessionRecordingPlaylistItem], team: Team
) -> QuerySet[SessionRecordingPlaylistItem]:
    team_retention_days = retention_period_in_days(team.session_recording_retention_period)
    # Pins from before we stored start_time (or whose lookup failed) fall back to when the item was added:
    # the recording cannot have started later than that. Unknown retention falls back to the team's current one.
    expires_at = Coalesce(F("recording__start_time"), F("created_at")) + ExpressionWrapper(
        Coalesce(F("recording__retention_period_days"), Value(team_retention_days)) * Value(timedelta(days=1)),
        output_field=DurationField(),
    )
    return items.exclude(deleted=True).alias(expires_at=expires_at).exclude(expires_at__lt=now())


def count_collection_recordings(playlist: ListRow, user: User, team: Team) -> dict[str, int | bool | None]:
    session_ids = list(
        live_playlist_items(SessionRecordingPlaylistItem.objects.filter(playlist_id=playlist.id), team).values_list(
            "recording_id", flat=True
        )
    )

    item_count = len(session_ids)
    watched_count = len(_current_user_viewed(session_ids, user, team))

    return {
        "count": item_count if item_count > 0 else None,
        "watched_count": watched_count,
    }


def count_saved_filters(playlist: ListRow, user: User, team: Team) -> dict[str, int | bool | None]:
    redis_client = get_client()
    counts = redis_client.get(f"{PLAYLIST_COUNT_REDIS_PREFIX}{playlist.short_id}")

    if counts:
        count_data = json.loads(counts)
        id_list: Optional[list[str]] = count_data.get("session_ids", None)
        current_count = len(id_list) if id_list else 0
        previous_ids = count_data.get("previous_ids", None)
        return {
            "count": current_count,
            "has_more": count_data.get("has_more", False),
            "watched_count": len(_current_user_viewed(id_list, user, team)) if id_list else 0,
            "increased": previous_ids is not None and current_count > len(previous_ids),
            "last_refreshed_at": count_data.get("refreshed_at", None),
        }
    return {
        "count": None,
        "has_more": None,
        "watched_count": None,
        "increased": None,
        "last_refreshed_at": None,
    }


def count_synthetic_playlist(playlist: Playlist, user: User, team: Team) -> dict[str, int | bool | None]:
    """Count recordings in a synthetic playlist using efficient database-level counting"""
    synthetic_def = get_synthetic_playlist(playlist.short_id)
    if not synthetic_def:
        return {
            "count": None,
            "has_more": None,
            "watched_count": None,
            "increased": None,
            "last_refreshed_at": None,
        }

    # Use the count function for efficient database-level counting
    counts = synthetic_def.count_recordings(team, user)

    return {
        "count": counts.count if counts.count > 0 else None,
        "has_more": False,  # We don't paginate synthetic playlists (yet)
        "watched_count": counts.watched_count,
        "increased": None,  # We don't track historical changes for synthetic playlists
        "last_refreshed_at": None,
    }


def _empty_saved_filters_counts() -> dict[str, int | bool | None]:
    return {
        "count": None,
        "has_more": None,
        "watched_count": None,
        "increased": None,
        "last_refreshed_at": None,
    }


def _saved_filters_counts_from_data(data: dict, viewed_session_ids: set[str]) -> dict[str, int | bool | None]:
    id_list: Optional[list[str]] = data.get("session_ids", None)
    current_count = len(id_list) if id_list else 0
    previous_ids = data.get("previous_ids", None)
    watched_count = len(set(id_list) & viewed_session_ids) if id_list else 0
    return {
        "count": current_count,
        "has_more": data.get("has_more", False),
        "watched_count": watched_count,
        "increased": previous_ids is not None and current_count > len(previous_ids),
        "last_refreshed_at": data.get("refreshed_at", None),
    }


def _batch_current_user_viewed(session_ids: set[str], user: User, team: Team) -> set[str]:
    """Chunk SessionRecordingViewed lookups to avoid degenerate IN-clause plans."""
    if not session_ids:
        return set()
    session_ids_list = list(session_ids)
    if len(session_ids_list) <= CURRENT_USER_VIEWED_CHUNK_SIZE:
        return _current_user_viewed(session_ids_list, user, team)
    result: set[str] = set()
    for i in range(0, len(session_ids_list), CURRENT_USER_VIEWED_CHUNK_SIZE):
        chunk = session_ids_list[i : i + CURRENT_USER_VIEWED_CHUNK_SIZE]
        result |= _current_user_viewed(chunk, user, team)
    return result


def attach_empty_recordings_counts(playlists: list[SessionRecordingPlaylist]) -> None:
    """Short-circuit the per-playlist count fallback after a precompute failure.

    The per-playlist path re-hits Postgres and Redis for every collection on the page,
    which amplifies load during a partial outage. Attaching empty prefetched attrs
    makes the counts default to empty fast without retrying.
    """
    for playlist in playlists:
        if not hasattr(playlist, "_prefetched_collection_count"):
            playlist._prefetched_collection_count = {  # type: ignore[attr-defined]  # ty: ignore[invalid-assignment]
                "count": None,
                "watched_count": None,
            }
        if not hasattr(playlist, "_prefetched_saved_filters_count"):
            playlist._prefetched_saved_filters_count = _empty_saved_filters_counts()  # type: ignore[attr-defined]  # ty: ignore[invalid-assignment]


def precompute_recordings_counts(playlists: list[SessionRecordingPlaylist], user: User, team: Team) -> None:
    """Batch-fetch recording counts and viewed status for a page of playlists.

    The per-playlist path issues 3 DB queries per collection (plus one Redis GET
    + one DB query when saved-filter data exists), which is O(N) round-trips for a
    list response. This helper collapses that into a constant number of queries and
    attaches the results as `_prefetched_*` attributes on each instance so
    _recordings_counts can consume them.

    Prefetch contract: any list that renders recordings counts for many playlists
    should call this first, or the counts fall back to the per-playlist queries.
    """
    if not playlists:
        return

    playlist_ids = [p.id for p in playlists]

    # Defense-in-depth: the list passes team-scoped playlists, but filtering here
    # keeps the helper safe if it's ever reused by a caller that does not pre-scope.
    base_qs = live_playlist_items(
        SessionRecordingPlaylistItem.objects.filter(playlist_id__in=playlist_ids, playlist__team_id=team.id), team
    )

    counts_by_playlist: dict[int, int] = dict(
        base_qs.values("playlist_id").annotate(c=Count("id")).values_list("playlist_id", "c")
    )

    session_ids_by_playlist: dict[int, list[str]] = defaultdict(list)
    for playlist_id, session_id in base_qs.values_list("playlist_id", "recording_id"):
        if session_id is not None:
            session_ids_by_playlist[playlist_id].append(session_id)

    playlists_needing_saved_filters = [p for p in playlists if counts_by_playlist.get(p.id, 0) == 0]

    saved_filter_data_by_short_id: dict[str, dict] = {}
    saved_filter_session_ids: set[str] = set()
    if playlists_needing_saved_filters:
        values: list[Optional[str]]
        try:
            redis_client = get_client()
            keys = [f"{PLAYLIST_COUNT_REDIS_PREFIX}{p.short_id}" for p in playlists_needing_saved_filters]
            values = redis_client.mget(keys)
        except Exception as e:
            logger.warning(
                "saved_filters_redis_mget_failed",
                error=str(e),
                team_id=team.id,
                key_count=len(playlists_needing_saved_filters),
            )
            values = [None] * len(playlists_needing_saved_filters)
        for playlist, value in zip(playlists_needing_saved_filters, values):
            if not value:
                continue
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError):
                logger.warning(
                    "saved_filters_redis_payload_malformed",
                    team_id=team.id,
                    playlist_short_id=playlist.short_id,
                )
                continue
            id_list = (parsed.get("session_ids") or [])[:MAX_SAVED_FILTER_SESSION_IDS_PER_PLAYLIST]
            # Write the capped list back into parsed so that the downstream
            # watched_count calculation only considers session IDs we actually
            # looked up viewed status for in _batch_current_user_viewed.
            parsed["session_ids"] = id_list
            saved_filter_data_by_short_id[playlist.short_id] = parsed
            saved_filter_session_ids.update(id_list)

    collection_session_ids: set[str] = {sid for sids in session_ids_by_playlist.values() for sid in sids}
    all_session_ids = collection_session_ids | saved_filter_session_ids
    viewed_session_ids = _batch_current_user_viewed(all_session_ids, user, team)

    for playlist in playlists:
        count = counts_by_playlist.get(playlist.id, 0)
        session_ids = session_ids_by_playlist.get(playlist.id, [])
        watched_count = len(set(session_ids) & viewed_session_ids)
        playlist._prefetched_collection_count = {  # type: ignore[attr-defined]
            "count": count if count > 0 else None,
            "watched_count": watched_count,
        }

        if count > 0:
            # Match existing behavior: saved_filters is only loaded when collection is empty.
            continue

        data = saved_filter_data_by_short_id.get(playlist.short_id)
        playlist._prefetched_saved_filters_count = (  # type: ignore[attr-defined]
            _saved_filters_counts_from_data(data, viewed_session_ids)
            if data is not None
            else _empty_saved_filters_counts()
        )


def recordings_counts(playlist: ListRow, user: User, team: Team) -> dict[str, RecordingsCounts]:
    recordings_counts: dict[str, RecordingsCounts] = {
        "saved_filters": _empty_saved_filters_counts(),
        "collection": {
            "count": None,
            "watched_count": None,
        },
    }

    try:
        # Handle synthetic playlists differently
        if isinstance(playlist, Playlist) and playlist.is_synthetic:
            recordings_counts["collection"] = count_synthetic_playlist(playlist, user, team)
        else:
            prefetched_collection = getattr(playlist, "_prefetched_collection_count", None)
            if prefetched_collection is not None:
                recordings_counts["collection"] = prefetched_collection
            else:
                recordings_counts["collection"] = count_collection_recordings(playlist, user, team)

            # we only return saved filters if there are no collection recordings
            if recordings_counts["collection"]["count"] is None or recordings_counts["collection"]["count"] == 0:
                prefetched_saved = getattr(playlist, "_prefetched_saved_filters_count", None)
                if prefetched_saved is not None:
                    recordings_counts["saved_filters"] = prefetched_saved
                else:
                    recordings_counts["saved_filters"] = count_saved_filters(playlist, user, team)

    except Exception as e:
        posthoganalytics.capture_exception(e)

    return recordings_counts
