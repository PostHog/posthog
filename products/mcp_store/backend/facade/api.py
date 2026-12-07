"""
Facade API for mcp_store.

This is the ONLY module other apps are allowed to import.
"""

import json
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

import structlog
from pydantic import JsonValue

from posthog.models.user import User
from posthog.models.user_integration import UserIntegration, slack_link_fits, slack_link_for
from posthog.organization_offboarding_types import OffboardingResource

from products.mcp_store.backend.agents import (
    BuiltInAgentKey,
    built_in_agent_key_for_task_origin,
    create_gateway_agent_token,
    credential_owner_eligible,
    eligible_credential_owners as eligible_credential_owners,
    find_built_in_agent,
    get_built_in_agent,
    is_builtin_agent_enforcement_enabled,
)
from products.mcp_store.backend.borrowed_credential import is_posthog_connection as is_posthog_connection
from products.mcp_store.backend.connector_approvals import (
    ConnectorApprovalBinding,
    consume_connector_approval,
    issue_connector_approval,
)
from products.mcp_store.backend.facade.contracts import (
    ActiveInstallation,
    ConnectorCallOutcome,
    ConnectorTool,
    MemberServerStatus,
    SandboxInstallations,
    UnconnectedTeamTool,
    UnmountedInstallation,
    UnmountedInstallationReason,
)
from products.mcp_store.backend.gateway import (
    agent_grant_owner_label,
    agent_grant_proxy_path,
    installation_for_agent_access,
    link_installation_to_gateway,
    reachable_agent_grants,
    server_disabled_reason,
)
from products.mcp_store.backend.models import (
    MCPAuthType,
    MCPGatewayServer,
    MCPMemberAutoConnectOptOut,
    MCPMemberServerRevocation,
    MCPServerInstallation,
    MCPServerInstallationTool,
    MCPServerTemplate,
    MCPServiceAccount,
    MCPServiceAccountServerAccess,
    TeamMCPGatewayConfig,
)
from products.mcp_store.backend.organization_offboarding import member_mcp_offboarding_resources
from products.mcp_store.backend.policy import (
    GatewayCaller,
    PolicyContext,
    is_read_only_connector_tool,
    legacy_state_for_caller,
)
from products.mcp_store.backend.proxy import (
    borrowed_refusal_detail,
    is_posthog_installation,
    record_tool_call_audit,
    resolve_call_decision,
    validate_installation_auth,
)
from products.mcp_store.backend.tasks import sync_installation_tools_task
from products.mcp_store.backend.tools import (
    ToolCallError as ToolCallError,
    ToolsFetchError as ToolsFetchError,
    call_upstream_tool,
    resync_installation_tools,
)

# Re-exported for the presentation layer (Hoglint's `presentation-uses-facade`
# rule): the single MCP URL policy entry point — shared SSRF
# validation, overridden only by the exact team-scoped internal allowlist.
from products.mcp_store.backend.url_policy import check_mcp_url_policy as check_mcp_url_policy

logger = structlog.get_logger(__name__)


def resolve_member_tool_states(
    installation_id: str,
    team_id: int,
    gateway_server_id: uuid.UUID | None,
    user_id: int | None = None,
    *,
    block_locked_approvals: bool = False,
) -> dict[str, str]:
    """Return a {tool_name: effective_state} map for an installation.

    States resolve through the gateway policy engine when the installation is
    registered with a gateway (org rules → team default → the user's scope);
    unregistered installations fall back to the cached per-tool approval state.
    Rows with `removed_at` set surface as `"do_not_use"` so the agent can't
    call them even if the cached approval state was previously `approved` —
    if the tool is gone upstream, it's gone. Callers resolve missing names
    through `resolve_member_unlisted_tool_state` before execution.

    With `block_locked_approvals`, a `needs_approval` state that an org rule
    locks surfaces as `"do_not_use"`. Use it for callers that approve calls
    on the member's behalf, because the member cannot approve a locked state."""
    rows = list(
        MCPServerInstallationTool.objects.filter(installation_id=installation_id).values(
            "tool_name", "annotations", "approval_state", "removed_at", "installation__user_id"
        )
    )
    owner_id = rows[0]["installation__user_id"] if rows else None

    if gateway_server_id is None or user_id is None:
        caller_owns_installation = user_id is not None and owner_id == user_id
        return {
            row["tool_name"]: (
                "do_not_use"
                if row["removed_at"]
                else legacy_state_for_caller(row["approval_state"], caller_owns_installation=caller_owns_installation)
            )
            for row in rows
        }

    context = PolicyContext(
        team_id=team_id,
        caller=GatewayCaller(kind="member", user_id=user_id),
        gateway_server_id=gateway_server_id,
        legacy_rows={row["tool_name"]: row["approval_state"] for row in rows if row["removed_at"] is None},
        installation_owner_id=owner_id,
    )
    resolved: dict[str, str] = {}
    for row in rows:
        if row["removed_at"]:
            resolved[row["tool_name"]] = "do_not_use"
        else:
            resolved[row["tool_name"]] = _member_tool_state(
                context, row["tool_name"], row["annotations"], block_locked_approvals=block_locked_approvals
            )
    return resolved


def resolve_member_unlisted_tool_state(
    installation_id: str,
    team_id: int,
    gateway_server_id: uuid.UUID | None,
    user_id: int,
    tool_name: str,
) -> str:
    """Re-list an unknown tool and refuse it unless the server advertises it."""
    installation = MCPServerInstallation.objects.filter(id=installation_id, team_id=team_id).first()
    if installation is None:
        return "do_not_use"
    tool = _registered_tool(installation, tool_name)
    if tool is None or tool.removed_at is not None:
        return "do_not_use"
    if gateway_server_id is None:
        return "do_not_use" if tool.approval_state == "do_not_use" else "needs_approval"
    context = PolicyContext(
        team_id=team_id,
        caller=GatewayCaller(kind="member", user_id=user_id),
        gateway_server_id=gateway_server_id,
        legacy_rows={},
        installation_owner_id=installation.user_id,
    )
    state = _member_tool_state(context, tool_name, tool.annotations, block_locked_approvals=True)
    return state if state == "do_not_use" else "needs_approval"


def _member_tool_state(
    context: PolicyContext,
    tool_name: str,
    annotations: dict[str, Any] | None,
    *,
    block_locked_approvals: bool,
) -> str:
    resolved = context.resolve(tool_name, annotations)
    if block_locked_approvals and resolved.locked and resolved.state == "needs_approval":
        return "do_not_use"
    return resolved.state


