from copy import deepcopy
from typing import NoReturn

from rest_framework import serializers

from products.messaging.backend.email_document import document_size_problem
from products.messaging.backend.services.design_operations import _deep_merge

# Edits to an email editor document (design.emailDocument.doc), addressed by path: the child indexes from the
# document down to the node, so [0] is the first block and [2, 1, 0] is the first block in the second column of the
# third block. Paths are read after the operations before them, the way a list of edits in an editor applies.

DOCUMENT_OPERATION_TYPES = ("replace_node", "insert_node", "remove_node", "update_node_attrs", "update_page")


def _fail(message: str) -> NoReturn:
    raise serializers.ValidationError({"operations": message})


def _parent_and_index(doc: dict, path: list[int], op: str, *, inserting: bool = False) -> tuple[list, int]:
    if not path:
        _fail(f"{op}: path must name a node, not the document")
    node = doc
    for depth, index in enumerate(path[:-1]):
        children = node.get("content")
        if not isinstance(children, list) or not 0 <= index < len(children) or not isinstance(children[index], dict):
            _fail(f"{op}: no node at path {path[: depth + 1]}")
        node = children[index]
    children = node.setdefault("content", []) if inserting else node.get("content")
    if not isinstance(children, list):
        _fail(f"{op}: no node at path {path}")
    last = path[-1]
    if not 0 <= last < len(children) + (1 if inserting else 0):
        _fail(f"{op}: no node at path {path}")
    return children, last


def apply_document_operations(doc: dict, operations: list[dict]) -> dict:
    """Apply the ordered operations to a copy of `doc`. Raises ValidationError when one doesn't apply. Whether the
    result is a document the editor can open is checked when it's rendered."""
    for value in [doc, *(op[field] for op in operations for field in ("node", "patch") if field in op)]:
        problem = document_size_problem(value)
        if problem:
            _fail(problem)
    doc = deepcopy(doc)
    for op in operations:
        kind = op["op"]
        if kind == "update_page":
            if not isinstance(doc.get("attrs"), dict):
                doc["attrs"] = {}
            attrs = doc["attrs"]
            if not isinstance(attrs.get("page"), dict):
                attrs["page"] = {}
            _deep_merge(attrs["page"], deepcopy(op["patch"]))
            continue
        children, index = _parent_and_index(doc, op["path"], kind, inserting=kind == "insert_node")
        if kind == "replace_node":
            children[index] = deepcopy(op["node"])
        elif kind == "insert_node":
            children.insert(index, deepcopy(op["node"]))
        elif kind == "remove_node":
            children.pop(index)
        elif kind == "update_node_attrs":
            node = children[index]
            if not isinstance(node, dict):
                _fail(f"{kind}: no node at path {op['path']}")
            if not isinstance(node.get("attrs"), dict):
                node["attrs"] = {}
            _deep_merge(node["attrs"], deepcopy(op["patch"]))
    return doc
