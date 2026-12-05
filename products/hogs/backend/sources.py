import re
import json
from collections.abc import Iterator
from uuid import UUID, uuid5

from django.db import transaction

from pydantic import JsonValue
from rest_framework.exceptions import APIException, NotFound, ValidationError

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models import Team, User
from posthog.models.integration.gitlab import GitLabIntegration
from posthog.models.integration.jira import JiraIntegration
from posthog.models.integration.linear import LinearIntegration
from posthog.models.integration.model import Integration
from posthog.models.integration.slack import SlackIntegration

from products.hogs.backend.facade.contracts import ServerSearch, SourceCandidate, SourceProvider, SourceServer
from products.hogs.backend.replication import apply_command
from products.hogs.backend.scouts import bound_topic
from products.mcp_store.backend.facade import api as mcp_store
from products.mcp_store.backend.facade.contracts import ConnectorCallOutcome, ConnectorTool

POSTHOG_KINDS = {
    "dashboard": "dashboard",
    "insight": "insight",
    "feature_flag": "flag",
    "experiment": "experiment",
    "cohort": "cohort",
    "survey": "survey",
    "notebook": "notebook",
    "action": "action",
    "event_definition": "event",
}
LIST_LIMIT = 2000
PROVIDER_NAMES = {"slack": "Slack", "linear": "Linear", "jira": "Jira", "gitlab": "GitLab"}


class ProviderUnavailable(APIException):
    status_code = 424
    default_code = "provider_unavailable"


def _label(result: dict) -> str:
    fields = result.get("extra_fields") or {}
    return str(fields.get("name") or fields.get("title") or fields.get("key") or result["result_id"])


def _detail(result: dict) -> str:
    fields = result.get("extra_fields") or {}
    if result["type"] == "feature_flag" and fields.get("name") and fields.get("key"):
        return str(fields["name"])
    return ""


def _posthog_candidate(result: dict[str, JsonValue]) -> SourceCandidate | None:
    kind = POSTHOG_KINDS.get(result.get("type", ""))
    if kind is None:
        return None
    fields = result.get("extra_fields") or {}
    label = str(fields["key"]) if result["type"] == "feature_flag" and fields.get("key") else _label(result)
    return SourceCandidate(
        connection="posthog", kind=kind, key=str(result["result_id"]), label=label, detail=_detail(result)
    )


def posthog_search_entities(kinds: list[str]) -> list[str]:
    return sorted(entity for entity, kind in POSTHOG_KINDS.items() if not kinds or kind in kinds)


def posthog_candidates(results: list[dict[str, JsonValue]]) -> list[SourceCandidate]:
    return [c for c in map(_posthog_candidate, results) if c is not None]


def _connected(team_id: int) -> list[Integration]:
    return list(Integration.objects.filter(team_id=team_id, kind__in=PROVIDER_NAMES).order_by("kind", "id"))


def source_providers(team_id: int) -> list[SourceProvider]:
    return [
        SourceProvider(id=integration.pk, provider=integration.kind, name=PROVIDER_NAMES[integration.kind])
        for integration in _connected(team_id)
    ]


def _list(integration: Integration) -> list[SourceCandidate]:
    if integration.kind == "slack":
        channels = SlackIntegration(integration, source="hogs_sources").list_public_channels()
        return [
            SourceCandidate(
                connection="slack", kind="channel", key=c["id"], label=f"#{c['name']}", detail="Public channel"
            )
            for c in channels
        ]
    if integration.kind == "linear":
        body = LinearIntegration(integration).query("{ teams { nodes { id name } } }")
        if body.get("errors"):
            raise ValueError(f"Linear refused the team list: {body['errors']}")
        teams = body["data"]["teams"]["nodes"]
        return [
            SourceCandidate(connection="linear", kind="team", key=t["id"], label=t["name"], detail="Team")
            for t in teams
        ]
    if integration.kind == "jira":
        projects = JiraIntegration(integration).list_projects()
        return [
            SourceCandidate(connection="jira", kind="project", key=p["key"], label=p["name"], detail=p["key"])
            for p in projects
        ]
    if integration.kind == "gitlab":
        projects = GitLabIntegration(integration).list_projects()
        return [
            SourceCandidate(connection="gitlab", kind="project", key=p.path_with_namespace, label=p.path_with_namespace)
            for p in projects
        ]
    return []


