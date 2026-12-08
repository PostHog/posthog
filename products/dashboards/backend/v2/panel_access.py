"""Panel access rules: which dashboards v2 panels show data from a product with its own access level.

A rule names the product's access resource, and the panel types and query kinds that read its data. Board saves
refuse a gated panel the user can't view, and the board query batch refuses a gated query kind. A panel type or query kind with no rule needs no product access.
"""

import json
from collections import Counter
from collections.abc import Callable
from hashlib import sha256
from typing import Any

from posthog.dataclasses import frozen
from posthog.scopes.catalog import APIScopeObject

from products.board_specs.backend.facade.api import upgrade
from products.board_specs.backend.facade.contracts import BoardSpecInvalid
from products.dashboards.backend.facade.contracts import BoardPanelAccessDenied

# Called with the product's resource and the project the panel queries, or None for the board's own project.
CanAccess = Callable[[str, int | None], bool]


@frozen
class PanelAccessRule:
    resource: APIScopeObject
    panel_types: frozenset[str]
    # The server doesn't validate a panel's `type`, so the save gate also finds a gated query under any other type.
    query_kinds: frozenset[str]
    # Native targets such as PromQL carry a `language` and query text, with no `kind`.
    languages: frozenset[str] = frozenset()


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


def _resource_for_language(language: Any) -> APIScopeObject | None:
    if isinstance(language, str):
        for rule in PANEL_ACCESS_RULES:
            if language in rule.languages:
                return rule.resource
    return None


@frozen
class _GatedTile:
    product: str
    project: int | None
    # The tile's id and panel as canonical JSON, so two documents compare by counting keys.
    key: str


# Bytes of panel content walked for all tiles. A panel nested in another is walked once per level, and many tiles can
# point at one large shared panel, so without a cap a small document could cost far more than its own size.
# The check runs while the board row is locked.
_MAX_WALKED_BYTES = 8 * 1024 * 1024
_MAX_GATED_ENTRIES = 100_000


class _OverBudget(Exception):
    pass


def _gated_panels(spec: Any) -> Counter[_GatedTile]:
    shared = spec.get("panels") if isinstance(spec, dict) else None
    shared = shared if isinstance(shared, dict) else {}
    # Counted, so a second copy of a tile under the same id reads as an added tile.
    found: Counter[_GatedTile] = Counter()
    # A tile's key names a shared panel by its digest rather than carrying a copy of it.
    shared_digests: dict[str, tuple[str, int]] = {}
    # Shared panels are checked on their own too, so a tile can't hide one behind its own `type` or a chain of refs.
    for key, content in shared.items():
        if not isinstance(content, dict):
            continue
        content_json = json.dumps(content, sort_keys=True, default=str)
        shared_digests[key] = (sha256(content_json.encode()).hexdigest(), len(content_json))
        products = _panel_products(content)
        if products:
            panel_key = json.dumps(["panels", key, shared_digests[key][0]])
            found.update(_GatedTile(product=product, project=project, key=panel_key) for product, project in products)
    ref_products: dict[str, set[tuple[str, int | None]]] = {}
    walked_bytes = 0
    entries = 0
    # Tiles nest inside sections, so the whole document is walked.
    stack: list[Any] = [spec]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        # A section's child tiles sit inside its panel, so the panel is walked for tiles too. Board depth is capped,
        # and keys are fixed-size digests, so a panel nested many levels deep costs a bounded multiple of its size.
        stack.extend(node.values())
        panel = node.get("panel")
        if not isinstance(panel, dict):
            continue
        # A saved tile can point at a panel in the document's `panels` instead of carrying it.
        ref = panel.get("ref")
        own_text = json.dumps(panel, sort_keys=True, default=str)
        own_json = sha256(own_text.encode()).hexdigest()
        # An id can be any JSON value, so it is charged to the budget and kept only as a digest too.
        id_text = json.dumps(node.get("id"), sort_keys=True, default=str)
        tile_id = sha256(id_text.encode()).hexdigest()
        walked_bytes += len(own_text) + len(id_text)
        if walked_bytes > _MAX_WALKED_BYTES:
            raise _OverBudget
        if isinstance(ref, str) and ref in shared_digests:
            digest, size = shared_digests[ref]
            memo_key = f"{digest}:{own_json}"
            if memo_key not in ref_products:
                walked_bytes += size
                if walked_bytes > _MAX_WALKED_BYTES:
                    raise _OverBudget
                ref_products[memo_key] = _panel_products({**shared[ref], **panel})
            products = ref_products[memo_key]
            tile_key = json.dumps(["tile", tile_id, own_json, digest])
        else:
            products = _panel_products(panel)
            tile_key = json.dumps(["tile", tile_id, own_json])
        if products:
            # A cached result can name many projects, and every tile pointing at it adds them all again.
            # Counted per tile, not per distinct key: identical tiles share keys but each costs an update.
            entries += len(products)
            if entries > _MAX_GATED_ENTRIES:
                raise _OverBudget
            found.update(_GatedTile(product=product, project=project, key=tile_key) for product, project in products)
    return found


