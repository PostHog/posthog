"""What a scout run may read and write in the space its scout runs in.

Every function takes the run that the caller's token belongs to. The space comes from the run's
scout, never from the request, so a scout reaches its own space only. Each function raises
`NoSpace` unless the scout is still in the space the run was dispatched in, `PermissionDenied`
when the person the run acts for can no longer open the project that owns the space, and a
write refuses a dry run.

Only a run in the project's main environment is dispatched in a space, so the run's team owns the
space, the reports the scout files or cites, and the insights its goals name.

A document write or a filed report names no person, because the scout made it and not the person
the run acts for. Goals are the exception: they resolve insights with that person's access.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from django.db import transaction

from rest_framework import exceptions

from posthog.dataclasses import frozen
from posthog.models import OrganizationDomain, Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action
from products.signals.backend.models import SignalScoutConfig, SignalScoutRun
from products.signals.backend.spaces import documents, logic, membership
from products.signals.backend.spaces.contracts import (
    GoalDraft,
    NoSpace,
    OpenSpec,
    ScoutSpace,
    SpaceContext,
    Spec,
    SpecChanges,
)
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceGoal, SignalSpaceReport
from products.tasks.backend.facade import api as tasks_facade

_DRY_RUN_REFUSAL = (
    "This scout is in dry-run (emit off), so this run cannot change its space. A run that started in dry-run "
    "stays read-only. Enable emit on the scout's config (scout-config-update) so that its next run can write."
)


@frozen
class _RunAccess:
    space: SignalSpace
    user: User


def find_scout_space(team_id: int, scout_config_id: UUID) -> SignalSpace | None:
    """The live space that this scout runs in, or None. One query."""
    return SignalSpace.live(team_id).filter(scouts__id=scout_config_id).first()


def may_use_space(user: User, team: Team) -> bool:
    """Whether `user` may read and write the spaces of `team`, a project's main environment.

    For that team, the scout endpoints' membership check, `ScoutCanonicalTeamAccessPermission` and
    `VerifiedDomainEnforcementPermission` come to the same rule: an active user with membership of the
    team, whose email is not shut out by the organization's verified domains.
    """
    return (
        user.is_active
        and authorization.check(
            resource=Resource.project(team.id), action=Action.VIEW, subject=Subject(user_id=user.pk)
        )
        and not OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(user, team.organization)
    )


def load_space_for_prompt(space: SignalSpace, *, team: Team, user: User) -> ScoutSpace:
    """The space as a prompt describes it. `open_specs` stays empty, because the prompt does not show them.

    `team` is the run's team, where goal insights live, and `user` is the person the run acts for.
    The query count does not grow with the number of goals.
    """
    return _describe(space, team=team, user=user, open_specs=[])


def get_run_space(run: SignalScoutRun) -> ScoutSpace:
    """The run's space, with the whole context document and every open spec."""
    access = _read_access(run)
    return _read(run, access)


def update_run_space(
    run: SignalScoutRun, *, description: str | None = None, goals: list[GoalDraft] | None = None
) -> ScoutSpace:
    """Change the description, replace the goals, or both."""
    if description is None and goals is None:
        # Nothing then holds the space row, so a read inside the write would answer a space deleted meanwhile
        # with not found. The recheck answers it with `NoSpace`, as it does for every other write.
        with _guarded_write(run) as access:
            pass
        return _read(run, access)
    # A refused goal list must not leave a changed description behind.
    with _guarded_write(run) as access:
        if description is not None:
            logic.update_space(access.space, team=run.team, user=access.user, description=description)
        if goals is not None:
            logic.replace_goals(access.space, goals, team=run.team, user=access.user, created_by=None)
        # Read while the writes above still hold the space row, so the answer shows the state this write commits.
        space = SignalSpace.all_teams.select_related("collection").get(pk=access.space.pk)
        written_goals = _goal_rows(space)
    open_specs = documents.list_open_specs(space)
    return _describe(space, team=run.team, user=access.user, open_specs=open_specs, goals=written_goals)


def replace_run_space_context(run: SignalScoutRun, *, markdown: str, base_version: int) -> SpaceContext:
    """Replace the context document. Raises `ContextConflict` when it changed after `base_version`."""
    with _guarded_write(run) as access:
        context = documents.replace_context(access.space, markdown=markdown, base_version=base_version, user=None)
    return context


def add_run_space_reports(run: SignalScoutRun, *, report_ids: list[UUID]) -> ScoutSpace:
    """File these reports of the run's project into the space."""
    with _guarded_write(run) as access:
        membership.add_reports(
            access.space,
            report_ids=report_ids,
            report_team_id=run.team_id,
            source=SignalSpaceReport.Source.SCOUT,
        )
    return _read(run, access)


def propose_run_space_spec(
    run: SignalScoutRun, *, title: str, body_markdown: str, evidence_report_ids: list[UUID]
) -> Spec:
    """Create a spec in the proposed state, for a person to accept or dismiss."""
    with _guarded_write(run) as access:
        spec = documents.create_spec(
            access.space,
            title=title,
            body_markdown=body_markdown,
            evidence_report_ids=evidence_report_ids,
            report_team_id=run.team_id,
            created_by=None,
            proposed_by_scout=run.skill_name,
        )
    return spec


