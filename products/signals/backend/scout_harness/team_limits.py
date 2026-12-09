"""Per-team scout limits + metadata, resolved from the `signals-scout` flag payload.

Single source of truth for "what caps and allowances does this team actually have": the
flag-payload read and three-layer cap resolution that the coordinator enforces at dispatch and
the HTTP surface (`scout_harness/views.py` → the `signals-scout-metadata` endpoint) reports to the
UI. Kept free of the temporalio workflow/scheduler stack so it stays cheap to import on the API
path; both sides import from here so the reported caps never drift from what dispatch allows.
"""

from __future__ import annotations

import json
import math
import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import Count
from django.utils import timezone

import structlog
import posthoganalytics

from posthog.cloud_utils import is_cloud
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models import Team

from products.signals.backend.constants import SYSTEM_SCOUT_NAMES
from products.signals.backend.github_optional import ResearchAccessPolicy
from products.signals.backend.models import SignalScoutBackgroundBand, SignalScoutConfig, SignalScoutRun
from products.signals.backend.scout_harness.lazy_seed import canonical_deprecation_for, canonical_skill_names
from products.signals.backend.scout_harness.limits import (
    COORDINATOR_INTERVAL_MINUTES,
    MAX_DISPATCH_SMEAR_SECONDS,
    MAX_ENABLED_SCOUTS_PER_TEAM,
)

logger = structlog.get_logger(__name__)

# Team-level dogfood gate. The single team gate (no per-team model boolean): the flag's JSON
# payload picks which teams run scouts; per-scout SignalScoutConfig rows pick which
# scouts/schedules.
SIGNALS_SCOUT_DOGFOOD_FLAG = "signals-scout"

# Fixed distinct_id for the payload read — enrollment is team-list-in-payload, not per-user.
SIGNALS_SCOUT_DISCOVERY_DISTINCT_ID = "internal_signals_scout_team_discovery"

# Fail-safe allowlist used when the flag payload is missing/invalid — but only on PostHog
# Cloud or local dev (see `_fallback_team_ids`). 1 (local dev), 2 (internal), 148051 (dev).
DEFAULT_ENROLLED_TEAM_IDS: list[int] = [1, 2, 148051]

# Per-team slice of the tick budget. Bounds what one team can consume per tick (and thus
# per day: cap × ticks/day), so a team registering many scouts degrades its own cadence,
# not everyone else's. Sized well above the canonical fleet (~16 scouts) so a fully-enrolled
# team is never trimmed; round-robin allocation still keeps any one team from starving the
# others even when this is close to the global cap.
#
# This is the LAST-RESORT default. Effective per-team cap resolves through three layers,
# most specific first (see `_resolve_max_runs_per_tick`): a team's own `team_configs` entry →
# the fleet-wide `default_team_config` → this code constant. The two flag layers are read
# fresh each tick, so the launch posture (e.g. cap every enrolled team at 1 run/tick via
# `default_team_config`, then hand a close partner more headroom via `team_configs`) is
# tunable in the flag UI with no deploy.
MAX_RUNS_PER_TEAM_PER_TICK = 50

# Key inside a `team_configs` entry (or the `default_team_config` blob) that overrides
# `MAX_RUNS_PER_TEAM_PER_TICK`. Both blobs share the same inner shape — a forward-looking
# override bag — so add more per-team-tunable settings here and each consumer reads + validates
# the key it cares about.
TEAM_CONFIG_MAX_RUNS_PER_TICK = "max_runs_per_tick"

# Per-team DAILY run budget — the cost guarantee the per-tick cap can't express. The tick cap
# bounds bursts (≤ cap per 30-min tick → ≤ cap × 48/day); this bounds the day directly, so a
# launch team that enables many scouts (or cranks their intervals down) still runs at most N
# times a day. Counted over a rolling 24h window of dispatched runs and folded into the per-team
# tick cap (the tighter of the two binds each tick — see `_allocate_tick_budget`).
#
# `None` = no daily cap (the historical behaviour; the per-tick cap stays the only bound). Like
# the tick cap, the effective value resolves most-specific-first (see `_resolve_max_runs_per_day`):
# a team's `team_configs` entry → the fleet-wide `default_team_config` → this code constant. Left
# `None` so existing teams are unchanged; the launch posture sets a small N on
# `default_team_config` in the flag, no deploy.
MAX_RUNS_PER_TEAM_PER_DAY: int | None = None

# Key inside `team_configs` / `default_team_config` that overrides `MAX_RUNS_PER_TEAM_PER_DAY`.
TEAM_CONFIG_MAX_RUNS_PER_DAY = "max_runs_per_day"

# Key inside `team_configs` / `default_team_config` that overrides `MAX_ENABLED_SCOUTS_PER_TEAM`,
# the ceiling on how many scouts one project may have switched on at once. A project that needs
# more capacity than the fleet default gets it in the flag UI, with no deploy and without raising
# the allowance for every other project.
TEAM_CONFIG_MAX_ENABLED_SCOUTS = "max_enabled_scouts"

# Key inside `team_configs` / `default_team_config` controlling whether report-channel scouts get
# the `gh` evidence-gathering prompt guidance (reviewer routing from commit history by path, PR
# metadata — backed by the read-only token every scout sandbox gets regardless). Default ON so it
# just works for every enrolled team with a usable GitHub install; set `false` per-team via
# `team_configs` or fleet-wide via `default_team_config` as the kill switch, no deploy either way.
TEAM_CONFIG_GITHUB_READ_ACCESS = "github_read_access"

TEAM_CONFIG_INACTIVITY_BACKOFF = "inactivity_backoff"
DEFAULT_INACTIVITY_BACKOFF = {"factor": 2, "max_interval_minutes": 30 * 24 * 60}

# Per-scout holdback denylist. A list of canonical scout skill names a team must NOT get: the
# scout is never seeded into that team's skill namespace, never config-enabled, and never
# dispatched to it. The knob for dogfooding an unreleased scout on a single project (e.g. error
# tracking on project 2) without exposing it fleet-wide.
#
# Lives inside the same `team_configs` / `default_team_config` blobs as the run caps, and resolves
# the same most-specific-first way (`_resolve_withheld_skills`): a fleet-wide default list in
# `default_team_config.withheld_skills` holds a scout back from EVERY team, and a per-team
# `team_configs[<id>].withheld_skills` REPLACES that list for one team (set it to `[]` to release
# the full fleet to a dogfooder). Same replace-not-merge semantics as `enabled_skills`. Absent at
# both layers → nothing withheld (unchanged behaviour).
#
# Unlike `enabled_skills` (a soft seed default a user can still toggle on), this is a HARD gate at
# the seed + dispatch layer — a withheld scout can't be self-enabled into running.
TEAM_CONFIG_WITHHELD_SKILLS = "withheld_skills"

# Key inside `default_team_config` only: a `{skill_name: percent}` map that releases a fleet-withheld
# scout to a stable share of projects (see `withheld_release_bucket`). It applies only when the
# team's list came from `default_team_config.withheld_skills`, so a team's own `withheld_skills`
# list still decides for that team. A skill absent from the map, or a value that is not an integer
# from 0 to 100, reads as 0, so a typo cannot release a scout, and setting the percent back to 0
# withholds it again.
TEAM_CONFIG_WITHHELD_RELEASE_ROLLOUT = "withheld_release_rollout"

