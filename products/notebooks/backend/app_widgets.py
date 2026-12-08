from copy import deepcopy
from typing import Any
from uuid import UUID

from rest_framework.exceptions import ValidationError

from products.notebooks.backend.models import Notebook, NotebookAppRelease, NotebookWidgetInstance
from products.notebooks.backend.util import _parse_markdown_component_props, iter_markdown_blocks


def app_widget_node_ids(layout: object) -> set[str]:
    if not isinstance(layout, dict):
        return set()
    return {
        block["node_id"]
        for block in layout.get("blocks", [])
        if isinstance(block, dict) and block.get("kind") == "widget" and isinstance(block.get("node_id"), str)
    }


def notebook_app_widget_ids(notebook: Notebook) -> set[str]:
    return app_widget_node_ids(notebook.app_draft) | app_widget_node_ids(notebook.app_published)


def pin_app_widget_versions(notebook: Notebook, layout: dict[str, Any]) -> dict[str, Any]:
    pinned = deepcopy(layout)
    roots = [block for block in pinned["blocks"] if "canvas_exports" in block]
    instances = {
        instance.node_id: instance
        for instance in NotebookWidgetInstance.objects.for_team(notebook.team_id)
        .filter(notebook=notebook, node_id__in=[block["node_id"] for block in roots])
        .select_related("pinned_version", "widget__current_version")
    }
    for block in roots:
        instance = instances.get(block["node_id"])
        version = (instance.pinned_version or instance.widget.current_version) if instance else None
        if version is None:
            raise ValidationError("Finish generating the app before publishing.")
        block["widget_version_id"] = str(version.id)
    return pinned


def published_app_frame_source(
    notebook: Notebook, node_id: str, version_id: UUID, slot: str, run_id: UUID | None
) -> tuple[str, UUID] | None:
    if not notebook.app_published:
        return None
    release = (
        NotebookAppRelease.objects.for_team(notebook.team_id)
        .filter(notebook=notebook)
        .only("layout", "markdown")
        .order_by("-revision")
        .first()
    )
    if release:
        for root in release.layout["blocks"]:
            if root.get("node_id") != node_id or root.get("widget_version_id") != str(version_id):
                continue
            sources = {item["source_node_id"] for item in root.get("canvas_exports", []) if item["slot"] == slot}
            for block in iter_markdown_blocks(release.markdown, max_prose_blocks=0):
                if block.tag_name == "SQLV2" and block.node_id in sources:
                    props = _parse_markdown_component_props(block.source)
                    try:
                        published_run_id = UUID(str(props.get("runId")))
                    except ValueError:
                        continue
                    if run_id is None or published_run_id == run_id:
                        return block.node_id, published_run_id
    return None
