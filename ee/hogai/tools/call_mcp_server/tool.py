from __future__ import annotations

import json
from typing import Literal, Self

import structlog
from pydantic import BaseModel, Field, ValidationError

from posthog.schema import AssistantTool

from posthog.models import Team, User
from posthog.sync import database_sync_to_async

from products.mcp_store.backend.facade.api import mcp_url_origin
from products.mcp_store.backend.oauth import TokenRefreshError, TokenRefreshRejectedError, is_token_expiring
from products.mcp_store.backend.url_policy import check_mcp_url_policy

from ee.hogai.context.context import AssistantContextManager
from ee.hogai.tool import MaxTool
from ee.hogai.tool_errors import MaxToolFatalError, MaxToolRetryableError
from ee.hogai.utils.types.base import AssistantState, NodePath

from .installations import (
    _build_server_headers,
    _get_cached_tools,
    _get_installations,
    _get_tool_approval_states,
    _get_unlisted_tool_state,
    _refresh_token_sync,
)
from .mcp_client import MCPClient, MCPClientError

_APPROVAL_DEFAULT = "needs_approval"

logger = structlog.get_logger(__name__)


class MCPToolProperty(BaseModel, extra="ignore"):
    type: str | list[str] = "any"
    description: str = ""

    @property
    def type_display(self) -> str:
        if isinstance(self.type, list):
            return " | ".join(self.type)
        return self.type


class MCPToolInputSchema(BaseModel, extra="ignore"):
    properties: dict[str, MCPToolProperty] = Field(default_factory=dict)
    required: list[str] = Field(default_factory=list)


class MCPToolDefinition(BaseModel, extra="ignore"):
    name: str
    description: str = "No description"
    inputSchema: MCPToolInputSchema = Field(default_factory=MCPToolInputSchema)

    def format_for_llm(self) -> str:
        if not self.inputSchema.properties:
            params_str = "    (no parameters)"
        else:
            parts = []
            for param_name, param_info in self.inputSchema.properties.items():
                req = " (required)" if param_name in self.inputSchema.required else ""
                parts.append(f"    - {param_name}: {param_info.type_display}{req} — {param_info.description}")
            params_str = "\n".join(parts)
        return f"- **{self.name}**: {self.description}\n  Parameters:\n{params_str}"


def _server_name(inst: dict) -> str:
    return inst.get("display_name") or mcp_url_origin(inst["url"])


class CallMCPServerToolArgs(BaseModel):
    server_id: str = Field(
        description="server_id of the installed MCP server to call, as listed in the tool description"
    )
    tool_name: str = Field(
        description="Name of the tool to invoke on the server, or '__list_tools__' to discover available tools"
    )
    arguments: dict = Field(default_factory=dict, description="Arguments to pass to the tool")


