"""On-demand scout fleet materialization, and the telemetry that makes it measurable.

The body of the `signals/scout/configs/sync/` action minus its HTTP shell: resolve the team's
seed posture and holdback from one flag read, reconcile the canonical skills, register a config
for every scout missing one, and record what the pass actually did.

The recording is the reason this module exists. `sync_canonical_skills` returns a full
`SyncResult` and the endpoint discarded it, so the only trace of a materialization was a server
log line. Nothing could count the projects a tab-open rescued, the scouts a sync seeded, or how
long a cold project waited for its catalog. Every sync now captures
`signals_scout_fleet_synced`, zero counts included — a no-op sync is the denominator for "how
often does opening the tab find work to do".
"""

from __future__ import annotations

import json
import time
import hashlib
import logging
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime

from django.core.cache import cache
from django.utils import timezone

import posthoganalytics

from posthog.event_usage import groups
from posthog.exceptions_capture import capture_exception
from posthog.models.team.team import Team

from products.signals.backend.models import SignalScoutConfig
from products.signals.backend.scout_harness.config_registry import register_missing_configs
from products.signals.backend.scout_harness.lazy_seed import (
    SyncResult,
    canonical_deprecation_for,
    canonical_fleet_digest,
    canonical_skill_names,
    sync_canonical_skills,
)
from products.signals.backend.scout_harness.skill_loader import SIGNALS_SCOUT_SKILL_PREFIX
from products.signals.backend.scout_harness.team_limits import (
    SIGNALS_SCOUT_DOGFOOD_FLAG,
    TEAM_CONFIG_MAX_ENABLED_SCOUTS,
    TEAM_CONFIG_WITHHELD_RELEASE_EXPERIMENTS,
    TEAM_CONFIG_WITHHELD_RELEASE_ROLLOUT,
    TEAM_CONFIG_WITHHELD_SKILLS,
    read_flag_payload,
    sync_seed_inputs_from_payload,
)

logger = logging.getLogger(__name__)

FLEET_SYNCED_EVENT = "signals_scout_fleet_synced"

# Which surface asked for the materialization. The whole point of the `surface` dimension is to
# separate a fleet the coordinator was going to deliver anyway from one a person's tab-open
# rescued, so an unlabelled caller is recorded as unknown rather than folded into a real surface.
SYNC_SURFACES = ("roster", "desktop", "wizard", "onboarding")
UNKNOWN_SURFACE = "unknown"
# Kept out of `SYNC_SURFACES`, the values an HTTP caller may declare, so a visit never counts as sweep work.
SWEEP_SURFACE = "sweep"

# A prune reaping more than half the canonical fleet, and at least this many scouts, is not a
# retirement. Canonical scouts retire one or two at a time; a reap that size means the sync read
# a fleet the deploy did not actually ship, and it has just tombstoned live scouts on every
# project that opened the tab. The floor keeps a one-scout fleet from crying wolf.
MASS_PRUNE_FLOOR = 3


# Flag payload keys that decide which rows a sync leaves on a project. Any other key (tick caps,
# budgets, the banner) leaves every fleet as it was, so it must not start a sweep.
FLEET_SHAPING_KEYS = (
    TEAM_CONFIG_WITHHELD_SKILLS,
    TEAM_CONFIG_WITHHELD_RELEASE_ROLLOUT,
    TEAM_CONFIG_WITHHELD_RELEASE_EXPERIMENTS,
    TEAM_CONFIG_MAX_ENABLED_SCOUTS,
    "enabled_skills",
    "enabled_interval_minutes",
)

_FLEET_STAMP_KEY = "signals_scout:fleet_stamp:{team_id}"
# An evicted stamp costs one idempotent extra sync, so the cache is durable enough.
FLEET_STAMP_TTL_SECONDS = 30 * 24 * 60 * 60


class UnexpectedScoutFleetPrune(Exception):
    """One fleet sync tombstoned more canonical scouts than a retirement explains.

    Captured, never raised at the caller: by the time the count exists the rows are already
    tombstoned, so this is a detector, not a guard. It rides into error tracking because the
    mass-prune failure mode has to be noticed within a deploy, not found later in an event
    breakdown.
    """


@dataclass(frozen=True)
class FleetSyncOutcome:
    withheld: set[str]
    unexpected_prune: bool


