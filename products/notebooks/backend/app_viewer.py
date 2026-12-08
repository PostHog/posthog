from uuid import UUID

from rest_framework.exceptions import NotFound, ValidationError

from posthog.hogql.errors import ExposedHogQLError

from posthog.exceptions import Conflict

from products.notebooks.backend.app_draft import draft_release_from_notebook
from products.notebooks.backend.app_release_results import app_result_node_ids
from products.notebooks.backend.app_releases import read_release, unsupported_viewer_cells
from products.notebooks.backend.app_widget_sources import (
    ApprovedWidgetSource,
    approved_widget_sources,
    widget_source_slots,
)
from products.notebooks.backend.app_widgets import app_widget_node_ids
from products.notebooks.backend.facade.contracts import AppRelease, AppViewerQuery
from products.notebooks.backend.markdown_conversion import build_markdown_notebook_content
from products.notebooks.backend.sql_v2_references import SQLV2ReferenceError, resolve_sql_v2_references
from products.notebooks.backend.sql_v2_serializers import NotebookVariableSerializer
from products.notebooks.backend.sql_v2_state import (
    NotebookCellState,
    build_dependency_edges,
    extract_cells,
    get_dataframe_owners,
)
from products.notebooks.backend.sql_v2_variables import (
    NotebookVariable,
    NotebookVariableError,
    NotebookVariableValue,
    build_notebook_variables,
    notebook_date_range_is_reversed,
    substitute_hogql_variables,
)


def plan_viewer_queries(
    team_id: int, notebook_id: UUID, revision: int, inputs: dict[str, NotebookVariableValue]
) -> list[AppViewerQuery]:
    release = read_release(team_id, notebook_id)
    if release is None:
        raise NotFound()
    if release.revision != revision:
        raise Conflict("A new version of this app is available. Reload the app and try again.")
    return _plan_layout_queries(team_id, notebook_id, release, inputs)


def plan_draft_queries(
    team_id: int, notebook_id: UUID, revision: int, layout: dict[str, object], inputs: dict[str, NotebookVariableValue]
) -> list[AppViewerQuery]:
    from products.notebooks.backend.markdown_collab import get_markdown_notebook_markdown
    from products.notebooks.backend.models import Notebook

    notebook = Notebook.objects.get(team_id=team_id, pk=notebook_id)
    draft = draft_release_from_notebook(notebook, revision, layout, get_markdown_notebook_markdown(notebook.content))
    return _plan_layout_queries(team_id, notebook_id, draft, inputs)


def _plan_layout_queries(
    team_id: int, notebook_id: UUID, release: AppRelease, inputs: dict[str, NotebookVariableValue]
) -> list[AppViewerQuery]:
    visible = {
        block["node_id"]
        for block in release.layout["blocks"]
        if block["kind"] in ("cell", "widget") and block.get("display") != "source"
    }
    canvas = next((block for block in release.layout["blocks"] if "canvas_exports" in block), None)
    exports = {item["slot"]: item["source_node_id"] for item in canvas["canvas_exports"]} if canvas else None
    versions = {
        block["node_id"]: block["widget_version_id"]
        for block in release.layout["blocks"]
        if block.get("widget_version_id")
    }
    slots = widget_source_slots(
        team_id,
        notebook_id,
        release.markdown,
        visible,
        canvas_exports=exports,
        app_widgets=app_widget_node_ids(release.layout),
        versions=versions,
    )
    approved = approved_widget_sources(team_id, notebook_id, release.markdown, slots)
    return resolve_viewer_queries(release, inputs, approved)


def resolve_viewer_queries(
    release: AppRelease,
    inputs: dict[str, NotebookVariableValue],
    widget_sources: dict[str, ApprovedWidgetSource] | None = None,
) -> list[AppViewerQuery]:
    defaults = build_notebook_variables(release.variables)
    variables = viewer_variables(release, inputs)
    displayed = app_result_node_ids(release.layout)
    cells = extract_cells(build_markdown_notebook_content(release.markdown))
    build_dependency_edges(cells)
    by_id = {cell.node_id: cell for cell in cells}
    owners = get_dataframe_owners(cells)
    approved = widget_sources or {}
    visible = displayed.copy()
    displayed.update(approved)
    displayed = (displayed & by_id.keys()) - unsupported_viewer_cells(by_id)
    required = set(displayed)
    pending = list(displayed)
    while pending:
        for upstream in by_id[pending.pop()].depends_on:
            if upstream not in required:
                required.add(upstream)
                pending.append(upstream)
    try:
        queries = _bound_queries(by_id, required, displayed, owners, variables)
        published = queries if variables == defaults else _bound_queries(by_id, required, displayed, owners, defaults)
    except (NotebookVariableError, ExposedHogQLError, SQLV2ReferenceError) as error:
        raise ValidationError("Could not prepare the published SQL for these inputs.") from error
    slots = {node_id: source.slots for node_id, source in approved.items() if source.query == published.get(node_id)}
    return [
        AppViewerQuery(
            node_id=node_id,
            query=query,
            matches_defaults=published.get(node_id) == query,
            widget_slots=slots.get(node_id, []),
        )
        for node_id, query in queries.items()
        if node_id in visible or node_id in slots
    ]


def viewer_variables(release: AppRelease, inputs: dict[str, NotebookVariableValue]) -> list[NotebookVariable]:
    controls = [block for block in release.layout["blocks"] if block["kind"] == "input"]
    allowed = {block["variable"] for block in controls}
    allowed.update(
        column for block in controls if block.get("input_kind") == "table" for column in block.get("table_columns", [])
    )
    ranges = [block for block in controls if block.get("input_kind") == "date_range"]
    allowed.update(block["end_variable"] for block in ranges if block.get("end_variable"))
    if inputs.keys() - allowed:
        raise ValidationError("Choose a published app input.")
    overrides = NotebookVariableSerializer(
        data=[{**var, "value": inputs[var["name"]]} for var in release.variables if var["name"] in inputs], many=True
    )
    overrides.is_valid(raise_exception=True)
    by_name = {var["name"]: var for var in overrides.validated_data}
    variables = build_notebook_variables([by_name.get(var["name"], var) for var in release.variables])
    dates = {var.name: var.value for var in variables}
    for block in ranges:
        start_date, end_date = dates.get(block["variable"]), dates.get(block.get("end_variable", ""))
        if notebook_date_range_is_reversed(start_date, end_date):
            raise ValidationError("Choose an end date on or after the start date.")
    return variables


def _bound_queries(
    by_id: dict[str, NotebookCellState],
    required: set[str],
    displayed: set[str],
    owners: dict[str, str],
    variables: list[NotebookVariable],
) -> dict[str, str]:
    definitions = {node_id: substitute_hogql_variables(by_id[node_id].code, variables) for node_id in required}
    return {
        node_id: resolve_sql_v2_references(
            definitions[node_id], {name: definitions.get(owner) for name, owner in owners.items() if owner != node_id}
        )
        for node_id in by_id
        if node_id in displayed
    }
