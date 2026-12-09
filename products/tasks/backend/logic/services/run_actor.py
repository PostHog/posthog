"""Resolution of the PostHog user acting on a task run.

Lives in logic (not temporal) so non-workflow callers — e.g. the permission
broker answering sandbox requests from the relay — can resolve the actor without
importing the temporal activity tree.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from posthog.models.organization import OrganizationMembership
from posthog.models.user import User
from posthog.user_permissions import UserPermissions

if TYPE_CHECKING:
    from posthog.models.team.team import Team

    from products.tasks.backend.models import Task

logger = logging.getLogger(__name__)


def loop_owner_eligible_for_credentials(user_id: int | None, team: Team) -> bool:
    """Fresh eligibility for issuing a loop run's credentials: the owner must be an active user with
    current effective access to the loop's *team* (org membership plus any project access control),
    not merely an org member — a user whose private-project access was revoked must stop too.

    Locks the owner row and the org-membership row, so call inside a transaction that stays open
    through credential creation: deactivation and org offboarding then serialize against the mint
    rather than slipping between a stale check and issuance. Team access is otherwise read fresh
    (project-level access-control rows aren't locked here, so a revocation committed after this read
    but before an external token round-trip is a residual the async run cancellation still covers)."""
    if user_id is None:
        return False
    owner = User.objects.select_for_update().filter(id=user_id).first()
    if owner is None or not owner.is_active:
        return False
    # Lock the membership row (if any) so a concurrent org removal can't commit between this check and
    # the caller's token creation within the same transaction.
    OrganizationMembership.objects.select_for_update().filter(
        user_id=user_id, organization_id=team.organization_id
    ).first()
    return UserPermissions(user=owner, team=team).current_team.effective_membership_level is not None


def user_has_current_team_access(user: User, team: Team, *, raise_on_error: bool = False) -> bool:
    """Fresh eligibility for acting on a run: an active user with current effective
    access to the team. Fails closed on resolution errors — callers here have no
    fallback actor, unlike the Slack resolver below."""
    if not user.is_active:
        return False
    try:
        return UserPermissions(user=user, team=team).current_team.effective_membership_level is not None
    except Exception:
        if raise_on_error:
            raise
        logger.warning(
            "user_team_access_check_failed",
            extra={"team_id": team.id, "user_id": user.id},
        )
        return False


def is_slack_interaction_state(state: dict[str, Any] | None) -> bool:
    return (state or {}).get("interaction_origin") == "slack"


def get_task_run_actor_user(
    task: Task,
    state: dict[str, Any] | None = None,
    *,
    allow_task_creator_fallback: bool = True,
    raise_on_error: bool = False,
) -> User | None:
    """Return the PostHog user acting on this task run.

    Slack runs carry their current steering user in run state. Credential-bearing
    paths should pass ``allow_task_creator_fallback=False`` so a missing or
    unauthorized Slack actor fails closed instead of silently using the creator.
    """
    state = state or {}
    task_created_by = task.created_by if getattr(task, "created_by_id", None) is not None else None
    if not is_slack_interaction_state(state):
        return task_created_by

    def fallback_actor() -> User | None:
        return task_created_by if allow_task_creator_fallback else None

    actor_user_id = state.get("slack_actor_user_id")
    if not isinstance(actor_user_id, int) or isinstance(actor_user_id, bool):
        return fallback_actor()
    if task_created_by is not None and actor_user_id == task_created_by.id:
        return task_created_by

    actor = User.objects.filter(id=actor_user_id).first()
    if actor is None:
        logger.warning(
            "slack_actor_user_missing",
            extra={"task_id": task.id, "actor_user_id": actor_user_id},
        )
        return fallback_actor()

    try:
        has_team_access = (
            UserPermissions(user=actor, team=task.team).current_team.effective_membership_level is not None
        )
    except Exception:
        if raise_on_error:
            raise
        logger.warning(
            "slack_actor_user_access_check_failed",
            extra={"task_id": task.id, "actor_user_id": actor_user_id},
        )
        return fallback_actor()

    if not has_team_access:
        logger.warning(
            "slack_actor_user_no_team_access",
            extra={"task_id": task.id, "actor_user_id": actor_user_id},
        )
        return fallback_actor()

    return actor


def get_task_run_credential_user(
    task: Task, state: dict[str, Any] | None = None, *, raise_on_error: bool = False
) -> User | None:
    """Return the user whose credentials may be minted for this run.

    Slack runs fail closed when their recorded actor can't be validated, but runs
    started before actor tracking existed carry no ``slack_actor_user_id`` at all —
    those grandfather to the task creator so in-flight runs survive the rollout.
    """
    state = state or {}
    allow_fallback = not is_slack_interaction_state(state) or "slack_actor_user_id" not in state
    return get_task_run_actor_user(
        task, state, allow_task_creator_fallback=allow_fallback, raise_on_error=raise_on_error
    )


def get_actor_distinct_id(actor: User) -> str:
    return actor.distinct_id or f"user_{actor.id}"


def slack_actor_state_updates(*, user_id: int, slack_user_id: str | None = None) -> dict[str, Any]:
    """Run-state updates recording the Slack user currently steering a run.

    The keys are load-bearing: credential resolution reads
    ``slack_actor_user_id`` and reply tagging reads
    ``slack_actor_slack_user_id`` — every writer must build them here.
    """
    updates: dict[str, Any] = {"slack_actor_user_id": user_id}
    if slack_user_id:
        updates["slack_actor_slack_user_id"] = slack_user_id
    return updates


SOLE_SANDBOX_USER_STATE_KEY = "sole_sandbox_user_id"


def sole_sandbox_user_state_updates(user_id: int) -> dict[str, int]:
    return {SOLE_SANDBOX_USER_STATE_KEY: user_id}


def get_sole_sandbox_user_id(state: dict[str, Any] | None) -> int | None:
    user_id = (state or {}).get(SOLE_SANDBOX_USER_STATE_KEY)
    return user_id if isinstance(user_id, int) and not isinstance(user_id, bool) else None


def sandbox_serves_user(state: dict[str, Any] | None, user_id: int | None) -> bool:
    if not is_slack_interaction_state(state):
        return True
    # A Slack run with no recorded user predates the record, so its sandbox may hold several people's credentials.
    return user_id is not None and get_sole_sandbox_user_id(state) == user_id


def sandbox_recorded_for_another_user(state: dict[str, Any] | None, user_id: int | None) -> bool:
    sandbox_user_id = get_sole_sandbox_user_id(state)
    return sandbox_user_id is not None and sandbox_user_id != user_id
