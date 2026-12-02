from __future__ import annotations

import heapq
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import is_dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Optional, cast
from zoneinfo import ZoneInfo

from django.contrib.postgres.fields import ArrayField
from django.db import IntegrityError, connections, models, router, transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone

from posthog.models.file_system.agent_history import AgentFileAccess
from posthog.models.file_system.constants import DEFAULT_SURFACE, surface_q
from posthog.models.file_system.file_system import FileSystem
from posthog.models.file_system.file_system_representation import FileSystemRepresentation
from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.team import Team
from posthog.models.utils import UUIDModel, uuid7

if TYPE_CHECKING:
    from posthog.models.user import User

VIEW_DAYS_KEPT = 35
FRECENCY_HALF_LIFE_DAYS = 14


def view_days_score(view_days: Collection[date], today: date) -> float:
    return sum(
        0.5 ** ((today - day).days / FRECENCY_HALF_LIFE_DAYS)
        for day in set(view_days)
        if 0 <= (today - day).days < VIEW_DAYS_KEPT
    )


class FileSystemViewLog(UUIDModel):
    team = models.ForeignKey("Team", on_delete=models.CASCADE)
    user = models.ForeignKey("User", on_delete=models.CASCADE)
    type = models.CharField(max_length=150)
    ref = models.CharField(max_length=200)
    viewed_at = models.DateTimeField(default=timezone.now)
    # Product surface this view belongs to (e.g. "web", "desktop"). NULL == DEFAULT_SURFACE.
    # Not part of the unique constraint below: a (type, ref) item is exclusive to one surface,
    # so (team, user, type, ref) already identifies a view uniquely. The column only lets us
    # filter Recents to a single surface without joining back to FileSystem.
    surface = models.CharField(max_length=100, null=True, blank=True)
    view_days = ArrayField(models.DateField(), null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["team", "user", "-viewed_at"], name="posthog_fsvl_recent_user_views"),
            models.Index(fields=["team", "type", "ref", "-viewed_at"], name="posthog_fsvl_recent_item_views"),
        ]
        constraints = [
            models.UniqueConstraint(fields=("team", "user", "type", "ref"), name="posthog_fsvl_unique_user_item")
        ]


