from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.models import Team

from products.notebooks.backend.app_releases import review_sources
from products.notebooks.backend.facade.contracts import AppBlockSource, AppCanvasExport, AppWidgetSlot
from products.notebooks.backend.markdown_conversion import build_markdown_notebook_content
from products.notebooks.backend.models import (
    GeneratedWidget,
    GeneratedWidgetVersion,
    Notebook,
    NotebookAppRelease,
    NotebookNodeRun,
    NotebookRun,
    NotebookWidgetInstance,
)
from products.notebooks.backend.presentation.app_serializers import (
    NotebookAppBlockSerializer,
    NotebookAppLayoutSerializer,
    NotebookAppSelectionSerializer,
)
from products.notebooks.backend.presentation.views.notebook import NotebookSerializer
from products.notebooks.backend.sql_v2_state import NotebookCellState

LAYOUT = {
    "tabs": [{"id": "overview", "title": "Overview"}],
    "blocks": [{"id": "intro", "kind": "text", "tab_id": "overview", "text": "## Results"}],
}


def test_chart_appearance_rejects_duplicate_ids() -> None:
    setting = {
        "id": "weekly",
        "title": "Weekly activity",
        "color": "blue",
        "number_format": "compact",
        "show_legend": True,
    }
    serializer = NotebookAppLayoutSerializer(data={**LAYOUT, "chart_settings": [setting, setting]})
    assert not serializer.is_valid()
    assert "unique" in str(serializer.errors["chart_settings"])


def test_selection_compiler_limit_returns_a_condition_error() -> None:
    serializer = NotebookAppSelectionSerializer(data={"column": "count", "variable": "count", "condition": "value > 0"})
    with patch("posthog.hogql.compiler.bytecode.to_bytecode", side_effect=RecursionError):
        assert not serializer.is_valid()
    assert "simpler expression" in serializer.errors["condition"][0]


@pytest.mark.parametrize(
    "layout",
    [
        {"title": "Missing tabs and blocks"},
        {"tabs": [], "blocks": []},
        {"tabs": [{"id": "same", "title": "A"}, {"id": "same", "title": "B"}], "blocks": []},
        {**LAYOUT, "blocks": [{"id": "missing", "kind": "cell", "tab_id": "overview"}]},
        {**LAYOUT, "blocks": [{"id": "orphan", "kind": "text", "tab_id": "absent"}]},
        {**LAYOUT, "blocks": [{"id": "wide", "kind": "text", "tab_id": "overview", "width": 13}]},
        {**LAYOUT, "blocks": [{"id": "short", "kind": "text", "tab_id": "overview", "height": 119}]},
        {
            **LAYOUT,
            "blocks": [
                {"id": "slider", "kind": "input", "tab_id": "overview", "variable": "limit", "min": 10, "max": 5}
            ],
        },
        {**LAYOUT, "blocks": LAYOUT["blocks"] * 2},
    ],
)
def test_partial_notebook_update_requires_a_complete_valid_app_layout(layout: dict[str, Any]) -> None:
    serializer = NotebookSerializer(data={"app_draft": layout}, partial=True)
    assert not serializer.is_valid()
    assert "app_draft" in serializer.errors


@pytest.mark.parametrize(
    ("condition", "variable", "tab", "valid"),
    [
        ("value > 0", "account", "overview", True),
        ("value >", "account", "", False),
        ("", "unpublished", "", False),
        ("", "account", "removed", False),
    ],
)
def test_app_selection_compiles_conditions_and_resolves_targets(
    condition: str, variable: str, tab: str, valid: bool
) -> None:
    layout = NotebookAppLayoutSerializer(
        data={
            "tabs": LAYOUT["tabs"],
            "blocks": [
                {"id": "account", "kind": "input", "tab_id": "overview", "variable": "account"},
                {
                    "id": "table",
                    "kind": "cell",
                    "tab_id": "overview",
                    "node_id": "rows",
                    "selection": {
                        "column": "id",
                        "variable": variable,
                        "tab_id": tab,
                        "condition": condition,
                        "condition_bytecode": ["provided"],
                    },
                },
            ],
        }
    )
    assert layout.is_valid() is valid
    if valid:
        assert layout.validated_data["blocks"][1]["selection"]["condition_bytecode"][0] == "_H"


