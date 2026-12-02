import re
import json
from collections import Counter
from collections.abc import Callable, Mapping
from functools import cache, cached_property
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from posthog.hogql import ast
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.parser import parse_program, parse_select
from posthog.hogql.visitor import TraversingVisitor

from products.customer_analytics.backend.facade.enums import AccountViewEngine, AccountViewVisibility
from products.customer_analytics.backend.models.account_view import AccountView
from products.dashboards.backend.facade import api as dashboards_api
from products.dashboards.backend.facade.contracts import BoardSpecInvalid
from products.notebooks.backend.facade import content as notebook_content
from products.notebooks.backend.facade.contracts import NotebookMarkdownContentInvalid

if TYPE_CHECKING:
    from posthog.hogql.database.database import Database

    from posthog.models.team import Team
    from posthog.models.user import User

ACCOUNT_VIEW_COMPONENT_LABELS = {
    "Properties": "Properties",
    "Notes": "Notes",
    "Context": "Context",
    "Automations": "Automations",
    "Tasks": "Tasks",
    "Users": "Users",
    "Relationships": "Relationships",
    "FeatureRequests": "Feature requests",
    "Usage": "Usage",
    "Spend": "Spend",
    "Opportunities": "Opportunities",
    "Conversations": "Conversations",
    "Meetings": "Meetings",
    "SessionReplays": "Session replays",
    "DotMatrix": "Dot matrix",
    "SqlQuery": "SQL query",
}
ACCOUNT_VIEW_ALLOWED_PROPS = {"config", "nodeId", "span", "title"}
ACCOUNT_VIEW_COMPONENT_TITLE_MAX_LENGTH = 400
ACCOUNT_VIEW_CONFIG_MAX_BYTES = 16_384
ACCOUNT_VIEW_MAX_COMPONENTS = 50
ACCOUNT_VIEW_COMPONENT_LIMITS = {"SqlQuery": 10}
ACCOUNT_VIEW_SQL_VALIDATION_SECONDS = 5
ACCOUNT_VIEW_SQL_MAX_FORMATTING_RULES = 20
ACCOUNT_VIEW_SQL_MAX_FORMATTING_BYTECODE = 256
DOT_MATRIX_PRESET_SOURCES = ("usage_metrics", "product_usage")
DOT_MATRIX_REQUIRED_MAPPING = frozenset({"row", "column"})
DOT_MATRIX_MAPPING_KEYS = frozenset({"row", "column", "series", "value", "user", "rowLabel"})
ACCOUNT_VIEW_IDENTITY_PROPS = {
    "accountId",
    "account_id",
    "externalId",
    "external_id",
    "projectId",
    "project_id",
    "teamId",
    "team_id",
}
ACCOUNT_VIEW_NODE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_-]{0,127}$")
ACCOUNT_VIEW_NATIVE_PROPERTY_KEYS = {
    "website_domain",
    "billing_id",
    "slack_channel_id",
    "sfdc_id",
    "stripe_customer_id",
    "email_domains",
    "known_emails",
}
ACCOUNT_VIEW_MAX_PROPERTIES = 50


