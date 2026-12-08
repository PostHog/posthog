"""Per-run counts of the checks, written once when a run's data changes, so set-level reads sum a few
rows per run instead of counting checks and brand rows.

`AEORun` is the queue. A writer that changes a run's checks or brand rows asks for its stats with
`request_run_stats`, and `write_run_stats` rewrites them from the fact rows: it deletes the run's rows
and inserts fresh ones in one transaction, under a lock on the run's queue row. A call for a run that
is partial, retried or already current writes the same rows again, so any step may call it, such as a
parallel runner once its last shard finishes. Counters are never incremented per check, so a retried
write cannot count a check twice and shards never contend on one row.
"""

from __future__ import annotations

import uuid
import datetime as dt
from collections.abc import Iterable, Mapping
from typing import Any

from django.db import connection, transaction
from django.db.models import F, Q, QuerySet, Sum
from django.db.models.functions import Lower
from django.utils import timezone

from posthog.exceptions_capture import capture_exception
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.models.team import Team

from products.aeo.backend.facade.contracts import BrandedSegment, BrandKind, BrandStatus
from products.aeo.backend.models import AEOCitationCheck, AEORun, AEORunStat
from products.aeo.backend.scope import CheckScope
from products.aeo.backend.stored_results import bump_data_version, bump_data_version_on_commit

# `own_mentioned` counts what the ranking counts for the project: a citation of an own domain, or a
# brand row of an own brand.
_WRITE_SQL = """
    WITH run_checks AS MATERIALIZED (
        SELECT check_row.id, (check_row.created_at AT TIME ZONE %(timezone)s)::date AS day, check_row.engine,
            check_row.prompt_topic AS topic, check_row.prompt_branded AS branded, check_row.check_failed,
            check_row.cited, check_row.names_brand, check_row.target_best_position
        FROM posthog_aeo_citation_check AS check_row
        WHERE check_row.team_id = %(team_id)s AND check_row.run_id = %(run_id)s::uuid AND check_row.mode = 'web_search'
    ),
    brands AS MATERIALIZED (
        SELECT check_brand.citation_check_id, check_brand.brand_id
        FROM posthog_aeo_check_brand AS check_brand
        JOIN run_checks ON run_checks.id = check_brand.citation_check_id
        WHERE check_brand.team_id = %(team_id)s AND NOT run_checks.check_failed
            AND (check_brand.mentioned OR check_brand.cited)
    ),
    -- The brands of `catalog.own_domains`, read in this statement, after the run is locked.
    own AS (
        SELECT DISTINCT brands.citation_check_id AS id FROM brands
        JOIN posthog_aeo_brand AS brand ON brand.id = brands.brand_id
        WHERE brand.team_id = %(team_id)s AND brand.kind = %(own_kind)s AND brand.status <> %(ignored)s
    )
    INSERT INTO posthog_aeo_run_stat (id, team_id, run_id, day, engine, topic, branded, brand_id, checks, failed,
        cited, mentioned, own_mentioned, position_sum, position_count)
    SELECT gen_random_uuid(), %(team_id)s, %(run_id)s::uuid, day, engine, topic, branded, NULL, count(*),
        count(*) FILTER (WHERE check_failed), count(*) FILTER (WHERE cited),
        count(*) FILTER (WHERE NOT check_failed AND (cited OR names_brand)),
        count(*) FILTER (WHERE NOT check_failed AND (cited OR id IN (SELECT id FROM own))),
        coalesce(sum(target_best_position), 0), count(target_best_position)
    FROM run_checks
    GROUP BY day, engine, topic, branded
    UNION ALL
    SELECT gen_random_uuid(), %(team_id)s, %(run_id)s::uuid, run_checks.day, run_checks.engine, run_checks.topic,
        run_checks.branded, brands.brand_id, 0, 0, 0, count(*), 0, 0, 0
    FROM brands
    JOIN run_checks ON run_checks.id = brands.citation_check_id
    GROUP BY run_checks.day, run_checks.engine, run_checks.topic, run_checks.branded, brands.brand_id
"""


