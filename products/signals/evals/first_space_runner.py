from __future__ import annotations

import time
import asyncio
import logging
from collections.abc import Awaitable, Callable

from pydantic import BaseModel, Field

from posthog.models import Team, User

from products.posthog_ai.eval_harness.config import AgentArtifacts, SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.providers import SandboxProviderStrategy
from products.posthog_ai.eval_harness.runner import EvalCaseResult, _parse_artifacts_from_log
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.agent_runtime import AgentRuntime
from products.signals.backend.constants import FIRST_SPACE_SCOUT
from products.signals.backend.models import SignalScoutConfig, SignalScoutRun, SignalSourceConfig, SignalTeamConfig
from products.signals.backend.scout_harness.limits import TRIGGERED_BY_ONBOARDING
from products.signals.backend.scout_harness.runner import arun_signals_scout
from products.signals.backend.scout_harness.tools.profile import compute_project_profile
from products.signals.backend.spaces import documents, logic
from products.signals.backend.spaces.contracts import FirstSpaceRequest
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceGoal, SignalSpaceReport
from products.signals.backend.spaces.setup import SETUP_SPACE_KEY, build_first_space_context
from products.tasks.backend.facade import api as tasks_api
from products.tasks.backend.facade.agents import CustomPromptSandboxContext, TurnPollTimeout
from products.tasks.backend.facade.contracts import TaskRunDTO

from .scout_runner import finish_scout_eval

logger = logging.getLogger(__name__)


class EvalGoal(BaseModel):
    text: str
    insight_short_id: str | None


class EvalScout(BaseModel):
    skill_name: str
    display_name: str
    created_by_setup: bool


class EvalSpace(BaseModel):
    id: str
    name: str
    description: str
    goals: list[EvalGoal]
    context_markdown: str
    scouts: list[EvalScout]
    report_ids: list[str]


class FirstSpaceArtifacts(AgentArtifacts):
    space: EvalSpace | None = None
    insight_short_ids: list[str] = Field(default_factory=list)
    last_message: str | None = None
    context_seconds: float = 0
    scout_run_id: str | None = None


