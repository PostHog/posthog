"""The agent lane of a report check: dispatch a scout run, and wait for it to record a verdict.

A `metric_threshold` check is one query and one comparison, so the coordinator answers it in the
tick that collects it. Most of the inbox is not that shape. "Did the exception stop?" needs the
issue looked up, its recent events read, and the result weighed against what the fix changed, which
is a run rather than a comparison. This module is that second lane.

The split of responsibility is deliberate: this module only starts the run and records what came
back. It never decides the verdict, because the verdict is the run's whole job and the run is the
only thing that saw the evidence. A dispatch is therefore not a result, and the check stays active
with `dispatched_at` stamped until `scout-check-record-result` closes it or its window passes.

Most reports are pipeline-authored (error tracking, replay, and so on) and have no scout behind
them, so `skill_name` is optional: a check that names none runs on the fleet's follow-up scout.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

import structlog
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.dataclasses import frozen
from posthog.models import Team

from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.models import SignalReport, SignalReportArtefact, SignalReportCheck, SignalScoutConfig
from products.signals.backend.report_check_telemetry import capture_report_check_dispatch
from products.signals.backend.report_checks import AgentCheckConfig, parse_check_config
from products.signals.backend.report_lifecycle import (
    check_monitoring_disabled_organizations,
    legacy_agent_checks_enabled,
    report_status_filter,
)
from products.signals.backend.scout_harness.run_gates import (
    check_fleet_gates,
    check_run_in_flight,
    check_scout_spend_limit,
    check_spend_gates,
)
from products.signals.backend.scout_harness.team_limits import withheld_skills_for_team
from products.skills.backend.models.skills import LLMSkill

logger = structlog.get_logger(__name__)

# The lane a check runs on when its author named no skill. The fleet's follow-up scout already
# exists to re-measure resolved reports, and it is an operational scout, so it is seeded enabled on
# every enrolled team and exempt from the inactivity sweep and the enabled-scout cap. A person can
# still pause it by hand. The dispatch path then waits for the resume rather than working around it.
FALLBACK_CHECK_SKILL_NAME = "signals-scout-inbox-validation"

# How long a dispatched run has to record its verdict before the coordinator gives up on it. A scout
# activity is killed at `WORKFLOW_HARD_CEILING_S` (46 minutes) and the coordinator ticks every 30,
# so two hours is several ticks past any run that is still alive. Sized generously because the cost
# of waiting too long is one late verdict, while the cost of waiting too little is a second run
# dispatched over the top of a live one.
AGENT_CHECK_RESULT_WINDOW = timedelta(hours=2)

# How long a check waits after a dispatch the fleet refused for a reason that can pass: a run of the
# same scout already in flight, a project at its daily run budget, a paused spend gate, a paused scout.
# Shorter than the errored-run retry because none of these says anything is wrong with the check.
CHECK_DISPATCH_DEFER_AFTER = timedelta(hours=1)

# Bounds on the brief the run is dispatched with. The note renders verbatim into the prompt, so the
# parts taken from the report (its title, and the note whoever resolved or dismissed it typed) are
# cut rather than trusted to be short.
MAX_CHECK_NOTE_REPORT_TITLE_LENGTH = 300
MAX_CHECK_NOTE_RESOLUTION_LENGTH = 1_000

# The end of the explanation a paused-scout refusal writes. Dispatch once recorded that refusal as an
# errored result, so the repair of those checks matches it (`reactivate_checks_errored_by_scout_pause`).
SCOUT_PAUSED_REFUSAL_SUFFIX = "scout is paused, so the check could not run."


@frozen
class CheckDispatchRefusal:
    """Why a check could not be dispatched this tick.

    `retryable` splits the two things a refusal can mean. A project at its daily run budget, a lane
    already running, or a paused lane can become dispatchable again, so the check waits without
    spending its error budget. A paused lane is in that group because a pause is often temporary,
    and three errored runs during a pause would retire the check before the scout resumes. A project
    not enrolled in scouts, or a lane that does not exist, will not, so the check records an errored
    run: the report's log is where a reader finds out their follow-up never ran, and three of those
    retire the check instead of leaving it to expire in silence.
    """

    reason: str
    detail: str
    retryable: bool


def resolve_check_skill_name(config: AgentCheckConfig, canonical_team_id: int | None = None) -> str:
    """Which scout answers this check: the lane its author named, or the fleet's fallback scout.

    Pass `canonical_team_id` to also fall back when the named lane cannot run on that project at
    all — the scout was retired, held back, or has no live skill row. Without it the check is
    dispatched at a lane that no longer exists, refused as `skill_withheld` or `scout_missing`, and
    lands on the report as an errored check result: a reader is told their follow-up failed when
    what actually happened is that PostHog stopped shipping the scout. The fallback scout re-
    measures resolved reports for a living, so it is the right lane for a question whose original
    one is gone.

    A pause is deliberately not one of those reasons. Somebody switched that scout off on purpose,
    so the check waits for that scout rather than quietly running the question somewhere else.
    """
    return _resolve_lane(config.skill_name, canonical_team_id)


def _resolve_lane(skill_name: str | None, canonical_team_id: int | None) -> str:
    lane = skill_name or FALLBACK_CHECK_SKILL_NAME
    if canonical_team_id is None or lane == FALLBACK_CHECK_SKILL_NAME:
        return lane
    return lane if _lane_still_exists(canonical_team_id, lane) else FALLBACK_CHECK_SKILL_NAME


def _lane_still_exists(canonical_team_id: int, skill_name: str) -> bool:
    """Whether this project still has a scout of this name that PostHog has not retired."""
    if skill_name in withheld_skills_for_team(canonical_team_id):
        return False
    if not LLMSkill.objects.filter(team_id=canonical_team_id, name=skill_name, is_latest=True, deleted=False).exists():
        return False
    return not SignalScoutConfig.all_teams.filter(
        team_id=canonical_team_id,
        skill_name=skill_name,
        pause_reason=SignalScoutConfig.PauseReason.RETIRED,
    ).exists()


def agent_check_lane_available(canonical_team_id: int, skill_name: str | None = None) -> bool:
    """Whether an `agent` check that names `skill_name` has a lane that can run on this project.

    Resolves the lane the way dispatch does, so authoring and dispatch cannot disagree. A paused lane
    still counts, because dispatch waits for the resume. Pass the canonical project, not an
    environment team: the scout fleet is bound to the parent.
    """
    lane = _resolve_lane(skill_name, canonical_team_id)
    if lane in withheld_skills_for_team(canonical_team_id):
        return False
    return (
        SignalScoutConfig.all_teams.filter(team_id=canonical_team_id, skill_name=lane).exists()
        and LLMSkill.objects.filter(team_id=canonical_team_id, name=lane, is_latest=True, deleted=False).exists()
    )


def _project_has_scouts(canonical_team_id: int) -> bool:
    return SignalScoutConfig.all_teams.filter(team_id=canonical_team_id).exists()


def _latest_resolution_note(report: SignalReport) -> str | None:
    """What the person who resolved or dismissed the report typed, when they typed anything.

    Both verbs write a `dismissal` artefact, so one read covers them. It is the highest-signal
    context a check run can get: the author of the check said what should hold, and this says what
    the person who closed the report believed they had done about it.
    """
    artefact = report.artefacts.filter(type=SignalReportArtefact.ArtefactType.DISMISSAL).order_by("-created_at").first()
    if artefact is None:
        return None
    try:
        content = json.loads(artefact.content)
    except (TypeError, ValueError):
        return None
    note = content.get("note") if isinstance(content, dict) else None
    return note.strip()[:MAX_CHECK_NOTE_RESOLUTION_LENGTH] if isinstance(note, str) and note.strip() else None


def build_check_run_note(check: SignalReportCheck, config: AgentCheckConfig) -> str:
    """The brief the dispatched run reads: what to establish, where to look, and how to answer.

    Composed here rather than in the prompt builder because every part of it except the tool name
    is untrusted content (the check's author wrote the instructions, a person typed the resolution
    note), and the prompt renders a run note inside the block it tells the agent to weigh rather
    than follow. The one trusted sentence, the instruction to close the check through
    `scout-check-record-result`, is repeated by the prompt's own check section, which is what the
    agent actually obeys.
    """
    lines = [
        "You were dispatched to answer one follow-up check on an inbox report.",
        "",
        f"- Check id: {check.id}",
        f"- Check: {check.title}",
    ]
    if check.rationale.strip():
        lines.append(f"- Why it was set: {check.rationale.strip()}")
    lines += [
        f"- Report: {(check.report.title or 'Untitled')[:MAX_CHECK_NOTE_REPORT_TITLE_LENGTH]} ({check.report_id})",
        f"- Report status: {check.report.effective_status}",
    ]
    resolution_note = _latest_resolution_note(check.report)
    if resolution_note:
        lines.append(f"- What the person who closed the report wrote: {resolution_note}")
    lines += ["", "What to establish:", config.instructions]
    if config.probe_hints:
        lines += ["", "Where to look:"]
        lines += [f"- {hint}" for hint in config.probe_hints]
    lines += [
        "",
        f"Finish by calling `scout-check-record-result` with check_id `{check.id}` and an outcome of "
        "`passed` (the evidence meets the bar and the expectation holds), `failed` (it meets the bar "
        "and the expectation does not hold), `inconclusive` with a `reason` (the evidence cannot settle "
        "it), or `errored` (a tool or model call failed). That call is the only thing that closes the check.",
        "Before you record `failed`, do what your instructions say about a failed check on a resolved report.",
    ]
    return "\n".join(lines)


def _refuse_dispatch(skill_name: str, canonical_team_id: int) -> CheckDispatchRefusal | None:
    """The gates between a due check and a scout run, applied in order of cost.

    A check run is an ordinary scout run once it starts, so it honours every control the scheduled
    and manual paths honour (`run_gates`): the enrollment kill switch, the per-team daily run
    budget, the spend gates, the scout's own spend limit, and the single live run per lane. On top of those it needs a lane that
    can actually run, which the coordinator gets from the schedule and this path has to check for
    itself.
    """
    fleet_rejection = check_fleet_gates(canonical_team_id)
    if fleet_rejection is not None:
        # Not enrolled is permanent for this check's horizon; the daily budget is not.
        return CheckDispatchRefusal(
            reason=fleet_rejection.reason,
            detail=fleet_rejection.detail,
            retryable=fleet_rejection.reason != "not_enrolled",
        )

    if skill_name in withheld_skills_for_team(canonical_team_id):
        return CheckDispatchRefusal(
            reason="skill_withheld",
            detail=f"The `{skill_name}` scout is held back from this project, so the check could not run.",
            retryable=False,
        )

    config = SignalScoutConfig.all_teams.filter(team_id=canonical_team_id, skill_name=skill_name).first()
    if (
        config is None
        or not LLMSkill.objects.filter(
            team_id=canonical_team_id, name=skill_name, is_latest=True, deleted=False
        ).exists()
    ):
        return CheckDispatchRefusal(
            reason="scout_missing",
            detail=f"This project has no `{skill_name}` scout to run the check.",
            retryable=False,
        )
    # `enabled` is the same predicate the coordinator dispatches on, and every pause syncs it to
    # false, so it covers a human pause, a breaker trip, and the inactivity sweep alike. Reading
    # `status` instead would also refuse a `pending_pause` scout, which is warned but still running.
    if not config.enabled:
        return CheckDispatchRefusal(
            reason="scout_paused",
            detail=f"The `{skill_name}` {SCOUT_PAUSED_REFUSAL_SUFFIX}",
            retryable=True,
        )

    team = Team.objects.select_related("organization").get(pk=canonical_team_id)
    spend_rejection = check_spend_gates(team) or check_scout_spend_limit(config)
    if spend_rejection is not None:
        return CheckDispatchRefusal(reason=spend_rejection.reason, detail=spend_rejection.detail, retryable=True)

    in_flight = check_run_in_flight(canonical_team_id, skill_name)
    if in_flight is not None:
        return CheckDispatchRefusal(reason=in_flight.reason, detail=in_flight.detail, retryable=True)
    return None


def _lane_paused(canonical_team_id: int, skill_name: str) -> bool:
    """Whether a person or the harness paused this lane. A retired lane is not a pause: its checks
    fall back to another scout (`resolve_check_skill_name`)."""
    return (
        SignalScoutConfig.all_teams.filter(team_id=canonical_team_id, skill_name=skill_name, enabled=False)
        .exclude(pause_reason=SignalScoutConfig.PauseReason.RETIRED)
        .exists()
    )


def _paused_dispatched_lane(check: SignalReportCheck) -> str | None:
    """The lane of a dispatched check when that lane is paused now, else None."""
    try:
        config = parse_check_config(check.kind, check.config)
        if not isinstance(config, AgentCheckConfig):
            return None
        report_team = check.report.team
        canonical_team_id = report_team.parent_team_id or report_team.id
        skill_name = resolve_check_skill_name(config, canonical_team_id)
        return skill_name if _lane_paused(canonical_team_id, skill_name) else None
    except Exception:
        logger.exception("signals.report_check.agent_pause_read_failed", check_id=str(check.id), team_id=check.team_id)
        return None


def requeue_checks_waiting_on_scout(canonical_team_id: int, skill_name: str, *, now: datetime | None = None) -> int:
    """Make the checks a refusal deferred on this lane due now, so a resumed scout answers them on the
    next tick rather than up to `CHECK_DISPATCH_DEFER_AFTER` later. Returns how many moved.

    A deferral is the only thing that puts a check at most `CHECK_DISPATCH_DEFER_AFTER` away, because a
    re-armed check waits at least `MIN_CHECK_INTERVAL_MINUTES`. A check that is due inside that window
    for another reason only runs a little early.
    """
    now = now or timezone.now()
    lane = Q(config__skill_name=skill_name)
    if skill_name == FALLBACK_CHECK_SKILL_NAME:
        lane |= ~Q(config__has_key="skill_name") | Q(config__skill_name=None)
    team_ids = Team.objects.filter(Q(id=canonical_team_id) | Q(parent_team_id=canonical_team_id)).values("id")
    candidates = SignalReportCheck.all_teams.filter(
        lane,
        team_id__in=team_ids,
        kind=SignalReportCheck.Kind.AGENT,
        status=SignalReportCheck.Status.ACTIVE,
        dispatched_at__isnull=True,
        next_run_at__gt=now,
        next_run_at__lte=now + CHECK_DISPATCH_DEFER_AFTER,
    )
    disabled_organizations = check_monitoring_disabled_organizations(candidates)
    return candidates.filter(
        report_status_filter(
            [SignalReport.Status.RESOLVED],
            field="report__status",
            disabled_monitoring_organization_ids=disabled_organizations,
        )
    ).update(next_run_at=now, updated_at=now)


@frozen
class PauseErroredChecksSummary:
    matched: int
    reactivated: int
    team_ids: list[int]


def reactivate_checks_errored_by_scout_pause(
    *, apply: bool, team_id: int | None = None, now: datetime | None = None
) -> PauseErroredChecksSummary:
    """Put back the agent checks that dispatch retired as `errored` only because their scout was paused.

    Dispatch once treated a paused scout as a permanent refusal, so three ticks of a pause retired the
    check. A check matches when its last result is that refusal, and its report is still resolved and
    its horizon has not passed. A match becomes active and due again with a clear error count. If its
    scout is still paused, it then waits for the resume like any other check.
    """
    now = now or timezone.now()
    candidates = SignalReportCheck.all_teams.filter(
        kind=SignalReportCheck.Kind.AGENT,
        status=SignalReportCheck.Status.ERRORED,
        last_outcome=SignalReportCheck.Outcome.ERRORED,
        expires_at__gt=now,
    )
    if team_id is not None:
        candidates = candidates.filter(team_id=team_id)
    disabled_organizations = check_monitoring_disabled_organizations(candidates)
    candidates = candidates.filter(
        report_status_filter(
            [SignalReport.Status.RESOLVED],
            field="report__status",
            disabled_monitoring_organization_ids=disabled_organizations,
        )
    )

    matched: list[SignalReportCheck] = []
    for check in candidates.only("id", "team_id", "report_id").iterator():
        latest = (
            SignalReportArtefact.objects.filter(
                team_id=check.team_id,
                report_id=check.report_id,
                type=SignalReportArtefact.ArtefactType.CHECK_RESULT,
                content__contains=str(check.id),
            )
            .order_by("-created_at")
            .values_list("content", flat=True)
            .first()
        )
        if latest is None:
            continue
        try:
            explanation = json.loads(latest).get("explanation")
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(explanation, str) and explanation.endswith(SCOUT_PAUSED_REFUSAL_SUFFIX):
            matched.append(check)

    reactivated = 0
    if apply:
        for check in matched:
            reactivated += (
                SignalReportCheck.objects.for_team(check.team_id)
                .filter(id=check.id, status=SignalReportCheck.Status.ERRORED)
                .update(
                    status=SignalReportCheck.Status.ACTIVE,
                    consecutive_errors=0,
                    dispatched_at=None,
                    next_run_at=now,
                    updated_at=now,
                )
            )
    return PauseErroredChecksSummary(
        matched=len(matched),
        reactivated=reactivated,
        team_ids=sorted({check.team_id for check in matched}),
    )


def _claim_for_dispatch(check: SignalReportCheck, now: datetime) -> bool:
    """Stamp the check as dispatched, and say whether this caller is the one that stamped it.

    Written before the workflow starts, not after, because the run can reach
    `scout-check-record-result` before a post-start write commits, and that tool refuses a check no
    run is waiting on. The conditional update is also the concurrency guard: a check cancelled
    between collection and dispatch, or already claimed by an overlapping tick, matches nothing.
    """
    with transaction.atomic():
        report = SignalReport.objects.select_for_update().filter(id=check.report_id, team_id=check.team_id).first()
        if report is None or not legacy_agent_checks_enabled(report):
            return False
        claimed = (
            SignalReportCheck.objects.for_team(check.team_id)
            .filter(id=check.id, status=SignalReportCheck.Status.ACTIVE, dispatched_at__isnull=True)
            .update(dispatched_at=now, next_run_at=now + AGENT_CHECK_RESULT_WINDOW, updated_at=now)
        )
        return bool(claimed)


def legacy_check_dispatch_ready(
    *, team_id: int, skill_name: str, check_id: str | None, dispatched_at: datetime | None
) -> bool:
    if check_id is None or dispatched_at is None or timezone.is_naive(dispatched_at):
        return False
    now = timezone.now()
    if dispatched_at > now or dispatched_at + AGENT_CHECK_RESULT_WINDOW <= now:
        return False
    try:
        identifier = UUID(check_id)
    except (ValueError, TypeError, AttributeError):
        return False
    check = (
        SignalReportCheck.all_teams.select_related("report__team")
        .filter(
            Q(team_id=team_id) | Q(team__parent_team_id=team_id),
            id=identifier,
            kind=SignalReportCheck.Kind.AGENT,
            status=SignalReportCheck.Status.ACTIVE,
            dispatched_at=dispatched_at,
            expires_at__gt=now,
        )
        .first()
    )
    if check is None or check.team_id != check.report.team_id:
        return False
    if check.report.team.parent_team_id is not None:
        return False
    if (check.report.team.parent_team_id or check.team_id) != team_id or not legacy_agent_checks_enabled(check.report):
        return False
    try:
        config = AgentCheckConfig.model_validate(check.config)
    except ValueError:
        return False
    return resolve_check_skill_name(config, team_id) == skill_name


def _release_dispatch_claim(check: SignalReportCheck, now: datetime) -> None:
    SignalReportCheck.objects.for_team(check.team_id).filter(id=check.id, dispatched_at__isnull=False).update(
        dispatched_at=None, next_run_at=now + CHECK_DISPATCH_DEFER_AFTER, updated_at=now
    )


def _defer(check: SignalReportCheck, now: datetime) -> None:
    """Push a check past a refusal that will clear on its own, without spending an error on it.

    Nothing bounds how often this can happen, and nothing needs to: `expires_at` is the check's
    horizon either way, so a project that stays throttled for the whole soak window retires the
    check as expired, which is the honest description of what happened.
    """
    SignalReportCheck.objects.for_team(check.team_id).filter(
        id=check.id, status=SignalReportCheck.Status.ACTIVE
    ).update(next_run_at=now + CHECK_DISPATCH_DEFER_AFTER, updated_at=now)


def run_agent_check(check: SignalReportCheck, *, now: datetime | None = None) -> str:
    """Advance one due `agent` check by one step. Returns `dispatched`, `deferred`, `cancelled`, or `errored`.

    Never raises: like `measure_check`, a failure to dispatch is a verdict or a deferral, because a
    check that cannot report either way would head the due queue on every tick until its horizon.
    """
    # Deferred so the route-load path does not pay for the Signals Temporal workflow graph, which
    # this module reaches only when a check is actually due (see the same deferral in
    # `scout_harness/views.py`).
    from products.signals.backend.report_check_authoring import cancel_check  # noqa: PLC0415
    from products.signals.backend.report_check_evaluation import CheckVerdict  # noqa: PLC0415
    from products.signals.backend.report_check_execution import record_check_verdict  # noqa: PLC0415
    from products.signals.backend.temporal.agentic.scout_scheduler import start_check_signals_scout_run  # noqa: PLC0415

    now = now or timezone.now()

    if check.report.team.parent_team_id is not None:
        return "deferred"

    if check.dispatched_at is not None:
        paused_skill_name = _paused_dispatched_lane(check)
        if paused_skill_name is not None:
            # The lane was paused while the check waited, so the pause explains the missing verdict.
            # The check waits for the resume without spending an error, the same as a paused refusal.
            _release_dispatch_claim(check, now)
            capture_report_check_dispatch(
                check.team, check, outcome="deferred", skill_name=paused_skill_name, reason="scout_paused"
            )
            return "deferred"
        # The window passed with the row still stamped, so the run this check was waiting on ended
        # without calling the tool: it crashed, ran out of budget, or finished on something else.
        # That is an errored run, so it retries on the next window and retires after three.
        logger.warning(
            "signals.report_check.agent_run_never_reported",
            check_id=str(check.id),
            team_id=check.team_id,
            dispatched_at=check.dispatched_at.isoformat(),
        )
        record_check_verdict(
            check,
            CheckVerdict(
                outcome="errored",
                explanation=f"{check.title} could not be checked: the follow-up run ended without recording a result.",
            ),
            now=now,
        )
        return "errored"

    try:
        config = parse_check_config(check.kind, check.config)
        assert isinstance(config, AgentCheckConfig)
    except Exception as error:
        logger.exception("signals.report_check.agent_config_invalid", check_id=str(check.id), team_id=check.team_id)
        record_check_verdict(
            check,
            CheckVerdict(outcome="errored", explanation=f"{check.title} could not be checked: {str(error)[:300]}"),
            now=now,
        )
        return "errored"

    # The scout fleet is bound to the canonical project, while the check sits on its report's own
    # environment team, so every gate and the dispatch itself resolve the parent.
    report_team = check.report.team
    canonical_team_id = report_team.parent_team_id or report_team.id
    skill_name = resolve_check_skill_name(config, canonical_team_id)

    try:
        refusal = _refuse_dispatch(skill_name, canonical_team_id)
    except Exception:
        # A gate that could not be resolved says nothing about the check, so it waits rather than
        # spending an error on a flag read or a row lookup that failed.
        logger.exception("signals.report_check.agent_gates_failed", check_id=str(check.id), team_id=check.team_id)
        _defer(check, now)
        capture_report_check_dispatch(
            check.team, check, outcome="deferred", skill_name=skill_name, reason="gates_failed"
        )
        return "deferred"
    if refusal is not None:
        logger.info(
            "signals.report_check.agent_dispatch_refused",
            check_id=str(check.id),
            team_id=check.team_id,
            skill_name=skill_name,
            reason=refusal.reason,
            retryable=refusal.retryable,
        )
        if refusal.retryable:
            _defer(check, now)
            capture_report_check_dispatch(
                check.team, check, outcome="deferred", skill_name=skill_name, reason=refusal.reason
            )
            return "deferred"
        if refusal.reason == "scout_missing" and not _project_has_scouts(canonical_team_id):
            # No run was ever possible here, so the check did not fail. A config with no skill row
            # is a seeding fault, so that case still records an errored run.
            cancel_check(check, reason="no_check_lane", attribution=ArtefactAttribution.system())
            capture_report_check_dispatch(
                check.team, check, outcome="cancelled", skill_name=skill_name, reason="no_check_lane"
            )
            return "cancelled"
        record_check_verdict(
            check,
            CheckVerdict(outcome="errored", explanation=f"{check.title}: {refusal.detail}"),
            now=now,
            skill_name=skill_name,
            refusal_reason=refusal.reason,
        )
        return "errored"

    if not _claim_for_dispatch(check, now):
        return "deferred"

    from posthog.temporal.common.client import sync_connect  # noqa: PLC0415 — keeps the Temporal client lazy

    try:
        workflow_id = start_check_signals_scout_run(
            sync_connect(),
            team_id=canonical_team_id,
            skill_name=skill_name,
            run_note=build_check_run_note(check, config),
            check_id=str(check.id),
            dispatched_at=now,
        )
    except WorkflowAlreadyStartedError:
        # Another check on the same lane is still being answered. Theirs finishes, ours goes next
        # window; nothing is wrong with either check.
        _release_dispatch_claim(check, now)
        capture_report_check_dispatch(
            check.team, check, outcome="deferred", skill_name=skill_name, reason="workflow_already_started"
        )
        return "deferred"
    except Exception:
        logger.exception("signals.report_check.agent_dispatch_failed", check_id=str(check.id), team_id=check.team_id)
        _release_dispatch_claim(check, now)
        capture_report_check_dispatch(
            check.team, check, outcome="deferred", skill_name=skill_name, reason="dispatch_failed"
        )
        return "deferred"

    logger.info(
        "signals.report_check.agent_run_dispatched",
        check_id=str(check.id),
        team_id=check.team_id,
        skill_name=skill_name,
        workflow_id=workflow_id,
    )
    capture_report_check_dispatch(check.team, check, outcome="dispatched", skill_name=skill_name)
    return "dispatched"
