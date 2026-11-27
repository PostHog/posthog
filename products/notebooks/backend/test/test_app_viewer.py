import pytest
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from rest_framework.exceptions import ValidationError

from posthog.clickhouse.client.execute_async import QueryNotFoundError
from posthog.constants import AvailableFeature

from products.access_control.backend.models.access_control import AccessControl
from products.notebooks.backend.app_releases import review_sources
from products.notebooks.backend.app_viewer import resolve_viewer_queries
from products.notebooks.backend.facade.contracts import AppBlockSource, AppRelease
from products.notebooks.backend.markdown_conversion import (
    build_markdown_notebook_content,
    get_markdown_notebook_markdown,
)
from products.notebooks.backend.models import Notebook, NotebookAppRelease, NotebookNodeRun


def test_table_inputs_bind_only_published_list_columns():
    from products.notebooks.backend.app_viewer import resolve_viewer_queries
    from products.notebooks.backend.facade.contracts import AppRelease

    release = AppRelease(
        revision=1,
        published_at=None,
        results_as_of=None,
        title="Targets",
        has_previous=False,
        variables=[{"name": name, "type": "list", "value": []} for name in ["segment", "target", "private"]],
        markdown='<SQLV2 nodeId="targets" code="SELECT arrayZip({segment}, {target})" />',
        layout={
            "blocks": [
                {"kind": "cell", "node_id": "targets"},
                {"kind": "input", "variable": "segment", "input_kind": "table", "table_columns": ["target"]},
            ]
        },
    )
    plans = resolve_viewer_queries(release, {"segment": ["North"], "target": ["25"]})
    assert len(plans) == 1
    assert "North" in plans[0].query and "25" in plans[0].query
    with pytest.raises(ValidationError, match="published app input"):
        resolve_viewer_queries(release, {"private": ["secret"]})


class TestNotebookAppViewer(ClickhouseTestMixin, APIBaseTest):
    @patch(
        "products.notebooks.backend.presentation.app_serializers.posthoganalytics.feature_enabled", return_value=True
    )
    def test_draft_queries_run_unpublished_layout_without_changing_defaults(self, _flag) -> None:
        notebook = Notebook.objects.create(
            team=self.team,
            created_by=self.user,
            variables=[{"name": "region", "type": "string", "value": "All"}],
            content=build_markdown_notebook_content('<SQLV2 nodeId="display" code="SELECT {region} AS region" />'),
        )
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/app_draft_queries/"
        layout = {
            "tabs": [{"id": "main", "title": "Main"}],
            "blocks": [
                {"id": "input", "kind": "input", "tab_id": "main", "variable": "region"},
                {"id": "out", "kind": "cell", "tab_id": "main", "node_id": "display"},
            ],
        }
        payload = {
            "layout": layout,
            "revision": notebook.version,
            "variables": [{"name": "region", "type": "string", "value": "Europe"}],
        }
        response = self.client.post(url, payload, format="json")
        assert response.status_code == 200, response.json()
        [plan] = response.json()
        assert plan["node_id"] == "display" and "Europe" in plan["query"]
        assert self.client.post(url, {**payload, "revision": notebook.version + 1}, format="json").status_code == 409
        notebook.refresh_from_db()
        assert notebook.variables[0]["value"] == "All"
        assert notebook.app_draft is None and notebook.app_published is None

    @patch(
        "products.notebooks.backend.presentation.app_serializers.posthoganalytics.feature_enabled", return_value=True
    )
    def test_viewer_inputs_bind_published_sources_without_writing_shared_state(self, _app_builder_enabled) -> None:
        defaults: list[dict[str, str | list[str]]] = [
            {"name": "region", "type": "string", "value": "All"},
            {"name": "selected", "type": "list", "value": []},
        ]
        content = build_markdown_notebook_content(
            '<SQLV2 nodeId="base" code="select {region} AS region where {region} IN {selected}" returnVariable="regions" />\n\n'
            '<SQLV2 nodeId="output" code="select * from regions" returnVariable="answer" />'
        )
        layout = {
            "tabs": [{"id": "overview", "title": "Overview"}],
            "blocks": [
                {"id": "region", "kind": "input", "variable": "region", "tab_id": "overview"},
                {"id": "filter", "kind": "input", "variable": "selected", "tab_id": "overview"},
                {"id": "answer", "kind": "cell", "node_id": "output", "tab_id": "overview"},
            ],
        }
        notebook = Notebook.objects.create(
            team=self.team,
            created_by=self.user,
            variables=defaults,
            content=content,
            app_published=layout,
            app_revision=1,
        )
        NotebookAppRelease.objects.for_team(self.team.id).create(
            team=self.team,
            notebook=notebook,
            revision=1,
            layout=layout,
            variables=defaults,
            markdown=get_markdown_notebook_markdown(content),
            title="Release",
        )
        notebook.content = build_markdown_notebook_content("Unpublished draft")
        notebook.save(update_fields=["content"])
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team, resource="notebook", resource_id=str(notebook.pk), access_level="viewer"
        )
        notebook_url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/"
        url = notebook_url + "app_queries/"
        for name, region, selected in [("alice", "Europe", ["Asia", "Europe"]), ("bob", "Asia", [])]:
            user = self._create_user(f"{name}@example.com")
            self.organization.members.add(user)
            self.client.force_login(user)
            assert self.client.get(notebook_url).json()["user_access_level"] == "viewer"
            assert (
                self.client.post(
                    notebook_url + "app_draft_queries/",
                    {"revision": notebook.version, "variables": [], "layout": layout},
                    format="json",
                ).status_code
                == 403
            )
            assert (
                self.client.post(
                    notebook_url + "app_draft_compute/",
                    {"revision": notebook.version, "variables": [], "layout": layout, "node_id": "output"},
                    format="json",
                ).status_code
                == 403
            )
            assert self.client.patch(notebook_url, {"title": "Unauthorized"}, format="json").status_code == 403
            payload = {
                "revision": 1,
                "variables": [{**defaults[0], "value": region}, {**defaults[1], "value": selected}],
            }
            response = self.client.post(url, payload, format="json")
            assert response.status_code == 200, response.json()
            [plan] = response.json()
            assert plan["node_id"] == "output" and region in plan["query"]
            assert not plan["matches_defaults"]
            result = self.client.post(
                f"/api/projects/{self.team.id}/query/",
                {"query": {"kind": "HogQLQuery", "query": plan["query"]}, "refresh": "blocking"},
                format="json",
            )
            assert result.status_code == 200, result.json()
            assert result.json()["results"] == ([[region]] if region in selected else [])
        assert self.client.post(url, {"variables": defaults, "revision": 1}, format="json").json()[0][
            "matches_defaults"
        ]
        assert self.client.post(url, {**payload, "revision": 2}, format="json").status_code == 409
        assert (
            self.client.post(
                url, {**payload, "variables": [{**defaults[0], "name": "private"}]}, format="json"
            ).status_code
            == 400
        )
        with patch(
            "products.notebooks.backend.presentation.views.notebook.NotebookViewSet._has_query_access",
            return_value=False,
        ):
            assert self.client.post(url, payload, format="json").status_code == 403
        with (
            patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True),
            patch(
                "products.notebooks.backend.presentation.notebook_throttles.NotebookAppQueryBurstThrottle.rate",
                "1/minute",
            ),
        ):
            assert self.client.post(url, payload, format="json").status_code == 200
            assert self.client.post(url, payload, format="json").status_code == 429
            self.client.force_login(self.user)
            assert self.client.post(url, payload, format="json").status_code == 200
        notebook.refresh_from_db()
        assert notebook.variables == defaults
        assert get_markdown_notebook_markdown(notebook.content) == "Unpublished draft"
        assert notebook.app_revision == 1


