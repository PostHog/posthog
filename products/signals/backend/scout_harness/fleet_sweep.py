"""Deliver canonical scout fleet changes to projects that nobody visits.

The coordinator tick skips the canonical sync and config registration for wildcard projects, so
the dispatch path stays cheap. Without this sweep, a new canonical scout, a withheld scout released
to a share of projects, or a removed canonical reached a wildcard project only when a person opened
a scouts surface there (`fleet_sync.materialize_scout_fleet`).

The sweep runs off the dispatch path, from a periodic Celery task, and does per-project work only
when the fleet fingerprint (`fleet_sync.fleet_fingerprint`) changed. Every sync stamps the
fingerprint it synced at, a visit included, so the sweep only syncs the projects whose stamp is
stale. It syncs a bounded batch per run, and the batch after it resumes from the stamps.

Pruning is the risk. A deploy that ships a partial `products/signals/skills/` makes every sync reap
live scouts. The sweep refuses to start when the canonical fleet lost a mass prune's worth of scouts
since the last sweep finished, and it stops at the first project whose sync trips the mass-prune
wire. Either way it holds the fingerprint as halted, so no later run continues it. A new fingerprint,
such as the deploy that restores the fleet, starts a new sweep.

The whole sweep is off unless the `fleet_sweep` block of the `signals-scout` flag payload enables it.
"""

from __future__ import annotations

import time
import uuid
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from django.core.cache import cache
from django.utils import timezone

from posthog.exceptions_capture import capture_exception
from posthog.models.team.team import Team

from products.signals.backend.models import SignalScoutConfig
from products.signals.backend.scout_harness.fleet_sync import (
    SWEEP_SURFACE,
    UnexpectedScoutFleetPrune,
    fleet_fingerprint,
    fleet_stamps,
    is_mass_prune,
    stamp_fleet_synced,
    sync_scout_fleet,
)
from products.signals.backend.scout_harness.lazy_seed import canonical_skill_names
from products.signals.backend.scout_harness.skill_loader import SIGNALS_SCOUT_SKILL_PREFIX
from products.signals.backend.scout_harness.team_limits import (
    SIGNALS_SCOUT_DOGFOOD_FLAG,
    Enrollment,
    _parse_enrollment,
    read_flag_payload,
)

logger = logging.getLogger(__name__)

FLEET_SWEEP_KEY = "fleet_sweep"
DEFAULT_MAX_PROJECTS_PER_RUN = 50
# A typo such as 50000 must not turn one run into a full sync of the fleet.
MAX_PROJECTS_PER_RUN_CEILING = 500
# Kept under the task's soft time limit, so a run stops between projects rather than in one.
RUN_TIME_BUDGET_SECONDS = 240
LOCK_TTL_SECONDS = 300

_STATE_KEY = "signals_scout:fleet_sweep:state"
_LOCK_KEY = "signals_scout:fleet_sweep:lock"
_STAMP_LOOKUP_CHUNK = 1000

SweepStatus = Literal[
    "disabled",
    "not_wildcard",
    "fleet_unreadable",
    "up_to_date",
    "halted",
    "locked",
    "in_progress",
    "complete",
]


@dataclass(frozen=True)
class FleetSweepSettings:
    enabled: bool = False
    max_projects_per_run: int = DEFAULT_MAX_PROJECTS_PER_RUN


@dataclass(frozen=True)
class FleetSweepOutcome:
    status: SweepStatus
    synced: int = 0
    failed: int = 0
    remaining: int = 0


def parse_fleet_sweep_settings(payload: dict | None) -> FleetSweepSettings:
    """Read the `fleet_sweep` block. Absent or malformed means off."""
    raw = (payload or {}).get(FLEET_SWEEP_KEY)
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return FleetSweepSettings()
    max_projects = raw.get("max_projects_per_run")
    if not isinstance(max_projects, int) or isinstance(max_projects, bool) or max_projects < 1:
        max_projects = DEFAULT_MAX_PROJECTS_PER_RUN
    return FleetSweepSettings(enabled=True, max_projects_per_run=min(max_projects, MAX_PROJECTS_PER_RUN_CEILING))


def run_fleet_sweep(now: datetime | None = None) -> FleetSweepOutcome:
    """Sync one batch of the projects whose fleet stamp is behind the current fingerprint."""
    now = now or timezone.now()
    payload = read_flag_payload(SIGNALS_SCOUT_DOGFOOD_FLAG)
    settings = parse_fleet_sweep_settings(payload)
    if payload is None or not settings.enabled:
        return FleetSweepOutcome(status="disabled")
    enrollment = _parse_enrollment(payload)
    # Without the wildcard, every participating project is pinned, and the tick syncs those itself.
    if enrollment.drained or not enrollment.wildcard:
        return FleetSweepOutcome(status="not_wildcard")
    fingerprint = fleet_fingerprint(payload, now)
    if fingerprint is None:
        return FleetSweepOutcome(status="fleet_unreadable")

    state = cache.get(_STATE_KEY) or {}
    population_key = _population_key(enrollment)
    if state.get("fingerprint") == fingerprint:
        # A halt holds for the fingerprint whatever the enrollment, so an enrollment edit cannot
        # restart a sweep over a partial fleet. Completion holds only for the enrollment it covered,
        # because a project that leaves `skip_team_ids` or the pinned list missed that sweep.
        if state.get("halted"):
            return FleetSweepOutcome(status="halted")
        if state.get("population_key") == population_key:
            return FleetSweepOutcome(status="up_to_date")

    scout_names = sorted(name for name in canonical_skill_names() if name.startswith(SIGNALS_SCOUT_SKILL_PREFIX))
    baseline = state.get("complete_scout_names") or []
    removed = sorted(set(baseline) - set(scout_names))
    if is_mass_prune(len(removed)):
        _halt(fingerprint, baseline, removed, reason="fleet_shrank")
        return FleetSweepOutcome(status="halted")

    lock_token = str(uuid.uuid4())
    if not cache.add(_LOCK_KEY, lock_token, timeout=LOCK_TTL_SECONDS):
        return FleetSweepOutcome(status="locked")
    try:
        return _sweep_batch(enrollment, payload, fingerprint, population_key, baseline, scout_names, settings)
    finally:
        if cache.get(_LOCK_KEY) == lock_token:
            cache.delete(_LOCK_KEY)


