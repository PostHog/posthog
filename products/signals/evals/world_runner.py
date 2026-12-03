from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime

from pydantic import Field

from posthog.models import Team, User

from products.posthog_ai.eval_harness.config import AgentArtifacts, SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.providers import SandboxProviderStrategy
from products.posthog_ai.eval_harness.runner import EvalCaseResult
from products.signals.backend.models import (
    SignalReport,
    SignalScoutConfig,
    SignalScoutRun,
    SignalScratchpad,
    SignalSourceConfig,
    SignalTeamConfig,
)
from products.signals.backend.scout_harness.config_registry import GENERAL_SCOUT_SKILL_NAME
from products.signals.backend.scout_harness.limits import TRIGGERED_BY_MANUAL
from products.signals.backend.scout_harness.runner import RunResult
from products.signals.backend.scout_harness.tools.profile import compute_project_profile
from products.tasks.backend.facade.agents import CustomPromptSandboxContext, TurnPollTimeout

from .scout_runner import EvalReport, run_scout_case


class WorldArtifacts(AgentArtifacts):
    reports: list[EvalReport] = Field(default_factory=list)
    """Reports the run filed."""
    edited_reports: list[EvalReport] = Field(default_factory=list)
    """Reports that existed before the run and that the run edited."""
    scratchpad_keys: list[str] = Field(default_factory=list)
    last_message: str | None = None
    scout_closeout: str | None = None
    context_seconds: float = 0
    first_progress_seconds: float | None = None
    scout_run_id: str | None = None


def prepare_general_scout(context: CustomPromptSandboxContext) -> None:
    team = Team.objects.select_related("organization").get(id=context.team_id)
    user = User.objects.get(id=context.user_id)
    team.organization.is_ai_data_processing_approved = True
    team.organization.save(update_fields=["is_ai_data_processing_approved"])
    SignalTeamConfig.objects.update_or_create(team_id=team.id, defaults={"autostart_enabled": False})
    SignalScoutConfig.objects.for_team(team.id).create(
        team_id=team.id,
        skill_name=GENERAL_SCOUT_SKILL_NAME,
        # Disabled so the coordinator never schedules a second run next to the one the eval starts.
        enabled=False,
        emit=True,
        created_by=user,
        enabled_by=user,
        write_scopes=[],
    )
    SignalSourceConfig.objects.get_or_create(
        team_id=team.id,
        source_product="signals_scout",
        source_type="cross_source_issue",
        defaults={"enabled": True},
    )
    compute_project_profile(team=team, force=True, defer_surfaces=True)


def _eval_report(report: SignalReport, started_at: datetime) -> EvalReport:
    return EvalReport(
        id=str(report.id),
        title=report.title or "",
        summary=report.summary or "",
        status=report.status,
        visible_after_seconds=(report.first_visible_at - started_at).total_seconds()
        if report.first_visible_at
        else None,
    )


def collect_world_output(
    context: CustomPromptSandboxContext, result: RunResult, started_at: datetime
) -> dict[str, object]:
    team_id = context.team_id
    run = SignalScoutRun.objects.for_team(team_id).filter(id=result.run_id).first() if result.run_id else None
    edited_ids = [str(report_id) for report_id in (run.edited_report_ids or [])] if run is not None else []
    filed = SignalReport.objects.filter(team_id=team_id, created_at__gte=started_at)
    filed_ids = {str(report.id) for report in filed}
    edited = SignalReport.objects.filter(team_id=team_id, id__in=[i for i in edited_ids if i not in filed_ids])
    return {
        "reports": [_eval_report(report, started_at) for report in filed],
        "edited_reports": [_eval_report(report, started_at) for report in edited],
        "scratchpad_keys": list(
            SignalScratchpad.objects.for_team(team_id).filter(updated_at__gte=started_at).values_list("key", flat=True)
        ),
    }


async def run_world_scout(
    case: SandboxedEvalCase,
    context: CustomPromptSandboxContext,
    *,
    provider: SandboxProviderStrategy,
    on_cleanup: Callable[[], Awaitable[None]] | None = None,
    timeout_seconds: float | None = None,
    on_poll_timeout: Callable[[TurnPollTimeout], None] | None = None,
) -> EvalCaseResult:
    return await run_scout_case(
        case,
        context,
        skill_name=GENERAL_SCOUT_SKILL_NAME,
        triggered_by=TRIGGERED_BY_MANUAL,
        prepare=prepare_general_scout,
        collect=collect_world_output,
        artifacts_type=WorldArtifacts,
        provider=provider,
        on_cleanup=on_cleanup,
    )