def unauthorized_installation_ids(team_id: int, user_id: int, candidate_ids: Iterable[str]) -> list[str]:
    """Return the subset of `candidate_ids` the caller must REJECT — installation
    ids not owned by this (team, user). Ownership is keyed by `(team_id, user_id)`
    because `MCPServerInstallation` is user-scoped: an installation's stored bearer
    belongs to the user who connected it. Callers use this to authorize a *reference*
    to a shared connection (e.g. `spec.mcps[].connection`) so a user can't point an
    agent at a teammate's stored credential by guessing its UUID.

    Ownership-only — does not filter on enabled/ready state. An id that is invalid,
    unknown, or owned by someone else is returned as unauthorized, so callers fail
    closed by rejecting any id this returns.
    """
    candidates = [str(c) for c in candidate_ids if c]
    if not candidates:
        return []
    parsed: dict[str, uuid.UUID | None] = {}
    for c in candidates:
        try:
            parsed[c] = uuid.UUID(c)
        except (ValueError, TypeError):
            parsed[c] = None
    owned = {
        str(r)
        for r in MCPServerInstallation.objects.filter(
            team_id=team_id,
            user_id=user_id,
            id__in=[u for u in parsed.values() if u is not None],
        ).values_list("id", flat=True)
    }
    return [c for c, u in parsed.items() if u is None or str(u) not in owned]


def _resolve_name(installation: MCPServerInstallation) -> str:
    if installation.display_name:
        return installation.display_name
    if installation.template and installation.template.name:
        return installation.template.name
    return installation.url


def _resolve_description(installation: MCPServerInstallation) -> str:
    if installation.description:
        return installation.description
    if installation.template and installation.template.description:
        return installation.template.description
    return ""


def _is_oauth_ready(installation: MCPServerInstallation) -> bool:
    if installation.auth_type != "oauth":
        return True
    sensitive = installation.sensitive_configuration or {}
    if sensitive.get("needs_reauth"):
        return False
    if not installation.upstream_access_token():
        return False
    return True


def _to_info(installation: MCPServerInstallation, team_id: int) -> ActiveInstallation:
    return ActiveInstallation(
        id=str(installation.id),
        name=_resolve_name(installation),
        proxy_path=f"/api/environments/{team_id}/mcp_server_installations/{installation.id}/proxy/",
        description=_resolve_description(installation),
        scope=installation.scope,
    )


@dataclass(frozen=True)
class _AgentRunMounts:
    mounts: list[tuple[MCPServiceAccountServerAccess, MCPServerInstallation]]
    unmounted: list[UnmountedInstallation]


def _agent_unmounted(
    server: MCPGatewayServer, scope: str, reason: UnmountedInstallationReason
) -> UnmountedInstallation:
    return UnmountedInstallation(id=str(server.id), name=server.name, scope=scope, reason=reason)


def _selected_servers_without_grants(
    team_id: int, allowed: set[str], granted_server_ids: set[str]
) -> list[UnmountedInstallation]:
    missing: list[uuid.UUID] = []
    for server_id in sorted(allowed - granted_server_ids):
        try:
            missing.append(uuid.UUID(server_id))
        except ValueError:
            continue
    if not missing:
        return []
    servers = MCPGatewayServer.objects.for_team(team_id).filter(id__in=missing).order_by("name", "id")
    return [
        _agent_unmounted(server, "team", "not_shared" if server.is_team_enabled else "server_disabled")
        for server in servers
    ]


def _mounts_for_agent_run(
    team_id: int,
    agent_account: MCPServiceAccount,
    credential_owner_id: int | None,
    allowed_gateway_server_ids: list[str] | None = None,
) -> _AgentRunMounts:
    """The (grant, credential) pairs this run mounts, and the servers it reached but could not mount.

    Health resolution runs before per-server precedence, not after. A grant only
    becomes a candidate once its credential still resolves, is enabled, sits on a
    server the team has left on, and (for OAuth) holds a usable token. Precedence
    is then applied over what survived, so a broken credential of the run's own
    owner falls out of the way of teammates' working team shares instead of
    suppressing them and mounting nothing for that server.

    Among the survivors of one server, the run's own credential owner wins
    outright, so the run acts through its own person's connection rather than
    borrowing one. Servers the owner has no working grant for mount every
    surviving team share side by side.

    That precedence is the default mount choice, not a gateway invariant: the
    agent catalog lists every reachable grant and the proxy's `credential_owner`
    query parameter lets a run name a teammate's team share instead. Selection
    is confined to the grants the run already reaches, so it never escalates.

    `allowed_gateway_server_ids` narrows the mounts to the listed gateway
    servers (a scout's per-scout selection). It gates every grant regardless of
    scope, so a run that passes it mounts exactly the selected servers and
    nothing else. None leaves mounts unfiltered; an empty list mounts nothing.

    A server is reported unmounted only when none of its grants survived, keyed
    by the gateway server rather than one credential, since any one working
    grant gives the run that server's tools. A selected server the run reaches
    no grant for at all is reported too, so a step that names a connector never
    runs without it silently.
    """
    allowed = {str(server_id) for server_id in allowed_gateway_server_ids or []}
    rows = (
        MCPServiceAccountServerAccess.objects.for_team(team_id)
        .filter(service_account=agent_account)
        .filter(reachable_agent_grants(team_id, credential_owner_id, service_account_id=agent_account.id))
        .select_related(
            "gateway_server",
            "installation__template",
            "installation__gateway_server",
            "installation__linked_user_integration",
            "user",
        )
        .order_by("created_at", "id")
    )

    healthy_by_server: dict[uuid.UUID, list[tuple[MCPServiceAccountServerAccess, MCPServerInstallation]]] = defaultdict(
        list
    )
    dropped_by_server: dict[uuid.UUID, UnmountedInstallation] = {}
    granted_server_ids: set[str] = set()
    for access in rows:
        if allowed_gateway_server_ids is not None and str(access.gateway_server_id) not in allowed:
            continue
        granted_server_ids.add(str(access.gateway_server_id))
        # The admin kill switch overrides grants: a server turned off for the
        # team is withheld from agents too.
        if not access.gateway_server.is_team_enabled:
            dropped_by_server[access.gateway_server_id] = _agent_unmounted(
                access.gateway_server, access.scope, "server_disabled"
            )
            continue
        # Same resolution the gateway proxy and the API serializers use, so a
        # grant whose credential drifted off its team, server, or owner is
        # dropped here too instead of being mounted into the sandbox.
        installation = installation_for_agent_access(access)
        if installation is None or not installation.is_enabled or not _is_oauth_ready(installation):
            owns_grant = credential_owner_id is not None and access.user_id == credential_owner_id
            if owns_grant or access.gateway_server_id not in dropped_by_server:
                dropped_by_server[access.gateway_server_id] = _agent_unmounted(
                    access.gateway_server,
                    access.scope,
                    "needs_reconnect" if owns_grant else "teammate_needs_reconnect",
                )
            continue
        if is_posthog_installation(installation):
            # The gateway refuses every agent call on a PostHog connection, so mounting it gives the run a dead server.
            dropped_by_server.setdefault(
                access.gateway_server_id, _agent_unmounted(access.gateway_server, access.scope, "owner_only")
            )
            continue
        healthy_by_server[access.gateway_server_id].append((access, installation))

    mounts: list[tuple[MCPServiceAccountServerAccess, MCPServerInstallation]] = []
    for server_mounts in healthy_by_server.values():
        own = (
            [(access, installation) for access, installation in server_mounts if access.user_id == credential_owner_id]
            if credential_owner_id
            else []
        )
        mounts.extend(own or server_mounts)
    unmounted = [entry for server_id, entry in dropped_by_server.items() if server_id not in healthy_by_server]
    if allowed_gateway_server_ids is not None:
        unmounted.extend(_selected_servers_without_grants(team_id, allowed, granted_server_ids))
    return _AgentRunMounts(mounts=mounts, unmounted=unmounted)


