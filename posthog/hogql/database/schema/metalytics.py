from typing import TYPE_CHECKING, Optional

from posthog.hogql import ast
from posthog.hogql.base import Expr
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import (
    DateTimeDatabaseField,
    IntegerDatabaseField,
    LazyTableToAdd,
    StringDatabaseField,
)
from posthog.hogql.database.schema.app_metrics2 import METALYTICS_APP_SOURCE, AppMetrics2Table
from posthog.hogql.database.scoped_lazy_table import ScopedLazyTable
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.visitor import clone_expr

from posthog.scopes.catalog import APIScopeObject

if TYPE_CHECKING:
    from products.access_control.backend.facade.user_access_control import UserAccessControl

# The frontend writes `<activity scope>:<object id>` as the instance id, with the scopes of `ActivityScope` in
# `frontend/src/types.ts`. The object id holds whatever the scene puts in its URL, so it can hold a colon.
_OBJECT_TYPE: ast.Expr = parse_expr("splitByChar(':', instance_id)[1]")
_OBJECT_ID: ast.Expr = parse_expr(
    "substring(instance_id, length({object_type}) + 2, length(instance_id))", {"object_type": _OBJECT_TYPE}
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

# An insight or a notebook URL can carry the short id as well as the id.
TABLE_GATED_OBJECT_TYPES: dict[str, tuple[APIScopeObject, str, tuple[str, ...]]] = {
    "Action": ("action", "system.actions", ("id",)),
    "Canvas": ("canvas", "system.canvases", ("id",)),
    "DataWarehouseSavedQuery": ("warehouse_view", "system.data_modeling_views", ("id",)),
    "DataWarehouseTable": ("warehouse_table", "system.data_warehouse_tables", ("id",)),
    "Dashboard": ("dashboard", "system.dashboards", ("id",)),
    "EarlyAccessFeature": ("early_access_feature", "system.early_access_features", ("id",)),
    "Endpoint": ("endpoint", "system.data_modeling_endpoints", ("id",)),
    "ErrorTrackingIssue": ("error_tracking", "system.error_tracking_issues", ("id",)),
    "Evaluation": ("evaluation", "system.evaluations", ("id",)),
    "Experiment": ("experiment", "system.experiments", ("id",)),
    "ExternalDataSource": ("external_data_source", "system.data_warehouse_sources", ("id",)),
    "FeatureFlag": ("feature_flag", "system.feature_flags", ("id",)),
    "HogFlow": ("hog_flow", "system.hog_flows", ("id",)),
    "Insight": ("insight", "system.insights", ("id", "short_id")),
    "Notebook": ("notebook", "system.notebooks", ("id", "short_id")),
    "ReplayScanner": ("replay_scanner", "system.replay_scanners", ("id",)),
    "Survey": ("survey", "system.surveys", ("id",)),
    "Ticket": ("ticket", "system.support_tickets", ("id",)),
}

RESOURCE_GATED_OBJECT_TYPES: dict[str, APIScopeObject] = {
    "AccountView": "customer_analytics",
    "AlertConfiguration": "insight",
    "CrossProjectDashboard": "dashboard",
    "DataQualityCheck": "warehouse_objects",
    "DataQualityCheckSchedule": "warehouse_objects",
    "DataWarehouseExpression": "warehouse_objects",
    "DataWarehouseJoin": "warehouse_objects",
    "EndpointVersion": "endpoint",
    "ExportedAsset": "export",
    "ExternalDataSchema": "external_data_source",
    "Heatmap": "heatmap",
    "KnowledgeLibrary": "business_knowledge",
    "KnowledgeSource": "business_knowledge",
    "LLMPrompt": "llm_prompt",
    "LLMPromptLabel": "llm_prompt",
    "LLMSkill": "llm_skill",
    "LLMTrace": "llm_analytics",
    "Log": "logs",
    "LogsAlertConfiguration": "logs",
    "PlatformAlertConfiguration": "insight",
    "Replay": "session_recording",
    "ReplayObservation": "replay_scanner",
    "ScoreDefinition": "llm_analytics",
    "TicketMacro": "ticket",
    "TraceReview": "llm_analytics",
    "VisionAlertConfiguration": "replay_scanner",
    "recording": "session_recording",
}


def metalytics_access_scopes() -> frozenset[APIScopeObject]:
    """Every resource whose rules decide which rows `system.metalytics` returns, for the query cache key."""
    return frozenset(
        {resource for resource, _, _ in TABLE_GATED_OBJECT_TYPES.values()} | set(RESOURCE_GATED_OBJECT_TYPES.values())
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


def _object_type_is(object_type: str) -> ast.Expr:
    return ast.CompareOperation(
        op=ast.CompareOperationOp.Eq, left=clone_expr(_OBJECT_TYPE), right=ast.Constant(value=object_type)
    )


def _readable_by_table(object_type: str, table: str, id_columns: tuple[str, ...]) -> ast.Expr:
    # `toString` keeps one set type for every row: object ids are strings, and a table id can be a number or a UUID.
    not_listed = [
        ast.CompareOperation(
            op=ast.CompareOperationOp.NotIn,
            left=clone_expr(_OBJECT_ID),
            right=ast.SelectQuery(
                select=[ast.Call(name="toString", args=[ast.Field(chain=[column])])],
                select_from=ast.JoinExpr(table=ast.Field(chain=list[str | int](table.split(".")))),
            ),
        )
        for column in id_columns
    ]
    return ast.Not(expr=ast.And(exprs=[_object_type_is(object_type), *not_listed]))


def _hidden(object_type: str) -> ast.Expr:
    return ast.Not(expr=_object_type_is(object_type))


def object_access_guards(context: HogQLContext) -> list[Expr]:
    """Conditions that keep only the views of objects the reader may view.

    A reader whose rules do not narrow a resource keeps every view of its objects, so most readers get no condition
    and the query reads no other table. A reader who may view only some objects keeps the views of the objects the
    resource's system table returns to them, and that table applies the object's own rules, creator included. When the
    table is not in their schema, or no table lists the object by the id the row holds, their views are all dropped.
    """
    user_access_control = context.database.user_access_control if context.database else None
    if user_access_control is None or context.team_id is None:
        return []
    narrowed = _narrowed_resources(user_access_control, context.team_id, metalytics_access_scopes())
    guards: list[Expr] = []
    for object_type, (resource, table, id_columns) in TABLE_GATED_OBJECT_TYPES.items():
        if resource not in narrowed:
            continue
        if context.database is not None and context.database.has_table(table):
            guards.append(_readable_by_table(object_type, table, id_columns))
        else:
            guards.append(_hidden(object_type))
    for object_type, resource in RESOURCE_GATED_OBJECT_TYPES.items():
        if resource in narrowed:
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
        if guards := object_access_guards(context):
            rows.where = ast.And(exprs=[rows.where, *guards])
        return rows

    def to_printed_clickhouse(self, context: HogQLContext) -> str:
        return "metalytics"

    def to_printed_hogql(self) -> str:
        return "metalytics"


metalytics: _MetalyticsTable = _MetalyticsTable(
    access_scope="activity_log",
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
