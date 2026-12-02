import datetime
from typing import TYPE_CHECKING, Optional

from django.utils import timezone

import posthoganalytics

from posthog.hogql import ast
from posthog.hogql.cohort_access import can_read_cohort, readable_cohorts
from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import QueryError
from posthog.hogql.escape_sql import escape_clickhouse_string
from posthog.hogql.parser import parse_expr

from posthog.dataclasses import frozen
from posthog.schema_enums import InlineCohortCalculation

if TYPE_CHECKING:
    from posthog.models import Team

    from products.cohorts.backend.models.cohort import Cohort

INLINE_COHORT_THRESHOLD_SECONDS = 10


def _inlining_allowed(mode: InlineCohortCalculation | None, team: "Team") -> bool:
    """Whether the modifiers and the `inline-cohort-calculation` flag let a query inline a cohort. In AUTO mode,
    `inline_cohort_query` also skips a cohort whose recent calculations were slow."""
    if mode == InlineCohortCalculation.OFF:
        return False
    return mode == InlineCohortCalculation.ALWAYS or _is_inline_flag_enabled(team)


def _is_inline_flag_enabled(team: "Team") -> bool:
    return bool(
        posthoganalytics.feature_enabled(
            "inline-cohort-calculation",
            str(team.uuid),
            groups={
                "organization": str(team.organization_id),
                "project": str(team.id),
            },
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team.id)},
            },
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )
    )