def _agent_installation_infos(
    agent_account: MCPServiceAccount,
    mounts: list[tuple[MCPServiceAccountServerAccess, MCPServerInstallation]],
    credential_owner_id: int | None,
    may_run_write_tools: bool,
) -> list[ActiveInstallation]:
    if not mounts:
        return []
    proxy_token = create_gateway_agent_token(
        agent_account, credential_owner_id=credential_owner_id, may_run_write_tools=may_run_write_tools
    )
    mounts_per_server = Counter(access.gateway_server_id for access, _installation in mounts)

    infos: list[ActiveInstallation] = []
    for access, installation in mounts:
        name = _resolve_name(installation)
        if mounts_per_server[access.gateway_server_id] > 1:
            # Sandboxes key MCP servers by name, so two members' credentials for
            # the same server need distinct ones.
            name = f"{name} ({agent_grant_owner_label(access)})"
        infos.append(
            ActiveInstallation(
                id=str(installation.id),
                name=name,
                proxy_path=agent_grant_proxy_path(access),
                scope=installation.scope,
                proxy_token=proxy_token,
            )
        )
    return infos


def get_active_installations(team_id: int, user_id: int, *, include_shared: bool = False) -> list[ActiveInstallation]:
    """Return active, ready-to-use MCP installations a user can mount.

    Personal installations owned by the user by default; ``include_shared`` adds the
    team's shared-scope installations, mirroring what ``get_installations_for_sandbox``
    resolves for an unmapped run. Filters out disabled installations and OAuth
    installations that need reauthorization or are still pending token exchange.
    """
    scope_filter = Q(scope="personal", user_id=user_id)
    if include_shared:
        scope_filter |= Q(scope="shared")
    try:
        # list() evaluates the lazy queryset here so DB errors hit this handler.
        installations = list(
            MCPServerInstallation.objects.filter(team_id=team_id, is_enabled=True)
            .filter(scope_filter)
            .filter(Q(gateway_server__isnull=True) | Q(gateway_server__is_team_enabled=True))
            .exclude(gateway_server__member_revocations__user_id=user_id)
            .select_related("template", "linked_user_integration")
        )
    except Exception as e:
        logger.warning("Error fetching MCP installations", error=str(e), team_id=team_id)
        return []

    results: list[ActiveInstallation] = []
    for installation in installations:
        if not _is_oauth_ready(installation):
            logger.debug(
                "Skipping MCP installation not ready",
                installation_id=str(installation.id),
            )
            continue
        results.append(_to_info(installation, team_id))

    logger.debug("Found active MCP installations", count=len(results), team_id=team_id)
    return results


def _connects_from_a_link(template: MCPServerTemplate) -> bool:
    # The authorize endpoint needs a shared OAuth client. A template that registers a client for each person only
    # gets one during install_template, so a plain link to it fails before the provider's consent screen.
    if template.auth_type != MCPAuthType.OAUTH:
        return False
    return bool(template.oauth_credentials_source or (template.oauth_credentials or {}).get("client_id"))


SLACK_MCP_URL = "https://mcp.slack.com/mcp"


def _connectable_slack_template(team_id: int, user_id: int | None) -> MCPServerTemplate | None:
    """The Slack MCP template that a token from PostHog's own Slack app can connect: on PostHog's app, available to
    the team, turned on for it, not revoked for this member, and not removed by them before. The dev template runs
    on another app, so it never qualifies."""
    template = (
        MCPServerTemplate.available_for_team(team_id)
        .filter(url=SLACK_MCP_URL, oauth_credentials_source="slack_app")
        .first()
    )
    if template is None or server_disabled_reason(team_id, template.url) is not None:
        return None
    if user_id is None:
        return template
    revoked = MCPMemberServerRevocation.objects.for_team(team_id).filter(
        gateway_server__url=template.url, user_id=user_id
    )
    opted_out = MCPMemberAutoConnectOptOut.objects.for_team(team_id).filter(url=template.url, user_id=user_id)
    return None if revoked.exists() or opted_out.exists() else template


def slack_mcp_user_scopes(team_id: int, user_id: int | None) -> tuple[str, ...]:
    """The exact user scopes a Slack account link asks for, so its token can connect the member's Slack MCP and holds
    nothing the server may not read. Empty when the team cannot use the Slack MCP."""
    template = _connectable_slack_template(team_id, user_id)
    return tuple(template.oauth_scope_allowlist or ()) if template is not None else ()


def slack_link_connects_slack_mcp(team_id: int, user_id: int) -> bool:
    """Whether a new Slack account link would connect the member's Slack MCP. A link leaves a working connection as
    it is, also one with its own token or one for another Slack identity, and keeps a connection the member turned
    off turned off, so in those cases a new link changes nothing."""
    if _connectable_slack_template(team_id, user_id) is None:
        return False
    installation = MCPServerInstallation.objects.filter(
        team_id=team_id, user_id=user_id, url=SLACK_MCP_URL, scope="personal"
    ).first()
    return installation is None or (installation.is_enabled and not _is_oauth_ready(installation))


def has_slack_mcp_connected(team_id: int, user_id: int) -> bool:
    """Whether the member's tasks mount a working Slack MCP, so an agent can read Slack with the member's access."""
    return _slack_mcp_installations(team_id, user_id).exists()