def test_date_filter_only_recomputes_native_outputs_with_changed_bindings() -> None:
    release = AppRelease(
        revision=1,
        published_at=None,
        results_as_of=None,
        title="Regions",
        has_previous=False,
        markdown="\n\n".join(
            [
                '<PythonV2 nodeId="python" code="x = 1" returnVariable="frame" />',
                '<SQLV2 nodeId="external" code="select * from frame" returnVariable="external_rows" />',
                '<SQLV2 nodeId="dependent" code="select * from external_rows" />',
                '<SQLV2 nodeId="date" code="select toDate({day}) AS day" />',
                '<SQLV2 nodeId="constant" code="select 1" />',
            ]
        ),
        variables=[{"name": "day", "type": "date", "value": "2026-10-12"}],
        layout={
            "blocks": [
                {"kind": "input", "variable": "day"},
                *[{"kind": "cell", "node_id": node} for node in ["python", "dependent", "date", "constant"]],
            ]
        },
    )
    plans = {plan.node_id: plan for plan in resolve_viewer_queries(release, {"day": "2026-10-19"})}
    assert plans.keys() == {"date", "constant"}
    assert "2026-10-19" in plans["date"].query
    assert not plans["date"].matches_defaults
    assert plans["constant"].matches_defaults


def test_query_dropdown_refreshes_hidden_choices_with_upstream_input() -> None:
    release = AppRelease(
        revision=1,
        published_at=None,
        results_as_of=None,
        title="Accounts",
        has_previous=False,
        markdown='<SQLV2 nodeId="accounts" code="select {region} as account" />',
        variables=[
            {"name": "region", "type": "string", "value": "All"},
            {"name": "account", "type": "string", "value": ""},
        ],
        layout={
            "blocks": [
                {"kind": "input", "variable": "region"},
                {
                    "kind": "input",
                    "variable": "account",
                    "input_kind": "query_select",
                    "node_id": "accounts",
                    "option_column": "account",
                },
            ]
        },
    )
    [plan] = resolve_viewer_queries(release, {"region": "West"})
    assert plan.node_id == "accounts"
    assert "West" in plan.query and not plan.matches_defaults