def prepare_first_space(context: CustomPromptSandboxContext) -> str:
    """Put the project in the state that a person's request leaves it in, and return the run note."""
    team = Team.objects.select_related("organization").get(id=context.team_id)
    user = User.objects.get(id=context.user_id)
    team.organization.is_ai_data_processing_approved = True
    team.organization.save(update_fields=["is_ai_data_processing_approved"])
    SignalTeamConfig.objects.update_or_create(team_id=team.id, defaults={"autostart_enabled": False})
    SignalScoutConfig.objects.for_team(team.id).create(
        team_id=team.id,
        skill_name=FIRST_SPACE_SCOUT,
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
    # The seeded person owns the project and sees every file, as the Library would show them, and asks
    # from a session, which may create scouts.
    return build_first_space_context(team, user, may_create_scouts=True, visible=lambda rows: rows).prompt_context()


def latest_first_space_task(team_id: int) -> TaskRunDTO | None:
    run = SignalScoutRun.objects.for_team(team_id).filter(skill_name=FIRST_SPACE_SCOUT).order_by("-created_at").first()
    return tasks_api.get_task_run(run.task_run_id, team_id=team_id) if run is not None else None


def collect_space(team_id: int, user_id: int, run_id: str | None) -> EvalSpace | None:
    run = SignalScoutRun.objects.for_team(team_id).filter(id=run_id).first() if run_id else None
    space_id = (run.metadata or {}).get(SETUP_SPACE_KEY) if run is not None else None
    space = SignalSpace.live(team_id).filter(id=space_id).first() if space_id else None
    if run is None or space is None:
        return None
    reader = User.objects.get(id=user_id)
    goals = SignalSpaceGoal.all_teams.filter(space_id=space.id).select_related("insight").order_by("position")
    scouts = SignalScoutConfig.objects.for_team(team_id).filter(space=space).order_by("skill_name")
    return EvalSpace(
        id=str(space.id),
        name=logic.space_name(space),
        description=space.description,
        goals=[
            EvalGoal(text=goal.text, insight_short_id=goal.insight.short_id if goal.insight else None) for goal in goals
        ],
        context_markdown=documents.get_context(space, reader=reader).markdown,
        scouts=[
            EvalScout(
                skill_name=config.skill_name,
                display_name=config.display_name or "",
                # The setup is the only writer that creates a scout during the run.
                created_by_setup=config.created_at >= run.created_at,
            )
            for config in scouts
        ],
        report_ids=[
            str(report_id)
            for report_id in SignalSpaceReport.all_teams.filter(space_id=space.id).values_list("report_id", flat=True)
        ],
    )


def insight_short_ids(team_id: int) -> list[str]:
    return sorted(Insight.objects.filter(team_id=team_id, deleted=False).values_list("short_id", flat=True))


async def run_first_space_scout(
    case: SandboxedEvalCase,
    context: CustomPromptSandboxContext,
    *,
    provider: SandboxProviderStrategy,
    on_cleanup: Callable[[], Awaitable[None]] | None = None,
    timeout_seconds: float | None = None,
    on_poll_timeout: Callable[[TurnPollTimeout], None] | None = None,
) -> EvalCaseResult:
    if case.followups:
        raise ValueError("The first-space scout runs once and cannot accept eval followups")
    if context.sandbox_environment_id is not None or case.interaction_origin is not None:
        raise ValueError("Scout evals use the production environment and interaction origin")
    started = time.monotonic()
    run_note = await asyncio.to_thread(prepare_first_space, context)
    context_seconds = time.monotonic() - started
    task_run: TaskRunDTO | None = None
    successful = False
    run = asyncio.create_task(
        arun_signals_scout(
            team_id=context.team_id,
            skill_name=FIRST_SPACE_SCOUT,
            triggered_by=TRIGGERED_BY_ONBOARDING,
            run_note=run_note,
            first_space_request=FirstSpaceRequest(requester_id=context.user_id, may_create_scouts=True, emit=True),
            agent_runtime=AgentRuntime(
                runtime_adapter=context.runtime_adapter, model=context.model, reasoning_effort=context.reasoning_effort
            ),
        )
    )
    try:
        while not run.done() and task_run is None:
            task_run = await asyncio.to_thread(latest_first_space_task, context.team_id)
            if task_run is not None:
                provider.register_task(str(task_run.task_id))
            else:
                await asyncio.wait({run}, timeout=1)
        result = await run
        task_run = task_run or await asyncio.to_thread(latest_first_space_task, context.team_id)
        if task_run is None:
            raise RuntimeError(f"Scout did not start: {result.skip_reason or result.status}")
        raw_log = (
            await asyncio.to_thread(
                tasks_api.read_task_run_conversation_logs, task_run.id, task_run.task_id, context.team_id
            )
            or ""
        )
        successful = result.status == "completed"
        parsed = _parse_artifacts_from_log(raw_log, time.monotonic() - started, agent_finished=successful)
        space = await asyncio.to_thread(collect_space, context.team_id, context.user_id, result.run_id)
        artifacts = FirstSpaceArtifacts.model_validate(
            {
                **parsed.model_dump(),
                "space": space,
                "insight_short_ids": await asyncio.to_thread(insight_short_ids, context.team_id),
                "last_message": result.last_message,
                "context_seconds": context_seconds,
                "scout_run_id": result.run_id,
            }
        )
        if not successful:
            artifacts.exit_code = 1
            artifacts.stderr = result.last_message or "First-space scout failed"
        return EvalCaseResult(artifacts=artifacts, raw_log=raw_log, trace_id=str(task_run.id))
    finally:
        if not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
        completion_task = asyncio.create_task(
            finish_scout_eval(
                context.team_id, task_run, successful=successful, provider=provider, on_cleanup=on_cleanup
            )
        )
        try:
            await asyncio.shield(completion_task)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(completion_task)
            except Exception:
                logger.warning("Could not finish cancelled scout eval cleanup", exc_info=True)
            raise