def _panel_products(panel: dict[str, Any]) -> set[tuple[str, int | None]]:
    # Every product the panel reads, in the project it reads it from, since a chart's targets can query other projects.
    products: set[tuple[str, int | None]] = set()
    config = panel.get("config")
    panel_project = _project(config.get("project")) if isinstance(config, dict) else None
    resource = resource_for_panel_type(panel.get("type"))
    if resource:
        products.add((resource, panel_project))
    # Only where the chart reads a project: `config.project`, or a target's own `project`.
    targets = config.get("targets") if isinstance(config, dict) else None
    target_ids = {id(target) for target in targets if isinstance(target, dict)} if isinstance(targets, list) else set()
    stack: list[tuple[Any, int | None]] = [(panel, panel_project)]
    while stack:
        node, project = stack.pop()
        if isinstance(node, list):
            stack.extend((item, project) for item in node)
        elif isinstance(node, dict):
            if id(node) in target_ids:
                # Only a missing key falls back to the chart's project; an explicit null runs in the board's.
                project = _project(node["project"]) if "project" in node else panel_project
            for resource in (resource_for_query_kind(node.get("kind")), _resource_for_language(node.get("language"))):
                if resource:
                    products.add((resource, project))
            stack.extend((value, project) for value in node.values())
    return products


def _project(value: Any) -> int | None:
    # The renderer is JavaScript, so it reads 42.0 as project 42.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 < value <= 2**53 - 1 or (isinstance(value, float) and not value.is_integer()):
        return None
    return int(value)


def check_panel_access(old_spec: Any, new_spec: Any, can_access: CanAccess) -> None:
    """Refuse a save that adds or changes a gated tile the user can't access. Tiles they leave alone keep saving."""
    if not PANEL_ACCESS_RULES:
        return
    # Rows saved before a schema upgrade are compared upgraded, or every untouched gated tile would read as changed.
    try:
        try:
            old = _gated_panels(upgrade(old_spec)) if old_spec is not None else Counter()
        except BoardSpecInvalid:
            old = _gated_panels(old_spec)
    except _OverBudget:
        # A board saved before the budget existed compares as empty, so it can still be saved, with every
        # gated tile in the new version checked.
        old = Counter()
    try:
        new = _gated_panels(new_spec)
    except _OverBudget:
        raise BoardSpecInvalid("The document nests or repeats panels too many times.")
    added = {(tile.product, tile.project) for tile in new - old}
    for product, project in sorted(added, key=lambda pair: (pair[0], pair[1] or 0)):
        if not can_access(product, project):
            # Deferred: the widget catalog imports the dashboards facade, which imports this module.
            from products.dashboards.backend.widget_catalog import (  # noqa: PLC0415
                get_widget_product_access_denied_message,
            )

            raise BoardPanelAccessDenied(product, get_widget_product_access_denied_message(product))