def _is_cohort_fast_enough_to_inline(cohort_id: int) -> bool:
    from products.cohorts.backend.models.calculation_history import CohortCalculationHistory

    seven_days_ago = timezone.now() - datetime.timedelta(days=7)
    recent_calcs = list(
        CohortCalculationHistory.objects.filter(
            cohort_id=cohort_id,
            finished_at__isnull=False,
            started_at__gte=seven_days_ago,
        )
        .order_by("-started_at")
        .values_list("error", "started_at", "finished_at")
    )
    if not recent_calcs:
        return True

    if recent_calcs[0][0] is not None:
        return False

    durations = sorted(
        (finished_at - started_at).total_seconds() for error, started_at, finished_at in recent_calcs if error is None
    )
    return not durations or durations[len(durations) // 2] < INLINE_COHORT_THRESHOLD_SECONDS


def inline_cohort_query(
    cohort_id: int,
    is_static: bool,
    version: Optional[int],
    context: HogQLContext,
    *,
    read_flag_calls_from_union: bool = True,
) -> Optional[ast.SelectQuery | ast.SelectSetQuery]:
    from posthog.hogql_queries.hogql_cohort_query import HogQLCohortQuery

    from products.cohorts.backend.models.cohort import Cohort

    if is_static:
        return None
    # An inlined definition reads no membership table, so the membership guard can't drop its rows. A cohort the
    # user can't read therefore reads its stored rows, which the guard drops.
    if not can_read_cohort(context, cohort_id):
        return None

    if not context.team:
        from posthog.models import Team

        context.team = Team.objects.get(id=context.team_id)

    mode = context.modifiers.inlineCohortCalculation
    if not _inlining_allowed(mode, context.team):
        return None
    if mode != InlineCohortCalculation.ALWAYS and not _is_cohort_fast_enough_to_inline(cohort_id):
        return None

    cohort = Cohort.objects.get(id=cohort_id, team__project_id=context.project_id)
    if not _nested_cohorts_readable(cohort, context):
        return None
    query = HogQLCohortQuery(cohort=cohort, team=context.team).get_query()
    if not read_flag_calls_from_union:
        return query
    # Deferred: the transform imports the resolver, which imports this module.
    from posthog.hogql.transforms.flag_calls_union import read_flag_calls_in_inline_cohort  # noqa: PLC0415

    return read_flag_calls_in_inline_cohort(query, context)


def _nested_cohorts_readable(cohort: "Cohort", context: HogQLContext) -> bool:
    """Whether the user can read every cohort that inlining expands into its filters, at any depth. The membership
    guard can't drop the rows of an expanded cohort. A static cohort is never expanded, so the guard covers it."""
    from products.cohorts.backend.models.cohort import Cohort
    from products.cohorts.backend.models.util import get_nested_cohort_ids

    if not readable_cohorts(context).restricts:
        return True
    seen = {cohort.pk}
    pending = get_nested_cohort_ids(cohort) - seen
    while pending:
        seen |= pending
        expanded = [
            nested
            for nested in Cohort.objects.filter(pk__in=pending, team__project_id=context.project_id)
            if not nested.is_static
        ]
        if not all(can_read_cohort(context, nested.pk) for nested in expanded):
            return False
        pending = set().union(*(get_nested_cohort_ids(nested) for nested in expanded)) - seen
    return True


def cohort_subquery(cohort_id, is_static, version: Optional[int] = None) -> ast.Expr:
    if is_static:
        sql = "(SELECT person_id FROM static_cohort_people WHERE cohort_id = {cohort_id})"
    elif version is not None:
        sql = "(SELECT person_id FROM raw_cohort_people WHERE cohort_id = {cohort_id} AND version = {version})"
    else:
        sql = "(SELECT person_id FROM raw_cohort_people WHERE cohort_id = {cohort_id} GROUP BY person_id, cohort_id, version HAVING sum(sign) > 0)"
    return parse_expr(
        sql, {"cohort_id": ast.Constant(value=cohort_id), "version": ast.Constant(value=version)}, start=None
    )  # clear the source start position


def cohort_query_node(node: ast.Expr, context: HogQLContext) -> ast.Expr:
    return cohort(node, [node], context)


@frozen
class CohortReference:
    id: int
    is_static: bool
    version: Optional[int]


def find_cohort(arg: ast.Constant, context: HogQLContext) -> CohortReference:
    """The cohort a constant ID or name names, as `IN COHORT` and `cohort()` read it.

    A name matches only the cohorts the user may read, unless none of them matches. Notices are left out for a
    cohort the user can't read, because they name it or give its ID.
    """
    from products.cohorts.backend.models.cohort import Cohort

    cohorts = Cohort.objects.filter(team__project_id=context.project_id, deleted=False)
    if isinstance(arg.value, (int, float)) and not isinstance(arg.value, bool):
        row = cohorts.filter(id=int(arg.value)).values_list("id", "is_static", "version", "name").first()
        if row is None:
            raise QueryError(f"Could not find cohort with ID {arg.value}", node=arg)
        cohort_id, is_static, version, name = row
        if can_read_cohort(context, cohort_id):
            context.add_notice(
                start=arg.start,
                end=arg.end,
                message=f"Cohort #{cohort_id} can also be specified as {escape_clickhouse_string(name)}",
                fix=escape_clickhouse_string(name),
            )
        return CohortReference(id=cohort_id, is_static=is_static, version=version)

    if isinstance(arg.value, str):
        rows = list(cohorts.filter(name=arg.value).values_list("id", "is_static", "version"))
        readable = [row for row in rows if can_read_cohort(context, row[0])]
        if len(readable) > 1:
            raise QueryError(f"Found multiple cohorts with name '{arg.value}'", node=arg)
        if not rows:
            raise QueryError(f"Could not find a cohort with the name '{arg.value}'", node=arg)
        if readable:
            context.add_notice(
                start=arg.start,
                end=arg.end,
                message=f"Searching for cohort by name. Replace with numeric ID {readable[0][0]} to protect against renaming.",
                fix=str(readable[0][0]),
            )
        # Any hidden match is fine, because the membership guard drops every row of a cohort the user can't read.
        cohort_id, is_static, version = (readable or rows)[0]
        return CohortReference(id=cohort_id, is_static=is_static, version=version)

    raise QueryError("cohort() takes exactly one string or integer argument", node=arg)


def cohort(node: ast.Expr, args: list[ast.Expr], context: HogQLContext) -> ast.Expr:
    arg = args[0]
    if not isinstance(arg, ast.Constant):
        raise QueryError("cohort() takes only constant arguments", node=arg)

    reference = find_cohort(arg, context)
    inline_ast = inline_cohort_query(reference.id, reference.is_static, reference.version, context)
    if inline_ast is not None:
        return inline_ast
    return cohort_subquery(reference.id, reference.is_static, reference.version)