def provider_candidates(team_id: int, integration_id: int) -> list[SourceCandidate]:
    integration = next((i for i in _connected(team_id) if i.pk == integration_id), None)
    if integration is None:
        raise NotFound("This connection is not available in this project.")
    try:
        return _list(integration)[:LIST_LIMIT]
    except Exception as error:
        capture_exception(error)
        raise ProviderUnavailable(
            f"Couldn’t load from {PROVIDER_NAMES[integration.kind]}. Reconnect it in PostHog, then try again."
        ) from error


@transaction.atomic
def add_topic_source(
    *, team: Team, user: User, task_id: UUID, topic_id: UUID, connection: str, kind: str, key: str, label: str
) -> SourceCandidate:
    if connection == "github" and kind == "repository":
        raise ValidationError("A person must approve each repository. Return its full name in suggested_repository.")
    topic = bound_topic(team, user, task_id, topic_id)
    source = {
        "id": str(uuid5(topic.pk, f"source:{connection}:{kind}:{key}")),
        "connection": connection,
        "kind": kind,
        "key": key,
        "label": label,
    }
    apply_command(
        topic.team_id,
        topic.owner,
        uuid5(topic.pk, f"source-command:{connection}:{kind}:{key}"),
        topic.pk,
        {"kind": "AddContextSource", "source": source, "by_agent": True},
    )
    return SourceCandidate(connection=connection, kind=kind, key=key, label=label)


SEARCH_VERBS = {"search", "find"}
TEXT_ARGUMENTS = ("query", "q", "search", "term", "text", "keyword", "keywords")
TITLE_FIELDS = ("title", "name", "displayName", "display_name", "subject", "summary")
KEY_FIELDS = ("id", "key", "identifier", "url", "contentUrl", "content_url", "uri", "html_url", "web_url", "permalink")
URL_FIELDS = ("url", "contentUrl", "content_url", "html_url", "web_url", "permalink", "uri")
KIND_FIELDS = ("type", "object", "kind")
SERVER_RESULTS = 40
PREFERRED_SEARCH_TOOLS = {
    "mcp.notion.com": "notion-search",
    "mcp.linear.app": "list_issues",
    "mcp.atlassian.com": "search",
    "mcp.slack.com": "slack_search_channels",
    "learn.microsoft.com": "microsoft_docs_search",
}


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64] or "server"


@frozen
class _SearchTool:
    name: str
    argument: str


def _text_argument(tool: ConnectorTool) -> str | None:
    properties = (tool.input_schema or {}).get("properties") or {}
    return next((a for a in TEXT_ARGUMENTS if a in properties), None)


def _search_tool(tools: list[ConnectorTool], host: str = "") -> _SearchTool | None:
    preferred = next((t for t in tools if t.name == PREFERRED_SEARCH_TOOLS.get(host)), None)
    if preferred is not None and (argument := _text_argument(preferred)) is not None:
        return _SearchTool(name=preferred.name, argument=argument)
    found: list[tuple[int, int, str, str]] = []
    for tool in tools:
        words = set(re.split(r"[^a-z]+", tool.name.lower()))
        if not words & SEARCH_VERBS:
            continue
        required = (tool.input_schema or {}).get("required") or []
        argument = _text_argument(tool)
        if argument is None or any(name != argument for name in required):
            continue
        found.append((len(required), len(tool.name), tool.name, argument))
    if not found:
        return None
    _, _, name, argument = min(found)
    return _SearchTool(name=name, argument=argument)


