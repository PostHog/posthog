"""Pre-dispatch gates shared by every off-schedule scout run.

Two entry points start a scout outside its schedule: the `run` endpoint (`views.py`, a human
pressing "Run now") and a workflow's "Run scout" step (`workflow_runs.py`). Both must honour the
controls the scheduled coordinator already applies, or a trigger routes around a rollout
kill-switch and repeated triggers blow past the daily cap. They live here rather than in either
caller so the next entry point can't ship without them.

Each gate returns a `ScoutRunRejection` (or `None` to proceed) rather than raising, because the
callers speak different transports: DRF exceptions for the endpoint, HTTP status codes the workflow
step reads as a graceful skip for the service-to-service path.
"""

from __future__ import annotations

from datetime import timedelta
from enum import Enum

from django.db.models import QuerySet
from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.models import Team

from products.signals.backend.daily_limit import daily_report_limit_gate
from products.signals.backend.models import SignalScoutConfig, SignalScoutRun
from products.signals.backend.pacing import capture_signal_report_daily_pacing_paused, daily_pacing_gate
from products.signals.backend.quota import (
    capture_signal_report_quota_paused,
    self_driving_limit_name,
    self_driving_quota_gate,
)
from products.signals.backend.scout_harness.limits import (
    SCOUT_TRIAL_METADATA_KEY,
    STALE_RUN_CUTOFF_S,
    TRIGGERED_BY_WORKFLOW,
    WORKFLOW_RUN_COOLDOWN_S,
)
from products.signals.backend.scout_harness.spend_limits import spend_limit_states
from products.signals.backend.scout_harness.team_limits import (
    DAILY_BUDGET_WINDOW,
    _canonicalize_team_config_keys,
    _default_team_config,
    _parse_enrollment,
    _read_flag_payload,
    _resolve_enrolled,
    _resolve_max_runs_per_day,
    _runs_today_by_team,
    _team_configs,
)
from products.tasks.backend.facade import api as tasks_facade

# Metadata key the runner stamps the trigger source under, read here for the workflow cooldown.
TRIGGERED_BY_METADATA_KEY = "triggered_by"


class ScoutRunRejectionKind(Enum):
    """How a caller should surface the rejection. Mirrors the HTTP semantics both callers use."""

    NOT_FOUND = "not_found"
    FORBIDDEN = "forbidden"
    THROTTLED = "throttled"
    CONFLICT = "conflict"


@frozen
class ScoutRunRejection:
    """Why a dispatch was refused. `reason` is the stable machine-readable slug (logs, metrics);
    `detail` is the message a caller surfaces."""

    kind: ScoutRunRejectionKind
    reason: str
    detail: str


def check_fleet_gates(
    team_id: int, *, check_run_budget: bool = True, requested_runs: int = 1
) -> ScoutRunRejection | None:
    """The fleet-level controls the scheduled coordinator enforces, applied to an off-schedule run.

    Reads the `signals-scout` flag payload once, the same snapshot the coordinator plans off, for
    the enrollment kill switch (a project in `skip_team_ids`, or one not enrolled at all, never runs
    scheduled scouts, so a trigger must not either) and the rolling-24h `max_runs_per_day` budget,
    whose tally off-schedule runs share because they land the same `SignalScoutRun` rows.

    `team_id` is the canonical (parent) project id, matching how the coordinator plans; team config
    keys are canonicalized the same way so a child-env override still lines up.
    """
    payload = _read_flag_payload()
    if not _resolve_enrolled(team_id, _parse_enrollment(payload)):
        return ScoutRunRejection(
            kind=ScoutRunRejectionKind.FORBIDDEN,
            reason="not_enrolled",
            detail="Signals scouts are not enabled for this project.",
        )

    if not check_run_budget or requested_runs == 0:
        return None

    team_configs = _canonicalize_team_config_keys(_team_configs(payload))
    per_day = _resolve_max_runs_per_day(team_id, team_configs, _default_team_config(payload))
    if per_day is not None:
        runs_today = _runs_today_by_team({team_id}, timezone.now() - DAILY_BUDGET_WINDOW).get(team_id, 0)
        if runs_today + requested_runs > per_day:
            return ScoutRunRejection(
                kind=ScoutRunRejectionKind.THROTTLED,
                reason="daily_run_budget",
                detail=(
                    "This project has reached its daily scout run budget. Try again later."
                    if requested_runs == 1
                    else f"This request needs {requested_runs} scout runs, but only {max(0, per_day - runs_today)} "
                    "remain in the project's daily scout run budget. Try again later."
                ),
            )
    return None


def check_spend_gates(team: Team, *, capture_analytics: bool = True) -> ScoutRunRejection | None:
    """Fail fast on the spend gates `run_signals_scout_activity` re-checks authoritatively, so
    a caller gets a clean throttle instead of a 202 whose run only skips.

    The quota side captures `signal_report_quota_paused` here rather than leaving it to the
    activity: a rejection dispatches nothing, so this is the only place an off-schedule run's
    pause is recorded. `team.organization` must be loaded for that capture.
    """
    quota_gate = self_driving_quota_gate(team)
    if quota_gate.limited and capture_analytics:
        capture_signal_report_quota_paused(team, report_id=None, stage="scout_run", enforced=quota_gate.enforced)
    if quota_gate.enforced:
        return ScoutRunRejection(
            kind=ScoutRunRejectionKind.THROTTLED,
            reason="quota_limited",
            detail=(
                f"New scout runs are paused because this project reached its self-driving {self_driving_limit_name(team)}. "
                "Work already underway will finish. Raise the limit in Settings > Billing or wait for usage to reset."
            ),
        )
    if daily_report_limit_gate(team).limited:
        return ScoutRunRejection(
            kind=ScoutRunRejectionKind.THROTTLED,
            reason="daily_report_limit",
            detail="This project reached its daily report limit. Try again tomorrow.",
        )
    pacing_gate = daily_pacing_gate(team)
    if pacing_gate.limited:
        if capture_analytics:
            capture_signal_report_daily_pacing_paused(team, report_id=None, stage="scout_run", gate=pacing_gate)
        return ScoutRunRejection(
            kind=ScoutRunRejectionKind.THROTTLED,
            reason="daily_spend_pacing",
            detail="This organization used today's share of its self-driving spending limit. Try again tomorrow.",
        )
    return None


