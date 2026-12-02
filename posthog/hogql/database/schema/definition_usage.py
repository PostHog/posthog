from typing import Optional

from posthog.hogql import ast
from posthog.hogql.base import Expr
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import (
    DateTimeDatabaseField,
    FieldOrTable,
    IntegerDatabaseField,
    LazyTableToAdd,
    StringDatabaseField,
)
from posthog.hogql.database.schema.app_metrics2 import AppMetrics2Table
from posthog.hogql.database.scoped_lazy_table import ScopedLazyTable
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property_access_types import RestrictedProperty

PROPERTY_DEFINITION_TYPES: dict[int, str] = {1: "event", 2: "person", 3: "group", 4: "session"}

# The storage table merges counts per UTC hour, so the hour is taken in UTC and then shown in the project's timezone.
# An hour taken in a timezone half an hour off UTC would split one stored hour in two until the rows merge.
_USAGE_HOUR = "toTimeZone(toStartOfHour(toTimeZone(timestamp, 'UTC')), {timezone})"

# The app sources and the instance id formats below are the ones `posthog/hogql_queries/utils/event_usage.py`
# writes. The rows keep an id for as long as they live, so a change there needs the same change here.
_EVENT_USAGE_SELECT = f"""
    SELECT
        substring(instance_id, 7, length(instance_id)) AS name,
        {_USAGE_HOUR} AS timestamp,
        toInt(app_source_id) AS user_id,
        metric_kind AS source,
        count AS queries
    FROM app_metrics
    WHERE app_source = 'event_usage' AND metric_name = 'viewed' AND startsWith(instance_id, 'event:')
"""

# An instance id is `property:<type>:<name>`, or `property:group:<index>:<name>` for a group property. A name can
# hold colons, so it is read by its start position and not as one part of the split id.
_PROPERTY_TYPE = "splitByChar(':', instance_id)[2]"
_PROPERTY_GROUP_INDEX = f"if({_PROPERTY_TYPE} = 'group', toInt(splitByChar(':', instance_id)[3]), NULL)"
_PROPERTY_NAME = f"""
    substring(
        instance_id,
        if(
            {_PROPERTY_TYPE} = 'group',
            length('property:group:') + length(splitByChar(':', instance_id)[3]) + 2,
            length('property:') + length({_PROPERTY_TYPE}) + 2
        ),
        length(instance_id)
    )
"""
_PROPERTY_USAGE_SELECT = f"""
    SELECT
        {_PROPERTY_NAME} AS name,
        {_PROPERTY_TYPE} AS type,
        {_PROPERTY_GROUP_INDEX} AS group_type_index,
        {_USAGE_HOUR} AS timestamp,
        toInt(app_source_id) AS user_id,
        metric_kind AS source,
        count AS queries
    FROM app_metrics
    WHERE app_source = 'property_usage' AND metric_name = 'viewed' AND startsWith(instance_id, 'property:')
"""


_QUERIES_FIELD_DESCRIPTION = (
    "Number of query runs this row covers. Add rows up with `sum(queries)`: `count()` counts rows, not query runs."
)
_TIMESTAMP_FIELD_DESCRIPTION = (
    "Start of the hour the queries ran in. Hours are UTC hours, so they start at half past in a timezone that is "
    "half an hour off UTC. Bound it with a constant range, such as `timestamp >= now() - INTERVAL 30 DAY`."
)
_SOURCE_FIELD_DESCRIPTION = (
    "Where the queries came from: 'web' for a person in the PostHog app, 'api' for an API key, 'mcp' for an agent "
    "connected through the MCP server, 'posthog_ai', 'alert', 'subscription', 'export', and the other surfaces "
    "PostHog tells apart. Empty when the source is unknown, and for rows recorded before sources were tracked."
)
_USER_ID_FIELD_DESCRIPTION = (
    "User who ran the queries; NULL when no user ran them. Count people with `uniq(user_id)`, which skips NULL."
)


class _UsageRowsTable(AppMetrics2Table):
    """`app_metrics` with the usage rows that `AppMetrics2Table` leaves out, for the selects of this module only.

    The Database does not register this table, so no query can name it. The two usage tables are its only readers,
    and they apply the access rules of the definitions.
    """

    def get_predicates(self, context: Optional[HogQLContext] = None) -> list[Expr]:
        return []


def _usage_rows(select: str, context: HogQLContext) -> ast.SelectQuery:
    timezone = context.database.get_timezone() if context.database else "UTC"
    rows = parse_select(select, placeholders={"timezone": ast.Constant(value=timezone)})
    assert isinstance(rows, ast.SelectQuery) and rows.select_from is not None and rows.where is not None
    # The resolver reads the table from here and does not look `app_metrics` up in the Database.
    rows.select_from.table_schema = _UsageRowsTable()
    return rows


class _EventDefinitionUsageTable(ScopedLazyTable):
    def lazy_select(
        self, table_to_add: LazyTableToAdd, context: HogQLContext, node: ast.SelectQuery
    ) -> ast.SelectQuery | ast.SelectSetQuery:
        return _usage_rows(_EVENT_USAGE_SELECT, context)

    def to_printed_clickhouse(self, context: HogQLContext) -> str:
        return "event_definition_usage"

    def to_printed_hogql(self) -> str:
        return "event_definition_usage"