def _sweep_batch(
    enrollment: Enrollment,
    payload: dict,
    fingerprint: str,
    population_key: list[list[int]],
    baseline: list[str],
    scout_names: list[str],
    settings: FleetSweepSettings,
) -> FleetSweepOutcome:
    started_at = time.monotonic()
    stale = _stale_team_ids(_sweep_population(enrollment), fingerprint)
    batch = stale[: settings.max_projects_per_run]
    teams = Team.objects.filter(id__in=batch).select_related("organization").order_by("id")
    synced = failed = 0
    for team in teams:
        if time.monotonic() - started_at > RUN_TIME_BUDGET_SECONDS:
            break
        try:
            outcome = sync_scout_fleet(team, surface=SWEEP_SURFACE, payload=payload)
        except Exception as error:
            failed += 1
            capture_exception(error, {"team_id": team.id, "surface": SWEEP_SURFACE})
            # Stamped so it cannot hold the sweep open. It catches up at the next fleet change or visit.
            _stamp_failed(team.id, fingerprint)
            continue
        synced += 1
        if outcome.unexpected_prune:
            _halt(fingerprint, baseline, [], reason="sync_tripped_wire", team_id=team.id)
            return FleetSweepOutcome(status="halted", synced=synced, failed=failed)

    remaining = len(stale) - synced - failed
    if remaining > 0:
        return FleetSweepOutcome(status="in_progress", synced=synced, failed=failed, remaining=remaining)
    cache.set(
        _STATE_KEY,
        {"fingerprint": fingerprint, "population_key": population_key, "complete_scout_names": scout_names},
        timeout=None,
    )
    return FleetSweepOutcome(status="complete", synced=synced, failed=failed)


def _sweep_population(enrollment: Enrollment) -> list[int]:
    """The wildcard projects the coordinator dispatches for, minus pinned and skipped ones.

    A project with no enabled scout is left out. It gets nothing dispatched, and it syncs when a
    person turns a scout on, because every enable path materializes the fleet. Pinned projects are
    left out because the tick already syncs them every time.
    """
    team_ids = set(
        SignalScoutConfig.all_teams.filter(enabled=True)
        .exclude(managed_by=SignalScoutConfig.ManagedBy.BACKGROUND)
        .values_list("team_id", flat=True)
        .distinct()
    )
    return sorted(team_ids - _canonical_team_ids(enrollment.explicit | enrollment.skip))


def _population_key(enrollment: Enrollment) -> list[list[int]]:
    return [sorted(enrollment.explicit), sorted(enrollment.skip)]


def _canonical_team_ids(team_ids: set[int]) -> set[int]:
    if not team_ids:
        return set()
    found = dict(Team.objects.filter(id__in=team_ids).values_list("id", "parent_team_id"))
    return {found.get(team_id) or team_id for team_id in team_ids}


def _stale_team_ids(team_ids: list[int], fingerprint: str) -> list[int]:
    failed_stamp = _failed_stamp(fingerprint)
    stale: list[int] = []
    for start in range(0, len(team_ids), _STAMP_LOOKUP_CHUNK):
        chunk = team_ids[start : start + _STAMP_LOOKUP_CHUNK]
        stamps = fleet_stamps(chunk)
        stale.extend(team_id for team_id in chunk if stamps.get(team_id) not in (fingerprint, failed_stamp))
    return stale


def _failed_stamp(fingerprint: str) -> str:
    return f"failed:{fingerprint}"


def _stamp_failed(team_id: int, fingerprint: str) -> None:
    stamp_fleet_synced(team_id, _failed_stamp(fingerprint))


def _halt(
    fingerprint: str, baseline: list[str], removed: list[str], *, reason: str, team_id: int | None = None
) -> None:
    # The baseline is kept, so the deploy that restores the fleet compares against the fleet that
    # was healthy, not against the partial one.
    cache.set(_STATE_KEY, {"fingerprint": fingerprint, "halted": True, "complete_scout_names": baseline}, timeout=None)
    logger.warning(
        "signals_scout: fleet sweep halted", extra={"reason": reason, "removed": removed, "team_id": team_id}
    )
    capture_exception(
        UnexpectedScoutFleetPrune(f"Scout fleet sweep halted: {reason}"),
        additional_properties={"reason": reason, "removed_skills": removed, "team_id": team_id},
    )