def slack_mcp_installation_id(team_id: int, user_id: int, *, slack_team_id: str, slack_user_id: str) -> str | None:
    """The member's working Slack MCP installation that reads this Slack workspace as this Slack user, so a run can
    mount it and nothing else. Only a connection made from the member's Slack link shows whose Slack it reads, so a
    connection with its own token never counts. None when there is none."""
    linked = _slack_mcp_installations(team_id, user_id).filter(
        linked_user_integration__user_id=user_id,
        linked_user_integration__kind=UserIntegration.IntegrationKind.SLACK,
        linked_user_integration__integration_id=slack_user_id,
        linked_user_integration__config__slack_team_id=slack_team_id,
    )
    found = linked.values_list("id", flat=True).first()
    return str(found) if found else None


def _slack_mcp_installations(team_id: int, user_id: int) -> QuerySet[MCPServerInstallation]:
    ready_ids = [installation.id for installation in get_active_installations(team_id, user_id)]
    return MCPServerInstallation.objects.filter(team_id=team_id, id__in=ready_ids, url=SLACK_MCP_URL)


# The token keys of an installation that holds its own token. A linked installation has none of them.
_OWN_TOKEN_KEYS = ("access_token", "refresh_token", "token_retrieved_at", "expires_in", "needs_reauth")


def connect_slack_mcp_from_slack_link(team_id: int, user: User, *, slack_link_id: str) -> bool:
    """Connect the member's Slack MCP through their Slack account link, so they skip a second Slack consent screen.
    The installation points at the link and keeps no copy of its token, so an unlink also ends the access. A member
    who removed a linked Slack MCP is not connected again, a working connection stays as it is, and one the member
    turned off stays off. Returns whether the member is connected."""
    template = _connectable_slack_template(team_id, user.id)
    if template is None:
        return False
    link = slack_link_for(slack_link_id, user_id=user.id)
    if link is None:
        return False
    if not slack_link_fits(link, template.oauth_scope_allowlist or ()):
        return False
    with transaction.atomic():
        installation, _ = MCPServerInstallation.objects.get_or_create(
            team_id=team_id,
            user=user,
            url=template.url,
            scope="personal",
            defaults={
                "template": template,
                "display_name": template.name,
                "description": template.description,
                "auth_type": template.auth_type,
            },
        )
        if installation.is_enabled and _is_oauth_ready(installation):
            return True
        sensitive = {
            key: value
            for key, value in (installation.sensitive_configuration or {}).items()
            if key not in _OWN_TOKEN_KEYS
        }
        installation.template = template
        installation.linked_user_integration = link
        installation.connected_from_link_at = timezone.now()
        installation.sensitive_configuration = sensitive
        installation.save(
            update_fields=[
                "template",
                "linked_user_integration",
                "connected_from_link_at",
                "sensitive_configuration",
                "updated_at",
            ]
        )
        link_installation_to_gateway(installation, created_by=user)
    transaction.on_commit(lambda: sync_installation_tools_task.delay(str(installation.id)))
    # A server the member turned off gets its access back but stays off until they turn it on.
    return installation.is_enabled


def team_tools_not_connected(team_id: int, user_id: int) -> list[UnconnectedTeamTool]:
    """Catalog servers the team turned on for its members, minus the ones this member has a working personal
    connection to. Servers that a team only gets from the catalog default are left out, because nobody chose them."""
    servers = (
        MCPGatewayServer.objects.for_team(team_id)
        .filter(is_team_enabled=True, template__isnull=False, template__is_active=True)
        .exclude(member_revocations__user_id=user_id)
        .select_related("template")
    )
    connected_urls = {
        installation.url
        for installation in MCPServerInstallation.objects.filter(
            team_id=team_id, user_id=user_id, scope="personal", is_enabled=True
        )
        if _is_oauth_ready(installation)
    }
    return [
        UnconnectedTeamTool(
            template_id=str(server.template.id),
            name=server.template.name,
            connects_with_oauth=_connects_from_a_link(server.template),
        )
        for server in servers
        if server.template is not None and server.url not in connected_urls
    ]


def member_server_statuses(team_id: int, user_id: int) -> tuple[MemberServerStatus, ...]:
    servers = {row.url: row for row in MCPGatewayServer.objects.for_team(team_id).select_related("template")}
    templates = {row.url: row for row in MCPServerTemplate.available_for_team(team_id)}
    default_enabled = (
        TeamMCPGatewayConfig.objects.for_team(team_id).values_list("default_servers_enabled", flat=True).first()
    )
    revoked = set(
        MCPMemberServerRevocation.objects.for_team(team_id)
        .filter(user_id=user_id)
        .values_list("gateway_server_id", flat=True)
    )
    installations = {
        row.url: row
        for row in MCPServerInstallation.objects.filter(team_id=team_id, user_id=user_id, scope="personal")
        .select_related("template", "linked_user_integration")
        .order_by("is_enabled", "updated_at", "id")
    }
    grants: dict[uuid.UUID, list[str]] = defaultdict(list)
    if is_builtin_agent_enforcement_enabled(team_id):
        for kind in ("scout", "workflow"):
            account = find_built_in_agent(team_id, kind)
            if account is None or account.status != "active":
                continue
            mounts = _mounts_for_agent_run(team_id, account, None).mounts
            counts = Counter(access.gateway_server_id for access, _ in mounts)
            caller = GatewayCaller(kind="agent", service_account_id=str(account.id))
            for access, installation in mounts:
                server = access.gateway_server
                if (
                    access.user_id != user_id
                    or counts[server.id] != 1
                    or borrowed_refusal_detail(installation, borrowed=True)
                ):
                    continue
                policy = PolicyContext(team_id=team_id, caller=caller, gateway_server=server, installation=installation)
                if any(
                    resolve_call_decision(tool, policy, caller_owns_installation=False)[1] is None
                    for tool in installation.tools.filter(removed_at__isnull=True)
                ):
                    grants[installation.id].append(kind)
    result = []
    for url in templates.keys() | servers.keys():
        template, server, installation = templates.get(url), servers.get(url), installations.get(url)
        if server is not None and server.template_id and (template is None or template.id != server.template_id):
            continue
        enabled = server.is_team_enabled and server.pk not in revoked if server else default_enabled is not False
        installation_id = None
        if not enabled:
            state = "not_enabled_in_project"
        elif installation is None or not installation.is_enabled:
            state = "not_connected"
        elif not _is_oauth_ready(installation):
            state = "needs_reconnect"
            installation_id = str(installation.pk)
        else:
            state = "connected"
            installation_id = str(installation.pk)
        result.append(
            MemberServerStatus(
                id=str(server.pk if server else template.pk),
                name=server.name if server else template.name,
                state=state,
                gateway_server_id=str(server.pk) if server else None,
                template_id=str(template.pk) if template else None,
                installation_id=installation_id,
                oauth_from_link=bool(template and _connects_from_a_link(template)),
                team_grants=tuple(grants[installation.pk]) if state == "connected" and installation else (),
            )
        )
    return tuple(sorted(result, key=lambda row: (row.name.casefold(), row.id)))


