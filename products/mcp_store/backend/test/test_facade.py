from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from parameterized import parameterized

from posthog.models import Organization, Team, User
from posthog.models.organization import OrganizationMembership
from posthog.models.user_integration import UserIntegration, user_slack_integration_from_identity

from products.mcp_store.backend.agents import (
    create_gateway_agent_token,
    get_built_in_agent,
    resolve_gateway_agent_token,
)
from products.mcp_store.backend.facade.api import (
    SLACK_MCP_URL,
    call_member_server_tool,
    connect_slack_mcp_from_slack_link,
    get_active_installations,
    get_installations_for_sandbox,
    get_sandbox_mcp_server_names,
    has_slack_mcp_connected,
    member_server_hosts,
    member_server_tools,
    resolve_agent_gateway_server_ids,
    resolve_installations_for_sandbox,
    slack_link_connects_slack_mcp,
    slack_mcp_installation_id,
    slack_mcp_user_scopes,
    team_tools_not_connected,
    workflow_connector_catalog,
)
from products.mcp_store.backend.facade.contracts import (
    ActiveInstallation,
    UnconnectedTeamTool,
    UnmountedInstallation,
    UnmountedInstallationReason,
)
from products.mcp_store.backend.models import (
    MCPGatewayServer,
    MCPMemberServerRevocation,
    MCPOrgRule,
    MCPServerInstallation,
    MCPServerInstallationTool,
    MCPServerTemplate,
    MCPServiceAccount,
    MCPServiceAccountServerAccess,
)
from products.mcp_store.backend.tools import UpstreamToolList


class TestGetActiveInstallations(BaseTest):
    def _create_installation(self, **kwargs) -> MCPServerInstallation:
        defaults: dict = {
            "team": self.team,
            "user": self.user,
            "display_name": "Linear",
            "url": "https://mcp.linear.app/mcp",
            "auth_type": "api_key",
            "is_enabled": True,
        }
        defaults.update(kwargs)
        return MCPServerInstallation.objects.create(**defaults)

    def test_another_active_server_is_not_the_slack_mcp(self) -> None:
        self._create_installation()

        assert get_active_installations(self.team.id, self.user.id) != []
        assert has_slack_mcp_connected(self.team.id, self.user.id) is False

    def test_returns_active_installations(self) -> None:
        installation = self._create_installation()

        results = get_active_installations(self.team.id, self.user.id)

        assert results == [
            ActiveInstallation(
                id=str(installation.id),
                name="Linear",
                proxy_path=f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/proxy/",
                scope="personal",
            )
        ]

    def test_skips_disabled_installations(self) -> None:
        self._create_installation(is_enabled=False)

        assert get_active_installations(self.team.id, self.user.id) == []

    def test_skips_oauth_needing_reauth(self) -> None:
        self._create_installation(
            auth_type="oauth",
            sensitive_configuration={"needs_reauth": True, "access_token": "tok"},
        )

        assert get_active_installations(self.team.id, self.user.id) == []

    def test_skips_oauth_pending_token(self) -> None:
        self._create_installation(auth_type="oauth", sensitive_configuration={})

        assert get_active_installations(self.team.id, self.user.id) == []

    def test_includes_oauth_with_valid_token(self) -> None:
        self._create_installation(
            auth_type="oauth",
            sensitive_configuration={"access_token": "tok"},
        )

        assert len(get_active_installations(self.team.id, self.user.id)) == 1

    def test_api_key_not_filtered_by_oauth_checks(self) -> None:
        self._create_installation(auth_type="api_key", sensitive_configuration={})

        assert len(get_active_installations(self.team.id, self.user.id)) == 1

    def test_uses_display_name(self) -> None:
        self._create_installation(display_name="My Custom Server")

        results = get_active_installations(self.team.id, self.user.id)

        assert results[0].name == "My Custom Server"

    def test_name_falls_back_to_template_name(self) -> None:
        template = MCPServerTemplate.objects.create(
            name="Custom Template",
            url="https://mcp.custom-template.example.com/mcp",
            auth_type="oauth",
            created_by=self.user,
        )
        self._create_installation(display_name="", template=template, url=template.url)

        results = get_active_installations(self.team.id, self.user.id)

        assert results[0].name == "Custom Template"

    def test_name_falls_back_to_url(self) -> None:
        self._create_installation(display_name="", url="https://mcp.notion.com/mcp")

        results = get_active_installations(self.team.id, self.user.id)

        assert results[0].name == "https://mcp.notion.com/mcp"

    def test_returns_description_for_agent_discovery(self) -> None:
        # Agents match a never-connected MCP server on this text alone, so an empty
        # description leaves the server findable only by its exact name.
        self._create_installation(description="Manage Linear issues, projects, teams, and workflows.")

        results = get_active_installations(self.team.id, self.user.id)

        assert results[0].description == "Manage Linear issues, projects, teams, and workflows."

    def test_description_falls_back_to_template(self) -> None:
        template = MCPServerTemplate.objects.create(
            name="Described Template",
            url="https://mcp.described-template.example.com/mcp",
            description="Search and edit pages and databases.",
            auth_type="oauth",
            created_by=self.user,
        )
        self._create_installation(description="", template=template, url=template.url)

        results = get_active_installations(self.team.id, self.user.id)

        assert results[0].description == "Search and edit pages and databases."

    def test_only_returns_for_given_user(self) -> None:
        from posthog.models import User

        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        self._create_installation(user=other_user)
        self._create_installation(url="https://mcp.other.com/mcp")

        results = get_active_installations(self.team.id, self.user.id)

        assert len(results) == 1
        assert results[0].name == "Linear"

    def test_only_returns_for_given_team(self) -> None:
        from posthog.models import Organization, Team

        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        self._create_installation(team=other_team)
        self._create_installation(url="https://mcp.other.com/mcp")

        results = get_active_installations(self.team.id, self.user.id)

        assert len(results) == 1

    def test_excludes_shared_installations(self) -> None:
        self._create_installation(scope="shared")

        results = get_active_installations(self.team.id, self.user.id)

        assert len(results) == 0

    def test_include_shared_adds_team_shared_but_not_teammates_personal(self) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        own_personal = self._create_installation()
        shared = self._create_installation(scope="shared", user=other_user, url="https://mcp.shared.com/mcp")
        self._create_installation(user=other_user, url="https://mcp.theirs.com/mcp")

        results = get_active_installations(self.team.id, self.user.id, include_shared=True)

        assert {result.id for result in results} == {str(own_personal.id), str(shared.id)}

    def test_include_shared_still_applies_readiness_checks(self) -> None:
        self._create_installation(scope="shared", is_enabled=False)
        self._create_installation(
            scope="shared",
            url="https://mcp.pending.com/mcp",
            auth_type="oauth",
            sensitive_configuration={},
        )

        assert get_active_installations(self.team.id, self.user.id, include_shared=True) == []

    @parameterized.expand(
        [
            ("enabled_api_key", True, "api_key", {}, True),
            ("disabled_api_key", False, "api_key", {}, False),
            ("oauth_with_token", True, "oauth", {"access_token": "tok"}, True),
            ("oauth_needs_reauth", True, "oauth", {"needs_reauth": True, "access_token": "tok"}, False),
            ("oauth_pending", True, "oauth", {}, False),
        ]
    )
    def test_filtering_matrix(self, _name, is_enabled, auth_type, sensitive_configuration, expected_included) -> None:
        self._create_installation(
            is_enabled=is_enabled,
            auth_type=auth_type,
            sensitive_configuration=sensitive_configuration,
        )

        results = get_active_installations(self.team.id, self.user.id)

        assert (len(results) == 1) == expected_included


