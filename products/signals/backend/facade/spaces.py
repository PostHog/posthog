"""Self-driving spaces for the API layer: each function finds the live space or the scout run by ID, then calls the space services."""

from uuid import UUID

from posthog.models import Team, User
from posthog.models.file_system.tree import FileRowFilter
from posthog.paging import Page, PageRequest

from products.notebooks.backend.facade.contracts import NotebookAccessDenied as NotebookAccessDenied
from products.signals.backend.models import SignalReport, SignalScoutRun
from products.signals.backend.spaces import documents, logic, membership, scout_api, setup
from products.signals.backend.spaces.contracts import (
    ContextConflict as ContextConflict,
    FirstSpaceSetup as FirstSpaceSetup,
    Goal as Goal,
    GoalDraft as GoalDraft,
    InvalidSpecTransition as InvalidSpecTransition,
    MemoryEntry as MemoryEntry,
    NoSpace as NoSpace,
    ScoutDraft as ScoutDraft,
    ScoutSpace as ScoutSpace,
    SetupRefused as SetupRefused,
    SetupStatus as SetupStatus,
    Space as Space,
    SpaceContext as SpaceContext,
    Spec as Spec,
    SpecChanges as SpecChanges,
    SpecConflict as SpecConflict,
)
from products.signals.backend.spaces.documents import MAX_CONTEXT_BYTES as MAX_CONTEXT_BYTES
from products.signals.backend.spaces.logic import (
    canonical_team as canonical_team,
    validate_space_name as validate_space_name,
)
from products.signals.backend.spaces.membership import MAX_REPORTS_PER_REQUEST as MAX_REPORTS_PER_REQUEST
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceGoal, SignalSpaceReport, SignalSpaceSpec
from products.signals.backend.spaces.setup import (
    MAX_SETUP_GOALS as MAX_SETUP_GOALS,
    MAX_SETUP_NEW_SCOUTS as MAX_SETUP_NEW_SCOUTS,
    MAX_SETUP_REPORTS as MAX_SETUP_REPORTS,
    first_space_setup_status as first_space_setup_status,
    start_first_space_setup as start_first_space_setup,
)
from products.tasks.backend.facade import api as tasks_facade

SPEC_STATE_CHOICES: tuple[tuple[str, str], ...] = tuple(
    (value, str(label)) for value, label in SignalSpaceSpec.State.choices
)
REPORT_STATUS_CHOICES: tuple[tuple[str, str], ...] = tuple(
    (value, str(label)) for value, label in SignalReport.Status.choices
)

MAX_SPACE_DESCRIPTION_LENGTH: int = SignalSpace.MAX_DESCRIPTION_LENGTH
MAX_GOAL_TEXT_LENGTH: int = SignalSpaceGoal.MAX_TEXT_LENGTH
MAX_GOALS_PER_SPACE: int = SignalSpaceGoal.MAX_PER_SPACE
MAX_SPEC_TITLE_LENGTH: int = SignalSpaceSpec.MAX_TITLE_LENGTH
MAX_SPEC_EVIDENCE: int = SignalSpaceSpec.MAX_EVIDENCE


class SpaceNotFound(Exception):
    pass


class ScoutRunNotFound(Exception):
    pass


class ScoutRunNotInProgress(Exception):
    def __init__(self, status: str) -> None:
        super().__init__(f"The run is {status}.")
        self.status = status


def _live_space(team_id: int, space_id: UUID) -> SignalSpace:
    space = SignalSpace.live(team_id).filter(pk=space_id).first()
    if space is None:
        raise SpaceNotFound()
    return space


def live_space_id(*, team_id: int, space_id: UUID) -> UUID:
    return _live_space(team_id, space_id).id


def list_spaces(*, team: Team, user: User, page: PageRequest) -> Page[Space]:
    spaces = SignalSpace.live(team.id).order_by("collection__path", "id")
    rows = list(spaces[page.offset : page.offset + page.limit])
    return Page(results=logic.describe_spaces(rows, team=team, user=user), count=spaces.count())


