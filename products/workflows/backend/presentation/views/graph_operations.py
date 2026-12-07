from copy import deepcopy
from typing import Any, NoReturn

from rest_framework import serializers

from products.messaging.backend.facade.api import email_document_size_problem
from products.workflows.backend.facade.content import deep_merge

# Surgical, id-addressed edits to a workflow graph (actions + edges). The caller sends a small,
# ordered list of operations instead of re-transmitting the whole graph; these are applied to the
# stored actions/edges and the result is validated + saved by the serializer. Pure functions here —
# no DB, no validation of config (that's HogFlowSerializer's job) and no structural validation
# (that's validate_graph) — so they're cheap to unit-test exhaustively.


def _edges_match(a: dict, b: dict) -> bool:
    return (
        a.get("from") == b.get("from")
        and a.get("to") == b.get("to")
        and a.get("type") == b.get("type")
        and a.get("index") == b.get("index")
    )


def _fail(message: str) -> NoReturn:
    raise serializers.ValidationError({"operations": message})


def _email_value(action: dict) -> Any:
    config = action.get("config")
    inputs = config.get("inputs") if isinstance(config, dict) else None
    email = inputs.get("email") if isinstance(inputs, dict) else None
    return email.get("value") if isinstance(email, dict) else None


def _email_document(action: dict) -> Any:
    value = _email_value(action)
    design = value.get("design") if isinstance(value, dict) else None
    document = design.get("emailDocument") if isinstance(design, dict) else None
    return document.get("doc") if isinstance(document, dict) else None


def _replace_email_document(action: dict, patch: dict, stored_doc: Any, stored_html: Any) -> None:
    doc = _email_document(patch)
    sent_html = _email_value(patch).get("html") if doc is not None else None
    # An empty html is a plain-text email, which a new document doesn't turn back into html.
    if doc is None or doc == stored_doc or sent_html == "" or sent_html not in (None, stored_html):
        return
    value = _email_value(action)
    if not isinstance(value, dict):
        return
    # A merge would keep the html of the old document, so the step would send the old email. A new document
    # replaces the old one whole, and the server renders html, text and design from it on save. Html sent back
    # unchanged belongs to the old document. The stored document sent back unchanged may be stale after an
    # old-editor edit, so it keeps the stored html.
    value.pop("html", None)
    value["design"] = {"emailDocument": {"doc": deepcopy(doc)}}


def apply_graph_operations(
    actions: list[dict], edges: list[dict], operations: list[dict]
) -> tuple[list[dict], list[dict]]:
    """Apply the ordered operations to copies of `actions`/`edges` and return the new graph. Does not
    mutate the inputs. Raises ValidationError on operations that can't be applied (unknown id, missing
    edge, duplicate id). Structural validity of the result is the caller's responsibility."""
    actions = deepcopy(actions)
    edges = deepcopy(edges)
    actions_by_id = {a.get("id"): a for a in actions}

    for op in operations:
        kind = op["op"]

        if kind == "update_action":
            action = actions_by_id.get(op["id"])
            if action is None:
                _fail(f"update_action: action '{op['id']}' not found")
            sent_doc = _email_document(op["patch"])
            if sent_doc is None:
                deep_merge(action, op["patch"])
                continue
            problem = (
                email_document_size_problem({"doc": sent_doc}, check_size=False)
                if isinstance(sent_doc, dict | list)
                else None
            )
            if problem:
                _fail(f"update_action: {problem}")
            stored_doc = deepcopy(_email_document(action))
            stored_value = _email_value(action)
            stored_html = stored_value.get("html") if isinstance(stored_value, dict) else None
            deep_merge(action, op["patch"])
            _replace_email_document(action, op["patch"], stored_doc, stored_html)

        elif kind == "add_action":
            new_action = op["action"]
            new_id = new_action.get("id")
            if not new_id:
                _fail("add_action: action is missing an 'id'")
            if new_id in actions_by_id:
                _fail(f"add_action: action id '{new_id}' already exists")
            new_doc = _email_document(new_action)
            if isinstance(new_doc, dict | list) and (
                problem := email_document_size_problem({"doc": new_doc}, check_size=False)
            ):
                _fail(f"add_action: {problem}")
            actions.append(new_action)
            actions_by_id[new_id] = new_action
            for edge in op.get("edges") or []:
                edges.append(dict(edge))

        elif kind == "remove_action":
            target_id = op["id"]
            if target_id not in actions_by_id:
                _fail(f"remove_action: action '{target_id}' not found")
            # Reroute incoming edges to the removed node's first outgoer, then drop edges touching it
            # — mirrors the web builder's onNodesDelete so a removed middle node doesn't orphan its tail.
            outgoers = [e["to"] for e in edges if e.get("from") == target_id]
            first_outgoer = outgoers[0] if outgoers else None
            if first_outgoer is not None:
                for edge in edges:
                    if edge.get("to") == target_id:
                        edge["to"] = first_outgoer
            edges = [e for e in edges if e.get("from") != target_id and e.get("to") != target_id]
            actions = [a for a in actions if a.get("id") != target_id]
            del actions_by_id[target_id]

        elif kind == "add_edge":
            edges.append(dict(op["edge"]))

        elif kind == "remove_edge":
            target_edge = op["edge"]
            remaining = [e for e in edges if not _edges_match(e, target_edge)]
            if len(remaining) == len(edges):
                _fail("remove_edge: no matching edge found")
            edges = remaining

        elif kind == "replace_action_edges":
            target_id = op["id"]
            if target_id not in actions_by_id:
                _fail(f"replace_action_edges: action '{target_id}' not found")
            # Replace only the node's *outgoing* edges (the rewire-branches use case). Incoming edges are
            # left intact so a caller who sends just the new branches can't accidentally orphan the node.
            edges = [e for e in edges if e.get("from") != target_id]
            edges.extend(dict(e) for e in op["edges"])

    return actions, edges
