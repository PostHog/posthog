"""Run-history tools: read access to past `SignalScoutRun` rows for the team.

These are the agent's window into what previous runs concluded. Used for best-effort
dedupe ("have I seen this hypothesis recently?") and continuity ("what was I
working on yesterday?"). Strictly team-scoped — no cross-team reads.

`SignalScoutRun` is a thin bridge to `tasks.TaskRun`: status, timestamps, and
error all flow from the linked TaskRun via `select_related("task_run")`. The
scout-owned content on the row itself is `summary` — the one-paragraph close-out
the agent emits at end_turn, used as the dedupe key for runs that didn't emit any
findings (and so left no `Signal` row to query against) — plus the
`emitted_count` / `emitted_finding_ids` emit tally bumped post-success by
`emit_finding`. Findings are recoverable as emitted `Signal` rows keyed by
`source_id = run:<run_id>:finding:<finding_id>`.
"""

from __future__ import annotations

import json
import hashlib
from collections.abc import Collection, Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.db import connection, models
from django.db.models import Count, Q
from django.utils import timezone

import structlog
from croniter import CroniterError, croniter

from products.signals.backend.models import SignalReport, SignalScoutConfig, SignalScoutMessage, SignalScoutRun
from products.signals.backend.scout_harness.limits import MAX_ENABLED_SCOUTS_PER_TEAM
from products.tasks.backend.facade import api as tasks_facade

logger = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from products.tasks.backend.models import TaskRun

# Defensive caps so a runaway agent loop can't pull thousands of rows in one call.
DEFAULT_RUN_SEARCH_LIMIT = 20
MAX_RUN_SEARCH_LIMIT = 100

# A run list row carries this much of the summary, so a default page fits in one agent tool result.
# `summary` has no upper bound, and a few long ones would otherwise push the trailing rows out.
RUN_SUMMARY_LEAD_CHARS = 600

# The columns `_to_summary` reads, so the run reads skip the large TaskRun JSON columns (`output`,
# `artifacts`, `state`). Add a field here when `_to_summary` reads it, or each row costs one more query.
RUN_SUMMARY_FIELDS = (
    "id",
    "skill_name",
    "skill_version",
    "created_at",
    "summary",
    "emitted_count",
    "emitted_finding_ids",
    "emitted_report_ids",
    "edited_report_ids",
    "metadata",
    "total_spend",
    "task_run__id",
    "task_run__task_id",
    "task_run__status",
    "task_run__created_at",
    "task_run__completed_at",
    "task_run__error_message",
)

# The per-scout run window backing the inbox scout surfaces. 100 runs covers four days for an hourly
# scout and the whole staleness guard for a daily one — the point being that both get enough history
# to judge, which a single fleet-wide time window can't do.
DEFAULT_RUNS_PER_SCOUT = 100
MAX_RUNS_PER_SCOUT = 100

# The staleness guard, so a scout that stopped running doesn't render its last runs as current.
# `..._MAX_AGE_DAYS` is a floor rather than a fixed cutoff: `run_interval_minutes` allows up to
# 43200 (30 days), which is the floor exactly, so a scout on the slowest supported cadence would
# have its whole history cut the moment dispatch slipped by a minute. Each scout's own cadence
# extends its lookback to `STALENESS_INTERVAL_MULTIPLE` runs' worth, capped at the ceiling.
DEFAULT_RUNS_PER_SCOUT_MAX_AGE_DAYS = 30
MAX_RUNS_PER_SCOUT_MAX_AGE_DAYS = 365
STALENESS_INTERVAL_MULTIPLE = 3
# A cron schedule has no interval to read, so sample its next few gaps and take the widest — a
# monthly cron reads as ~31 days, a weekday-only one as the weekend gap.
CRON_GAP_SAMPLES = 4

# Part of every `runs_version`. Bump it when `_to_summary` changes its output, so a client that
# holds a body in the old shape fetches the new one.
RUNS_VERSION_SCHEMA = 3

# Runaway guard on the fan-out of the per-scout probe. Deliberately a limit on *scouts* rather than
# on rows: capping rows after the per-scout ranking would drop the slowest scouts' history, which is
# the exact crowd-out this query exists to remove. A scout that makes the cut gets its full history.
#
# Sized well past `MAX_ENABLED_SCOUTS_PER_TEAM` rather than equal to it, because the probe covers
# paused configs too — the roster renders a paused scout's history like any other. An enabled-sized
# bound dropped a large project's paused scouts in alphabetical order, so their cards read "No runs
# yet" beside a cost line proving they had run. Rows stay bounded by the enabled cap in practice:
# only an enabled scout produces new runs, and a paused scout's last ones age out of the staleness
# guard.
# A project may also raise its own enabled cap through the `signals-scout` flag, so this stays a
# fixed guard rather than tracking that per-project value: the roster must not start truncating
# because a flag edit moved a number, and a truncation is logged with the names it dropped.
MAX_SCOUTS_PER_RUNS_QUERY = 10 * MAX_ENABLED_SCOUTS_PER_TEAM

