"""Panel access rules: which dashboards v2 panels show data from a product with its own access level.

A rule names the product's access resource, and the panel types and query kinds that read its data. Board saves
refuse a gated panel the user can't view, and the board query batch refuses a gated query kind. A panel type or query kind with no rule needs no product access.
"""

import json
from collections.abc import Callable
from typing import Any

from posthog.dataclasses import frozen
from posthog.scopes.catalog import APIScopeObject

from products.board_specs.backend.facade.api import upgrade
from products.board_specs.backend.facade.contracts import BoardSpecInvalid
from products.dashboards.backend.facade.contracts import BoardPanelAccessDenied

CanAccess = Callable[[str], bool]


@frozen
class PanelAccessRule:
    resource: APIScopeObject
    panel_types: frozenset[str]
    # The server doesn't validate a panel's `type`, so the save gate also finds a gated query under any other type.
    query_kinds: frozenset[str]


# The v1 widget registry gates the same products through `required_product_access`.
PANEL_ACCESS_RULES: tuple[PanelAccessRule, ...] = (
    PanelAccessRule(
        resource="session_recording",
        panel_types=frozenset({"session_recordings"}),
        query_kinds=frozenset({"RecordingsQuery"}),
    ),
)


def resource_for_panel_type(panel_type: Any) -> APIScopeObject | None:
    if isinstance(panel_type, str):
        for rule in PANEL_ACCESS_RULES:
            if panel_type in rule.panel_types:
                return rule.resource
    return None


def resource_for_query_kind(kind: Any) -> APIScopeObject | None:
    if isinstance(kind, str):
        for rule in PANEL_ACCESS_RULES:
            if kind in rule.query_kinds:
                return rule.resource
    return None


@frozen
class _GatedTile:
    product: str
    # The tile's id and panel as canonical JSON, so comparing two documents is a set lookup.
    key: str


def _gated_panels(spec: Any) -> set[_GatedTile]:
    shared = spec.get("panels") if isinstance(spec, dict) else None
    shared = shared if isinstance(shared, dict) else {}
    found: set[_GatedTile] = set()
    # Shared panels are checked on their own too, so a tile can't hide one behind its own `type` or a chain of refs.
    for key, content in shared.items():
        product = _panel_product(content) if isinstance(content, dict) else None
        if product:
            found.add(
                _GatedTile(product=product, key=json.dumps(["panels", key, content], sort_keys=True, default=str))
            )
    # Tiles nest inside sections, so the whole document is walked.
    stack: list[Any] = [spec]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        stack.extend(node.values())
        panel = node.get("panel")
        if not isinstance(panel, dict):
            continue
        # A saved tile can point at a panel in the document's `panels` instead of carrying it.
        ref = panel.get("ref")
        if isinstance(ref, str) and isinstance(shared.get(ref), dict):
            panel = {**shared[ref], **panel}
        product = _panel_product(panel)
        if product:
            found.add(_GatedTile(product=product, key=json.dumps([node.get("id"), panel], sort_keys=True, default=str)))
    return found


def _panel_product(panel: dict[str, Any]) -> str | None:
    resource = resource_for_panel_type(panel.get("type"))
    if resource:
        return resource
    stack: list[Any] = [panel]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            resource = resource_for_query_kind(node.get("kind"))
            if resource:
                return resource
            stack.extend(node.values())
    return None


def check_panel_access(old_spec: Any, new_spec: Any, can_access: CanAccess) -> None:
    """Refuse a save that adds or changes a gated tile the user can't access. Tiles they leave alone keep saving."""
    # Rows saved before a schema upgrade are compared upgraded, or every untouched gated tile would read as changed.
    try:
        old = _gated_panels(upgrade(old_spec)) if old_spec is not None else set()
    except BoardSpecInvalid:
        old = _gated_panels(old_spec)
    for product in sorted({tile.product for tile in _gated_panels(new_spec) - old}):
        if not can_access(product):
            # Deferred: the widget catalog imports the dashboards facade, which imports this module.
            from products.dashboards.backend.widget_catalog import (  # noqa: PLC0415
                get_widget_product_access_denied_message,
            )

            raise BoardPanelAccessDenied(product, get_widget_product_access_denied_message(product))
