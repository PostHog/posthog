"""Check that a user's access control lets them read everything a HogQL query selects from.

Enforcement lives in the schema: Database.create_for(user) leaves out tables and views the user
is denied, so resolving a query against it fails on anything they can't read - including tables
reached through nested views. Extracting table names and checking them individually would miss
those, so resolution is the only faithful definition of "what this query reads".
"""

from rest_framework import exceptions

from posthog.hogql.cohort_access import readable_cohorts, reads_hidden_cohort
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import ExposedHogQLError, ResolutionError, TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_ast_for_printing

from posthog.models import Team, User


def assert_user_can_read_sql(sql: str, team_id: int, user: User, database: Database | None = None) -> None:
    """Raise PermissionDenied unless `user` can read everything `sql` selects from.

    Raise ValidationError when `sql` does not resolve for a reason other than access.

    Pass `database` to reuse an already-built user-scoped schema; building one is the dominant
    cost, so callers checking several queries should build once and share it.
    """
    if not sql.strip():
        raise exceptions.ValidationError("Query is missing.")

    team = Team.objects.get(pk=team_id)
    # The team's modifiers decide whether a cohort reference inlines, as they do for a materialization run.
    context = HogQLContext(
        team_id=team_id,
        team=team,
        user=user,
        enable_select_queries=True,
        database=database,
        modifiers=create_default_modifiers_for_team(team),
    )
    try:
        # Resolution is where access is enforced, so this doesn't need to print.
        prepare_ast_for_printing(node=parse_select(sql), context=context, dialect="clickhouse")
    except TableAccessDeniedError as err:
        raise exceptions.PermissionDenied(str(err))
    except (ExposedHogQLError, ResolutionError) as err:
        # A query that no longer resolves, such as one reading a renamed column, can't be safely
        # published either, but the user is not denied anything, so it is a bad request.
        raise exceptions.ValidationError(str(err))
    assert_reads_no_hidden_cohort(context)


def assert_reads_no_hidden_cohort(context: HogQLContext) -> None:
    """Raise PermissionDenied when the compiled query reads the members of a cohort that the user can't read.

    Cohort membership has no row filter outside a user's own compile, so a table built from the query would
    store every member."""
    if reads_hidden_cohort(context):
        raise exceptions.PermissionDenied("This query reads the members of a cohort that you don't have access to.")


def user_can_read_every_cohort(team: Team, user: User) -> bool:
    """Whether no access rule hides a cohort of the team from the user. An org admin reads every cohort."""
    return not readable_cohorts(HogQLContext(team_id=team.pk, team=team, user=user)).restricts
