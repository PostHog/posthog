"""Checks on a target project that both the source save and the sync run."""

from posthog.models import Team, User

from products.approvals.backend.coverage import governing_gates
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.resources import resource_for_object
from products.feature_flags.backend.facade.config import ConfigFormatError
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.replication.blockers import (
    CONFIG_VERSION_BLOCKER,
    flag_used_by_experiment,
    replication_blockers,
)


def can_access_project(team: Team, user: User) -> bool:
    # The flag rules don't check project membership, so a member locked out of a private project passes them.
    return authorization.check(resource=Resource.project(team.pk), action=Action.VIEW, subject=Subject(user_id=user.pk))


def can_edit_flag(flag: FeatureFlag, *, team: Team, user: User) -> bool:
    # The sync runs outside a request, so the check names the user.
    return can_access_project(team, user) and authorization.check(
        resource=resource_for_object(flag, team=team), action=Action.EDIT, subject=Subject(user_id=user.pk)
    )


def can_create_flags(*, team: Team, user: User) -> bool:
    return can_access_project(team, user) and authorization.check(
        resource=Resource(type=ResourceType.FEATURE_FLAG, project_id=team.pk),
        action=Action.CREATE,
        subject=Subject(user_id=user.pk),
    )


def approval_policy_covers_flags(team: Team) -> bool:
    """Whether an enabled approval policy governs some write on the flags no product owns in this project."""
    return bool(governing_gates(None, team, team.organization))


def approval_policy_error(team: Team) -> str:
    return f"An approval policy covers flag changes in {team.name}, so flags can't replicate there yet."


def replica_blockers(replica: FeatureFlag) -> list[str]:
    """Blockers on the parts of a replica that stay per project. The sync replaces its conditions and variants."""
    filters = v1_filters_or_none(replica)
    if filters is None:
        return [CONFIG_VERSION_BLOCKER]
    kept = {key: filters.get(key) for key in ("holdout", "holdout_groups", "feature_enrollment")}
    return replication_blockers({"groups": [], **kept}, used_by_experiment=flag_used_by_experiment(replica))


def v1_filters_or_none(flag: FeatureFlag) -> dict | None:
    """The flag's stored v1 document, or None when it is in a config format that can't replicate."""
    try:
        return flag.v1_filters()
    except ConfigFormatError:
        return None