# Table functions such as numbers() and query tags such as <HogQLQuery /> can make every viewer of a saved
# tile run a large scan. Query tags also expand only at compile time, so validation never sees their SQL.
class AccountSqlQueryUnsupportedSourceFinder(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found = False

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        self.found = self.found or bool(node.table_args)
        super().visit_join_expr(node)

    def visit_hogqlx_tag(self, node: ast.HogQLXTag) -> None:
        self.found = True


class InvalidAccountViewContent(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


class AccountViewVersionConflict(Exception):
    pass


class AccountViewPermissionDenied(Exception):
    pass


class InvalidAccountViewSync(ValueError):
    pass


def get_account_identity_props(value: object) -> set[str]:
    if isinstance(value, dict):
        return ACCOUNT_VIEW_IDENTITY_PROPS.intersection(value) | set().union(
            *(get_account_identity_props(item) for item in value.values())
        )
    if isinstance(value, list):
        return set().union(*(get_account_identity_props(item) for item in value))
    return set()


def list_account_views(*, team_id: int, user_id: int) -> QuerySet[AccountView]:
    return (
        AccountView.objects.for_team(team_id)
        .filter(deleted_at__isnull=True)
        .filter(Q(created_by_id=user_id) | Q(visibility=AccountViewVisibility.TEAM))
        .select_related("source_template")
        .order_by("name", "created_at")
    )


def get_account_view(*, team_id: int, user_id: int, view_id: UUID) -> AccountView | None:
    return list_account_views(team_id=team_id, user_id=user_id).filter(id=view_id).first()


def validate_properties_widget_config(config: dict[str, Any]) -> list[str]:
    if set(config).difference({"properties"}):
        return ["Properties config has unsupported fields."]
    references = config.get("properties", [])
    if not isinstance(references, list) or len(references) > ACCOUNT_VIEW_MAX_PROPERTIES:
        return ["Properties config must contain a list of up to 50 properties."]
    seen: set[tuple[str, str]] = set()
    for reference in references:
        if not isinstance(reference, dict):
            return ["Properties config contains an invalid property reference."]
        kind = reference.get("kind")
        if kind == "account":
            native_key = reference.get("key")
            if (
                set(reference) != {"kind", "key"}
                or not isinstance(native_key, str)
                or native_key not in ACCOUNT_VIEW_NATIVE_PROPERTY_KEYS
            ):
                return ["Properties config contains an unsupported account property."]
            key = (kind, native_key)
        elif kind in ("custom_property", "relationship"):
            definition_id = reference.get("id")
            if set(reference) != {"kind", "id"} or not isinstance(definition_id, str):
                return ["Properties config contains an invalid definition reference."]
            try:
                definition_uuid = UUID(definition_id)
                if definition_id.lower() != str(definition_uuid) or (
                    definition_uuid.version not in range(1, 9) and definition_uuid.int not in (0, (1 << 128) - 1)
                ):
                    return ["Properties config definition IDs must use the standard UUID format."]
                key = (kind, str(definition_uuid))
            except ValueError:
                return ["Properties config definition IDs must be UUIDs."]
        else:
            return ["Properties config contains an unsupported property source."]
        if key in seen:
            return ["Properties config cannot contain duplicate properties."]
        seen.add(key)
    return []


def _dot_matrix_key_list_errors(keys: object, label: str) -> list[str]:
    if (
        not isinstance(keys, list)
        or len(keys) > 64
        or any(not isinstance(key, str) or not 1 <= len(key) <= 128 for key in keys)
    ):
        return [f"Dot matrix config must contain up to 64 {label} of 1 to 128 characters."]
    if len(set(keys)) != len(keys):
        return [f"Dot matrix config cannot contain duplicate {label}."]
    return []


def _dot_matrix_source_errors(source: object) -> list[str]:
    if source is None:
        return []
    if not isinstance(source, dict):
        return ["Dot matrix source must be an object."]
    kind = source.get("kind")
    if kind in DOT_MATRIX_PRESET_SOURCES:
        return [] if set(source) == {"kind"} else ["Dot matrix source has unsupported fields."]
    if kind != "hogql":
        return ["Dot matrix source has an unsupported kind."]
    if set(source) != {"kind", "query", "mapping"}:
        return ["A HogQL source needs a query and a mapping."]
    query = source["query"]
    if not isinstance(query, str) or not query.strip():
        return ["A HogQL source query cannot be empty."]
    mapping = source["mapping"]
    if (
        not isinstance(mapping, dict)
        or not DOT_MATRIX_REQUIRED_MAPPING.issubset(mapping)
        or not DOT_MATRIX_MAPPING_KEYS.issuperset(mapping)
        or any(not isinstance(column, str) or not 1 <= len(column) <= 128 for column in mapping.values())
    ):
        return [
            "A HogQL source mapping needs row and column names and may add series, value, user, and row label names."
        ]
    return []


def validate_dot_matrix_widget_config(config: dict[str, object]) -> list[str]:
    if set(config).difference({"dataset", "mode", "selectedSeries", "weeks", "metricIds", "source"}):
        return ["Dot matrix config has unsupported fields."]
    if "source" in config and (source_errors := _dot_matrix_source_errors(config["source"])):
        return source_errors
    if config.get("dataset", "people") not in ("product_activity", "people", "ci"):
        return ["Dot matrix config has an unsupported dataset."]
    if config.get("mode", "dots") not in ("dots", "count"):
        return ["Dot matrix config has an unsupported display."]
    weeks = config.get("weeks", 8)
    if isinstance(weeks, bool) or not isinstance(weeks, int) or not 4 <= weeks <= 26:
        return ["Dot matrix config weeks must be a whole number from 4 to 26."]
    return _dot_matrix_key_list_errors(config.get("selectedSeries", []), "series keys") or _dot_matrix_key_list_errors(
        config.get("metricIds", []), "metric IDs"
    )


@cache
def get_account_sql_formatting_bytecodes() -> dict[str, str]:
    from posthog.hogql.compiler.bytecode import (
        create_bytecode,  # noqa: PLC0415 -- load the compiler only for formatting validation
    )

    templates = {
        "equals": "return value == input",
        "not_equals": "return value != input",
        "greater_than": "return value > input",
        "greater_than_equal": "return value >= input",
        "less_than": "return value < input",
        "less_than_equal": "return value <= input",
        "is_null": "return value == null",
        "is_not_null": "return value != null",
    }
    return {
        template_id: json.dumps(create_bytecode(parse_program(program)).bytecode)
        for template_id, program in templates.items()
    }


def validate_sql_query_connection_config(config: Mapping[str, object]) -> list[str]:
    if "connectionId" not in config:
        return []
    connection_id = config["connectionId"]
    if isinstance(connection_id, str):
        try:
            if str(UUID(connection_id)) == connection_id.lower():
                return []
        except ValueError:
            pass
    return ["SQL connectionId must be a UUID string. Choose a connection again."]


def validate_sql_query_widget_config(config: dict[str, Any]) -> list[str]:
    if not set(config) <= {"query", "visualization", "connectionId"}:
        return [
            "SQL query config must contain only a query, an optional connection, and optional visualization settings."
        ]
    if connection_errors := validate_sql_query_connection_config(config):
        return connection_errors
    query = config.get("query")
    if not isinstance(query, str) or not query.strip():
        return ["SQL query config needs a query."]
    try:
        select = parse_select(query)
    except ExposedHogQLError:
        return ["Enter a valid SQL query."]
    from posthog.hogql.placeholders import find_placeholders  # noqa: PLC0415 -- keep the HogVM stdlib off startup

    placeholders = find_placeholders(select)
    # Placeholder expressions run at save time against an empty value and at view time against the real one,
    # so they could make the authorized query differ from the one viewers run.
    if (
        placeholders.has_filters
        or placeholders.placeholder_expressions
        or any(field != ["account_external_id"] for field in placeholders.placeholder_fields)
    ):
        return ["SQL account widgets only support the {account_external_id} placeholder."]
    if not placeholders.placeholder_fields:
        return ["SQL query must use {account_external_id} to filter results to the current account."]
    unsupported_sources = AccountSqlQueryUnsupportedSourceFinder()
    unsupported_sources.visit(select)
    if unsupported_sources.found:
        return ["SQL account widgets do not support table functions or query tags."]
    if "visualization" in config:
        from pydantic import ValidationError

        from posthog.schema import DataVisualizationNode

        visualization = config["visualization"]
        if not isinstance(visualization, dict) or not set(visualization) <= {
            "display",
            "chartSettings",
            "tableSettings",
        }:
            return ["SQL visualization settings are invalid."]
        try:
            node = DataVisualizationNode.model_validate(
                {"kind": "DataVisualizationNode", "source": {"kind": "HogQLQuery", "query": query}, **visualization}
            )
        except ValidationError:
            return ["SQL visualization settings are invalid."]
        rules = node.tableSettings.conditionalFormatting if node.tableSettings else None
        if rules:
            if len(rules) > ACCOUNT_VIEW_SQL_MAX_FORMATTING_RULES:
                return ["SQL tables support up to 20 conditional formatting rules. Remove extra rules."]
            if any(
                not 3 <= len(rule.bytecode) <= ACCOUNT_VIEW_SQL_MAX_FORMATTING_BYTECODE
                or rule.bytecode[:2] != ["_H", 1]
                or json.dumps(rule.bytecode) != get_account_sql_formatting_bytecodes().get(rule.templateId)
                for rule in rules
            ):
                return ["SQL conditional formatting bytecode is invalid. Recreate the formatting rule."]
    return []


ACCOUNT_VIEW_CONFIG_VALIDATORS: dict[str, Callable[[dict[str, Any]], list[str]]] = {
    "Properties": validate_properties_widget_config,
    "DotMatrix": validate_dot_matrix_widget_config,
    "SqlQuery": validate_sql_query_widget_config,
}


class AccountViewQueryAccess:
    def __init__(self, team: "Team", user: "User", can_query: bool) -> None:
        self.team = team
        self.user = user
        self.can_query = can_query
        self.deadline = monotonic() + ACCOUNT_VIEW_SQL_VALIDATION_SECONDS
        self.authorized_queries: set[tuple[str | None, str]] = set()
        self.connection_databases: dict[str, Database] = {}

    @cached_property
    def database(self) -> "Database":
        from posthog.hogql.database.database import Database  # noqa: PLC0415 -- load the catalog only for SQL writes

        self.check_deadline()
        database = Database.create_for(team=self.team, user=self.user, trigger="metadata")
        self.check_deadline()
        return database

    def check_deadline(self) -> None:
        if monotonic() >= self.deadline:
            raise InvalidAccountViewContent(["SQL validation took too long. Try fewer or simpler SQL widgets."])

    def get_connection_database(self, connection_id: str) -> "Database":
        from posthog.hogql.database.database import Database  # noqa: PLC0415 -- load the catalog only for SQL writes

        self.check_deadline()
        connection_id = str(UUID(connection_id))
        if connection_id not in self.connection_databases:
            database = Database.create_for(
                team=self.team,
                user=self.user,
                connection_id=connection_id,
                use_cached_sources=False,
                trigger="metadata",
            )
            self.check_deadline()
            self.connection_databases[connection_id] = database
        return self.connection_databases[connection_id]

    def authorize_query(self, query: str, connection_id: str | None = None) -> None:
        if not self.can_query:
            raise AccountViewPermissionDenied("Saving SQL widgets requires the query:read API scope.")
        self.check_deadline()
        query_key = (connection_id, query)
        if query_key in self.authorized_queries:
            return

        if connection_id is not None:
            from posthog.hogql.direct_connection import (  # noqa: PLC0415 -- keep direct-query imports off startup
                get_direct_connection_source_none_or_raise,
            )
            from posthog.hogql.direct_sql.capability import (  # noqa: PLC0415 -- keep drivers off startup
                direct_supports_hogql,
            )

            source = get_direct_connection_source_none_or_raise(
                self.team, connection_id, user=self.user, error_factory=AccountViewPermissionDenied
            )
            self.check_deadline()
            if source is None or not direct_supports_hogql(source):
                raise AccountViewPermissionDenied(
                    "SQL account widgets require a connection with HogQL support. Choose another connection."
                )
            self.check_deadline()

        from posthog.schema import HogLanguage, HogQLMetadata  # noqa: PLC0415 -- load query schemas only for SQL writes

        from posthog.hogql.metadata import (
            get_hogql_metadata,  # noqa: PLC0415 -- load the query engine only for SQL writes
        )

        database = self.get_connection_database(connection_id) if connection_id else self.database
        self.check_deadline()
        metadata = get_hogql_metadata(
            HogQLMetadata(
                language=HogLanguage.HOG_QL,
                query=query,
                globals={"account_external_id": ""},
                freshSources=True,
                connectionId=connection_id,
            ),
            team=self.team,
            user=self.user,
            database=database,
        )
        self.check_deadline()
        if not metadata.isValid:
            raise AccountViewPermissionDenied("The SQL query must be valid and accessible to the person saving it.")
        self.authorized_queries.add(query_key)


def authorize_sql_query_widget_config(config: dict[str, Any], access: AccountViewQueryAccess) -> None:
    access.authorize_query(config["query"], config.get("connectionId"))


ACCOUNT_VIEW_CONFIG_AUTHORIZERS: dict[str, Callable[[dict[str, Any], AccountViewQueryAccess], None]] = {
    "SqlQuery": authorize_sql_query_widget_config,
}


def authorize_account_view_content(
    content: dict[str, Any], *, engine: AccountViewEngine, team: "Team", user: "User", can_query: bool
) -> None:
    validated_content, _ = validate_account_view_content(content, engine=engine)
    access = AccountViewQueryAccess(team, user, can_query)
    if engine == AccountViewEngine.DASHBOARDS_V2:
        for query in _list_dashboard_hogql_queries(validated_content):
            access.authorize_query(query)
        return
    for component in notebook_content.parse_markdown_component_document(validated_content):
        config = component.props.get("config")
        if config is not None and (authorize_config := ACCOUNT_VIEW_CONFIG_AUTHORIZERS.get(component.tag_name)):
            authorize_config(config, access)


# A chart target is `{"language": "hogql", "query": "<text>"}`, and a `/query` node can nest a `HogQLQuery` node.
def _list_dashboard_hogql_queries(value: object) -> list[str]:
    if isinstance(value, dict):
        query = value.get("query")
        own = (
            [query]
            if isinstance(query, str) and (value.get("language") == "hogql" or value.get("kind") == "HogQLQuery")
            else []
        )
        return own + [nested for item in value.values() for nested in _list_dashboard_hogql_queries(item)]
    if isinstance(value, list):
        return [nested for item in value for nested in _list_dashboard_hogql_queries(item)]
    return []


def _list_dashboard_tile_titles(tiles: list[Any], shared_panels: dict[str, Any]) -> list[str]:
    titles: list[str] = []
    for tile in tiles:
        panel = tile.get("panel") if isinstance(tile, dict) else None
        if not isinstance(panel, dict):
            continue
        title = panel.get("title")
        shared_panel = shared_panels.get(panel["ref"]) if isinstance(panel.get("ref"), str) else None
        if title is None and isinstance(shared_panel, dict):
            title = shared_panel.get("title")
        if isinstance(title, str) and title.strip():
            titles.append(title.strip())
        if isinstance(panel.get("tiles"), list):
            titles.extend(_list_dashboard_tile_titles(panel["tiles"], shared_panels))
    return titles


def validate_dashboard_view_content(content: object) -> tuple[dict[str, Any], str]:
    if not isinstance(content, dict):
        raise InvalidAccountViewContent(["A dashboards v2 view must be a JSON object."])
    # Runs first because it bounds the nesting depth that the recursive checks below walk.
    try:
        board: dict[str, Any] = dashboards_api.prepare_board_spec(content)
    except BoardSpecInvalid as error:
        raise InvalidAccountViewContent([str(error)]) from error

    tabs = board.get("tabs")
    if not isinstance(tabs, list) or not tabs:
        raise InvalidAccountViewContent(["A dashboards v2 view needs at least one tab."])
    errors = [
        f"Tab {index} needs a string id, a string title, and either a list of tiles or a link."
        for index, tab in enumerate(tabs, start=1)
        if not isinstance(tab, dict)
        or not isinstance(tab.get("id"), str)
        or not isinstance(tab.get("title"), str)
        or not (isinstance(tab.get("tiles"), list) or isinstance(tab.get("href"), str))
    ]
    if identity_props := get_account_identity_props(board):
        errors.append(f"A dashboards v2 view cannot set account identity: {', '.join(sorted(identity_props))}.")
    if errors:
        raise InvalidAccountViewContent(errors)

    shared_panels = board["panels"] if isinstance(board.get("panels"), dict) else {}
    labels: list[str] = []
    for tab in tabs:
        if tab["title"].strip():
            labels.append(tab["title"].strip())
        labels.extend(_list_dashboard_tile_titles(tab.get("tiles", []), shared_panels))
    return board, "\n".join(labels)


def validate_account_view_content(
    content: dict[str, Any], *, engine: AccountViewEngine = AccountViewEngine.MARKDOWN
) -> tuple[dict[str, Any], str]:
    if engine == AccountViewEngine.DASHBOARDS_V2:
        return validate_dashboard_view_content(content)
    try:
        components = notebook_content.parse_markdown_component_document(content)
    except NotebookMarkdownContentInvalid as error:
        raise InvalidAccountViewContent([str(error)]) from error

    if not components:
        raise InvalidAccountViewContent(["Add at least one component."])
    if len(components) > ACCOUNT_VIEW_MAX_COMPONENTS:
        raise InvalidAccountViewContent([f"Account views support up to {ACCOUNT_VIEW_MAX_COMPONENTS} components."])
    component_counts = Counter(component.tag_name for component in components)
    for tag_name, limit in ACCOUNT_VIEW_COMPONENT_LIMITS.items():
        if component_counts[tag_name] > limit:
            raise InvalidAccountViewContent(
                [f"Account views support up to {limit} {ACCOUNT_VIEW_COMPONENT_LABELS[tag_name]} components."]
            )

    errors: list[str] = []
    node_ids: set[str] = set()
    labels: list[str] = []
    for index, component in enumerate(components, start=1):
        label = ACCOUNT_VIEW_COMPONENT_LABELS.get(component.tag_name)
        if label is None:
            errors.append(f"Component {index} uses unknown type {component.tag_name}.")
            continue
        title = component.props.get("title")
        if title is None:
            labels.append(label)
        elif not isinstance(title, str) or not title.strip() or len(title) > ACCOUNT_VIEW_COMPONENT_TITLE_MAX_LENGTH:
            errors.append(f"Component {index} title must be a non-empty string up to 400 characters.")
        else:
            labels.append(title.strip())

        identity_props = ACCOUNT_VIEW_IDENTITY_PROPS.intersection(component.props)
        if identity_props:
            errors.append(f"Component {index} cannot set account identity.")

        unknown_props = set(component.props).difference(ACCOUNT_VIEW_ALLOWED_PROPS)
        if unknown_props:
            errors.append(f"Component {index} has unsupported properties: {', '.join(sorted(unknown_props))}.")

        node_id = component.props.get("nodeId")
        if not isinstance(node_id, str) or not ACCOUNT_VIEW_NODE_ID.fullmatch(node_id):
            errors.append(f"Component {index} needs a valid nodeId.")
        elif node_id in node_ids:
            errors.append(f"Component {index} duplicates nodeId {node_id}.")
        else:
            node_ids.add(node_id)

        span = component.props.get("span", 12)
        if isinstance(span, bool) or not isinstance(span, int) or not 1 <= span <= 12:
            errors.append(f"Component {index} span must be an integer from 1 to 12.")

        config = component.props.get("config")
        if config is not None:
            if not isinstance(config, dict):
                errors.append(f"Component {index} config must be an object.")
            elif identity_props := get_account_identity_props(config):
                errors.append(
                    f"Component {index} config cannot set account identity: {', '.join(sorted(identity_props))}."
                )
            elif len(json.dumps(config, separators=(",", ":")).encode()) > ACCOUNT_VIEW_CONFIG_MAX_BYTES:
                errors.append(f"Component {index} config is too large.")
            elif validate_config := ACCOUNT_VIEW_CONFIG_VALIDATORS.get(component.tag_name):
                errors.extend(f"Component {index}: {error}" for error in validate_config(config))

    if errors:
        raise InvalidAccountViewContent(errors)

    return content, "\n".join(labels)


@transaction.atomic
def create_account_view(
    *,
    team_id: int,
    user_id: int,
    name: str,
    engine: AccountViewEngine,
    content: dict[str, Any],
    source_template_id: UUID | None = None,
) -> AccountView:
    validated_content, text_content = validate_account_view_content(content, engine=engine)
    return AccountView.objects.for_team(team_id).create(
        team_id=team_id,
        name=name,
        visibility=AccountViewVisibility.PRIVATE,
        engine=engine,
        content=validated_content,
        text_content=text_content,
        source_template_id=source_template_id,
        synced_with_template=source_template_id is not None,
        created_by_id=user_id,
        last_modified_by_id=user_id,
    )


def get_account_view_content(view: AccountView) -> dict[str, Any]:
    if view.synced_with_template and view.source_template is not None:
        return view.source_template.content
    return view.content


@transaction.atomic
def update_account_view(
    *,
    team_id: int,
    user_id: int,
    view_id: UUID,
    expected_version: int,
    can_edit_team_views: bool,
    is_project_admin: bool,
    name: str | None = None,
    content: dict[str, Any] | None = None,
    visibility: str | None = None,
    synced_with_template: bool | None = None,
) -> AccountView | None:
    view = (
        AccountView.objects.for_team(team_id)
        .select_related("source_template")
        .select_for_update(of=("self",))
        .filter(id=view_id, deleted_at__isnull=True)
        .filter(Q(created_by_id=user_id) | Q(visibility=AccountViewVisibility.TEAM))
        .first()
    )
    if view is None:
        return None
    if view.version != expected_version:
        raise AccountViewVersionConflict("This view changed since you opened it.")
    if view.visibility == AccountViewVisibility.PRIVATE and view.created_by_id != user_id:
        raise AccountViewPermissionDenied("Only the creator can edit this personal view.")
    if synced_with_template == view.synced_with_template:
        synced_with_template = None
    if (
        view.visibility == AccountViewVisibility.TEAM
        and (name is not None or content is not None or synced_with_template is not None)
        and not can_edit_team_views
    ):
        raise AccountViewPermissionDenied("You need editor access to change this team view.")
    if (
        visibility is not None
        and visibility != view.visibility
        and view.created_by_id != user_id
        and not is_project_admin
    ):
        raise AccountViewPermissionDenied("Only the creator or a project admin can change visibility.")
    if synced_with_template is True and content is not None:
        raise InvalidAccountViewSync("Omit content when syncing a view with its template.")
    if synced_with_template is True and view.source_template is None:
        raise InvalidAccountViewSync("This view has no template to sync with.")
    if content is not None and view.synced_with_template and synced_with_template is None:
        raise InvalidAccountViewSync(
            "This view is synced with its template. Send synced_with_template: false with the content to stop syncing."
        )
    if (
        name is None
        and content is None
        and synced_with_template is None
        and (visibility is None or visibility == view.visibility)
    ):
        return view

    update_fields = ["last_modified_by", "version", "updated_at"]
    if name is not None:
        view.name = name
        update_fields.append("name")
    if synced_with_template is not None:
        if content is None and view.source_template is not None:
            # A detached view keeps what it showed, and a re-synced view gets labels that match what it shows.
            view.content, view.text_content = validate_account_view_content(
                view.source_template.content, engine=AccountViewEngine(view.engine)
            )
            update_fields.extend(["content", "text_content"])
        view.synced_with_template = synced_with_template
        update_fields.append("synced_with_template")
    if content is not None:
        view.content, view.text_content = validate_account_view_content(content, engine=AccountViewEngine(view.engine))
        update_fields.extend(["content", "text_content"])
    if visibility is not None and visibility != view.visibility:
        view.visibility = AccountViewVisibility(visibility)
        update_fields.append("visibility")
        if view.visibility == AccountViewVisibility.PRIVATE and view.created_by_id != user_id:
            view.created_by_id = user_id
            update_fields.append("created_by")

    view.last_modified_by_id = user_id
    view.version += 1
    view.save(update_fields=update_fields)
    return view


@transaction.atomic
def delete_account_view(
    *, team_id: int, user_id: int, view_id: UUID, expected_version: int, is_project_admin: bool
) -> bool:
    view = (
        AccountView.objects.for_team(team_id)
        .select_for_update()
        .filter(id=view_id, deleted_at__isnull=True)
        .filter(Q(created_by_id=user_id) | Q(visibility=AccountViewVisibility.TEAM))
        .first()
    )
    if view is None:
        return False
    if view.version != expected_version:
        raise AccountViewVersionConflict("This view changed since you opened it.")
    if view.created_by_id != user_id and not is_project_admin:
        raise AccountViewPermissionDenied("Only the creator or a project admin can delete this view.")

    view.deleted_at = timezone.now()
    view.last_modified_by_id = user_id
    view.version += 1
    view.save(update_fields=["deleted_at", "last_modified_by", "version", "updated_at"])
    return True