class TestConnectSlackMcpFromSlackLink(BaseTest):
    SCOPES = ["channels:read", "channels:history", "search:read.public", "search:read.private"]

    def _slack_template(self, source: str = "slack_app", team_enabled: bool = True) -> None:
        template = MCPServerTemplate.objects.create(
            name="Slack",
            url=SLACK_MCP_URL,
            auth_type="oauth",
            is_active=True,
            oauth_credentials_source=source,
            oauth_scope_allowlist=self.SCOPES,
            created_by=self.user,
        )
        MCPGatewayServer.objects.for_team(self.team.id).create(
            team_id=self.team.id, name="Slack", url=SLACK_MCP_URL, template=template, is_team_enabled=team_enabled
        )

    def _link_slack(self, scopes: list[str]) -> UserIntegration:
        return user_slack_integration_from_identity(
            self.user,
            slack_user_id="U1",
            slack_team_id="T1",
            slack_team_name="Example",
            slack_email_at_link=None,
            user_access_token="xoxp-link",
            user_scopes=" ".join(scopes),
        )

    @parameterized.expand(
        [
            ("connects", "slack_app", True, SCOPES, None, True),
            ("missing_scope", "slack_app", True, SCOPES[:1], None, False),
            # The consent screen lets a person clear an optional search scope, which only removes that search.
            ("cleared_optional_search_scope", "slack_app", True, SCOPES[:3], None, True),
            # The allowlist is a ceiling too: a link that can read DMs never connects a public-only server.
            ("wider_than_allowlist", "slack_app", True, [*SCOPES, "search:read.im"], None, False),
            ("turned_off_for_the_team", "slack_app", False, SCOPES, None, False),
            ("keeps_a_working_connection", "slack_app", True, SCOPES, "tok-existing", True),
        ]
    )
    def test_connects_the_slack_mcp_only_when_the_link_token_can(
        self,
        _name: str,
        source: str,
        team_enabled: bool,
        granted: list[str],
        existing_token: str | None,
        connects: bool,
    ) -> None:
        self._slack_template(source, team_enabled)
        if existing_token:
            MCPServerInstallation.objects.create(
                team=self.team,
                user=self.user,
                url=SLACK_MCP_URL,
                auth_type="oauth",
                sensitive_configuration={"access_token": existing_token},
            )
        # A working connection stays as it is, so a new link would not connect it.
        assert slack_link_connects_slack_mcp(self.team.id, self.user.id) is (
            source == "slack_app" and team_enabled and not existing_token
        )
        link = self._link_slack(granted)

        connected = connect_slack_mcp_from_slack_link(self.team.id, self.user, slack_link_id=str(link.id))

        assert connected is connects
        assert has_slack_mcp_connected(self.team.id, self.user.id) is connects
        assert slack_mcp_user_scopes(self.team.id, self.user.id) == (
            tuple(self.SCOPES) if source == "slack_app" and team_enabled else ()
        )
        installation = MCPServerInstallation.objects.filter(team=self.team, user=self.user, url=SLACK_MCP_URL).first()
        if not connects:
            assert installation is None
            return
        assert installation is not None
        assert [active.id for active in get_active_installations(self.team.id, self.user.id)] == [str(installation.id)]
        # A run mounts only a connection that shows whose Slack it reads, so a token of its own never counts.
        mounted = slack_mcp_installation_id(self.team.id, self.user.id, slack_team_id="T1", slack_user_id="U1")
        assert mounted == (None if existing_token else str(installation.id))
        assert slack_mcp_installation_id(self.team.id, self.user.id, slack_team_id="T2", slack_user_id="U1") is None
        assert slack_mcp_installation_id(self.team.id, self.user.id, slack_team_id="T1", slack_user_id="U2") is None
        if existing_token:
            assert installation.sensitive_configuration == {"access_token": existing_token}
            return
        assert installation.sensitive_configuration == {}
        assert installation.linked_user_integration_id == link.id
        assert installation.gateway_server is not None
        # The resolver holds the ceiling too: a link that later grants more than the allowlist stops connecting.
        link.config = {**link.config, "scope": " ".join([*self.SCOPES, "search:read.im"])}
        link.save(update_fields=["config"])
        assert get_active_installations(self.team.id, self.user.id) == []
        link.config = {**link.config, "scope": " ".join(self.SCOPES)}
        link.save(update_fields=["config"])
        assert [active.id for active in get_active_installations(self.team.id, self.user.id)] == [str(installation.id)]
        # The installation keeps no copy of the token, so an unlink also ends its access.
        link.delete()
        assert get_active_installations(self.team.id, self.user.id) == []
        assert has_slack_mcp_connected(self.team.id, self.user.id) is False

    def test_a_relink_does_not_turn_on_a_slack_mcp_the_member_turned_off(self) -> None:
        self._slack_template()
        MCPServerInstallation.objects.create(
            team=self.team, user=self.user, url=SLACK_MCP_URL, auth_type="oauth", is_enabled=False
        )
        assert slack_link_connects_slack_mcp(self.team.id, self.user.id) is False
        link = self._link_slack(self.SCOPES)

        connected = connect_slack_mcp_from_slack_link(self.team.id, self.user, slack_link_id=str(link.id))

        assert connected is False
        installation = MCPServerInstallation.objects.get(team=self.team, user=self.user, url=SLACK_MCP_URL)
        # The access is restored for when the member turns the server on, but the agents it was granted to stay off.
        assert installation.linked_user_integration_id == link.id and installation.is_enabled is False
        assert get_active_installations(self.team.id, self.user.id) == []


class TestTeamToolsNotConnected(BaseTest):
    @parameterized.expand(
        [
            ("not_connected", True),
            ("connected", False),
            ("turned_off_for_the_team", False),
            ("revoked_for_the_member", False),
            ("registers_a_client_per_person", True),
        ]
    )
    def test_lists_turned_on_tools_the_member_has_not_connected(self, case: str, listed: bool) -> None:
        template = MCPServerTemplate.objects.create(
            name="Linear",
            url="https://mcp.linear.app/mcp",
            auth_type="oauth",
            is_active=True,
            oauth_credentials={} if case == "registers_a_client_per_person" else {"client_id": "cid"},
            created_by=self.user,
        )
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            name="Linear",
            url=template.url,
            template=template,
            is_team_enabled=case != "turned_off_for_the_team",
        )
        if case == "connected":
            MCPServerInstallation.objects.create(
                team=self.team, user=self.user, url=template.url, auth_type="api_key", is_enabled=True
            )
        if case == "revoked_for_the_member":
            MCPMemberServerRevocation.objects.for_team(self.team.id).create(
                team_id=self.team.id, gateway_server=server, user=self.user
            )

        tools = team_tools_not_connected(self.team.id, self.user.id)

        # A template that registers a client per person only connects through install, never from a plain link.
        connects = case != "registers_a_client_per_person"
        expected = [UnconnectedTeamTool(template_id=str(template.id), name="Linear", connects_with_oauth=connects)]
        assert tools == (expected if listed else [])


