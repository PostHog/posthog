"""Session recording playlists: saved filter views, collections and the built-in (synthetic) collections."""

from collections.abc import Mapping, Sized
from datetime import UTC, datetime
from typing import Any, Optional, cast
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Count, Q, QuerySet, Value
from django.db.models.functions import Coalesce, Lower, NullIf
from django.utils.timezone import now

import structlog
import posthoganalytics
from opentelemetry import trace
from pydantic import JsonValue

from posthog.schema import RecordingsQuery

from posthog.constants import UserType
from posthog.dataclasses import frozen
from posthog.models import User
from posthog.models.activity_logging.activity_log import Change, Detail, changes_between, log_activity
from posthog.models.team.team import Team
from posthog.paging import Page, PageRequest
from posthog.utils import relative_date_parse

from products.authorization.backend.facade.contracts import ObjectIds
from products.session_replay.backend.facade.contracts import (
    Playlist,
    PlaylistFileSystemEntry,
    PlaylistListFilters,
    PlaylistNotFoundError,
    PlaylistRecordingsPage,
    PlaylistType,
    PlaylistUser,
    PlaylistWithCounts,
    PlaylistWrite,
    PlaylistWriteRejectedError,
)
from products.session_replay.backend.logic import playlist_counts, recording_listing
from products.session_replay.backend.models import (
    SessionRecording,
    SessionRecordingPlaylist,
    SessionRecordingPlaylistItem,
)
from products.session_replay.backend.models.session_recording_playlist import SessionRecordingPlaylistViewed
from products.session_replay.backend.synthetic_playlists import (
    SyntheticPlaylistDefinition,
    get_all_synthetic_playlists,
    get_synthetic_playlist,
)
from products.session_replay.backend.utils import query_as_params_to_dict

logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)


DEFAULT_PLAYLIST_ORDER = "-last_modified_at"
# Orders the list endpoint supports. An unrecognised `order` normalises to the
# default so the DB slice and the synthetic-rank maths can't disagree on an unknown
# field — and so order_by() can't 500 on malformed input.
SUPPORTED_PLAYLIST_ORDER_FIELDS = frozenset({"last_modified_at", "created_at", "name"})


@frozen
class PlaylistPageSplit:
    """One list page split into its synthetic playlists and the aligned DB slice."""

    synthetics: list[Playlist]
    db_items: list[SessionRecordingPlaylist]


def _is_synthetic(playlist: playlist_counts.ListRow) -> bool:
    return isinstance(playlist, Playlist) and playlist.is_synthetic


def resolve_playlist_order(order: str | None) -> str:
    """Normalise the requested `order` to a supported value, else the default.

    Single source of truth shared by the queryset ordering, _order_playlists and
    _synthetic_global_ranks so the three never drift on what "the order" is.
    """
    order = order or DEFAULT_PLAYLIST_ORDER
    return order if order.lstrip("-") in SUPPORTED_PLAYLIST_ORDER_FIELDS else DEFAULT_PLAYLIST_ORDER


def playlist_name_sort_expression() -> Coalesce:
    """DB ordering key for playlist names: case-insensitive, NULL- and empty-safe.

    playlist_name_sort_key is its in-memory twin; the two MUST stay equivalent or
    pagination silently skips/duplicates rows. NullIf mirrors the Python `or`, which
    treats an empty name as absent and falls through to derived_name — Coalesce alone
    only falls through on NULL.
    """
    return Coalesce(Lower(NullIf("name", Value(""))), Lower("derived_name"), Value(""))


def playlist_name_sort_key(playlist: playlist_counts.ListRow) -> str:
    """In-memory twin of playlist_name_sort_expression."""
    return (playlist.name or playlist.derived_name or "").lower()


def _to_user(user: User | None) -> PlaylistUser | None:
    if user is None:
        return None
    return PlaylistUser(
        id=user.id,
        uuid=user.uuid,
        distinct_id=user.distinct_id,
        type=UserType(user.type),
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        is_email_verified=user.is_email_verified,
        hedgehog_config=user.hedgehog_config,
        role_at_organization=user.role_at_organization,
    )


def _playlist_type(value: str | None) -> PlaylistType | None:
    return PlaylistType(value) if value in PlaylistType.values else None