def get_space(*, team: Team, user: User, space_id: UUID) -> Space:
    return logic.describe_space(_live_space(team.id, space_id), team=team, user=user)


def create_space(
    *,
    team: Team,
    user: User,
    name: str | None,
    collection_id: UUID | None,
    description: str,
    visible: FileRowFilter,
) -> Space:
    space = logic.create_space(
        team=team, user=user, name=name, collection_id=collection_id, description=description, visible=visible
    )
    return logic.describe_space(space, team=team, user=user)


def update_space(
    *,
    team: Team,
    user: User,
    space_id: UUID,
    name: str | None,
    description: str | None,
    visible: FileRowFilter,
) -> Space:
    space = logic.update_space(
        _live_space(team.id, space_id), team=team, user=user, name=name, description=description, visible=visible
    )
    return logic.describe_space(space, team=team, user=user)


def delete_space(*, team_id: int, space_id: UUID) -> None:
    logic.delete_space(_live_space(team_id, space_id))


def get_context(*, team_id: int, user: User, space_id: UUID) -> SpaceContext:
    return documents.get_context(_live_space(team_id, space_id), reader=user)


def replace_context(*, team_id: int, user: User, space_id: UUID, markdown: str, base_version: int) -> SpaceContext:
    return documents.replace_context(
        _live_space(team_id, space_id), markdown=markdown, base_version=base_version, user=user
    )


def list_memory(*, team_id: int, user: User, space_id: UUID, page: PageRequest) -> Page[MemoryEntry]:
    return documents.list_memory(_live_space(team_id, space_id), page, reader=user)


def list_goals(*, team: Team, user: User, space_id: UUID) -> list[Goal]:
    return logic.describe_space(_live_space(team.id, space_id), team=team, user=user).goals


def create_goal(*, team: Team, user: User, space_id: UUID, draft: GoalDraft, position: int | None) -> Goal:
    goal = logic.create_goal(_live_space(team.id, space_id), draft=draft, position=position, team=team, user=user)
    return logic.describe_goals([goal], team=team, user=user)[0]


def update_goal(
    *,
    team: Team,
    user: User,
    space_id: UUID,
    goal_id: UUID,
    text: str | None,
    insight_short_id: str | None,
    clear_insight: bool,
    position: int | None,
) -> Goal:
    goal = logic.update_goal(
        _live_space(team.id, space_id),
        goal_id,
        text=text,
        insight_short_id=insight_short_id,
        clear_insight=clear_insight,
        position=position,
        team=team,
        user=user,
    )
    return logic.describe_goals([goal], team=team, user=user)[0]


def delete_goal(*, team_id: int, space_id: UUID, goal_id: UUID) -> None:
    logic.delete_goal(_live_space(team_id, space_id), goal_id)


def attach_scouts(*, team: Team, user: User, space_id: UUID, scout_ids: list[UUID]) -> Space:
    space = _live_space(team.id, space_id)
    logic.attach_scouts(space, scout_ids)
    return logic.describe_space(space, team=team, user=user)


def detach_scout(*, team_id: int, space_id: UUID, scout_id: UUID) -> None:
    logic.detach_scout(_live_space(team_id, space_id), scout_id)


def add_reports(*, team: Team, user: User, space_id: UUID, report_ids: list[UUID], by_agent: bool) -> Space:
    """Put reports in a space for `user`, filed as the person's own or, with `by_agent`, as their agent's."""
    space = _live_space(team.id, space_id)
    source = SignalSpaceReport.Source.AGENT if by_agent else SignalSpaceReport.Source.PERSON
    membership.add_reports(space, report_ids=report_ids, report_team_id=team.id, source=source, added_by=user)
    return logic.describe_space(space, team=team, user=user)


def remove_report(*, team_id: int, space_id: UUID, report_id: UUID) -> None:
    membership.remove_report(_live_space(team_id, space_id), report_id, report_team_id=team_id)


def list_specs(*, team_id: int, user: User, space_id: UUID, page: PageRequest, state: str | None) -> Page[Spec]:
    return documents.list_specs(_live_space(team_id, space_id), page, state=state, reader=user, report_team_id=team_id)


