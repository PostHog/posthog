import re
from typing import TYPE_CHECKING, Optional, cast

from posthog.hogql import ast
from posthog.hogql.base import Expr
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import (
    DateTimeDatabaseField,
    FieldOrTable,
    IntegerDatabaseField,
    LazyTableToAdd,
    StringDatabaseField,
    UUIDDatabaseField,
)
from posthog.hogql.database.schema.app_metrics2 import METALYTICS_APP_SOURCE, AppMetrics2Table
from posthog.hogql.database.scoped_lazy_table import ScopedLazyTable
from posthog.hogql.parser import parse_select
from posthog.hogql.visitor import clone_expr

from posthog.constants import AvailableFeature
from posthog.scopes.catalog import APIScopeObject

if TYPE_CHECKING:
    from posthog.hogql.database.database import Database

    from products.access_control.backend.facade.user_access_control import UserAccessControl

# The frontend writes `<activity scope>:<object id>` as the instance id, with the scopes of `ActivityScope` in
# `frontend/src/types.ts`. The object id holds whatever the scene puts in its URL, so it can hold a colon.
_OBJECT_TYPE: ast.Expr = ast.ArrayAccess(
    array=ast.Call(name="splitByChar", args=[ast.Constant(value=":"), ast.Field(chain=["instance_id"])]),
    property=ast.Constant(value=1),
)
_OBJECT_ID: ast.Expr = ast.Call(
    name="substring",
    args=[
        ast.Field(chain=["instance_id"]),
        ast.ArithmeticOperation(
            op=ast.ArithmeticOperationOp.Add,
            left=ast.Call(name="length", args=[_OBJECT_TYPE]),
            right=ast.Constant(value=2),
        ),
        ast.Call(name="length", args=[ast.Field(chain=["instance_id"])]),
    ],
)

_METALYTICS_SELECT = """
    SELECT
        instance_id,
        {object_type} AS object_type,
        {object_id} AS object_id,
        toInt(app_source_id) AS user_id,
        timestamp,
        count AS views
    FROM app_metrics
    WHERE app_source = {app_source}
"""

# An insight or a notebook URL can carry the short id as well as the id, and an endpoint URL its name.
TABLE_GATED_OBJECT_TYPES: dict[str, tuple[APIScopeObject, str, tuple[str, ...]]] = {
    "Action": ("action", "system.actions", ("id",)),
    "Canvas": ("canvas", "system.canvases", ("id",)),
    "DataWarehouseSavedQuery": ("warehouse_view", "system.data_modeling_views", ("id",)),
    "Dashboard": ("dashboard", "system.dashboards", ("id",)),
    "EarlyAccessFeature": ("early_access_feature", "system.early_access_features", ("id",)),
    "Endpoint": ("endpoint", "system.data_modeling_endpoints", ("id", "name")),
    "ErrorTrackingIssue": ("error_tracking", "system.error_tracking_issues", ("id",)),
    "Evaluation": ("evaluation", "system.evaluations", ("id",)),
    "EventDefinition": ("event_definition", "system.event_definitions", ("id",)),
    "Experiment": ("experiment", "system.experiments", ("id",)),
    "ExternalDataSource": ("external_data_source", "system.data_warehouse_sources", ("id",)),
    "FeatureFlag": ("feature_flag", "system.feature_flags", ("id",)),
    "HogFlow": ("hog_flow", "system.hog_flows", ("id",)),
    "HogFunction": ("hog_function", "system.hog_functions", ("id",)),
    "Insight": ("insight", "system.insights", ("id", "short_id")),
    "Notebook": ("notebook", "system.notebooks", ("id", "short_id")),
    "PropertyDefinition": ("property_definition", "system.property_definitions", ("id",)),
    "ReplayScanner": ("replay_scanner", "system.replay_scanners", ("id",)),
    "Survey": ("survey", "system.surveys", ("id",)),
    "Ticket": ("ticket", "system.support_tickets", ("id",)),
}

# A canvas's space decides who sees it, whatever the reader's access rules say.
ALWAYS_TABLE_GATED_OBJECT_TYPES: frozenset[str] = frozenset({"Canvas"})