def _to_contract(playlist: SessionRecordingPlaylist) -> Playlist:
    return Playlist(
        id=playlist.id,
        team_id=playlist.team_id,
        short_id=playlist.short_id,
        name=playlist.name,
        derived_name=playlist.derived_name,
        description=playlist.description,
        pinned=playlist.pinned,
        deleted=playlist.deleted,
        filters=playlist.filters,
        type=_playlist_type(playlist.type),
        created_at=playlist.created_at,
        created_by_id=playlist.created_by_id,
        created_by=_to_user(playlist.created_by),
        last_modified_at=playlist.last_modified_at,
        last_modified_by=_to_user(playlist.last_modified_by),
        is_synthetic=False,
    )


def _synthetic_contract(synthetic_def: SyntheticPlaylistDefinition) -> Playlist:
    return Playlist(
        id=synthetic_def.id,
        team_id=None,
        short_id=synthetic_def.short_id,
        name=synthetic_def.name,
        derived_name=None,
        description=synthetic_def.description,
        pinned=False,
        deleted=False,
        # Synthetic playlists don't use traditional filters
        filters={},
        type=_playlist_type(synthetic_def.type),
        created_at=None,
        created_by_id=None,
        created_by=None,
        last_modified_at=None,
        last_modified_by=None,
        is_synthetic=True,
    )


def _with_counts(
    playlist: Playlist, recordings_counts: dict[str, playlist_counts.RecordingsCounts]
) -> PlaylistWithCounts:
    return PlaylistWithCounts(
        id=playlist.id,
        team_id=playlist.team_id,
        short_id=playlist.short_id,
        name=playlist.name,
        derived_name=playlist.derived_name,
        description=playlist.description,
        pinned=playlist.pinned,
        deleted=playlist.deleted,
        filters=playlist.filters,
        type=playlist.type,
        created_at=playlist.created_at,
        created_by_id=playlist.created_by_id,
        created_by=playlist.created_by,
        last_modified_at=playlist.last_modified_at,
        last_modified_by=playlist.last_modified_by,
        is_synthetic=playlist.is_synthetic,
        recordings_counts=recordings_counts,
    )


def queue_pinned_recording_metadata(recordings: list[SessionRecording], team_id: int) -> None:
    session_ids = [recording.session_id for recording in recordings if recording.start_time is None]
    if not session_ids:
        return
    # Deferred: posthog.tasks pulls in every Celery task module
    from posthog.tasks.tasks import store_pinned_recording_metadata  # noqa: PLC0415

    # The ClickHouse lookup runs in Celery so a slow query does not hold the pin request
    transaction.on_commit(lambda: store_pinned_recording_metadata.delay(team_id, session_ids), robust=True)


def _row_with_counts(playlist: playlist_counts.ListRow, user: User, team: Team) -> PlaylistWithCounts:
    recordings_counts = playlist_counts.recordings_counts(playlist, user, team)
    contract = playlist if isinstance(playlist, Playlist) else _to_contract(playlist)
    return _with_counts(contract, recordings_counts)


def log_playlist_activity(
    activity: str,
    playlist: SessionRecordingPlaylist,
    playlist_id: int,
    playlist_short_id: str,
    organization_id: UUID | None,
    team_id: int,
    user: User,
    was_impersonated: bool,
    changes: Optional[list[Change]] = None,
) -> None:
    """
    Insight id and short_id are passed separately as some activities (like delete) alter the Insight instance

    The experiments feature creates insights without a name, this does not log those
    """

    playlist_name: Optional[str] = playlist.name if playlist.name else playlist.derived_name
    if playlist_name:
        log_activity(
            organization_id=organization_id,
            team_id=team_id,
            user=user,
            was_impersonated=was_impersonated,
            item_id=playlist_id,
            scope="SessionRecordingPlaylist",
            activity=activity,
            detail=Detail(name=playlist_name, changes=changes, short_id=playlist_short_id),
        )


