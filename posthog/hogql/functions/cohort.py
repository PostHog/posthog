import datetime
from collections.abc import Collection, Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Optional

from django.utils import timezone

import posthoganalytics

from posthog.hogql import ast
from posthog.hogql.cohort_access import (
    can_read_cohort,
    cohort_lookups_fail_closed,
    mark_cohort_reference_reads,
    readable_cohorts,
    reads_hidden_cohort,
)
from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import QueryError
from posthog.hogql.escape_sql import escape_clickhouse_string
from posthog.hogql.parser import parse_expr, parse_select

from posthog.dataclasses import frozen
from posthog.schema_enums import InlineCohortCalculation

if TYPE_CHECKING:
    from posthog.models import Team

    from products.cohorts.backend.facade.api import InlineCohortReads

INLINE_COHORT_THRESHOLD_SECONDS = 10

# The cohorts whose definitions an enclosing compile is scanning. A HogQL event filter that names its own cohort
# would otherwise scan that cohort again without end.
_COHORTS_UNDER_SCAN: ContextVar[frozenset[int]] = ContextVar("cohorts_under_scan", default=frozenset())


def _inlining_allowed(mode: InlineCohortCalculation | None, team: "Team") -> bool:
    """Whether a mode other than OFF and the `inline-cohort-calculation` flag let a query inline a cohort. In AUTO
    mode, `inline_cohort_query` also skips a cohort whose recent calculations were slow."""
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
    if mode == InlineCohortCalculation.OFF:
        return None
    # This runs before the flag check and the speed check. The flag can turn on later, and a reader who compiles the
    # query later can find the cohort fast enough. That compile inlines the hidden cohorts.
    with cohort_lookups_fail_closed(context):
        hidden = _hidden_cohorts_read_inline(cohort_id, context)
    context.hidden_cohort_ids |= hidden.expanded | hidden.stored
    context.inlined_hogql_may_read_cohort_membership |= hidden.hogql_may_read_membership
    # The membership guard can't drop the rows of an expanded cohort.
    if hidden.expanded or not _inlining_allowed(mode, context.team):
        return None
    if mode != InlineCohortCalculation.ALWAYS and not _is_cohort_fast_enough_to_inline(cohort_id):
        return None
    cohort = Cohort.objects.get(id=cohort_id, team__project_id=context.project_id)
    query = HogQLCohortQuery(cohort=cohort, team=context.team).get_query()
    if not read_flag_calls_from_union:
        return query
    # Deferred: the transform imports the resolver, which imports this module.
    from posthog.hogql.transforms.flag_calls_union import read_flag_calls_in_inline_cohort  # noqa: PLC0415

    return read_flag_calls_in_inline_cohort(query, context)


def _hidden_cohorts_read_inline(cohort_id: int, context: HogQLContext) -> "InlineCohortReads":
    """The cohorts the user can't read that the cohort's inlined definition reads. A reader who can read every cohort
    inlines the definition, and the stored members of a hidden cohort then reach that reader unguarded."""
    from products.actions.backend.facade.api import get_actions
    from products.cohorts.backend.facade.api import InlineCohortReads, cohort_ids_read_inline

    under_scan = _COHORTS_UNDER_SCAN.get()
    if not readable_cohorts(context).restricts or cohort_id in under_scan:
        return InlineCohortReads(expanded=frozenset(), stored=frozenset())

    def action_step_filters(action_ids: Collection[int]) -> list[list[Mapping[str, object]]]:
        return [
            [f for f in step.properties or [] if isinstance(f, dict)]
            for action in get_actions(action_ids=action_ids, project_id=context.project_id)
            for step in action.steps
        ]

    token = _COHORTS_UNDER_SCAN.set(under_scan | {cohort_id})
    try:
        reads = cohort_ids_read_inline(
            project_id=context.project_id,
            cohort_id=cohort_id,
            action_step_filters=action_step_filters,
            filter_may_read=lambda leaf: _event_filter_may_read_hidden_cohort(leaf, context),
        )
    finally:
        _COHORTS_UNDER_SCAN.reset(token)
    return InlineCohortReads(
        expanded=frozenset(i for i in reads.expanded if not can_read_cohort(context, i)),
        stored=frozenset(i for i in reads.stored if not can_read_cohort(context, i)),
        hogql_may_read_membership=reads.hogql_may_read_membership,
    )