class TestGetInstallationsForSandbox(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch("products.mcp_store.backend.facade.api.is_builtin_agent_enforcement_enabled", return_value=True)
        self.enforcement_enabled_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def _create_installation(self, **kwargs) -> MCPServerInstallation:
        defaults: dict = {
            "team": self.team,
            "user": self.user,
            "display_name": "Server",
            "url": "https://mcp.example.com/mcp",
            "auth_type": "api_key",
            "is_enabled": True,
            "scope": "personal",
        }
        defaults.update(kwargs)
        return MCPServerInstallation.objects.create(**defaults)

    def _create_gateway_server(self, *, name: str, url: str, is_team_enabled: bool = True) -> MCPGatewayServer:
        return MCPGatewayServer.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            name=name,
            url=url,
            is_team_enabled=is_team_enabled,
        )

    def _support_agent(self) -> MCPServiceAccount:
        account = get_built_in_agent(self.team.id, "support")
        assert account is not None
        return account

    def test_shared_always_returned(self) -> None:
        shared = self._create_installation(scope="shared", display_name="Shared Server")

        results = get_installations_for_sandbox(self.team.id)

        assert len(results) == 1
        assert results[0].id == str(shared.id)
        assert results[0].scope == "shared"

    def test_returns_description_for_agent_discovery(self) -> None:
        # A sandbox agent searches its MCP servers by capability before connecting to any of
        # them, and this text is all it has to match against.
        self._create_installation(scope="shared", description="Manage Linear issues, projects, and workflows.")

        results = get_installations_for_sandbox(self.team.id)

        assert results[0].description == "Manage Linear issues, projects, and workflows."

    def test_personal_excluded_by_default(self) -> None:
        self._create_installation(scope="personal")

        results = get_installations_for_sandbox(self.team.id)

        assert len(results) == 0

    def test_personal_included_when_requested(self) -> None:
        personal = self._create_installation(scope="personal")

        results = get_installations_for_sandbox(self.team.id, user_id=self.user.id, include_personal=True)

        assert len(results) == 1
        assert results[0].id == str(personal.id)
        assert results[0].scope == "personal"

    def test_shared_plus_personal_combined(self) -> None:
        self._create_installation(scope="shared", url="https://shared.example.com/mcp", display_name="Shared")
        self._create_installation(scope="personal", url="https://personal.example.com/mcp", display_name="Personal")

        results = get_installations_for_sandbox(self.team.id, user_id=self.user.id, include_personal=True)

        assert len(results) == 2
        scopes = {r.scope for r in results}
        assert scopes == {"shared", "personal"}

    @parameterized.expand(
        [
            ("needs_reconnect", None, "needs_reconnect"),
            ("teammate_needs_reconnect", None, "teammate_needs_reconnect"),
            ("server_disabled", None, "server_disabled"),
            ("revoked", None, "revoked"),
            ("replaced_by_personal", None, "replaced_by_personal"),
            ("owner_only", None, "owner_only"),
            ("owner_left", None, "owner_left"),
            ("needs_reconnect", [], "not_selected"),
            ("server_disabled", [], "not_selected"),
            ("revoked", [], "not_selected"),
        ]
    )
    def test_member_run_reports_why_a_reachable_installation_is_not_mounted(
        self,
        reason: UnmountedInstallationReason,
        allowed_installation_ids: list[str] | None,
        expected_reason: UnmountedInstallationReason,
    ) -> None:
        server = self._create_gateway_server(
            name="Linear", url="https://mcp.linear.app/mcp", is_team_enabled=reason != "server_disabled"
        )
        left_out = self._create_installation(
            scope="shared",
            user=User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
            if reason in ("teammate_needs_reconnect", "owner_only", "owner_left")
            else self.user,
            display_name="Linear",
            url=server.url,
            gateway_server=server,
            auth_type="oauth",
            sensitive_configuration={"access_token": "tok", "needs_reauth": True}
            if reason in ("needs_reconnect", "teammate_needs_reconnect")
            else {"access_token": "pha_" + "x" * 40 if reason == "owner_only" else "tok"},
        )
        if reason == "revoked":
            MCPMemberServerRevocation.objects.for_team(self.team.id).create(
                team_id=self.team.id, gateway_server=server, user=self.user
            )
        if reason == "replaced_by_personal":
            self._create_installation(scope="personal", url=server.url, display_name="My Linear")
        if reason == "owner_left":
            left_out.user.is_active = False
            left_out.user.save()

        resolution = resolve_installations_for_sandbox(
            self.team.id,
            user_id=self.user.id,
            include_personal=True,
            allowed_installation_ids=allowed_installation_ids,
        )

        assert str(left_out.id) not in {installation.id for installation in resolution.mounted}
        assert resolution.unmounted == (
            UnmountedInstallation(id=str(left_out.id), name="Linear", scope="shared", reason=expected_reason),
        )

    def test_member_run_skips_personal_connections_of_a_user_who_lost_access(self) -> None:
        personal = self._create_installation(sensitive_configuration={"api_key": "tok"})
        self.user.is_active = False
        self.user.save()

        resolution = resolve_installations_for_sandbox(self.team.id, user_id=self.user.id, include_personal=True)

        assert resolution.mounted == ()
        assert resolution.unmounted == (
            UnmountedInstallation(id=str(personal.id), name="Server", scope="personal", reason="owner_left"),
        )

    def test_shared_visible_to_any_team_member(self) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        self._create_installation(scope="shared", user=other_user, display_name="Other's Shared")

        results = get_installations_for_sandbox(self.team.id, user_id=self.user.id)

        assert len(results) == 1

    @parameterized.expand([("unstamped", None), ("stamped", "support")])
    def test_agent_origin_resolves_legacy_until_gateway_flag_rollout(
        self, _name: str, task_agent_key: str | None
    ) -> None:
        self.enforcement_enabled_mock.return_value = False
        shared = self._create_installation(scope="shared", display_name="Shared")
        personal = self._create_installation(
            scope="personal", url="https://personal.example.com/mcp", display_name="Personal"
        )

        results = get_installations_for_sandbox(
            self.team.id,
            user_id=self.user.id,
            include_personal=True,
            task_origin="support_reply",
            task_agent_key=task_agent_key,
        )

        assert {result.id for result in results} == {str(shared.id), str(personal.id)}
        assert all(result.proxy_token is None for result in results)

    def test_empty_allowlist_mounts_nothing_before_the_gateway_flag_rollout(self) -> None:
        # The rollout gate sends a mapped origin down the legacy path. An autonomous run that asked
        # for no MCP Store servers must not pick up every shared installation on the way.
        self.enforcement_enabled_mock.return_value = False
        self._create_installation(scope="shared", display_name="Shared")

        results = get_installations_for_sandbox(
            self.team.id,
            user_id=self.user.id,
            task_origin="scout_suggestions",
            allowed_gateway_server_ids=[],
        )

        assert results == []

    def test_built_in_agent_only_gets_its_explicitly_delegated_credential(self) -> None:
        account = self._support_agent()
        granted_server = self._create_gateway_server(
            name="Granted",
            url="https://granted.example.com/mcp",
        )
        ungranted_server = self._create_gateway_server(
            name="Ungranted",
            url="https://ungranted.example.com/mcp",
        )
        self._create_installation(
            scope="shared",
            gateway_server=granted_server,
            url=granted_server.url,
            display_name="Granted",
        )
        personal = self._create_installation(
            scope="personal",
            gateway_server=granted_server,
            url=granted_server.url,
            display_name="Personal",
        )
        self._create_installation(
            scope="shared",
            gateway_server=ungranted_server,
            url=ungranted_server.url,
            display_name="Ungranted",
        )
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            user=self.user,
            service_account=account,
            gateway_server=granted_server,
            installation=personal,
            granted_by=self.user,
        )

        results = get_installations_for_sandbox(
            self.team.id,
            user_id=self.user.id,
            include_personal=True,
            task_origin="support_reply",
            task_agent_key="support",
            credential_owner_id=self.user.id,
        )

        assert [result.id for result in results] == [str(personal.id)]
        assert (
            results[0].proxy_path
            == f"/api/mcp_store/gateway/servers/{granted_server.id}/proxy/?credential_owner={self.user.id}"
        )
        assert results[0].proxy_token is not None
        assert results[0].proxy_token.startswith("mcp_gw_")

        account.status = "paused"
        account.save(update_fields=["status"])
        assert (
            get_installations_for_sandbox(
                self.team.id,
                task_origin="support_reply",
                task_agent_key="support",
                credential_owner_id=self.user.id,
            )
            == []
        )

        account.status = "active"
        account.save(update_fields=["status"])

        unstamped_results = get_installations_for_sandbox(
            self.team.id,
            user_id=self.user.id,
            include_personal=True,
            task_origin="support_reply",
            credential_owner_id=self.user.id,
        )
        assert unstamped_results == []

        mismatched_results = get_installations_for_sandbox(
            self.team.id,
            user_id=self.user.id,
            include_personal=True,
            task_origin="support_reply",
            task_agent_key="scout",
            credential_owner_id=self.user.id,
        )
        assert mismatched_results == []

        profiled_results = resolve_installations_for_sandbox(
            self.team.id,
            user_id=self.user.id,
            include_personal=True,
            task_origin="user_created",
            task_agent_key="support",
            has_profile=True,
            profile_agent_key="support",
            credential_owner_id=self.user.id,
        ).mounted
        assert [result.id for result in profiled_results] == [str(personal.id)]

        profiled_member_results = resolve_installations_for_sandbox(
            self.team.id,
            user_id=self.user.id,
            include_personal=True,
            task_origin="support_reply",
            has_profile=True,
        ).mounted
        assert {result.name for result in profiled_member_results} == {"Personal", "Ungranted"}

    def test_built_in_agent_only_gets_the_run_credential_owner_s_grants(self) -> None:
        account = self._support_agent()
        other_user = User.objects.create_and_join(self.organization, "other-owner@posthog.com", "password")
        server = self._create_gateway_server(name="Granted", url="https://granted.example.com/mcp")
        delegated = self._create_installation(scope="personal", gateway_server=server, url=server.url)
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            user=self.user,
            service_account=account,
            gateway_server=server,
            installation=delegated,
            granted_by=self.user,
        )

        def resolve(credential_owner_id: int | None) -> list[ActiveInstallation]:
            return get_installations_for_sandbox(
                self.team.id,
                task_origin="support_reply",
                task_agent_key="support",
                credential_owner_id=credential_owner_id,
            )

        owned = resolve(self.user.id)
        assert [result.id for result in owned] == [str(delegated.id)]
        assert resolve(other_user.id) == []
        assert resolve(None) == []

        # The proxy token must name the same owner the grants were resolved under, or the
        # gateway would serve the run under a different person's credentials.
        principal = resolve_gateway_agent_token(owned[0].proxy_token or "")
        assert principal is not None
        assert principal.credential_owner_id == self.user.id
        assert principal.may_run_write_tools is False

    @parameterized.expand([("deactivated",), ("removed_from_org",)])
    def test_built_in_agent_mounts_nothing_once_credential_owner_loses_eligibility(self, revocation: str) -> None:
        account = self._support_agent()
        server = self._create_gateway_server(name="Granted", url="https://granted.example.com/mcp")
        delegated = self._create_installation(scope="personal", gateway_server=server, url=server.url)
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            user=self.user,
            service_account=account,
            gateway_server=server,
            installation=delegated,
            granted_by=self.user,
        )

        def resolve() -> list[ActiveInstallation]:
            return get_installations_for_sandbox(
                self.team.id,
                task_origin="support_reply",
                task_agent_key="support",
                credential_owner_id=self.user.id,
            )

        assert [result.id for result in resolve()] == [str(delegated.id)]

        if revocation == "deactivated":
            User.objects.filter(id=self.user.id).update(is_active=False)
        else:
            OrganizationMembership.objects.filter(user=self.user, organization=self.organization).delete()

        assert resolve() == []

    def test_agent_token_stops_resolving_once_credential_owner_loses_eligibility(self) -> None:
        account = self._support_agent()
        token = create_gateway_agent_token(account, credential_owner_id=self.user.id, may_run_write_tools=True)
        assert resolve_gateway_agent_token(token) is not None

        User.objects.filter(id=self.user.id).update(is_active=False)

        assert resolve_gateway_agent_token(token) is None

    def _grant(
        self,
        account: MCPServiceAccount,
        server: MCPGatewayServer,
        *,
        user: User | None,
        installation: MCPServerInstallation,
        scope: str = "personal",
    ) -> MCPServiceAccountServerAccess:
        return MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            user=user,
            service_account=account,
            gateway_server=server,
            installation=installation,
            granted_by=user,
            scope=scope,
        )

    def _agent_results(self, credential_owner_id: int | None) -> list[ActiveInstallation]:
        return get_installations_for_sandbox(
            self.team.id,
            task_origin="support_reply",
            task_agent_key="support",
            credential_owner_id=credential_owner_id,
        )

    def test_workflow_discovery_only_describes_tools_on_a_project_grant(self) -> None:
        account = get_built_in_agent(self.team.id, "workflow")
        assert account is not None
        server = self._create_gateway_server(name="Calendar", url="https://calendar.example.com/mcp")
        MCPServerTemplate.objects.create(name=server.name, url=server.url, is_active=True)
        installation = self._create_installation(gateway_server=server, url=server.url)
        grant = self._grant(account, server, user=self.user, installation=installation)
        installation.tools.create(tool_name="book", input_schema={"type": "object"}, last_seen_at=timezone.now())

        catalog = workflow_connector_catalog(self.team.id, server.id)
        assert server.name in catalog["store"]
        assert catalog["servers"] == []
        grant.scope = "team"
        grant.save(update_fields=["scope"])
        [shared] = workflow_connector_catalog(self.team.id, server.id)["servers"]
        assert shared["gateway_server_id"] == str(server.id)
        assert shared["tools"] == [{"name": "book", "input_schema": {"type": "object"}, "status": "needs_approval"}]

        server.is_team_enabled = False
        server.save(update_fields=["is_team_enabled"])
        blocked = workflow_connector_catalog(self.team.id, server.id)
        assert server.name not in blocked["store"]
        assert server.name in blocked["disabled_in_store"]

    def test_agent_run_mounts_its_owners_grants_plus_teammates_team_shares(self) -> None:
        account = self._support_agent()
        teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
        own_server = self._create_gateway_server(name="Own", url="https://own.example.com/mcp")
        team_server = self._create_gateway_server(name="Team", url="https://team.example.com/mcp")
        private_server = self._create_gateway_server(name="Private", url="https://private.example.com/mcp")
        own = self._create_installation(gateway_server=own_server, url=own_server.url)
        team_shared = self._create_installation(user=teammate, gateway_server=team_server, url=team_server.url)
        teammate_private = self._create_installation(
            user=teammate, gateway_server=private_server, url=private_server.url
        )
        self._grant(account, own_server, user=self.user, installation=own)
        self._grant(account, team_server, user=teammate, installation=team_shared, scope="team")
        self._grant(account, private_server, user=teammate, installation=teammate_private)

        results = self._agent_results(self.user.id)

        assert {result.id for result in results} == {str(own.id), str(team_shared.id)}

    def test_agent_run_without_a_credential_owner_mounts_only_team_shares(self) -> None:
        account = self._support_agent()
        team_server = self._create_gateway_server(name="Team", url="https://team.example.com/mcp")
        personal_server = self._create_gateway_server(name="Personal", url="https://personal.example.com/mcp")
        team_shared = self._create_installation(gateway_server=team_server, url=team_server.url)
        personal = self._create_installation(gateway_server=personal_server, url=personal_server.url)
        self._grant(account, team_server, user=self.user, installation=team_shared, scope="team")
        self._grant(account, personal_server, user=self.user, installation=personal)

        results = self._agent_results(None)

        assert [result.id for result in results] == [str(team_shared.id)]
        principal = resolve_gateway_agent_token(results[0].proxy_token or "")
        assert principal is not None
        assert principal.credential_owner_id is None

    def test_per_scout_allowlist_gates_grants_of_every_scope(self) -> None:
        account = self._support_agent()
        teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
        picked_server = self._create_gateway_server(name="Picked", url="https://picked.example.com/mcp")
        dropped_server = self._create_gateway_server(name="Dropped", url="https://dropped.example.com/mcp")
        picked = self._create_installation(user=teammate, gateway_server=picked_server, url=picked_server.url)
        dropped = self._create_installation(user=teammate, gateway_server=dropped_server, url=dropped_server.url)
        self._grant(account, picked_server, user=teammate, installation=picked, scope="team")
        self._grant(account, dropped_server, user=teammate, installation=dropped, scope="team")

        def resolve(allowed: list[str] | None) -> set[str]:
            # No credential owner, like a scout run: only team shares are reachable, and the
            # allowlist picks which of them mount.
            return {
                result.id
                for result in get_installations_for_sandbox(
                    self.team.id,
                    task_origin="support_reply",
                    task_agent_key="support",
                    allowed_gateway_server_ids=allowed,
                )
            }

        assert resolve([str(picked_server.id)]) == {str(picked.id)}
        # An empty selection mounts nothing at all: team shares are gated too, so a scout
        # with no servers selected runs without MCP servers.
        assert resolve([]) == set()
        assert resolve(None) == {str(picked.id), str(dropped.id)}

    @parameterized.expand(
        [
            ("token_needs_reconnect", "needs_reconnect"),
            ("teammates_token_needs_reconnect", "teammate_needs_reconnect"),
            ("both_tokens_need_reconnect", "needs_reconnect"),
            ("connection_turned_off", "needs_reconnect"),
            ("server_turned_off_for_team", "server_disabled"),
            ("no_grant", "not_shared"),
            ("posthog_credential", "owner_only"),
            ("teammate_share_still_works", None),
        ]
    )
    def test_agent_run_reports_why_a_selected_server_is_not_mounted(
        self, case: str, expected_reason: UnmountedInstallationReason | None
    ) -> None:
        account = get_built_in_agent(self.team.id, "workflow")
        assert account is not None
        server = self._create_gateway_server(
            name="Linear", url="https://mcp.linear.app/mcp", is_team_enabled=case != "server_turned_off_for_team"
        )
        teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
        needs_reauth = {"access_token": "tok", "needs_reauth": True}
        if case == "both_tokens_need_reconnect":
            teammates_broken = self._create_installation(
                user=teammate,
                gateway_server=server,
                url=server.url,
                auth_type="oauth",
                sensitive_configuration=needs_reauth,
            )
            self._grant(account, server, user=teammate, installation=teammates_broken, scope="team")
        grantor = teammate if case == "teammates_token_needs_reconnect" else self.user
        installation = self._create_installation(
            user=grantor,
            gateway_server=server,
            url=server.url,
            auth_type="oauth",
            is_enabled=case != "connection_turned_off",
            sensitive_configuration=needs_reauth
            if case
            in (
                "token_needs_reconnect",
                "teammates_token_needs_reconnect",
                "both_tokens_need_reconnect",
                "teammate_share_still_works",
            )
            else {"access_token": "pha_" + "x" * 40 if case == "posthog_credential" else "tok"},
        )
        if case != "no_grant":
            self._grant(account, server, user=grantor, installation=installation, scope="team")
        if case == "teammate_share_still_works":
            working = self._create_installation(user=teammate, gateway_server=server, url=server.url)
            self._grant(account, server, user=teammate, installation=working, scope="team")

        resolution = resolve_installations_for_sandbox(
            self.team.id,
            task_origin="workflow",
            task_agent_key="workflow",
            credential_owner_id=self.user.id,
            allowed_gateway_server_ids=[str(server.id)],
        )

        assert bool(resolution.mounted) == (expected_reason is None)
        assert resolution.unmounted == (
            (UnmountedInstallation(id=str(server.id), name="Linear", scope="team", reason=expected_reason),)
            if expected_reason is not None
            else ()
        )

    def test_installation_allowlist_narrows_the_member_path_only(self) -> None:
        kept = self._create_installation(scope="shared", display_name="Kept", url="https://kept.example.com/mcp")
        self._create_installation(scope="shared", display_name="Dropped", url="https://dropped.example.com/mcp")
        account = self._support_agent()
        server = self._create_gateway_server(name="Team", url="https://team.example.com/mcp")
        team_shared = self._create_installation(gateway_server=server, url=server.url)
        self._grant(account, server, user=self.user, installation=team_shared, scope="team")

        member = get_installations_for_sandbox(self.team.id, allowed_installation_ids=[str(kept.id)])
        member_empty = get_installations_for_sandbox(self.team.id, allowed_installation_ids=[])
        # A workflow run's snapshot carries no installation ids, so the agent path must not be
        # emptied by the closed member allowlist that comes with it.
        agent = get_installations_for_sandbox(
            self.team.id, task_origin="support_reply", task_agent_key="support", allowed_installation_ids=[]
        )

        assert [result.id for result in member] == [str(kept.id)]
        assert member_empty == []
        assert [result.id for result in agent] == [str(team_shared.id)]

    def test_resolves_saved_connectors_to_the_servers_an_agent_run_reaches(self) -> None:
        account = get_built_in_agent(self.team.id, "workflow")
        assert account is not None
        teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
        team_server = self._create_gateway_server(name="Team", url="https://team.example.com/mcp")
        personal_server = self._create_gateway_server(name="Personal", url="https://personal.example.com/mcp")
        disabled_server = self._create_gateway_server(
            name="Disabled", url="https://disabled.example.com/mcp", is_team_enabled=False
        )
        unshared_server = self._create_gateway_server(name="Unshared", url="https://unshared.example.com/mcp")
        team_shared = self._create_installation(user=teammate, gateway_server=team_server, url=team_server.url)
        personal = self._create_installation(gateway_server=personal_server, url=personal_server.url)
        disabled = self._create_installation(user=teammate, gateway_server=disabled_server, url=disabled_server.url)
        self._grant(account, team_server, user=teammate, installation=team_shared, scope="team")
        self._grant(account, personal_server, user=self.user, installation=personal)
        self._grant(account, disabled_server, user=teammate, installation=disabled, scope="team")
        connector_ids = [
            str(team_server.id),
            # A selection saved before connectors were keyed by gateway server names the
            # installation; it still resolves to the server that installation sits on.
            str(team_shared.id),
            str(personal_server.id),
            str(disabled_server.id),
            str(unshared_server.id),
            "not-a-uuid",
        ]

        resolve = lambda owner_id: resolve_agent_gateway_server_ids(
            self.team.id, agent_key="workflow", credential_owner_id=owner_id, connector_ids=connector_ids
        )

        assert resolve(None) == {
            str(team_server.id): str(team_server.id),
            str(team_shared.id): str(team_server.id),
            str(personal_server.id): None,
            str(disabled_server.id): None,
            str(unshared_server.id): None,
            "not-a-uuid": None,
        }
        # A run with a credential owner also reaches that owner's personal grants.
        assert resolve(self.user.id)[str(personal_server.id)] == str(personal_server.id)

    def test_sandbox_server_names_match_what_the_sandbox_mounts(self) -> None:
        # The names projection backs prompt steering (a scout's run prompt names its mounted
        # servers before launch). If it drifts from the mount resolution — a reimplementation
        # with its own query that skips the allowlist or grant filtering — the prompt names
        # servers the sandbox doesn't hold.
        account = self._support_agent()
        teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
        picked_server = self._create_gateway_server(name="Picked", url="https://picked.example.com/mcp")
        dropped_server = self._create_gateway_server(name="Dropped", url="https://dropped.example.com/mcp")
        picked = self._create_installation(
            user=teammate, gateway_server=picked_server, url=picked_server.url, display_name="Linear"
        )
        dropped = self._create_installation(
            user=teammate, gateway_server=dropped_server, url=dropped_server.url, display_name="Notion"
        )
        self._grant(account, picked_server, user=teammate, installation=picked, scope="team")
        self._grant(account, dropped_server, user=teammate, installation=dropped, scope="team")

        names = get_sandbox_mcp_server_names(
            self.team.id,
            task_origin="support_reply",
            task_agent_key="support",
            allowed_gateway_server_ids=[str(picked_server.id)],
        )

        assert names == ["Linear"]

    def test_per_scout_allowlist_gates_a_credential_owners_personal_grant_too(self) -> None:
        account = self._support_agent()
        server = self._create_gateway_server(name="Owned", url="https://owned.example.com/mcp")
        other_server = self._create_gateway_server(name="Other", url="https://other.example.com/mcp")
        owned = self._create_installation(gateway_server=server, url=server.url)
        self._grant(account, server, user=self.user, installation=owned)

        results = get_installations_for_sandbox(
            self.team.id,
            task_origin="support_reply",
            task_agent_key="support",
            credential_owner_id=self.user.id,
            allowed_gateway_server_ids=[str(other_server.id)],
        )

        assert results == []

    def test_owner_credential_wins_over_a_teammates_team_share_of_the_same_server(self) -> None:
        account = self._support_agent()
        teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
        server = self._create_gateway_server(name="Shared server", url="https://shared.example.com/mcp")
        own = self._create_installation(gateway_server=server, url=server.url)
        teammate_installation = self._create_installation(user=teammate, gateway_server=server, url=server.url)
        self._grant(account, server, user=self.user, installation=own)
        self._grant(account, server, user=teammate, installation=teammate_installation, scope="team")

        results = self._agent_results(self.user.id)

        assert [result.id for result in results] == [str(own.id)]

    def test_every_team_share_of_one_server_mounts_under_its_owners_id(self) -> None:
        account = self._support_agent()
        teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
        server = self._create_gateway_server(name="Shared server", url="https://shared.example.com/mcp")
        mine = self._create_installation(gateway_server=server, url=server.url, display_name="Notion")
        theirs = self._create_installation(user=teammate, gateway_server=server, url=server.url, display_name="Notion")
        self._grant(account, server, user=self.user, installation=mine, scope="team")
        self._grant(account, server, user=teammate, installation=theirs, scope="team")

        results = self._agent_results(None)

        assert {result.id for result in results} == {str(mine.id), str(theirs.id)}
        # Sandboxes key servers by name and the gateway resolves a credential from the
        # proxy path, so both have to be unique per mounted grant.
        assert {result.name for result in results} == {
            f"Notion (#{self.user.id})",
            f"Notion (#{teammate.id})",
        }
        assert {result.proxy_path for result in results} == {
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/?credential_owner={self.user.id}",
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/?credential_owner={teammate.id}",
        }

    @parameterized.expand(
        [
            ("credential_deleted", "deleted"),
            ("oauth_needs_reauth", "unready_oauth"),
            ("installation_disabled", "disabled"),
        ]
    )
    def test_broken_own_grant_does_not_suppress_a_working_team_share(self, _name: str, breakage: str) -> None:
        account = self._support_agent()
        teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
        server = self._create_gateway_server(name="Shared server", url="https://shared.example.com/mcp")
        own_kwargs: dict = {"gateway_server": server, "url": server.url}
        if breakage == "unready_oauth":
            own_kwargs |= {"auth_type": "oauth", "sensitive_configuration": {"needs_reauth": True}}
        if breakage == "disabled":
            own_kwargs |= {"is_enabled": False}
        own = self._create_installation(**own_kwargs)
        teammate_installation = self._create_installation(user=teammate, gateway_server=server, url=server.url)
        own_grant = self._grant(account, server, user=self.user, installation=own)
        self._grant(account, server, user=teammate, installation=teammate_installation, scope="team")
        if breakage == "deleted":
            own.delete()
            own_grant.refresh_from_db()
            assert own_grant.installation_id is None

        results = self._agent_results(self.user.id)

        assert [result.id for result in results] == [str(teammate_installation.id)]

    @parameterized.expand(
        [
            (f"{loss}_{run}", loss, run_has_owner)
            for loss in ("server_revoked", "deactivated", "removed_from_org")
            for run, run_has_owner in (("nobodys_run", False), ("teammates_run", True))
        ]
    )
    def test_team_share_of_member_who_lost_access_is_not_mounted(
        self, _name: str, loss: str, run_has_owner: bool
    ) -> None:
        account = self._support_agent()
        member = User.objects.create_and_join(self.organization, "leaving-member@posthog.com", "password")
        server = self._create_gateway_server(name="Lost access", url="https://lost-access.example.com/mcp")
        installation = self._create_installation(user=member, gateway_server=server, url=server.url)
        self._grant(account, server, user=member, installation=installation, scope="team")
        if loss == "server_revoked":
            MCPMemberServerRevocation.objects.for_team(self.team.id).create(
                team_id=self.team.id, gateway_server=server, user=member, revoked_by=self.user
            )
        elif loss == "deactivated":
            member.is_active = False
            member.save()
        else:
            OrganizationMembership.objects.filter(user=member, organization=self.organization).delete()

        assert self._agent_results(self.user.id if run_has_owner else None) == []

    @parameterized.expand([("nobodys_run", False), ("teammates_run", True)])
    def test_departed_members_connections_and_team_share_are_removed(self, _name: str, run_has_owner: bool) -> None:
        account = self._support_agent()
        departing = User.objects.create_and_join(self.organization, "departing@posthog.com", "password")
        other_org = Organization.objects.create(name="Other Org")
        departing.join(organization=other_org)
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        server = self._create_gateway_server(name="Granted", url="https://granted.example.com/mcp")
        connection = self._create_installation(user=departing, gateway_server=server, url=server.url)
        self._grant(account, server, user=departing, installation=connection, scope="team")
        self._create_installation(user=departing, scope="shared", url="https://shared.example.com/mcp")
        teammates_shared = self._create_installation(scope="shared", url="https://teammate.example.com/mcp")
        other_org_connection = self._create_installation(user=departing, team=other_team)
        credential_owner_id = self.user.id if run_has_owner else None
        assert [result.id for result in self._agent_results(credential_owner_id)] == [str(connection.id)]

        departing.leave(organization=self.organization)

        assert self._agent_results(credential_owner_id) == []
        assert not MCPServiceAccountServerAccess.objects.unscoped().filter(user=departing).exists()
        assert set(MCPServerInstallation.objects.values_list("id", flat=True)) == {
            teammates_shared.id,
            other_org_connection.id,
        }

    def test_team_scoped_grant_without_a_user_is_never_mounted(self) -> None:
        account = self._support_agent()
        server = self._create_gateway_server(name="Orphaned", url="https://orphaned.example.com/mcp")
        installation = self._create_installation(gateway_server=server, url=server.url)
        self._grant(account, server, user=None, installation=installation, scope="team")

        assert self._agent_results(None) == []
        assert self._agent_results(self.user.id) == []

    def test_built_in_agent_does_not_fall_back_after_delegated_credential_is_deleted(self) -> None:
        account = self._support_agent()
        server = self._create_gateway_server(
            name="Delegated",
            url="https://delegated.example.com/mcp",
        )
        self._create_installation(
            scope="shared",
            gateway_server=server,
            url=server.url,
            display_name="Shared",
        )
        delegated = self._create_installation(
            scope="personal",
            gateway_server=server,
            url=server.url,
            display_name="Delegated",
        )
        access = MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            user=self.user,
            service_account=account,
            gateway_server=server,
            installation=delegated,
            granted_by=self.user,
        )

        delegated.delete()

        access.refresh_from_db()
        assert access.installation_id is None
        assert (
            get_installations_for_sandbox(
                self.team.id,
                task_origin="support_reply",
                task_agent_key="support",
                credential_owner_id=self.user.id,
            )
            == []
        )

    def test_built_in_agent_blocked_when_admin_disables_server_for_team(self) -> None:
        account = self._support_agent()
        server = self._create_gateway_server(name="Granted", url="https://granted.example.com/mcp")
        delegated = self._create_installation(scope="personal", gateway_server=server, url=server.url)
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            user=self.user,
            service_account=account,
            gateway_server=server,
            installation=delegated,
            granted_by=self.user,
        )

        results = get_installations_for_sandbox(
            self.team.id,
            task_origin="support_reply",
            task_agent_key="support",
            credential_owner_id=self.user.id,
        )
        assert [result.id for result in results] == [str(delegated.id)]

        server.is_team_enabled = False
        server.save(update_fields=["is_team_enabled"])

        assert (
            get_installations_for_sandbox(
                self.team.id,
                task_origin="support_reply",
                task_agent_key="support",
                credential_owner_id=self.user.id,
            )
            == []
        )

    def test_other_users_personal_not_returned(self) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        self._create_installation(scope="personal", user=other_user)

        results = get_installations_for_sandbox(self.team.id, user_id=self.user.id, include_personal=True)

        assert len(results) == 0

    def test_personal_wins_over_shared_for_same_url(self) -> None:
        # The user acts as themselves rather than through the shared credential.
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        url = "https://mcp.same.example.com/mcp"
        self._create_installation(scope="shared", user=other_user, url=url, display_name="Shared")
        personal = self._create_installation(scope="personal", url=url, display_name="Personal")

        results = get_installations_for_sandbox(self.team.id, user_id=self.user.id, include_personal=True)

        assert [r.id for r in results] == [str(personal.id)]
        assert results[0].scope == "personal"

    def test_shared_returned_for_same_url_without_include_personal(self) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        url = "https://mcp.same.example.com/mcp"
        shared = self._create_installation(scope="shared", user=other_user, url=url)
        self._create_installation(scope="personal", url=url)

        results = get_installations_for_sandbox(self.team.id, user_id=self.user.id, include_personal=False)

        assert [r.id for r in results] == [str(shared.id)]
        assert results[0].scope == "shared"

    def test_different_urls_not_deduped(self) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        self._create_installation(scope="shared", user=other_user, url="https://shared.example.com/mcp")
        self._create_installation(scope="personal", url="https://personal.example.com/mcp")

        results = get_installations_for_sandbox(self.team.id, user_id=self.user.id, include_personal=True)

        assert {r.scope for r in results} == {"shared", "personal"}

    @parameterized.expand(
        [
            ("shared_include_personal", "shared", True, True),
            ("shared_no_personal", "shared", False, True),
            ("personal_include_personal", "personal", True, True),
            ("personal_no_personal", "personal", False, False),
        ]
    )
    def test_scope_gating_matrix(self, _name: str, scope: str, include_personal: bool, expected_included: bool) -> None:
        self._create_installation(scope=scope)

        results = get_installations_for_sandbox(self.team.id, user_id=self.user.id, include_personal=include_personal)

        assert (len(results) == 1) == expected_included


