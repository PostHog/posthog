from typing import Any

from posthog.test.base import NonAtomicTestMigrations

_SECRET_URL = "https://user:token@mcp.example.com/mcp?key=secret"


class TestNameUrlNamedGatewayServersByOrigin(NonAtomicTestMigrations):
    app = "mcp_store"
    migrate_from = "0036_installation_url_hidden_from_owner"
    migrate_to = "0037_name_url_named_gateway_servers_by_origin"

    def setUpBeforeMigration(self, apps: Any) -> None:
        MCPGatewayServer = apps.get_model("mcp_store", "MCPGatewayServer")
        self.url_named_id = MCPGatewayServer.objects.create(team_id=self.team.id, name=_SECRET_URL, url=_SECRET_URL).id
        self.named_id = MCPGatewayServer.objects.create(
            team_id=self.team.id, name="Notion", url="https://mcp.notion.example.com/mcp?key=secret"
        ).id
        MCPServerInstallation = apps.get_model("mcp_store", "MCPServerInstallation")
        self.url_named_installation_id = MCPServerInstallation.objects.create(
            team_id=self.team.id, user_id=self.user.id, display_name=_SECRET_URL, url=_SECRET_URL, auth_type="api_key"
        ).id

    def test_renames_only_url_named_rows_to_their_origin(self) -> None:
        assert self.apps is not None
        servers = self.apps.get_model("mcp_store", "MCPGatewayServer").objects
        installations = self.apps.get_model("mcp_store", "MCPServerInstallation").objects

        names = (
            servers.get(id=self.url_named_id).name,
            servers.get(id=self.named_id).name,
            installations.get(id=self.url_named_installation_id).display_name,
        )

        assert names == ("https://mcp.example.com", "Notion", "https://mcp.example.com")
