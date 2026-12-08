from urllib.parse import urlencode

from rest_framework.exceptions import ValidationError

from products.hogs.backend.models import Topic
from products.hogs.backend.topic_domain.rules import permission_choice
from products.mcp_store.backend.facade.api import member_server_statuses
from products.mcp_store.backend.facade.contracts import MemberServerStatus

BACKGROUND_AGENTS = {"watches": "scout", "routines": "workflow"}


def _is_selected(topic: Topic, row: MemberServerStatus) -> bool:
    return bool(
        row.state == "connected"
        and row.gateway_server_id
        and permission_choice(topic.state, f"connector:{row.gateway_server_id}:foreground")[0] != "Deny"
        and topic.state.get("mcp_selections", {}).get(row.gateway_server_id) == row.installation_id
    )


def list_member_connectors(topic: Topic) -> tuple[MemberServerStatus, ...]:
    return member_server_statuses(topic.team_id, topic.owner_id)


def _href(topic: Topic, row: MemberServerStatus) -> str:
    project = topic.team.project_id
    if row.oauth_from_link and row.state in {"not_connected", "needs_reconnect"}:
        target = (
            {"installation_id": row.installation_id}
            if row.state == "needs_reconnect"
            else {"template_id": row.template_id}
        )
        query = urlencode({**target, "return_path": f"/project/{project}/hogs/{topic.pk}"})
        return f"/api/projects/{project}/mcp_server_installations/authorize/?{query}"
    if row.gateway_server_id:
        return f"/project/{project}/mcp-servers/server/{row.gateway_server_id}"
    return f"/project/{project}/settings/mcp-servers"


def permission_connector(topic: Topic, key: str, value: str, state: dict) -> str:
    row = next(
        (
            row
            for row in list_member_connectors(topic)
            if key == f"connector:{row.gateway_server_id}:foreground" and row.gateway_server_id
        ),
        None,
    )
    if row is None or row.state != "connected":
        raise ValidationError("Choose a connected service.")
    selections = state.setdefault("mcp_selections", {})
    if value == "Allow":
        selections[row.gateway_server_id] = row.installation_id
    else:
        selections.pop(row.gateway_server_id, None)
    return row.name


def status(topic: Topic, rows: tuple[MemberServerStatus, ...] | None = None) -> list[dict]:
    result = []
    for row in list_member_connectors(topic) if rows is None else rows:
        selected = _is_selected(topic, row)
        usable_by = ["chat", "tasks"] if selected else []
        if selected:
            usable_by.extend(use for use, agent in BACKGROUND_AGENTS.items() if agent in row.team_grants)
        result.append(
            {
                "id": row.id,
                "name": row.name,
                "state": row.state,
                "usable_by": usable_by,
                "href": _href(topic, row),
            }
        )
    return result


def installation_ids(topic: Topic, person_started: bool) -> tuple[str, ...]:
    if not person_started or not topic.state.get("mcp_selections"):
        return ()
    return tuple(
        sorted(
            row.installation_id
            for row in list_member_connectors(topic)
            if row.installation_id and _is_selected(topic, row)
        )
    )


def snapshot(ids: tuple[str, ...] = ()) -> dict:
    return {"config_snapshot": {"connectors": {"mcp_installation_ids": list(ids)}}}


def watch_server_ids(topic: Topic, requested: tuple[str, ...]) -> list[str]:
    if not requested:
        return []
    allowed = {row["id"] for row in status(topic) if "watches" in row["usable_by"]}
    if not set(requested) <= allowed:
        raise ValidationError("Ask the person to let this watch use the connection before you set it up.")
    return sorted(set(requested))


def request_connection(topic: Topic, server_id: str | None, name: str, use: str) -> dict | None:
    rows = list_member_connectors(topic)
    if server_id:
        row = next((row for row in rows if row.id == server_id), None)
    else:
        matches = [row for row in rows if name.casefold() == row.name.casefold() or name == row.template_id]
        row = matches[0] if len(matches) == 1 else None
    if row is None:
        raise ValidationError("Choose a service from the connection status list.")
    if row.state == "not_enabled_in_project":
        raise ValidationError("Ask a project admin to enable this service before requesting a connection.")
    agent = BACKGROUND_AGENTS.get(use)
    if (
        row.gateway_server_id
        and permission_choice(topic.state, f"connector:{row.gateway_server_id}:foreground")[0] == "Deny"
    ):
        raise ValidationError("This connection is blocked in Permissions.")
    if _is_selected(topic, row) and (agent is None or agent in row.team_grants):
        return None
    request = {
        "id": row.id,
        "name": row.name,
        "template": row.template_id,
        "use": use,
        "href": _href(topic, row),
        "gateway_server_id": row.gateway_server_id,
        "mode": ("grant" if agent else "select") if row.state == "connected" else "connect",
    }
    if request["mode"] == "grant":
        request["agent"] = agent
    return request


def confirm(topic: Topic, request: dict, *, grant: bool = False) -> dict | None:
    row = next(
        (
            row
            for row in list_member_connectors(topic)
            if row.id == request.get("id") or (request.get("template") and row.template_id == request["template"])
        ),
        None,
    )
    if row is None or row.state != "connected" or not row.gateway_server_id or not row.installation_id:
        raise ValidationError("Connect this service before continuing.")
    use = request.get("use", "chat")
    agent = BACKGROUND_AGENTS.get(use)
    if permission_choice(topic.state, f"connector:{row.gateway_server_id}:foreground")[0] == "Deny":
        raise ValidationError("This connection is blocked in Permissions.")
    if grant and agent not in row.team_grants:
        raise ValidationError("This service is not ready for background work. Check its access and tool permissions.")
    topic.state.setdefault("mcp_selections", {})[row.gateway_server_id] = row.installation_id
    if agent and agent not in row.team_grants:
        return request_connection(topic, row.id, row.name, use)
    return None
