"""Assembling one page of the Highlights feed: the window, the scanners it reads, its picks and filler, and the re-fetched rows."""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef

from posthog.dataclasses import frozen

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.replay_vision.backend.highlight_feed import HIGHLIGHT_FEED_MIN_ITEMS
from products.replay_vision.backend.highlight_feed_impressions import feed_impression_counts
from products.replay_vision.backend.highlight_rank import (
    ISSUE_CATEGORIES,
    feed_window,
    rank_highlight_feed_by_embedding,
    select_embedding_filler,
    select_embedding_picks,
    views_by,
)
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ReplayObservation,
    hydrate_for_serialization,
)
from products.replay_vision.backend.models.replay_observation_feed_dismissal import ReplayObservationFeedDismissal
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.scanner_access import (
    accessible_observations,
    readable_observation_scanner_ids,
    scanners_for_reading_observations,
)
from products.replay_vision.backend.search import parse_date_bound

# The `date_from` values the feed stores builds for, by window in days.
HIGHLIGHT_FEED_PRESETS = {"-24h": 1, "-1d": 1, "-7d": 7, "-30d": 30, "-90d": 90}

# Widest window one request may rank.
HIGHLIGHT_FEED_MAX_WINDOW_DAYS = 90

# The most picks one load ranks, and the furthest `offset` may reach.
HIGHLIGHT_FEED_CANDIDATE_CAP = 1000

# The reason kind `rank_highlight_feed_by_embedding` gives a finding, as opposed to padding.
EMBEDDING_PICK = "embedding_pick"


@frozen
class HighlightFeedBounds:
    date_from: datetime
    window_end: datetime
    preset_days: int | None


@frozen
class HighlightFeedQuery:
    team_id: int
    viewer_id: int
    access: UserAccessControl
    bounds: HighlightFeedBounds
    as_of: datetime
    offset: int
    limit: int
    scanner_ids: Sequence[UUID] | None = None
    tags: Sequence[str] | None = None
    created_by: Sequence[int] | None = None
    scanner_type: str | None = None
    categories: Sequence[str] | None = None


@frozen
class HighlightFeedItem:
    observation: ReplayObservation
    reason: dict[str, Any]


@frozen
class HighlightFeedPage:
    items: tuple[HighlightFeedItem, ...]
    has_more: bool
    highlight_counts_by_scanner: Mapping[str, int]
    # Null on later pages, which repeat the first page's window.
    observation_count: int | None


def resolve_feed_bounds(
    *, date_from: str, date_to: str | None, timezone_info: ZoneInfo, as_of: datetime
) -> HighlightFeedBounds:
    """Raises ValueError with a message safe to show the caller when a bound does not parse or the window is too wide."""
    # Relative bounds resolve against `as_of`, so every page of one load reads the same window.
    start = parse_date_bound(date_from, timezone_info, end_of_range=False, now=as_of)
    end = parse_date_bound(date_to, timezone_info, end_of_range=True, now=as_of) if date_to else None
    window_end = min(end, as_of) if end is not None else as_of
    if window_end - start > timedelta(days=HIGHLIGHT_FEED_MAX_WINDOW_DAYS):
        raise ValueError(
            f"The window between date_from and date_to may span at most {HIGHLIGHT_FEED_MAX_WINDOW_DAYS} days."
        )
    return HighlightFeedBounds(
        date_from=start,
        window_end=window_end,
        preset_days=None if end is not None else HIGHLIGHT_FEED_PRESETS.get(date_from),
    )


def _feed_scanner_ids(query: HighlightFeedQuery) -> list[UUID]:
    # Scanner RBAC plus current experiment targeting; unreadable ids drop out silently so the
    # response never confirms which of the requested scanners exist.
    allowed_ids = readable_observation_scanner_ids(query.access, query.team_id)
    if query.scanner_ids:
        requested = set(query.scanner_ids)
        allowed_ids = [scanner_id for scanner_id in allowed_ids if scanner_id in requested]
    if query.tags:
        # Narrow by tag through the scanner rows rather than the observations: a snapshot records the
        # scanner's config at scan time, not its tags, and a retag should take effect immediately.
        tagged_ids = set(
            ReplayScanner.objects.filter(
                team_id=query.team_id, id__in=allowed_ids, tagged_items__tag__name__in=query.tags
            )
            .distinct()
            .values_list("id", flat=True)
        )
        allowed_ids = [scanner_id for scanner_id in allowed_ids if scanner_id in tagged_ids]
    if query.created_by:
        created_ids = set(
            ReplayScanner.objects.filter(
                team_id=query.team_id, id__in=allowed_ids, created_by_id__in=query.created_by
            ).values_list("id", flat=True)
        )
        allowed_ids = [scanner_id for scanner_id in allowed_ids if scanner_id in created_ids]
    if query.scanner_type:
        typed_ids = set(
            scanners_for_reading_observations(query.team_id)
            .filter(id__in=allowed_ids, scanner_type=query.scanner_type)
            .values_list("id", flat=True)
        )
        allowed_ids = [scanner_id for scanner_id in allowed_ids if scanner_id in typed_ids]
    return allowed_ids