def _stamp_requested(team_id: int, run_ids: list[str] | None = None, *, end: bool = False) -> None:
    """Stamp the runs' `stats_requested_at` with the database's clock, which `write_run_stats` compares it
    with. `now()` would give every statement of a transaction the time the transaction began. The rows are
    locked in one order first, so two passes that stamp the same runs never deadlock."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH locked AS (
                SELECT run_id FROM posthog_aeo_run
                WHERE team_id = %(team_id)s AND (%(run_ids)s::uuid[] IS NULL OR run_id = ANY(%(run_ids)s::uuid[]))
                ORDER BY run_id FOR UPDATE
            )
            UPDATE posthog_aeo_run AS run SET stats_requested_at = clock_timestamp(),
                ended_at = CASE WHEN %(end)s THEN coalesce(run.ended_at, clock_timestamp()) ELSE run.ended_at END
            FROM locked WHERE run.run_id = locked.run_id
            """,
            {"team_id": team_id, "run_ids": run_ids, "end": end},
        )


def register_run(team_id: int, run_id: str) -> None:
    """Enter a run in the queue as it starts. Its stats are asked for while it runs and when it ends."""
    AEORun.objects.for_team(team_id, canonical=True).get_or_create(
        run_id=run_id, defaults={"team_id": resolve_effective_team_id(team_id), "stats_requested_at": timezone.now()}
    )


def request_run_stats(team_id: int, run_ids: Iterable[uuid.UUID | str], *, ended: bool = False) -> None:
    """Ask for the stats of these runs. Call it in the transaction that changes their checks or brand rows:
    the request then commits with the change, and a stats write that locks the runs waits for both."""
    wanted = sorted({str(run_id) for run_id in run_ids})
    if wanted:
        _request(resolve_effective_team_id(team_id), wanted, ended=ended)


def _request(team_id: int, run_ids: list[str], *, ended: bool) -> None:
    # A run from before the queue existed must not enter it alone, or the oldest one would read as the
    # whole history entered, and the runs no pass named would never get stats.
    if _undiscovered(team_id):
        _discover(team_id)
    now = timezone.now()
    AEORun.objects.for_team(team_id, canonical=True).bulk_create(
        [AEORun(run_id=run_id, team_id=team_id, stats_requested_at=now, ended_at=now) for run_id in run_ids],
        ignore_conflicts=True,
    )
    _stamp_requested(team_id, run_ids, end=ended)


def request_all_run_stats(team_id: int) -> None:
    """Ask for the stats of every run of the team, in the transaction of a change to its whole history."""
    mark_all_run_stats_pending(team_id)
    start_stats_pass_on_commit(team_id)


def mark_all_run_stats_pending(team_id: int) -> None:
    """Make every run's stats wait for a rewrite, so reads count the fact rows, without starting a pass.
    For a change whose own delayed task starts the pass when it finishes."""
    team_id = resolve_effective_team_id(team_id)
    if _undiscovered(team_id):
        _discover(team_id)
    _stamp_requested(team_id)


def rollup_run(team_id: int, run_id: str) -> None:
    """The step after a run's last check is written: mark it ended and write its stats. A parallel runner
    calls it once its last shard finishes; calling it again for a partial or retried run is safe."""
    _request(resolve_effective_team_id(team_id), [run_id], ended=True)
    write_run_stats(team_id, run_id)


