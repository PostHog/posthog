from copy import deepcopy
from typing import Any

from rest_framework.exceptions import ValidationError

from products.notebooks.backend.models import Notebook, NotebookWidgetInstance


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
