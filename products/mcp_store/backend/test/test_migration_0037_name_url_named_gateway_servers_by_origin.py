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

    def _name(self, server_id: Any) -> str:
        assert self.apps is not None
        return self.apps.get_model("mcp_store", "MCPGatewayServer").objects.get(id=server_id).name

    def test_renames_a_url_named_server_to_its_origin(self) -> None:
        assert self._name(self.url_named_id) == "https://mcp.example.com"

    def test_keeps_a_chosen_name(self) -> None:
        assert self._name(self.named_id) == "Notion"
