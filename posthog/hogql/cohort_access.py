import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Optional, TypeVar

from posthog.hogql import ast
from posthog.hogql.database.schema.cohort_people import CohortPeople, RawCohortPeople
from posthog.hogql.database.schema.static_cohort_people import StaticCohortPeople
from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.parser import parse_expr
from posthog.hogql.visitor import TraversingVisitor

if TYPE_CHECKING:
    from posthog.hogql.context import HogQLContext

    from products.authorization.backend.facade.contracts import ObjectIds


def readable_cohorts(context: "HogQLContext") -> "ObjectIds":
    """The cohorts whose members the query's user may read. The result is kept on the context, so a query lists them
    once. The creator exemption is already applied to its ids.

    A query without a real user reads every cohort. Background calculation runs that way. Shared links and project
    secret keys are authorized when they are created, so they also read every cohort.
    """
    if context.readable_cohorts is None:
        with cohort_lookups_fail_closed(context):
            context.readable_cohorts = _list_readable_cohorts(context)
    return context.readable_cohorts


def can_read_cohort(context: "HogQLContext", cohort_id: int) -> bool:
    return readable_cohorts(context).allows(str(cohort_id))


def reads_hidden_cohort(context: "HogQLContext") -> bool:
    """Whether a reader who can read every cohort would see the members of a cohort that the query's user can't read.
    Save-time gates refuse such a query, because a shared link reads every cohort. A membership table that the query
    names itself, or HogQL in an inlined cohort definition that may read membership, can read any cohort. So each
    counts whenever some cohort is hidden from the user."""
    if context.hidden_cohort_ids or context.cohort_lookup_failed:
        return True
    reads_any_cohort = context.reads_cohort_membership_directly or context.inlined_hogql_may_read_cohort_membership
    if not reads_any_cohort:
        return False
    try:
        return readable_cohorts(context).restricts
    except Exception:
        # A failed lookup sets `cohort_lookup_failed`, and that counts as a hidden read.
        if context.cohort_lookup_failed:
            return True
        raise


@contextmanager
def cohort_lookups_fail_closed(context: "HogQLContext") -> Iterator[None]:
    """Mark the context when a cohort lookup inside the block raises, then let the error propagate. A save-time gate
    that skips a query whose compile fails still counts the query as reading a hidden cohort, because the failed
    lookup can't show which cohorts it reads. A HogQL error, such as a cohort that doesn't exist, fails every
    reader's compile, so it isn't marked."""
    try:
        yield
    except BaseHogQLError:
        raise
    except Exception:
        context.cohort_lookup_failed = True
        raise


def hogql_may_read_cohort_membership(expression: str) -> bool:
    """Whether a HogQL filter expression may read cohort membership: it names a cohort with `IN COHORT` or holds a
    subquery. An expression that doesn't parse counts, because its reads can't be shown."""
    try:
        node = parse_expr(expression)
    except Exception:
        return True
    finder = _CohortMembershipReadFinder()
    finder.visit(node)
    return finder.found


class _CohortMembershipReadFinder(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found = False

    def visit_compare_operation(self, node: ast.CompareOperation):
        if node.op in (ast.CompareOperationOp.InCohort, ast.CompareOperationOp.NotInCohort):
            self.found = True
        super().visit_compare_operation(node)

    def visit_call(self, node: ast.Call):
        # An action's steps can filter on a cohort, and this check can't see the action's definition.
        if node.name == "matchesAction":
            self.found = True
        super().visit_call(node)

    def visit_select_query(self, node: ast.SelectQuery):
        self.found = True

    def visit_select_set_query(self, node: ast.SelectSetQuery):
        self.found = True


# `cohort_people` is a lazy table that reads `raw_cohort_people`, so the membership guard covers every read with these.
STORED_COHORT_MEMBERSHIP_TABLES = (RawCohortPeople, StaticCohortPeople)
COHORT_MEMBERSHIP_TABLES = (*STORED_COHORT_MEMBERSHIP_TABLES, CohortPeople)
_COHORT_MEMBERSHIP_TABLE_NAMES = frozenset(table().to_printed_hogql() for table in COHORT_MEMBERSHIP_TABLES)

_T_Query = TypeVar("_T_Query", bound=ast.Expr)


def mark_cohort_reference_reads(query: _T_Query) -> _T_Query:
    """`query`, with `cohort_reference_read` set on each join that names a membership table. Code that reads
    membership for a cohort reference marks its joins, so the resolver doesn't treat them as ones the query text
    names."""
    _CohortReferenceReadMarker().visit(query)
    return query


class _CohortReferenceReadMarker(TraversingVisitor):
    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        if isinstance(node.table, ast.Field) and ".".join(str(part) for part in node.table.chain) in (
            _COHORT_MEMBERSHIP_TABLE_NAMES
        ):
            node.cohort_reference_read = True
        super().visit_join_expr(node)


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


def _list_readable_cohorts(context: "HogQLContext") -> "ObjectIds":
    from posthog.models.user import User  # noqa: PLC0415

    from products.authorization.backend.facade.api import (  # noqa: PLC0415
        authorization_session,
        list_objects,
        reuse_current_rules,
    )
    from products.authorization.backend.facade.contracts import ObjectIds, Resource, Subject  # noqa: PLC0415
    from products.authorization.backend.facade.enums import Action, ResourceType  # noqa: PLC0415
    from products.cohorts.backend.facade.api import cohort_ids_created_by  # noqa: PLC0415

    user = context.user
    if not isinstance(user, User) or context.team_id is None:
        return ObjectIds(ids=frozenset(), complete=True, excluded=True)

    project_id = context.project_id
    with authorization_session():
        preloaded = context.user_access_control or (context.database.user_access_control if context.database else None)
        if preloaded is not None:
            reuse_current_rules(preloaded)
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