# How many scouts one probe statement covers. A large fleet costs more statements rather than one
# statement whose VALUES list and LATERAL fan-out grow with the bound above.
SCOUTS_PER_RUNS_PROBE = MAX_ENABLED_SCOUTS_PER_TEAM

# The "Scout findings" callout summary tallies findings over a fixed lookback window. The default
# window, the run cap, and the report cap mirror the cloud/desktop frontend
# (`SCOUT_RUNS_WINDOW_HOURS = 72` / `MAX_FLEET_EMITTED_RUNS = 120` / `MAX_FLEET_TOUCHED_REPORTS = 50`)
# so the callout counts match the set the findings page renders; the max window bounds a
# pathological lookback.
DEFAULT_FINDINGS_WINDOW_HOURS = 72
MAX_FINDINGS_WINDOW_HOURS = 168
FLEET_FINDINGS_SUMMARY_RUN_CAP = 120
FLEET_FINDINGS_SUMMARY_REPORT_CAP = 50
# The completion-time sort has no index, so it only ranks this many of the newest output runs by
# `created_at`. The slack over the run cap keeps a run that completes after newer runs in the set.
FLEET_FINDINGS_SUMMARY_CANDIDATE_RUNS = 2 * FLEET_FINDINGS_SUMMARY_RUN_CAP


class RunStatusFilter(models.TextChoices):
    """The run states `search_recent_runs` filters on, each covering the TaskRun statuses the inbox
    shows under one label. A cancelled run reads as failed there, and a run that has not started as queued."""

    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed or cancelled"
    RUNNING = "running", "Running"
    QUEUED = "queued", "Queued or not started"


RUN_STATUS_FILTERS: dict[str, tuple[str, ...]] = {
    RunStatusFilter.COMPLETED: (tasks_facade.TaskRunStatus.COMPLETED,),
    RunStatusFilter.FAILED: (tasks_facade.TaskRunStatus.FAILED, tasks_facade.TaskRunStatus.CANCELLED),
    RunStatusFilter.RUNNING: (tasks_facade.TaskRunStatus.IN_PROGRESS,),
    RunStatusFilter.QUEUED: (tasks_facade.TaskRunStatus.QUEUED, tasks_facade.TaskRunStatus.NOT_STARTED),
}

# `failure_reason` is the concise, list-safe derived signal; `error` carries the full
# `TaskRun.error_message`. Bound the derived reason so it stays cheap to scan in bulk.
MAX_FAILURE_REASON_LENGTH = 500


@dataclass(frozen=True)
class RunSummary:
    """Lightweight projection of a run row — what's needed to scan and pick one."""

    run_id: str
    skill_name: str
    skill_version: int
    status: str
    # `created_at` is the bridge row's own timestamp — the field `search_recent_runs`
    # filters and orders on, hence the cursor key for walking past the result cap.
    # `started_at` is the linked TaskRun's creation time and can differ slightly.
    created_at: str
    started_at: str
    completed_at: str | None
    summary: str
    emitted_count: int = 0
    emitted_finding_ids: list[str] = field(default_factory=list)
    # Reports authored via the `emit_report` channel — separate from `emitted_count`/`emitted_finding_ids`
    # (which count weak `emit_signal` findings), so a run that only authored a report still reads as
    # having emitted something.
    emitted_report_ids: list[str] = field(default_factory=list)
    # Reports this run *mutated* via the `edit_report` channel (rewrote title/summary and/or appended a
    # note), deduped. Distinct from `emitted_report_ids`: edit can target any inbox report, so these are
    # generally not reports the run authored. Lets "which reports did this run edit?" be a column lookup.
    edited_report_ids: list[str] = field(default_factory=list)
    # Messages this run sent through its scout's routes. Queued, dry-run and dropped messages are not sends.
    sent_message_count: int = 0
    task_id: str | None = None
    task_run_id: str | None = None
    task_url: str | None = None
    # `error` is the full `TaskRun.error_message`; `failure_reason` is the concise derived
    # one-liner. Both are surfaced only for failed/cancelled runs — null otherwise (incl. success).
    error: str | None = None
    failure_reason: str | None = None
    # Scout-owned per-run context: runner-stamped keys from run creation (today: the routed model
    # triple `model` / `runtime_adapter` / `reasoning_effort`) plus the nested `derived` map of
    # harness-computed run flags written at finalize. Empty for default-model runs that never
    # finalized, and for rows predating the column.
    metadata: dict[str, Any] = field(default_factory=dict)
    total_spend: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RunDetail:
    """Full run row — call `get_run` to fetch this when a `RunSummary` looks relevant.

    Same fields as `RunSummary` today; kept distinct so future detail-only
    extensions (linked Signal rows, LLMA token-cost join) can land here without
    bloating the list projection.
    """

    run_id: str
    skill_name: str
    skill_version: int
    status: str
    created_at: str
    started_at: str
    completed_at: str | None
    summary: str
    emitted_count: int = 0
    emitted_finding_ids: list[str] = field(default_factory=list)
    # Reports authored via the `emit_report` channel — separate from `emitted_count`/`emitted_finding_ids`
    # (which count weak `emit_signal` findings), so a run that only authored a report still reads as
    # having emitted something.
    emitted_report_ids: list[str] = field(default_factory=list)
    # Reports this run *mutated* via the `edit_report` channel (rewrote title/summary and/or appended a
    # note), deduped. Distinct from `emitted_report_ids`: edit can target any inbox report, so these are
    # generally not reports the run authored. Lets "which reports did this run edit?" be a column lookup.
    edited_report_ids: list[str] = field(default_factory=list)
    # Messages this run sent through its scout's routes. Queued, dry-run and dropped messages are not sends.
    sent_message_count: int = 0
    task_id: str | None = None
    task_run_id: str | None = None
    task_url: str | None = None
    # `error` is the full `TaskRun.error_message`; `failure_reason` is the concise derived
    # one-liner. Both are surfaced only for failed/cancelled runs — null otherwise (incl. success).
    error: str | None = None
    failure_reason: str | None = None
    # Scout-owned per-run context: runner-stamped keys from run creation (today: the routed model
    # triple `model` / `runtime_adapter` / `reasoning_effort`) plus the nested `derived` map of
    # harness-computed run flags written at finalize. Empty for default-model runs that never
    # finalized, and for rows predating the column.
    metadata: dict[str, Any] = field(default_factory=dict)
    total_spend: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_summary_lead(summary: str | None) -> str:
    """The start of a run summary on one line, cut at a word and ended with `…` when it is longer."""
    text = " ".join((summary or "").split())
    if len(text) <= RUN_SUMMARY_LEAD_CHARS:
        return text
    return text[:RUN_SUMMARY_LEAD_CHARS].rsplit(" ", 1)[0] + "…"


