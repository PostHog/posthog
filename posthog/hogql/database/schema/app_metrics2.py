from typing import Optional

from posthog.hogql import ast
from posthog.hogql.base import Expr
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import (
    DateTimeDatabaseField,
    FieldOrTable,
    IntegerDatabaseField,
    StringDatabaseField,
    Table,
)

# The app sources of the rows that record how often queries used each event and property. These rows name
# definitions and users, so they are read through `system.event_definition_usage` and
# `system.property_definition_usage`, which apply the access rules of the definitions. The values are the ones
# `posthog/hogql_queries/utils/event_usage.py` writes.
DEFINITION_USAGE_APP_SOURCES: tuple[str, ...] = ("event_usage", "property_usage")

APP_METRICS2_FIELDS: dict[str, FieldOrTable] = {
    "team_id": IntegerDatabaseField(name="team_id", nullable=False),
    "app_source": StringDatabaseField(
        name="app_source",
        nullable=False,
        description="Kind of app that produced the metric, e.g. 'hog_function' or 'plugin'.",
    ),
    "app_source_id": StringDatabaseField(
        name="app_source_id",
        nullable=False,
        description="Identifier of the specific app/function the metric belongs to.",
    ),
    "instance_id": StringDatabaseField(
        name="instance_id",
        nullable=False,
        description="Identifier of the specific run/instance that emitted the metric.",
    ),
    "timestamp": DateTimeDatabaseField(
        name="timestamp", nullable=False, description="Bucketed time the metric count applies to."
    ),
    "metric_name": StringDatabaseField(
        name="metric_name", nullable=False, description="Name of the metric, e.g. 'succeeded', 'failed', 'filtered'."
    ),
    "metric_kind": StringDatabaseField(
        name="metric_kind", nullable=False, description="Category of the metric, e.g. 'success', 'failure', 'other'."
    ),
    "count": IntegerDatabaseField(
        name="count", nullable=False, description="Number of occurrences for this metric in the time bucket."
    ),
}


class AppMetrics2Table(Table):
    description: str = (
        "Aggregated success/failure counts emitted by apps such as hog functions and plugins, bucketed by time. "
        "The counts of how often queries used each event and property are not in this table: read "
        "`system.event_definition_usage` and `system.property_definition_usage` for those."
    )
    fields: dict[str, FieldOrTable] = APP_METRICS2_FIELDS

    def get_predicates(self, context: Optional[HogQLContext] = None) -> list[Expr]:
        return [
            ast.CompareOperation(
                op=ast.CompareOperationOp.NotIn,
                left=ast.Field(chain=["app_source"]),
                right=ast.Tuple(exprs=[ast.Constant(value=source) for source in DEFINITION_USAGE_APP_SOURCES]),
            )
        ]

    def to_printed_clickhouse(self, context):
        return "app_metrics2"

    def to_printed_hogql(self):
        return "app_metrics2"