def test_canvas_can_be_started_without_a_widget_but_requires_one_to_publish() -> None:
    data = {"presentation": "canvas", "tabs": LAYOUT["tabs"], "blocks": []}
    draft = NotebookAppLayoutSerializer(data=data)
    assert draft.is_valid(), draft.errors
    assert draft.validated_data["presentation"] == "canvas"
    assert review_sources(Notebook(), "", [], canvas=True).problems == [
        "Choose a widget for the canvas before publishing."
    ]
    assert not NotebookAppLayoutSerializer(data={**LAYOUT, "presentation": "canvas"}).is_valid()
    assert NotebookAppLayoutSerializer(data={**LAYOUT, "presentation": "grid"}).is_valid()


def test_option_column_preserves_sql_identifier_whitespace() -> None:
    block = NotebookAppBlockSerializer(
        data={
            "id": "options",
            "kind": "input",
            "tab_id": "overview",
            "variable": "region",
            "input_kind": "query_select",
            "node_id": "regions",
            "option_column": " region ",
        }
    )
    assert block.is_valid(), block.errors
    assert block.validated_data["option_column"] == " region "


@pytest.mark.parametrize(
    ("presentation", "upstream", "blocked"),
    [
        ("query_select", "python", True),
        ("canvas", "python", True),
        ("canvas", "external", True),
        ("canvas", "raw_sql", True),
        ("canvas", "native", False),
        ("grid", "python", False),
    ],
)
def test_publish_review_checks_native_ancestors_for_live_sources(
    presentation: str, upstream: str, blocked: bool
) -> None:
    notebook = Notebook(variables=[{"name": "region", "type": "string", "value": ""}])
    source = (
        AppBlockSource(
            id="regions",
            kind="input",
            input_kind="query_select",
            variable="region",
            node_id="regions",
            option_column="region",
        )
        if presentation == "query_select"
        else AppBlockSource(
            id="canvas",
            kind="cell",
            display="output",
            node_id="widget",
            canvas_exports=[AppCanvasExport(slot="regions", source_node_id="regions")]
            if presentation == "canvas"
            else None,
        )
    )
    finished = datetime(2026, 1, 15, tzinfo=UTC)
    markdown = (
        '<SQLV2 nodeId="regions" code="select * from joined" runId="run-1" result={{"columns":["region"]}} />'
        '\n\n<Widget nodeId="widget" />'
    )
    with (
        patch(
            "products.notebooks.backend.app_releases.widget_source_slots",
            return_value={"regions": [AppWidgetSlot(node_id="widget", version_id=uuid4(), slot="regions")]},
        ),
        patch(
            "products.notebooks.backend.widgets.get_widget_status",
            return_value=SimpleNamespace(lifecycle_status="ready", input_contract=[], input_bindings={}),
        ),
        patch(
            "products.notebooks.backend.app_releases.release_cell_states",
            return_value={
                "upstream": NotebookCellState(
                    node_id="upstream",
                    cell_type="python" if upstream == "python" else "sql",
                    connection_id="warehouse" if upstream == "external" else None,
                    send_raw_query=upstream == "raw_sql",
                    dependents=["joined", "off-canvas"],
                ),
                "joined": NotebookCellState(node_id="joined", cell_type="sql", dependents=["regions"]),
                "regions": NotebookCellState(
                    node_id="regions",
                    cell_type="sql",
                    status="done",
                    last_run={"run_id": "run-1", "finished_at": finished},
                ),
            },
        ),
    ):
        review = review_sources(notebook, markdown, [source], canvas=presentation == "canvas")
    assert review.problems == (
        ["regions: choose a native SQL cell that only depends on native SQL."] if blocked else []
    )
    assert review.results_as_of == (None if blocked else finished)