event_definition_usage: _EventDefinitionUsageTable = _EventDefinitionUsageTable(
    access_scope="event_definition",
    description=(
        "How often queries used each event: insights, dashboards, SQL and API queries that name the event. "
        "One or more rows per event, user, source and hour. Rows are kept for 90 days. An event with no row has no "
        "recorded query in that time, but it can still be in use: experiments, web analytics, cohorts, feature flags "
        "and destinations are not recorded here. Join to `system.event_definitions` on `name`."
    ),
    fields={
        "name": StringDatabaseField(name="name", description="Event name; joins to `system.event_definitions.name`."),
        "timestamp": DateTimeDatabaseField(name="timestamp", description=_TIMESTAMP_FIELD_DESCRIPTION),
        "user_id": IntegerDatabaseField(name="user_id", nullable=True, description=_USER_ID_FIELD_DESCRIPTION),
        "source": StringDatabaseField(name="source", description=_SOURCE_FIELD_DESCRIPTION),
        "queries": IntegerDatabaseField(name="queries", description=_QUERIES_FIELD_DESCRIPTION),
    },
)


def _equals(column: str, value: ast.Constant) -> ast.Expr:
    return ast.CompareOperation(op=ast.CompareOperationOp.Eq, left=parse_expr(column), right=value)


def _readable_properties_filter(restricted: set[RestrictedProperty]) -> ast.Expr:
    """Keeps the rows of every property except the ones property-level access control hides from the reader."""
    hidden: list[ast.Expr] = []
    for prop in sorted(restricted, key=lambda p: (p.property_type, p.group_type_index or -1, p.name)):
        conditions = [
            _equals(_PROPERTY_NAME, ast.Constant(value=prop.name, is_sensitive=True)),
            _equals(_PROPERTY_TYPE, ast.Constant(value=PROPERTY_DEFINITION_TYPES.get(prop.property_type))),
        ]
        if prop.group_type_index is not None:
            conditions.append(_equals(_PROPERTY_GROUP_INDEX, ast.Constant(value=prop.group_type_index)))
        hidden.append(ast.And(exprs=conditions))
    return ast.Not(expr=ast.Or(exprs=hidden))


class _PropertyDefinitionUsageTable(ScopedLazyTable):
    def lazy_select(
        self, table_to_add: LazyTableToAdd, context: HogQLContext, node: ast.SelectQuery
    ) -> ast.SelectQuery | ast.SelectSetQuery:
        rows = _usage_rows(_PROPERTY_USAGE_SELECT, context)
        assert rows.where is not None
        # `system.property_definitions` hides these properties, so their usage rows must not name them either.
        if context.restricted_properties:
            rows.where = ast.And(exprs=[rows.where, _readable_properties_filter(context.restricted_properties)])
        return rows

    def to_printed_clickhouse(self, context: HogQLContext) -> str:
        return "property_definition_usage"

    def to_printed_hogql(self) -> str:
        return "property_definition_usage"


_PROPERTY_USAGE_FIELDS: dict[str, FieldOrTable] = {
    "name": StringDatabaseField(
        name="name", description="Property name; joins to `system.property_definitions.name` together with `type`."
    ),
    "type": StringDatabaseField(
        name="type",
        description="What the property describes: 'event', 'person', 'group', or 'session'; same values as `system.property_definitions.type`.",
    ),
    "group_type_index": IntegerDatabaseField(
        name="group_type_index",
        nullable=True,
        description=(
            "Group type index (0-4) for group properties; NULL for other types. NULL never equals NULL in a join, "
            "so compare it as `ifNull(u.group_type_index, -1) = ifNull(d.group_type_index, -1)`."
        ),
    ),
    "timestamp": DateTimeDatabaseField(name="timestamp", description=_TIMESTAMP_FIELD_DESCRIPTION),
    "user_id": IntegerDatabaseField(name="user_id", nullable=True, description=_USER_ID_FIELD_DESCRIPTION),
    "source": StringDatabaseField(name="source", description=_SOURCE_FIELD_DESCRIPTION),
    "queries": IntegerDatabaseField(name="queries", description=_QUERIES_FIELD_DESCRIPTION),
}

property_definition_usage: _PropertyDefinitionUsageTable = _PropertyDefinitionUsageTable(
    access_scope="property_definition",
    description=(
        "How often queries used each property, in a filter, breakdown, or SQL expression. One or more rows per "
        "property, user, source and hour. Rows are kept for 90 days. Recording starts later than for events and can be "
        "off for a project, so a missing row means 'no recorded query' only if the oldest and the newest row of the "
        "table span the period you look at. As for events, experiments, web analytics, cohorts, feature flags and "
        "destinations are not recorded here. Join to `system.property_definitions` on `name`, `type` and "
        "`group_type_index`."
    ),
    fields=_PROPERTY_USAGE_FIELDS,
)