def check_scout_spend_limit(config: SignalScoutConfig) -> ScoutRunRejection | None:
    """Reject a run of a scout that is at or over its own rolling spend limit.

    The coordinator applies the same read to scheduled runs (`spend_limits.spend_limit_states`), so a
    trigger cannot start a run the schedule would skip. A config without a limit runs no query.
    """
    state = spend_limit_states([config]).get(config.pk)
    if state is None or not state.reached:
        return None
    return ScoutRunRejection(
        kind=ScoutRunRejectionKind.THROTTLED,
        reason="scout_spend_limit_reached",
        detail=(
            f"This scout reached its spend limit of ${state.limit_usd:.2f} per {state.window}. "
            "It runs again when earlier spend leaves the window, or when you raise or remove the limit."
        ),
    )


def live_lane_runs(lane_runs: QuerySet[SignalScoutRun]) -> QuerySet[SignalScoutRun]:
    """Narrow `lane_runs` to runs with a QUEUED or IN_PROGRESS TaskRun newer than `STALE_RUN_CUTOFF_S`.

    The read has two steps on purpose. As one join, the planner can start from `posthog_task_run`
    and read many task runs of other products to find the few that belong to this lane. The first
    step reads only the lane's runs inside the cutoff from `signal_scout_run_recent_idx`. The
    second step joins those few runs to their TaskRuns by primary key.
    """
    live_cutoff = timezone.now() - timedelta(seconds=STALE_RUN_CUTOFF_S)
    recent_run_ids = list(lane_runs.filter(created_at__gte=live_cutoff).values_list("id", flat=True))
    if not recent_run_ids:
        return lane_runs.none()
    return lane_runs.filter(
        id__in=recent_run_ids,
        task_run__status__in=(tasks_facade.TaskRunStatus.QUEUED, tasks_facade.TaskRunStatus.IN_PROGRESS),
        task_run__created_at__gte=live_cutoff,
    )


def lane_has_live_run(lane_runs: QuerySet[SignalScoutRun]) -> bool:
    """Return whether one of `lane_runs` is live. See `live_lane_runs`."""
    return live_lane_runs(lane_runs).exists()


def scout_lane_runs(team_id: int, skill_name: str) -> QuerySet[SignalScoutRun]:
    """The runs of one `(canonical team, skill)` lane. Private trial runs are not part of the lane."""
    return (
        SignalScoutRun.objects.for_team(team_id)
        .filter(skill_name=skill_name)
        .exclude(metadata__has_key=SCOUT_TRIAL_METADATA_KEY)
    )


def check_run_in_flight(team_id: int, skill_name: str) -> ScoutRunRejection | None:
    """Reject when a *live* run for this `(canonical team, skill)` is already QUEUED or IN_PROGRESS.

    Mirrors the runner's authoritative single-flight (`runner._has_running_run`) so a trigger fails
    fast instead of dispatching a workflow the runner would only skip. Status flows from the linked
    `TaskRun`; covers a run started by any path — coordinator, manual, or workflow.

    A run older than `STALE_RUN_CUTOFF_S` is an orphan left by a crashed worker and deliberately
    does NOT count as in-flight. Otherwise this gate short-circuits before the dispatched run's
    `_self_heal_stale_runs` reap can clear it, wedging the lane until a scheduled tick happens to
    reap it — which never comes for a disabled scout, whose only run path is a trigger.
    """
    if not lane_has_live_run(scout_lane_runs(team_id, skill_name)):
        return None
    return ScoutRunRejection(
        kind=ScoutRunRejectionKind.CONFLICT,
        reason="run_in_flight",
        detail="A run for this scout is already in progress.",
    )


def check_workflow_cooldown(team_id: int, skill_name: str) -> ScoutRunRejection | None:
    """Reject a workflow-triggered fire inside `WORKFLOW_RUN_COOLDOWN_S` of the previous one.

    Counts only prior *workflow* fires: letting a scheduled patrol or a human's "Run now" extend
    the cooldown would make this path's behaviour depend on unrelated activity. Measured from run
    start, since that is what `created_at` records.

    The `created_at` floor is what keeps this cheap — `signal_scout_run_recent_idx` range-scans just
    the cooldown window, so the un-indexed `metadata` predicate only sees the rows inside it.

    A dispatch that has not yet written its run row is invisible to both this and the in-flight
    gate. Within this path Temporal's id-conflict policy closes that gap; across paths it stays
    open, the same pre-existing race the scheduled and manual paths already have with each other.
    """
    cutoff = timezone.now() - timedelta(seconds=WORKFLOW_RUN_COOLDOWN_S)
    recent = (
        SignalScoutRun.objects.for_team(team_id)
        .filter(
            skill_name=skill_name,
            created_at__gte=cutoff,
            **{f"metadata__{TRIGGERED_BY_METADATA_KEY}": TRIGGERED_BY_WORKFLOW},
        )
        .exists()
    )
    if not recent:
        return None
    return ScoutRunRejection(
        kind=ScoutRunRejectionKind.THROTTLED,
        reason="workflow_cooldown",
        detail=(f"This scout was already run from a workflow in the last {WORKFLOW_RUN_COOLDOWN_S // 60} minutes."),
    )