def get_installations_for_sandbox(
    team_id: int,
    *,
    user_id: int | None = None,
    include_personal: bool = False,
    task_origin: str | None = None,
    task_agent_key: str | None = None,
    credential_owner_id: int | None = None,
    allowed_installation_ids: list[str] | None = None,
    allowed_gateway_server_ids: list[str] | None = None,
) -> list[ActiveInstallation]:
    """The installations ``resolve_installations_for_sandbox`` mounts."""
    return list(
        resolve_installations_for_sandbox(
            team_id,
            user_id=user_id,
            include_personal=include_personal,
            task_origin=task_origin,
            task_agent_key=task_agent_key,
            credential_owner_id=credential_owner_id,
            allowed_installation_ids=allowed_installation_ids,
            allowed_gateway_server_ids=allowed_gateway_server_ids,
        ).mounted
    )


def _eligible_sharers(installations: Iterable[MCPServerInstallation], team_id: int) -> set[int]:
    """Owners of the shared installations among `installations` who can still
    lend them. Shared rows outlive their owner's offboarding, so this is re-read
    wherever a shared credential is used."""
    return eligible_credential_owners(
        {installation.user_id for installation in installations if installation.scope == "shared"}, team_id
    )


def _member_unmounted_reason(
    installation: MCPServerInstallation,
    user_id: int | None,
    eligible_owner_ids: set[int],
    revoked_gateway_server_ids: set[uuid.UUID],
    allowed_gateway_server_ids: set[str] | None,
    allowed_installation_ids: set[str] | None,
) -> UnmountedInstallationReason | None:
    gateway_server = installation.gateway_server
    gateway_server_id = gateway_server.id if gateway_server is not None else None
    if (
        installation.scope == "shared"
        and allowed_gateway_server_ids is not None
        and (gateway_server_id is None or str(gateway_server_id) not in allowed_gateway_server_ids)
    ):
        return "not_selected"
    health_failure: UnmountedInstallationReason | None = None
    if gateway_server is not None and not gateway_server.is_team_enabled:
        health_failure = "server_disabled"
    elif gateway_server_id is not None and gateway_server_id in revoked_gateway_server_ids:
        health_failure = "revoked"
    elif installation.user_id not in eligible_owner_ids:
        health_failure = "owner_left"
    elif installation.user_id != user_id and is_posthog_installation(installation):
        health_failure = "owner_only"
    elif not _is_oauth_ready(installation):
        health_failure = "needs_reconnect" if installation.user_id == user_id else "teammate_needs_reconnect"
    # Healthy unselected installations stay in play until the personal-copy dedup has run.
    if (
        health_failure is not None
        and allowed_installation_ids is not None
        and str(installation.id) not in allowed_installation_ids
    ):
        return "not_selected"
    return health_failure


def _unmounted(installation: MCPServerInstallation, reason: UnmountedInstallationReason) -> UnmountedInstallation:
    return UnmountedInstallation(
        id=str(installation.id), name=_resolve_name(installation), scope=installation.scope, reason=reason
    )