RESOURCE_GATED_OBJECT_TYPES: tuple[tuple[str, APIScopeObject], ...] = (
    ("AccountView", "customer_analytics"),
    ("AlertConfiguration", "insight"),
    ("Cohort", "cohort"),
    ("CrossProjectDashboard", "dashboard"),
    ("DataQualityCheck", "warehouse_objects"),
    ("DataQualityCheckSchedule", "warehouse_objects"),
    ("DataWarehouseExpression", "warehouse_objects"),
    ("DataWarehouseJoin", "warehouse_objects"),
    ("DataWarehouseTable", "warehouse_table"),
    ("EndpointVersion", "endpoint"),
    # A shared metric's page records its views under the experiment type, with the metric's id.
    ("Experiment", "experiment_saved_metric"),
    ("ExportedAsset", "export"),
    ("ExternalDataSchema", "external_data_source"),
    ("Group", "group"),
    ("Heatmap", "heatmap"),
    ("KnowledgeLibrary", "business_knowledge"),
    ("KnowledgeSource", "business_knowledge"),
    ("LLMPrompt", "llm_prompt"),
    ("LLMPromptLabel", "llm_prompt"),
    ("LLMSkill", "llm_skill"),
    ("LLMTrace", "llm_analytics"),
    ("Log", "logs"),
    ("LogsAlertConfiguration", "logs"),
    ("Person", "person"),
    # An alert's resource follows its source kind, as SOURCE_KIND_RESOURCE in the alerts platform views
    # decides. The view row does not name the kind, so every kind's resource gates it. Keep the two in sync.
    ("PlatformAlertConfiguration", "error_tracking"),
    ("PlatformAlertConfiguration", "external_data_source"),
    ("PlatformAlertConfiguration", "insight"),
    ("PlatformAlertConfiguration", "logs"),
    ("PlatformAlertConfiguration", "metrics"),
    ("PlatformAlertConfiguration", "tracing"),
    ("Replay", "session_recording"),
    # An observation describes a recording, so a reader needs both resources, as the observations API asks.
    ("ReplayObservation", "replay_scanner"),
    ("ReplayObservation", "session_recording"),
    ("ScoreDefinition", "llm_analytics"),
    ("TicketMacro", "ticket"),
    ("TraceReview", "llm_analytics"),
    ("VisionAlertConfiguration", "replay_scanner"),
    ("recording", "session_recording"),
)


def metalytics_access_scopes() -> frozenset[APIScopeObject]:
    """Every resource whose rules decide which rows `system.metalytics` returns, for the query cache key."""
    return frozenset(
        {resource for resource, _, _ in TABLE_GATED_OBJECT_TYPES.values()}
        | {resource for _, resource in RESOURCE_GATED_OBJECT_TYPES}
    )


def _narrowed_resources(
    user_access_control: "UserAccessControl", team_id: int, resources: frozenset[APIScopeObject]
) -> frozenset[str]:
    """The resources whose objects the reader may query only some of: the query guard would narrow their rows."""
    from products.authorization.backend.facade import api as authorization  # noqa: PLC0415
    from products.authorization.backend.facade.contracts import Resource, Subject  # noqa: PLC0415
    from products.authorization.backend.facade.enums import Action, ResourceType  # noqa: PLC0415

    narrowed: set[str] = set()
    user_id = user_access_control.user.pk
    with authorization.authorization_session():
        authorization.reuse_current_rules(user_access_control)
        for resource in sorted(resources):
            try:
                readable = authorization.list_objects(
                    resource=Resource(type=ResourceType(resource), project_id=team_id),
                    action=Action.QUERY,
                    subject=Subject(user_id=user_id),
                )
            except NotImplementedError:
                # The SDK cannot list a resource whose objects fall back to a parent yet, so assume it narrows.
                narrowed.add(resource)
                continue
            if not (readable.complete and readable.excluded and not readable.ids):
                narrowed.add(resource)
    return frozenset(narrowed)


def _postgres_reads_available() -> bool:
    """Whether ClickHouse can read the system tables from Postgres here, as `build_function_call` needs."""
    from django.conf import settings  # noqa: PLC0415

    return bool(
        settings.DEBUG
        or settings.TEST
        or (
            settings.CLICKHOUSE_HOGQL_RDSPROXY_READ_HOST
            and settings.CLICKHOUSE_HOGQL_RDSPROXY_READ_PORT
            and settings.CLICKHOUSE_HOGQL_RDSPROXY_READ_DATABASE
            and settings.CLICKHOUSE_HOGQL_RDSPROXY_READ_USER
            and settings.CLICKHOUSE_HOGQL_RDSPROXY_READ_PASSWORD
        )
    )


def _object_type_is(object_type: str) -> ast.Expr:
    return ast.CompareOperation(
        op=ast.CompareOperationOp.Eq, left=clone_expr(_OBJECT_TYPE), right=ast.Constant(value=object_type)
    )