def write_run_stats(team_id: int, run_id: str, *, invalidate: bool = True) -> bool:
    """Replace the run's stats with ones counted from its checks and brand rows now. Returns False when
    the run is not in the queue. Without `invalidate`, the caller drops the stored results itself."""
    team = Team.objects.only("id", "timezone").get(id=resolve_effective_team_id(team_id))
    with transaction.atomic():
        # Two writes of one run wait for each other here, so neither inserts beside the other's rows.
        run = AEORun.objects.for_team(team.id, canonical=True).select_for_update().filter(run_id=run_id).first()
        if run is None:
            return False
        with connection.cursor() as cursor:
            # Taken before the checks are read: a change that commits after it asks for the stats again later.
            cursor.execute("SELECT clock_timestamp()")
            started = cursor.fetchone()[0]
            cursor.execute("DELETE FROM posthog_aeo_run_stat WHERE team_id = %s AND run_id = %s", [team.id, run_id])
            cursor.execute(
                _WRITE_SQL,
                {
                    "team_id": team.id,
                    "run_id": run_id,
                    "timezone": team.timezone,
                    "own_kind": BrandKind.OWN.value,
                    "ignored": BrandStatus.IGNORED.value,
                },
            )
        AEORun.objects.for_team(team.id, canonical=True).filter(run_id=run_id).update(
            stats_written_at=started, stats_timezone=team.timezone
        )
        if invalidate:
            bump_data_version_on_commit(team.id)
    return True


def _pending(team: Team) -> Q:
    return (
        Q(stats_written_at__isnull=True)
        | Q(stats_written_at__lt=F("stats_requested_at"))
        | ~Q(stats_timezone=team.timezone)
    )


def has_pending_run_stats(team_id: int) -> bool:
    """Whether a run waits for its stats, or the runs from before the queue existed wait to enter it."""
    team = Team.objects.only("id", "timezone").get(id=resolve_effective_team_id(team_id))
    if _undiscovered(team.id):
        return True
    return AEORun.objects.for_team(team.id, canonical=True).filter(_pending(team)).exists()


def _undiscovered(team_id: int) -> bool:
    # Discovery enters every run at once, so the oldest check tells for the whole history.
    oldest = list(
        AEOCitationCheck.objects.for_team(team_id, canonical=True)
        .order_by("created_at", "id")
        .values_list("run_id", flat=True)[:1]
    )
    return bool(oldest) and not AEORun.objects.for_team(team_id, canonical=True).filter(run_id=oldest[0]).exists()


def latest_run_ended_at(team_id: int) -> dt.datetime | None:
    """When the team's latest finished run ended, read from `aeo_run_team_ended_idx`."""
    return (
        AEORun.objects.for_team(resolve_effective_team_id(team_id), canonical=True)
        .filter(ended_at__isnull=False)
        .order_by("-ended_at")
        .values_list("ended_at", flat=True)
        .first()
    )


def request_open_run_stats(team_id: int, *, run_live: bool) -> None:
    """Ask again for the stats of the runs that have not ended, so a long run shows its checks before it
    ends. Without a live run, such a run was stopped before its last step, and it is marked ended."""
    team_id = resolve_effective_team_id(team_id)
    open_runs = AEORun.objects.for_team(team_id, canonical=True).filter(ended_at__isnull=True)
    run_ids = [str(run_id) for run_id in open_runs.values_list("run_id", flat=True)]
    if run_ids:
        _stamp_requested(team_id, run_ids, end=not run_live)


def write_pending_run_stats(team_id: int, *, deadline: dt.datetime | None = None) -> int:
    """Write the stats of every run that waits for them, oldest first, and return how many it wrote. Each
    run is its own transaction, so a pass that its task's time limit stops resumes with the next run."""
    team = Team.objects.only("id", "timezone").get(id=resolve_effective_team_id(team_id))
    if _undiscovered(team.id):
        _discover(team.id)
    written = 0
    pending = AEORun.objects.for_team(team.id, canonical=True).filter(_pending(team)).order_by("stats_requested_at")
    try:
        for run_id in list(pending.values_list("run_id", flat=True)):
            if deadline is not None and timezone.now() >= deadline:
                break
            written += write_run_stats(team.id, str(run_id), invalidate=False)
    finally:
        # Once, not per run: reads count the fact rows until the last run is written, and a drop after each
        # run would throw away those results while they are still right.
        if written:
            bump_data_version(team.id)
    return written