def _visible_playlists(
    queryset: QuerySet[SessionRecordingPlaylist], access: ObjectIds
) -> QuerySet[SessionRecordingPlaylist]:
    """The rows `access` allows, by the rule the authorization QuerySet filter applies."""
    if not access.complete:
        return queryset.none()
    creator = (
        Q(created_by=access.creator_user_id) if access.creator_exempt and access.creator_user_id is not None else None
    )
    if access.excluded:
        if not access.ids:
            return queryset
        if creator is not None:
            return queryset.exclude(Q(id__in=access.ids) & ~creator)
        return queryset.exclude(id__in=access.ids)
    if creator is not None:
        return queryset.filter(Q(id__in=access.ids) | creator)
    return queryset.filter(id__in=access.ids)


def _list_queryset(
    team: Team, user: User, filters: PlaylistListFilters, access: ObjectIds | None
) -> QuerySet[SessionRecordingPlaylist]:
    queryset = SessionRecordingPlaylist.objects.filter(team_id=team.id, deleted=False).select_related(
        "created_by", "last_modified_by"
    )

    if filters.created_by_viewer:
        queryset = queryset.filter(created_by=user)
    if filters.created_by is not None:
        queryset = queryset.filter(created_by=filters.created_by)
    if filters.type == SessionRecordingPlaylist.PlaylistType.COLLECTION:
        queryset = queryset.filter(type=SessionRecordingPlaylist.PlaylistType.COLLECTION)
    elif filters.type == SessionRecordingPlaylist.PlaylistType.FILTERS:
        queryset = queryset.filter(type=SessionRecordingPlaylist.PlaylistType.FILTERS)
    if filters.collection_type == "synthetic":
        # Exclude all DB playlists when filtering for synthetic
        queryset = queryset.none()
    if filters.pinned:
        queryset = queryset.filter(pinned=True)
    if filters.date_from is not None:
        queryset = queryset.filter(last_modified_at__gt=relative_date_parse(filters.date_from, team.timezone_info))
    if filters.date_to is not None:
        queryset = queryset.filter(last_modified_at__lt=relative_date_parse(filters.date_to, team.timezone_info))
    if filters.search is not None:
        queryset = queryset.filter(Q(name__icontains=filters.search) | Q(derived_name__icontains=filters.search))
    if filters.session_recording_id is not None:
        queryset = queryset.filter(playlist_items__recording_id=filters.session_recording_id)

    if access is not None:
        queryset = _visible_playlists(queryset, access)

    # Append a unique "id" tiebreaker: LIMIT/OFFSET needs a total order, or rows with
    # an equal name/timestamp can be skipped or repeated across pages — including when
    # a user collection shares a name with a synthetic.
    order = resolve_playlist_order(filters.order)
    if order.lstrip("-") == "name":
        # Case-insensitive so the DB order matches _synthetic_global_ranks;
        # otherwise the rank-derived offsets skip/duplicate items.
        name_order = playlist_name_sort_expression()
        name_ordered = name_order.desc() if order.startswith("-") else name_order.asc()
        return queryset.order_by(name_ordered, "id")
    return queryset.order_by(order, "id")


def _filter_synthetic_playlists(filters: PlaylistListFilters, playlists: list[Playlist]) -> list[Playlist]:
    """Apply request filters to synthetic playlists"""
    # Synthetic playlists don't have a created_by, filter them out if user/created_by filter is set
    if filters.created_by_viewer or filters.created_by is not None:
        return []
    # Synthetic playlists are collections, so exclude them when filtering for filters type
    if filters.type == SessionRecordingPlaylist.PlaylistType.FILTERS:
        return []
    # Custom means user-created only, exclude all synthetic playlists
    if filters.collection_type == "custom":
        return []
    # Synthetic playlists are never pinned, so exclude them
    if filters.pinned:
        return []
    if filters.search is not None:
        search_term = filters.search.lower()
        return [
            p
            for p in playlists
            if search_term in (p.name or "").lower() or search_term in (p.description or "").lower()
        ]
    # date_from, date_to, and session_recording_id don't apply to synthetic playlists
    return playlists