# Key inside `default_team_config` only: a `{skill_name: {"flag_key": str, "enrollment_percent": int}}`
# map that runs an experiment on a fleet-withheld scout. A stable share of the projects the rollout
# has not released is enrolled, and a fixed 50/50 split of them releases the scout to `test`
# (`_withheld_release_arm`). The coordinator sends one `$experiment_exposure` per enrolled project.
# Enrollment and variant hash apart, so raising `enrollment_percent` adds projects to both arms and
# moves none. A skill absent from the map, or an entry of any other shape (the older bare flag-key
# string included), enrolls, releases and sends nothing.
TEAM_CONFIG_WITHHELD_RELEASE_EXPERIMENTS = "withheld_release_experiments"
WITHHELD_RELEASE_TEST_VARIANT = "test"
WITHHELD_RELEASE_CONTROL_VARIANT = "control"

# Canonical scouts Inbox quick setup enables, as an ordered list of skill names. Resolves like
# `withheld_skills` (`_resolve_setup_default_skills`): the team's `team_configs` entry, then
# `default_team_config`, then general only. It shapes the setup draft and nothing else, so it never
# enables a scout outside setup and never edits a config that already exists.
TEAM_CONFIG_SETUP_DEFAULT_SKILLS = "setup_default_skills"
SETUP_REQUIRED_SKILL = "signals-scout-general"
# The onboarding draft serializer accepts at most this many suggestions.
MAX_SETUP_DEFAULT_SKILLS = 5

# Rolling window the per-team daily budget is counted over.
DAILY_BUDGET_WINDOW = timedelta(hours=24)

# Flag payload key carrying an alpha/announcement banner for the scout UIs (cloud inbox + the
# Code app). A free-form editorial string set in the flag UI so wording changes need no deploy to
# either app. Absent / non-string / blank → no banner.
SIGNALS_SCOUT_BANNER_KEY = "scouts_banner_message"


def _fallback_team_ids() -> list[int]:
    """Default allowlist when the flag payload is absent/unreadable — gated to PostHog Cloud
    and local dev. A self-hosted instance (where teams 1/2 exist but no one opted into scouts)
    fails closed instead, so the coordinator never starts LLM scout runs for an unintended
    tenant; a self-hoster opts in by setting the payload explicitly."""
    return list(DEFAULT_ENROLLED_TEAM_IDS) if (is_cloud() or settings.DEBUG) else []


def read_flag_payload(
    flag_key: str, distinct_id: str = SIGNALS_SCOUT_DISCOVERY_DISTINCT_ID, *, only_evaluate_locally: bool = False
) -> dict | None:
    """Read + parse one flag's JSON payload for the synthetic discovery distinct id.

    Returns the parsed dict, or `None` when the payload is absent / not an object / unreadable; a
    read error never breaks the caller, which applies its own fallback to `None`.
    """
    try:
        payload = posthoganalytics.get_feature_flag_payload(
            flag_key, distinct_id, match_value=True, only_evaluate_locally=only_evaluate_locally
        )
        if isinstance(payload, str):
            payload = json.loads(payload)
        return payload if isinstance(payload, dict) else None
    except Exception as error:
        capture_exception(error)
        return None


def _read_flag_payload() -> dict | None:
    """Read + parse the `signals-scout` flag's JSON payload once.

    The flag must stay 100%-on so the payload is served for the synthetic discovery
    distinct_id — `match_value=True` additionally forces the true-variant payload under local
    evaluation. Returns the parsed dict, or `None` when the payload is absent / not an object /
    unreadable. A read error never breaks dispatch: callers apply their own fallback to `None`.
    Enrollment and per-team configs both derive from a single call to this so they always see
    the same snapshot. Mirrors `posthog/temporal/ai_observability/team_discovery.py`.
    """
    return read_flag_payload(SIGNALS_SCOUT_DOGFOOD_FLAG)


# Sentinel inside `guaranteed_team_ids` that enrolls EVERY team which already has scout configs,
# instead of an explicit per-team allowlist. With `"*"` present, enrollment inverts: the gate
# becomes "does this team have enabled scout configs" (created via the product-autonomy-gated UI /
# the on-demand `sync` materialization), not "is this id listed". Explicit numeric ids can still sit
# alongside `"*"` to force-provision teams that haven't self-enrolled yet (the pinned internal
# projects), and `skip_team_ids` still hard-excludes. So `["*"]` flips scouts to "on for everyone
# who turns them on" while keeping per-team control + the kill switch.
ENROLL_ALL_TOKEN = "*"


@frozen
class Enrollment:
    """Parsed scout enrollment from the `signals-scout` flag payload.

    `wildcard` → `"*"` was present: every team with enabled scout configs participates.
    `explicit` → the explicit numeric `guaranteed_team_ids` (skip NOT yet removed). Under a
    wildcard these are still force-provisioned (seeded from nothing); without one they ARE the
    allowlist. `skip` → `skip_team_ids`, the override kill-switch applied over both.
    """

    wildcard: bool
    explicit: set[int]
    skip: set[int]
    drained: bool = False


def _parse_enrollment(payload: dict | None) -> Enrollment:
    """Parse enrollment (wildcard + explicit ids + skip) from the flag payload in one pass.

    Flag-driven, no deploy: edit `guaranteed_team_ids` in the flag UI to enroll/drain on the next
    tick; `skip_team_ids` is the override kill-switch. Defensive, matching the historical contract:
    a missing/unreadable payload or a malformed `guaranteed_team_ids` value falls back to
    `_fallback_team_ids` (cloud/dev only). A list may mix the `"*"` wildcard token with integer ids;
    ANY other entry type marks the whole list malformed → fallback, so a typo can't silently widen
    or narrow enrollment. An explicit empty list is honored as an intentional "drain all" (no
    wildcard, no ids) — not coerced to the fallback.
    """
    fallback = _fallback_team_ids()
    if payload is None:
        return Enrollment(wildcard=False, explicit=set(fallback), skip=set())

    raw = payload.get("guaranteed_team_ids", fallback)
    wildcard = False
    explicit: set[int] = set()
    if isinstance(raw, list):
        malformed = False
        for entry in raw:
            if entry == ENROLL_ALL_TOKEN:
                wildcard = True
            elif isinstance(entry, int) and not isinstance(entry, bool):
                explicit.add(entry)
            else:
                malformed = True
                break
        if malformed:
            wildcard, explicit = False, set(fallback)
    else:
        explicit = set(fallback)

    raw_skip = payload.get("skip_team_ids", [])
    if isinstance(raw_skip, list) and all(isinstance(t, int) and not isinstance(t, bool) for t in raw_skip):
        skip = set(raw_skip)
    else:
        skip = set()

    return Enrollment(wildcard=wildcard, explicit=explicit, skip=skip, drained=payload.get("guaranteed_team_ids") == [])


# Flag payload blocks that enroll a cohort in scouts that PostHog sets up without a person asking.
# Separate from `guaranteed_team_ids`: a background team gets one config per lane skill, not the
# full catalog seed. `background_lanes` holds one lane per skill. The older single `background`
# block parses as one lane and applies only when `background_lanes` is absent.
BACKGROUND_LANES_KEY = "background_lanes"
BACKGROUND_KEY = "background"
DEFAULT_BACKGROUND_SKILL_NAME = "signals-scout-general"
# Bounds how many teams get a new background config in one tick, so a large list starts over
# several ticks instead of in one burst.
DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK = 5


