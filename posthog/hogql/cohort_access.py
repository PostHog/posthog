import dataclasses
from typing import TYPE_CHECKING, Optional

from posthog.hogql import ast

if TYPE_CHECKING:
    from posthog.hogql.context import HogQLContext

    from products.access_control.backend.facade.user_access_control import UserAccessControl
    from products.authorization.backend.facade.contracts import ObjectIds


def readable_cohorts(context: "HogQLContext") -> "ObjectIds":
    """The cohorts whose members the query's user may read. The result is kept on the context, so a query lists them
    once. The creator exemption is already applied to its ids.

    A query without a real user reads every cohort. Background calculation runs that way. Shared links and project
    secret keys are authorized when they are created, so they also read every cohort.
    """
    if context.readable_cohorts is None:
        context.readable_cohorts = list_readable_cohorts(
            user=context.user,
            project_id=context.project_id,
            user_access_control=context.user_access_control
            or (context.database.user_access_control if context.database else None),
        )
    return context.readable_cohorts


def can_read_cohort(context: "HogQLContext", cohort_id: int) -> bool:
    return readable_cohorts(context).allows(str(cohort_id))


def cohort_membership_guard(cohort_id_field: ast.Field, context: "HogQLContext") -> Optional[ast.Expr]:
    """The condition that drops membership rows of cohorts the user can't read, or None when nothing is dropped."""
    readable = readable_cohorts(context)
    if not readable.restricts:
        return None
    context.access_control_restricted_resources.add("cohort")
    ids = sorted(int(id) for id in readable.ids if id.isdigit())
    if not readable.excluded and not ids:
        return ast.Constant(value=False)
    return ast.CompareOperation(
        op=ast.CompareOperationOp.NotIn if readable.excluded else ast.CompareOperationOp.In,
        left=cohort_id_field,
        right=ast.Constant(value=ids, is_sensitive=True),
        type=ast.BooleanType(),
    )


def list_readable_cohorts(
    *, user: object, project_id: Optional[int], user_access_control: Optional["UserAccessControl"]
) -> "ObjectIds":
    """The cohorts whose members `user` may read in `project_id`, with the creator exemption applied to the ids."""
    from posthog.models.user import User  # noqa: PLC0415

    from products.authorization.backend.facade.api import (  # noqa: PLC0415
        authorization_session,
        list_objects,
        reuse_current_rules,
    )
    from products.authorization.backend.facade.contracts import ObjectIds, Resource, Subject  # noqa: PLC0415
    from products.authorization.backend.facade.enums import Action, ResourceType  # noqa: PLC0415
    from products.cohorts.backend.facade.api import cohort_ids_created_by  # noqa: PLC0415

    if not isinstance(user, User) or project_id is None:
        return ObjectIds(ids=frozenset(), complete=True, excluded=True)

    with authorization_session():
        if user_access_control is not None:
            reuse_current_rules(user_access_control)
        # QUERY, not VIEW, because QUERY lists the rows the system-table guard reads: an org admin reads every cohort.
        listed = list_objects(
            resource=Resource(type=ResourceType.COHORT, project_id=project_id),
            action=Action.QUERY,
            subject=Subject(user_id=user.pk),
            creator_exempt=True,
        )
    if not listed.creator_exempt or listed.creator_user_id is None:
        return listed

    # The membership tables have no creator column, so the creator exemption becomes a change to the id list.
    if listed.excluded:
        created = cohort_ids_created_by(project_id=project_id, user_id=listed.creator_user_id, cohort_ids=listed.ids)
        ids = listed.ids - created
    else:
        ids = listed.ids | cohort_ids_created_by(project_id=project_id, user_id=listed.creator_user_id, cohort_ids=None)
    return dataclasses.replace(listed, ids=ids, creator_exempt=False, creator_user_id=None)
