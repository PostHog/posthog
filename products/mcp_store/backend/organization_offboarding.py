from uuid import UUID

from posthog.models.team import Team
from posthog.organization_offboarding_types import OffboardingResource

from .models import MCPServerInstallation, MCPServiceAccountServerAccess


def _app_url(team_id: int, gateway_server_id: UUID | None) -> str:
    if gateway_server_id is None:
        return f"/project/{team_id}/mcp-servers"
    return f"/project/{team_id}/mcp-servers/server/{gateway_server_id}"


def _connection_name(installation: MCPServerInstallation) -> str:
    if installation.display_name:
        return installation.display_name
    if installation.template and installation.template.name:
        return installation.template.name
    return installation.url


def member_mcp_offboarding_resources(organization_id: str, user_id: int) -> list[OffboardingResource]:
    project_names = dict(Team.objects.filter(organization_id=organization_id).values_list("id", "name"))
    shared_connections = MCPServerInstallation.objects.filter(
        team_id__in=list(project_names), user_id=user_id, scope="shared"
    ).select_related("template")
    team_grants = (
        MCPServiceAccountServerAccess.objects.unscoped()
        .filter(team_id__in=list(project_names), user_id=user_id, scope="team")
        .select_related("service_account", "gateway_server__template")
    )
    return [
        *(
            OffboardingResource(
                id=f"mcp_shared_connection:{installation.id}",
                resource_id=str(installation.id),
                kind="mcp_shared_connection",
                name=_connection_name(installation),
                team_id=installation.team_id,
                project_name=project_names[installation.team_id],
                created_at=installation.created_at,
                url=_app_url(installation.team_id, installation.gateway_server_id),
                server_url=installation.url,
                icon_domain=installation.template.icon_domain if installation.template else "",
            )
            for installation in shared_connections
        ),
        *(
            OffboardingResource(
                id=f"mcp_agent_grant:{grant.id}",
                resource_id=str(grant.id),
                kind="mcp_agent_grant",
                name=grant.gateway_server.name,
                team_id=grant.team_id,
                project_name=project_names[grant.team_id],
                created_at=grant.created_at,
                url=_app_url(grant.team_id, grant.gateway_server_id),
                agent_name=grant.service_account.name,
                server_url=grant.gateway_server.url,
                icon_domain=grant.gateway_server.template.icon_domain if grant.gateway_server.template else "",
            )
            for grant in team_grants
        ),
    ]