def _event_filter_may_read_hidden_cohort(leaf: Mapping[str, object], context: HogQLContext) -> bool:
    """Whether a leaf event filter or action step filter reads the members of a cohort the user can't read. The
    filter compiles against `events` as the user, so saved expressions, lazy joins and views expand as they do in the
    materialization run. A filter that doesn't compile counts, because its reads can't be shown."""
    # Deferred: the printer imports the resolver, which imports this module, and so does the property compiler.
    from posthog.hogql.printer import prepare_ast_for_printing  # noqa: PLC0415
    from posthog.hogql.property import property_to_expr  # noqa: PLC0415

    scratch = HogQLContext(
        team_id=context.team_id,
        team=context.team,
        user=context.user,
        user_access_control=context.user_access_control,
        database=context.database,
        modifiers=context.modifiers,
        enable_select_queries=True,
        readable_cohorts=context.readable_cohorts,
    )
    try:
        key = leaf.get("key")
        assert context.team is not None
        filter_expr = (
            parse_expr(key)
            if leaf.get("type") == "hogql" and isinstance(key, str)
            else property_to_expr(dict(leaf), context.team)
        )
        query = parse_select("SELECT 1 FROM events WHERE {filter}", {"filter": filter_expr})
        prepare_ast_for_printing(query, context=scratch, dialect="clickhouse")
    except Exception:
        return True
    return reads_hidden_cohort(scratch)


def cohort_subquery(cohort_id, is_static, version: Optional[int] = None) -> ast.Expr:
    if is_static:
        sql = "(SELECT person_id FROM static_cohort_people WHERE cohort_id = {cohort_id})"
    elif version is not None:
        sql = "(SELECT person_id FROM raw_cohort_people WHERE cohort_id = {cohort_id} AND version = {version})"
    else:
        sql = "(SELECT person_id FROM raw_cohort_people WHERE cohort_id = {cohort_id} GROUP BY person_id, cohort_id, version HAVING sum(sign) > 0)"
    placeholders: dict[str, ast.Expr] = {
        "cohort_id": ast.Constant(value=cohort_id),
        "version": ast.Constant(value=version),
    }
    # start=None clears the source start position.
    return mark_cohort_reference_reads(parse_expr(sql, placeholders, start=None))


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
    cohort the user can't read, because they name it or give its ID. Each cohort the user can't read that the
    reference names goes in `context.hidden_cohort_ids`, ties by name included.
    """
    with cohort_lookups_fail_closed(context):
        return _find_cohort(arg, context)


def _find_cohort(arg: ast.Constant, context: HogQLContext) -> CohortReference:
    from products.cohorts.backend.facade.api import cohort_query_refs_named, get_cohort_query_ref

    if isinstance(arg.value, (int, float)) and not isinstance(arg.value, bool):
        ref = get_cohort_query_ref(project_id=context.project_id, cohort_id=int(arg.value))
        if ref is None:
            raise QueryError(f"Could not find cohort with ID {arg.value}", node=arg)
        if can_read_cohort(context, ref.id):
            context.add_notice(
                start=arg.start,
                end=arg.end,
                message=f"Cohort #{ref.id} can also be specified as {escape_clickhouse_string(ref.name)}",
                fix=escape_clickhouse_string(ref.name),
            )
        else:
            context.hidden_cohort_ids.add(ref.id)
        return CohortReference(id=ref.id, is_static=ref.is_static, version=ref.version)

    if isinstance(arg.value, str):
        refs = cohort_query_refs_named(project_id=context.project_id, name=arg.value)
        readable = [ref for ref in refs if can_read_cohort(context, ref.id)]
        if len(readable) < len(refs):
            # Another user can resolve this name to a different cohort, so the results depend on access rules.
            # The hidden matches count before the ambiguity error, because a user who reads fewer of the matches
            # resolves the name to one of them.
            context.access_control_restricted_resources.add("cohort")
            context.hidden_cohort_ids.update(ref.id for ref in refs if ref not in readable)
        if len(readable) > 1:
            raise QueryError(f"Found multiple cohorts with name '{arg.value}'", node=arg)
        if not refs:
            raise QueryError(f"Could not find a cohort with the name '{arg.value}'", node=arg)
        if readable:
            context.add_notice(
                start=arg.start,
                end=arg.end,
                message=f"Searching for cohort by name. Replace with numeric ID {readable[0].id} to protect against renaming.",
                fix=str(readable[0].id),
            )
        # Any hidden match is fine, because the membership guard drops every row of a cohort the user can't read.
        ref = (readable or refs)[0]
        return CohortReference(id=ref.id, is_static=ref.is_static, version=ref.version)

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