def _order_playlists[R: playlist_counts.ListRow](order_param: str | None, playlists: list[R]) -> list[R]:
    order = resolve_playlist_order(order_param)
    is_descending = order.startswith("-")

    def get_sort_key(playlist: playlist_counts.ListRow) -> str | datetime:
        if order in ("name", "-name"):
            return playlist_name_sort_key(playlist)

        timestamp = playlist.created_at if order in ("created_at", "-created_at") else playlist.last_modified_at

        if not timestamp:
            timestamp = (
                datetime.max.replace(tzinfo=UTC) if _is_synthetic(playlist) else datetime.min.replace(tzinfo=UTC)
            )

        return timestamp

    try:
        return sorted(playlists, key=get_sort_key, reverse=is_descending)
    except Exception:
        return playlists


def _synthetic_global_ranks(
    order_param: str | None,
    queryset: QuerySet[SessionRecordingPlaylist],
    db_count: int,
    sorted_synthetics: list[Playlist],
) -> list[int]:
    """Return the 0-based position of each synthetic in the global merged sort.

    Timestamp orders put synthetics at one extreme; name order ranks each by the
    count of DB rows before it (case-insensitive, matching _order_playlists).
    """
    if not sorted_synthetics:
        return []

    order = resolve_playlist_order(order_param)
    is_descending = order.startswith("-")
    sort_field = order.lstrip("-")

    if sort_field == "name":
        annotated = queryset.annotate(_name_lower=playlist_name_sort_expression())
        synth_names = [playlist_name_sort_key(s) for s in sorted_synthetics]
        lookup = "_name_lower__gt" if is_descending else "_name_lower__lt"
        # One query: a conditional COUNT of DB rows sorting before each synthetic.
        counts = annotated.aggregate(
            **{f"c{i}": Count("pk", filter=Q(**{lookup: name})) for i, name in enumerate(synth_names)}
        )
        return [counts[f"c{i}"] + i for i in range(len(synth_names))]

    # resolve_playlist_order guarantees a timestamp field here. Synthetics have no
    # timestamp, so _order_playlists sorts them to datetime.max — the front of a
    # descending list, the back of an ascending one.
    if is_descending:
        return list(range(len(sorted_synthetics)))
    return [db_count + i for i in range(len(sorted_synthetics))]


def _split_page(
    offset: int,
    limit: int,
    ranked_synthetics: list[tuple[int, Playlist]],
    queryset: QuerySet[SessionRecordingPlaylist],
) -> PlaylistPageSplit:
    """Split one page into its in-window synthetics and the aligned DB slice.

    Synthetics whose global rank falls in [offset, offset+limit) belong on this
    page; the DB slice fills the rest, shifted left by however many synthetics
    sort ahead of the page so the two never overlap or leave a gap.
    """
    page_end = offset + limit
    synth_for_page = [s for r, s in ranked_synthetics if offset <= r < page_end]
    synths_before_page = sum(1 for r, _ in ranked_synthetics if r < offset)

    db_offset = max(0, offset - synths_before_page)
    db_take = max(0, limit - len(synth_for_page))
    db_items = list(queryset[db_offset : db_offset + db_take]) if db_take > 0 else []
    return PlaylistPageSplit(synthetics=synth_for_page, db_items=db_items)