@pytest.mark.parametrize(
    ("source_tag", "column", "problem"),
    [
        ("SQLV2", "region", None),
        ("SQLV2", "removed_column", "options: choose a result column from a native SQL cell."),
        ("PythonV2", "region", "options: choose a native SQL cell for dropdown options."),
    ],
)
def test_publish_review_checks_dropdown_column_against_the_saved_result(
    source_tag: str, column: str, problem: str | None
) -> None:
    notebook = Notebook(variables=[{"name": "region", "type": "string", "value": ""}])
    source = AppBlockSource(
        id="options",
        kind="input",
        input_kind="query_select",
        variable="region",
        node_id="regions",
        option_column=column,
    )
    finished = datetime(2026, 1, 15, tzinfo=UTC)
    cell = NotebookCellState(
        node_id="regions", cell_type="sql", status="done", last_run={"run_id": "run-1", "finished_at": finished}
    )
    markdown = (
        f'<{source_tag} nodeId="regions" runId="run-1" result={{{{"columns":["region"],"first_page":[["West"]]}}}} />'
    )
    with patch("products.notebooks.backend.app_releases.release_cell_states", return_value={"regions": cell}):
        review = review_sources(notebook, markdown, [source])
    assert review.problems == ([problem] if problem else [])
    assert review.results_as_of == (None if problem else finished)