def materialize_scout_fleet(
    team: Team, *, surface: str | None = None, activation: AbstractContextManager[None] | None = None
) -> set[str]:
    """Reconcile `team`'s scout fleet and return its holdback denylist.

    The caller uses the denylist to keep withheld scouts out of the fleet it answers with.
    """
    return sync_scout_fleet(team, surface=surface, activation=activation).withheld


def sync_scout_fleet(
    team: Team,
    *,
    surface: str | None = None,
    activation: AbstractContextManager[None] | None = None,
    payload: dict | None = None,
) -> FleetSyncOutcome:
    """Reconcile `team`'s scout fleet against the canonical skills on disk, and record the outcome.

    `unexpected_prune` on the outcome tells a caller that syncs many projects to stop, because the
    mass-prune wire tripped on this one.

    `payload` is a `signals-scout` flag payload the caller already read. The sweep passes the one it
    computed its fingerprint from, because a read that failed here would reconcile against the
    no-payload fallback and stamp a different fingerprint than the one the sweep marks complete.

    `prune=True` puts this on the same terms as the coordinator tick: a scout retired from
    `products/signals/skills/` is tombstoned on the team instead of lingering as a live row the
    fleet UI keeps listing, and its config is retired with it rather than left enabled behind a
    skill that is gone. The reap only touches rows the harness seeded and the team never edited,
    so a hand-authored or forked scout of the same name survives it.
    """
    # Timed from the first read, not from the reconcile: `duration_ms` is what a cold project
    # waits with its roster under a skeleton, and the flag read is part of that wait.
    started_at = time.monotonic()
    # Resolve the holdback denylist and the launch seed posture from a single flag read so they
    # can't disagree if the flag changes mid-request (the coordinator reads once and threads the
    # snapshot too). Holdback: a held-back scout can't be seeded or enabled by a manual fleet
    # materialization. Posture: seed the same launch shape the coordinator applies, so a
    # self-serve materialization doesn't bypass the launch cost posture by enabling the fleet.
    if payload is None:
        payload = read_flag_payload(SIGNALS_SCOUT_DOGFOOD_FLAG)
    seed_config_layers, withheld = sync_seed_inputs_from_payload(team.id, payload)
    configs_before = _config_skill_names(team.id)
    result = sync_canonical_skills(team, prune=True, withheld_skill_names=withheld)
    with activation if activation is not None else nullcontext():
        register_missing_configs(
            team.id, seed_config_layers, withheld_skill_names=withheld, enable_new_configs=surface != "onboarding"
        )
    configs_after = _config_skill_names(team.id)
    # Stamped from the payload this pass synced against, so a flag edit made during the pass leaves
    # the project stale for the sweep rather than claiming a state it never saw.
    stamp_fleet_synced(team.id, fleet_fingerprint(payload, timezone.now()))
    unexpected_prune = _capture_fleet_synced(
        team=team,
        surface=surface,
        result=result,
        configs_before=configs_before,
        configs_after=configs_after,
        withheld_count=len(withheld),
        duration_ms=round((time.monotonic() - started_at) * 1000),
    )
    return FleetSyncOutcome(withheld=withheld, unexpected_prune=unexpected_prune)


def fleet_fingerprint(payload: dict | None, now: datetime) -> str | None:
    """One hash over every input that decides which rows a sync leaves on a project.

    The inputs are the canonical fleet on disk, the fleet-shaping keys of the `signals-scout` flag
    payload, and the canonical scouts whose sunset has passed. Per-team overrides are included for
    every project, so an override on one project makes every project stale. That is rare and costs
    one rate-limited sweep. `None` when the fleet cannot be read.
    """
    digest = canonical_fleet_digest()
    if digest is None:
        return None
    payload = payload or {}
    raw_team_configs = payload.get("team_configs")
    team_configs = raw_team_configs if isinstance(raw_team_configs, dict) else {}
    shaping = {
        "default": _fleet_shaping_subset(payload.get("default_team_config")),
        "teams": {
            str(team_id): subset
            for team_id, config in team_configs.items()
            if (subset := _fleet_shaping_subset(config))
        },
    }
    # A sunset that passes retires the scout on the next prune with no change on disk or in the flag.
    past_sunset = sorted(
        name
        for name in canonical_skill_names()
        if (deprecation := canonical_deprecation_for(name)) is not None and deprecation.is_past_sunset(now)
    )
    material = {"fleet": digest, "flag": shaping, "past_sunset": past_sunset}
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _fleet_shaping_subset(config: object) -> dict:
    if not isinstance(config, dict):
        return {}
    return {key: config[key] for key in FLEET_SHAPING_KEYS if key in config}