def test_date_range_exposes_and_orders_both_bounds() -> None:
    import pytest

    from rest_framework.exceptions import ValidationError

    release = AppRelease(
        revision=1,
        published_at=None,
        results_as_of=None,
        title="Date range",
        has_previous=False,
        markdown='<SQLV2 nodeId="summary" code="select {date_from}, {date_to}" />',
        variables=[
            {"name": "date_from", "type": "date", "value": "2026-09-01"},
            {"name": "date_to", "type": "date", "value": "2026-09-30"},
        ],
        layout={
            "blocks": [
                {"kind": "input", "input_kind": "date_range", "variable": "date_from", "end_variable": "date_to"},
                {"kind": "cell", "node_id": "summary"},
            ]
        },
    )
    [plan] = resolve_viewer_queries(release, {"date_from": "2026-09-14", "date_to": "2026-09-16"})
    assert "2026-09-14" in plan.query and "2026-09-16" in plan.query
    with pytest.raises(ValidationError, match="end date"):
        resolve_viewer_queries(release, {"date_to": "2026-08-20"})
    with pytest.raises(ValidationError, match="end date"):
        resolve_viewer_queries(release, {"date_from": "2026-12-31", "date_to": "2026-W01-1"})
    [plan] = resolve_viewer_queries(release, {"date_from": "2026-W01-1", "date_to": "20260101"})
    assert "2026-W01-1" in plan.query and "20260101" in plan.query


def test_release_review_compares_calendar_dates_in_saved_range() -> None:
    notebook = Notebook(
        variables=[
            {"name": "start", "type": "date", "value": "2026-12-31"},
            {"name": "end", "type": "date", "value": " 2026-W01-1 "},
        ]
    )
    block = AppBlockSource(id="range", kind="input", input_kind="date_range", variable="start", end_variable="end")
    assert review_sources(notebook, "", [block]).problems == [
        "range: the start date must be on or before the end date."
    ]
    notebook.variables[0]["value"] = "20251229T23:00:00"
    assert review_sources(notebook, "", [block]).problems == []
    notebook.variables[1]["type"] = "string"
    assert review_sources(notebook, "", [block]).problems == ["range: choose two different date variables."]


class TestPublishedAppResults(APIBaseTest):
    @patch(
        "products.notebooks.backend.presentation.app_serializers.posthoganalytics.feature_enabled", return_value=True
    )
    def test_published_run_restores_rows_after_cache_expiry(self, _flag) -> None:
        notebook = Notebook.objects.create(team=self.team, created_by=self.user)
        rows = [[number] for number in range(74)] + [["published last row"]]
        run = NotebookNodeRun.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            notebook=notebook,
            node_type="hogql",
            node_id="orders",
            code="SELECT 1",
            status="done",
            envelope={"first_page": rows[:50], "has_more": True, "columns": ["value"]},
        )
        source = f'<SQLV2 nodeId="orders" code="SELECT 1" runId="{run.id}" result={{{{"first_page":[[0]]}}}} />'
        notebook.content = build_markdown_notebook_content(source)
        notebook.save(update_fields=["content"])
        layout = {
            "tabs": [{"id": "summary", "title": "Summary"}],
            "blocks": [{"id": "output", "kind": "cell", "tab_id": "summary", "node_id": "orders"}],
        }
        url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/"
        with patch("products.notebooks.backend.app_release_results.sync_direct_run", return_value=rows):
            published = self.client.patch(url, {"app_revision": 0, "app_published": layout}, format="json")
        assert published.status_code == 200, published.json()
        release = self.client.get(url + "app_release/")
        assert release.status_code == 200
        assert b"published last row" not in release.content
        result_url = url + f"sql_v2/runs/{run.id}/"
        with patch("products.notebooks.backend.sql_v2_direct.get_query_status", side_effect=QueryNotFoundError):
            republished = self.client.patch(url, {"app_revision": 1, "app_published": layout}, format="json")
            assert republished.status_code == 200, republished.json()
            current = NotebookAppRelease.objects.for_team(self.team.id).get(notebook=notebook, revision=2)
            assert current.sql_rows[str(run.id)] == rows
            assert current.sql_rows[f"schema:{run.id}"]["columns"] == ["value"]
            with patch("products.notebooks.backend.app_release_results.MAX_RELEASE_RESULT_BYTES", 64):
                oversized = self.client.patch(url, {"app_revision": 2, "app_published": layout}, format="json")
                assert oversized.status_code == 200, oversized.json()
                current = NotebookAppRelease.objects.for_team(self.team.id).get(notebook=notebook, revision=3)
                assert current.sql_rows == {}
            restored = self.client.get(result_url, {"node_id": "orders"})
            assert restored.status_code == 200, restored.json()
            assert restored.json()["rows"] == rows
            assert self.client.get(result_url, {"node_id": "other"}).status_code == 404
            run.connection_id = run.id
            run.save(update_fields=["connection_id"])
            assert self.client.get(result_url, {"node_id": "orders"}).status_code == 403