def list_playlists(
    *,
    team: Team,
    user: User,
    filters: PlaylistListFilters,
    access: ObjectIds | None,
    page: PageRequest,
) -> Page[PlaylistWithCounts]:
    """List saved playlists merged with the built-in collections.

    Synthetics have no DB row, so we compute each one's position in the merged
    sort and split the requested page between synthetics and a DB queryset slice.
    The merge/rank/sort is all in-memory, so each phase is wrapped in a span and
    the input sizes are recorded as span attributes — a slow response on a team
    with many playlists then shows up as a wide span against a large db_count.
    """
    span = trace.get_current_span()
    queryset = _list_queryset(team, user, filters, access)
    db_count = queryset.count()

    with tracer.start_as_current_span("gather_synthetics"):
        synthetics = [_synthetic_contract(definition) for definition in get_all_synthetic_playlists()]
        sorted_synthetics = _order_playlists(filters.order, _filter_synthetic_playlists(filters, synthetics))

    synth_count = len(sorted_synthetics)
    span.set_attribute("team_id", team.id)
    span.set_attribute("db_count", db_count)
    span.set_attribute("synth_count", synth_count)
    span.set_attribute("limit", page.limit)
    span.set_attribute("offset", page.offset)

    # Pair each synthetic with its global rank at the source so the two never
    # drift, then split the requested window into in-page synthetics + DB slice.
    with tracer.start_as_current_span("rank_synthetics"):
        synth_ranks = _synthetic_global_ranks(filters.order, queryset, db_count, sorted_synthetics)
        ranked_synthetics = list(zip(synth_ranks, sorted_synthetics))

    with tracer.start_as_current_span("split_page"):
        page_split = _split_page(page.offset, page.limit, ranked_synthetics, queryset)

    with tracer.start_as_current_span("order_combined_page"):
        page_rows: list[playlist_counts.ListRow] = [*page_split.synthetics, *page_split.db_items]
        combined = _order_playlists(filters.order, page_rows)

    span.set_attribute("page_size", len(combined))

    # Batch-fetch recording counts for the page to avoid per-playlist N+1 queries.
    # On failure we log and attach empty prefetched attrs so the counts short-circuit
    # to default empty counts instead of retrying per-playlist (which amplifies load
    # during a Redis/DB partial outage).
    with tracer.start_as_current_span("precompute_recordings_counts"):
        try:
            playlist_counts.precompute_recordings_counts(page_split.db_items, user, team)
        except Exception as e:
            logger.exception(
                "playlist_recordings_counts_precompute_failed",
                team_id=team.id,
                page_size=len(combined),
            )
            posthoganalytics.capture_exception(e)
            playlist_counts.attach_empty_recordings_counts(page_split.db_items)

    return Page(results=[_row_with_counts(row, user, team) for row in combined], count=db_count + synth_count)


def get_playlist(*, team_id: int, short_id: str, include_deleted: bool) -> Playlist:
    if short_id.startswith("synthetic-"):
        synthetic_def = get_synthetic_playlist(short_id)
        if synthetic_def:
            return _synthetic_contract(synthetic_def)

    queryset = SessionRecordingPlaylist.objects.filter(team_id=team_id).select_related("created_by", "last_modified_by")
    if not include_deleted:
        queryset = queryset.filter(deleted=False)
    try:
        return _to_contract(queryset.get(short_id=short_id))
    except SessionRecordingPlaylist.DoesNotExist:
        raise PlaylistNotFoundError(short_id)


def playlist_with_counts(*, team: Team, user: User, playlist: Playlist) -> PlaylistWithCounts:
    _require_project(playlist, team.id)
    return _with_counts(playlist, playlist_counts.recordings_counts(playlist, user, team))


def _filters_size(filters: JsonValue) -> int:
    # `filters` may hold any JSON value, and len() is the rule: a list or string counts its items.
    return len(cast(Sized, filters))


def _model_values(write: PlaylistWrite) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for field in write.fields_set - {"type"}:
        if field == "create_in_folder":
            values["_create_in_folder"] = write.create_in_folder
        else:
            values[field] = getattr(write, field)
    return values


def _require_filters_object(write: PlaylistWrite) -> None:
    # The counting job reads saved filters as an object, so any other JSON fails on every run it is picked for.
    if "filters" in write.fields_set and not isinstance(write.filters, dict):
        raise PlaylistWriteRejectedError("Filters must be an object.")


def create_playlist(*, team: Team, user: User, was_impersonated: bool, write: PlaylistWrite) -> PlaylistWithCounts:
    _require_filters_object(write)
    playlist_type = write.type if "type" in write.fields_set else None
    if not playlist_type or playlist_type not in ["collection", "filters"]:
        raise PlaylistWriteRejectedError("Must provide a valid playlist type: either filters or collection")

    filters_size = _filters_size(write.filters) if "filters" in write.fields_set else 0
    if playlist_type == PlaylistType.COLLECTION and filters_size > 0:
        raise PlaylistWriteRejectedError("You cannot create a collection with filters")

    if playlist_type == PlaylistType.FILTERS and filters_size == 0:
        raise PlaylistWriteRejectedError("You must provide a valid filters when creating a saved filter")

    playlist = SessionRecordingPlaylist.objects.create(
        team=team,
        created_by=user,
        last_modified_by=user,
        type=playlist_type.value,
        **_model_values(write),
    )

    log_playlist_activity(
        activity="created",
        playlist=playlist,
        playlist_id=playlist.id,
        playlist_short_id=playlist.short_id,
        organization_id=user.current_organization_id,
        team_id=team.id,
        user=user,
        was_impersonated=was_impersonated,
    )

    return _row_with_counts(playlist, user, team)