def search_recent_runs(
    *,
    team_id: int,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    before_id: UUID | None = None,
    text: str | None = None,
    emitted: bool | None = None,
    touched_report: bool | None = None,
    status: str | None = None,
    skill_name: str | None = None,
    skill_version: int | None = None,
    limit: int = DEFAULT_RUN_SEARCH_LIMIT,
    exclude_skill_names: Collection[str] = (),
) -> list[RunSummary]:
    """Return the most recent runs for a team, newest first.

    `date_from` / `date_to` are a half-open time window on `created_at` (the
    bridge-row insert timestamp, which fires right after `MultiTurnSession.start`)
    — `created_at >= date_from` and `created_at < date_to`. Pass `date_to` to walk
    backwards past the result cap on subsequent calls (cursor-style iteration).
    `before_id` turns that cursor into `(created_at, id)`: runs at exactly `date_to` with a
    smaller id are kept too, so runs sharing a timestamp at a page boundary are not skipped.
    `text` is a case-insensitive substring match on the agent's end-of-run
    `summary` — the primary dedupe path for runs that didn't emit findings.
    `emitted` filters on output: `True` keeps only runs that emitted at least one finding,
    authored a report, or edited one, `False` keeps only runs that did none of those; omit it for
    both. `touched_report` narrows to runs that authored or edited a report (`True`) or did
    neither (`False`). `status` keeps one of the run states in `RUN_STATUS_FILTERS`.
    `skill_name` is an exact-match filter that narrows the dump to
    a single scout — the primary scoping path for a specialist deduping against its
    own past work; pair it with `skill_version` to pin a specific version.
    `exclude_skill_names` drops those scouts' runs before the limit applies, so a caller's own
    runs can't fill the page of a fleet-wide search. Results are capped at `MAX_RUN_SEARCH_LIMIT`.
    """
    clamped_limit = _clamp_limit(limit)
    qs = (
        SignalScoutRun.objects.filter(team_id=team_id)
        .exclude(metadata__has_key="scout_trial")
        .select_related("task_run")
        .only(*RUN_SUMMARY_FIELDS)
        .order_by("-created_at", "-id")
    )
    if date_from is not None:
        qs = qs.filter(created_at__gte=date_from)
    if exclude_skill_names:
        qs = qs.exclude(skill_name__in=list(exclude_skill_names))
    if date_to is not None:
        if before_id is not None:
            qs = qs.filter(Q(created_at__lt=date_to) | Q(created_at=date_to, id__lt=before_id))
        else:
            qs = qs.filter(created_at__lt=date_to)
    if text:
        qs = qs.filter(summary__icontains=text)
    # Null and [] report lists both read as empty.
    authored_a_report = ~Q(emitted_report_ids=[]) & ~Q(emitted_report_ids__isnull=True)
    edited_a_report = ~Q(edited_report_ids=[]) & ~Q(edited_report_ids__isnull=True)
    if emitted is not None:
        produced_output = Q(emitted_count__gt=0) | authored_a_report | edited_a_report
        qs = qs.filter(produced_output if emitted else ~produced_output)
    if touched_report is not None:
        touched = authored_a_report | edited_a_report
        qs = qs.filter(touched if touched_report else ~touched)
    if status is not None:
        qs = qs.filter(task_run__status__in=RUN_STATUS_FILTERS[status])
    if skill_name:
        qs = qs.filter(skill_name=skill_name)
    if skill_version is not None:
        qs = qs.filter(skill_version=skill_version)
    qs = qs[:clamped_limit]
    return _hydrate_summaries([_to_summary(row, team_id=team_id) for row in qs], team_id=team_id)