def _discover(team_id: int) -> None:
    """Enter every run of the team's history in the queue, as ended runs whose stats wait."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO posthog_aeo_run (run_id, team_id, ended_at, stats_requested_at, stats_timezone)
            SELECT DISTINCT run_id, team_id, now(), now(), ''
            FROM posthog_aeo_citation_check WHERE team_id = %s
            ON CONFLICT (run_id) DO NOTHING
            """,
            [team_id],
        )


def ready(team_id: int, *, timezone_name: str) -> bool:
    """Whether every run's stats are current, so a read can sum them. While a run is open, or any run's
    stats wait for a rewrite, the read counts the fact rows instead: part of every response comes from the
    fact rows, and stats that leave a run out or count it as it was would not add up with them."""
    team = Team.objects.only("id", "timezone").get(id=resolve_effective_team_id(team_id))
    # The stats count days in the timezone of the team that owns them. A child environment can read in its own.
    if timezone_name != team.timezone:
        return False
    if _undiscovered(team.id):
        return False
    return not (
        AEORun.objects.for_team(team.id, canonical=True).filter(Q(ended_at__isnull=True) | _pending(team)).exists()
    )


def start_stats_pass_on_commit(team_id: int) -> None:
    """Start the stats pass once the transaction commits, so stats a change made stale are rewritten at
    once rather than at the next sweep."""

    def enqueue() -> None:
        # The tasks module imports this one.
        from products.aeo.backend.tasks.tasks import write_aeo_run_stats_task  # noqa: PLC0415

        try:
            write_aeo_run_stats_task.delay(team_id)
        except Exception as error:
            # The pending-pass sweep finds the runs and starts the pass.
            capture_exception(error, {"team_id": team_id})

    transaction.on_commit(enqueue)


def _in_scope(team_id: int, scope: CheckScope, since: dt.date, until: dt.date) -> QuerySet[AEORunStat]:
    rows = AEORunStat.objects.for_team(team_id).filter(day__gte=since, day__lte=until)
    if scope.segment != BrandedSegment.ALL:
        rows = rows.filter(branded=scope.segment == BrandedSegment.BRANDED)
    if scope.engine is not None:
        rows = rows.filter(engine=scope.engine)
    if scope.topic is not None:
        rows = rows.filter(topic__iexact=scope.topic)
    return rows


def check_slices(team_id: int, *, scope: CheckScope, since: dt.date, until: dt.date) -> list[Mapping[str, Any]]:
    """The checks' counts from `since` to `until`, both days included, summed over the runs, per day,
    engine, topic and branded side. `scope.current_prompts` cannot be read here."""
    return list(
        _in_scope(team_id, scope, since, until)
        .filter(brand_id__isnull=True)
        # The key comes from the database, so it matches the keys the other reads group by.
        .values("day", "engine", "topic", "branded", topic_key=Lower("topic"))
        .annotate(
            checks=Sum("checks"),
            failed=Sum("failed"),
            cited=Sum("cited"),
            mentioned=Sum("mentioned"),
            own_mentioned=Sum("own_mentioned"),
            position_sum=Sum("position_sum"),
            position_count=Sum("position_count"),
        )
        .order_by()
    )


def brand_days(
    team_id: int, *, brand_ids: list[uuid.UUID], scope: CheckScope, since: dt.date, until: dt.date
) -> dict[tuple[uuid.UUID | None, dt.date], int]:
    """Per brand and day, the answers that name or cite the brand."""
    if not brand_ids:
        return {}
    rows = (
        _in_scope(team_id, scope, since, until)
        .filter(brand_id__in=brand_ids)
        .values("brand_id", "day")
        .annotate(mentioned=Sum("mentioned"))
        .order_by()
    )
    return {(row["brand_id"], row["day"]): row["mentioned"] for row in rows}