def _known_object_types() -> ast.Expr:
    known = set(TABLE_GATED_OBJECT_TYPES) | {object_type for object_type, _ in RESOURCE_GATED_OBJECT_TYPES}
    return ast.CompareOperation(
        op=ast.CompareOperationOp.In, left=clone_expr(_OBJECT_TYPE), right=ast.Constant(value=sorted(known))
    )


def _is_own_instance_id(expr: ast.Expr, context: HogQLContext) -> bool:
    field_type = expr.type
    while isinstance(field_type, ast.FieldAliasType):
        field_type = field_type.type
    if not isinstance(field_type, ast.FieldType) or not isinstance(field_type.table_type, ast.BaseTableType):
        return False
    name = field_type.name
    if isinstance(field_type.table_type, ast.ColumnAliasedTableType):
        name = field_type.table_type.alias_to_original.get(name, name)
    return name == "instance_id" and isinstance(field_type.table_type.resolve_database_table(context), _MetalyticsTable)


def _requested_object_ids(node: ast.SelectQuery, context: HogQLContext) -> list[str] | None:
    """The object ids a query pins this table's `instance_id` to in a top-level condition of its WHERE, or None.

    Rows outside those ids never reach the result, so the readable-id reads below can skip every other object.
    """
    # With a join, a condition can pin another copy of this table, so pin nothing.
    if node.select_from is None or node.select_from.next_join is not None:
        return None
    conjuncts = node.where.exprs if isinstance(node.where, ast.And) else [node.where] if node.where else []
    for condition in conjuncts:
        if not isinstance(condition, ast.CompareOperation) or not _is_own_instance_id(condition.left, context):
            continue
        if condition.op == ast.CompareOperationOp.Eq and isinstance(condition.right, ast.Constant):
            values = [condition.right.value]
        elif condition.op == ast.CompareOperationOp.In and isinstance(condition.right, ast.Tuple):
            if not all(isinstance(value, ast.Constant) for value in condition.right.exprs):
                continue
            values = [cast(ast.Constant, value).value for value in condition.right.exprs]
        else:
            continue
        return sorted({value.split(":", 1)[1] for value in values if isinstance(value, str) and ":" in value})
    return None


_UUID_PATTERN = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _requested_column_filter(column: str, field: Optional[FieldOrTable], ids: list[str]) -> ast.Expr:
    """Keeps the column's rows among the requested ids. An integer or UUID column is compared to values of its own
    type, which ClickHouse pushes to Postgres. Another column can hold a UUID that a string does not compare to, so it
    is compared as a string."""
    typed: list[int] | list[str]
    if isinstance(field, IntegerDatabaseField):
        typed = [int(value) for value in ids if value.isascii() and value.isdigit() and len(value) < 19]
    elif isinstance(field, UUIDDatabaseField):
        typed = [value.lower() for value in ids if _UUID_PATTERN.match(value)]
    else:
        return ast.CompareOperation(
            op=ast.CompareOperationOp.In,
            left=ast.Call(name="toString", args=[ast.Field(chain=[column])]),
            right=ast.Constant(value=ids),
        )
    if not typed:
        return ast.Constant(value=False)
    return ast.CompareOperation(
        op=ast.CompareOperationOp.In, left=ast.Field(chain=[column]), right=ast.Constant(value=typed)
    )


def _readable_by_table(
    database: "Database", object_type: str, table: str, id_columns: tuple[str, ...], requested_ids: list[str] | None
) -> ast.Expr:
    chain = list[str | int](table.split("."))
    fields = database.get_table(table.split(".")).fields

    def readable_ids(column: str) -> ast.SelectQuery:
        where = None if requested_ids is None else _requested_column_filter(column, fields.get(column), requested_ids)
        # `toString` keeps one set type for every row: object ids are strings, and a table id can be a number or a UUID.
        return ast.SelectQuery(
            select=[ast.Call(name="toString", args=[ast.Field(chain=[column])])],
            select_from=ast.JoinExpr(table=ast.Field(chain=chain)),
            where=where,
        )

    not_listed = [
        ast.CompareOperation(op=ast.CompareOperationOp.NotIn, left=clone_expr(_OBJECT_ID), right=readable_ids(column))
        for column in id_columns
    ]
    return ast.Not(expr=ast.And(exprs=[_object_type_is(object_type), *not_listed]))


def _hidden(object_type: str) -> ast.Expr:
    return ast.Not(expr=_object_type_is(object_type))