def create_spec(
    *,
    team_id: int,
    user: User,
    space_id: UUID,
    title: str,
    body_markdown: str,
    evidence_report_ids: list[UUID],
    owner_id: int | None,
) -> Spec:
    return documents.create_spec(
        _live_space(team_id, space_id),
        title=title,
        body_markdown=body_markdown,
        evidence_report_ids=evidence_report_ids,
        report_team_id=team_id,
        owner_id=owner_id,
        created_by=user,
    )


def get_spec(*, team_id: int, user: User, space_id: UUID, spec_id: UUID) -> Spec:
    return documents.get_spec(_live_space(team_id, space_id), spec_id, reader=user, report_team_id=team_id)


def update_spec(*, team_id: int, user: User, space_id: UUID, spec_id: UUID, changes: SpecChanges) -> Spec:
    return documents.update_spec(_live_space(team_id, space_id), spec_id, changes, report_team_id=team_id, user=user)


def delete_spec(*, team_id: int, user: User, space_id: UUID, spec_id: UUID) -> None:
    documents.delete_spec(_live_space(team_id, space_id), spec_id, user=user)


def _scout_run(team: Team, run_id: UUID) -> SignalScoutRun | None:
    return (
        SignalScoutRun.objects.select_related("scout_config", "task_run", "team")
        # Scout rows are stored under the canonical team, which a child environment's URL does not name.
        .filter(team_id=team.parent_team_id or team.id, id=run_id)
        .first()
    )


def _found_scout_run(team: Team, run_id: UUID) -> SignalScoutRun:
    run = _scout_run(team, run_id)
    if run is None:
        raise ScoutRunNotFound()
    # A trial run tests a scout that nobody saved yet, so it has no space and must not write to one.
    if (run.metadata or {}).get("scout_trial"):
        raise NoSpace()
    if run.task_run.status != tasks_facade.TaskRunStatus.IN_PROGRESS:
        raise ScoutRunNotInProgress(run.task_run.status)
    return run


def scout_run_task_id(*, team: Team, run_id: UUID) -> UUID | None:
    run = _scout_run(team, run_id)
    return None if run is None else run.task_run.task_id


def get_run_space(*, team: Team, run_id: UUID) -> ScoutSpace:
    return scout_api.get_run_space(_found_scout_run(team, run_id))


def update_run_space(*, team: Team, run_id: UUID, description: str | None, goals: list[GoalDraft] | None) -> ScoutSpace:
    return scout_api.update_run_space(_found_scout_run(team, run_id), description=description, goals=goals)


def replace_run_space_context(*, team: Team, run_id: UUID, markdown: str, base_version: int) -> SpaceContext:
    return scout_api.replace_run_space_context(
        _found_scout_run(team, run_id), markdown=markdown, base_version=base_version
    )


def add_run_space_reports(*, team: Team, run_id: UUID, report_ids: list[UUID]) -> ScoutSpace:
    return scout_api.add_run_space_reports(_found_scout_run(team, run_id), report_ids=report_ids)


def propose_run_space_spec(
    *, team: Team, run_id: UUID, title: str, body_markdown: str, evidence_report_ids: list[UUID]
) -> Spec:
    return scout_api.propose_run_space_spec(
        _found_scout_run(team, run_id),
        title=title,
        body_markdown=body_markdown,
        evidence_report_ids=evidence_report_ids,
    )


def update_run_space_spec(
    *,
    team: Team,
    run_id: UUID,
    spec_id: UUID,
    body_markdown: str | None,
    base_version: int | None,
    evidence_report_ids: list[UUID] | None,
) -> Spec:
    return scout_api.update_run_space_spec(
        _found_scout_run(team, run_id),
        spec_id,
        body_markdown=body_markdown,
        base_version=base_version,
        evidence_report_ids=evidence_report_ids,
    )


def apply_first_space_setup(*, team: Team, user: User, run_id: UUID, setup_plan: FirstSpaceSetup) -> Space:
    space = setup.apply_first_space_setup(_found_scout_run(team, run_id), setup_plan)
    return logic.describe_space(space, team=team, user=user)