def resolve_installations_for_sandbox(
    team_id: int,
    *,
    user_id: int | None = None,
    include_personal: bool = False,
    task_origin: str | None = None,
    task_agent_key: str | None = None,
    has_profile: bool = False,
    profile_agent_key: BuiltInAgentKey | None = None,
    credential_owner_id: int | None = None,
    allowed_installation_ids: list[str] | None = None,
    allowed_gateway_server_ids: list[str] | None = None,
    may_run_write_tools: bool = False,
) -> SandboxInstallations:
    """Return MCP installations for sandbox agent use.

    Generic tasks retain the legacy team-shared installation behavior. A
    server-stamped built-in agent task gets only the credentials explicitly
    delegated through its service-account grants: those granted by
    ``credential_owner_id`` (the person whose credentials the run may borrow,
    not necessarily the user it acts as) plus any member's team-scoped grants,
    and only while the gateway server stays enabled for the team. An agent task
    with no credential owner mounts team-scoped grants alone. A named owner's
    eligibility (active user with current effective team access) is re-checked
    on every call, so an offboarded owner's grants stop mounting even though
    the grant rows persist. Origin alone is not
    trusted: the persisted task agent key must match the origin mapping. A
    mapped origin without that marker gets no MCP Store installations.
    When ``has_profile`` is True, ``profile_agent_key`` replaces the origin
    mapping: a profiled task resolves as the agent its profile names, or as a
    member task when the profile names none, whatever its origin. Built-in agent
    handling is gated per team on the `mcp-gateway` rollout flag; teams
    without it resolve mapped origins like unmapped tasks. Unmapped origins
    retain the legacy member behavior and optionally include the user's
    personal installations when ``include_personal`` is True and a ``user_id``
    is provided. When the user has a ready personal installation for the same
    URL as a shared one, only the personal one is returned — the user acts as
    themselves rather than through the shared credential.

    ``allowed_installation_ids`` narrows the member mounts to the listed
    installations (a loop run's snapshotted selection): None leaves them
    unfiltered, an empty list mounts nothing. It only applies on the member
    path, so a run whose snapshot carries no installation ids mounts nothing
    there while its gateway selection still applies.
    ``allowed_gateway_server_ids`` narrows the mounts to the listed gateway
    servers regardless of grant scope (a scout's per-scout selection, or a
    workflow step's connector selection); see ``_mounts_for_agent_run``. It
    binds on both paths: passing ``[]`` mounts no MCP Store servers at all, and
    passing ``None`` leaves the mounts unnarrowed.

    ``unmounted`` lists what the run reached but left out, with the reason, so a
    run can tell its user why a connection is missing. The member path lists
    enabled installations; the agent path lists gateway servers, see
    ``_mounts_for_agent_run``.
    """
    allowed_installations = (
        {str(installation_id) for installation_id in allowed_installation_ids}
        if allowed_installation_ids is not None
        else None
    )
    try:
        base_queryset = MCPServerInstallation.objects.filter(team_id=team_id, is_enabled=True).select_related(
            "template", "gateway_server"
        )

        mapped_agent_key = profile_agent_key if has_profile else built_in_agent_key_for_task_origin(task_origin or "")
        if mapped_agent_key is not None and not is_builtin_agent_enforcement_enabled(team_id):
            # Rollout gate: until the gateway ships for this team, built-in
            # agent origins keep the legacy member resolution below.
            mapped_agent_key = None
        if mapped_agent_key is not None and task_agent_key != mapped_agent_key:
            logger.warning(
                "Refusing MCP installations for an unstamped built-in agent task",
                team_id=team_id,
                task_origin=task_origin,
            )
            return SandboxInstallations(mounted=())

        agent_key = mapped_agent_key
        agent_account = get_built_in_agent(team_id, agent_key) if agent_key is not None else None
        if agent_key is not None and agent_account is not None and agent_account.status != "active":
            return SandboxInstallations(mounted=())

        installations: list[MCPServerInstallation] = []
        unmounted: list[UnmountedInstallation] = []
        agent_mounts: list[tuple[MCPServiceAccountServerAccess, MCPServerInstallation]] = []
        if agent_key is not None:
            if agent_account is not None:
                if credential_owner_id is not None and not credential_owner_eligible(credential_owner_id, team_id):
                    # Grants survive offboarding, so an owner who was deactivated
                    # or lost team access since delegating mounts nothing.
                    logger.warning(
                        "Refusing MCP installations for an ineligible credential owner",
                        team_id=team_id,
                        task_origin=task_origin,
                    )
                else:
                    agent_run = _mounts_for_agent_run(
                        team_id, agent_account, credential_owner_id, allowed_gateway_server_ids
                    )
                    agent_mounts = agent_run.mounts
                    unmounted.extend(agent_run.unmounted)
        else:
            # list() evaluates the lazy querysets here so DB errors hit this handler.
            candidates = list(base_queryset.filter(scope="shared"))
            if include_personal and user_id is not None:
                candidates.extend(base_queryset.filter(scope="personal", user_id=user_id))
            revoked_gateway_server_ids: set[uuid.UUID] = (
                set(
                    MCPMemberServerRevocation.objects.for_team(team_id)
                    .filter(user_id=user_id)
                    .values_list("gateway_server_id", flat=True)
                )
                if user_id is not None
                else set()
            )
            # An explicit allowlist binds here too, so a caller that narrowed its mounts does
            # not silently get every shared installation while the team waits for the
            # `mcp-gateway` rollout. An empty list means the run wants no MCP Store servers.
            allowed_servers = (
                {str(server_id) for server_id in allowed_gateway_server_ids}
                if allowed_gateway_server_ids is not None
                else None
            )
            # Personal rows count too: a task run can still act as a member who lost access.
            eligible_owner_ids = eligible_credential_owners({candidate.user_id for candidate in candidates}, team_id)
            for candidate in candidates:
                reason = _member_unmounted_reason(
                    candidate,
                    user_id,
                    eligible_owner_ids,
                    revoked_gateway_server_ids,
                    allowed_servers,
                    allowed_installations,
                )
                if reason is None:
                    installations.append(candidate)
                else:
                    unmounted.append(_unmounted(candidate, reason))
    except Exception as e:
        logger.warning("Error fetching MCP installations for sandbox", error=str(e), team_id=team_id)
        return SandboxInstallations(mounted=())

    results: list[ActiveInstallation]
    if agent_key is not None:
        results = (
            _agent_installation_infos(agent_account, agent_mounts, credential_owner_id, may_run_write_tools)
            if agent_account is not None
            else []
        )
    else:
        ready = installations
        if include_personal and user_id is not None:
            personal_urls = {installation.url for installation in ready if installation.scope == "personal"}
            unmounted.extend(
                _unmounted(installation, "replaced_by_personal")
                for installation in ready
                if installation.scope != "personal" and installation.url in personal_urls
            )
            ready = [
                installation
                for installation in ready
                if installation.scope == "personal" or installation.url not in personal_urls
            ]
        if allowed_installations is not None:
            unmounted.extend(
                _unmounted(installation, "not_selected")
                for installation in ready
                if str(installation.id) not in allowed_installations
            )
            ready = [installation for installation in ready if str(installation.id) in allowed_installations]
        results = [_to_info(installation, team_id) for installation in ready]

    logger.debug(
        "Found MCP installations for sandbox",
        count=len(results),
        team_id=team_id,
        include_personal=include_personal,
        task_origin=task_origin,
        has_trusted_agent_key=agent_key is not None,
        unmounted_count=len(unmounted),
    )
    return SandboxInstallations(mounted=tuple(results), unmounted=tuple(unmounted))


def get_sandbox_mcp_server_names(
    team_id: int,
    *,
    user_id: int | None = None,
    include_personal: bool = False,
    task_origin: str | None = None,
    task_agent_key: str | None = None,
    credential_owner_id: int | None = None,
    allowed_installation_ids: list[str] | None = None,
    allowed_gateway_server_ids: list[str] | None = None,
) -> list[str]:
    """The names of the servers ``get_installations_for_sandbox`` would mount, in mount order.

    For callers that steer an agent at its mounted servers by name before the sandbox launches
    (the Signals scout run prompt), without being handed the mount credentials. Implemented as a
    projection of the full resolution so the two can never disagree on what mounts; the signed
    proxy token that resolution derives is stateless, so discarding it here spends nothing.
    """
    return [
        installation.name
        for installation in get_installations_for_sandbox(
            team_id,
            user_id=user_id,
            include_personal=include_personal,
            task_origin=task_origin,
            task_agent_key=task_agent_key,
            credential_owner_id=credential_owner_id,
            allowed_installation_ids=allowed_installation_ids,
            allowed_gateway_server_ids=allowed_gateway_server_ids,
        )
    ]


def resolve_agent_gateway_server_ids(
    team_id: int,
    *,
    agent_key: str,
    credential_owner_id: int | None,
    connector_ids: Iterable[str],
) -> dict[str, str | None]:
    """Map saved connector ids to the gateway servers a built-in agent run may mount.

    An id resolves when it names a gateway server the agent reaches (a grant of the run's
    credential owner, or any member's team share) that is enabled for the team. Health is
    not checked: a connection that needs reauthorization still resolves and drops out at
    mount time, like it does for any agent run. An id that names a Store installation on
    such a server resolves to that server, so a selection saved when connectors were keyed
    by installation keeps working. Every other id maps to None.
    """
    requested = [str(connector_id) for connector_id in connector_ids]
    if not requested:
        return {}
    account = get_built_in_agent(team_id, agent_key)
    if account is None:
        return dict.fromkeys(requested)
    reachable_server_ids = set(
        MCPServiceAccountServerAccess.objects.for_team(team_id)
        .filter(service_account=account, gateway_server__is_team_enabled=True)
        .filter(reachable_agent_grants(team_id, credential_owner_id, service_account_id=account.id))
        .values_list("gateway_server_id", flat=True)
    )
    reachable = {str(server_id) for server_id in reachable_server_ids}
    resolved: dict[str, str | None] = {
        connector_id: connector_id if connector_id in reachable else None for connector_id in requested
    }
    legacy_ids: dict[uuid.UUID, str] = {}
    for connector_id, server_id in resolved.items():
        if server_id is not None:
            continue
        try:
            legacy_ids[uuid.UUID(connector_id)] = connector_id
        except ValueError:
            continue
    if not legacy_ids:
        return resolved
    installations = MCPServerInstallation.objects.filter(
        team_id=team_id, id__in=legacy_ids, gateway_server_id__in=reachable_server_ids
    ).values_list("id", "gateway_server_id")
    for installation_id, server_id in installations:
        resolved[legacy_ids[installation_id]] = str(server_id)
    return resolved