def _schedule_gap_minutes(config: SignalScoutConfig) -> int:
    """How long this scout is expected to go between runs, in minutes.

    A cron schedule has no interval field, so sample its next few occurrences and take the widest
    gap — an irregular expression (weekdays only, monthly) has to be judged by its longest quiet
    stretch, not its shortest. Falls back to the rolling interval when the expression can't be read.
    """
    if not config.run_cron_schedule:
        return config.run_interval_minutes
    try:
        iterator = croniter(config.run_cron_schedule, timezone.now())
        previous: datetime = iterator.get_next(datetime)
        widest = 0.0
        for _ in range(CRON_GAP_SAMPLES):
            occurrence: datetime = iterator.get_next(datetime)
            widest = max(widest, (occurrence - previous).total_seconds() / 60)
            previous = occurrence
        return int(widest) or config.run_interval_minutes
    except (CroniterError, ValueError):
        # A stored expression the coordinator can't read either — the scout isn't running on it,
        # so its rolling interval is the honest estimate.
        return config.run_interval_minutes


def _staleness_cutoff(config: SignalScoutConfig, *, now: datetime, floor_days: int) -> datetime:
    """The oldest run worth showing for this scout.

    Cadence-aware on purpose: a fixed cutoff at the floor would erase the entire history of a scout
    on the slowest supported cadence (`run_interval_minutes` allows exactly 43200, i.e. the 30-day
    default), or on a monthly cron, the moment dispatch slipped past it — reporting "no runs" for a
    scout running exactly as configured.
    """
    cadence_days = (_schedule_gap_minutes(config) * STALENESS_INTERVAL_MULTIPLE) / (60 * 24)
    lookback_days = min(max(floor_days, cadence_days), MAX_RUNS_PER_SCOUT_MAX_AGE_DAYS)
    return now - timedelta(days=lookback_days)