@dataclass(frozen=True)
class BackgroundBand:
    """One entry of `background.bands`. `interval_minutes` is `None` when unset, so the block value applies."""

    percent: int
    interval_minutes: int | None


# The activity bands that the nightly job writes to `SignalScoutBackgroundBand`, most active first.
BACKGROUND_BANDS = (1, 2, 3, 4)


@dataclass(frozen=True)
class BackgroundBackoff:
    """Parsed `background.backoff` or `inactivity_backoff`: each backoff level multiplies the
    interval to the next run by `factor`, up to `max_interval_minutes`."""

    factor: int
    max_interval_minutes: int

    def effective_interval_minutes(self, base_minutes: int, level: int | None) -> int:
        return min(base_minutes * self.factor ** (level or 0), max(base_minutes, self.max_interval_minutes))

    def next_level(self, base_minutes: int, level: int | None) -> int:
        """One level up, but never past the first level that reaches the cap, so the level stays bounded."""
        current = level or 0
        if self.effective_interval_minutes(base_minutes, current) >= self.max_interval_minutes:
            return current
        return current + 1


TICKS_PER_DAY = 24 * 60 // COORDINATOR_INTERVAL_MINUTES


@dataclass(frozen=True)
class BackgroundBudget:
    """Parsed `background.budget`: the run budget of the whole background lane in one region.

    `max_runs_per_day` bounds the background runs dispatched in the trailing `DAILY_BUDGET_WINDOW`.
    `0` stops background dispatch and keeps every config as it is. `max_runs_per_tick` is `None`
    when unset, so the day spreads evenly across `TICKS_PER_DAY`.
    """

    max_runs_per_day: int
    max_runs_per_tick: int | None = None

    def tick_allowance(self, runs_last_24h: int) -> int:
        tick_cap = self.max_runs_per_tick or math.ceil(self.max_runs_per_day / TICKS_PER_DAY)
        return max(0, min(self.max_runs_per_day - runs_last_24h, tick_cap))


@dataclass(frozen=True)
class BackgroundEnrollment:
    """One background lane: an entry of `background_lanes`, or the older `background` block.

    A lane is its skill. Every config, sample, budget, and backoff of the lane belongs to
    `skill_name` alone, so two lanes never change each other's configs.

    `enabled` → the coordinator creates and dispatches background configs. A valid lane with
    `enabled` off still pauses configs whose team left `team_ids`. `interval_minutes` is `None`
    when unset, so the created row keeps the model default.
    """

    enabled: bool
    skill_name: str
    team_ids: frozenset[int]
    interval_minutes: int | None
    max_new_teams_per_tick: int
    # Only the bands with a valid entry. A missing band samples no project.
    bands: Mapping[int, BackgroundBand] = field(default_factory=dict)
    # `None` turns the backoff off, so every background config runs at its band interval.
    backoff: BackgroundBackoff | None = None
    # `None` means no lane budget, so every due background run goes on to the shared tick caps.
    budget: BackgroundBudget | None = None
    # The band rows the lane samples from: projects that did not set Signals up, or ones that did.
    audience: str = SignalScoutBackgroundBand.Audience.NOT_SET_UP
    # Dispatch only when the skill's default pre-check finds something, whatever the skill's
    # `precheck_default_rollout` says. Keeps a short interval cheap.
    require_precheck: bool = False

    def band_interval_minutes(self, band: int | None) -> int | None:
        entry = self.bands.get(band) if band is not None else None
        if entry is not None and entry.interval_minutes is not None:
            return entry.interval_minutes
        return self.interval_minutes


def _positive_int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _non_negative_int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _parse_background_bands(raw: object) -> dict[int, BackgroundBand]:
    """Parse `background.bands`. A malformed entry drops out, so that band samples 0 percent.

    A malformed entry never invalidates the block, because the block also carries `team_ids`.
    """
    if not isinstance(raw, dict):
        return {}
    bands: dict[int, BackgroundBand] = {}
    for band in BACKGROUND_BANDS:
        entry = raw.get(str(band))
        if not isinstance(entry, dict):
            continue
        percent = entry.get("percent")
        if not isinstance(percent, int) or isinstance(percent, bool) or not 0 <= percent <= 100:
            continue
        bands[band] = BackgroundBand(
            percent=percent, interval_minutes=_positive_int_or_none(entry.get("interval_minutes"))
        )
    return bands


def _parse_background_backoff(raw: object) -> BackgroundBackoff | None:
    """Parse `background.backoff`. A missing, disabled, or malformed block turns the backoff off."""
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None
    factor = _positive_int_or_none(raw.get("factor"))
    max_interval_minutes = _positive_int_or_none(raw.get("max_interval_minutes"))
    if factor is None or factor < 2 or max_interval_minutes is None:
        return None
    return BackgroundBackoff(factor=factor, max_interval_minutes=max_interval_minutes)


def _parse_background_budget(raw: object) -> BackgroundBudget | None:
    """Parse `background.budget`. A missing or malformed block means no lane budget.

    A malformed `max_runs_per_tick` alone falls back to the even spread and keeps the daily budget.
    """
    if not isinstance(raw, dict):
        return None
    max_runs_per_day = _non_negative_int_or_none(raw.get("max_runs_per_day"))
    if max_runs_per_day is None:
        return None
    return BackgroundBudget(
        max_runs_per_day=max_runs_per_day, max_runs_per_tick=_positive_int_or_none(raw.get("max_runs_per_tick"))
    )


def background_lane_for(lanes: Sequence[BackgroundEnrollment] | None, skill_name: str) -> BackgroundEnrollment | None:
    return next((lane for lane in lanes or () if lane.skill_name == skill_name), None)


def resolve_background_lane(skill_name: str) -> BackgroundEnrollment | None:
    """One flag-payload read of the lane that runs `skill_name`, for callers outside the coordinator."""
    return background_lane_for(parse_background_lanes(_read_flag_payload()), skill_name)


def resolve_background_backoff(skill_name: str) -> BackgroundBackoff | None:
    lane = resolve_background_lane(skill_name)
    return lane.backoff if lane is not None else None