def _installation_host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def member_installation_for_host(team_id: int, user_id: int, server_host: str) -> MCPServerInstallation | None:
    """The member's own enabled connection to the server at ``server_host``,
    else the team's shared one. A member never rides another member's
    personal credential."""
    host = server_host.lower()
    candidates = (
        MCPServerInstallation.objects.filter(team_id=team_id, is_enabled=True, url__icontains=host)
        .filter(Q(user_id=user_id, scope="personal") | Q(scope="shared"))
        .select_related("gateway_server", "template", "linked_user_integration")
        .order_by("created_at")
    )
    matching = [installation for installation in candidates if _installation_host(installation.url) == host]
    own = next((installation for installation in matching if installation.scope == "personal"), None)
    if own is not None:
        return own
    eligible_sharer_ids = _eligible_sharers(matching, team_id)
    return next(
        (
            installation
            for installation in matching
            if installation.scope == "shared" and installation.user_id in eligible_sharer_ids
        ),
        None,
    )


def _connector_tool(tool: MCPServerInstallationTool) -> ConnectorTool:
    annotations = tool.annotations or {}
    return ConnectorTool(
        name=tool.tool_name,
        description=tool.description or "",
        input_schema=tool.input_schema or {},
        read_only=is_read_only_connector_tool(tool.tool_name, annotations),
    )


def member_server_tools(team_id: int, user_id: int, server_host: str) -> list[ConnectorTool] | None:
    """The tools the member's connection to ``server_host`` exposes, or None
    when the member has no usable connection to that server."""
    installation = member_installation_for_host(team_id, user_id, server_host)
    if installation is None:
        return None
    seen: set[str] = set()
    tools: list[ConnectorTool] = []
    for tool in installation.tools.filter(removed_at__isnull=True).order_by("tool_name", "-last_seen_at", "-id"):
        if tool.tool_name in seen:
            continue
        seen.add(tool.tool_name)
        tools.append(_connector_tool(tool))
    return tools


def _registered_tool(installation: MCPServerInstallation, tool_name: str) -> MCPServerInstallationTool | None:
    """The installation's row for one tool, re-listing upstream once on a miss.

    A connection whose connect-time listing never landed holds no rows at all,
    and a call it cannot resolve against policy is refused. A row marked removed
    counts as a miss too, so a tool the upstream server brings back under the
    same name is picked up here rather than waiting for "Refresh tools".
    """

    rows = installation.tools.filter(tool_name=tool_name).order_by("-last_seen_at", "-id")
    tool = rows.first()
    if (tool is None or tool.removed_at is not None) and resync_installation_tools(installation):
        tool = rows.first()
    return tool


def _member_access_outcome(
    installation: MCPServerInstallation, team_id: int, user_id: int
) -> ConnectorCallOutcome | None:
    """The gates the member proxy applies before any call: the admin kill
    switch, per-member revocation, and credential health."""
    gateway_server = installation.gateway_server
    if gateway_server is not None:
        if not gateway_server.is_team_enabled:
            return ConnectorCallOutcome(status="blocked", detail="This server is turned off for the team.")
        if (
            MCPMemberServerRevocation.objects.for_team(team_id)
            .filter(gateway_server=gateway_server, user_id=user_id)
            .exists()
        ):
            return ConnectorCallOutcome(status="blocked", detail="An admin turned this server off for you.")
    ok, error_response = validate_installation_auth(installation)
    if ok or error_response is None:
        return None
    detail = json.loads(error_response.content).get("error", "The connection cannot be used.")
    if error_response.status_code == 401:
        return ConnectorCallOutcome(status="needs_reauth", detail=detail)
    return ConnectorCallOutcome(status="blocked", detail=detail)


def call_member_server_tool(
    team_id: int,
    user_id: int,
    server_host: str,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    actor_label: str = "",
    allow_writes: bool = True,
    approval_token: str | None = None,
    approval_context: str = "",
) -> ConnectorCallOutcome:
    """Call one tool on the server at ``server_host`` with the member's own
    connection (or the team's shared one). Runs the same policy resolution
    and audit as the member proxy, so a canvas cannot reach a tool the member
    could not call from the MCP settings page."""
    installation = member_installation_for_host(team_id, user_id, server_host)
    if installation is None:
        return ConnectorCallOutcome(status="not_connected", detail=f"You have not connected {server_host}.")
    borrowed = installation.user_id != user_id
    refusal_detail = borrowed_refusal_detail(installation, borrowed=borrowed)
    if refusal_detail is not None:
        if installation.gateway_server is not None:
            record_tool_call_audit(
                installation,
                installation.gateway_server,
                GatewayCaller(kind="member", user_id=user_id),
                actor_label,
                tool_name,
                "blocked",
            )
        return ConnectorCallOutcome(status="blocked", detail=refusal_detail)
    access_outcome = _member_access_outcome(installation, team_id, user_id)
    if access_outcome is not None:
        return access_outcome

    tool = _registered_tool(installation, tool_name)
    if tool is None:
        return ConnectorCallOutcome(
            status="tool_missing", detail=f"Tool '{tool_name}' is not registered for this connection."
        )
    if not allow_writes and not _connector_tool(tool).read_only:
        return ConnectorCallOutcome(
            status="write_blocked", detail=f"Tool '{tool_name}' may write; only reads are allowed."
        )

    gateway_server = installation.gateway_server
    caller = GatewayCaller(kind="member", user_id=user_id)
    policy_context = (
        PolicyContext(team_id=team_id, caller=caller, gateway_server=gateway_server, installation=installation)
        if gateway_server is not None
        else None
    )
    decision, block_reason = resolve_call_decision(
        tool, policy_context, caller_owns_installation=installation.user_id == user_id
    )
    pending_approval_token = None
    if block_reason == "needs_approval":
        if policy_context is not None and policy_context.resolve(tool.tool_name, tool.annotations).locked:
            decision, block_reason = "blocked", "disabled"
        else:
            binding = ConnectorApprovalBinding(
                team_id=team_id,
                user_id=user_id,
                installation_id=str(installation.id),
                server_url=installation.url,
                tool_name=tool_name,
                arguments=arguments,
                scope=approval_context,
            )
            if approval_token is None:
                pending_approval_token = issue_connector_approval(binding)
            elif consume_connector_approval(approval_token, binding):
                decision, block_reason = "approved", None
            else:
                decision, block_reason = "blocked", "invalid_approval"
    if gateway_server is not None:
        record_tool_call_audit(installation, gateway_server, caller, actor_label, tool_name, decision)
    if block_reason == "removed":
        return ConnectorCallOutcome(status="tool_missing", detail=f"Tool '{tool_name}' is no longer available.")
    if block_reason == "needs_approval":
        return ConnectorCallOutcome(
            status="needs_approval",
            detail=f"Tool '{tool_name}' needs your approval before this call can run.",
            approval_token=pending_approval_token,
        )
    if block_reason == "invalid_approval":
        return ConnectorCallOutcome(
            status="blocked",
            detail="Approval expired, was already used, or does not match this call. Request approval again.",
        )
    if block_reason is not None:
        return ConnectorCallOutcome(status="blocked", detail=f"Tool '{tool_name}' is turned off by team policy.")

    try:
        result = call_upstream_tool(installation, tool_name, arguments, borrowed=borrowed)
    except (ToolCallError, ToolsFetchError) as exc:
        logger.warning(
            "mcp_store member tool call failed",
            team_id=team_id,
            installation_id=str(installation.id),
            tool_name=tool_name,
            error=str(exc),
        )
        return ConnectorCallOutcome(status="upstream_error", detail=f"The server could not run '{tool_name}': {exc}")

    # The upstream server is untrusted input: a malformed `content` degrades
    # to no blocks instead of raising.
    content = result.get("content")
    blocks = tuple(block for block in content if isinstance(block, dict)) if isinstance(content, list) else ()
    return ConnectorCallOutcome(
        status="ok",
        content=blocks,
        structured_content=result.get("structuredContent"),
        is_error=bool(result.get("isError")),
    )


