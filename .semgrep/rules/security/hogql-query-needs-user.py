from posthog.hogql import query as hogql_query
from posthog.hogql.context import HogQLContext
from posthog.hogql.query import HogQLQueryExecutor, execute_hogql_query


def without_user(team):
    # ruleid: hogql-query-needs-user
    return execute_hogql_query("SELECT 1", team=team)


def context_without_user(team):
    # ruleid: hogql-query-needs-user
    return execute_hogql_query("SELECT 1", team=team, context=HogQLContext(team_id=team.pk))


def module_call_without_user(team):
    # ruleid: hogql-query-needs-user
    return hogql_query.execute_hogql_query("SELECT 1", team=team)


def executor_without_user(team):
    # ruleid: hogql-query-needs-user
    return HogQLQueryExecutor(query="SELECT 1", team=team)


def with_user(team, request):
    # ok: hogql-query-needs-user
    return execute_hogql_query("SELECT 1", team=team, user=request.user)


def executor_with_user(team, user):
    # ok: hogql-query-needs-user
    return HogQLQueryExecutor(query="SELECT 1", team=team, user=user)


def forwarded_arguments(team, **kwargs):
    # ok: hogql-query-needs-user
    return execute_hogql_query("SELECT 1", team=team, **kwargs)