class CallMCPServerTool(MaxTool):
    name: Literal[AssistantTool.CALL_MCP_SERVER] = AssistantTool.CALL_MCP_SERVER
    description: str = "No MCP servers installed."
    args_schema: type[BaseModel] = CallMCPServerToolArgs

    _installations: list
    _installations_by_id: dict[str, dict]
    _server_headers: dict[str, dict[str, str]]
    # {server_id: {tool_name: effective_state}} — lazily populated via
    # _get_approval_states so every path holds gateway-policy-resolved states.
    _approval_cache: dict[str, dict[str, str]]

    @classmethod
    async def create_tool_class(
        cls,
        *,
        team: Team,
        user: User,
        node_path: tuple[NodePath, ...] | None = None,
        state: AssistantState | None = None,
        config=None,
        context_manager: AssistantContextManager | None = None,
    ) -> Self:
        installations = await database_sync_to_async(_get_installations)(team, user)

        if not installations:
            description = "No MCP servers are installed. This tool is not available."
        else:
            server_lines = "\n".join(f"- {_server_name(inst)} (server_id: {inst['id']})" for inst in installations)
            description = (
                "Call a tool on a user-installed MCP server. "
                "The user has the following MCP servers installed:\n"
                f"{server_lines}\n\n"
                "To discover what tools a server offers, call this with tool_name='__list_tools__' "
                "and the server_id. Then use the returned tool definitions to make actual tool calls."
            )

        instance = cls(
            team=team,
            user=user,
            node_path=node_path,
            state=state,
            config=config,
            context_manager=context_manager,
            description=description,
        )
        instance._installations = installations
        instance._installations_by_id = {str(inst["id"]): inst for inst in installations}
        instance._server_headers = _build_server_headers(installations)
        instance._approval_cache = {}
        return instance

    async def _get_approval_states(self, server_id: str) -> dict[str, str]:
        cached = self._approval_cache.get(server_id)
        if cached is not None:
            return cached
        inst = self._get_installation(server_id)
        states = await database_sync_to_async(_get_tool_approval_states)(
            server_id,
            self._team.id,
            inst.get("gateway_server_id"),
            self._user,
        )
        self._approval_cache[server_id] = states
        return states

    async def _resolve_approval_state(self, server_id: str, tool_name: str) -> str:
        states = await self._get_approval_states(server_id)
        if tool_name in states:
            return states[tool_name]
        inst = self._get_installation(server_id)
        gateway_server_id = inst.get("gateway_server_id")
        state = await database_sync_to_async(_get_unlisted_tool_state)(
            server_id, self._team.id, gateway_server_id, self._user, tool_name
        )
        states[tool_name] = state
        return state

    async def is_dangerous_operation(
        self, *, server_id: str, tool_name: str, arguments: dict | None = None, **_kwargs
    ) -> bool:
        # Tool discovery should never require approval
        if tool_name == "__list_tools__":
            return False
        # Unknown server_id will be rejected by _validate_server during
        # execution; don't gate approval on it.
        if server_id not in self._installations_by_id:
            return False
        state = await self._resolve_approval_state(server_id, tool_name)
        return state == "needs_approval"

    async def format_dangerous_operation_preview(
        self, *, server_id: str, tool_name: str, arguments: dict | None = None, **_kwargs
    ) -> str:
        inst = self._installations_by_id.get(server_id)
        display = _server_name(inst) if inst else server_id
        if arguments:
            try:
                args_str = json.dumps(arguments, indent=2, default=str)
            except (TypeError, ValueError):
                args_str = repr(arguments)
            args_block = f"\n\n```json\n{args_str}\n```"
        else:
            args_block = "\n\n*(no arguments)*"
        return f"PostHog AI wants to call **{tool_name}** on **{display}**.{args_block}"

    async def _arun_impl(self, server_id: str, tool_name: str, arguments: dict | None = None) -> tuple[str, None]:
        self._validate_server(server_id)

        # Use per-installation cache for `__list_tools__` if available to avoid unnecessary server calls and token refreshes.
        if tool_name == "__list_tools__":
            cached = await self._get_cached_tool_list(server_id)
            if cached is not None:
                return cached, None

        await self._try_proactive_token_refresh(server_id)

        try:
            result = await self._call_server(server_id, tool_name, arguments)
            return result, None
        except MCPClientError as e:
            raise MaxToolRetryableError(f"MCP server error: {e}")

    async def _get_cached_tool_list(self, server_id: str) -> str | None:
        """Return a formatted tool list from Postgres, or None if the cache is empty."""
        rows = await database_sync_to_async(_get_cached_tools)(server_id)
        if not rows:
            return None
        # Resolve through the gateway policy engine (and warm the shared cache),
        # never the raw per-installation flags — a team ceiling or org rule must
        # gate the cached list exactly like a fresh tools/list.
        approval_states = await self._get_approval_states(server_id)
        return self._format_tool_list(server_id, rows, approval_states)

    async def _call_server(self, server_id: str, tool_name: str, arguments: dict | None) -> str:
        try:
            return await self._attempt_call(server_id, tool_name, arguments)
        except MCPClientError as e:
            # Only a 401 means the server rejected the credentials, and a rejected refresh takes the installation
            # out of service until the user reconnects.
            if e.status_code != 401:
                raise
            await self._refresh_auth(server_id)
            return await self._attempt_call(server_id, tool_name, arguments)

    async def _attempt_call(self, server_id: str, tool_name: str, arguments: dict | None) -> str:
        inst = self._get_installation(server_id)
        client = MCPClient(inst["url"], headers=self._server_headers.get(server_id), team_id=self._team.id)
        try:
            # We build up and tear down the client session with every request.
            # This lets us use the same code in cloud, our backend, and when proxying via the server.
            await client.initialize()
            return await self._execute_mcp_call(client, server_id, tool_name, arguments)
        finally:
            await client.close()

    async def _execute_mcp_call(self, client: MCPClient, server_id: str, tool_name: str, arguments: dict | None) -> str:
        if tool_name == "__list_tools__":
            return await self._get_tool_list(client, server_id)
        else:
            return await self._call_tool(client, server_id, tool_name, arguments)

    async def _get_tool_list(self, client: MCPClient, server_id: str) -> str:
        raw_tools = await client.list_tools()
        if not raw_tools:
            return "This MCP server has no tools available."
        approval_states = await self._get_approval_states(server_id)
        return self._format_tool_list(server_id, raw_tools, approval_states)

    def _format_tool_list(self, server_id: str, raw_tools: list[dict], approval_states: dict[str, str]) -> str:
        tools: list[MCPToolDefinition] = []
        hidden_do_not_use = 0
        needs_approval_names: list[str] = []
        for raw in raw_tools:
            try:
                tool = MCPToolDefinition.model_validate(raw)
            except ValidationError:
                logger.warning("Skipping malformed tool definition from MCP server", installation_id=server_id, raw=raw)
                continue
            state = approval_states.get(tool.name, _APPROVAL_DEFAULT)
            if state == "do_not_use":
                # Invisible to the agent — matches the `do_not_use` semantics in the proxy path.
                hidden_do_not_use += 1
                continue
            if state == "needs_approval":
                needs_approval_names.append(tool.name)
            tools.append(tool)

        if not tools:
            return "This MCP server has no tools available."

        formatted = "\n\n".join(t.format_for_llm() for t in tools)
        notes: list[str] = []
        if needs_approval_names:
            notes.append(
                "The following tools require explicit user approval before each call; the user will be "
                "prompted when you invoke them: " + ", ".join(sorted(needs_approval_names))
            )
        if hidden_do_not_use:
            notes.append(f"{hidden_do_not_use} tool(s) on this server were hidden because the user disabled them.")
        footer = ("\n\n" + "\n".join(notes)) if notes else ""
        name = _server_name(self._get_installation(server_id))
        return f"Tools available on {name}:\n\n{formatted}{footer}"

    async def _call_tool(self, client: MCPClient, server_id: str, tool_name: str, arguments: dict | None) -> str:
        inst = self._get_installation(server_id)
        state = await self._resolve_approval_state(server_id, tool_name)
        if state == "do_not_use":
            raise MaxToolFatalError(
                f"Tool '{tool_name}' on {_server_name(inst)} has been disabled by the user. "
                "It cannot be called. Choose a different tool or explain the limitation."
            )
        # needs_approval is handled earlier via `is_dangerous_operation` + LangGraph
        # interrupt; by the time we reach _call_tool we've already been approved.
        # Basic audit trail for who exercises which installation (especially
        # shared credentials), mirroring the proxy path. Metadata only —
        # never arguments or results.
        logger.info(
            "mcp_store max tool call",
            team_id=self._team.id,
            installation_id=server_id,
            scope=inst.get("scope", "personal"),
            user_id=self._user.id,
            tool_name=tool_name,
        )
        return await client.call_tool(tool_name, arguments or {})

    def _validate_server(self, server_id: str) -> None:
        inst = self._installations_by_id.get(server_id)
        if inst is None:
            installed = ", ".join(
                f"{_server_name(installed)} (server_id: {installed_id})"
                for installed_id, installed in self._installations_by_id.items()
            )
            raise MaxToolFatalError(
                f"server_id '{server_id}' is not one of the user's installed MCP servers. "
                f"Installed servers: {installed or 'none'}"
            )
        allowed, error = check_mcp_url_policy(inst["url"], self._team.id)
        if not allowed:
            raise MaxToolFatalError(f"MCP server {_server_name(inst)} blocked by security policy")

    async def _try_proactive_token_refresh(self, server_id: str) -> None:
        inst = self._get_installation(server_id)
        sensitive = inst.get("sensitive_configuration") or {}
        # Without a refresh token, refresh_installation_token flags the installation for re-authentication.
        if not sensitive.get("refresh_token") or not is_token_expiring(sensitive):
            return
        try:
            await self._refresh_token_for_server(server_id)
        except Exception:
            logger.warning("Proactive token refresh failed, continuing with current token", installation_id=server_id)

    async def _refresh_auth(self, server_id: str) -> None:
        name = _server_name(self._get_installation(server_id))
        try:
            await self._refresh_token_for_server(server_id)
        except TokenRefreshRejectedError:
            raise MaxToolFatalError(
                f"Authentication failed for {name} and token refresh failed. "
                "Ask the user to re-authenticate with this MCP server in the MCP store settings page."
            )
        except TokenRefreshError:
            raise MaxToolRetryableError(f"Authentication failed for {name} and token refresh failed. Try again.")

    async def _refresh_token_for_server(self, server_id: str) -> None:
        inst = self._get_installation(server_id)
        updated = await database_sync_to_async(_refresh_token_sync)(inst)

        inst["sensitive_configuration"] = updated
        self._server_headers.setdefault(server_id, {}).update({"Authorization": f"Bearer {updated['access_token']}"})

    def _get_installation(self, server_id: str) -> dict:
        inst = self._installations_by_id.get(server_id)
        if not inst:
            raise MaxToolFatalError(f"No installation found for server_id '{server_id}'")
        return inst