def fleet_stamps(team_ids: list[int]) -> dict[int, str]:
    """The fingerprint each project last synced at, for the projects that have one."""
    stamps = cache.get_many([_FLEET_STAMP_KEY.format(team_id=team_id) for team_id in team_ids])
    return {
        team_id: stamp
        for team_id in team_ids
        if (stamp := stamps.get(_FLEET_STAMP_KEY.format(team_id=team_id))) is not None
    }


def stamp_fleet_synced(team_id: int, fingerprint: str | None) -> None:
    if fingerprint is None:
        return
    try:
        cache.set(_FLEET_STAMP_KEY.format(team_id=team_id), fingerprint, timeout=FLEET_STAMP_TTL_SECONDS)
    except Exception:
        logger.warning("signals_scout: failed to stamp fleet sync", extra={"team_id": team_id})


def _config_skill_names(team_id: int) -> set[str]:
    return set(SignalScoutConfig.objects.for_team(team_id).values_list("skill_name", flat=True))


def is_mass_prune(pruned_count: int) -> bool:
    fleet_size = len([name for name in canonical_skill_names() if name.startswith(SIGNALS_SCOUT_SKILL_PREFIX)])
    return pruned_count >= MASS_PRUNE_FLOOR and pruned_count > fleet_size // 2


def _capture_fleet_synced(
    *,
    team: Team,
    surface: str | None,
    result: SyncResult,
    configs_before: set[str],
    configs_after: set[str],
    withheld_count: int,
    duration_ms: int,
) -> bool:
    """Emit the fleet-synced analytics event, and trip the mass-prune wire when the reap is absurd.

    Best-effort on both halves: a materialization that worked must not fail because its telemetry
    did. `was_empty` paired with `fleet_size` is the rescue metric — a project that had no configs
    and now has a fleet is one the coordinator had not reached. Returns whether the wire tripped.
    """
    pruned_count = len(result.pruned_skill_names)
    unexpected_prune = is_mass_prune(pruned_count)
    if unexpected_prune:
        trip_mass_prune_wire(team=team, surface=surface, pruned_skill_names=result.pruned_skill_names)
    try:
        organization = team.organization
        posthoganalytics.capture(
            event=FLEET_SYNCED_EVENT,
            distinct_id=str(team.uuid),
            properties={
                "team_id": team.id,
                "organization_id": str(organization.id),
                "surface": surface or UNKNOWN_SURFACE,
                "created_count": len(result.created_skill_names),
                "updated_count": len(result.updated_skill_names),
                "diverged_count": len(result.diverged_skill_names),
                "tombstoned_count": len(result.tombstoned_skill_names),
                "pruned_count": pruned_count,
                # Configs this pass moved to a retired pause. The measure of the ghost-row
                # problem: before the lifecycle every prune left its config enabled with no
                # skill behind it, so a non-zero prune with a zero retire count is a regression.
                "retired_count": len(result.retired_config_skill_names),
                "configs_registered_count": len(configs_after - configs_before),
                "withheld_count": withheld_count,
                "fleet_size": len(configs_after),
                "was_empty": not configs_before,
                # Set when the canonical fleet could not be read at all, which is the one branch
                # where every count above is zero for a reason other than "nothing to do".
                "skipped_reason": result.skipped_reason,
                "unexpected_prune": unexpected_prune,
                "duration_ms": duration_ms,
            },
            groups=groups(organization, team),
        )
    except Exception:
        logger.warning(
            "signals_scout: failed to capture fleet-synced analytics event",
            extra={"team_id": team.id},
        )
    return unexpected_prune


def trip_mass_prune_wire(*, team: Team, surface: str | None, pruned_skill_names: tuple[str, ...]) -> None:
    try:
        capture_exception(
            UnexpectedScoutFleetPrune(
                f"Scout fleet sync tombstoned {len(pruned_skill_names)} canonical scouts in one pass"
            ),
            additional_properties={
                "team_id": team.id,
                "surface": surface or UNKNOWN_SURFACE,
                "pruned_count": len(pruned_skill_names),
                "pruned_skills": list(pruned_skill_names),
            },
        )
    except Exception:
        logger.warning(
            "signals_scout: failed to report an unexpected fleet prune",
            extra={"team_id": team.id, "pruned_skills": list(pruned_skill_names)},
        )