def background_sample_bucket(team_id: int, skill_name: str = DEFAULT_BACKGROUND_SKILL_NAME) -> int:
    """The stable 0-99 bucket of a project in one lane. Python's `hash()` is salted per process, so it cannot be used.

    A project is sampled when its bucket is below its band percent, so a higher percent keeps every
    project that a lower percent sampled. The skill name salts the hash, so each lane samples on
    its own. The general scout keeps the salt it had before lanes, so its cohort does not move.
    """
    salt = (
        "signals-scout-background"
        if skill_name == DEFAULT_BACKGROUND_SKILL_NAME
        else f"signals-scout-background:{skill_name}"
    )
    digest = hashlib.sha256(f"{salt}:{team_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


# Payload key: a `{skill_name: percent}` map. It sets the share of projects (0-100) whose scout uses
# the default pre-check its canonical skill ships. A skill that is absent reads as 0, so a new
# default stays off until the flag names it, and the rest of the projects form the control group.
PRECHECK_DEFAULT_ROLLOUT_KEY = "precheck_default_rollout"


def _parse_precheck_default_rollout(payload: dict | None) -> dict[str, int]:
    raw = (payload or {}).get(PRECHECK_DEFAULT_ROLLOUT_KEY)
    if not isinstance(raw, dict):
        return {}
    return {
        name: max(0, min(100, percent))
        for name, percent in raw.items()
        if isinstance(name, str) and isinstance(percent, int) and not isinstance(percent, bool)
    }


def precheck_default_rollout_percent(skill_name: str) -> int:
    """The share of projects (0-100) that use this skill's default pre-check. 0 when the payload is unreadable."""
    return _parse_precheck_default_rollout(_read_flag_payload()).get(skill_name, 0)


def precheck_default_rollout_bucket(team_id: int, skill_name: str) -> int:
    """The stable 0-99 bucket of a project for one skill's default pre-check.

    A project uses the default when its bucket is below the skill's rollout percent, so a wider
    rollout keeps every project a narrower one included. The skill name is in the hash, so each
    skill gets its own control group.
    """
    digest = hashlib.sha256(f"signals-scout-precheck-default:{skill_name}:{team_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


def parse_background_lanes(payload: dict | None) -> tuple[BackgroundEnrollment, ...] | None:
    """Parse the background lanes, or return `None` when the coordinator must not act on them.

    `background_lanes` wins over `background` when both are present. `None` for a missing payload,
    no lane key at all, a `background_lanes` value that is not a list, any malformed lane, or two
    lanes with the same `skill_name`. One bad lane fails the whole list, because a lane that drops
    out reads as a removed lane, and a removed lane pauses its configs. An empty list is valid and
    removes every lane.
    """
    if payload is None:
        return None
    if BACKGROUND_LANES_KEY not in payload:
        lane = _parse_background(payload)
        return (lane,) if lane is not None else None

    if BACKGROUND_KEY in payload:
        logger.info("signals_scout: background_lanes is set, ignoring the background block")
    raw_lanes = payload[BACKGROUND_LANES_KEY]
    if not isinstance(raw_lanes, list):
        logger.warning("signals_scout: background_lanes is not a list, skipping background lanes")
        return None
    lanes: list[BackgroundEnrollment] = []
    for index, raw in enumerate(raw_lanes):
        lane = _parse_background_lane(raw, default_skill_name=None)
        if lane is None:
            logger.warning("signals_scout: malformed background lane, skipping background lanes", index=index)
            return None
        lanes.append(lane)
    skill_names = [lane.skill_name for lane in lanes]
    if len(set(skill_names)) != len(skill_names):
        logger.warning("signals_scout: duplicate background lane skill, skipping background lanes", skills=skill_names)
        return None
    return tuple(lanes)


def _parse_background(payload: dict | None) -> BackgroundEnrollment | None:
    """The older single `background` block as one lane. `None` when it is missing or malformed."""
    if payload is None:
        return None
    return _parse_background_lane(payload.get(BACKGROUND_KEY), default_skill_name=DEFAULT_BACKGROUND_SKILL_NAME)


def _parse_background_lane(raw: object, *, default_skill_name: str | None) -> BackgroundEnrollment | None:
    """Parse one lane, or return `None` when the coordinator must not act on it.

    `None` for a lane that is not an object, a `skill_name` that is not a non-empty string (a
    `background_lanes` entry has no default skill), a `team_ids` that is not a list of integer ids,
    or an `audience` that is not a known value. A malformed `team_ids` must not read as an empty
    list, because an empty list pauses every config of the lane. `enabled` and `require_precheck`
    are on only for a literal `true`. An absent or malformed `interval_minutes`,
    `max_new_teams_per_tick`, `bands` entry, `backoff`, or `budget` falls back to its default and
    does not invalidate the lane.
    """
    if not isinstance(raw, dict):
        return None

    skill_name = raw.get("skill_name", default_skill_name)
    if not isinstance(skill_name, str) or not skill_name.strip():
        return None

    audience = raw.get("audience", SignalScoutBackgroundBand.Audience.NOT_SET_UP)
    if audience not in SignalScoutBackgroundBand.Audience.values:
        return None

    raw_team_ids = raw.get("team_ids", [])
    if not isinstance(raw_team_ids, list) or not all(
        isinstance(team_id, int) and not isinstance(team_id, bool) for team_id in raw_team_ids
    ):
        return None

    max_new = _positive_int_or_none(raw.get("max_new_teams_per_tick"))
    return BackgroundEnrollment(
        enabled=raw.get("enabled") is True,
        skill_name=skill_name.strip(),
        team_ids=frozenset(raw_team_ids),
        interval_minutes=_positive_int_or_none(raw.get("interval_minutes")),
        max_new_teams_per_tick=max_new if max_new is not None else DEFAULT_BACKGROUND_MAX_NEW_TEAMS_PER_TICK,
        bands=_parse_background_bands(raw.get("bands")),
        backoff=_parse_background_backoff(raw.get("backoff")),
        budget=_parse_background_budget(raw.get("budget")),
        audience=SignalScoutBackgroundBand.Audience(audience),
        require_precheck=raw.get("require_precheck") is True,
    )


def _enrolled_team_ids(payload: dict | None) -> set[int]:
    """Explicit enrolled project ids (skip removed) — the back-compat view of `_parse_enrollment`
    for the metadata path and existing callers.

    Does NOT reflect the `"*"` wildcard: the coordinator reads `_parse_enrollment` directly so it
    can resolve the config-derived wildcard set, while `enrolled` in the UI metadata folds the
    wildcard in via `_resolve_enrolled`.
    """
    enrollment = _parse_enrollment(payload)
    return enrollment.explicit - enrollment.skip


def _team_configs(payload: dict | None) -> dict[int, dict]:
    """Optional per-team config overrides, parsed from the same `signals-scout` flag payload as
    enrollment. Returns `{team_id: config_dict}`.

    Payload key `team_configs` is a `{team_id: {…}}` map — a forward-looking per-team override
    bag. Today the only honored key is `max_runs_per_tick` (overrides `MAX_RUNS_PER_TEAM_PER_TICK`
    for that team — give an important dogfooder more headroom or hold a noisy one lower, no
    deploy); add more per-team settings under the same blob later. The override takes precedence
    over the global default for its team; teams not listed keep the global default.

    Absent/malformed (`None` payload included) → `{}` (everyone on the defaults). Defensive
    parse: JSON object keys arrive as strings so they're coerced to int; entries whose value
    isn't a dict are dropped. Each consumer validates the specific key it reads (see
    `_allocate_tick_budget._team_cap`). Keys are canonicalized to parent projects at planning
    time (see `_canonicalize_team_config_keys`).
    """
    if payload is None:
        return {}

    raw = payload.get("team_configs", {})
    if not isinstance(raw, dict):
        return {}

    configs: dict[int, dict] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        try:
            team_id = int(key)
        except (TypeError, ValueError):
            continue
        configs[team_id] = value
    return configs


def _default_team_config(payload: dict | None) -> dict:
    """Fleet-wide default config applied to every enrolled team, parsed from the `signals-scout`
    flag payload key `default_team_config`.

    Same inner shape as a `team_configs` entry (today: `max_runs_per_tick`). It sits between a
    per-team `team_configs` override and the code constant in `_resolve_max_runs_per_tick`, so a
    single fleet-wide cost guardrail (e.g. cap every enrolled team at 1 run/tick for launch) can
    be set in the flag UI with no deploy, while specific teams still get more headroom via
    `team_configs`. Absent/malformed (`None` payload included) → `{}` (everyone falls back to the
    code constants — unchanged behaviour).
    """
    if payload is None:
        return {}
    raw = payload.get("default_team_config", {})
    return raw if isinstance(raw, dict) else {}


def _resolve_max_runs_per_tick(team_id: int, team_configs: dict[int, dict], default_team_config: dict) -> int:
    """Effective per-tick cap for a team, most-specific layer first.

    `team_configs[team_id]` (per-team override) → `default_team_config` (fleet-wide default) →
    `MAX_RUNS_PER_TEAM_PER_TICK` (code constant). Both flag blobs are arbitrary JSON, so the
    `max_runs_per_tick` value is validated at each layer (positive int, not bool); an absent or
    malformed value falls through to the next layer rather than failing the tick.
    """
    for source in ((team_configs.get(team_id) or {}), default_team_config):
        override = source.get(TEAM_CONFIG_MAX_RUNS_PER_TICK)
        if isinstance(override, int) and not isinstance(override, bool) and override > 0:
            return override
    return MAX_RUNS_PER_TEAM_PER_TICK


def _resolve_max_runs_per_day(team_id: int, team_configs: dict[int, dict], default_team_config: dict) -> int | None:
    """Effective per-team daily run budget, most-specific layer first.

    `team_configs[team_id]` (per-team override) → `default_team_config` (fleet-wide default) →
    `MAX_RUNS_PER_TEAM_PER_DAY` (code constant, `None` = unbounded). Same per-layer fallback and
    validation (positive int, not bool) as `_resolve_max_runs_per_tick`: a malformed value at one
    layer falls through to the next rather than failing the tick. `None` means no daily cap — only
    the per-tick cap binds, the historical behaviour.
    """
    for source in ((team_configs.get(team_id) or {}), default_team_config):
        override = source.get(TEAM_CONFIG_MAX_RUNS_PER_DAY)
        if isinstance(override, int) and not isinstance(override, bool) and override > 0:
            return override
    return MAX_RUNS_PER_TEAM_PER_DAY


def resolve_max_enabled_scouts(config_layers: Sequence[dict] | None) -> int:
    """Effective enabled-scout ceiling for one project, most-specific layer first.

    `config_layers` are the project's flag config layers in precedence order — its `team_configs`
    entry, then the fleet `default_team_config`. The first layer carrying a positive int wins; an
    absent or malformed value (null, zero, negative, fractional, string, bool) falls through to the
    next layer and finally to `MAX_ENABLED_SCOUTS_PER_TEAM`, so a typo cannot silently widen or
    narrow a project's allowance.

    The single resolver every enforcement point reads, so the cap the API reports is the cap
    registration and resume apply. Callers that already hold the layers (the coordinator, the
    on-demand sync) pass them and pay no extra flag read; request-context callers use
    `max_enabled_scouts_for_team`.
    """
    for source in config_layers or ():
        override = source.get(TEAM_CONFIG_MAX_ENABLED_SCOUTS)
        if isinstance(override, int) and not isinstance(override, bool) and override > 0:
            return override
    return MAX_ENABLED_SCOUTS_PER_TEAM


def _resolve_enabled_scout_limit(canonical_team_id: int, config_layers: Sequence[dict]) -> int:
    return resolve_max_enabled_scouts(config_layers)


def max_enabled_scouts_for_team(canonical_team_id: int) -> int:
    """One flag-payload read → this project's enabled-scout ceiling.

    `canonical_team_id` must be the parent/project id; `team_configs` keys are canonicalized so a
    child-environment override still resolves, and an explicit parent-keyed entry wins over one
    keyed on a child. A missing or unreadable payload yields `MAX_ENABLED_SCOUTS_PER_TEAM`.
    """
    return _resolve_enabled_scout_limit(canonical_team_id, team_config_layers_for_team(canonical_team_id))


def team_config_layers_for_team(canonical_team_id: int) -> list[dict]:
    """One flag-payload read → this project's config layers, most specific first: its `team_configs`
    entry, then the fleet `default_team_config`. A missing or unreadable payload yields `[{}, {}]`.

    For request-context resolvers that read a key the coordinator does not, such as the message cap
    (`message_routes.resolve_scout_message_cap`). `canonical_team_id` must be the parent/project id.
    """
    payload = _read_flag_payload()
    team_configs = _canonicalize_team_config_keys(_team_configs(payload))
    return [team_configs.get(canonical_team_id) or {}, _default_team_config(payload)]


# Flag payload key overriding the GLOBAL per-tick dispatch ceiling (the coordinator's
# `MAX_RUNS_PER_TICK`). Read fresh each tick like the per-team caps, so the fleet-wide ceiling can
# be raised with no deploy if enrollment grows past the default's headroom (e.g. a launch blast
# enrolls thousands of teams at once via the `"*"` wildcard), or lowered to throttle spend in an
# incident. Absent / malformed / non-positive → the code default the coordinator passes in.
GLOBAL_MAX_RUNS_PER_TICK_KEY = "max_runs_per_tick_global"


def _resolve_global_max_runs_per_tick(payload: dict | None, default: int) -> int:
    """Effective global per-tick dispatch ceiling: the flag override if valid, else `default`.

    `default` is the coordinator's `MAX_RUNS_PER_TICK` constant, passed in to avoid a circular
    import (the coordinator imports this module, not vice versa). A positive-int override wins
    (raise or lower); anything else falls through to the default rather than failing the tick.
    """
    if payload is None:
        return default
    override = payload.get(GLOBAL_MAX_RUNS_PER_TICK_KEY)
    if isinstance(override, int) and not isinstance(override, bool) and override > 0:
        return override
    return default


DISPATCH_SMEAR_SECONDS_KEY = "dispatch_smear_seconds"


def _resolve_dispatch_smear_seconds(payload: dict | None, default: int) -> int:
    """The smear window from the flag, else `default`, capped at `MAX_DISPATCH_SMEAR_SECONDS`.

    The cap keeps the runs of one tick out of the next tick.
    """
    if payload is None:
        return min(default, MAX_DISPATCH_SMEAR_SECONDS)
    override = payload.get(DISPATCH_SMEAR_SECONDS_KEY)
    if isinstance(override, int) and not isinstance(override, bool) and override >= 0:
        return min(override, MAX_DISPATCH_SMEAR_SECONDS)
    return min(default, MAX_DISPATCH_SMEAR_SECONDS)


# Flag payload key that moves the smear from the coordinator into each child. On, the coordinator
# starts every child of the tick at once, and each child sleeps a stable per-config delay inside the
# smear window before it starts work. Off, the coordinator dispatches in paced batches. Absent or
# malformed → off.
CHILD_START_DELAY_KEY = "child_start_delay"


def _resolve_child_start_delay(payload: dict | None) -> bool:
    """Whether children carry their own start delay. Only a literal `true` turns it on."""
    return payload is not None and payload.get(CHILD_START_DELAY_KEY) is True


# Flag payload key toggling slot-aligned dispatch anchors (the coordinator's `_slot_anchor`). On,
# a dispatched scout's `last_run_at` is stamped at its own stable slot on the tick grid, so tick
# latency stops pushing whole cohorts onto later ticks and merging them into ever larger waves.
# Set `false` to fall back to stamping the wall clock, which is the only way back to the previous
# behaviour without a deploy. Absent / malformed → on.
SLOT_ALIGNED_DISPATCH_KEY = "slot_aligned_dispatch"


def _resolve_slot_aligned_dispatch(payload: dict | None) -> bool:
    """Whether the coordinator stamps slot-aligned dispatch anchors. Only a literal boolean is
    honored, so a typo'd override can't silently flip the fleet's dispatch spread either way."""
    if payload is None:
        return True
    override = payload.get(SLOT_ALIGNED_DISPATCH_KEY)
    if isinstance(override, bool):
        return override
    return True


def _resolve_github_read_access(team_id: int, team_configs: dict[int, dict], default_team_config: dict) -> bool:
    """Whether report-channel scouts on this team get the `gh` evidence prompt guidance,
    most-specific layer first: `team_configs[team_id]` → `default_team_config` → on. Only a
    literal boolean is honored at each layer; anything else falls through, so a typo'd override
    can't silently flip the posture either way. Defaulting on is safe because the guidance is
    additionally preflighted on a mintable team-level install, and the token itself is read-only.
    """
    for source in ((team_configs.get(team_id) or {}), default_team_config):
        override = source.get(TEAM_CONFIG_GITHUB_READ_ACCESS)
        if isinstance(override, bool):
            return override
    return True


def resolve_inactivity_backoff(
    team_id: int, team_configs: dict[int, dict], default_team_config: dict
) -> BackgroundBackoff | None:
    """The team's `inactivity_backoff`, or None when it is off. `factor` and `max_interval_minutes`
    default to doubling up to once a month.

    Unlike the boolean keys, a malformed block at the team layer turns the backoff off rather than
    falling through, because the sweep then warns and pauses as it always did, which is the safe side.
    """
    for source in ((team_configs.get(team_id) or {}), default_team_config):
        if TEAM_CONFIG_INACTIVITY_BACKOFF in source:
            raw = source[TEAM_CONFIG_INACTIVITY_BACKOFF]
            return _parse_background_backoff({**DEFAULT_INACTIVITY_BACKOFF, **raw} if isinstance(raw, dict) else raw)
    return None


def inactivity_backoff_resolver() -> Callable[[int], BackgroundBackoff | None]:
    """One flag-payload read, then a per-team lookup, for callers that walk many teams."""
    payload = _read_flag_payload()
    team_configs = _canonicalize_team_config_keys(_team_configs(payload))
    default_team_config = _default_team_config(payload)
    return lambda team_id: resolve_inactivity_backoff(team_id, team_configs, default_team_config)


def github_read_access_for_team(canonical_team_id: int) -> bool:
    """One-shot flag-payload read → whether this (canonical) team's report-channel scouts get the
    `gh` evidence prompt guidance. Missing/unreadable payload → on (the default posture)."""
    payload = _read_flag_payload()
    team_configs = _canonicalize_team_config_keys(_team_configs(payload))
    return _resolve_github_read_access(canonical_team_id, team_configs, _default_team_config(payload))


def _resolve_withheld_skills(team_id: int, team_configs: dict[int, dict], default_team_config: dict) -> set[str]:
    """Skill names held back from a team, resolved most-specific layer first.

    `team_configs[team_id].withheld_skills` (per-team override) → `default_team_config.withheld_skills`
    (fleet-wide default) → none. Replace-not-merge, same as `enabled_skills`: the first layer
    carrying a valid `list[str]` wins outright, so a team can override the fleet default with its
    own list — or with `[]` to release the full fleet (withhold nothing). A malformed value at a
    layer (not a list of strings) falls through to the next, so a typo can't silently un-withhold a
    scout. Absent at both layers → empty set (nothing withheld, unchanged behaviour).

    A skill withheld by the fleet default is released for this team when its bucket falls inside
    `default_team_config.withheld_release_rollout`, or when the team is enrolled in the skill's
    `withheld_release_experiments` entry with the `test` variant. `team_id` must be the canonical
    id, because the buckets hash it.
    """
    team_withheld = _parse_skill_names((team_configs.get(team_id) or {}).get(TEAM_CONFIG_WITHHELD_SKILLS))
    if team_withheld is not None:
        return team_withheld
    fleet_withheld = _parse_skill_names(default_team_config.get(TEAM_CONFIG_WITHHELD_SKILLS))
    if fleet_withheld is None:
        return set()
    rollout = _parse_withheld_release_rollout(default_team_config)
    experiments = _parse_withheld_release_experiments(default_team_config)
    return {name for name in fleet_withheld if not _withheld_release_released(team_id, name, rollout, experiments)}


def _withheld_release_released(
    team_id: int, skill_name: str, rollout: dict[str, int], experiments: dict[str, WithheldReleaseExperiment]
) -> bool:
    if withheld_release_bucket(team_id, skill_name) < rollout.get(skill_name, 0):
        return True
    arm = _withheld_release_arm(team_id, skill_name, rollout, experiments)
    return arm is not None and arm.variant == WITHHELD_RELEASE_TEST_VARIANT


def _parse_skill_names(raw: object) -> set[str] | None:
    if isinstance(raw, list) and all(isinstance(name, str) for name in raw):
        return set(raw)
    return None


def _parse_withheld_release_rollout(default_team_config: dict) -> dict[str, int]:
    raw = default_team_config.get(TEAM_CONFIG_WITHHELD_RELEASE_ROLLOUT)
    if not isinstance(raw, dict):
        return {}
    # An out-of-range percent is dropped rather than clamped, because clamping a typo such as 500
    # to 100 would release the withheld scout to every project.
    return {
        name: percent
        for name, percent in raw.items()
        if isinstance(name, str) and isinstance(percent, int) and not isinstance(percent, bool) and 0 <= percent <= 100
    }


def withheld_release_bucket(team_id: int, skill_name: str) -> int:
    """The stable 0-99 bucket of a project for releasing one fleet-withheld scout.

    A project is released when its bucket is below the skill's rollout percent, so a wider percent
    keeps every project a narrower one released. The skill name is in the hash, so each scout
    releases to its own cohort.
    """
    digest = hashlib.sha256(f"signals-scout-withheld-release:{skill_name}:{team_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


@frozen
class WithheldReleaseExperiment:
    flag_key: str
    enrollment_percent: int


def _parse_withheld_release_experiments(default_team_config: dict) -> dict[str, WithheldReleaseExperiment]:
    raw = default_team_config.get(TEAM_CONFIG_WITHHELD_RELEASE_EXPERIMENTS)
    if not isinstance(raw, dict):
        return {}
    experiments = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        flag_key = entry.get("flag_key")
        percent = entry.get("enrollment_percent")
        # Dropped rather than clamped, like the rollout percent, so a typo enrolls nobody.
        if (
            isinstance(flag_key, str)
            and flag_key.strip()
            and isinstance(percent, int)
            and not isinstance(percent, bool)
            and 0 <= percent <= 100
        ):
            experiments[name] = WithheldReleaseExperiment(flag_key=flag_key, enrollment_percent=percent)
    return experiments


def withheld_release_enrollment_bucket(team_id: int, flag_key: str) -> int:
    """The stable 0-99 bucket that enrolls a project in a release experiment.

    A project is enrolled when its bucket is below the enrollment percent, so a wider percent keeps
    every project a narrower one enrolled. It hashes the flag key with its own salt, so it does not
    follow the release bucket.
    """
    digest = hashlib.sha256(f"signals-scout-withheld-release-enrollment:{flag_key}:{team_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


def withheld_release_variant(team_id: int, flag_key: str) -> str:
    """The variant of a project in a release experiment, an even split that ignores the enrollment percent."""
    digest = hashlib.sha256(f"signals-scout-withheld-release-variant:{flag_key}:{team_id}".encode()).digest()
    return WITHHELD_RELEASE_TEST_VARIANT if digest[0] % 2 == 0 else WITHHELD_RELEASE_CONTROL_VARIANT


@frozen
class WithheldReleaseArm:
    skill_name: str
    flag_key: str
    variant: str
    enrollment_bucket: int
    enrollment_percent: int


def _withheld_release_arm(
    team_id: int, skill_name: str, rollout: dict[str, int], experiments: dict[str, WithheldReleaseExperiment]
) -> WithheldReleaseArm | None:
    experiment = experiments.get(skill_name)
    if experiment is None:
        return None
    # The rollout released this project before the experiment, and the split did not assign it.
    if withheld_release_bucket(team_id, skill_name) < rollout.get(skill_name, 0):
        return None
    enrollment_bucket = withheld_release_enrollment_bucket(team_id, experiment.flag_key)
    if enrollment_bucket >= experiment.enrollment_percent:
        return None
    return WithheldReleaseArm(
        skill_name=skill_name,
        flag_key=experiment.flag_key,
        variant=withheld_release_variant(team_id, experiment.flag_key),
        enrollment_bucket=enrollment_bucket,
        enrollment_percent=experiment.enrollment_percent,
    )


def withheld_release_arms(
    team_id: int, team_configs: dict[int, dict], default_team_config: dict
) -> list[WithheldReleaseArm]:
    """The experiment arm of a project for each fleet-withheld scout it is enrolled in.

    A project with its own `withheld_skills` list is in no experiment, because that list is a choice
    and not a random assignment. `team_id` must be the canonical id, because the buckets hash it.
    """
    if _parse_skill_names((team_configs.get(team_id) or {}).get(TEAM_CONFIG_WITHHELD_SKILLS)) is not None:
        return []
    fleet_withheld = _parse_skill_names(default_team_config.get(TEAM_CONFIG_WITHHELD_SKILLS))
    if not fleet_withheld:
        return []
    experiments = _parse_withheld_release_experiments(default_team_config)
    rollout = _parse_withheld_release_rollout(default_team_config)
    arms = (_withheld_release_arm(team_id, name, rollout, experiments) for name in sorted(fleet_withheld))
    return [arm for arm in arms if arm is not None]


def withheld_skills_for_team(canonical_team_id: int) -> set[str]:
    """Resolve the holdback denylist for one (canonical) team in a single flag-payload read.

    The coordinator resolves withholding from a payload it already read for the tick; this is the
    one-shot equivalent for request-context callers (the on-demand `scout-config-sync`
    endpoint), so the HTTP path enforces the same holdback as the scheduled path and a held-back
    scout can't be seeded/enabled by a manual fleet materialization. `canonical_team_id` must be
    the parent/project id; `team_configs` keys are canonicalized so a child-keyed override still
    resolves. A missing/unreadable payload yields an empty set (nothing withheld).
    """
    payload = _read_flag_payload()
    team_configs = _canonicalize_team_config_keys(_team_configs(payload))
    return _resolve_withheld_skills(canonical_team_id, team_configs, _default_team_config(payload))


def _resolve_setup_default_skills(
    team_id: int, team_configs: dict[int, dict], default_team_config: dict
) -> list[str] | None:
    """The `setup_default_skills` list for a team, most-specific layer first.

    Replace-not-merge like `withheld_skills`: the first layer carrying a valid `list[str]` wins, and
    a malformed value falls through to the next layer. `None` when neither layer sets one.
    """
    for source in ((team_configs.get(team_id) or {}), default_team_config):
        raw = source.get(TEAM_CONFIG_SETUP_DEFAULT_SKILLS)
        if isinstance(raw, list) and all(isinstance(name, str) for name in raw):
            return list(raw)
    return None


def setup_default_skills_for_team(canonical_team_id: int) -> list[str]:
    """The canonical scouts Inbox quick setup should enable for this (canonical) team, general first.

    General is always included because quick activation is refused without it. A listed name is
    dropped when it is not a canonical scout, is a system scout, is withheld from the team, or is
    being retired. The list is cut to fit the setup draft and the team's enabled-scout cap, so
    activation never fails on a cap the draft could have respected. A missing payload or key gives
    general only.
    """
    payload = _read_flag_payload()
    team_configs = _canonicalize_team_config_keys(_team_configs(payload))
    default_team_config = _default_team_config(payload)
    listed = _resolve_setup_default_skills(canonical_team_id, team_configs, default_team_config) or []
    withheld = _resolve_withheld_skills(canonical_team_id, team_configs, default_team_config)
    canonical = canonical_skill_names()
    skills = [SETUP_REQUIRED_SKILL]
    for name in listed:
        if (
            name not in skills
            and name in canonical
            and name not in SYSTEM_SCOUT_NAMES
            and name not in withheld
            and canonical_deprecation_for(name) is None
        ):
            skills.append(name)
    skills = skills[:MAX_SETUP_DEFAULT_SKILLS]
    if len(skills) == 1:
        return skills

    max_enabled = _resolve_enabled_scout_limit(
        canonical_team_id, [team_configs.get(canonical_team_id) or {}, default_team_config]
    )
    enabled = set(
        SignalScoutConfig.objects.for_team(canonical_team_id).filter(enabled=True).values_list("skill_name", flat=True)
    )
    # Setup never disables a scout, so every enabled config keeps its slot. Only a scout that setup
    # turns on takes a free slot, and general takes one first because activation needs it.
    free_slots = max_enabled - len(enabled) - (SETUP_REQUIRED_SKILL not in enabled)
    selected = [SETUP_REQUIRED_SKILL]
    for name in skills[1:]:
        if name in enabled:
            selected.append(name)
        elif free_slots > 0:
            selected.append(name)
            free_slots -= 1
    return selected


def resolve_sync_seed_inputs(canonical_team_id: int) -> tuple[list[dict], set[str]]:
    """One flag-payload read → `(seed_config_layers, withheld_skills)` for the on-demand `sync` path.

    The `sync` endpoint needs both the seed posture and the holdback denylist; resolving them from a
    single read keeps them on the same snapshot (the same single-read discipline the coordinator
    uses), so the withheld set and the seed layers can't be derived from two different flag states if
    the flag changes mid-request.

    `seed_config_layers` (most-specific first: the team's `team_configs` override over the fleet
    `default_team_config`) mirror what the coordinator builds for the scheduled path, so the on-demand
    materialization (the product-autonomy-gated wizard's self-driving program) seeds the SAME launch
    posture (e.g. general-only, daily) instead of the full fleet enabled — without this the self-serve
    path silently bypassed the launch cost posture. `canonical_team_id` must be the parent/project id;
    `team_configs` keys are canonicalized so a child-keyed override still resolves. A missing/unreadable
    payload yields `([{}, {}], set())` → the historical full-fleet seed, nothing withheld.
    """
    return sync_seed_inputs_from_payload(canonical_team_id, _read_flag_payload())


def sync_seed_inputs_from_payload(canonical_team_id: int, payload: dict | None) -> tuple[list[dict], set[str]]:
    """`resolve_sync_seed_inputs` over a payload the caller already read, so it can derive more from the same snapshot."""
    team_configs = _canonicalize_team_config_keys(_team_configs(payload))
    default_team_config = _default_team_config(payload)
    seed_config_layers = [team_configs.get(canonical_team_id) or {}, default_team_config]
    withheld = _resolve_withheld_skills(canonical_team_id, team_configs, default_team_config)
    return seed_config_layers, withheld


def _runs_today_by_team(team_ids: set[int], window_start: datetime) -> dict[int, int]:
    """Scout runs dispatched per team within the trailing daily-budget window.

    Counts `SignalScoutRun` bridge rows (created at run start), so the budget tracks runs that
    actually happened — the durable, cost-relevant signal. Uses the unscoped `all_teams` manager,
    matching the coordinator's other cross-team reads. A run dispatched this tick but not yet
    started isn't counted until its row lands; the per-tick cap bounds that brief window.
    """
    if not team_ids:
        return {}
    rows = (
        SignalScoutRun.all_teams.filter(team_id__in=team_ids, created_at__gte=window_start)
        .values("team_id")
        .annotate(n=Count("id"))
    )
    return {row["team_id"]: row["n"] for row in rows}


def _canonicalize_team_config_keys(team_configs: dict[int, dict]) -> dict[int, dict]:
    """Remap child-env config keys to their parent project id so per-team overrides line up with
    the canonical team ids planning uses — `_participating_teams` canonicalizes enrollment the
    same way, so an operator listing a child env id in both `guaranteed_team_ids` and
    `team_configs` keeps its override. If both a parent and one of its child envs are keyed, the
    explicit parent-keyed config wins regardless of dict order."""
    if not team_configs:
        return team_configs
    parent_of = {
        team_id: (parent_id or team_id)
        for team_id, parent_id in Team.objects.filter(id__in=team_configs.keys()).values_list("id", "parent_team_id")
    }
    canonical: dict[int, dict] = {}
    for team_id, config in team_configs.items():
        canonical_id = parent_of.get(team_id, team_id)
        # A parent/standalone key (team_id == canonical_id) always wins; a child remap only
        # fills in when no parent-keyed config is present for that project.
        if team_id == canonical_id or canonical_id not in canonical:
            canonical[canonical_id] = config
    return canonical


def read_banner_message(payload: dict | None) -> str | None:
    """Editorial alpha/announcement banner from the flag payload, or `None` when unset.

    Absent key, non-string value, or a blank/whitespace-only string all collapse to `None` so the
    UIs render nothing rather than an empty banner.
    """
    if payload is None:
        return None
    message = payload.get(SIGNALS_SCOUT_BANNER_KEY)
    if not isinstance(message, str):
        return None
    return message.strip() or None


def _is_team_enrolled(canonical_team_id: int, enrolled_ids: set[int]) -> bool:
    """Whether a canonical project runs scouts, canonicalizing any child-env entries in the
    enrolled set to their parent the same way `_participating_teams` does — so an operator can
    list either the child env id or the parent project id in `guaranteed_team_ids`."""
    if canonical_team_id in enrolled_ids:
        return True
    canonical_enrolled = {
        (parent_id or team_id)
        for team_id, parent_id in Team.objects.filter(id__in=enrolled_ids).values_list("id", "parent_team_id")
    }
    return canonical_team_id in canonical_enrolled


def _resolve_enrolled(canonical_team_id: int, enrollment: Enrollment) -> bool:
    """Whether a project runs scouts, honoring the `"*"` wildcard.

    A skipped team is never enrolled. Otherwise enrolled iff the wildcard is set (everyone is in —
    the UI gates whether they actually HAVE configs) or the team is in the explicit allowlist.
    Canonicalizes child-env ids the same way the coordinator does (`_is_team_enrolled`)."""
    if enrollment.drained or _is_team_enrolled(canonical_team_id, enrollment.skip):
        return False
    if enrollment.wildcard:
        return True
    return _is_team_enrolled(canonical_team_id, enrollment.explicit) or ResearchAccessPolicy.enrolled(canonical_team_id)


def team_is_enrolled(canonical_team_id: int) -> bool:
    """Whether a canonical project runs scouts, as the `signals-scout` flag payload says right now."""
    return _resolve_enrolled(canonical_team_id, _parse_enrollment(_read_flag_payload()))


@dataclass(frozen=True)
class ScoutTeamLimits:
    """A team's effective scout run caps + current usage, all resolved the way dispatch enforces."""

    max_runs_per_tick: int
    max_runs_per_day: int | None
    runs_today: int
    runs_remaining_today: int | None
    max_enabled_scouts: int


@dataclass(frozen=True)
class ScoutTeamMetadata:
    """Team-scoped scout metadata for the UI surfaces: enrollment, the editorial banner, and the
    enforced limits/usage. The banner is fleet-wide (one string in the flag); limits are per-team."""

    enrolled: bool
    banner_message: str | None
    limits: ScoutTeamLimits

    def as_dict(self) -> dict:
        return {
            "enrolled": self.enrolled,
            "banner_message": self.banner_message,
            "limits": {
                "max_runs_per_tick": self.limits.max_runs_per_tick,
                "max_runs_per_day": self.limits.max_runs_per_day,
                "runs_today": self.limits.runs_today,
                "runs_remaining_today": self.limits.runs_remaining_today,
                "max_enabled_scouts": self.limits.max_enabled_scouts,
            },
        }


def resolve_team_metadata(canonical_team_id: int) -> ScoutTeamMetadata:
    """Resolve a team's enforced scout limits + the announcement banner from the `signals-scout`
    flag, in one flag-payload read.

    `canonical_team_id` must be the parent/project id (the HTTP surface passes
    `_canonical_team_id(view)`). Caps use the exact three-layer resolution the coordinator
    enforces at dispatch (`team_configs[team]` → `default_team_config` → code constant), so the
    reported numbers match what dispatch actually allows — the whole point of the endpoint is to
    show the user the *enforced* throttle, not the value they think they set. `runs_today` is the
    trailing-24h dispatched-run count; `runs_remaining_today` is `None` when the daily budget is
    unbounded.
    """
    payload = _read_flag_payload()
    team_configs = _canonicalize_team_config_keys(_team_configs(payload))
    default_team_config = _default_team_config(payload)

    max_runs_per_day = _resolve_max_runs_per_day(canonical_team_id, team_configs, default_team_config)
    runs_today = _runs_today_by_team({canonical_team_id}, timezone.now() - DAILY_BUDGET_WINDOW).get(
        canonical_team_id, 0
    )
    runs_remaining_today = None if max_runs_per_day is None else max(0, max_runs_per_day - runs_today)

    return ScoutTeamMetadata(
        enrolled=_resolve_enrolled(canonical_team_id, _parse_enrollment(payload)),
        banner_message=read_banner_message(payload),
        limits=ScoutTeamLimits(
            max_runs_per_tick=_resolve_max_runs_per_tick(canonical_team_id, team_configs, default_team_config),
            max_runs_per_day=max_runs_per_day,
            runs_today=runs_today,
            runs_remaining_today=runs_remaining_today,
            max_enabled_scouts=_resolve_enabled_scout_limit(
                canonical_team_id, [team_configs.get(canonical_team_id) or {}, default_team_config]
            ),
        ),
    )