def member_server_hosts(team_id: int, user_id: int) -> list[str]:
    """Hosts of every enabled server the member can call: their own connections and the team's shared ones."""
    installations = list(
        MCPServerInstallation.objects.filter(team_id=team_id, is_enabled=True)
        .filter(Q(user_id=user_id, scope="personal") | Q(scope="shared"))
        .only("url", "scope", "user_id")
    )
    eligible_sharer_ids = _eligible_sharers(installations, team_id)
    return sorted(
        {
            host
            for installation in installations
            if (installation.scope != "shared" or installation.user_id in eligible_sharer_ids)
            and (host := _installation_host(installation.url))
        }
    )


def list_member_offboarding_resources(organization_id: str, user_id: int) -> list[OffboardingResource]:
    """The member's MCP connections that teammates or agents lose when the member is removed."""
    return member_mcp_offboarding_resources(organization_id, user_id)


def workflow_connector_catalog(team_id: int, selected_server: uuid.UUID | None = None) -> dict[str, JsonValue]:
    catalog = MCPServerTemplate.available_for_team(team_id).order_by("name").values_list("name", "url")
    enabled_by_url = dict(MCPGatewayServer.objects.for_team(team_id).values_list("url", "is_team_enabled"))
    default_enabled = (
        TeamMCPGatewayConfig.objects.for_team(team_id).values_list("default_servers_enabled", flat=True).first()
    )
    result: dict[str, Any] = {"store": [], "disabled_in_store": [], "servers": []}
    for name, url in catalog:
        key = "store" if enabled_by_url.get(url, default_enabled is not False) else "disabled_in_store"
        result[key].append(name)
    if not is_builtin_agent_enforcement_enabled(team_id):
        result["unavailable"] = "Workflow MCP access is disabled for this project."
        return result
    account = find_built_in_agent(team_id, "workflow")
    if account is None:
        return result
    if account.status != "active":
        result["unavailable"] = "The workflow agent is inactive."
        return result
    mounts = _mounts_for_agent_run(team_id, account, None)
    counts = Counter(access.gateway_server_id for access, _ in mounts.mounts)
    caller = GatewayCaller(kind="agent", service_account_id=str(account.id))
    servers: dict[uuid.UUID, dict[str, Any]] = {}
    for access, installation in mounts.mounts:
        server = access.gateway_server
        entry: dict[str, Any] = {"name": server.name, "gateway_server_id": str(server.id)}
        servers[server.id] = entry
        if counts[server.id] > 1:
            entry["status"] = "multiple_grants"
            continue
        entry["status"] = "shared_with_workflows"
        if server.id == selected_server:
            policy = PolicyContext(team_id=team_id, caller=caller, gateway_server=server, installation=installation)
            entry["tools"] = [
                {
                    "name": tool.tool_name,
                    "input_schema": tool.input_schema,
                    "status": resolve_call_decision(tool, policy, caller_owns_installation=False)[1] or "approved",
                }
                for tool in installation.tools.filter(removed_at__isnull=True).order_by("tool_name")
            ]
    result["servers"] = list(servers.values()) + [
        {"name": row.name, "gateway_server_id": row.id, "status": row.reason} for row in mounts.unmounted
    ]
    return result


def call_workflow_tool(
    team_id: int, server_id: uuid.UUID, name: str, arguments: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    account = find_built_in_agent(team_id, "workflow")
    if account is None or account.status != "active" or not is_builtin_agent_enforcement_enabled(team_id):
        raise ToolCallError("The workflow agent has no MCP gateway access.")
    grants = _mounts_for_agent_run(team_id, account, None, [str(server_id)]).mounts
    if len(grants) != 1:
        raise ToolCallError("Share one connection for this server with the workflow agent.")
    access, installation = grants[0]
    caller = GatewayCaller(kind="agent", service_account_id=str(account.id))
    context = PolicyContext(
        team_id=team_id, caller=caller, gateway_server=access.gateway_server, installation=installation
    )
    tool = installation.tools.filter(tool_name=name, removed_at__isnull=True).first()
    if tool is None:
        raise ToolCallError("Unknown tool on the selected connection.")
    decision, reason = resolve_call_decision(tool, context, caller_owns_installation=False)
    refusal = borrowed_refusal_detail(installation, borrowed=True)
    record_tool_call_audit(
        installation, access.gateway_server, caller, account.handle, name, "blocked" if refusal else decision
    )
    if refusal or reason:
        raise ToolCallError(refusal or f"Workflow tool access: {reason}")
    return call_upstream_tool(installation, name, arguments, borrowed=True)