def source_servers(team_id: int, user_id: int) -> list[SourceServer]:
    names = {i.id: i.name for i in mcp_store.get_active_installations(team_id, user_id, include_shared=True)}
    servers = []
    for host in mcp_store.member_server_hosts(team_id, user_id):
        installation = mcp_store.member_installation_for_host(team_id, user_id, host)
        if installation is None or str(installation.id) not in names:
            continue
        tool = _search_tool(mcp_store.member_server_tools(team_id, user_id, host) or [], host)
        name = names[str(installation.id)]
        servers.append(
            SourceServer(
                host=host,
                name=name,
                connection=_slug(name),
                installation_id=str(installation.id),
                tool=tool.name if tool else None,
            )
        )
    return sorted(servers, key=lambda s: s.name.lower())


def _payloads(outcome: ConnectorCallOutcome) -> list[object]:
    payloads = [outcome.structured_content] if outcome.structured_content is not None else []
    for block in outcome.content:
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            try:
                payloads.append(json.loads(block["text"]))
            except ValueError:
                continue
    return payloads


def _record_lists(value: object, depth: int = 0) -> Iterator[list[dict]]:
    if depth > 4:
        return
    if isinstance(value, list) and any(isinstance(item, dict) for item in value):
        yield [item for item in value if isinstance(item, dict)]
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    for child in children:
        if isinstance(child, dict | list):
            yield from _record_lists(child, depth + 1)


def _text(record: dict, fields: tuple[str, ...]) -> str:
    return next(
        (str(record[f]).strip() for f in fields if isinstance(record.get(f), str | int) and str(record[f]).strip()), ""
    )


def server_items(outcome: ConnectorCallOutcome, connection: str) -> list[SourceCandidate]:
    for payload in _payloads(outcome):
        for records in _record_lists(payload):
            items: dict[str, SourceCandidate] = {}
            for record in records:
                label, key = _text(record, TITLE_FIELDS), _text(record, KEY_FIELDS)
                is_url = key.startswith(("http://", "https://"))
                if is_url:
                    key = key.split("#", 1)[0]
                if not label or not key or key in items:
                    continue
                kind = _text(record, KIND_FIELDS).lower() or ("page" if is_url else "")
                items[key] = SourceCandidate(
                    connection=connection,
                    kind=kind if re.fullmatch(r"[a-z_ -]{2,30}", kind) else "item",
                    key=key[:300],
                    label=label[:200],
                    detail=_text(record, URL_FIELDS).split("#", 1)[0].removeprefix("https://")[:300],
                )
            if items:
                return list(items.values())[:SERVER_RESULTS]
    return []


def search_server(team_id: int, user_id: int, host: str, query: str) -> ServerSearch:
    server = next((s for s in source_servers(team_id, user_id) if s.host == host), None)
    if server is None:
        raise NotFound("This server is not connected.")
    tools = mcp_store.member_server_tools(team_id, user_id, host) or []
    chosen = _search_tool(tools, host)
    if chosen is None:
        return ServerSearch(status="no_search", detail="", tool=None, items=[])
    tool = chosen.name
    if not query.strip():
        return ServerSearch(status="ok", detail="", tool=tool, items=[])
    outcome = mcp_store.call_member_server_tool(
        team_id, user_id, host, tool, {chosen.argument: query.strip()}, actor_label="Hogs source picker"
    )
    if outcome.status != "ok":
        return ServerSearch(status=outcome.status, detail=outcome.detail, tool=tool, items=[])
    if outcome.is_error:
        return ServerSearch(status="upstream_error", detail=f"{server.name} returned an error.", tool=tool, items=[])
    items = server_items(outcome, server.connection)
    has_text = bool(outcome.content or outcome.structured_content)
    status = "ok" if items or not has_text or _payloads(outcome) else "unreadable"
    return ServerSearch(status=status, detail="", tool=tool, items=items)