def build_highlight_feed_page(query: HighlightFeedQuery) -> HighlightFeedPage:
    """The ranked page of succeeded observations worth watching, as of `query.as_of`."""
    allowed_ids = _feed_scanner_ids(query)
    # Before ranking, so a row the viewer marked not useful never takes a slot.
    # Views and dismissals after `as_of` wait for the next load, so later pages of this one do not shift.
    dismissed_ids = list(
        ReplayObservationFeedDismissal.objects.filter(user_id=query.viewer_id, created_at__lte=query.as_of).values_list(
            "observation_id", flat=True
        )
    )
    viewed = Exists(views_by(query.viewer_id, query.as_of).filter(observation_id=OuterRef("id")))
    categories = query.categories or ISSUE_CATEGORIES
    candidate_rows = select_embedding_picks(
        feed_window(
            query.team_id, query.bounds.date_from, query.bounds.window_end, query.as_of, query.bounds.preset_days
        ),
        allowed_ids,
        query.viewer_id,
        query.access,
        query.team_id,
        HIGHLIGHT_FEED_CANDIDATE_CAP,
        categories,
        dismissed_ids,
    )
    # Picks in one feed group collapse into one card, so the floor counts groups.
    pick_roots = {row["highlight_group_root"] for row in candidate_rows}
    if len(pick_roots) < HIGHLIGHT_FEED_MIN_ITEMS:
        walkable = ReplayObservation.objects.filter(
            team_id=query.team_id,
            status=ObservationStatus.SUCCEEDED,
            created_at__gte=query.bounds.date_from,
            created_at__lte=query.bounds.window_end,
            completed_at__lte=query.as_of,
        ).exclude(id__in=dismissed_ids)
        # Padding must not bring back a session the viewer hid by its category.
        hidden = [category for category in ISSUE_CATEGORIES if category not in categories]
        candidate_rows += select_embedding_filler(
            walkable, allowed_ids, viewed, query.access, query.team_id, pick_roots, hidden
        )
    page_end = query.offset + query.limit
    impressions = feed_impression_counts(
        team_id=query.team_id,
        user_id=query.viewer_id,
        observation_ids=[row["id"] for row in candidate_rows],
        as_of=query.as_of,
    )
    for row in candidate_rows:
        row["feed_impressions"] = impressions.get(row["id"], 0)
    ranked = rank_highlight_feed_by_embedding(candidate_rows)
    has_more = len(ranked) > page_end
    scanner_by_observation = {row["id"]: row.get("scanner_id") for row in candidate_rows}
    pick_ids = [entry.observation_id for entry in ranked if entry.reason["kind"] == EMBEDDING_PICK]
    # The rank row can admit a pick its snapshot hides, so the counts take the same snapshot gate as the page rows.
    readable_pick_ids = set(
        accessible_observations(
            query.access,
            query.team_id,
            ReplayObservation.objects.filter(team_id=query.team_id, id__in=pick_ids),
        ).values_list("id", flat=True)
    )
    highlight_counts_by_scanner: dict[str, int] = {}
    for entry in ranked:
        if entry.reason["kind"] == EMBEDDING_PICK and entry.observation_id in readable_pick_ids:
            scanner_key = str(scanner_by_observation[entry.observation_id])
            highlight_counts_by_scanner[scanner_key] = highlight_counts_by_scanner.get(scanner_key, 0) + 1
    # Counted on the first page only, because every later page covers the same window.
    observation_count = None
    if query.offset == 0:
        observation_count = accessible_observations(
            query.access,
            query.team_id,
            ReplayObservation.objects.filter(
                team_id=query.team_id,
                scanner_id__in=allowed_ids,
                status=ObservationStatus.SUCCEEDED,
                created_at__gte=query.bounds.date_from,
                created_at__lte=query.bounds.window_end,
                completed_at__lte=query.as_of,
            ),
        ).count()
    ranked = ranked[query.offset : page_end]
    reasons_by_id = {entry.observation_id: entry.reason for entry in ranked}
    rows = {
        row.id: row
        for row in hydrate_for_serialization(
            # Re-checks experiment access on the page's rows, because a later page can be served from picks
            # cached before the viewer lost access. team_id keeps the re-fetch fail-closed on its own.
            accessible_observations(
                query.access,
                query.team_id,
                ReplayObservation.objects.filter(team_id=query.team_id, id__in=list(reasons_by_id)),
            ),
            viewer_id=query.viewer_id,
        )
    }
    # A row deleted between the ranking query and this re-fetch just drops out, so `limit` is a
    # soft ceiling rather than a guarantee, harmless for a feed and not worth a retry loop.
    items = tuple(
        HighlightFeedItem(observation=rows[entry.observation_id], reason=entry.reason)
        for entry in ranked
        if entry.observation_id in rows
    )
    return HighlightFeedPage(
        items=items,
        has_more=has_more,
        highlight_counts_by_scanner=highlight_counts_by_scanner,
        observation_count=observation_count,
    )