class FileSystemAgentViewLog(UUIDModel, TeamScopedRootMixin):
    team = models.ForeignKey("Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    user = models.ForeignKey("User", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    type = models.CharField(max_length=150)
    ref = models.CharField(max_length=200)
    viewed_at = models.DateTimeField(default=timezone.now)
    surface = models.CharField(max_length=100, default=DEFAULT_SURFACE)
    view_days = ArrayField(models.DateField(), default=list)

    class Meta:
        indexes = [
            models.Index(fields=["team", "user", "-viewed_at"], name="posthog_fsavl_recent_views"),
            models.Index(fields=["team", "type", "ref"], name="posthog_fsavl_item_views"),
        ]
        constraints = [
            models.UniqueConstraint(fields=("team", "user", "type", "ref"), name="posthog_fsavl_unique_user_item")
        ]


def log_agent_file_system_view(
    *, user_id: int, team_id: int, file_type: str, ref: str, surface: str, viewed_at: datetime | None = None
) -> None:
    database = connections[router.db_for_write(FileSystemAgentViewLog)]
    table = database.ops.quote_name(FileSystemAgentViewLog._meta.db_table)
    team_table = database.ops.quote_name(Team._meta.db_table)
    with database.cursor() as cursor:
        cursor.execute(
            f"""
            INSERT INTO {table} AS stored (id, team_id, user_id, type, ref, viewed_at, surface, view_days)
            SELECT %(id)s, team.id, %(user_id)s, %(type)s, %(ref)s, %(viewed_at)s, %(surface)s,
                ARRAY[(%(viewed_at)s AT TIME ZONE COALESCE(NULLIF(team.timezone, ''), 'UTC'))::date]
            FROM {team_table} AS requested
            JOIN {team_table} AS team ON team.id = COALESCE(requested.parent_team_id, requested.id)
            WHERE requested.id = %(team_id)s
            ON CONFLICT (team_id, user_id, type, ref) DO UPDATE SET
                viewed_at = GREATEST(stored.viewed_at, EXCLUDED.viewed_at),
                surface = CASE WHEN EXCLUDED.viewed_at >= stored.viewed_at THEN EXCLUDED.surface ELSE stored.surface END,
                view_days = ARRAY(
                    SELECT DISTINCT day FROM unnest(stored.view_days || EXCLUDED.view_days) AS day
                    WHERE day > GREATEST(EXCLUDED.view_days[1], stored.view_days[cardinality(stored.view_days)])
                        - %(days_kept)s
                    ORDER BY day
                )
            """,
            {
                "id": uuid7(),
                "team_id": team_id,
                "user_id": user_id,
                "type": file_type,
                "ref": ref,
                "viewed_at": viewed_at or timezone.now(),
                "surface": surface,
                "days_kept": VIEW_DAYS_KEPT,
            },
        )


@receiver(post_delete, sender=FileSystem)
def _drop_view_logs_when_file_deleted(sender: type[FileSystem], instance: FileSystem, **kwargs: object) -> None:
    # When a file (not a folder or shortcut) is removed, drop the matching view logs so
    # the Recents sidebar can't surface a dead reference. Shortcuts share (type, ref) with
    # their canonical file, so we only act when the canonical row is gone.
    if not instance.ref or instance.type == "folder" or instance.shortcut:
        return
    surface = instance.surface or DEFAULT_SURFACE
    if (
        FileSystem.objects.filter(surface_q(surface), team_id=instance.team_id, type=instance.type, ref=instance.ref)
        .exclude(shortcut=True)
        .exists()
    ):
        return
    FileSystemViewLog.objects.filter(
        surface_q(surface), team_id=instance.team_id, type=instance.type, ref=instance.ref
    ).delete()
    FileSystemAgentViewLog.objects.for_team(instance.team_id).filter(
        surface=surface, team_id=instance.team_id, type=instance.type, ref=instance.ref
    ).delete()


def log_file_system_view(
    *,
    user: Optional[User],
    obj: FileSystemRepresentation | object,
    team_id: Optional[int] = None,
    viewed_at: Optional[datetime] = None,
) -> None:
    if user is None or not getattr(user, "is_authenticated", False):
        return

    resolved = resolve_representation(obj, team_id=team_id)
    if resolved is None:
        return

    resolved_team_id, representation = resolved

    now = viewed_at or timezone.now()

    # The (team, user, type, ref) unique constraint allows one view-log row per item, so surface
    # is not part of the lookup. The same (type, ref) can exist in more than one surface, so we
    # refresh `surface` on every view: the row reflects the most recent view's surface, keeping
    # Recents (filtered per-surface) and the delete-cleanup signal accurate. Legacy rows are NULL (== web).
    update_kwargs = {
        "team_id": resolved_team_id,
        "user_id": user.id,
        "type": representation.type,
        "ref": str(representation.ref),
    }
    surface = getattr(representation, "surface", DEFAULT_SURFACE)
    team_timezone = Team.objects.filter(id=resolved_team_id).values_list("timezone", flat=True).first()
    day = now.astimezone(ZoneInfo(team_timezone or "UTC")).date()

    if _record_view(update_kwargs, viewed_at=now, surface=surface, day=day):
        return

    try:
        with transaction.atomic():
            FileSystemViewLog.objects.create(viewed_at=now, surface=surface, view_days=[day], **update_kwargs)
    except IntegrityError:
        # Another request may have created the row after our update attempt.
        _record_view(update_kwargs, viewed_at=now, surface=surface, day=day)


def _record_view(lookup: dict[str, object], *, viewed_at: datetime, surface: str, day: date) -> bool:
    with transaction.atomic():
        row = FileSystemViewLog.objects.select_for_update().filter(**lookup).values_list("id", "view_days").first()
        if row is None:
            return False
        log_id, known_days = row
        view_days = sorted({d for d in [*(known_days or []), day] if d > day - timedelta(days=VIEW_DAYS_KEPT)})
        FileSystemViewLog.objects.filter(id=log_id).update(viewed_at=viewed_at, surface=surface, view_days=view_days)
        return True


def recent_view_logs(
    *,
    team_id: int,
    user_id: int,
    surface: str = DEFAULT_SURFACE,
    type: Optional[str] = None,
    exclude_types: Optional[Collection[str]] = None,
    limit: Optional[int] = None,
    descending: bool = True,
) -> QuerySet[FileSystemViewLog]:
    """A user's view-log rows for one surface, newest first by default.

    Served end-to-end by the ``(team, user, -viewed_at)`` index: no join to FileSystem and no
    sort on a computed column. This is the single query behind both Recents and the per-scene
    "last viewed" markers. ``descending=False`` orders oldest-first; the slice then happens at the
    query level so ``limit`` always returns the globally oldest/newest rows, never a re-sorted page.
    """
    queryset = FileSystemViewLog.objects.filter(surface_q(surface), team_id=team_id, user_id=user_id)
    if type is not None:
        queryset = queryset.filter(type=type)
    if exclude_types:
        queryset = queryset.exclude(type__in=list(exclude_types))
    queryset = queryset.order_by("-viewed_at" if descending else "viewed_at")
    if limit is not None:
        queryset = queryset[:limit]
    return queryset


ViewDayRow = tuple[str, str, datetime, list[date] | None]


def _merge_view_day_rows(browser: Iterable[ViewDayRow], agent: Sequence[ViewDayRow]) -> Iterator[ViewDayRow]:
    merged: dict[tuple[str, str], tuple[datetime, set[date]]] = {}
    for row_type, ref, viewed_at, days in agent:
        key = (row_type, ref)
        latest, known_days = merged.get(key, (viewed_at, set()))
        known_days.update(days or [])
        merged[key] = (max(latest, viewed_at), known_days)
    for row_type, ref, viewed_at, days in browser:
        latest, known_days = merged.pop((row_type, ref), (viewed_at, set()))
        yield row_type, ref, max(latest, viewed_at), list(known_days | set(days or []))
    for (row_type, ref), (viewed_at, merged_days) in merged.items():
        yield row_type, ref, viewed_at, list(merged_days)


def get_recent_file_system_items(
    *,
    team_id: int,
    user_id: int,
    surface: str = DEFAULT_SURFACE,
    limit: Optional[int] = None,
    exclude_types: Optional[Sequence[str]] = ("folder",),
    file_system_queryset: Optional[QuerySet[FileSystem]] = None,
    descending: bool = True,
    frequent_on: date | None = None,
    agent_accesses: Sequence[AgentFileAccess] | None = None,
) -> list[FileSystem]:
    """Recently-viewed FileSystem rows for a user, newest first by default.

    View-log-first: read the recent ``(type, ref)`` keys from the indexed view log, then hydrate
    the canonical FileSystem rows for exactly those keys. This replaces a left join plus an
    ``ORDER BY`` on a computed ``last_viewed_at`` column, which forced a full scan and sort of the
    team's entire tree on every homepage/search load.

    ``file_system_queryset`` lets callers pre-scope the hydration (e.g. apply access control)
    before the ``(type, ref)`` keys are matched. ``descending`` is threaded down to the view-log
    query so the ``limit`` slice picks the globally oldest/newest views, not a re-sorted page.
    """
    entries = (
        (
            file_system_queryset
            if (frequent_on is not None or agent_accesses is not None) and file_system_queryset is not None
            else FileSystem.objects.all()
        )
        .filter(surface_q(surface), team_id=team_id, type=OuterRef("type"), ref=OuterRef("ref"))
        .exclude(shortcut=True)
    )
    log_queryset = recent_view_logs(
        team_id=team_id,
        user_id=user_id,
        surface=surface,
        exclude_types=exclude_types,
        descending=descending,
    ).filter(Exists(entries))
    agent_records: list[ViewDayRow] = []
    if agent_accesses:
        agent_filter = Q()
        for access in agent_accesses:
            agent_filter |= Q(type=access.type, ref=access.ref)
        permitted_keys = set(
            (file_system_queryset if file_system_queryset is not None else FileSystem.objects.all())
            .filter(surface_q(surface), team_id=team_id)
            .filter(agent_filter)
            .exclude(shortcut=True)
            .exclude(type__in=exclude_types or [])
            .values_list("type", "ref")
        )
        agent_records = [
            (access.type, access.ref, access.viewed_at, list(access.view_days))
            for access in agent_accesses
            if (access.type, access.ref) in permitted_keys
        ]
    if frequent_on is not None:
        since = timezone.now() - timedelta(days=VIEW_DAYS_KEPT)
        frequent_logs = (
            log_queryset.filter(viewed_at__gte=since).order_by().values_list("type", "ref", "viewed_at", "view_days")
        )
        records = (
            _merge_view_day_rows(frequent_logs.iterator(), agent_records) if agent_records else frequent_logs.iterator()
        )
        candidates = (
            (row_type, ref, viewed_at, view_days_score(days, frequent_on))
            for row_type, ref, viewed_at, known_days in records
            if len(days := {day for day in known_days or [] if 0 <= (frequent_on - day).days < VIEW_DAYS_KEPT}) >= 2
        )
        ranked = heapq.nlargest(limit or 20, candidates, key=lambda row: (row[3], row[2], row[0], row[1]))
        log_rows = [(row_type, ref, viewed_at) for row_type, ref, viewed_at, _ in ranked]
    else:
        if limit is not None:
            log_queryset = log_queryset[:limit]
        browser_rows = list(log_queryset.values_list("type", "ref", "viewed_at"))
        if agent_accesses is not None:
            log_rows = sorted(
                [
                    (row_type, ref, viewed_at)
                    for row_type, ref, viewed_at, _ in _merge_view_day_rows(
                        ((row_type, ref, viewed_at, None) for row_type, ref, viewed_at in browser_rows),
                        agent_records,
                    )
                ],
                key=lambda row: (row[2], row[0], row[1]),
                reverse=descending,
            )
            if limit is not None:
                log_rows = log_rows[:limit]
        else:
            log_rows = browser_rows
    if not log_rows:
        return []

    # The (team, user, type, ref) unique constraint guarantees one row per key, so no dedup needed.
    key_filter = Q()
    for row_type, row_ref, _ in log_rows:
        key_filter |= Q(type=row_type, ref=row_ref)

    base_queryset = (
        file_system_queryset
        if file_system_queryset is not None
        else FileSystem.objects.filter(surface_q(surface), team_id=team_id)
    )
    rows_by_key: dict[tuple[str, Optional[str]], FileSystem] = {
        (row.type, row.ref): row
        for row in base_queryset.filter(key_filter).exclude(shortcut=True).select_related("created_by")
    }

    ordered: list[FileSystem] = []
    for row_type, row_ref, viewed_at in log_rows:
        row = rows_by_key.get((row_type, row_ref))
        if row is not None:
            row.last_viewed_at = viewed_at  # type: ignore[attr-defined]
            ordered.append(row)
    return ordered


def resolve_representation(
    obj: FileSystemRepresentation | object,
    *,
    team_id: Optional[int] = None,
) -> tuple[int, FileSystemRepresentation] | None:
    if isinstance(obj, FileSystemRepresentation):
        if team_id is None:
            raise ValueError("Team id must be provided when using a FileSystemRepresentation directly.")
        return team_id, obj

    if hasattr(obj, "get_file_system_representation"):
        team = getattr(obj, "team", None)
        if team is None:
            return None
        representation = cast(FileSystemRepresentation, obj.get_file_system_representation())
        return team.id, representation

    if is_dataclass(obj) and isinstance(obj, FileSystemRepresentation):
        if team_id is None:
            raise ValueError("Team id must be provided when using a FileSystemRepresentation directly.")
        return team_id, obj

    return None