def _probe_run_ids(
    configs: list[SignalScoutConfig],
    *,
    team_id: int,
    per_scout_limit: int,
    now: datetime,
    floor_days: int,
) -> list[Any]:
    """Ids of each given scout's most recent runs, one indexed top-N per scout.

    One probe per scout via LATERAL, each an indexed top-N over
    `(team_id, skill_name, created_at DESC)` — all three keys constrained, so a probe reads
    `per_scout_limit` index entries rather than walking the team's whole run history and
    filtering. The ORM has no LATERAL, and the alternatives are worse: a window function over the
    fleet can't bound its scan, and a query per scout is one round trip per scout on a 60s poll.
    Team scoping is explicit in the predicate, standing in for the fail-closed manager raw SQL
    bypasses; `skill_name` and the cutoffs are bound parameters, never interpolated.
    """
    probe_values = ", ".join(["(%s::text, %s::timestamptz)"] * len(configs))
    params: list[Any] = []
    for config in configs:
        params.extend([config.skill_name, _staleness_cutoff(config, now=now, floor_days=floor_days)])
    params.extend([team_id, per_scout_limit])
    sql = f"""
        SELECT probe.id
        FROM (VALUES {probe_values}) AS scout(skill_name, cutoff)
        CROSS JOIN LATERAL (
            SELECT run.id
            FROM {SignalScoutRun._meta.db_table} run
            WHERE run.team_id = %s
              AND run.skill_name = scout.skill_name
              AND run.created_at >= scout.cutoff
              AND NOT (COALESCE(run.metadata, '{{}}'::jsonb) ? 'scout_trial')
            ORDER BY run.created_at DESC
            LIMIT %s
        ) probe
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return [row[0] for row in cursor.fetchall()]


def recent_runs_per_scout(
    *,
    team_id: int,
    per_scout_limit: int = DEFAULT_RUNS_PER_SCOUT,
    max_age_days: int = DEFAULT_RUNS_PER_SCOUT_MAX_AGE_DAYS,
    exclude_skill_name: str | None = None,
    skill_name: str | None = None,
) -> list[RunSummary]:
    """Return each configured scout's most recent runs, newest first across the fleet.

    See `recent_run_ids_per_scout` for which runs those are.
    """
    run_ids = recent_run_ids_per_scout(
        team_id=team_id,
        per_scout_limit=per_scout_limit,
        max_age_days=max_age_days,
        exclude_skill_name=exclude_skill_name,
        skill_name=skill_name,
    )
    return runs_by_id(team_id=team_id, run_ids=run_ids)


def recent_run_ids_per_scout(
    *,
    team_id: int,
    per_scout_limit: int = DEFAULT_RUNS_PER_SCOUT,
    max_age_days: int = DEFAULT_RUNS_PER_SCOUT_MAX_AGE_DAYS,
    exclude_skill_name: str | None = None,
    skill_name: str | None = None,
) -> list[Any]:
    """Return the ids of each configured scout's most recent runs.

    A cadence-invariant alternative to `search_recent_runs`' fixed time window. A fleet-wide
    lookback has to serve an hourly scout and a weekly one from one budget: widen it and the busy
    scouts fill the result cap, leaving the sparse ones with a history that gets shorter the
    healthier the rest of the fleet is. Probing per scout gives every scout the same depth of
    history no matter its schedule, and bounds the read at scouts x `per_scout_limit` instead of at
    "however many runs the fleet happened to do".

    The scouts come from `SignalScoutConfig`, which does three things at once: it constrains
    `skill_name` so the `(team, skill_name, created_at)` index can bound each probe to the rows it
    returns (a fleet-wide scan can't, since an unconstrained `skill_name` sits between the two
    predicates); it keeps runs of deleted and renamed scouts out of the fleet rollups, which read
    their stats off whatever skill names appear here; and it carries the schedule each scout's
    staleness cutoff is derived from.

    `max_age_days` is the floor of that cutoff, not a fixed window — see `_staleness_cutoff`.
    `skill_name` narrows the probe to one scout.
    """
    per_scout_limit = max(1, min(per_scout_limit, MAX_RUNS_PER_SCOUT))
    floor_days = max(1, min(max_age_days, MAX_RUNS_PER_SCOUT_MAX_AGE_DAYS))
    now = timezone.now()

    # Enabled first so that if a fleet ever exceeds the bound, the scouts dropped are the ones
    # nobody is watching run. Ordered within each group for a deterministic cut.
    config_rows = SignalScoutConfig.objects.filter(team_id=team_id)
    if skill_name is not None:
        config_rows = config_rows.filter(skill_name=skill_name)
    configs = list(
        config_rows.exclude(skill_name=exclude_skill_name or "")
        .order_by("-enabled", "skill_name")
        .only("skill_name", "run_interval_minutes", "run_cron_schedule", "enabled")
    )
    if len(configs) > MAX_SCOUTS_PER_RUNS_QUERY:
        # Never silently: a truncated fleet reads as a complete one on every surface downstream.
        logger.warning(
            "signals_scout_runs_per_scout_fleet_truncated",
            team_id=team_id,
            scout_count=len(configs),
            bound=MAX_SCOUTS_PER_RUNS_QUERY,
            dropped=[config.skill_name for config in configs[MAX_SCOUTS_PER_RUNS_QUERY:]],
        )
        configs = configs[:MAX_SCOUTS_PER_RUNS_QUERY]
    if not configs:
        return []

    run_ids: list[Any] = []
    for start in range(0, len(configs), SCOUTS_PER_RUNS_PROBE):
        run_ids.extend(
            _probe_run_ids(
                configs[start : start + SCOUTS_PER_RUNS_PROBE],
                team_id=team_id,
                per_scout_limit=per_scout_limit,
                now=now,
                floor_days=floor_days,
            )
        )
    return run_ids


def runs_by_id(*, team_id: int, run_ids: list[Any]) -> list[RunSummary]:
    """Hydrate these runs into summaries, newest first."""
    if not run_ids:
        return []
    rows = (
        SignalScoutRun.objects.filter(team_id=team_id, id__in=run_ids)
        .select_related("task_run")
        .only(*RUN_SUMMARY_FIELDS)
        .order_by("-created_at")
    )
    return _hydrate_summaries([_to_summary(row, team_id=team_id) for row in rows], team_id=team_id)


def runs_version(*, team_id: int, run_ids: list[Any]) -> str:
    """A validator for what `runs_by_id` returns, read without hydrating the runs.

    The inbox roster polls the runs every minute, and most polls find nothing changed. Hydration
    reads wide rows, so a poll that only checks this version skips the expensive read. The read
    here takes only narrow columns. It covers every input of `_to_summary`: each write to the run
    row stamps `updated_at` (see `SignalScoutRun.save`), and the task run fields it reads move with
    the task run's status, completion stamp, or `updated_at`. A report deletion does not touch the
    run row, so the deleted ids go into the version too. Neither does a message send, which can
    land after the run finished, so the sent counts go in as well.
    """
    versions: list[tuple[str, ...]] = []
    touched: set[str] = set()
    for run_id, updated_at, status, task_updated_at, completed_at, emitted, edited in SignalScoutRun.objects.filter(
        team_id=team_id, id__in=run_ids
    ).values_list(
        "id",
        "updated_at",
        "task_run__status",
        "task_run__updated_at",
        "task_run__completed_at",
        "emitted_report_ids",
        "edited_report_ids",
    ):
        versions.append(tuple(str(part) for part in (run_id, updated_at, status, task_updated_at, completed_at)))
        touched.update(_touched_report_ids(emitted, edited))
    deleted = sorted(_deleted_report_ids(touched, team_id=team_id))
    sent = sorted(_sent_message_counts(run_ids, team_id=team_id).items())
    seed = json.dumps([RUNS_VERSION_SCHEMA, sorted(versions), deleted, sent])
    return hashlib.sha256(seed.encode()).hexdigest()


@dataclass(frozen=True)
class FleetFindingsSummary:
    """Cheap fleet-wide tally of recent scout output — what the "Scout findings" callout reads.

    Covers both emit channels: weak `emit_signal` findings (`count`) and the report channel
    (`authored_report_count` / `edited_report_count`), so a fleet of report-channel scouts
    doesn't read as silent.
    """

    count: int
    scout_count: int
    authored_report_count: int
    edited_report_count: int
    run_count: int
    latest_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def fleet_findings_summary(*, team_id: int, window_hours: int = DEFAULT_FINDINGS_WINDOW_HOURS) -> FleetFindingsSummary:
    """Summarise the output the fleet produced in the recent window, in a single query.

    Replaces the client-side tally that walked the whole paginated runs window just to count
    findings for the callout. Counts runs that produced output on either channel — emitted a
    finding (`emitted_count > 0`) or authored/edited an inbox report (non-empty
    `emitted_report_ids` / `edited_report_ids`) — whose `created_at` falls in the last
    `window_hours`, capped to the most recent `FLEET_FINDINGS_SUMMARY_RUN_CAP` runs by completion
    time (falling back to creation) — the same set the findings page renders, so the callout
    can't over-advertise. Returns the finding total (sum of `emitted_count`), the distinct scout
    count, the distinct reports authored and edited (edits of a report also authored *within the
    capped run set* fold into authored, matching the scout detail view — a report whose authoring
    run ages out of the cap while a later edit survives counts as edited, the same classification
    the findings page derives from its identically-capped window), and the most recent output time.
    The report tallies are additionally capped at the `FLEET_FINDINGS_SUMMARY_REPORT_CAP` most
    recently touched reports — the same 50 the findings page slices `touchedReports` to — so the
    callout never advertises reports the page won't list.
    """
    window_hours = max(1, min(window_hours, MAX_FINDINGS_WINDOW_HOURS))
    window_start = timezone.now() - timedelta(hours=window_hours)
    # Every run in the window, quiet ones included, so the roster's runs headline sits on the same
    # span as its report tallies instead of a per-scout depth that doesn't sum across a fleet.
    run_count = (
        SignalScoutRun.objects.filter(team_id=team_id, created_at__gte=window_start)
        .exclude(metadata__has_key="scout_trial")
        .count()
    )
    touched_a_report = (~Q(emitted_report_ids=[]) & ~Q(emitted_report_ids__isnull=True)) | (
        ~Q(edited_report_ids=[]) & ~Q(edited_report_ids__isnull=True)
    )
    # No index can serve a sort on `Coalesce(task_run.completed_at, created_at)`, so read the
    # candidates without a task run join and sort them below on completion times read by primary key.
    candidates = list(
        SignalScoutRun.objects.filter(team_id=team_id, created_at__gte=window_start)
        .exclude(metadata__has_key="scout_trial")
        .filter(Q(emitted_count__gt=0) | touched_a_report)
        .order_by("-created_at", "-id")
        .values_list(
            "id",
            "task_run_id",
            "created_at",
            "emitted_count",
            "skill_name",
            "emitted_report_ids",
            "edited_report_ids",
        )[:FLEET_FINDINGS_SUMMARY_CANDIDATE_RUNS]
    )
    completed_at_by_task_run = tasks_facade.get_task_run_completed_at(
        [candidate[1] for candidate in candidates], team_id=team_id
    )

    def run_emitted_at(task_run_id: UUID, created_at: datetime) -> datetime:
        return completed_at_by_task_run.get(task_run_id) or created_at

    # Order by completion (fall back to creation) so the cap keeps the *most recently emitted* runs,
    # matching the frontend's `completed_at ?? created_at` sort; `-id` tie-breaks on the time-ordered PK.
    ranked = sorted(candidates, key=lambda c: (run_emitted_at(c[1], c[2]), c[0]), reverse=True)
    materialized = [
        (emitted_count, skill_name, run_emitted_at(task_run_id, created_at), emitted_report_ids, edited_report_ids)
        for _, task_run_id, created_at, emitted_count, skill_name, emitted_report_ids, edited_report_ids in ranked[
            :FLEET_FINDINGS_SUMMARY_RUN_CAP
        ]
    ]
    count = 0
    scouts: set[str] = set()
    latest_at: datetime | None = None
    for emitted_count, skill_name, emitted_at, _emitted_report_ids, _edited_report_ids in materialized:
        count += emitted_count or 0
        # Finding-emitting scouts always count (findings aren't report-capped); report-only scouts
        # are added below only when a report they touched survives the report cap — the same rule
        # the findings page uses for its scout filter, so the callout can't advertise a scout the
        # page won't show.
        if emitted_count:
            scouts.add(skill_name)
        if emitted_at is not None and (latest_at is None or emitted_at > latest_at):
            latest_at = emitted_at
    # Distinct touched reports, most recently touched first (rows are newest-first), capped at the
    # same 50 the findings page keeps (`MAX_FLEET_TOUCHED_REPORTS`) — so the callout never
    # advertises reports the page has sliced away. Dict preserves insertion (recency) order.
    # Deleted reports are unreachable by id, so the page can't list one however recently it was
    # touched — counting it here would advertise a row that silently never renders.
    deleted_report_ids = _deleted_report_ids(
        {
            report_id
            for _, _, _, emitted_report_ids, edited_report_ids in materialized
            for report_id in _touched_report_ids(emitted_report_ids, edited_report_ids)
        },
        team_id=team_id,
    )
    kept_report_ids: dict[str, None] = {}
    for _, _, _, emitted_report_ids, edited_report_ids in materialized:
        for report_id in _touched_report_ids(emitted_report_ids, edited_report_ids):
            if report_id in deleted_report_ids:
                continue
            if report_id not in kept_report_ids and len(kept_report_ids) < FLEET_FINDINGS_SUMMARY_REPORT_CAP:
                kept_report_ids[report_id] = None
    for _, skill_name, _, emitted_report_ids, edited_report_ids in materialized:
        if any(
            report_id in kept_report_ids for report_id in _touched_report_ids(emitted_report_ids, edited_report_ids)
        ):
            scouts.add(skill_name)
    # Authoring supersedes an edit of the same report — one report, one bucket.
    authored_reports: set[str] = set()
    for _, _, _, emitted_report_ids, _edited_report_ids in materialized:
        authored_reports.update(report_id for report_id in emitted_report_ids or [] if report_id in kept_report_ids)
    edited_reports = {report_id for report_id in kept_report_ids if report_id not in authored_reports}
    return FleetFindingsSummary(
        count=count,
        scout_count=len(scouts),
        authored_report_count=len(authored_reports),
        edited_report_count=len(edited_reports),
        run_count=run_count,
        latest_at=latest_at.isoformat() if latest_at is not None else None,
    )


def get_run(*, team_id: int, run_id: str) -> RunDetail | None:
    """Fetch a single run by ID, scoped to the team. Returns None if not found.

    Team scoping is non-negotiable: a run row from another team must not be
    readable, even if the caller knows the UUID.
    """
    row = (
        SignalScoutRun.objects.select_related("task_run")
        .only(*RUN_SUMMARY_FIELDS)
        .filter(team_id=team_id, id=run_id)
        .first()
    )
    if row is None:
        return None
    return _to_detail(row, team_id=team_id)


def run_id_for_sandbox_task(*, task_id: UUID | None, team_id: int) -> str | None:
    """The run a scout sandbox is executing, resolved from the task its token is bound to.

    Provenance, not a claim: the sandbox cannot choose which task its OAuth token carries, so this
    names the authoring run even when the agent never supplies a `run_id` or supplies one it
    mistyped out of its prompt. Mirrors `pipeline_writer_identity`, which resolves the report
    pipeline's stages off the same binding.

    None is the answer for every non-scout caller — a human, a personal API key, and the report
    pipeline's own stages, whose tasks have no `SignalScoutRun` row. A task can hold several runs
    (a retried dispatch), so the newest wins.
    """
    if task_id is None:
        return None
    row_id = (
        SignalScoutRun.objects.filter(team_id=team_id, task_run__task_id=task_id)
        .order_by("-created_at", "-id")
        .values_list("id", flat=True)
        .first()
    )
    return str(row_id) if row_id is not None else None


def _to_summary(row: SignalScoutRun, *, team_id: int) -> RunSummary:
    task_run = row.task_run
    task_id = str(task_run.task_id) if task_run is not None else None
    task_run_id = str(task_run.id) if task_run is not None else None
    error, failure_reason = _derive_failure(task_run)
    metadata = dict(row.metadata or {})
    if metadata.pop("scout_trial", None) is not None:
        metadata.pop("triggered_by", None)
    return RunSummary(
        run_id=str(row.id),
        skill_name=row.skill_name,
        skill_version=row.skill_version,
        status=task_run.status if task_run is not None else "",
        created_at=row.created_at.isoformat(),
        started_at=task_run.created_at.isoformat() if task_run is not None else row.created_at.isoformat(),
        completed_at=task_run.completed_at.isoformat() if task_run is not None and task_run.completed_at else None,
        summary=row.summary,
        emitted_count=row.emitted_count or 0,
        emitted_finding_ids=list(row.emitted_finding_ids or []),
        emitted_report_ids=list(row.emitted_report_ids or []),
        edited_report_ids=list(row.edited_report_ids or []),
        task_id=task_id,
        task_run_id=task_run_id,
        task_url=_build_task_url(team_id=team_id, task_id=task_id, task_run_id=task_run_id),
        error=error,
        failure_reason=failure_reason,
        metadata=metadata,
        total_spend=float(row.total_spend) if row.total_spend is not None else None,
    )


def _to_detail(row: SignalScoutRun, *, team_id: int) -> RunDetail:
    summary = _hydrate_summaries([_to_summary(row, team_id=team_id)], team_id=team_id)[0]
    return RunDetail(**asdict(summary))


def _hydrate_summaries(rows: list[RunSummary], *, team_id: int) -> list[RunSummary]:
    """Fill in what `_to_summary` cannot read off the run row: deleted reports and sent messages."""
    rows = _without_deleted_reports(rows, team_id=team_id)
    sent = _sent_message_counts([row.run_id for row in rows], team_id=team_id)
    if not sent:
        return rows
    return [replace(row, sent_message_count=sent.get(row.run_id, 0)) for row in rows]


def _sent_message_counts(run_ids: Iterable[Any], *, team_id: int) -> dict[str, int]:
    """How many messages each of these runs sent, keyed by run id. Runs that sent none are left out."""
    ids = list(run_ids)
    if not ids:
        return {}
    return {
        str(run_id): count
        for run_id, count in SignalScoutMessage.all_teams.filter(
            team_id=team_id, run_id__in=ids, status=SignalScoutMessage.Status.SENT
        )
        .values("run_id")
        .annotate(count=Count("id"))
        .values_list("run_id", "count")
    }


def _without_deleted_reports(rows: list[RunSummary], *, team_id: int) -> list[RunSummary]:
    """Drop deleted reports out of the touched-report lists a run exposes.

    Deletion is terminal and the report endpoints subtract the deleted status from the statuses
    they serve, so a deleted id is unreachable by id for good. The run row keeps naming it, so a
    reader that resolves these ids — the inbox roster above all — asks for the same dead ids on
    every load and every poll. One query per rollup keeps them out of the response instead.
    """
    touched = {report_id for row in rows for report_id in (*row.emitted_report_ids, *row.edited_report_ids)}
    if not touched:
        return rows
    deleted = _deleted_report_ids(touched, team_id=team_id)
    if not deleted:
        return rows
    return [
        replace(
            row,
            emitted_report_ids=[report_id for report_id in row.emitted_report_ids if report_id not in deleted],
            edited_report_ids=[report_id for report_id in row.edited_report_ids if report_id not in deleted],
        )
        for row in rows
    ]


def _touched_report_ids(emitted_report_ids: list[str] | None, edited_report_ids: list[str] | None) -> list[str]:
    """Every report a run touched, edits first, so the recency order of the caps stays stable."""
    return [*(edited_report_ids or []), *(emitted_report_ids or [])]


def _deleted_report_ids(report_ids: Iterable[str], *, team_id: int) -> set[str]:
    """Which of these ids belong to a deleted report of this team. Unparseable ids are left alone."""
    candidates: list[UUID] = []
    for report_id in report_ids:
        try:
            candidates.append(UUID(str(report_id)))
        except ValueError:
            continue
    if not candidates:
        return set()
    return {
        str(report_id)
        for report_id in SignalReport.objects.filter(
            team_id=team_id, id__in=candidates, status=SignalReport.Status.DELETED
        ).values_list("id", flat=True)
    }


def _derive_failure(task_run: TaskRun | None) -> tuple[str | None, str | None]:
    """Return `(error, failure_reason)` for a run — both None unless it failed/cancelled.

    Gating both on terminal-failure status keeps a non-null `error` a genuine failure signal:
    a stray `error_message` left on a run that reached COMPLETED is not surfaced, so the
    "both null on success" contract holds. `error` is the full `TaskRun.error_message`;
    `failure_reason` is the concise list-safe derived one-liner — the first line of the message
    bounded to `MAX_FAILURE_REASON_LENGTH`, or a status-derived fallback when none was recorded.
    `failure_reason` is what a bulk run scan reads to see *why* a run emitted nothing without
    pulling every stack trace.
    """
    if task_run is None or task_run.status not in (
        tasks_facade.TaskRunStatus.FAILED,
        tasks_facade.TaskRunStatus.CANCELLED,
    ):
        return None, None
    error = task_run.error_message or None
    message = (task_run.error_message or "").strip()
    if message:
        return error, message.splitlines()[0][:MAX_FAILURE_REASON_LENGTH]
    fallback = (
        "cancelled" if task_run.status == tasks_facade.TaskRunStatus.CANCELLED else "failed (no error message recorded)"
    )
    return error, fallback


def _build_task_url(*, team_id: int, task_id: str | None, task_run_id: str | None) -> str | None:
    """Build the relative Tasks UI deep-link, or None if the linkage isn't captured.

    Path shape follows the project URL convention (no host, includes `/project/{id}/`
    for the front-end router; MCP clients render it against their own host). Both
    IDs must be present — a task without a run id can't be opened on the right tab.
    """
    if not task_id or not task_run_id:
        return None
    return f"/project/{team_id}/tasks/{task_id}?runId={task_run_id}"


def _clamp_limit(limit: int) -> int:
    if limit < 1:
        return 1
    if limit > MAX_RUN_SEARCH_LIMIT:
        return MAX_RUN_SEARCH_LIMIT
    return limit