def update_playlist(
    *, team: Team, user: User, was_impersonated: bool, playlist: Playlist, write: PlaylistWrite
) -> PlaylistWithCounts:
    if playlist.is_synthetic:
        raise PlaylistWriteRejectedError("Cannot update synthetic playlists")
    _require_filters_object(write)

    instance = SessionRecordingPlaylist.objects.select_related("created_by", "last_modified_by", "team").get(
        team_id=team.id, id=playlist.id
    )
    # type cannot be changed after creation
    values = _model_values(write)

    try:
        before_update = SessionRecordingPlaylist.objects.get(pk=instance.id)
    except SessionRecordingPlaylist.DoesNotExist:
        before_update = None

    if values.keys() & SessionRecordingPlaylist.MATERIAL_PLAYLIST_FIELDS:
        instance.last_modified_at = now()
        instance.last_modified_by = user

    filters_size = _filters_size(write.filters) if "filters" in write.fields_set else 0
    if instance.type == "collection" and filters_size > 0:
        # Allow empty filters object, only reject if it has actual filter keys
        raise PlaylistWriteRejectedError("You cannot update a collection to add filters")
    if instance.type == "filters" and filters_size == 0:
        raise PlaylistWriteRejectedError("You cannot remove all filters when updating a saved filter")

    for field, value in values.items():
        setattr(instance, field, value)
    instance.save()
    changes = changes_between("SessionRecordingPlaylist", previous=before_update, current=instance)

    log_playlist_activity(
        activity="updated",
        playlist=instance,
        playlist_id=instance.id,
        playlist_short_id=instance.short_id,
        organization_id=user.current_organization_id,
        team_id=team.id,
        user=user,
        was_impersonated=was_impersonated,
        changes=changes,
    )

    return _row_with_counts(instance, user, team)


def playlist_recordings(
    *, team: Team, user: User, playlist: Playlist, params: Mapping[str, str], limit: int, offset: int
) -> PlaylistRecordingsPage:
    _require_project(playlist, team.id)
    if playlist.is_synthetic:
        synthetic_def = get_synthetic_playlist(playlist.short_id)
        playlist_items = synthetic_def.get_session_ids(team, user, limit, offset) if synthetic_def else []
    else:
        playlist_items = list(
            SessionRecordingPlaylistItem.objects.filter(playlist_id=playlist.id)
            .exclude(deleted=True)
            .order_by("-created_at")
            .values_list("recording_id", flat=True)
        )

    from products.session_replay.backend.api import (  # noqa: PLC0415 -- the recordings API imports the facade through presentation, so a module-level import breaks a cold import of the routes
        session_recording_api,
    )

    # For collections, create a minimal query with only session_ids
    if playlist.type == PlaylistType.COLLECTION:
        query = RecordingsQuery(session_ids=playlist_items, date_from="-1y", date_to=None, limit=limit)
    else:
        data_dict = query_as_params_to_dict(dict(params))
        query = RecordingsQuery.model_validate(data_dict)
        query.session_ids = playlist_items

    # No list-view marker in the context, so each recording loads its linked issues as it did from this endpoint.
    response = session_recording_api.list_recordings_response(
        recording_listing.list_recordings_from_query(query, user, team=team), context={"get_team": lambda: team}
    )
    return PlaylistRecordingsPage(
        payload=cast(dict[str, JsonValue], response.data), timings_header=response.headers["Server-Timing"]
    )


def _require_project(playlist: Playlist, team_id: int) -> None:
    # Item and viewed writes key on the playlist id alone, so a playlist read for another project must not reach them.
    # A built-in collection belongs to no project and has no rows to write, so its writes stay the no-ops they were.
    if not playlist.is_synthetic and playlist.team_id != team_id:
        raise PlaylistNotFoundError(playlist.short_id)


def _require_pin_target(playlist: Playlist) -> None:
    # Recordings can be pinned only to a saved collection: a built-in one derives its contents, a saved filter queries them.
    if playlist.is_synthetic:
        raise PlaylistWriteRejectedError("Built-in collections don't take pinned recordings.")
    if playlist.type == PlaylistType.FILTERS:
        raise PlaylistWriteRejectedError("Cannot add recordings to a playlist that is type 'filters'.")


