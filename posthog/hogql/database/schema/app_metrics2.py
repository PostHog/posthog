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
        description="Feature that recorded the metric, e.g. 'hog_function', 'batch_export' or 'logs'.",
    ),
    "app_source_id": StringDatabaseField(
        name="app_source_id",
        nullable=False,
        description="Object the metric is about, such as a function, workflow, batch export or warehouse source id. Some sources put a user id here.",
    ),
    "instance_id": StringDatabaseField(
        name="instance_id",
        nullable=False,
        description="Second identifier that narrows `app_source_id`, such as a workflow step, a warehouse schema or a viewed object. Empty when the source has none.",
    ),
    "timestamp": DateTimeDatabaseField(
        name="timestamp", nullable=False, description="Time the count applies to. Rows are merged per hour."
    ),
    "metric_name": StringDatabaseField(
        name="metric_name",
        nullable=False,
        description="Name of the metric, e.g. 'succeeded', 'failed', 'filtered', 'rows_synced' or 'bytes_ingested'.",
    ),
    "metric_kind": StringDatabaseField(
        name="metric_kind",
        nullable=False,
        description="Category of the metric, e.g. 'success', 'failure', 'rows' or 'usage'. Empty for sources that set none.",
    ),
    "count": IntegerDatabaseField(
        name="count",
        nullable=False,
        description="Value of the metric in this row: a number of occurrences for most metrics, and rows or bytes for volume metrics. Add rows up with `sum(count)`.",
    ),
}


class AppMetrics2Table(Table):
    description: str = (
        "Counters that PostHog features record about their own activity, kept per hour for 90 days. `app_source` "
        "names the feature, and each feature decides what the id columns and `count` mean, so filter on "
        "`app_source` first. Sources include 'hog_function', 'hog_flow' and 'hog_flow_version' (runs of "
        "destinations, transformations and workflows, and their email delivery), 'batch_export' and "
        "'warehouse_source_sync' (run outcomes and rows moved), 'logs', 'traces' and 'metrics' (records and bytes "
        "received and ingested), 'exceptions' (error tracking rate limiting), 'alert' (alert notification "
        "deliveries), and 'metalytics' (views of objects such as dashboards). The counts of how often queries used "
        "each event and property are not in this table: read `system.event_definition_usage` and "
        "`system.property_definition_usage` for those."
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