def update_run_space_spec(
    run: SignalScoutRun,
    spec_id: UUID,
    *,
    body_markdown: str | None = None,
    base_version: int | None = None,
    evidence_report_ids: list[UUID] | None = None,
) -> Spec:
    """Change a spec's body or evidence. A scout never changes a spec's state."""
    changes = SpecChanges(
        body_markdown=body_markdown, base_version=base_version, evidence_report_ids=evidence_report_ids
    )
    with _guarded_write(run) as access:
        spec = documents.update_spec(access.space, spec_id, changes, report_team_id=run.team_id, user=None)
    return spec


def _goal_rows(space: SignalSpace) -> list[SignalSpaceGoal]:
    return list(SignalSpaceGoal.all_teams.filter(space_id=space.pk).order_by("position", "created_at", "id"))


def _describe(
    space: SignalSpace,
    *,
    team: Team,
    user: User,
    open_specs: list[OpenSpec],
    goals: list[SignalSpaceGoal] | None = None,
) -> ScoutSpace:
    goals = _goal_rows(space) if goals is None else goals
    context = documents.get_context(space, reader=None)
    return ScoutSpace(
        id=space.id,
        name=logic.space_name(space),
        description=space.description,
        goals=logic.describe_goals(goals, team=team, user=user),
        context_markdown=context.markdown,
        context_version=context.version,
        open_specs=open_specs,
    )


def _read(run: SignalScoutRun, access: _RunAccess) -> ScoutSpace:
    return _describe(access.space, team=run.team, user=access.user, open_specs=documents.list_open_specs(access.space))


def _read_access(run: SignalScoutRun) -> _RunAccess:
    space = _run_space(run)
    user = _acting_user(run)
    return _RunAccess(space=space, user=user)


def _write_access(run: SignalScoutRun) -> _RunAccess:
    access = _read_access(run)
    # Both the posture the run started with and the live config must allow writes. A run that started
    # dry was told so in its prompt, so turning emit on does not open its writes, and turning emit off
    # stops a live run. The config is read from the database, because the run's loaded copy can be stale.
    started_dry = (run.metadata or {}).get("space_dry_run") is not False
    emit = SignalScoutRun.all_teams.filter(pk=run.pk).values_list("scout_config__emit", flat=True).first()
    if started_dry or not emit:
        raise exceptions.ValidationError({"detail": _DRY_RUN_REFUSAL})
    return access


@contextmanager
def _guarded_write(run: SignalScoutRun) -> Iterator[_RunAccess]:
    """Run a write in one transaction, and check the run's access again as its last step.

    `_write_access` reads the scout's space and its emit setting before the write, without a lock.
    A move to another space or a switch to dry run that commits while the write runs does not stop
    the write. The second check runs under the scout config row lock, so the write rolls back instead.
    """
    access = _write_access(run)
    with transaction.atomic():
        yield access
        _recheck_write_access(run)


def _recheck_write_access(run: SignalScoutRun) -> None:
    # The scout config row is the last row a write locks. `attach_scouts` and a space delete lock the
    # space row before the scout rows, and `detach_scout` locks only the scout row, so every writer
    # that moves a scout takes the rows in the same order as this write.
    # NO KEY UPDATE conflicts with every update of the row, so a move or an emit change that is not
    # committed yet makes this wait, and none can commit between this check and the write's commit.
    config_id = run.scout_config_id
    found = (
        SignalScoutConfig.all_teams.select_for_update(no_key=True)
        .filter(pk=config_id)
        .values_list("space_id", "emit")
        .first()
        if config_id is not None
        else None
    )
    if found is None or str(found[0]) != (run.metadata or {}).get("space_id"):
        raise NoSpace()
    if not found[1]:
        raise exceptions.ValidationError({"detail": _DRY_RUN_REFUSAL})


def _run_space(run: SignalScoutRun) -> SignalSpace:
    # The prompt described the space stamped at dispatch. A scout that moved since, or joined one
    # after dispatch, would act on a space it was never told about, so it reaches no space at all.
    stamped = (run.metadata or {}).get("space_id")
    space = find_scout_space(run.team_id, run.scout_config_id) if stamped and run.scout_config_id else None
    if space is None or str(space.id) != stamped:
        raise NoSpace()
    return space


def _acting_user(run: SignalScoutRun) -> User:
    """The person who started the run's task. The run's token acts for them."""
    task_run = run.task_run
    creator_id = tasks_facade.get_task_creator_ids([task_run.task_id], [task_run.team_id]).get(str(task_run.task_id))
    user = User.objects.filter(pk=creator_id).first() if creator_id else None
    if user is None or not may_use_space(user, run.team):
        raise exceptions.PermissionDenied(
            "The person this scout run acts for can no longer open the project that owns this space."
        )
    return user