def add_recording(*, team_id: int, playlist: Playlist, session_id: str) -> None:
    _require_project(playlist, team_id)
    _require_pin_target(playlist)
    recording, _ = SessionRecording.objects.get_or_create(
        session_id=session_id,
        team_id=team_id,
        defaults={"deleted": False},
    )
    # nosemgrep: idor-lookup-without-team (the playlist came from a team-scoped read)
    _, created = SessionRecordingPlaylistItem.objects.get_or_create(playlist_id=playlist.id, recording=recording)
    if created:
        queue_pinned_recording_metadata([recording], team_id)


def remove_recording(*, team_id: int, playlist: Playlist, session_id: str) -> None:
    _require_project(playlist, team_id)
    playlist_item = SessionRecordingPlaylistItem.objects.get(playlist_id=playlist.id, recording=session_id)
    playlist_item.delete()


def add_recordings(*, team_id: int, playlist: Playlist, session_ids: list[str]) -> int:
    _require_project(playlist, team_id)
    _require_pin_target(playlist)
    added_count = 0
    pinned_recordings: list[SessionRecording] = []
    for session_recording_id in session_ids:
        try:
            recording, _ = SessionRecording.objects.get_or_create(
                session_id=session_recording_id,
                team_id=team_id,
                defaults={"deleted": False},
            )
            # nosemgrep: idor-lookup-without-team (the playlist came from a team-scoped read)
            _, created = SessionRecordingPlaylistItem.objects.get_or_create(
                playlist_id=playlist.id, recording=recording
            )
            if created:
                pinned_recordings.append(recording)
                added_count += 1
        except Exception as e:
            logger.warning(
                "failed_to_add_recording_to_playlist",
                session_recording_id=session_recording_id,
                playlist_id=playlist.short_id,
                error=str(e),
            )

    queue_pinned_recording_metadata(pinned_recordings, team_id)

    logger.info(
        "bulk_recordings_added_to_playlist",
        playlist_id=playlist.short_id,
        added_count=added_count,
        total_requested=len(session_ids),
    )
    return added_count


def remove_recordings(*, team_id: int, playlist: Playlist, session_ids: list[str]) -> int:
    _require_project(playlist, team_id)
    deleted_count = 0
    for session_recording_id in session_ids:
        try:
            playlist_item = SessionRecordingPlaylistItem.objects.get(
                playlist_id=playlist.id, recording=session_recording_id
            )
            playlist_item.delete()
            deleted_count += 1
        except SessionRecordingPlaylistItem.DoesNotExist:
            pass  # Already deleted or never existed

    logger.info(
        "bulk_recordings_deleted_from_playlist",
        playlist_id=playlist.short_id,
        deleted_count=deleted_count,
        total_requested=len(session_ids),
    )
    return deleted_count


def mark_playlist_viewed(
    *, team_id: int, user_id: int, playlist: Playlist, viewed_at: datetime
) -> PlaylistFileSystemEntry:
    _require_project(playlist, team_id)
    # A built-in collection has no row for a viewed mark to reference.
    if not playlist.is_synthetic:
        try:
            with transaction.atomic():
                SessionRecordingPlaylistViewed.objects.create(
                    user_id=user_id,
                    playlist_id=playlist.id,
                    team_id=team_id,
                    viewed_at=viewed_at,
                )
        except IntegrityError:
            # that's okay... if the viewed at clashes then we're ok skipping creation
            pass

    representation = SessionRecordingPlaylist(
        id=playlist.id,
        short_id=playlist.short_id,
        name=playlist.name,
        derived_name=playlist.derived_name,
        type=playlist.type,
        deleted=playlist.deleted,
        created_at=playlist.created_at,
        created_by_id=playlist.created_by_id,
    ).get_file_system_representation()
    return PlaylistFileSystemEntry(
        base_folder=representation.base_folder,
        type=representation.type,
        ref=representation.ref,
        name=representation.name,
        href=representation.href,
        meta=representation.meta,
        should_delete=representation.should_delete,
        surface=representation.surface,
    )