class TestCallMemberServerTool(BaseTest):
    HOST = "mcp.example.com"

    def _installation(self, **kwargs) -> MCPServerInstallation:
        defaults: dict = {
            "team": self.team,
            "user": self.user,
            "url": f"https://{self.HOST}/mcp",
            "auth_type": "api_key",
            "sensitive_configuration": {"api_key": "sk-test"},
        }
        defaults.update(kwargs)
        return MCPServerInstallation.objects.create(**defaults)

    def _tool(self, installation: MCPServerInstallation, name: str = "list_events", **kwargs) -> None:
        kwargs.setdefault("annotations", {"readOnlyHint": True})
        MCPServerInstallationTool.objects.create(
            installation=installation,
            tool_name=name,
            approval_state="approved",
            last_seen_at=timezone.now(),
            **kwargs,
        )

    def _call(self, name: str = "list_events", **kwargs):
        return call_member_server_tool(self.team.id, self.user.id, self.HOST, name, {"limit": 5}, **kwargs)

    @patch("products.mcp_store.backend.tools.fetch_upstream_tools")
    @patch("products.mcp_store.backend.facade.api.call_upstream_tool", return_value={"content": []})
    def test_a_tool_with_no_row_is_listed_before_the_call_is_refused(self, mock_call, mock_fetch) -> None:
        # A connection whose connect-time listing never landed holds no rows, and
        # without a re-listing it refuses every call for the life of the connection.
        self._installation()
        mock_fetch.return_value = UpstreamToolList(
            tools=[{"name": "list_events", "annotations": {"readOnlyHint": True}}]
        )

        # Freshly listed tools are opt-in, so policy answers the call now.
        assert self._call().status == "needs_approval"
        mock_call.assert_not_called()

    @patch("products.mcp_store.backend.tools.fetch_upstream_tools")
    @patch("products.mcp_store.backend.facade.api.call_upstream_tool", return_value={"content": []})
    def test_a_removed_tool_the_server_brought_back_is_callable_again(self, mock_call, mock_fetch) -> None:
        installation = self._installation()
        self._tool(installation, removed_at=timezone.now())
        mock_fetch.return_value = UpstreamToolList(
            tools=[{"name": "list_events", "annotations": {"readOnlyHint": True}}]
        )

        assert self._call().status == "ok"
        mock_call.assert_called_once()

    @patch(
        "products.mcp_store.backend.facade.api.call_upstream_tool",
        return_value={"content": [{"type": "text", "text": "3 events"}], "isError": False},
    )
    def test_prefers_the_members_own_connection_over_a_shared_one(self, mock_call) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._installation(user=other_user, scope="shared")
        own = self._installation()
        self._tool(shared)
        self._tool(own)

        outcome = self._call()

        assert outcome.status == "ok"
        assert outcome.content == ({"type": "text", "text": "3 events"},)
        assert mock_call.call_args.args[0].id == own.id

    @patch("products.mcp_store.backend.facade.api.call_upstream_tool", return_value={"content": []})
    def test_falls_back_to_the_teams_shared_connection(self, mock_call) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._installation(user=other_user, scope="shared")
        self._installation(user=other_user, url="https://mcp.example.com.evil.test/mcp")
        self._tool(shared)

        # The owner's approval does not carry over, so the teammate approves the call first.
        pending = self._call()
        assert pending.status == "needs_approval"
        assert self._call(approval_token=pending.approval_token).status == "ok"
        assert mock_call.call_args.args[0].id == shared.id

    @patch("products.mcp_store.backend.facade.api.call_upstream_tool")
    def test_never_borrows_a_shared_connection_whose_owner_was_deactivated(self, mock_call) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        self._tool(self._installation(user=other_user, scope="shared"))
        other_user.is_active = False
        other_user.save()

        assert self._call().status == "not_connected"
        assert member_server_hosts(self.team.id, self.user.id) == []
        mock_call.assert_not_called()

    @patch("products.mcp_store.backend.facade.api.call_upstream_tool")
    def test_never_borrows_a_teammates_personal_connection(self, mock_call) -> None:
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        self._tool(self._installation(user=other_user))

        assert self._call().status == "not_connected"
        mock_call.assert_not_called()

    @parameterized.expand(
        [
            ("destructive_name", "delete_event", {}, False, "write_blocked"),
            ("read_only_hint_cannot_clear_name", "delete_event", {"readOnlyHint": True}, False, "write_blocked"),
            (
                "destructive_hint",
                "list_events",
                {"readOnlyHint": True, "destructiveHint": True},
                False,
                "write_blocked",
            ),
            ("create", "create_issue", {"readOnlyHint": True}, False, "write_blocked"),
            ("update", "update_event", {"readOnlyHint": True}, False, "write_blocked"),
            ("send", "send_message", {"readOnlyHint": True}, False, "write_blocked"),
            ("unknown", "process_event", {"readOnlyHint": True}, False, "write_blocked"),
            ("mixed", "getOrCreateEvent", {"readOnlyHint": True}, False, "write_blocked"),
            ("missing_hint", "list_events", {}, False, "write_blocked"),
            ("read_name_marked_write", "list_events", {"readOnlyHint": False}, False, "write_blocked"),
            ("writes_allowed", "delete_event", {}, True, "ok"),
        ]
    )
    @patch("products.mcp_store.backend.facade.api.call_upstream_tool", return_value={"content": []})
    def test_allow_writes_gates_tools_that_may_write(
        self, _name, tool_name, annotations, allow_writes, expected_status, mock_call
    ) -> None:
        self._tool(self._installation(), name=tool_name, annotations=annotations)

        assert self._call(tool_name, allow_writes=allow_writes, approval_token="untrusted").status == expected_status
        assert mock_call.called is (expected_status == "ok")
        tools = member_server_tools(self.team.id, self.user.id, self.HOST)
        assert tools is not None
        assert tools[0].read_only is False

    @patch("products.mcp_store.backend.facade.api.call_upstream_tool")
    def test_disabled_gateway_server_blocks_without_calling_upstream(self, mock_call) -> None:
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team, name="Example", url=f"https://{self.HOST}/mcp", is_team_enabled=False
        )
        self._tool(self._installation(gateway_server=server))

        assert self._call(approval_token="untrusted").status == "blocked"
        mock_call.assert_not_called()

    @patch("products.mcp_store.backend.facade.api.call_upstream_tool", return_value={"content": []})
    def test_approval_applies_only_to_one_call(self, mock_call: MagicMock) -> None:
        installation = self._installation()
        self._tool(installation)
        installation.tools.update(approval_state="needs_approval")

        pending = self._call(allow_writes=False)
        assert pending.status == "needs_approval"
        assert pending.approval_token is not None
        mock_call.assert_not_called()
        assert self._call(approval_token=pending.approval_token, allow_writes=False).status == "ok"
        assert self._call(approval_token=pending.approval_token, allow_writes=False).status == "blocked"
        assert self._call().status == "needs_approval"
        assert mock_call.call_count == 1
        assert installation.tools.get().approval_state == "needs_approval"

    @parameterized.expand(
        [("disabled", "do_not_use", None, "blocked"), ("removed", "needs_approval", "removed", "tool_missing")]
    )
    @patch("products.mcp_store.backend.tools.fetch_upstream_tools", return_value=UpstreamToolList(tools=[]))
    @patch("products.mcp_store.backend.facade.api.call_upstream_tool")
    def test_approval_does_not_override_blocks(
        self,
        _name: str,
        approval_state: str,
        removed: str | None,
        expected: str,
        mock_call: MagicMock,
        _mock_fetch: MagicMock,
    ) -> None:
        installation = self._installation()
        self._tool(installation)
        installation.tools.update(approval_state="needs_approval")
        token = self._call().approval_token
        assert token is not None
        installation.tools.update(approval_state=approval_state, removed_at=timezone.now() if removed else None)

        assert self._call(approval_token=token, allow_writes=False).status == expected
        mock_call.assert_not_called()

    @patch("products.mcp_store.backend.facade.api.call_upstream_tool", return_value={"content": []})
    def test_org_rule_cannot_be_overridden_by_call_approval(self, mock_call: MagicMock) -> None:
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team, name="Calendar", url=f"https://{self.HOST}/mcp"
        )
        installation = self._installation(gateway_server=server)
        self._tool(installation)
        installation.tools.update(approval_state="needs_approval")
        token = self._call().approval_token
        assert token is not None
        MCPOrgRule.objects.for_team(self.team.id).create(
            team=self.team, name="Review calendar reads", effect="needs_approval", tool_pattern="list_events"
        )

        assert self._call(approval_token=token, allow_writes=False).status == "blocked"
        assert self._call().status == "blocked"
        mock_call.assert_not_called()