def object_access_guards(context: HogQLContext, requested_ids: list[str] | None = None) -> list[Expr]:
    """Conditions that keep only the views of objects the reader may view.

    Views of an object type this module does not know are dropped. A reader whose rules do not narrow a resource keeps
    every view of its objects, so most readers read no other table. A reader who may view only some objects keeps the
    views of the objects the resource's system table returns to them, and that table applies the object's own rules,
    creator included. A reader without user rules, such as a project secret API key, keeps the views of the object
    types whose system table its scopes can read. When the table is not in the reader's schema, or no table lists the
    object by the id the row holds, the reader's views of that type are dropped.
    """
    database = context.database
    guards: list[Expr] = [_known_object_types()]
    if database is None or context.team_id is None:
        return guards
    user_access_control = database.user_access_control
    narrowed: frozenset[str] | None = None
    if user_access_control is not None:
        narrowed = _narrowed_resources(user_access_control, context.team_id, metalytics_access_scopes())
    if context.restricted_properties:
        narrowed = (narrowed or frozenset()) | {"property_definition"}
    for object_type, (resource, table, id_columns) in TABLE_GATED_OBJECT_TYPES.items():
        checked = object_type in ALWAYS_TABLE_GATED_OBJECT_TYPES or (narrowed is not None and resource in narrowed)
        if not database.has_table(table) or (checked and not _postgres_reads_available()):
            guards.append(_hidden(object_type))
        elif checked:
            guards.append(_readable_by_table(database, object_type, table, id_columns, requested_ids))
    for object_type, resource in RESOURCE_GATED_OBJECT_TYPES:
        if user_access_control is None or (narrowed is not None and resource in narrowed):
            guards.append(_hidden(object_type))
    return guards


class _MetalyticsRowsTable(AppMetrics2Table):
    """`app_metrics` with the metalytics rows that `AppMetrics2Table` leaves out, for the select of this module only.

    The Database does not register this table, so no query can name it. `system.metalytics` is its only reader, and
    it applies the access rules of the viewed objects.
    """

    def get_predicates(self, context: Optional[HogQLContext] = None) -> list[Expr]:
        return []


class _MetalyticsTable(ScopedLazyTable):
    def lazy_select(
        self, table_to_add: LazyTableToAdd, context: HogQLContext, node: ast.SelectQuery
    ) -> ast.SelectQuery | ast.SelectSetQuery:
        rows = parse_select(
            _METALYTICS_SELECT,
            placeholders={
                "object_type": clone_expr(_OBJECT_TYPE),
                "object_id": clone_expr(_OBJECT_ID),
                "app_source": ast.Constant(value=METALYTICS_APP_SOURCE),
            },
        )
        assert isinstance(rows, ast.SelectQuery) and rows.select_from is not None and rows.where is not None
        # The resolver reads the table from here and does not look `app_metrics` up in the Database.
        rows.select_from.table_schema = _MetalyticsRowsTable()
        rows.where = ast.And(exprs=[rows.where, *object_access_guards(context, _requested_object_ids(node, context))])
        return rows

    def to_printed_clickhouse(self, context: HogQLContext) -> str:
        return "metalytics"

    def to_printed_hogql(self) -> str:
        return "metalytics"


metalytics: _MetalyticsTable = _MetalyticsTable(
    access_scope="activity_log",
    # The metalytics panel sits behind the audit logs paywall, as `system.activity_logs` does.
    required_feature_on_cloud=AvailableFeature.AUDIT_LOGS,
    description=(
        "Views of objects such as dashboards, insights and feature flags by members of the organization: one or more "
        "rows per object, user and hour. Holds only the views of objects you may view. Rows are kept for 90 days."
    ),
    fields={
        "instance_id": StringDatabaseField(
            name="instance_id",
            description="The viewed object as `<object_type>:<object_id>`, e.g. 'Dashboard:42' or 'Insight:1234'.",
        ),
        "object_type": StringDatabaseField(
            name="object_type",
            description="Kind of the viewed object, e.g. 'Dashboard', 'Insight', 'FeatureFlag' or 'Notebook'.",
        ),
        "object_id": StringDatabaseField(
            name="object_id",
            description="Id of the viewed object as its page URL holds it. A notebook URL holds its short id.",
        ),
        "user_id": IntegerDatabaseField(name="user_id", description="User who viewed the object."),
        "timestamp": DateTimeDatabaseField(
            name="timestamp", description="Time the views happened. Rows are merged per hour."
        ),
        "views": IntegerDatabaseField(
            name="views",
            description="Number of views this row covers. Add rows up with `sum(views)`: `count()` counts rows.",
        ),
    },
)