class TestNotebookAppLayout(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.app_flag = self.enterContext(
            patch(
                "posthog.ph_client.posthoganalytics.get_feature_flag",
                return_value=True,
            )
        )

    @parameterized.expand(
        [
            ("create_draft", "post", {"app_draft": LAYOUT}),
            ("create_published", "post", {"app_published": LAYOUT}),
            ("update_draft", "patch", {"app_draft": LAYOUT}),
            ("publish", "patch", {"app_published": LAYOUT}),
            ("unpublish", "patch", {"app_published": None}),
            ("revision", "patch", {"app_revision": 1}),
        ]
    )
    def test_disabled_flag_blocks_app_writes(self, _name: str, method: str, payload: dict[str, Any]) -> None:
        self.app_flag.return_value = False
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, app_draft=LAYOUT, app_published=LAYOUT)
        url = f"/api/projects/{self.team.id}/notebooks/"
        if method == "patch":
            url += f"{notebook.short_id}/"
        before = Notebook.objects.filter(team=self.team).count()
        response = getattr(self.client, method)(url, payload, format="json")
        assert response.status_code == 403, response.json()
        assert Notebook.objects.filter(team=self.team).count() == before
        notebook.refresh_from_db()
        assert notebook.app_draft == LAYOUT
        assert notebook.app_published == LAYOUT
        assert notebook.app_revision == 0

    @parameterized.expand([(False,), (None,)])
    def test_disabled_or_unknown_flag_hides_layouts_but_allows_notebook_edits(self, enabled: bool | None) -> None:
        self.app_flag.return_value = enabled
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, app_draft=LAYOUT, app_published=LAYOUT)
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/"
        response = self.client.get(url)
        assert response.status_code == 200
        assert not {"app_draft", "app_published", "app_revision"}.intersection(response.json())
        response = self.client.patch(url, {"title": "Updated notebook"}, format="json")
        assert response.status_code == 200, response.json()
        assert response.json()["title"] == "Updated notebook"
        assert not {"app_draft", "app_published", "app_revision"}.intersection(response.json())
        response = self.client.patch(url, {"app_revision": 0, "app_draft": LAYOUT}, format="json")
        assert response.status_code == 403

    @parameterized.expand([(None, 200), ("US", 403)])
    def test_persisted_app_builder_flag_applies_only_outside_cloud(self, deployment: str | None, expected: int) -> None:
        self.app_flag.return_value = None
        notebook = Notebook.objects.create(team=self.team, created_by=self.user)
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/"
        with self.settings(CLOUD_DEPLOYMENT=deployment, PERSISTED_FEATURE_FLAGS=["notebook-app-builder"]):
            response = self.client.patch(url, {"app_revision": 0, "app_draft": LAYOUT}, format="json")
            assert response.status_code == expected, response.json()
            response = self.client.get(url)
            assert response.status_code == 200
            assert ("app_draft" in response.json()) == (expected == 200)

    def test_app_reads_and_writes_resolve_a_remotely_targeted_project(self) -> None:
        remote_checks: list[tuple[str, str]] = []

        def evaluate_flag(
            key: str,
            distinct_id: str,
            *,
            groups: dict[str, str] | None = None,
            only_evaluate_locally: bool = False,
            **kwargs: Any,
        ) -> bool | None:
            if key != "notebook-app-builder":
                return True
            if only_evaluate_locally:
                return None
            assert groups is not None
            remote_checks.append((distinct_id, groups["project"]))
            return distinct_id == self.user.distinct_id and groups["project"] == str(self.team.uuid)

        self.app_flag.side_effect = evaluate_flag
        notebook = Notebook.objects.create(team=self.team, created_by=self.user)
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/"
        response = self.client.get(url)
        assert response.status_code == 200
        assert response.json()["app_revision"] == 0
        response = self.client.patch(url, {"app_revision": 0, "app_draft": LAYOUT}, format="json")
        assert response.status_code == 200, response.json()
        assert response.json()["app_revision"] == 1

        other_team = Team.objects.create(organization=self.organization, name="Other project")
        other_notebook = Notebook.objects.create(team=other_team, created_by=self.user)
        response = self.client.patch(
            f"/api/projects/{other_team.id}/notebooks/{other_notebook.short_id}/",
            {"app_revision": 0, "app_draft": LAYOUT},
            format="json",
        )
        assert response.status_code == 403, response.json()

        other_user = self.create_user_with_organization(self.organization)
        self.client.force_login(other_user)
        response = self.client.get(url)
        assert response.status_code == 200, response.json()
        assert "app_draft" not in response.json()
        assert remote_checks == [
            (self.user.distinct_id, str(self.team.uuid)),
            (self.user.distinct_id, str(other_team.uuid)),
            (other_user.distinct_id, str(self.team.uuid)),
        ]

    def test_draft_and_published_layouts_are_separate_and_reject_stale_writes(self) -> None:
        notebook = Notebook.objects.create(team=self.team, title="App notebook", created_by=self.user)
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/"
        appearance = {
            "id": "weekly",
            "title": "Weekly activity",
            "color": "blue",
            "number_format": "compact",
            "show_legend": True,
        }
        layout = {**LAYOUT, "chart_settings": [appearance]}
        response = self.client.patch(
            url, {"app_revision": 0, "app_draft": layout, "app_published": layout}, format="json"
        )
        assert response.status_code == 200, response.json()
        assert response.json()["app_revision"] == 1
        assert response.json()["version"] == 0
        assert response.json()["app_published"]["chart_settings"] == [appearance]

        response = self.client.patch(
            url,
            {
                "app_revision": 1,
                "app_draft": {**layout, "title": "Draft title", "chart_settings": [{**appearance, "color": "green"}]},
            },
            format="json",
        )
        assert response.status_code == 200, response.json()
        assert response.json()["app_draft"]["title"] == "Draft title"
        assert response.json()["app_published"]["title"] == ""
        assert response.json()["app_draft"]["chart_settings"][0]["color"] == "green"
        assert response.json()["app_published"]["chart_settings"] == [appearance]

        response = self.client.patch(url, {"app_revision": 1, "app_published": None}, format="json")
        assert response.status_code == 409
        notebook.refresh_from_db()
        assert notebook.app_published is not None
        assert notebook.app_revision == 2

        response = self.client.patch(url, {"app_revision": 2, "app_published": None}, format="json")
        assert response.status_code == 200, response.json()
        notebook.refresh_from_db()
        assert notebook.app_published is None
        assert notebook.app_draft["title"] == "Draft title"

    def test_table_input_requires_distinct_list_variables_before_publication(self) -> None:
        variables = [
            {"name": "regions", "type": "list", "value": ["North"]},
            {"name": "labels", "type": "string", "value": "First"},
        ]
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, variables=variables)
        url = f"/api/projects/{self.team.pk}/notebooks/{notebook.short_id}/"
        table = {
            "id": "inputs",
            "kind": "input",
            "input_kind": "table",
            "tab_id": "overview",
            "variable": "regions",
            "table_columns": ["labels"],
        }
        duplicate = {**LAYOUT, "blocks": [{**table, "table_columns": ["regions"]}]}
        rejected = self.client.patch(url, {"app_revision": 0, "app_draft": duplicate}, format="json")
        assert rejected.status_code == 400
        assert "Choose distinct list variables" in str(rejected.json())

        layout = {**LAYOUT, "blocks": [table]}
        preview = self.client.post(url + "app_preview/", layout, format="json")
        assert preview.json()["problems"] == ["inputs: bind each table column to a list variable."]
        notebook.variables = [variables[0], {"name": "labels", "type": "list", "value": ["First"]}]
        notebook.save(update_fields=["variables"])
        assert self.client.post(url + "app_preview/", layout, format="json").json()["problems"] == []
        published = self.client.patch(url, {"app_revision": 0, "app_published": layout}, format="json")
        assert published.status_code == 200, published.json()
        assert self.client.get(url + "app_release/").json()["layout"]["blocks"][0]["table_columns"] == ["labels"]

    def test_release_pins_defaults_and_restores_without_overwriting_the_draft(self) -> None:
        variables = [{"name": "region", "type": "string", "value": "Europe"}]
        notebook = Notebook.objects.create(
            team=self.team, created_by=self.user, title="First title", variables=variables
        )
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/"
        release_url = url + "app_release/"
        sized = {**LAYOUT, "blocks": [{**LAYOUT["blocks"][0], "width": 5, "height": 240}]}
        first = self.client.patch(url, {"app_revision": 0, "app_published": sized}, format="json")
        assert first.status_code == 200, first.json()
        changes = {
            "title": "Second title",
            "variables": [],
            "app_revision": 1,
            "app_draft": {**LAYOUT, "title": "Draft"},
        }
        assert self.client.patch(url, changes, format="json").status_code == 200
        release = self.client.get(release_url).json()
        assert release["title"] == "First title"
        assert release["layout"]["blocks"][0]["height"] == 240
        assert release["layout"]["blocks"][0]["width"] == 5
        assert release["variables"] == variables
        assert not release["has_previous"]

        invalid = {**LAYOUT, "blocks": [{"id": "gone", "kind": "cell", "tab_id": "overview", "node_id": "absent"}]}
        assert self.client.patch(url, {"app_revision": 2, "app_published": invalid}, format="json").status_code == 400
        assert self.client.get(release_url).json() == release
        assert self.client.patch(url, {"app_revision": 2, "app_published": LAYOUT}, format="json").status_code == 200
        assert self.client.get(release_url).json()["has_previous"]
        other = Notebook.objects.create(team=self.team, title="Another app")
        other_release = NotebookAppRelease.objects.for_team(self.team.id).create(
            team_id=self.team.id, notebook=other, revision=1, layout=LAYOUT
        )
        restore = {"app_revision": 2, "restore_previous_app_release": True}
        assert self.client.patch(url, restore, format="json").status_code == 409
        response = self.client.patch(url, {**restore, "app_revision": 3}, format="json")
        assert response.status_code == 200, response.json()
        assert response.json()["app_draft"]["title"] == "Draft"
        assert self.client.get(release_url).json()["variables"] == variables
        releases = NotebookAppRelease.objects.for_team(self.team.id)
        assert list(releases.filter(notebook=notebook).order_by("revision").values_list("revision", flat=True)) == [
            3,
            4,
        ]
        assert releases.filter(pk=other_release.pk).exists()
        assert self.client.patch(url, {"app_revision": 4, "app_published": None}, format="json").status_code == 200
        assert self.client.get(release_url).status_code == 404

    def test_preview_and_publish_require_the_saved_run_and_its_bound_defaults(self) -> None:
        defaults = [{"name": "region", "type": "string", "value": "Europe"}]
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, variables=defaults)
        run = NotebookRun.objects.for_team(self.team.id).create(
            team=self.team, notebook=notebook, trigger="ui", variables=defaults, status="done"
        )
        cell = NotebookNodeRun.objects.for_team(self.team.id).create(
            team=self.team,
            notebook=notebook,
            notebook_run=run,
            node_id="proof",
            node_type="python",
            code="print(region)",
            status="done",
            envelope={"stdout": "Europe"},
        )
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/"
        layout = {
            **LAYOUT,
            "blocks": [{"id": "output", "kind": "cell", "tab_id": "overview", "title": "Region", "node_id": "proof"}],
        }
        source = '<PythonV2 nodeId="proof" code="print(region)" />'
        notebook.content = build_markdown_notebook_content(source)
        notebook.save(update_fields=["content"])
        preview = self.client.post(url + "app_preview/", layout, format="json")
        assert preview.status_code == 200, preview.json()
        assert "wait for the result to save" in preview.json()["problems"][0]
        assert self.client.patch(url, {"app_revision": 0, "app_published": layout}, format="json").status_code == 400
        source = source.replace(" />", f' runId="{cell.pk}" result={{{{"stdout":"Europe"}}}} />')
        notebook.content = build_markdown_notebook_content(source)
        notebook.save(update_fields=["content"])
        preview = self.client.post(url + "app_preview/", layout, format="json").json()
        assert preview["problems"] == [] and preview["results_as_of"]
        assert preview["dependencies"][0]["node_id"] == "proof"
        assert self.client.patch(url, {"app_revision": 0, "app_published": layout}, format="json").status_code == 200
        release = self.client.get(url + "app_release/").json()
        assert release["results_as_of"] == preview["results_as_of"]
        assert release["markdown"] == source
        notebook.variables = [{**defaults[0], "value": "Asia"}]
        notebook.save(update_fields=["variables"])
        preview = self.client.post(url + "app_preview/", layout, format="json").json()
        assert "stale" in preview["problems"][0]
        assert self.client.patch(url, {"app_revision": 1, "app_published": layout}, format="json").status_code == 400
        assert self.client.get(url + "app_release/").json() == release

    @parameterized.expand(
        [
            ("python_single", "PythonV2", "print(amount)", "number", 4, "number", 5),
            ("builtin", "PythonV2", "print(max)", "number", 4, "number", 5),
            ("dynamic_lookup", "PythonV2", "print(globals()['amount'])", "number", 4, "number", 5),
            ("type_change", "PythonV2", "print(amount)", "boolean", True, "number", 1),
            ("deletion", "PythonV2", "print(amount)", "number", 4, None, None),
            ("duckdb_single", "SQLV2", "select {amount}", "number", 4, "number", 5),
        ]
    )
    def test_release_checks_the_inputs_bound_by_a_single_cell(
        self,
        case: str,
        tag: str,
        code: str,
        kind: str,
        value: Any,
        new_kind: str | None,
        new_value: Any,
    ) -> None:
        name = "max" if case == "builtin" else "amount"
        notebook = Notebook.objects.create(team=self.team, variables=[{"name": name, "type": kind, "value": value}])
        cell = NotebookNodeRun.objects.for_team(self.team.id).create(
            team=self.team,
            notebook=notebook,
            node_id="output",
            node_type="python" if tag == "PythonV2" else "duckdb",
            code=code.replace("{amount}", "$amount"),
            status="done",
            bound_variables={name: value},
        )
        notebook.content = build_markdown_notebook_content(
            f'<{tag} nodeId="output" code="{code}" runId="{cell.pk}" result={{{{}}}} />'
        )
        notebook.save(update_fields=["content"])
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/"
        layout = {**LAYOUT, "blocks": [{"id": "result", "kind": "cell", "tab_id": "overview", "node_id": "output"}]}
        assert self.client.post(url + "app_preview/", layout, format="json").json()["problems"] == []
        notebook.variables = [{"name": name, "type": new_kind, "value": new_value}] if new_kind else []
        notebook.save(update_fields=["variables"])
        assert "stale" in self.client.post(url + "app_preview/", layout, format="json").json()["problems"][0]
        assert self.client.patch(url, {"app_revision": 0, "app_published": layout}, format="json").status_code == 400

    def test_release_reads_only_run_metadata_for_visible_results_and_their_dependencies(self) -> None:
        notebook = Notebook.objects.create(team=self.team)
        runs = NotebookNodeRun.objects.for_team(self.team.id)
        nodes = {
            node_id: runs.create(
                team=self.team,
                notebook=notebook,
                node_id=node_id,
                node_type="python",
                code=code,
                status="done",
                bound_variables={},
                envelope={"stdout": "output"},
            )
            for node_id, code in [("upstream", "frame = 1"), ("visible", "print(frame)"), ("excluded-cell", "print(0)")]
        }
        visible_id = nodes["visible"].id
        notebook.content = build_markdown_notebook_content(
            '<PythonV2 nodeId="upstream" code="frame = 1" returnVariable="frame" />\n\n'
            f'<PythonV2 nodeId="visible" code="print(frame)" returnVariable="shown" runId="{visible_id}" result={{{{}}}} />\n\n'
            '<PythonV2 nodeId="excluded-cell" code="print(0)" />'
        )
        notebook.save(update_fields=["content"])
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/app_preview/"
        layout = {**LAYOUT, "blocks": [{"id": "result", "kind": "cell", "tab_id": "overview", "node_id": "visible"}]}
        with CaptureQueriesContext(connection) as captured:
            preview = self.client.post(url, layout, format="json").json()
        assert preview["problems"] == []
        reads = [query["sql"] for query in captured.captured_queries if "posthog_notebooknoderun" in query["sql"]]
        assert reads
        for sql in reads:
            assert '"envelope"' not in sql and "excluded-cell" not in sql, sql
            assert "upstream" in sql and "visible" in sql, sql
        runs.filter(notebook=notebook, node_id="upstream").update(bound_variables=None)
        assert "stale" in self.client.post(url, layout, format="json").json()["problems"][0]

    def test_layout_patch_cannot_address_a_notebook_in_another_project(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        notebook = Notebook.objects.create(team=other_team, title="Other notebook", created_by=self.user)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/",
            {"app_revision": 0, "app_draft": LAYOUT},
            format="json",
        )
        assert response.status_code == 404
        notebook.refresh_from_db()
        assert notebook.app_draft is None

    def test_widget_only_preview_includes_mapped_frame_and_its_dependency(self) -> None:
        notebook = Notebook.objects.create(
            team=self.team,
            content=build_markdown_notebook_content(
                '<PythonV2 nodeId="initial" code="a = 1" returnVariable="a" />\n\n'
                '<PythonV2 nodeId="result" code="b = a" returnVariable="b" />\n\n'
                '<Widget nodeId="chart" />'
            ),
        )
        widget = GeneratedWidget.objects.for_team(self.team.pk).create(team=self.team, name="Chart", canvas_id=uuid4())
        version = GeneratedWidgetVersion.objects.for_team(self.team.pk).create(
            team=self.team,
            widget=widget,
            canvas_source_version_id=uuid4(),
            title="Chart",
            operation="initial",
            input_contract=[{"slot": "values", "sourceName": "original"}],
        )
        NotebookWidgetInstance.objects.for_team(self.team.pk).create(
            team=self.team,
            notebook=notebook,
            widget=widget,
            node_id="chart",
            pinned_version=version,
            input_bindings={"values": {"source": "b"}},
        )
        layout = {**LAYOUT, "blocks": [{"id": "chart", "tab_id": "overview", "kind": "cell", "node_id": "chart"}]}
        response = self.client.post(
            f"/api/projects/{self.team.pk}/notebooks/{notebook.short_id}/app_preview/", layout, format="json"
        )
        assert response.status_code == 200
        assert {item["dataframe"]: item["upstream"] for item in response.json()["dependencies"]} == {
            "a": [],
            "b": ["a"],
        }

    @parameterized.expand(
        [
            ("incomplete_layout", {"app_revision": 0, "app_draft": {"title": "Incomplete"}}),
            ("revision_only", {"app_revision": 0}),
        ]
    )
    def test_invalid_layout_is_rejected_by_the_endpoint(self, _name: str, payload: dict[str, Any]) -> None:
        notebook = Notebook.objects.create(team=self.team, created_by=self.user)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/",
            payload,
            format="json",
        )
        assert response.status_code == 400
        notebook.refresh_from_db()
        assert notebook.app_draft is None
