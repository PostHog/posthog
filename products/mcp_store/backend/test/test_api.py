import uuid
import hashlib
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse, urlsplit

import pytest
import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, QueryMatchingTest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.core.signing import SignatureExpired
from django.db import connection
from django.http import HttpResponse
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import httpx
from parameterized import param, parameterized
from rest_framework import serializers, status
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from posthog.models import Organization, Team, User
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.organization import OrganizationMembership
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.user_integration import UserIntegration, user_slack_integration_from_identity
from posthog.security.url_validation import PinnedUrlVerdict
from posthog.test.anti_ssrf import mock_anti_ssrf_dns_lookup
from posthog.test.authentication_checks import covers_authentication

from products.mcp_store.backend.agents import create_gateway_agent_token, sync_built_in_agents
from products.mcp_store.backend.facade.api import (
    SLACK_MCP_URL,
    connect_slack_mcp_from_slack_link,
    slack_mcp_user_scopes,
)
from products.mcp_store.backend.gateway import link_installation_to_gateway
from products.mcp_store.backend.models import (
    MCPAuditEvent,
    MCPGatewayServer,
    MCPMemberServerRevocation,
    MCPOAuthState,
    MCPServerInstallation,
    MCPServerInstallationTool,
    MCPServerTemplate,
    MCPServiceAccount,
    MCPServiceAccountServerAccess,
    MCPToolPolicy,
    TeamMCPGatewayConfig,
)
from products.mcp_store.backend.oauth import DcrClientRegistration, DCRRegistrationRejectedError, OAuthAuthorizeURLError
from products.mcp_store.backend.presentation.agent_views import GatewayAgentAuthentication
from products.mcp_store.backend.presentation.gateway_views import (
    MAX_TOOL_POLICIES_PER_REQUEST,
    GatewayPoliciesUpsertSerializer,
    ServiceAccountAccessUpdateSerializer,
)
from products.mcp_store.backend.presentation.views import (
    RUN_INSTALL_DENIED,
    MCPOAuthRedirectViewSet,
    MCPServerInstallationViewSet,
    _is_valid_posthog_code_callback_url,
)
from products.mcp_store.backend.proxy import validate_installation_auth

ALLOWED_VERDICT = PinnedUrlVerdict(allowed=True, reason=None, pinned_ips=set())
SECRET_SERVER_URL = "https://user:pass@mcp.redact.example.com:8443/mcp/tok_abc?key=secret"
ALLOW_URL = patch("products.mcp_store.backend.url_policy.validate_url_and_pin_ips", return_value=ALLOWED_VERDICT)

POLICY_REQUEST_SERIALIZER_CASES = [
    ("policy_upsert", GatewayPoliciesUpsertSerializer, {}),
    (
        "service_account_access",
        ServiceAccountAccessUpdateSerializer,
        {
            "gateway_server_id": "00000000-0000-0000-0000-000000000001",
            "enabled": True,
        },
    ),
]


pytestmark = pytest.mark.usefixtures("pin_oauth_urls")


class TestIsValidPosthogCodeCallbackUrl(SimpleTestCase):
    @parameterized.expand(
        [
            ("array_scheme", "array://callback", True),
            ("twig_scheme", "twig://oauth/callback", False),
            ("posthog_code_scheme", "posthog-code://oauth/callback", True),
            ("https_rejected", "https://evil.com/redirect", False),
            ("http_rejected", "http://example.com/callback", False),
            ("javascript_rejected", "javascript:alert(1)", False),
            ("empty_string", "", False),
        ]
    )
    def test_callback_url_validation(self, _name, url, expected):
        assert _is_valid_posthog_code_callback_url(url) == expected


class TestMCPServerTemplateIconKeyNormalization(TestCase):
    @parameterized.expand(
        [
            ("simple_lowercase", "notion", "notion"),
            ("titlecase", "Notion", "notion"),
            ("multi_word", "PostHog MCP", "posthog_mcp"),
            ("multi_space", "Cisco   ThousandEyes", "cisco_thousandeyes"),
            ("leading_trailing_whitespace", "  Linear  ", "linear"),
            ("empty", "", ""),
            ("whitespace_only", "   ", ""),
        ]
    )
    def test_save_normalizes_icon_key(self, _name, raw, expected):
        template = MCPServerTemplate.objects.create(
            name=f"Test-{_name}",
            url=f"https://mcp.example.com/{_name}",
            auth_type="api_key",
            icon_key=raw,
        )
        template.refresh_from_db()
        assert template.icon_key == expected

    @parameterized.expand(
        [
            ("bare_hostname", "linear.app", "linear.app"),
            ("uppercase_with_scheme", "HTTPS://Linear.APP/", "linear.app"),
            ("whitespace", "  notion.com ", "notion.com"),
            ("empty", "", ""),
            ("scheme_with_path", "https://linear.app/brand/assets", "linear.app"),
            ("bare_with_path", "linear.app/brand", "linear.app"),
            ("query_string", "linear.app?token=x", "linear.app"),
            ("port_and_trailing_dot", "linear.app.:8443", "linear.app"),
        ]
    )
    def test_save_normalizes_icon_domain(self, _name, raw, expected):
        # Admin- or sync-set values must land as bare lowercase hostnames, or the
        # logo.dev proxy URL the frontend builds from them 404s.
        template = MCPServerTemplate.objects.create(
            name=f"Test-domain-{_name}",
            url=f"https://mcp.example.com/domain-{_name}",
            auth_type="api_key",
            icon_domain=raw,
        )
        template.refresh_from_db()
        assert template.icon_domain == expected


class TestMCPGatewayRequestSerializerValidation(SimpleTestCase):
    @parameterized.expand(POLICY_REQUEST_SERIALIZER_CASES)
    def test_rejects_tool_names_longer_than_database_field(
        self,
        _name: str,
        serializer_class: type[serializers.Serializer],
        base_data: dict[str, object],
    ) -> None:
        serializer = serializer_class(
            data={
                **base_data,
                "policies": [{"tool_name": "x" * 201, "policy_state": "approved"}],
            }
        )

        assert not serializer.is_valid()
        assert serializer.errors["policies"][0]["tool_name"][0].code == "max_length"

    @parameterized.expand(POLICY_REQUEST_SERIALIZER_CASES)
    def test_rejects_oversized_policy_batches(
        self,
        _name: str,
        serializer_class: type[serializers.Serializer],
        base_data: dict[str, object],
    ) -> None:
        serializer = serializer_class(
            data={
                **base_data,
                "policies": [
                    {"tool_name": f"tool_{index}", "policy_state": "approved"}
                    for index in range(MAX_TOOL_POLICIES_PER_REQUEST + 1)
                ],
            }
        )

        assert not serializer.is_valid()
        assert serializer.errors["policies"][0].code == "max_length"


class TestMCPServerAPI(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def _create_active_template(self, **overrides) -> MCPServerTemplate:
        import uuid as _uuid

        defaults = {
            "name": f"Test-{_uuid.uuid4().hex[:6]}",
            "url": f"https://mcp.test-{_uuid.uuid4().hex[:8]}.example.com/mcp",
            "description": "Test integration",
            "auth_type": "oauth",
            "icon_key": "test",
            "is_active": True,
            "oauth_metadata": {
                "authorization_endpoint": "https://auth.test.example.com/authorize",
                "token_endpoint": "https://auth.test.example.com/token",
            },
            "oauth_credentials": {"client_id": "test-client-id"},
        }
        defaults.update(overrides)
        return MCPServerTemplate.objects.create(**defaults)

    def test_list_servers_returns_active_templates(self):
        active_a = self._create_active_template()
        active_b = self._create_active_template()
        self._create_active_template(is_active=False)

        response = self.client.get(f"/api/environments/{self.team.id}/mcp_servers/")
        assert response.status_code == status.HTTP_200_OK
        names = {s["name"] for s in response.json()["results"]}
        assert {active_a.name, active_b.name}.issubset(names)
        # Inactive templates must not be in the listing (check by name not presence of hidden)
        inactive_names = set(MCPServerTemplate.objects.filter(is_active=False).values_list("name", flat=True))
        assert inactive_names.isdisjoint(names)

    def test_list_servers_entries_match_serializer_schema(self):
        self._create_active_template()
        response = self.client.get(f"/api/environments/{self.team.id}/mcp_servers/")
        expected_keys = {
            "id",
            "name",
            "url",
            "docs_url",
            "description",
            "auth_type",
            "icon_key",
            "icon_domain",
            "category",
        }
        results = response.json()["results"]
        assert len(results) >= 1
        for entry in results:
            assert set(entry.keys()) == expected_keys

    def test_create_not_allowed(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_servers/",
            data={"name": "My Server", "url": "https://mcp.example.com"},
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    @parameterized.expand(
        [
            ("path_traversal", "linear.app/../evil"),
            ("full_url", "https://evil.example"),
            ("query_injection", "linear.app?token=steal"),
            ("empty", ""),
            ("single_label", "localhost"),
            ("overlong_hostname", "a." * 127 + "com"),
        ]
    )
    def test_icon_rejects_non_hostname_domains(self, _name, bad_domain):
        # The domain param becomes a path segment of img.logo.dev/{domain} — anything but a bare
        # hostname must be rejected or the endpoint can be steered off the logo host.
        response = self.client.get(f"/api/environments/{self.team.id}/mcp_servers/icon/", data={"domain": bad_domain})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("no_theme", {"domain": "linear.app"}, None),
            ("dark_theme", {"domain": "linear.app", "theme": "dark"}, "dark"),
            ("unknown_theme_dropped", {"domain": "linear.app", "theme": "neon"}, None),
            ("case_and_fqdn_dot_canonicalized", {"domain": "LINEAR.APP."}, None),
        ]
    )
    def test_icon_proxies_valid_domain(self, _name, params, expected_theme):
        # Both halves of the icon cache key must stay canonical: unknown themes are dropped
        # rather than forwarded, and the domain is lowercased with any FQDN trailing dot
        # stripped so case variants can't mint separate cache entries.
        with patch("products.mcp_store.backend.presentation.views.CDPIconsService") as service:
            service.return_value.get_icon_http_response.return_value = HttpResponse(b"png", content_type="image/png")
            response = self.client.get(f"/api/environments/{self.team.id}/mcp_servers/icon/", data=params)
        assert response.status_code == status.HTTP_200_OK
        service.return_value.get_icon_http_response.assert_called_once_with(
            "linear.app", theme=expected_theme, fallback="404", team_id=self.team.id
        )

    def test_icon_allows_oauth_project_read_scope(self):
        oauth_application = OAuthApplication.objects.create(
            name="MCP icon test",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=oauth_application,
            token="pha_test_mcp_icon",
            expires=timezone.now() + timedelta(hours=1),
            scope="project:read",
        )
        client = APIClient()

        with patch("products.mcp_store.backend.presentation.views.CDPIconsService") as service:
            service.return_value.get_icon_http_response.return_value = HttpResponse(b"png", content_type="image/png")
            response = client.get(
                f"/api/environments/{self.team.id}/mcp_servers/icon/",
                data={"domain": "linear.app"},
                headers={"authorization": f"Bearer {access_token.token}"},
            )

        assert response.status_code == status.HTTP_200_OK

    def test_unauthenticated_access(self):
        client = APIClient()
        response = client.get(f"/api/environments/{self.team.id}/mcp_servers/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestMCPGatewayServerAPI(APIBaseTest):
    def _api_url(self, suffix: str = "") -> str:
        base = f"/api/projects/{self.team.id}/mcp_gateway/servers/"
        return f"{base}{suffix}" if suffix else base

    def _make_admin(self) -> None:
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

    def _make_member(self) -> None:
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

    def _template(self, name: str, *, active: bool = True, auth_type: str = "oauth") -> MCPServerTemplate:
        return MCPServerTemplate.objects.create(
            name=name,
            url=f"https://mcp.{name.lower()}.gateway-test.example.com/mcp",
            description=f"{name} integration",
            auth_type=auth_type,
            category="dev",
            is_active=active,
        )

    def _server_with_personal_tool(
        self, *, approval_state: str = "approved"
    ) -> tuple[MCPGatewayServer, MCPServerInstallation, MCPServerInstallationTool]:
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Ceiling test",
            url="https://mcp.ceiling-test.example.com/mcp",
            created_by=self.user,
        )
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name=server.name,
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "secret"},
            scope="personal",
            gateway_server=server,
        )
        tool = MCPServerInstallationTool.objects.create(
            installation=installation,
            tool_name="create_issue",
            description="Create an issue",
            approval_state=approval_state,
            last_seen_at=timezone.now(),
        )
        return server, installation, tool

    @parameterized.expand(
        [
            ("member", False, False, "https://mcp.redact.example.com:8443"),
            ("member_who_registered_it", False, True, SECRET_SERVER_URL),
            ("admin", True, False, SECRET_SERVER_URL),
        ]
    )
    def test_server_url_is_reduced_to_its_origin_for_members_who_did_not_register_it(
        self, _name: str, is_admin: bool, registered_it: bool, expected_url: str
    ) -> None:
        if is_admin:
            self._make_admin()
        else:
            self._make_member()
        registrant = self.user if registered_it else self._create_user("registrant@posthog.com")
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team, name="Secret path", url=SECRET_SERVER_URL, created_by=registrant
        )

        listed = self.client.get(self._api_url()).json()["results"]
        retrieved = self.client.get(self._api_url(f"{server.id}/")).json()

        assert [listed[0]["url"], retrieved["url"]] == [expected_url, expected_url]

    def test_list_returns_only_registered_servers_without_materializing_catalog_templates(self) -> None:
        self._make_admin()
        untouched = self._template("Untouched")
        registered = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Registered",
            url="https://mcp.registered.gateway-test.example.com/mcp",
            created_by=self.user,
        )

        response = self.client.get(self._api_url())

        assert response.status_code == status.HTTP_200_OK
        assert [result["id"] for result in response.json()["results"]] == [str(registered.id)]
        assert not MCPGatewayServer.objects.for_team(self.team.id).filter(url=untouched.url).exists()

    def test_list_exposes_the_auth_type_members_connect_with(self) -> None:
        self._make_admin()
        template = self._template("API key", auth_type="api_key")
        template_server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name=template.name,
            url=template.url,
            template=template,
            created_by=self.user,
        )
        custom = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Custom",
            url="https://mcp.custom-auth.gateway-test.example.com/mcp",
            auth_type="api_key",
            created_by=self.user,
        )
        legacy_custom = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Legacy custom",
            url="https://mcp.legacy-auth.gateway-test.example.com/mcp",
            created_by=self.user,
        )

        response = self.client.get(self._api_url())

        assert response.status_code == status.HTTP_200_OK
        by_id = {result["id"]: result for result in response.json()["results"]}
        assert by_id[str(template_server.id)]["template_auth_type"] == "api_key"
        assert by_id[str(template_server.id)]["auth_type"] == "api_key"
        assert by_id[str(custom.id)]["template_auth_type"] is None
        assert by_id[str(custom.id)]["auth_type"] == "api_key"
        assert by_id[str(legacy_custom.id)]["auth_type"] is None

    def test_disabled_catalog_server_is_hidden_from_members_but_visible_to_admins(self) -> None:
        self._make_admin()
        template = self._template("Visibility")
        disable_response = self.client.post(
            self._api_url("set_template_enabled/"),
            data={"template_id": str(template.id), "enabled": False},
            format="json",
        )
        assert disable_response.status_code == status.HTTP_200_OK
        server_id = disable_response.json()["id"]

        admin_response = self.client.get(self._api_url())
        admin_result = next(result for result in admin_response.json()["results"] if result["id"] == server_id)
        assert admin_result["is_team_enabled"] is False

        self._make_member()
        member_response = self.client.get(self._api_url())
        assert member_response.status_code == status.HTTP_200_OK
        assert server_id not in {result["id"] for result in member_response.json()["results"]}

    def test_set_template_enabled_materializes_a_row_and_is_idempotent(self) -> None:
        self._make_admin()
        template = self._template("Materialize")

        first_response = self.client.post(
            self._api_url("set_template_enabled/"),
            data={"template_id": str(template.id), "enabled": False},
            format="json",
        )
        repeat_response = self.client.post(
            self._api_url("set_template_enabled/"),
            data={"template_id": str(template.id), "enabled": False},
            format="json",
        )

        assert first_response.status_code == status.HTTP_200_OK
        assert repeat_response.status_code == status.HTTP_200_OK
        assert first_response.json()["is_team_enabled"] is False
        assert first_response.json()["template_id"] == str(template.id)
        server = MCPGatewayServer.objects.for_team(self.team.id).get(url=template.url)
        assert server.is_team_enabled is False
        assert server.template_id == template.id
        assert server.created_by_id == self.user.id

        reenable_response = self.client.post(
            self._api_url("set_template_enabled/"),
            data={"template_id": str(template.id), "enabled": True},
            format="json",
        )

        assert reenable_response.status_code == status.HTTP_200_OK
        reenabled = MCPGatewayServer.objects.for_team(self.team.id).get(url=template.url)
        assert reenabled.id == server.id
        assert reenabled.is_team_enabled is True

    def test_set_template_enabled_adopts_existing_templateless_row_with_same_url(self) -> None:
        self._make_admin()
        template = self._template("Adopt")
        existing = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Existing custom name",
            url=template.url,
            created_by=self.user,
        )

        response = self.client.post(
            self._api_url("set_template_enabled/"),
            data={"template_id": str(template.id), "enabled": False},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["id"] == str(existing.id)
        existing.refresh_from_db()
        assert existing.template_id == template.id
        assert existing.is_team_enabled is False
        assert existing.name == "Existing custom name"
        assert MCPGatewayServer.objects.for_team(self.team.id).filter(url=template.url).count() == 1

    def test_set_template_enabled_is_admin_only(self) -> None:
        self._make_member()
        template = self._template("Member blocked")

        response = self.client.post(
            self._api_url("set_template_enabled/"),
            data={"template_id": str(template.id), "enabled": False},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not MCPGatewayServer.objects.for_team(self.team.id).filter(url=template.url).exists()

    @parameterized.expand([("inactive",), ("unknown",)])
    def test_set_template_enabled_returns_404_for_unavailable_templates(self, scenario: str) -> None:
        import uuid as _uuid

        self._make_admin()
        template_id = self._template("Inactive", active=False).id if scenario == "inactive" else _uuid.uuid4()

        response = self.client.post(
            self._api_url("set_template_enabled/"),
            data={"template_id": str(template_id), "enabled": False},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not MCPGatewayServer.objects.for_team(self.team.id).exists()

    def test_delete_disables_linked_installations_only(self) -> None:
        self._make_admin()
        server, own_installation, _tool = self._server_with_personal_tool()
        other_user = self._create_user("other-delete-member@posthog.com")
        other_installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=other_user,
            display_name=server.name,
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "other-secret"},
            scope="personal",
            gateway_server=server,
        )
        unrelated_server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Unrelated server",
            url="https://mcp.unrelated-delete-test.example.com/mcp",
            created_by=self.user,
        )
        unrelated_installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name=unrelated_server.name,
            url=unrelated_server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "unrelated-secret"},
            scope="personal",
            gateway_server=unrelated_server,
        )

        response = self.client.delete(self._api_url(f"{server.id}/"))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not MCPGatewayServer.objects.for_team(self.team.id).filter(id=server.id).exists()
        for installation in (own_installation, other_installation):
            installation.refresh_from_db()
            assert installation.is_enabled is False
            assert installation.gateway_server_id is None
        unrelated_installation.refresh_from_db()
        assert unrelated_installation.is_enabled is True
        assert unrelated_installation.gateway_server_id == unrelated_server.id

    @parameterized.expand([("list", False), ("retrieve", True)])
    def test_member_metadata_is_visible_only_to_admins(self, _name: str, retrieve: bool) -> None:
        self._make_admin()
        server, own_installation, _tool = self._server_with_personal_tool()
        other_user = self._create_user("other-gateway-member@posthog.com")
        other_installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=other_user,
            display_name=server.name,
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "other-secret"},
            scope="personal",
            gateway_server=server,
        )
        MCPMemberServerRevocation.objects.for_team(self.team.id).create(
            team=self.team,
            gateway_server=server,
            user=other_user,
            revoked_by=self.user,
        )
        url = self._api_url(f"{server.id}/") if retrieve else self._api_url()

        admin_response = self.client.get(url)

        assert admin_response.status_code == status.HTTP_200_OK
        admin_payload = (
            admin_response.json()
            if retrieve
            else next(result for result in admin_response.json()["results"] if result["id"] == str(server.id))
        )
        assert {connection["installation_id"] for connection in admin_payload["connections"]} == {
            str(own_installation.id),
            str(other_installation.id),
        }
        assert admin_payload["revoked_user_ids"] == [other_user.id]

        self._make_member()
        member_response = self.client.get(url)

        assert member_response.status_code == status.HTTP_200_OK
        member_payload = (
            member_response.json()
            if retrieve
            else next(result for result in member_response.json()["results"] if result["id"] == str(server.id))
        )
        assert member_payload["connections"] == []
        assert member_payload["revoked_user_ids"] == []
        assert member_payload["your_connection"]["installation_id"] == str(own_installation.id)
        assert member_payload["is_revoked_for_you"] is False

    def test_team_policy_is_a_ceiling_for_member_and_legacy_tool_views(self) -> None:
        self._make_admin()
        server, installation, _tool = self._server_with_personal_tool(approval_state="approved")
        MCPToolPolicy.objects.for_team(self.team.id).create(
            team=self.team,
            gateway_server=server,
            tool_name="create_issue",
            scope_type="member",
            scope_user=self.user,
            state="approved",
        )

        team_response = self.client.post(
            self._api_url(f"{server.id}/policies/"),
            data={
                "scope_type": "team",
                "policies": [{"tool_name": "create_issue", "policy_state": "needs_approval"}],
            },
            format="json",
        )

        assert team_response.status_code == status.HTTP_200_OK
        assert team_response.json()["results"][0]["policy_state"] == "needs_approval"

        self._make_member()
        member_response = self.client.get(
            self._api_url(f"{server.id}/tools/"),
            {"scope_type": "member"},
        )
        assert member_response.status_code == status.HTTP_200_OK
        member_tool = member_response.json()["results"][0]
        assert member_tool["policy_state"] == "needs_approval"
        assert member_tool["team_state"] == "needs_approval"
        assert member_tool["decided_by"] == "team"
        assert member_tool["locked"] is False

        legacy_response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/tools/"
        )
        assert legacy_response.status_code == status.HTTP_200_OK
        legacy_tool = legacy_response.json()["results"][0]
        assert legacy_tool["approval_state"] == "needs_approval"
        assert legacy_tool["team_state"] == "needs_approval"
        assert legacy_tool["decided_by"] == "team"
        assert legacy_tool["locked"] is False

    def test_policy_upsert_rejects_oversized_tool_names_without_writes(self) -> None:
        self._make_admin()
        server, _installation, _tool = self._server_with_personal_tool()

        response = self.client.post(
            self._api_url(f"{server.id}/policies/"),
            data={
                "scope_type": "team",
                "policies": [{"tool_name": "x" * 201, "policy_state": "approved"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not MCPToolPolicy.objects.for_team(self.team.id).filter(gateway_server=server).exists()

    def test_member_can_choose_below_team_ceiling_but_not_above_it(self) -> None:
        self._make_admin()
        server, installation, _tool = self._server_with_personal_tool(approval_state="needs_approval")
        team_response = self.client.post(
            self._api_url(f"{server.id}/policies/"),
            data={
                "scope_type": "team",
                "policies": [{"tool_name": "create_issue", "policy_state": "needs_approval"}],
            },
            format="json",
        )
        assert team_response.status_code == status.HTTP_200_OK

        self._make_member()
        stricter_response = self.client.post(
            self._api_url(f"{server.id}/policies/"),
            data={
                "scope_type": "member",
                "policies": [{"tool_name": "create_issue", "policy_state": "do_not_use"}],
            },
            format="json",
        )
        assert stricter_response.status_code == status.HTTP_200_OK
        assert stricter_response.json()["results"][0]["policy_state"] == "do_not_use"
        assert stricter_response.json()["results"][0]["decided_by"] == "scope"

        above_ceiling_response = self.client.post(
            self._api_url(f"{server.id}/policies/"),
            data={
                "scope_type": "member",
                "policies": [{"tool_name": "create_issue", "policy_state": "approved"}],
            },
            format="json",
        )
        assert above_ceiling_response.status_code == status.HTTP_400_BAD_REQUEST

        legacy_above_ceiling_response = self.client.patch(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/tools/create_issue/",
            data={"approval_state": "approved"},
            format="json",
        )
        assert legacy_above_ceiling_response.status_code == status.HTTP_400_BAD_REQUEST

    def test_member_policy_ceiling_uses_latest_known_annotations_across_installations(self) -> None:
        self._make_admin()
        server, _installation, latest_tool = self._server_with_personal_tool()
        now = timezone.now()
        latest_tool.tool_name = "manage_issue"
        latest_tool.annotations = {"destructiveHint": True}
        latest_tool.last_seen_at = now
        latest_tool.save(update_fields=["tool_name", "annotations", "last_seen_at", "updated_at"])
        older_installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name=server.name,
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "shared-secret"},
            scope="shared",
            gateway_server=server,
        )
        MCPServerInstallationTool.objects.create(
            installation=older_installation,
            tool_name=latest_tool.tool_name,
            description="Inspect issue details",
            approval_state="approved",
            last_seen_at=now - timedelta(hours=1),
        )
        TeamMCPGatewayConfig.objects.for_team(self.team.id).create(
            team=self.team,
            member_default_preset="block",
        )
        request_data = {
            "scope_type": "member",
            "policies": [{"tool_name": latest_tool.tool_name, "policy_state": "approved"}],
        }

        tools_response = self.client.get(
            self._api_url(f"{server.id}/tools/"),
            {"scope_type": "member"},
        )
        active_response = self.client.post(
            self._api_url(f"{server.id}/policies/"),
            data=request_data,
            format="json",
        )

        assert tools_response.status_code == status.HTTP_200_OK
        assert tools_response.json()["results"][0]["is_destructive"] is True
        assert tools_response.json()["results"][0]["is_read_only"] is False
        assert tools_response.json()["results"][0]["team_state"] == "do_not_use"
        assert active_response.status_code == status.HTTP_400_BAD_REQUEST

        MCPServerInstallationTool.objects.filter(
            installation__gateway_server=server,
            tool_name=latest_tool.tool_name,
        ).update(removed_at=now)

        removed_response = self.client.post(
            self._api_url(f"{server.id}/policies/"),
            data=request_data,
            format="json",
        )

        assert removed_response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            not MCPToolPolicy.objects.for_team(self.team.id)
            .filter(
                gateway_server=server,
                scope_type="member",
                scope_user=self.user,
                tool_name=latest_tool.tool_name,
            )
            .exists()
        )

    def test_legacy_tool_approval_updates_reuse_policy_for_child_environment(self) -> None:
        child = Team.objects.create(organization=self.organization, parent_team=self.team, name="Child environment")
        server = MCPGatewayServer.objects.for_team(child.id).create(
            team=child,
            name="Child environment server",
            url="https://mcp.child-environment.example.com/mcp",
            created_by=self.user,
        )
        installation = MCPServerInstallation.objects.create(
            team=child,
            user=self.user,
            display_name=server.name,
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "secret"},
            scope="personal",
            gateway_server=server,
        )
        tool = MCPServerInstallationTool.objects.create(
            installation=installation,
            tool_name="child_tool",
            approval_state="approved",
            last_seen_at=timezone.now(),
        )
        url = f"/api/environments/{child.id}/mcp_server_installations/{installation.id}/tools/{tool.tool_name}/"

        first_response = self.client.patch(url, data={"approval_state": "do_not_use"}, format="json")
        second_response = self.client.patch(url, data={"approval_state": "needs_approval"}, format="json")

        assert first_response.status_code == status.HTTP_200_OK
        assert second_response.status_code == status.HTTP_200_OK
        policy = MCPToolPolicy.objects.for_team(self.team.id).get(
            gateway_server=server,
            scope_type="member",
            scope_user=self.user,
            tool_name=tool.tool_name,
        )
        assert policy.team_id == self.team.id
        assert policy.state == "needs_approval"

    def test_team_scope_displays_an_always_allow_ceiling(self) -> None:
        self._make_admin()
        server, _installation, _tool = self._server_with_personal_tool(approval_state="needs_approval")

        default_response = self.client.get(
            self._api_url(f"{server.id}/tools/"),
            {"scope_type": "team"},
        )

        assert default_response.status_code == status.HTTP_200_OK
        default_policy = default_response.json()["results"][0]
        assert default_policy["policy_state"] == "approved"
        assert default_policy["team_state"] is None
        assert default_policy["decided_by"] == "default"

        response = self.client.post(
            self._api_url(f"{server.id}/policies/"),
            data={
                "scope_type": "team",
                "policies": [{"tool_name": "create_issue", "policy_state": "approved"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        policy = response.json()["results"][0]
        assert policy["policy_state"] == "approved"
        assert policy["team_state"] == "approved"
        assert policy["decided_by"] == "team"

    def test_agent_access_policy_cannot_exceed_team_ceiling(self) -> None:
        self._make_admin()
        server, _installation, _tool = self._server_with_personal_tool(approval_state="needs_approval")
        account = sync_built_in_agents(self.team)[0]
        team_response = self.client.post(
            self._api_url(f"{server.id}/policies/"),
            data={
                "scope_type": "team",
                "policies": [{"tool_name": "create_issue", "policy_state": "needs_approval"}],
            },
            format="json",
        )
        assert team_response.status_code == status.HTTP_200_OK

        response = self.client.post(
            f"/api/projects/{self.team.id}/mcp_gateway/service_accounts/{account.id}/access/",
            data={
                "gateway_server_id": str(server.id),
                "enabled": True,
                "policies": [{"tool_name": "create_issue", "policy_state": "approved"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            not MCPToolPolicy.objects.for_team(self.team.id)
            .filter(
                gateway_server=server,
                scope_type="agent",
                scope_service_account=account,
            )
            .exists()
        )

    def test_deleting_a_credential_owner_leaves_the_audit_trail_intact(self) -> None:
        self._make_admin()
        owner = User.objects.create_and_join(self.organization, "deprovisioned@posthog.com", "password")
        event = MCPAuditEvent.objects.for_team(self.team.id).create(
            team=self.team,
            credential_owner=owner,
            grant_scope="team",
            actor_label="posthog-scout",
            server_name="Notion",
            tool_name="search",
            decision="allowed",
        )

        owner_id = owner.id
        owner.delete()

        # SET_NULL would rewrite the row and erase the attribution the column exists for,
        # on top of seq-scanning this deliberately unindexed table on every user deletion.
        event.refresh_from_db()
        assert (event.credential_owner_id, event.actor_label) == (owner_id, "posthog-scout")
        response = self.client.get(f"/api/projects/{self.team.id}/mcp_gateway/audit/")
        assert response.status_code == status.HTTP_200_OK
        assert [(row["id"], row["credential_owner"]) for row in response.json()["results"]] == [(str(event.id), None)]


class TestMCPGatewayConfigAPI(APIBaseTest):
    def _api_url(self, suffix: str = "") -> str:
        base = f"/api/projects/{self.team.id}/mcp_gateway/config/"
        return f"{base}{suffix}" if suffix else base

    def _make_admin(self) -> None:
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

    def _make_member(self) -> None:
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

    def _server(self, name: str, *, is_team_enabled: bool = True) -> MCPGatewayServer:
        return MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name=name,
            url=f"https://mcp.{name.lower()}.config-test.example.com/mcp",
            is_team_enabled=is_team_enabled,
        )

    def test_config_lists_registered_catalog_templates_for_members(self) -> None:
        template = MCPServerTemplate.objects.create(
            name="Registered template",
            url="https://mcp.registered-template.config-test.example.com/mcp",
            auth_type="oauth",
            is_active=True,
        )
        MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name=template.name,
            url=template.url,
            template=template,
            is_team_enabled=False,
        )
        self._server("Custom")
        self._make_member()

        response = self.client.get(self._api_url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["registered_template_ids"] == [str(template.id)]

    def test_default_servers_enabled_round_trips_through_config_api(self) -> None:
        self._make_admin()
        initial_response = self.client.get(self._api_url())
        assert initial_response.status_code == status.HTTP_200_OK
        assert initial_response.json()["default_servers_enabled"] is True

        update_response = self.client.post(
            self._api_url("update_settings/"),
            data={"default_servers_enabled": False},
            format="json",
        )

        assert update_response.status_code == status.HTTP_200_OK
        assert update_response.json()["default_servers_enabled"] is False
        assert TeamMCPGatewayConfig.objects.for_team(self.team.id).get().default_servers_enabled is False

    def test_set_all_servers_enabled_flips_default_and_every_registered_server(self) -> None:
        self._make_admin()
        enabled_server = self._server("Enabled")
        disabled_server = self._server("Disabled", is_team_enabled=False)

        disable_response = self.client.post(
            self._api_url("set_all_servers_enabled/"),
            data={"enabled": False},
            format="json",
        )

        assert disable_response.status_code == status.HTTP_200_OK
        assert disable_response.json()["default_servers_enabled"] is False
        for server in (enabled_server, disabled_server):
            server.refresh_from_db()
            assert server.is_team_enabled is False

        enable_response = self.client.post(
            self._api_url("set_all_servers_enabled/"),
            data={"enabled": True},
            format="json",
        )

        assert enable_response.status_code == status.HTTP_200_OK
        assert enable_response.json()["default_servers_enabled"] is True
        for server in (enabled_server, disabled_server):
            server.refresh_from_db()
            assert server.is_team_enabled is True

    def test_set_all_servers_enabled_is_admin_only(self) -> None:
        self._make_member()
        server = self._server("Protected")

        response = self.client.post(
            self._api_url("set_all_servers_enabled/"),
            data={"enabled": False},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        server.refresh_from_db()
        assert server.is_team_enabled is True
        config = TeamMCPGatewayConfig.objects.for_team(self.team.id).first()
        assert config is None or config.default_servers_enabled is True


class TestMCPGatewayMemberAPI(APIBaseTest):
    def _api_url(self, suffix: str = "") -> str:
        base = f"/api/projects/{self.team.id}/mcp_gateway/members/"
        return f"{base}{suffix}" if suffix else base

    def _make_admin(self) -> None:
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

    def test_list_paginates_organization_members(self) -> None:
        self._make_admin()
        self._create_user("alice-gateway-member@posthog.com", first_name="Alice")
        self._create_user("zoe-gateway-member@posthog.com", first_name="Zoe")

        first_response = self.client.get(self._api_url(), {"limit": 1})

        assert first_response.status_code == status.HTTP_200_OK
        first_page = first_response.json()
        assert first_page["count"] == 3
        assert len(first_page["results"]) == 1
        assert first_page["next"] is not None

        second_response = self.client.get(first_page["next"])

        assert second_response.status_code == status.HTTP_200_OK
        second_page = second_response.json()
        assert len(second_page["results"]) == 1
        assert second_page["results"][0]["user"]["id"] != first_page["results"][0]["user"]["id"]

    def test_retrieve_returns_one_members_connections_and_revocations(self) -> None:
        self._make_admin()
        member = self._create_user("gateway-member-detail@posthog.com")
        connected_server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Connected",
            url="https://mcp.connected-member.example.com/mcp",
        )
        revoked_server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Revoked",
            url="https://mcp.revoked-member.example.com/mcp",
        )
        MCPServerInstallation.objects.create(
            team=self.team,
            user=member,
            display_name=connected_server.name,
            url=connected_server.url,
            auth_type="api_key",
            scope="personal",
            gateway_server=connected_server,
        )
        MCPMemberServerRevocation.objects.for_team(self.team.id).create(
            team=self.team,
            gateway_server=revoked_server,
            user=member,
            revoked_by=self.user,
        )

        response = self.client.get(self._api_url(f"{member.id}/"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["user"]["id"] == member.id
        assert response.json()["connected_server_ids"] == [str(connected_server.id)]
        assert response.json()["revoked_server_ids"] == [str(revoked_server.id)]

    def test_retrieve_does_not_expose_members_from_another_organization(self) -> None:
        self._make_admin()
        other_organization = Organization.objects.create(name="Other organization")
        other_member = User.objects.create_and_join(
            other_organization,
            "other-organization-gateway-member@posthog.com",
            "password",
        )

        response = self.client.get(self._api_url(f"{other_member.id}/"))

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestMCPGatewayWriteScopeAPI(APIBaseTest):
    def _make_admin(self) -> None:
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

    def _oauth_client(self, scope: str = "project:read") -> APIClient:
        application = OAuthApplication.objects.create(
            name="Scoped MCP client",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=f"pha_mcp_{scope.replace(':', '_').replace(' ', '_')}",
            expires=timezone.now() + timedelta(hours=1),
            scope=scope,
            scoped_teams=[self.team.id],
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        return client

    @parameterized.expand([("policies",), ("agent_access",)])
    def test_read_only_oauth_token_cannot_mutate_gateway(self, action_name: str) -> None:
        self._make_admin()
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Scope protected",
            url="https://mcp.scope-protected.example.com/mcp",
        )
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name=server.name,
            url=server.url,
            auth_type="api_key",
            scope="personal",
            gateway_server=server,
        )
        account = sync_built_in_agents(self.team)[0]
        data: dict[str, object]
        if action_name == "policies":
            url = f"/api/projects/{self.team.id}/mcp_gateway/servers/{server.id}/policies/"
            data = {
                "scope_type": "team",
                "policies": [{"tool_name": "search", "policy_state": "approved"}],
            }
        else:
            url = f"/api/projects/{self.team.id}/mcp_gateway/service_accounts/{account.id}/access/"
            data = {"gateway_server_id": str(server.id), "enabled": True}

        response = self._oauth_client().post(url, data=data, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not MCPToolPolicy.objects.for_team(self.team.id).filter(gateway_server=server).exists()
        assert not MCPServiceAccountServerAccess.objects.for_team(self.team.id).filter(gateway_server=server).exists()

    def _installation_with_tool(self) -> tuple[MCPServerInstallation, MCPServerInstallationTool]:
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Scoped server",
            url="https://mcp.scoped.example.com/mcp",
            auth_type="api_key",
            scope="personal",
        )
        tool = MCPServerInstallationTool.objects.create(
            installation=installation, tool_name="search", last_seen_at=timezone.now()
        )
        return installation, tool

    @parameterized.expand(
        [
            (
                f"{route}_{'write' if 'write' in scope else 'read'}_token_{tool_kind}_tool",
                route,
                scope,
                tool_kind,
                expected,
            )
            for route in ("call_tool", "proxy")
            for scope, tool_kind, expected in (
                ("project:read", "read_only", True),
                ("project:read", "writing", False),
                ("project:read", "writing_marked_read_only", False),
                ("project:read project:write", "writing", True),
            )
        ]
    )
    @patch("products.mcp_store.backend.presentation.views.call_upstream_tool", return_value={"content": []})
    @patch("products.mcp_store.backend.proxy.pinned_client")
    def test_read_only_token_runs_only_read_only_tools(
        self, _name: str, route: str, scope: str, tool_kind: str, reaches_upstream: bool, mock_client_cls, mock_call
    ) -> None:
        installation, tool = self._installation_with_tool()
        installation.sensitive_configuration = {"api_key": "sk-test"}
        installation.save(update_fields=["sensitive_configuration"])
        tool.approval_state = "approved"
        tool.tool_name = "search" if tool_kind == "read_only" else "create_issue"
        tool.annotations = {} if tool_kind == "writing" else {"readOnlyHint": True}
        tool.save(update_fields=["approval_state", "tool_name", "annotations"])
        upstream_response = MagicMock(status_code=200, headers={"content-type": "application/json"})
        upstream_response.content = b'{"jsonrpc":"2.0","id":1,"result":{}}'
        mock_client_cls.return_value.send.return_value = upstream_response
        base = f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}"
        client = self._oauth_client(scope)

        with ALLOW_URL:
            if route == "call_tool":
                client.post(f"{base}/call_tool/", {"tool_name": tool.tool_name, "arguments": {}}, format="json")
            else:
                client.post(
                    f"{base}/proxy/",
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": tool.tool_name, "arguments": {}},
                    },
                    format="json",
                )

        assert (mock_call.called or mock_client_cls.return_value.send.called) == reaches_upstream

    @parameterized.expand(
        [
            ("read_token_logging_change", "project:read", "logging/setLevel", False),
            ("read_token_resource_read", "project:read", "resources/read", True),
            ("read_token_initialized_notification", "project:read", "notifications/initialized", True),
            ("read_token_custom_notification", "project:read", "notifications/custom/write", False),
            ("write_token_logging_change", "project:read project:write", "logging/setLevel", True),
        ]
    )
    @patch("products.mcp_store.backend.proxy.pinned_client")
    def test_read_only_token_sends_only_read_requests(
        self, _name: str, scope: str, method: str, reaches_upstream: bool, mock_client_cls
    ) -> None:
        installation, _tool = self._installation_with_tool()
        installation.sensitive_configuration = {"api_key": "sk-test"}
        installation.save(update_fields=["sensitive_configuration"])
        upstream_response = MagicMock(status_code=200, headers={"content-type": "application/json"})
        upstream_response.content = b'{"jsonrpc":"2.0","id":1,"result":{}}'
        mock_client_cls.return_value.send.return_value = upstream_response

        with ALLOW_URL:
            self._oauth_client(scope).post(
                f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/proxy/",
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"uri": "file:///notes.md"}},
                format="json",
            )

        assert mock_client_cls.return_value.send.called is reaches_upstream

    @parameterized.expand([("install_custom",), ("update_tool_approval",), ("destroy",)])
    def test_read_only_oauth_token_cannot_change_installations(self, action_name: str) -> None:
        installation, tool = self._installation_with_tool()
        base = f"/api/environments/{self.team.id}/mcp_server_installations/"
        client = self._oauth_client()

        if action_name == "install_custom":
            with ALLOW_URL:
                response = client.post(
                    f"{base}install_custom/",
                    data={"name": "Custom", "url": "https://mcp.custom-scope.example.com/mcp", "auth_type": "api_key"},
                    format="json",
                )
        elif action_name == "update_tool_approval":
            response = client.patch(
                f"{base}{installation.id}/tools/{tool.tool_name}/", data={"approval_state": "approved"}, format="json"
            )
        else:
            response = client.delete(f"{base}{installation.id}/")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "project:write" in response.json()["detail"]
        assert MCPServerInstallation.objects.filter(team=self.team).count() == 1
        tool.refresh_from_db()
        assert tool.approval_state == "needs_approval"

    def test_write_scoped_oauth_token_can_install_custom(self) -> None:
        with ALLOW_URL:
            response = self._oauth_client("project:read project:write").post(
                f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
                data={"name": "Custom", "url": "https://mcp.custom-scope.example.com/mcp", "auth_type": "api_key"},
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        assert MCPServerInstallation.objects.filter(team=self.team, user=self.user).count() == 1


class TestMCPServiceAccountAPI(APIBaseTest):
    def _api_url(self, suffix: str = "") -> str:
        base = f"/api/projects/{self.team.id}/mcp_gateway/service_accounts/"
        return f"{base}{suffix}" if suffix else base

    def _make_admin(self) -> None:
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

    def _make_member(self) -> None:
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

    def _active_scout_account(self) -> MCPServiceAccount:
        return next(agent for agent in sync_built_in_agents(self.team) if agent.handle == "posthog-scout")

    def _agent_client(self, account: MCPServiceAccount, token: str | None = None) -> APIClient:
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {token or self._agent_token(account)}",
        )
        return client

    def _agent_token(
        self, account: MCPServiceAccount, *, credential_owner_id: int | None = None, may_run_write_tools: bool = True
    ) -> str:
        return create_gateway_agent_token(
            account,
            credential_owner_id=credential_owner_id if credential_owner_id is not None else self.user.id,
            may_run_write_tools=may_run_write_tools,
        )

    def _oauth_client(self, *, built_in_agent: bool) -> APIClient:
        application = OAuthApplication.objects.create(
            name="Sandbox agent",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        scopes = ["project:read", "project:write"]
        if built_in_agent:
            scopes.append("mcp_builtin_agent:read")
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=f"pha_mcp_agent_{'built_in' if built_in_agent else 'generic'}",
            expires=timezone.now() + timedelta(hours=1),
            scope=" ".join(scopes),
            scoped_teams=[self.team.id],
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        return client

    def test_list_materializes_only_the_fixed_posthog_agent_catalog(self) -> None:
        self._make_admin()

        response = self.client.get(self._api_url())

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert [agent["agent_key"] for agent in results] == ["support", "scout", "workflow"]
        assert [agent["handle"] for agent in results] == ["posthog-support", "posthog-scout", "posthog-workflow"]
        assert all(agent["status"] == "active" for agent in results)
        assert MCPServiceAccount.objects.for_team(self.team.id).count() == 3

    def test_list_reconciles_legacy_built_in_agent_handles(self) -> None:
        self._make_admin()
        support_account = sync_built_in_agents(self.team)[0]
        MCPServiceAccount.objects.for_team(self.team.id).filter(id=support_account.id).update(
            handle="svc-posthog-support"
        )

        response = self.client.get(self._api_url())

        assert response.status_code == status.HTTP_200_OK
        support_account.refresh_from_db()
        assert support_account.handle == "posthog-support"
        assert response.json()["results"][0]["id"] == str(support_account.id)
        # Reconciliation renames the legacy row in place (keyed on token_hash),
        # so the catalog stays at exactly one row per built-in agent.
        assert MCPServiceAccount.objects.for_team(self.team.id).count() == 3

    def test_agents_cannot_be_created_or_deleted(self) -> None:
        self._make_admin()

        create_response = self.client.post(self._api_url(), data={"name": "Custom agent"}, format="json")
        account_id = self.client.get(self._api_url()).json()["results"][0]["id"]
        delete_response = self.client.delete(self._api_url(f"{account_id}/"))

        assert create_response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        assert delete_response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    @parameterized.expand([("default_scope", None, "personal"), ("team_scope", "team", "team")])
    @ALLOW_URL
    def test_install_shares_the_connection_with_every_built_in_agent(
        self, _label, agent_scope, expected_scope, _mock_is_url_allowed
    ) -> None:
        self._make_member()
        accounts = sync_built_in_agents(self.team)
        legacy_account = MCPServiceAccount.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            name="Legacy custom agent",
            handle="svc-legacy-custom-agent",
            token_hash="legacy-custom-agent-token-hash",
        )
        install_url = "https://mcp.personal-agent-grant.example.com/mcp"

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={
                "name": "Personal grant",
                "url": install_url,
                "auth_type": "api_key",
                "api_key": "secret",
                "scope": "personal",
                **({"agent_scope": agent_scope} if agent_scope else {}),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        installation = MCPServerInstallation.objects.get(team=self.team, url=install_url)
        accesses = MCPServiceAccountServerAccess.objects.for_team(self.team.id).filter(
            gateway_server=installation.gateway_server
        )
        access_rows = set(accesses.values_list("service_account_id", "installation_id", "user_id", "scope"))
        assert access_rows == {(account.id, installation.id, self.user.id, expected_scope) for account in accounts}
        assert not accesses.filter(service_account=legacy_account).exists()

    @ALLOW_URL
    def test_install_skips_agent_grants_for_member_when_team_setting_is_off(self, _mock_is_url_allowed) -> None:
        self._make_member()
        TeamMCPGatewayConfig.objects.for_team(self.team.id).create(team=self.team, allow_member_agent_access=False)
        sync_built_in_agents(self.team)
        install_url = "https://mcp.restricted-agent-grant.example.com/mcp"
        data = {
            "name": "Restricted grant",
            "url": install_url,
            "auth_type": "api_key",
            "api_key": "secret",
            "scope": "personal",
        }

        explicit_response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={**data, "agent_scope": "personal"},
            format="json",
        )
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data=data,
            format="json",
        )

        assert explicit_response.status_code == status.HTTP_403_FORBIDDEN
        assert response.status_code == status.HTTP_201_CREATED
        installation = MCPServerInstallation.objects.get(team=self.team, url=install_url)
        assert not (
            MCPServiceAccountServerAccess.objects.for_team(self.team.id)
            .filter(gateway_server=installation.gateway_server)
            .exists()
        )

    @ALLOW_URL
    def test_reconnect_rebinds_existing_agent_grants_and_keeps_their_scope(self, _mock_is_url_allowed) -> None:
        self._make_member()
        accounts = sync_built_in_agents(self.team)
        install_url = "https://mcp.reconnect-agent-grant.example.com/mcp"
        data = {
            "name": "Reconnect grant",
            "url": install_url,
            "auth_type": "api_key",
            "api_key": "secret",
            "scope": "personal",
        }
        first_response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={**data, "agent_scope": "team"},
            format="json",
        )
        assert first_response.status_code == status.HTTP_201_CREATED
        first_installation_id = first_response.json()["id"]
        delete_response = self.client.delete(
            f"/api/environments/{self.team.id}/mcp_server_installations/{first_installation_id}/"
        )
        assert delete_response.status_code == status.HTTP_204_NO_CONTENT

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data=data,
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        installation = MCPServerInstallation.objects.get(team=self.team, url=install_url)
        assert str(installation.id) != first_installation_id
        accesses = MCPServiceAccountServerAccess.objects.for_team(self.team.id).filter(
            gateway_server=installation.gateway_server
        )
        assert set(accesses.values_list("service_account_id", "installation_id", "scope")) == {
            (account.id, installation.id, "team") for account in accounts
        }

    def test_member_can_delegate_their_credential_and_control_agent_tools_by_default(self) -> None:
        self._make_member()
        account = sync_built_in_agents(self.team)[1]
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Personal Notion",
            url="https://mcp.personal-notion.example.com/mcp",
        )
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Personal Notion",
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "secret"},
            scope="personal",
            gateway_server=server,
        )
        MCPServerInstallationTool.objects.create(
            installation=installation,
            tool_name="create_issue",
            description="Create an issue",
            last_seen_at=timezone.now(),
        )

        response = self.client.post(
            self._api_url(f"{account.id}/access/"),
            data={
                "gateway_server_id": str(server.id),
                "enabled": True,
                "policies": [{"tool_name": "create_issue", "policy_state": "do_not_use"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        access = MCPServiceAccountServerAccess.objects.for_team(self.team.id).get(
            service_account=account,
            gateway_server=server,
        )
        assert access.installation == installation
        assert access.installation.scope == "personal"
        assert (
            MCPToolPolicy.objects.for_team(self.team.id)
            .get(
                gateway_server=server,
                scope_type="agent",
                scope_service_account=account,
                tool_name="create_issue",
            )
            .state
            == "do_not_use"
        )

        policy_response = self.client.post(
            f"/api/projects/{self.team.id}/mcp_gateway/servers/{server.id}/policies/",
            data={
                "scope_type": "agent",
                "scope_service_account_id": str(account.id),
                "policies": [{"tool_name": "create_issue", "policy_state": "needs_approval"}],
            },
            format="json",
        )
        assert policy_response.status_code == status.HTTP_200_OK
        assert policy_response.json()["results"][0]["policy_state"] == "needs_approval"

        member_response = self.client.get(self._api_url())
        scout = next(row for row in member_response.json()["results"] if row["agent_key"] == "scout")
        assert [server.pop("shared_by")["id"] for server in scout["servers"]] == [self.user.id]
        assert scout["servers"] == [
            {
                "id": str(server.id),
                "name": "Personal Notion",
                "description": "",
                "url": "https://mcp.personal-notion.example.com",
                "icon_key": "",
                "icon_domain": "",
                "connection_state": "ready",
                "scope": "personal",
                "reachable": True,
            }
        ]

    @parameterized.expand(
        [
            ("member_revoked", True, "api_key", {"api_key": "secret"}, True, status.HTTP_403_FORBIDDEN, False),
            (
                "connection_disabled",
                False,
                "api_key",
                {"api_key": "secret"},
                False,
                status.HTTP_400_BAD_REQUEST,
                False,
            ),
            ("oauth_pending", True, "oauth", {}, False, status.HTTP_400_BAD_REQUEST, False),
            (
                "oauth_needs_reauth",
                True,
                "oauth",
                {"access_token": "token", "needs_reauth": True},
                False,
                status.HTTP_400_BAD_REQUEST,
                False,
            ),
            ("open_api_key", True, "api_key", {}, False, status.HTTP_200_OK, True),
        ]
    )
    def test_agent_grant_requires_member_access_and_a_ready_connection(
        self,
        _name: str,
        connection_enabled: bool,
        auth_type: str,
        sensitive_configuration: dict[str, object],
        member_revoked: bool,
        expected_status: int,
        expected_access: bool,
    ) -> None:
        self._make_member()
        account = self._active_scout_account()
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Agent grant server",
            url="https://mcp.ready-agent-grant.example.com/mcp",
        )
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name=server.name,
            url=server.url,
            auth_type=auth_type,
            is_enabled=connection_enabled,
            sensitive_configuration=sensitive_configuration,
            scope="personal",
            gateway_server=server,
        )
        if member_revoked:
            MCPMemberServerRevocation.objects.for_team(self.team.id).create(
                team=self.team,
                gateway_server=server,
                user=self.user,
                revoked_by=self.user,
            )

        response = self.client.post(
            self._api_url(f"{account.id}/access/"),
            data={"gateway_server_id": str(server.id), "enabled": True},
            format="json",
        )

        assert response.status_code == expected_status
        assert (
            MCPServiceAccountServerAccess.objects.for_team(self.team.id)
            .filter(
                service_account=account,
                gateway_server=server,
            )
            .exists()
            is expected_access
        )

    @parameterized.expand(
        [
            ("member_with_only_a_teammate_share", "member", "teammate", status.HTTP_403_FORBIDDEN),
            ("member_whose_access_is_revoked", "member", "revoked", status.HTTP_404_NOT_FOUND),
            ("member_whose_connection_is_deleted", "member", "deleted_connection", status.HTTP_403_FORBIDDEN),
            ("admin_without_a_share", "admin", "teammate", status.HTTP_200_OK),
        ]
    )
    def test_agent_tool_policy_write_needs_a_live_share_of_your_own(
        self, _name: str, role: str, share: str, expected_status: int
    ) -> None:
        if role == "admin":
            self._make_admin()
        else:
            self._make_member()
        account = sync_built_in_agents(self.team)[0]
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Agent share",
            url="https://mcp.agent-share.example.com/mcp",
        )
        sharer = User.objects.create_and_join(self.organization, "sharer@example.com", None)
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=sharer if share == "teammate" else self.user,
            display_name=server.name,
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "secret"},
            scope="personal",
            gateway_server=server,
        )
        MCPServerInstallationTool.objects.create(
            installation=installation,
            tool_name="create_issue",
            last_seen_at=timezone.now(),
        )
        share_owner = sharer if share == "teammate" else self.user
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team=self.team,
            user=share_owner,
            service_account=account,
            gateway_server=server,
            installation=None if share == "deleted_connection" else installation,
            granted_by=share_owner,
            scope="team",
        )
        if share == "revoked":
            MCPMemberServerRevocation.objects.for_team(self.team.id).create(
                team=self.team, gateway_server=server, user=self.user, revoked_by=sharer
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/mcp_gateway/servers/{server.id}/policies/",
            data={
                "scope_type": "agent",
                "scope_service_account_id": str(account.id),
                "policies": [{"tool_name": "create_issue", "policy_state": "approved"}],
            },
            format="json",
        )

        assert response.status_code == expected_status
        assert MCPToolPolicy.objects.for_team(self.team.id).filter(scope_type="agent").exists() is (
            expected_status == status.HTTP_200_OK
        )

    def test_restricted_member_cannot_change_existing_agent_access_but_admin_can(self) -> None:
        self._make_member()
        account = sync_built_in_agents(self.team)[0]
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Restricted access",
            url="https://mcp.restricted-access.example.com/mcp",
        )
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name=server.name,
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "secret"},
            scope="personal",
            gateway_server=server,
        )
        MCPServerInstallationTool.objects.create(
            installation=installation,
            tool_name="create_issue",
            last_seen_at=timezone.now(),
        )
        access = MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team=self.team,
            user=self.user,
            service_account=account,
            gateway_server=server,
            installation=installation,
            granted_by=self.user,
        )
        TeamMCPGatewayConfig.objects.for_team(self.team.id).create(team=self.team, allow_member_agent_access=False)

        policy_response = self.client.post(
            f"/api/projects/{self.team.id}/mcp_gateway/servers/{server.id}/policies/",
            data={
                "scope_type": "agent",
                "scope_service_account_id": str(account.id),
                "policies": [{"tool_name": "create_issue", "policy_state": "do_not_use"}],
            },
            format="json",
        )
        revoke_response = self.client.post(
            self._api_url(f"{account.id}/access/"),
            data={"gateway_server_id": str(server.id), "enabled": False},
            format="json",
        )

        assert policy_response.status_code == status.HTTP_403_FORBIDDEN
        assert revoke_response.status_code == status.HTTP_403_FORBIDDEN
        assert MCPServiceAccountServerAccess.objects.for_team(self.team.id).filter(id=access.id).exists()

        self._make_admin()
        admin_revoke_response = self.client.post(
            self._api_url(f"{account.id}/access/"),
            data={"gateway_server_id": str(server.id), "enabled": False},
            format="json",
        )
        assert admin_revoke_response.status_code == status.HTTP_200_OK
        assert not MCPServiceAccountServerAccess.objects.for_team(self.team.id).filter(id=access.id).exists()

    def _server_shared_by_two_members(self, account: MCPServiceAccount) -> tuple[MCPGatewayServer, User]:
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Team Notion",
            url="https://mcp.team-notion.example.com/mcp",
        )
        teammate = User.objects.create_and_join(self.organization, "teammate-share@posthog.com", "password")
        for owner in (self.user, teammate):
            installation = MCPServerInstallation.objects.create(
                team=self.team,
                user=owner,
                display_name=server.name,
                url=server.url,
                auth_type="api_key",
                sensitive_configuration={"api_key": "secret"},
                scope="personal",
                gateway_server=server,
            )
            MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
                team=self.team,
                user=owner,
                service_account=account,
                gateway_server=server,
                installation=installation,
                granted_by=owner,
            )
        MCPToolPolicy.objects.for_team(self.team.id).create(
            team=self.team,
            gateway_server=server,
            tool_name="create_issue",
            scope_type="agent",
            scope_service_account=account,
            state="do_not_use",
        )
        return server, teammate

    def _agent_grant_user_ids(self, account: MCPServiceAccount, server: MCPGatewayServer) -> list[int]:
        return sorted(
            MCPServiceAccountServerAccess.objects.for_team(self.team.id)
            .filter(service_account=account, gateway_server=server)
            .values_list("user_id", flat=True)
        )

    def _agent_policy_exists(self, account: MCPServiceAccount, server: MCPGatewayServer) -> bool:
        return (
            MCPToolPolicy.objects.for_team(self.team.id)
            .filter(gateway_server=server, scope_type="agent", scope_service_account=account)
            .exists()
        )

    def test_member_unshare_leaves_teammate_shares_and_agent_tool_policies_alone(self) -> None:
        self._make_member()
        account = self._active_scout_account()
        server, teammate = self._server_shared_by_two_members(account)

        response = self.client.post(
            self._api_url(f"{account.id}/access/"),
            data={"gateway_server_id": str(server.id), "enabled": False},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert self._agent_grant_user_ids(account, server) == [teammate.id]
        assert self._agent_policy_exists(account, server)

    def test_admin_can_remove_every_members_share_of_a_server(self) -> None:
        self._make_admin()
        account = self._active_scout_account()
        server, _teammate = self._server_shared_by_two_members(account)

        response = self.client.post(
            self._api_url(f"{account.id}/access/"),
            data={"gateway_server_id": str(server.id), "enabled": False, "all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert self._agent_grant_user_ids(account, server) == []
        assert not self._agent_policy_exists(account, server)

    def test_member_cannot_remove_every_members_share_of_a_server(self) -> None:
        self._make_member()
        account = self._active_scout_account()
        server, teammate = self._server_shared_by_two_members(account)

        response = self.client.post(
            self._api_url(f"{account.id}/access/"),
            data={"gateway_server_id": str(server.id), "enabled": False, "all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert self._agent_grant_user_ids(account, server) == sorted([self.user.id, teammate.id])
        assert self._agent_policy_exists(account, server)

    def test_member_team_scopes_their_own_share_and_leaves_a_teammates_alone(self) -> None:
        self._make_member()
        account = self._active_scout_account()
        server, teammate = self._server_shared_by_two_members(account)

        response = self.client.post(
            self._api_url(f"{account.id}/access/"),
            data={"gateway_server_id": str(server.id), "enabled": True, "scope": "team"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        scopes = dict(
            MCPServiceAccountServerAccess.objects.for_team(self.team.id)
            .filter(service_account=account, gateway_server=server)
            .values_list("user_id", "scope")
        )
        assert scopes == {self.user.id: "team", teammate.id: "personal"}

    def _server_granted_by(
        self, account: MCPServiceAccount, owner: User, *, scope: str, url: str
    ) -> tuple[MCPGatewayServer, MCPServerInstallation]:
        server = MCPGatewayServer.objects.for_team(self.team.id).filter(url=url).first()
        if server is None:
            server = MCPGatewayServer.objects.for_team(self.team.id).create(
                team=self.team,
                name="Lane server",
                url=url,
            )
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=owner,
            display_name="Lane",
            url=url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "secret"},
            scope="personal",
            gateway_server=server,
        )
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team=self.team,
            user=owner,
            service_account=account,
            gateway_server=server,
            installation=installation,
            granted_by=owner,
            scope=scope,
        )
        return server, installation

    @parameterized.expand(
        [
            ("nobodys_run_cannot_reach_a_personal_share", False, "personal", status.HTTP_404_NOT_FOUND),
            ("nobodys_run_reaches_a_team_share", False, "team", status.HTTP_200_OK),
            ("another_members_run_reaches_a_team_share", True, "team", status.HTTP_200_OK),
        ]
    )
    @patch("products.mcp_store.backend.presentation.agent_views.proxy_mcp_request")
    def test_agent_grant_scope_decides_which_runs_reach_it(
        self, _name: str, run_has_owner: bool, scope: str, expected_status: int, mock_proxy
    ) -> None:
        mock_proxy.return_value = HttpResponse('{"jsonrpc": "2.0"}', content_type="application/json")
        account = self._active_scout_account()
        server, _installation = self._server_granted_by(
            account, self.user, scope=scope, url="https://mcp.lane.example.com/mcp"
        )
        runner_id = None
        if run_has_owner:
            runner = User.objects.create_and_join(self.organization, "lane-runner@posthog.com", "password")
            runner_id = runner.id
        client = self._agent_client(
            account, create_gateway_agent_token(account, credential_owner_id=runner_id, may_run_write_tools=True)
        )

        catalog_response = client.get("/api/mcp_store/gateway/servers/")
        proxy_response = client.post(
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/",
            data={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
            format="json",
        )

        reachable = expected_status == status.HTTP_200_OK
        assert proxy_response.status_code == expected_status
        assert mock_proxy.called is reachable
        assert [entry["id"] for entry in catalog_response.json()["results"]] == ([str(server.id)] if reachable else [])

    @parameterized.expand([("nobodys_run", False), ("owners_own_run", True)])
    @patch("products.mcp_store.backend.presentation.agent_views.proxy_mcp_request")
    def test_agent_lane_honors_an_admins_per_member_revocation(
        self, _name: str, run_has_owner: bool, mock_proxy
    ) -> None:
        mock_proxy.return_value = HttpResponse('{"jsonrpc": "2.0"}', content_type="application/json")
        account = self._active_scout_account()
        server, _installation = self._server_granted_by(
            account, self.user, scope="team", url="https://mcp.revoked.example.com/mcp"
        )
        admin = User.objects.create_and_join(self.organization, "revoking-admin@posthog.com", "password")
        MCPMemberServerRevocation.objects.for_team(self.team.id).create(
            team_id=self.team.id, gateway_server=server, user=self.user, revoked_by=admin
        )
        owner_id = self.user.id if run_has_owner else None
        client = self._agent_client(
            account, create_gateway_agent_token(account, credential_owner_id=owner_id, may_run_write_tools=True)
        )

        catalog_response = client.get("/api/mcp_store/gateway/servers/")
        proxy_response = client.post(
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/?credential_owner={self.user.id}",
            data={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
            format="json",
        )

        assert catalog_response.json()["results"] == []
        assert proxy_response.status_code == status.HTTP_404_NOT_FOUND
        assert not mock_proxy.called

    @patch("products.mcp_store.backend.presentation.agent_views.proxy_mcp_request")
    def test_proxy_uses_the_credential_named_in_the_query_string(self, mock_proxy) -> None:
        mock_proxy.return_value = HttpResponse('{"jsonrpc": "2.0"}', content_type="application/json")
        account = self._active_scout_account()
        teammate = User.objects.create_and_join(self.organization, "lane-teammate@posthog.com", "password")
        url = "https://mcp.two-shares.example.com/mcp"
        server, _mine = self._server_granted_by(account, self.user, scope="team", url=url)
        _server, theirs = self._server_granted_by(account, teammate, scope="team", url=url)
        client = self._agent_client(
            account, create_gateway_agent_token(account, credential_owner_id=None, may_run_write_tools=True)
        )

        response = client.post(
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/?credential_owner={teammate.id}",
            data={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert mock_proxy.call_args.args[1].id == theirs.id

    @patch("products.mcp_store.backend.presentation.agent_views.proxy_mcp_request")
    def test_proxy_cost_does_not_grow_with_teammates_who_also_shared_the_server(self, mock_proxy) -> None:
        mock_proxy.return_value = HttpResponse('{"jsonrpc": "2.0"}', content_type="application/json")
        account = self._active_scout_account()
        url = "https://mcp.many-shares.example.com/mcp"
        server, _mine = self._server_granted_by(account, self.user, scope="team", url=url)
        client = self._agent_client(
            account, create_gateway_agent_token(account, credential_owner_id=None, may_run_write_tools=True)
        )

        def proxy_query_count() -> int:
            with CaptureQueriesContext(connection) as queries:
                response = client.post(
                    f"/api/mcp_store/gateway/servers/{server.id}/proxy/?credential_owner={self.user.id}",
                    data={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
                    format="json",
                )
            assert response.status_code == status.HTTP_200_OK
            return len(queries)

        alone = proxy_query_count()
        for i in range(3):
            teammate = User.objects.create_and_join(self.organization, f"many-shares-{i}@posthog.com", "password")
            self._server_granted_by(account, teammate, scope="team", url=url)

        assert proxy_query_count() <= alone

    def test_only_admin_can_update_member_agent_access_setting(self) -> None:
        self._make_member()
        config_url = f"/api/projects/{self.team.id}/mcp_gateway/config/"
        response = self.client.get(config_url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["allow_member_agent_access"] is True

        member_response = self.client.post(
            f"{config_url}update_settings/",
            data={"allow_member_agent_access": False},
            format="json",
        )
        assert member_response.status_code == status.HTTP_403_FORBIDDEN

        self._make_admin()
        admin_response = self.client.post(
            f"{config_url}update_settings/",
            data={"allow_member_agent_access": False},
            format="json",
        )
        assert admin_response.status_code == status.HTTP_200_OK
        assert admin_response.json()["allow_member_agent_access"] is False

    def test_member_can_see_legacy_agent_grant_that_needs_a_credential(self) -> None:
        account = sync_built_in_agents(self.team)[1]
        template = MCPServerTemplate.objects.create(
            name="Notion",
            url="https://mcp.notion-agent-summary.example.com/mcp",
            description="Notion workspace",
            auth_type="oauth",
            icon_key="notion",
            icon_domain="notion.so",
            is_active=True,
        )
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            template=template,
            name=template.name,
            url=template.url,
            description=template.description,
        )
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            template=template,
            display_name=template.name,
            url=server.url,
            auth_type="oauth",
            scope="personal",
            gateway_server=server,
            sensitive_configuration={"access_token": "personal-token"},
        )
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team=self.team,
            user=self.user,
            service_account=account,
            gateway_server=server,
            granted_by=self.user,
        )
        self._make_member()

        response = self.client.get(self._api_url())

        assert response.status_code == status.HTTP_200_OK
        scout = next(row for row in response.json()["results"] if row["agent_key"] == "scout")
        assert [server.pop("shared_by")["id"] for server in scout["servers"]] == [self.user.id]
        assert scout["servers"] == [
            {
                "id": str(server.id),
                "name": "Notion",
                "description": "Notion workspace",
                "url": "https://mcp.notion-agent-summary.example.com/mcp",
                "icon_key": "notion",
                "icon_domain": "notion.so",
                "connection_state": "missing_credential",
                "scope": "personal",
                "reachable": True,
            }
        ]

    def test_deleting_delegated_credential_preserves_grant_without_switching_credentials(self) -> None:
        account = sync_built_in_agents(self.team)[1]
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Delegated Notion",
            url="https://mcp.deleted-agent-credential.example.com/mcp",
        )
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Shared Notion",
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "shared-secret"},
            scope="shared",
            gateway_server=server,
        )
        personal_installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Personal Notion",
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "personal-secret"},
            scope="personal",
            gateway_server=server,
        )
        access = MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team=self.team,
            user=self.user,
            service_account=account,
            gateway_server=server,
            installation=personal_installation,
            granted_by=self.user,
        )

        personal_installation.delete()
        access.refresh_from_db()
        response = self.client.get(self._api_url())

        assert access.installation_id is None
        assert response.status_code == status.HTTP_200_OK
        scout = next(row for row in response.json()["results"] if row["agent_key"] == "scout")
        assert scout["servers"][0]["connection_state"] == "missing_credential"

    def test_agent_endpoint_rejects_tampered_signed_token(self) -> None:
        account = self._active_scout_account()
        token = self._agent_token(account)
        tampered_token = f"{token[:-1]}{'a' if token[-1] != 'a' else 'b'}"

        response = self._agent_client(account, tampered_token).get("/api/mcp_store/gateway/servers/")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_agent_endpoint_rejects_expired_signed_token(self) -> None:
        account = self._active_scout_account()
        client = self._agent_client(account)

        with patch(
            "products.mcp_store.backend.agents.signing.loads",
            side_effect=SignatureExpired("Gateway token expired"),
        ):
            response = client.get("/api/mcp_store/gateway/servers/")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_agent_endpoint_throttles_last_active_updates(self) -> None:
        account = self._active_scout_account()
        client = self._agent_client(account)
        recent_active_at = timezone.now()
        MCPServiceAccount.objects.for_team(self.team.id).filter(pk=account.pk).update(last_active_at=recent_active_at)

        recent_response = client.get("/api/mcp_store/gateway/servers/")
        account.refresh_from_db()

        assert recent_response.status_code == status.HTTP_200_OK
        assert account.last_active_at == recent_active_at

        stale_active_at = timezone.now() - timedelta(minutes=61)
        MCPServiceAccount.objects.for_team(self.team.id).filter(pk=account.pk).update(last_active_at=stale_active_at)
        before_stale_request = timezone.now()
        stale_response = client.get("/api/mcp_store/gateway/servers/")
        after_stale_request = timezone.now()
        account.refresh_from_db()

        assert stale_response.status_code == status.HTTP_200_OK
        assert account.last_active_at is not None
        assert before_stale_request <= account.last_active_at <= after_stale_request

    def test_agent_endpoint_rechecks_pause_after_mint(self) -> None:
        account = self._active_scout_account()
        token = self._agent_token(account)
        client = self._agent_client(account, token)

        account.status = "paused"
        account.save(update_fields=["status", "updated_at"])
        assert client.get("/api/mcp_store/gateway/servers/").status_code == status.HTTP_401_UNAUTHORIZED

    @covers_authentication(GatewayAgentAuthentication)
    def test_agent_endpoint_does_not_gate_on_product_state(self) -> None:
        account = self._active_scout_account()
        client = self._agent_client(account)

        self.organization.is_ai_data_processing_approved = False
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        assert client.get("/api/mcp_store/gateway/servers/").status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("catalog", "GET", "/api/mcp_store/gateway/servers/", status.HTTP_200_OK),
            (
                "proxy",
                "POST",
                "/api/mcp_store/gateway/servers/00000000-0000-0000-0000-000000000001/proxy/",
                status.HTTP_404_NOT_FOUND,
            ),
        ]
    )
    def test_agent_gateway_rate_limits_are_scoped_per_account_and_credential_owner(
        self, _name: str, method: str, url: str, allowed_status: int
    ) -> None:
        accounts = sync_built_in_agents(self.team)
        primary_account = next(account for account in accounts if account.handle == "posthog-scout")
        secondary_account = next(account for account in accounts if account.handle == "posthog-support")
        other_member = User.objects.create_and_join(self.organization, "other-throttle@posthog.com", "password")
        primary_client = self._agent_client(primary_account)
        secondary_client = self._agent_client(secondary_account)
        other_owner_client = self._agent_client(
            primary_account, self._agent_token(primary_account, credential_owner_id=other_member.id)
        )
        cache.clear()
        self.addCleanup(cache.clear)

        with (
            patch(
                "products.mcp_store.backend.presentation.agent_views.MCPGatewayAgentBurstThrottle.rate",
                "1/minute",
            ),
            patch(
                "products.mcp_store.backend.presentation.agent_views.MCPGatewayAgentSustainedThrottle.rate",
                "1/minute",
            ),
        ):
            first_response = primary_client.generic(method, url, REMOTE_ADDR="192.0.2.1")
            throttled_response = primary_client.generic(method, url, REMOTE_ADDR="192.0.2.2")
            secondary_response = secondary_client.generic(method, url, REMOTE_ADDR="192.0.2.1")
            other_owner_response = other_owner_client.generic(method, url, REMOTE_ADDR="192.0.2.1")

        assert first_response.status_code == allowed_status
        assert throttled_response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert secondary_response.status_code == allowed_status
        assert other_owner_response.status_code == allowed_status

    @parameterized.expand(
        [
            ("ungranted",),
            ("revoked",),
            ("cross_team",),
        ]
    )
    @patch("products.mcp_store.backend.presentation.agent_views.proxy_mcp_request")
    def test_agent_proxy_hides_servers_outside_its_grant_set(self, scenario: str, mock_proxy) -> None:
        account = self._active_scout_account()
        server_team = self.team
        if scenario == "cross_team":
            server_team = self.organization.teams.create(name="Other gateway team")
        server = MCPGatewayServer.objects.for_team(server_team.id).create(
            team=server_team,
            name=f"Hidden {scenario}",
            url=f"https://mcp.{scenario}.example.com/mcp",
        )
        if scenario == "revoked":
            access = MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
                team=self.team,
                user=self.user,
                service_account=account,
                gateway_server=server,
                granted_by=self.user,
            )
            access.delete()

        response = self._agent_client(account).post(
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/",
            data={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_proxy.assert_not_called()

    @patch("products.mcp_store.backend.presentation.agent_views.proxy_mcp_request")
    def test_agent_cannot_use_a_grant_belonging_to_another_member(self, mock_proxy) -> None:
        account = self._active_scout_account()
        other_user = User.objects.create_and_join(self.organization, "other-grant@posthog.com", "password")
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Personal grant",
            url="https://mcp.personal-grant.example.com/mcp",
        )
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Personal",
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "secret"},
            scope="personal",
            gateway_server=server,
        )
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team=self.team,
            user=self.user,
            service_account=account,
            gateway_server=server,
            installation=installation,
            granted_by=self.user,
        )
        client = self._agent_client(account, self._agent_token(account, credential_owner_id=other_user.id))

        catalog_response = client.get("/api/mcp_store/gateway/servers/")
        proxy_response = client.post(
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/",
            data={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
            format="json",
        )

        assert catalog_response.status_code == status.HTTP_200_OK
        assert catalog_response.json()["results"] == []
        assert proxy_response.status_code == status.HTTP_404_NOT_FOUND
        mock_proxy.assert_not_called()

    @patch("products.mcp_store.backend.presentation.agent_views.proxy_mcp_request")
    def test_agent_proxy_rejects_server_disabled_for_team(self, mock_proxy) -> None:
        account = self._active_scout_account()
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Killed",
            url="https://mcp.killed.example.com/mcp",
            is_team_enabled=False,
        )
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Shared agent credential",
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "secret"},
            scope="shared",
            gateway_server=server,
        )
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team=self.team,
            user=self.user,
            service_account=account,
            gateway_server=server,
            installation=installation,
            granted_by=self.user,
        )

        response = self._agent_client(account).post(
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/",
            data={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_proxy.assert_not_called()

    @patch("products.mcp_store.backend.url_policy.validate_url_and_pin_ips", return_value=ALLOWED_VERDICT)
    @patch("products.mcp_store.backend.proxy.pinned_client")
    def test_agent_grant_enforces_agent_scope_policy(self, mock_http_client, _mock_is_url_allowed) -> None:
        account = self._active_scout_account()
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Agent policy",
            url="https://mcp.agent-policy.example.com/mcp",
        )
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Shared agent credential",
            url=server.url,
            auth_type="api_key",
            sensitive_configuration={"api_key": "secret"},
            scope="shared",
            gateway_server=server,
        )
        MCPServerInstallationTool.objects.create(
            installation=installation,
            tool_name="delete_everything",
            last_seen_at=timezone.now(),
        )
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team=self.team,
            user=self.user,
            service_account=account,
            gateway_server=server,
            installation=installation,
            granted_by=self.user,
        )
        MCPToolPolicy.objects.for_team(self.team.id).create(
            team=self.team,
            gateway_server=server,
            tool_name="delete_everything",
            scope_type="agent",
            scope_service_account=account,
            state="do_not_use",
        )

        response = self._agent_client(account).post(
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/",
            data={
                "jsonrpc": "2.0",
                "method": "tools/call",
                "id": 1,
                "params": {"name": "delete_everything", "arguments": {}},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["error"]["code"] == -32002
        mock_http_client.assert_not_called()
        # Whose credential an agent rode has to survive in the trail, or a team-scoped
        # grant makes the question unanswerable after the fact.
        audit_event = MCPAuditEvent.objects.for_team(self.team.id).get(gateway_server=server)
        assert (audit_event.credential_owner_id, audit_event.grant_scope) == (self.user.id, "personal")

    def test_agent_grant_on_disabled_server_stays_dormant_until_team_enabled(self) -> None:
        self._make_admin()
        catalog_response = self.client.get(self._api_url())
        scout = next(agent for agent in catalog_response.json()["results"] if agent["agent_key"] == "scout")
        granted_server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Agent only",
            url="https://mcp.agent-only.example.com/mcp",
            is_team_enabled=False,
        )
        shared_installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Shared",
            url=granted_server.url,
            auth_type="api_key",
            scope="shared",
            gateway_server=granted_server,
        )
        personal_installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Personal",
            url=granted_server.url,
            auth_type="api_key",
            scope="personal",
            gateway_server=granted_server,
        )
        MCPServerInstallationTool.objects.create(
            installation=shared_installation,
            tool_name="shared_tool",
            last_seen_at=timezone.now(),
        )
        MCPServerInstallationTool.objects.create(
            installation=personal_installation,
            tool_name="personal_tool",
            last_seen_at=timezone.now(),
        )
        MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Not granted",
            url="https://mcp.not-granted.example.com/mcp",
        )

        grant_response = self.client.post(
            self._api_url(f"{scout['id']}/access/"),
            data={"gateway_server_id": str(granted_server.id), "enabled": True},
            format="json",
        )
        assert grant_response.status_code == status.HTTP_200_OK
        access = MCPServiceAccountServerAccess.objects.for_team(self.team.id).get(
            service_account_id=scout["id"],
            gateway_server=granted_server,
        )
        assert access.installation == personal_installation
        granted_servers = grant_response.json()["servers"]
        assert [server.pop("shared_by")["id"] for server in granted_servers] == [self.user.id]
        assert granted_servers == [
            {
                "id": str(granted_server.id),
                "name": "Agent only",
                "description": "",
                "url": "https://mcp.agent-only.example.com/mcp",
                "icon_key": "",
                "icon_domain": "",
                "connection_state": "ready",
                "scope": "personal",
                "reachable": False,
            }
        ]

        account = MCPServiceAccount.objects.for_team(self.team.id).get(id=scout["id"])
        agent_client = APIClient()
        agent_client.credentials(HTTP_AUTHORIZATION=f"Bearer {self._agent_token(account)}")
        dormant_response = agent_client.get("/api/mcp_store/gateway/servers/")

        assert dormant_response.status_code == status.HTTP_200_OK
        assert dormant_response.json()["results"] == []

        granted_server.is_team_enabled = True
        granted_server.save(update_fields=["is_team_enabled"])
        response = agent_client.get("/api/mcp_store/gateway/servers/")

        assert response.status_code == status.HTTP_200_OK
        assert [server["id"] for server in response.json()["results"]] == [str(granted_server.id)]
        assert [tool["name"] for tool in response.json()["results"][0]["tools"]] == ["personal_tool"]

        revoke_response = self.client.post(
            self._api_url(f"{scout['id']}/access/"),
            data={"gateway_server_id": str(granted_server.id), "enabled": False},
            format="json",
        )
        revoked_catalog_response = agent_client.get("/api/mcp_store/gateway/servers/")

        assert revoke_response.status_code == status.HTTP_200_OK
        assert str(granted_server.id) not in revoke_response.json()["server_ids"]
        assert revoked_catalog_response.status_code == status.HTTP_200_OK
        assert revoked_catalog_response.json()["results"] == []

    @parameterized.expand([("server_revoked",), ("deactivated",)])
    def test_grant_owner_who_lost_access_serializes_reachable_false_for_their_grant_only(self, loss: str) -> None:
        account = self._active_scout_account()
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Team Notion",
            url="https://mcp.revoked-grant-owner.example.com/mcp",
        )
        revoked_member = self._create_user("revoked-gateway-member@posthog.com")
        for grant_user in (self.user, revoked_member):
            MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
                team=self.team,
                user=grant_user,
                service_account=account,
                gateway_server=server,
                scope="team",
                granted_by=grant_user,
            )
        if loss == "server_revoked":
            MCPMemberServerRevocation.objects.for_team(self.team.id).create(
                team=self.team,
                gateway_server=server,
                user=revoked_member,
                revoked_by=self.user,
            )
        else:
            revoked_member.is_active = False
            revoked_member.save()

        response = self.client.get(self._api_url())

        assert response.status_code == status.HTTP_200_OK
        scout = next(row for row in response.json()["results"] if row["agent_key"] == "scout")
        reachable_by_owner = {row["shared_by"]["id"]: row["reachable"] for row in scout["servers"]}
        assert reachable_by_owner == {self.user.id: True, revoked_member.id: False}

    def _team_grant_on_secret_server(self, account: MCPServiceAccount, grant_owner: User) -> MCPGatewayServer:
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Secret path",
            url=SECRET_SERVER_URL,
            created_by=self._create_user("registrant@posthog.com"),
        )
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=grant_owner,
            display_name=server.name,
            url=server.url,
            auth_type="api_key",
            gateway_server=server,
        )
        MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
            team=self.team,
            user=grant_owner,
            service_account=account,
            gateway_server=server,
            installation=installation,
            scope="team",
            granted_by=grant_owner,
        )
        return server

    @parameterized.expand(
        [
            ("member", False, False, "https://mcp.redact.example.com:8443"),
            ("member_who_owns_the_grant", False, True, "https://mcp.redact.example.com:8443"),
            ("admin", True, False, SECRET_SERVER_URL),
        ]
    )
    def test_service_account_server_url_is_reduced_to_its_origin_for_other_members(
        self, _name: str, is_admin: bool, owns_grant: bool, expected_url: str
    ) -> None:
        if is_admin:
            self._make_admin()
        else:
            self._make_member()
        grant_owner = self.user if owns_grant else self._create_user("grant-owner@posthog.com")
        self._team_grant_on_secret_server(self._active_scout_account(), grant_owner)

        response = self.client.get(self._api_url())

        scout = next(row for row in response.json()["results"] if row["agent_key"] == "scout")
        assert [server["url"] for server in scout["servers"]] == [expected_url]

    @parameterized.expand(
        [
            ("member", False, False),
            ("member_who_owns_the_grant", False, True),
            ("admin", True, False),
        ]
    )
    def test_agent_catalog_shows_only_a_custom_servers_origin(
        self, _name: str, is_admin: bool, owns_grant: bool
    ) -> None:
        if is_admin:
            self._make_admin()
        else:
            self._make_member()
        account = self._active_scout_account()
        grant_owner = self.user if owns_grant else self._create_user("grant-owner@posthog.com")
        self._team_grant_on_secret_server(account, grant_owner)

        response = self._agent_client(account).get("/api/mcp_store/gateway/servers/")

        assert [server["url"] for server in response.json()["results"]] == ["https://mcp.redact.example.com:8443"]

    @parameterized.expand([("read_only_run", False), ("write_run", True)])
    @patch("products.mcp_store.backend.presentation.agent_views.proxy_mcp_request")
    def test_agent_proxy_carries_the_runs_write_capability(self, _name: str, may_write: bool, mock_proxy) -> None:
        mock_proxy.return_value = HttpResponse('{"jsonrpc": "2.0"}', content_type="application/json")
        account = self._active_scout_account()
        server, _installation = self._server_granted_by(
            account, self.user, scope="team", url="https://mcp.read-only-run.example.com/mcp"
        )
        client = self._agent_client(account, self._agent_token(account, may_run_write_tools=may_write))

        client.post(
            f"/api/mcp_store/gateway/servers/{server.id}/proxy/",
            data={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
            format="json",
        )

        assert mock_proxy.call_args.kwargs["may_run_write_tools"] is may_write

    def test_agent_catalog_query_count_does_not_grow_with_accessible_servers(self) -> None:
        account = self._active_scout_account()
        client = self._agent_client(account)

        def grant_server(index: int) -> MCPGatewayServer:
            server = MCPGatewayServer.objects.for_team(self.team.id).create(
                team=self.team,
                name=f"Catalog server {index}",
                url=f"https://mcp.catalog-{index}.example.com/mcp",
            )
            installation = MCPServerInstallation.objects.create(
                team=self.team,
                user=self.user,
                display_name=server.name,
                url=server.url,
                auth_type="api_key",
                scope="shared",
                gateway_server=server,
            )
            MCPServerInstallationTool.objects.create(
                installation=installation,
                tool_name=f"catalog_tool_{index}",
                description=f"Catalog tool {index}",
                input_schema={"type": "object", "properties": {"index": {"type": "integer"}}},
                last_seen_at=timezone.now(),
            )
            MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
                team=self.team,
                user=self.user,
                service_account=account,
                gateway_server=server,
                installation=installation,
                granted_by=self.user,
            )
            MCPToolPolicy.objects.for_team(self.team.id).create(
                team=self.team,
                gateway_server=server,
                tool_name=f"catalog_tool_{index}",
                scope_type="agent",
                scope_service_account=account,
                state="do_not_use",
            )
            return server

        servers = [grant_server(0)]
        assert client.get("/api/mcp_store/gateway/servers/").status_code == status.HTTP_200_OK
        with CaptureQueriesContext(connection) as one_server_queries:
            one_server_response = client.get("/api/mcp_store/gateway/servers/")

        servers.extend(grant_server(index) for index in range(1, 5))
        with CaptureQueriesContext(connection) as five_server_queries:
            five_server_response = client.get("/api/mcp_store/gateway/servers/")

        assert one_server_response.status_code == status.HTTP_200_OK
        assert five_server_response.status_code == status.HTTP_200_OK
        results_by_id = {row["id"]: row for row in five_server_response.json()["results"]}
        for index, server in enumerate(servers):
            assert results_by_id[str(server.id)]["tools"] == [
                {
                    "name": f"catalog_tool_{index}",
                    "description": f"Catalog tool {index}",
                    "input_schema": {
                        "type": "object",
                        "properties": {"index": {"type": "integer"}},
                    },
                    "state": "do_not_use",
                }
            ]
        assert len(five_server_queries.captured_queries) == len(one_server_queries.captured_queries)

    def test_built_in_agent_oauth_cannot_use_member_mcp_or_control_plane(self) -> None:
        self._make_admin()
        catalog = self.client.get(self._api_url()).json()["results"]
        account = next(agent for agent in catalog if agent["agent_key"] == "scout")
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Restricted",
            url="https://mcp.restricted.example.com/mcp",
        )
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Personal",
            url=server.url,
            auth_type="api_key",
            gateway_server=server,
        )
        client = self._oauth_client(built_in_agent=True)

        assert client.get(f"/api/environments/{self.team.id}/mcp_server_installations/").status_code == 403
        assert (
            client.get(f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/").status_code
            == 403
        )
        assert (
            client.post(
                f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/proxy/"
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/projects/{self.team.id}/mcp_gateway/servers/{server.id}/",
                data={"is_team_enabled": False},
                format="json",
            ).status_code
            == 403
        )
        assert (
            client.post(
                self._api_url(f"{account['id']}/access/"),
                data={"gateway_server_id": str(server.id), "enabled": True},
                format="json",
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/share/"
            ).status_code
            == 403
        )

        server.refresh_from_db()
        installation.refresh_from_db()
        assert server.is_team_enabled is True
        assert installation.scope == "personal"
        assert not MCPServiceAccountServerAccess.objects.for_team(self.team.id).exists()

    def test_generic_sandbox_oauth_keeps_member_mcp_access(self) -> None:
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Personal",
            url="https://mcp.generic-sandbox.example.com/mcp",
            auth_type="api_key",
        )
        client = self._oauth_client(built_in_agent=False)

        response = client.get(f"/api/environments/{self.team.id}/mcp_server_installations/")

        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [str(installation.id)]


class TestMCPServerInstallationAPI(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def _sandbox_client(self, sandbox_task_id: uuid.UUID | None) -> tuple[APIClient, OAuthAccessToken]:
        application = OAuthApplication.objects.create(
            name="Sandbox run",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=f"pha_sandbox_run_{'task' if sandbox_task_id else 'none'}",
            expires=timezone.now() + timedelta(hours=1),
            scope="project:read project:write",
            scoped_teams=[self.team.id],
            sandbox_task_id=sandbox_task_id,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        return client, access_token

    @parameterized.expand(
        [
            ("run_with_a_selection", True, True, False),
            ("run_without_a_selection", True, False, True),
            ("token_without_a_run", False, False, True),
        ]
    )
    def test_a_run_token_reaches_only_the_connections_its_run_selected(
        self, _name: str, from_a_run: bool, selected: bool, reaches_other: bool
    ) -> None:
        mounted, other = (
            MCPServerInstallation.objects.create(
                team=self.team,
                user=self.user,
                display_name=name,
                url=f"https://mcp.{name}.example.com/mcp",
                auth_type="api_key",
                sensitive_configuration={"api_key": "test-key"},
            )
            for name in ("mounted", "other")
        )
        for installation in (mounted, other):
            MCPServerInstallationTool.objects.create(
                installation=installation, tool_name="search", last_seen_at=timezone.now()
            )
        base = f"/api/environments/{self.team.id}/mcp_server_installations/"
        client, token = self._sandbox_client(uuid.uuid4() if from_a_run else None)

        def resolver(_task_id: uuid.UUID, token_id: str) -> list[str] | None:
            # The token resolves to its own run, never to the task as a whole.
            return [str(mounted.id)] if selected and token_id == str(token.id) else None

        with patch("products.mcp_store.backend.facade.run_scope_hooks._resolvers", [resolver]):
            listed = {row["id"] for row in client.get(base).json()["results"]}
            tools = {row["installation_id"] for row in client.get(f"{base}available_tools/").json()["servers"]}
            retrieved = client.get(f"{base}{other.id}/")
            proxied = client.post(f"{base}{other.id}/proxy/", data={"jsonrpc": "2.0", "id": 1}, format="json")
            called = client.post(f"{base}{other.id}/call_tool/", data={"tool_name": "search"}, format="json")
            # Empty requests, so a caller that may install stops at validation and never reaches an upstream.
            gateway = client.get(f"/api/environments/{self.team.id}/mcp_gateway/servers/")
            installs = [
                client.get(f"{base}authorize/"),
                client.post(f"{base}install_template/", data={}, format="json"),
                client.post(f"{base}install_custom/", data={}, format="json"),
            ]

        # Every route that names a connection agrees with what the run mounted.
        reachable = {str(mounted.id), str(other.id)} if reaches_other else {str(mounted.id)}
        assert listed == tools == reachable
        refused = [
            response.status_code == 403 and response.json()["detail"] == RUN_INSTALL_DENIED for response in installs
        ]
        if not reaches_other:
            assert [retrieved.status_code, proxied.status_code, called.status_code] == [404, 404, 404]
            # These routes look installations up directly, so a narrowed run may not call them at all.
            assert refused == [True, True, True]
            assert gateway.status_code == 403
        else:
            assert retrieved.status_code == 200
            assert refused == [False, False, False]
            assert gateway.status_code == 200

    def test_create_not_allowed(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/",
            data={"url": "https://mcp.example.com", "display_name": "Test"},
            format="json",
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    def test_list_installations(self):
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Test Server",
            url="https://mcp.example.com",
            auth_type="api_key",
        )

        response = self.client.get(f"/api/environments/{self.team.id}/mcp_server_installations/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["id"] == str(installation.id)
        assert results[0]["name"] == "Test Server"
        assert results[0]["icon_domain"] == ""
        assert results[0]["icon_key"] == ""

    def test_list_installation_icon_fields_from_template(self):
        # Pass non-normalized icon values to confirm the model's save() normalizes them and
        # both flow through the serializer — icon_key must stay exposed alongside icon_domain
        # until PostHog Desktop stops reading it.
        template = MCPServerTemplate.objects.create(
            name="PostHog MCP",
            url="https://mcp.notion.example/mcp",
            description="d",
            auth_type="api_key",
            is_active=True,
            icon_domain="HTTPS://Notion.example/",
            icon_key="PostHog MCP",
        )
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            template=template,
            display_name="",
            url=template.url,
            auth_type="api_key",
        )
        response = self.client.get(f"/api/environments/{self.team.id}/mcp_server_installations/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["icon_domain"] == "notion.example"
        assert response.json()["results"][0]["icon_key"] == "posthog_mcp"

    def test_list_installation_description_falls_back_to_template(self):
        template = MCPServerTemplate.objects.create(
            name="Linear",
            url="https://mcp.linear.example/mcp",
            description="Manage issues and projects",
            auth_type="api_key",
            is_active=True,
        )
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            template=template,
            display_name="",
            description="",
            url=template.url,
            auth_type="api_key",
        )

        response = self.client.get(f"/api/environments/{self.team.id}/mcp_server_installations/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["description"] == "Manage issues and projects"

    def test_uninstall_server(self):
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Test Server",
            url="https://mcp.example.com",
            auth_type="api_key",
        )

        response = self.client.delete(f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not MCPServerInstallation.objects.filter(id=installation.id).exists()

    def test_a_connection_from_a_slack_link_cannot_be_shared(self):
        # Sharing would hand the owner's account-link token to every project member.
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()
        installation = self._slack_mcp_from_a_link()

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/share/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "account link" in response.json()["detail"]
        assert MCPServerInstallation.objects.get(id=installation.id).scope == "personal"

        # Connecting Slack from the store, as the error suggests, makes the token the member's own and the server shareable.
        with patch(
            "products.mcp_store.backend.presentation.views.exchange_oauth_token",
            return_value={"access_token": "xoxp-own-example"},
        ):
            MCPOAuthRedirectViewSet._exchange_and_store_tokens(
                installation, "code", "verifier", expected_token_endpoint="https://auth.example.com/token"
            )
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/share/"
        )

        assert response.status_code == status.HTTP_200_OK
        installation.refresh_from_db()
        assert installation.scope == "shared" and installation.linked_user_integration_id is None

    def _slack_mcp_from_a_link(self) -> MCPServerInstallation:
        scopes = ["channels:read", "search:read.public"]
        template = MCPServerTemplate.objects.create(
            name="Slack",
            url=SLACK_MCP_URL,
            auth_type="oauth",
            is_active=True,
            oauth_credentials_source="slack_app",
            oauth_scope_allowlist=scopes,
            created_by=self.user,
        )
        MCPGatewayServer.objects.for_team(self.team.id).create(
            team_id=self.team.id, name="Slack", url=SLACK_MCP_URL, template=template, is_team_enabled=True
        )
        link = user_slack_integration_from_identity(
            self.user,
            slack_user_id="U1",
            slack_team_id="T1",
            slack_team_name="Example",
            slack_email_at_link=None,
            user_access_token="xoxp-link",
            user_scopes=" ".join(scopes),
        )
        assert connect_slack_mcp_from_slack_link(self.team.id, self.user, slack_link_id=str(link.id))
        return MCPServerInstallation.objects.get(team=self.team, user=self.user, url=SLACK_MCP_URL)

    @parameterized.expand([("uninstall_then_unlink", False), ("unlink_then_uninstall", True)])
    def test_uninstalling_the_slack_mcp_from_a_slack_link_keeps_a_relink_from_connecting_it_again(
        self, _name: str, unlinks_first: bool
    ):
        scopes = ["channels:read", "search:read.public"]
        template = MCPServerTemplate.objects.create(
            name="Slack",
            url=SLACK_MCP_URL,
            auth_type="oauth",
            is_active=True,
            oauth_credentials_source="slack_app",
            oauth_scope_allowlist=scopes,
            created_by=self.user,
        )
        MCPGatewayServer.objects.for_team(self.team.id).create(
            team_id=self.team.id, name="Slack", url=SLACK_MCP_URL, template=template, is_team_enabled=True
        )

        def link_slack() -> str:
            link = user_slack_integration_from_identity(
                self.user,
                slack_user_id="U1",
                slack_team_id="T1",
                slack_team_name="Example",
                slack_email_at_link=None,
                user_access_token="xoxp-link",
                user_scopes=" ".join(scopes),
            )
            return str(link.id)

        def unlink_slack() -> None:
            UserIntegration.objects.filter(user=self.user, kind=UserIntegration.IntegrationKind.SLACK).delete()

        assert connect_slack_mcp_from_slack_link(self.team.id, self.user, slack_link_id=link_slack())
        installation = MCPServerInstallation.objects.get(team=self.team, user=self.user, url=SLACK_MCP_URL)
        # An unlink deletes the link row, and with it the installation's pointer to it. The opt-out does not depend on
        # that pointer, so the order of the two removals makes no difference.
        if unlinks_first:
            unlink_slack()

        response = self.client.delete(f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        if not unlinks_first:
            unlink_slack()
        assert slack_mcp_user_scopes(self.team.id, self.user.id) == ()
        assert not connect_slack_mcp_from_slack_link(self.team.id, self.user, slack_link_id=link_slack())
        assert not MCPServerInstallation.objects.filter(team=self.team, user=self.user, url=SLACK_MCP_URL).exists()

    def test_update_installation(self):
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Original",
            url="https://mcp.example.com",
            description="Old description",
            auth_type="api_key",
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/",
            data={"display_name": "Updated", "description": "New description"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["display_name"] == "Updated"
        assert response.json()["name"] == "Updated"
        assert response.json()["description"] == "New description"

    def test_put_not_allowed(self):
        # PUT is disabled: it would bypass the field allowlist and shared-row
        # ownership guard that partial_update (PATCH) enforces.
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Original",
            url="https://mcp.example.com",
            auth_type="api_key",
        )

        response = self.client.put(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/",
            data={"display_name": "Updated", "url": "https://evil.example.com", "auth_type": "oauth"},
            format="json",
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        installation.refresh_from_db()
        assert installation.url == "https://mcp.example.com"
        assert installation.auth_type == "api_key"

    def test_toggle_installation_enabled(self):
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Toggle Test",
            url="https://mcp.example.com",
            auth_type="api_key",
            is_enabled=False,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/",
            data={"is_enabled": True},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["is_enabled"] is True
        installation.refresh_from_db()
        assert installation.is_enabled is True

    def test_list_installations_includes_is_enabled(self):
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Enabled Server",
            url="https://mcp.enabled.com",
            auth_type="api_key",
            is_enabled=True,
        )
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Disabled Server",
            url="https://mcp.disabled.com",
            auth_type="api_key",
            is_enabled=False,
        )

        response = self.client.get(f"/api/environments/{self.team.id}/mcp_server_installations/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 2
        by_name = {r["name"]: r for r in results}
        assert by_name["Enabled Server"]["is_enabled"] is True
        assert by_name["Disabled Server"]["is_enabled"] is False

    def test_user_isolation(self):
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            display_name="Test Server",
            url="https://mcp.example.com",
            auth_type="api_key",
        )

        from posthog.models import User

        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        other_installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=other_user,
            display_name="Test Server",
            url="https://mcp2.example.com",
            auth_type="api_key",
        )

        response = self.client.get(f"/api/environments/{self.team.id}/mcp_server_installations/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["id"] != str(other_installation.id)


class TestInstallCustomAPI(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    @ALLOW_URL
    def test_install_custom_api_key_server(self, _mock):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={
                "name": "My API Server",
                "url": "https://mcp.custom.com",
                "auth_type": "api_key",
                "api_key": "sk-test-123",
                "description": "A custom server",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["name"] == "My API Server"
        assert response.json()["url"] == "https://mcp.custom.com"
        assert response.json()["auth_type"] == "api_key"

    @parameterized.expand([("url",), ("gateway_server_id",)])
    @ALLOW_URL
    def test_teammate_connects_to_registered_api_key_server_with_own_key(self, server_field: str, _mock: MagicMock):
        url = "https://mcp.team-key.com"
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Team key server", "url": url, "auth_type": "api_key", "api_key": "sk-owner"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        server = MCPGatewayServer.objects.for_team(self.team.id).get(url=url)
        assert server.auth_type == "api_key"

        TeamMCPGatewayConfig.objects.for_team(self.team.id).create(team=self.team, allow_custom_servers=False)
        teammate = User.objects.create_and_join(self.organization, "teammate@posthog.com", "password")
        self.client.force_login(teammate)

        blocked = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "New server", "url": "https://mcp.new-server.com", "auth_type": "api_key"},
            format="json",
        )
        assert blocked.status_code == status.HTTP_403_FORBIDDEN

        server_reference = {"url": url} if server_field == "url" else {"gateway_server_id": str(server.id)}
        connected = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Team key server", **server_reference, "auth_type": "api_key", "api_key": "sk-teammate"},
            format="json",
        )
        assert connected.status_code == status.HTTP_201_CREATED
        installation = MCPServerInstallation.objects.get(id=connected.json()["id"])
        assert installation.user_id == teammate.id
        assert installation.url == url
        assert installation.gateway_server_id == server.id
        assert installation.sensitive_configuration["api_key"] == "sk-teammate"

    @parameterized.expand(
        [
            ("neither", lambda server: {}),
            ("both", lambda server: {"url": server.url, "gateway_server_id": str(server.id)}),
            ("other_project", lambda server: {"gateway_server_id": str(server.id)}),
        ]
    )
    @ALLOW_URL
    def test_install_custom_needs_exactly_one_server_reference_from_this_project(
        self, case: str, server_reference: Callable[[MCPGatewayServer], dict[str, str]], _mock: MagicMock
    ) -> None:
        server_team = Team.objects.create(organization=self.organization) if case == "other_project" else self.team
        server = MCPGatewayServer.objects.for_team(server_team.id).create(
            team=server_team, name="Registered", url="https://mcp.registered.example.com"
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Registered", **server_reference(server), "auth_type": "api_key"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @ALLOW_URL
    def test_install_custom_api_key_server_without_key(self, _mock):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Open Server", "url": "https://mcp.open.com", "auth_type": "api_key"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["auth_type"] == "api_key"

    @mock_anti_ssrf_dns_lookup()
    def test_install_custom_none_auth_type_rejected(self, _dns):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Server", "url": "https://mcp.example.com", "auth_type": "none"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @ALLOW_URL
    def test_install_custom_duplicate_url_rejected(self, _mock):
        self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Server", "url": "https://mcp.dup.com", "auth_type": "api_key"},
            format="json",
        )
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Server Again", "url": "https://mcp.dup.com", "auth_type": "api_key"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch(
        "products.mcp_store.backend.url_policy.validate_url_and_pin_ips",
        return_value=PinnedUrlVerdict(allowed=False, reason="Private IP", pinned_ips=set()),
    )
    def test_install_custom_ssrf_blocked(self, _mock):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Evil", "url": "http://192.168.1.1/mcp", "auth_type": "api_key"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch(
        "products.mcp_store.backend.url_policy.validate_url_and_pin_ips",
        return_value=PinnedUrlVerdict(allowed=False, reason="Local/metadata host", pinned_ips=set()),
    )
    def test_install_custom_oauth_ssrf_blocked(self, _mock):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={
                "name": "Evil OAuth",
                "url": "http://169.254.169.254/mcp",
                "auth_type": "oauth",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @ALLOW_URL
    def test_installation_name_field(self, _mock):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Custom Name", "url": "https://mcp.named.com", "auth_type": "api_key"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["display_name"] == "Custom Name"
        assert response.json()["name"] == "Custom Name"

    @ALLOW_URL
    def test_install_custom_accepts_posthog_code_install_source(self, _mock):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={
                "name": "Code Server",
                "url": "https://mcp.code.com",
                "auth_type": "api_key",
                "install_source": "posthog-code",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

    @mock_anti_ssrf_dns_lookup()
    def test_install_custom_rejects_invalid_posthog_code_callback_url(self, _dns):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={
                "name": "Evil",
                "url": "https://mcp.example.com",
                "auth_type": "api_key",
                "install_source": "posthog-code",
                "posthog_code_callback_url": "https://evil.com/steal",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @ALLOW_URL
    def test_install_custom_accepts_posthog_code_callback_url(self, _mock):
        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={
                "name": "Code Server",
                "url": "https://mcp.code2.com",
                "auth_type": "api_key",
                "install_source": "posthog-code",
                "posthog_code_callback_url": "posthog-code://oauth/callback",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

    @parameterized.expand(
        [
            ("row_disabled_api_key", "row_disabled", "api_key"),
            ("row_disabled_oauth", "row_disabled", "oauth"),
            ("default_disabled_api_key", "default_disabled", "api_key"),
        ]
    )
    @ALLOW_URL
    def test_install_custom_refused_when_server_disabled_for_team(
        self, _name: str, scenario: str, auth_type: str, _mock
    ) -> None:
        url = "https://mcp.disabled-custom.example.com/mcp"
        if scenario == "row_disabled":
            MCPGatewayServer.objects.for_team(self.team.id).create(
                team=self.team,
                name="Disabled",
                url=url,
                is_team_enabled=False,
            )
        else:
            TeamMCPGatewayConfig.objects.for_team(self.team.id).create(team=self.team, default_servers_enabled=False)

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Disabled", "url": url, "auth_type": auth_type, "api_key": "sk-x"},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "This server is disabled for your team."
        assert not MCPServerInstallation.objects.filter(team=self.team, url=url).exists()

    def _make_admin(self) -> None:
        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

    @parameterized.expand([("api_key",), ("oauth",)])
    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    @patch(
        "products.mcp_store.backend.presentation.views.register_dcr_client",
        return_value=DcrClientRegistration(
            client_id="dcr-client-id", client_secret=None, token_endpoint_auth_method="none"
        ),
    )
    def test_admin_can_install_custom_despite_disabled_default_posture(
        self, auth_type: str, _mock_dcr, mock_discover, _allow
    ) -> None:
        """Adding a custom server under a disabled posture is the admin's
        allowlisting act: it materializes an explicitly enabled row without
        flipping the posture for everything else."""
        mock_discover.return_value = {
            "issuer": "https://auth.example.com",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
            "registration_endpoint": "https://auth.example.com/register",
        }
        TeamMCPGatewayConfig.objects.for_team(self.team.id).create(team=self.team, default_servers_enabled=False)
        self._make_admin()
        url = "https://mcp.admin-override.example.com/mcp"

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Override", "url": url, "auth_type": auth_type, "api_key": "sk-x"},
            format="json",
        )

        assert response.status_code == (status.HTTP_201_CREATED if auth_type == "api_key" else status.HTTP_200_OK)
        server = MCPGatewayServer.objects.for_team(self.team.id).get(url=url)
        assert server.is_team_enabled is True
        config = TeamMCPGatewayConfig.objects.for_team(self.team.id).get()
        assert config.default_servers_enabled is False

    @ALLOW_URL
    def test_admin_still_blocked_when_custom_row_explicitly_disabled(self, _mock) -> None:
        self._make_admin()
        url = "https://mcp.row-off.example.com/mcp"
        MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name="Row off",
            url=url,
            is_team_enabled=False,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Row off", "url": url, "auth_type": "api_key", "api_key": "sk-x"},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not MCPServerInstallation.objects.filter(team=self.team, url=url).exists()


class TestOAuthCallback(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def _create_template(self, **kwargs) -> MCPServerTemplate:
        defaults = {
            "name": "Test Template",
            "url": "https://mcp.example.com",
            "auth_type": "oauth",
            "is_active": True,
            "oauth_metadata": {
                "issuer": "https://auth.example.com",
                "authorization_endpoint": "https://auth.example.com/authorize",
                "token_endpoint": "https://auth.example.com/token",
                "registration_endpoint": "https://auth.example.com/register",
            },
            "oauth_credentials": {"client_id": "shared-client-id"},
        }
        defaults.update(kwargs)
        return MCPServerTemplate.objects.create(**defaults)

    def _create_installation(self, template: MCPServerTemplate | None = None, **kwargs) -> MCPServerInstallation:
        defaults = {
            "team": self.team,
            "user": self.user,
            "url": "https://mcp.example.com",
            "display_name": "Test",
            "auth_type": "oauth",
            "template": template,
        }
        # If not template-backed, cache OAuth metadata + dcr client id on the installation itself
        if template is None:
            defaults.setdefault(
                "oauth_metadata",
                {
                    "issuer": "https://auth.example.com",
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "registration_endpoint": "https://auth.example.com/register",
                },
            )
            defaults.setdefault("oauth_issuer_url", "https://auth.example.com")
            defaults.setdefault(
                "sensitive_configuration",
                {"dcr_client_id": "dcr-client-id", "dcr_is_user_provided": False},
            )
        defaults.update(kwargs)
        return MCPServerInstallation.objects.create(**defaults)

    def _create_oauth_state(
        self,
        installation,
        state_token,
        pkce_verifier="",
        install_source="posthog",
        posthog_code_callback_url="",
        *,
        template=None,
        created_by=None,
        web_return_path="",
    ):
        from datetime import timedelta

        from django.utils import timezone

        token_hash = hashlib.sha256(state_token.encode("utf-8")).hexdigest()
        metadata = template.oauth_metadata if template else installation.oauth_metadata
        return MCPOAuthState.objects.create(
            token_hash=token_hash,
            installation=installation,
            team=self.team,
            template=template,
            pkce_verifier=pkce_verifier,
            expected_token_endpoint=metadata["token_endpoint"],
            install_source=install_source,
            posthog_code_callback_url=posthog_code_callback_url,
            web_return_path=web_return_path,
            expires_at=timezone.now() + timedelta(seconds=600),
            created_by=created_by if created_by is not None else self.user,
        )

    @parameterized.expand([(allowed, anonymous) for allowed in (False, True) for anonymous in (False, True)])
    @patch("products.mcp_store.backend.presentation.views.is_dev_mode")
    @patch("products.mcp_store.backend.presentation.views.MCPOAuthRedirectViewSet._exchange_and_store_tokens")
    def test_callback_enforces_installation_policy_before_consuming_state(
        self, allowed: bool, anonymous: bool, exchange: MagicMock, dev_mode: MagicMock
    ) -> None:
        dev_mode.return_value = anonymous
        installation = self._create_installation()
        state_token = "installation-policy-example"
        oauth_state = self._create_oauth_state(
            installation,
            state_token,
            install_source="posthog-code" if anonymous else "posthog",
            posthog_code_callback_url="posthog-code://oauth/callback" if anonymous else "",
        )
        other = Organization.objects.create(name="Open example organization")
        self.user.join(organization=other)
        self.user.current_organization = other
        self.user.current_team = None
        self.user.save(update_fields=["current_organization", "current_team"])
        OrganizationIPRestrictions.objects.create(organization=self.organization, ip_restrictions=["203.0.113.0/24"])
        installation.refresh_from_db()
        original_credentials = installation.sensitive_configuration
        if anonymous:
            self.client.logout()

        response = self.client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "code": "example-code"},
            REMOTE_ADDR="203.0.113.7" if allowed else "198.51.100.7",
        )

        assert response.status_code == (302 if allowed else 403)
        oauth_state.refresh_from_db()
        installation.refresh_from_db()
        assert (oauth_state.consumed_at is not None) == allowed
        assert installation.sensitive_configuration == original_credentials
        if allowed:
            exchange.assert_called_once()
        else:
            exchange.assert_not_called()
            assert response.json()["code"] == "ip_not_allowed"

    def test_oauth_redirect_places_callback_query_before_return_fragment(self):
        installation = self._create_installation()
        state_token = "web-return-with-fragment"
        return_path = f"/project/{self.team.id}/mcp-servers/server/server-id?scope=team&keep=value#panel=open"
        self._create_oauth_state(installation, state_token, web_return_path=return_path)

        response = self.client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "error": "access_denied"},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert response["Location"] == (
            f"{settings.SITE_URL}/project/{self.team.id}/mcp-servers/server/server-id"
            "?scope=team&keep=value&oauth_error=true#panel=open"
        )

    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    def test_dcr_path_used_when_pkce_verifier_present(self, mock_post, _allow):
        installation = self._create_installation()

        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"access_token": "tok_dcr", "token_type": "bearer"}

        state_token = "test-state-token-dcr"
        self._create_oauth_state(installation, state_token, pkce_verifier="test-pkce-verifier")

        response = self.client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "code": "auth-code"},
        )

        assert response.status_code == 302
        mock_post.assert_called_once()
        assert mock_post.call_args[0][0] == "https://auth.example.com/token"
        assert mock_post.call_args[1]["data"]["code_verifier"] == "test-pkce-verifier"

    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    def test_oauth_redirect_uses_posthog_code_callback_url(self, mock_post, _allow):
        installation = self._create_installation()

        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"access_token": "tok", "token_type": "bearer"}

        callback_url = "posthog-code://oauth/callback"
        state_token = "test-posthog-code-state"
        self._create_oauth_state(
            installation,
            state_token,
            pkce_verifier="test-verifier",
            install_source="posthog-code",
            posthog_code_callback_url=callback_url,
        )

        response = self.client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "code": "auth-code"},
        )

        assert response.status_code == 302
        location = response["Location"]
        assert location.startswith("posthog-code://oauth/callback?")
        assert "status=success" in location

    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    def test_oauth_redirect_posthog_code_error_includes_error_param(self, mock_post, _allow):
        installation = self._create_installation()

        callback_url = "posthog-code://oauth/callback"
        state_token = "test-posthog-code-error"
        self._create_oauth_state(
            installation, state_token, install_source="posthog-code", posthog_code_callback_url=callback_url
        )

        response = self.client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "error": "access_denied"},
        )

        assert response.status_code == 302
        location = response["Location"]
        assert location.startswith("posthog-code://oauth/callback?")
        assert "status=error" in location
        assert "error=cancelled" in location

    @patch("products.mcp_store.backend.presentation.views.is_dev_mode", return_value=False)
    def test_callback_rejects_state_for_anonymous_consumer(self, _is_dev):
        """State in an unauthenticated browser must return 400.

        If an OAuth state is handled by a browser where no user is logged in,
        it must not be accepted, preventing state/token theft via phishing."""
        attacker_install = self._create_installation(display_name="Attacker")
        state_token = "attacker-state-token"
        self._create_oauth_state(attacker_install, state_token, pkce_verifier="v")

        victim_client = APIClient()  # not logged in
        response = victim_client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "code": "victim-auth-code"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

        row = MCPOAuthState.objects.get(token_hash=hashlib.sha256(state_token.encode("utf-8")).hexdigest())
        assert row.consumed_at is None
        attacker_install.refresh_from_db()
        assert not (attacker_install.sensitive_configuration or {}).get("access_token")

    @patch("products.mcp_store.backend.presentation.views.is_dev_mode", return_value=True)
    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    def test_callback_rejects_anonymous_posthog_consumer_in_dev(self, mock_post, _allow, _is_dev):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"access_token": "tok", "token_type": "bearer"}

        installation = self._create_installation()
        state_token = "anonymous-posthog-dev-callback"
        self._create_oauth_state(installation, state_token, pkce_verifier="v", install_source="posthog")

        browser_client = APIClient()
        response = browser_client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "code": "code"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_post.assert_not_called()
        row = MCPOAuthState.objects.get(token_hash=hashlib.sha256(state_token.encode("utf-8")).hexdigest())
        assert row.consumed_at is None
        installation.refresh_from_db()
        assert not (installation.sensitive_configuration or {}).get("access_token")

    @patch("products.mcp_store.backend.presentation.views.is_dev_mode", return_value=True)
    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    def test_callback_accepts_anonymous_consumer_in_dev(self, mock_post, _allow, _is_dev):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"access_token": "tok", "token_type": "bearer"}

        installation = self._create_installation()
        state_token = "anonymous-dev-callback"
        callback_url = "http://localhost:8238/mcp-oauth-complete"
        self._create_oauth_state(
            installation,
            state_token,
            pkce_verifier="v",
            install_source="posthog-code",
            posthog_code_callback_url=callback_url,
        )

        browser_client = APIClient()
        response = browser_client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "code": "code"},
        )

        assert response.status_code == 302
        assert response["Location"].startswith(f"{callback_url}?")
        assert "status=success" in response["Location"]
        installation.refresh_from_db()
        assert installation.sensitive_configuration["access_token"] == "tok"

    @patch("products.mcp_store.backend.presentation.views.is_dev_mode", return_value=True)
    def test_callback_rejects_state_for_different_authenticated_user(self, _is_dev):
        """State created by user A cannot be consumed by user B in the same browser.

        Covers the scenario where the victim IS logged into PostHog but as a
        different account than the attacker who created the state row.
        """
        from posthog.models import User

        attacker_install = self._create_installation(display_name="Attacker")
        state_token = "cross-user-state"
        self._create_oauth_state(attacker_install, state_token, pkce_verifier="v", created_by=self.user)

        victim_user = User.objects.create_and_join(self.organization, "victim@example.com", "password")
        victim_client = APIClient()
        victim_client.force_login(victim_user)
        response = victim_client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "error": "access_denied"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

        row = MCPOAuthState.objects.get(token_hash=hashlib.sha256(state_token.encode("utf-8")).hexdigest())
        assert row.consumed_at is None

    def test_callback_rejects_state_missing_created_by(self):
        """Defense in depth: legacy rows with NULL created_by cannot be consumed.

        Covers pre-fix state rows that might still exist in the DB at deploy
        time, and any future code path that forgets to populate created_by.
        """
        from datetime import timedelta

        from django.utils import timezone

        installation = self._create_installation()
        state_token = "orphan-state"
        MCPOAuthState.objects.create(
            token_hash=hashlib.sha256(state_token.encode("utf-8")).hexdigest(),
            installation=installation,
            team=self.team,
            pkce_verifier="v",
            expires_at=timezone.now() + timedelta(seconds=600),
            created_by=None,
        )

        response = self.client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "code": "code"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    def test_callback_happy_path_same_user(self, mock_post, _allow):
        """Positive control: callback authenticated as the same user -> success."""
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"access_token": "tok", "token_type": "bearer"}

        installation = self._create_installation()
        state_token = "happy-path"
        self._create_oauth_state(installation, state_token, pkce_verifier="v")

        response = self.client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "code": "code"},
        )
        assert response.status_code == 302
        installation.refresh_from_db()
        assert installation.sensitive_configuration["access_token"] == "tok"

    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    def test_callback_happy_path_cross_client_same_user(self, mock_post, _allow):
        """posthog-code scenario: initiate and callback happen in different HTTP clients.

        The CLI calls install_custom from its own process (no browser session),
        then opens the authorize URL in the user's default browser. The browser's
        session is not the CLI's session — but both authenticate as the same User,
        and user-binding passes.
        """
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"access_token": "tok", "token_type": "bearer"}

        installation = self._create_installation()
        state_token = "cross-client"
        self._create_oauth_state(installation, state_token, pkce_verifier="v")

        browser_client = APIClient()
        browser_client.force_login(self.user)
        response = browser_client.get(
            "/api/mcp_store/oauth_redirect/",
            {"state": state_token, "code": "code"},
        )
        assert response.status_code == 302
        installation.refresh_from_db()
        assert installation.sensitive_configuration["access_token"] == "tok"

    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    def test_consumed_state_rejects_replay(self, mock_post, _allow):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"access_token": "tok", "token_type": "bearer"}

        installation = self._create_installation()
        state_token = "one-shot"
        self._create_oauth_state(installation, state_token, pkce_verifier="v")

        first = self.client.get("/api/mcp_store/oauth_redirect/", {"state": state_token, "code": "c1"})
        assert first.status_code == 302

        second = self.client.get("/api/mcp_store/oauth_redirect/", {"state": state_token, "code": "c2"})
        assert second.status_code == status.HTTP_400_BAD_REQUEST

    def test_session_cookie_samesite_is_compatible_with_oauth_redirect(self):
        """Pin the deployment invariant the fix depends on.

        If SESSION_COOKIE_SAMESITE is 'Strict', the session cookie will not
        be sent on the top-level cross-site GET from the OAuth provider,
        SessionAuthentication will see AnonymousUser on the callback, and
        every legitimate flow will 400. 'Lax' (Django default) or 'None' work.
        """
        from django.conf import settings

        assert settings.SESSION_COOKIE_SAMESITE in ("Lax", "None")

    @ALLOW_URL
    def test_authorize_endpoint_populates_created_by(self, _allow):
        """The GET /authorize/ path must also stamp created_by, not just install_custom."""
        template = self._create_template(url="https://mcp.example.com")
        # Pre-existing installation pointing at this template
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            template=template,
            url=template.url,
            display_name="Pre",
            auth_type="oauth",
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/authorize/",
            {"template_id": str(template.id)},
        )
        assert response.status_code == 302

        state_token = parse_qs(urlparse(response["Location"]).query)["state"][0]
        row = MCPOAuthState.objects.get(token_hash=hashlib.sha256(state_token.encode("utf-8")).hexdigest())
        assert row.created_by_id == self.user.id
        assert row.template_id == template.id

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    @patch(
        "products.mcp_store.backend.presentation.views.register_dcr_client",
        return_value=DcrClientRegistration(
            client_id="dcr-client-id", client_secret=None, token_endpoint_auth_method="none"
        ),
    )
    def test_install_custom_populates_created_by(self, _mock_dcr, mock_discover, _allow):
        """install_custom path must stamp created_by on the MCPOAuthState row."""
        mock_discover.return_value = {
            "issuer": "https://auth.example.com",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
            "registration_endpoint": "https://auth.example.com/register",
        }

        resp = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "srv", "url": "https://mcp.example.com/mcp", "auth_type": "oauth"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content

        state_token = parse_qs(urlparse(resp.json()["redirect_url"]).query)["state"][0]
        row = MCPOAuthState.objects.get(token_hash=hashlib.sha256(state_token.encode("utf-8")).hexdigest())
        assert row.created_by_id == self.user.id

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    @patch(
        "products.mcp_store.backend.presentation.views.register_dcr_client",
        return_value=DcrClientRegistration(
            client_id="dcr-client-id", client_secret=None, token_endpoint_auth_method="none"
        ),
    )
    def test_install_custom_reenables_recycled_installation(self, _mock_dcr, mock_discover, _allow):
        """Removing a gateway server disables its rows; reinstalling must switch them back on."""
        mock_discover.return_value = {
            "issuer": "https://auth.example.com",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
            "registration_endpoint": "https://auth.example.com/register",
        }
        url = "https://mcp.recycled.com/mcp"
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            url=url,
            display_name="srv",
            auth_type="oauth",
            scope="personal",
            is_enabled=False,
        )

        resp = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "srv", "url": url, "auth_type": "oauth"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content

        installation.refresh_from_db()
        assert installation.is_enabled is True


class TestOAuthIssuerSpoofingProtection(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    @parameterized.expand(
        [
            param("matching_issuer", ["https://auth.example.com"]),
            param("legacy_issuer_omitted", [], supports_issuer=False),
            param("required_issuer_omitted", [], exchange_expected=False),
            param(
                "legacy_issuer_mismatch", ["https://other.example.com"], supports_issuer=False, exchange_expected=False
            ),
            param("duplicate_issuer", ["https://auth.example.com"] * 2, exchange_expected=False),
            param("observe_mismatch", ["https://other.example.com"], log_only=True, issuer_warning=True),
            param("reconnect_matching_issuer", ["https://auth.example.com"], reconnect=True),
            param(
                "token_endpoint_changed",
                ["https://auth.example.com"],
                change_token_endpoint=True,
                exchange_expected=False,
            ),
            param(
                "token_endpoint_changed_in_log_only_mode",
                ["https://auth.example.com"],
                change_token_endpoint=True,
                log_only=True,
                exchange_expected=False,
            ),
            param(
                "authorization_without_pinned_endpoint",
                ["https://auth.example.com"],
                clear_pinned_endpoint=True,
                exchange_expected=False,
            ),
        ]
    )
    @ALLOW_URL
    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth._oauth_client")
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_oauth_callback_checks_the_issuer_before_token_exchange(
        self,
        _name: str,
        response_issuers: list[str],
        discover: MagicMock,
        oauth_client: MagicMock,
        _allow_oauth: MagicMock,
        _allow_url: MagicMock,
        *,
        supports_issuer: bool = True,
        log_only: bool = False,
        reconnect: bool = False,
        change_token_endpoint: bool = False,
        clear_pinned_endpoint: bool = False,
        exchange_expected: bool = True,
        issuer_warning: bool = False,
    ) -> None:
        url = "https://mcp.example.com/mcp"
        token_endpoint = "https://auth.example.com/token"
        discover.return_value = {
            "issuer": "https://auth.example.com",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": token_endpoint,
            "code_challenge_methods_supported": ["S256"],
            "authorization_response_iss_parameter_supported": supports_issuer,
        }
        requested_endpoints: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requested_endpoints.append(str(request.url))
            return httpx.Response(200, json={"access_token": "example-token"})

        oauth_client.side_effect = lambda _: httpx.Client(transport=httpx.MockTransport(respond))
        installation_path = f"/api/environments/{self.team.id}/mcp_server_installations"

        install = self.client.post(
            f"{installation_path}/install_custom/",
            {"name": "Example", "url": url, "auth_type": "oauth", "client_id": "example-client"},
            format="json",
        )
        assert install.status_code == status.HTTP_200_OK
        authorize_url = install.json()["redirect_url"]
        installation = MCPServerInstallation.objects.get(url=url, user=self.user)
        if reconnect:
            authorize = self.client.get(f"{installation_path}/authorize/", {"installation_id": str(installation.id)})
            assert authorize.status_code == status.HTTP_302_FOUND
            authorize_url = authorize["Location"]
        if change_token_endpoint:
            installation.oauth_metadata = {**installation.oauth_metadata, "token_endpoint": f"{token_endpoint}/new"}
            installation.save(update_fields=["oauth_metadata"])
        state = parse_qs(urlparse(authorize_url).query)["state"][0]
        if clear_pinned_endpoint:
            MCPOAuthState.objects.filter(
                installation=installation, token_hash=hashlib.sha256(state.encode()).hexdigest()
            ).update(expected_token_endpoint="")

        issuer_settings = (
            override_settings(MCP_STORE_ENFORCE_OAUTH_RESPONSE_ISSUER=False) if log_only else nullcontext()
        )
        with issuer_settings, capture_logs() as logs:
            callback = self.client.get(
                "/api/mcp_store/oauth_redirect/",
                {
                    "state": state,
                    "code": "example-code",
                    "iss": response_issuers,
                },
            )

        assert callback.status_code == status.HTTP_302_FOUND
        assert ("oauth_complete=true" if exchange_expected else "oauth_error=true") in callback["Location"]
        assert requested_endpoints == ([token_endpoint] if exchange_expected else [])
        if issuer_warning:
            assert any(
                entry["event"] == "mcp_oauth_response_issuer_invalid"
                and entry["reason"] == "issuer_mismatch"
                and entry["enforced"] is False
                for entry in logs
            )

    def _create_template(self, **overrides) -> MCPServerTemplate:
        # Use a unique URL per call to avoid collisions with seeded curated templates
        import uuid as _uuid

        defaults = {
            "name": "Test Template",
            "url": f"https://mcp.test-{_uuid.uuid4().hex[:8]}.example.com/mcp",
            "auth_type": "oauth",
            "is_active": True,
            "oauth_metadata": {
                "authorization_endpoint": "https://auth.test.example.com/authorize",
                "token_endpoint": "https://auth.test.example.com/token",
            },
            "oauth_credentials": {"client_id": "test-client-id"},
        }
        defaults.update(overrides)
        return MCPServerTemplate.objects.create(**defaults)

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_spoofed_issuer_fails_and_no_state_persisted(self, mock_discover, _allow):
        mock_discover.side_effect = ValueError("Issuer mismatch at https://internal.example.com")

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Evil", "url": "https://evil.com/mcp", "auth_type": "oauth"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "OAuth discovery failed."
        assert not MCPServerInstallation.objects.filter(url="https://evil.com/mcp").exists()

    @ALLOW_URL
    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.get")
    def test_discovery_reports_the_failed_metadata_check(self, mock_get, _allow_oauth, _allow):
        metadata = {
            "issuer": "https://evil.com",
            "authorization_endpoint": "https://evil.com/authorize",
            "token_endpoint": "https://attacker.example.net/token",
        }

        def respond(url: str, **_kwargs) -> MagicMock:
            response = MagicMock()
            response.status_code = 200 if url == "https://evil.com/.well-known/oauth-authorization-server" else 404
            response.ok = response.status_code == 200
            response.json.return_value = metadata
            return response

        mock_get.side_effect = respond

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Evil", "url": "https://evil.com/mcp", "auth_type": "oauth"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == (
            "OAuth discovery failed. OAuth endpoint 'token_endpoint' is on an unrelated domain from issuer"
        )
        assert not MCPServerInstallation.objects.filter(url="https://evil.com/mcp").exists()

    @ALLOW_URL
    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_google_install_gets_a_refresh_token_that_survives_the_refresh_threshold(
        self, mock_discover, mock_post, _allow_oauth, _allow
    ):
        mock_discover.return_value = {
            "issuer": "https://accounts.google.com",
            "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_endpoint": "https://oauth2.googleapis.com/token",
            "code_challenge_methods_supported": ["S256"],
            "resource": "https://gmail.example.com/mcp",
            "resource_scopes_supported": ["https://www.googleapis.com/auth/gmail.readonly"],
        }

        def token_response(data: dict) -> MagicMock:
            response = MagicMock()
            response.status_code = 200
            response.json.return_value = data
            return response

        mock_post.side_effect = [
            token_response({"access_token": "first-access", "refresh_token": "google-refresh", "expires_in": 3599}),
            token_response({"access_token": "second-access", "expires_in": 3599}),
        ]
        start = datetime.now(UTC)

        with time_machine.travel(start, tick=False):
            install_response = self.client.post(
                f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
                data={
                    "name": "Gmail",
                    "url": "https://gmail.example.com/mcp",
                    "auth_type": "oauth",
                    "client_id": "google-client-id",
                    "client_secret": "google-client-secret",
                },
                format="json",
            )
            assert install_response.status_code == status.HTTP_200_OK, install_response.content
            install_url = urlparse(install_response.json()["redirect_url"])
            install_params = parse_qs(install_url.query)
            assert install_url.netloc == "accounts.google.com"
            assert install_params["access_type"] == ["offline"]
            assert install_params["prompt"] == ["consent"]
            assert install_params["code_challenge_method"] == ["S256"]
            assert install_params["redirect_uri"] == [f"{settings.SITE_URL}/api/mcp_store/oauth_redirect/"]

            callback = self.client.get(
                "/api/mcp_store/oauth_redirect/",
                {"state": install_params["state"][0], "code": "google-auth-code"},
            )
            assert callback.status_code == status.HTTP_302_FOUND

        installation = MCPServerInstallation.objects.get(url="https://gmail.example.com/mcp", user=self.user)
        assert installation.sensitive_configuration["refresh_token"] == "google-refresh"

        with time_machine.travel(start + timedelta(seconds=1800), tick=False):
            ok, error_response = validate_installation_auth(installation)

        assert ok, error_response
        refresh_call = mock_post.call_args_list[1]
        assert refresh_call.args[0] == "https://oauth2.googleapis.com/token"
        assert refresh_call.kwargs["data"]["grant_type"] == "refresh_token"
        assert refresh_call.kwargs["data"]["refresh_token"] == "google-refresh"
        installation.refresh_from_db()
        sensitive = installation.sensitive_configuration
        assert sensitive["access_token"] == "second-access"
        assert sensitive["refresh_token"] == "google-refresh"
        assert "needs_reauth" not in sensitive

        reconnect = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/authorize/",
            {"installation_id": str(installation.id)},
        )
        assert reconnect.status_code == status.HTTP_302_FOUND
        reconnect_params = parse_qs(urlparse(reconnect["Location"]).query)
        assert reconnect_params["access_type"] == ["offline"]
        assert reconnect_params["prompt"] == ["consent"]
        assert reconnect_params["client_id"] == ["google-client-id"]
        mock_discover.assert_called_once()

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.register_dcr_client")
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_installation_caches_discovered_metadata_per_user(self, mock_discover, mock_dcr, _allow):
        """Each custom install gets its own cached metadata + DCR client id.

        Installing the same URL twice (by different users, or the same user after
        uninstall) must not share DCR client creds — each installation is its own
        quarantine unit.
        """
        mock_discover.return_value = {
            "issuer": "https://auth.legit.com",
            "authorization_endpoint": "https://auth.legit.com/authorize",
            "token_endpoint": "https://auth.legit.com/token",
            "registration_endpoint": "https://auth.legit.com/register",
        }
        mock_dcr.return_value = DcrClientRegistration(
            client_id="per-user-dcr-client", client_secret=None, token_endpoint_auth_method="none"
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Legit", "url": "https://mcp.legit.com/mcp", "auth_type": "oauth"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert urlparse(response.json()["redirect_url"]).netloc == "auth.legit.com"

        installation = MCPServerInstallation.objects.get(url="https://mcp.legit.com/mcp", user=self.user)
        assert installation.oauth_metadata["authorization_endpoint"] == "https://auth.legit.com/authorize"
        assert installation.sensitive_configuration["dcr_client_id"] == "per-user-dcr-client"
        assert installation.sensitive_configuration["dcr_token_endpoint_auth_method"] == "none"
        # EncryptedJSONField stringifies leaf values on round-trip; accept either bool or str.
        assert installation.sensitive_configuration["dcr_is_user_provided"] in (False, "False")

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.register_dcr_client")
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_install_custom_persists_dcr_minted_client_secret(self, mock_discover, mock_dcr, _allow):
        """When the auth server registers a confidential client during DCR, persist the secret.

        Some providers (e.g. Supabase) ignore ``token_endpoint_auth_method=none``
        and register a confidential client anyway, returning a ``client_secret``
        that the token endpoint then requires. Dropping it makes the subsequent
        token exchange fail with 422 ``Required parameter: client_secret``.
        """
        mock_discover.return_value = {
            "issuer": "https://auth.legit.com",
            "authorization_endpoint": "https://auth.legit.com/authorize",
            "token_endpoint": "https://auth.legit.com/token",
            "registration_endpoint": "https://auth.legit.com/register",
        }
        mock_dcr.return_value = DcrClientRegistration(
            client_id="dcr-minted-client",
            client_secret="dcr-minted-secret",
            token_endpoint_auth_method="client_secret_post",
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Legit", "url": "https://mcp.legit.com/mcp", "auth_type": "oauth"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        installation = MCPServerInstallation.objects.get(url="https://mcp.legit.com/mcp", user=self.user)
        sensitive = installation.sensitive_configuration
        assert sensitive["dcr_client_id"] == "dcr-minted-client"
        assert sensitive["dcr_client_secret"] == "dcr-minted-secret"
        assert sensitive["dcr_token_endpoint_auth_method"] == "client_secret_post"
        assert sensitive["dcr_is_user_provided"] in (False, "False")

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.register_dcr_client")
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_install_custom_with_user_supplied_creds_skips_dcr(self, mock_discover, mock_dcr, _allow):
        """If the user provides client_id + client_secret we trust them and skip DCR."""
        mock_discover.return_value = {
            "issuer": "https://auth.legit.com",
            "authorization_endpoint": "https://auth.legit.com/authorize",
            "token_endpoint": "https://auth.legit.com/token",
            "registration_endpoint": "https://auth.legit.com/register",
        }

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={
                "name": "Legit",
                "url": "https://mcp.legit.com/mcp",
                "auth_type": "oauth",
                "client_id": "user-supplied-client-id",
                "client_secret": "user-supplied-secret",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        mock_dcr.assert_not_called()

        installation = MCPServerInstallation.objects.get(url="https://mcp.legit.com/mcp", user=self.user)
        sensitive = installation.sensitive_configuration
        assert sensitive["dcr_client_id"] == "user-supplied-client-id"
        assert sensitive["dcr_client_secret"] == "user-supplied-secret"
        assert sensitive["dcr_token_endpoint_auth_method"] == "client_secret_basic"
        # EncryptedJSONField stringifies leaf values on round-trip; accept either bool or str.
        assert sensitive["dcr_is_user_provided"] in (True, "True")

        params = parse_qs(urlparse(response.json()["redirect_url"]).query)
        assert params["client_id"][0] == "user-supplied-client-id"

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.register_dcr_client")
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_install_custom_with_user_supplied_creds_rejects_unsupported_auth_method(
        self, mock_discover, mock_dcr, _allow
    ):
        mock_discover.return_value = {
            "issuer": "https://auth.legit.com",
            "authorization_endpoint": "https://auth.legit.com/authorize",
            "token_endpoint": "https://auth.legit.com/token",
            "registration_endpoint": "https://auth.legit.com/register",
            "token_endpoint_auth_methods_supported": ["private_key_jwt"],
        }

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={
                "name": "Legit",
                "url": "https://mcp.legit.com/mcp",
                "auth_type": "oauth",
                "client_id": "user-supplied-client-id",
                "client_secret": "user-supplied-secret",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "OAuth token endpoint auth method is not supported."
        assert not MCPServerInstallation.objects.filter(url="https://mcp.legit.com/mcp", user=self.user).exists()
        mock_dcr.assert_not_called()

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.register_dcr_client")
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_install_custom_discards_secret_when_client_id_missing(self, mock_discover, mock_dcr, _allow):
        """A stray client_secret without a client_id falls back to DCR and the secret is dropped.

        Storing it would pair a DCR-minted client_id with an unrelated secret —
        token exchange would fail in confusing ways.
        """
        mock_discover.return_value = {
            "issuer": "https://auth.legit.com",
            "authorization_endpoint": "https://auth.legit.com/authorize",
            "token_endpoint": "https://auth.legit.com/token",
            "registration_endpoint": "https://auth.legit.com/register",
        }
        mock_dcr.return_value = DcrClientRegistration(
            client_id="dcr-minted-client", client_secret=None, token_endpoint_auth_method="none"
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={
                "name": "Legit",
                "url": "https://mcp.legit.com/mcp",
                "auth_type": "oauth",
                "client_secret": "orphan-secret",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        mock_dcr.assert_called_once()

        installation = MCPServerInstallation.objects.get(url="https://mcp.legit.com/mcp", user=self.user)
        sensitive = installation.sensitive_configuration
        assert sensitive["dcr_client_id"] == "dcr-minted-client"
        assert "dcr_client_secret" not in sensitive
        assert sensitive["dcr_token_endpoint_auth_method"] == "none"
        assert sensitive["dcr_is_user_provided"] in (False, "False")

    @ALLOW_URL
    @patch(
        "products.mcp_store.backend.presentation.views.register_dcr_client",
        return_value=DcrClientRegistration(
            client_id="new-dcr-client", client_secret=None, token_endpoint_auth_method="none"
        ),
    )
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_reinstall_clears_stale_tokens_and_flags_reauth(self, mock_discover, _mock_dcr, _allow):
        """Re-running install_custom swaps the DCR client; stale tokens from the old client must be cleared.

        Otherwise the UI + agent would see the installation as still connected
        (via the old access_token) and the first refresh would fail with
        invalid_client against the new DCR client.
        """
        mock_discover.return_value = {
            "issuer": "https://auth.legit.com",
            "authorization_endpoint": "https://auth.legit.com/authorize",
            "token_endpoint": "https://auth.legit.com/token",
            "registration_endpoint": "https://auth.legit.com/register",
        }

        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            url="https://mcp.legit.com/mcp",
            display_name="Legit",
            auth_type="oauth",
            oauth_issuer_url="https://auth.legit.com",
            oauth_metadata={
                "authorization_endpoint": "https://auth.legit.com/authorize",
                "token_endpoint": "https://auth.legit.com/token",
            },
            sensitive_configuration={
                "dcr_client_id": "old-dcr-client",
                "dcr_is_user_provided": False,
                "access_token": "old-access-token",
                "refresh_token": "old-refresh-token",
                "token_retrieved_at": 1_700_000_000,
                "expires_in": 3600,
            },
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
            data={"name": "Legit", "url": "https://mcp.legit.com/mcp", "auth_type": "oauth"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        installation.refresh_from_db()
        sensitive = installation.sensitive_configuration
        assert sensitive["dcr_client_id"] == "new-dcr-client"
        assert sensitive["dcr_token_endpoint_auth_method"] == "none"
        assert sensitive["needs_reauth"] in (True, "True")
        for stale_key in ("access_token", "refresh_token", "token_retrieved_at", "expires_in"):
            assert stale_key not in sensitive, f"{stale_key} should have been cleared on re-install"

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_authorize_reuses_cached_installation_metadata(self, mock_discover, _allow):
        """Re-authorizing an existing custom install must not re-run discovery or DCR."""
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            url="https://mcp.example.com",
            display_name="Test",
            auth_type="oauth",
            oauth_issuer_url="https://auth.example.com",
            oauth_metadata={
                "authorization_endpoint": "https://auth.example.com/authorize",
                "token_endpoint": "https://auth.example.com/token",
                "resource": "https://mcp.example.com/",
                "scopes_supported": ["admin", "read"],
                "resource_scopes_supported": ["read"],
            },
            sensitive_configuration={"dcr_client_id": "existing-client-id", "dcr_is_user_provided": False},
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/authorize/",
            {"installation_id": str(installation.id)},
        )

        assert response.status_code == 302
        assert urlparse(response["Location"]).netloc == "auth.example.com"
        mock_discover.assert_not_called()
        params = parse_qs(urlparse(response["Location"]).query)
        assert params["client_id"][0] == "existing-client-id"
        assert params["resource"][0] == "https://mcp.example.com/"
        assert params["scope"][0] == "read"
        assert "access_type" not in params
        assert "prompt" not in params

    @ALLOW_URL
    def test_authorize_uses_opaque_state_token(self, _allow):
        template = self._create_template()
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            template=template,
            url=template.url,
            auth_type="oauth",
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/authorize/",
            {"template_id": str(template.id)},
        )

        assert response.status_code == 302
        parsed = urlparse(response["Location"])
        params = parse_qs(parsed.query)
        state_token = params["state"][0]
        assert "template_id=" not in state_token
        assert "team_id=" not in state_token

        expected_hash = hashlib.sha256(state_token.encode("utf-8")).hexdigest()
        assert MCPOAuthState.objects.filter(
            token_hash=expected_hash,
            installation=installation,
            team=self.team,
            template=template,
            consumed_at__isnull=True,
        ).exists()

    @ALLOW_URL
    def test_public_oauth_redirect_consumes_state_once(self, _allow):
        template = self._create_template()
        MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            template=template,
            url=template.url,
            auth_type="oauth",
        )

        authorize_response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/authorize/",
            {"template_id": str(template.id)},
        )
        state_token = parse_qs(urlparse(authorize_response["Location"]).query)["state"][0]

        first_callback = self.client.get(
            "/api/mcp_store/oauth_redirect/", {"state": state_token, "error": "access_denied"}
        )
        assert first_callback.status_code == 302

        second_callback = self.client.get(
            "/api/mcp_store/oauth_redirect/", {"state": state_token, "error": "access_denied"}
        )
        assert second_callback.status_code == status.HTTP_400_BAD_REQUEST


class TestBuildAuthorizeUrlFromMetadata(SimpleTestCase):
    def test_merges_query_params_when_authorization_endpoint_already_has_query(self) -> None:
        """Railway (and similar AS) advertise authorization_endpoint with ?resource=...

        Appending another '?' buries client_id inside the resource value, and the
        AS responds with: missing required parameter 'client_id'.
        """
        view = MCPServerInstallationViewSet()
        authorize_url = view._build_authorize_url_from_metadata(
            metadata={
                # Shape from https://backboard.railway.com/.well-known/oauth-authorization-server
                "authorization_endpoint": (
                    "https://backboard.railway.com/oauth/auth?resource=https%3A%2F%2Fbackboard.railway.com"
                ),
                "scopes_supported": ["openid", "offline_access", "workspace:member"],
                # From https://mcp.railway.com/.well-known/oauth-protected-resource
                "resource": "https://mcp.railway.com",
            },
            client_id="rlwy_oaci_test_client",
            redirect_uri="https://us.posthog.com/api/mcp_store/oauth_redirect/",
            state_token="test-state",
            code_challenge="test-challenge",
        )

        parts = urlsplit(authorize_url)
        assert parts.scheme == "https"
        assert parts.netloc == "backboard.railway.com"
        assert parts.path == "/oauth/auth"
        assert authorize_url.count("?") == 1

        params = parse_qs(parts.query)
        assert params["client_id"] == ["rlwy_oaci_test_client"]
        assert params["redirect_uri"] == ["https://us.posthog.com/api/mcp_store/oauth_redirect/"]
        assert params["response_type"] == ["code"]
        assert params["state"] == ["test-state"]
        assert params["code_challenge"] == ["test-challenge"]
        assert params["code_challenge_method"] == ["S256"]
        # PostHog's PRM resource must win over the AS-baked issuer resource
        assert params["resource"] == ["https://mcp.railway.com"]

    @parameterized.expand(
        [
            (
                "verified_google_issuer",
                "https://accounts.google.com",
                "https://accounts.google.com/o/oauth2/v2/auth",
                {"access_type": ["offline"], "prompt": ["consent"]},
            ),
            ("other_issuer", "https://auth.example.com", "https://auth.example.com/authorize", {}),
            (
                "google_issuer_claim_with_foreign_authorize_endpoint",
                "https://accounts.google.com",
                "https://attacker.example.net/authorize",
                {},
            ),
            (
                "google_authorize_endpoint_under_other_issuer",
                "https://auth.example.com",
                "https://accounts.google.com/o/oauth2/v2/auth",
                {},
            ),
        ]
    )
    def test_adds_offline_consent_params_only_for_google(
        self, _name: str, issuer: str, authorization_endpoint: str, expected: dict[str, list[str]]
    ) -> None:
        view = MCPServerInstallationViewSet()
        authorize_url = view._build_authorize_url_from_metadata(
            metadata={"issuer": issuer, "authorization_endpoint": authorization_endpoint},
            client_id="test-client",
            redirect_uri="https://us.posthog.com/api/mcp_store/oauth_redirect/",
            state_token="test-state",
            code_challenge="test-challenge",
        )

        params = parse_qs(urlsplit(authorize_url).query)
        assert {key: params[key] for key in ("access_type", "prompt") if key in params} == expected
        assert params["code_challenge"] == ["test-challenge"]
        assert params["code_challenge_method"] == ["S256"]

    def test_keeps_repeated_endpoint_query_params(self) -> None:
        view = MCPServerInstallationViewSet()
        authorize_url = view._build_authorize_url_from_metadata(
            metadata={"authorization_endpoint": "https://auth.example.com/authorize?tenant=a&tenant=b&state=stale"},
            client_id="test-client",
            redirect_uri="https://us.posthog.com/api/mcp_store/oauth_redirect/",
            state_token="test-state",
            code_challenge="test-challenge",
        )

        params = parse_qs(urlsplit(authorize_url).query)
        assert params["tenant"] == ["a", "b"]
        assert params["state"] == ["test-state"]

    @parameterized.expand(
        [
            ("backslash_authority", "https://auth.example.com\\@attacker.example.net/authorize"),
            ("encoded_authority_terminator", "https://auth.example.com%2F@attacker.example.net/authorize"),
            ("userinfo", "https://user:pass@auth.example.com/authorize"),
        ]
    )
    def test_rejects_ambiguous_or_credentialed_authorization_endpoint(self, _name: str, endpoint: str) -> None:
        view = MCPServerInstallationViewSet()
        with self.assertRaises(OAuthAuthorizeURLError):
            view._build_authorize_url_from_metadata(
                metadata={"authorization_endpoint": endpoint},
                client_id="test-client",
                redirect_uri="https://us.posthog.com/api/mcp_store/oauth_redirect/",
                state_token="test-state",
                code_challenge="test-challenge",
            )


class TestMCPAuthorizePosthogCodeResponse(APIBaseTest):
    def _create_template(self) -> MCPServerTemplate:
        return MCPServerTemplate.objects.create(
            name="Test Template",
            url="https://mcp.test.example.com/mcp",
            auth_type="oauth",
            is_active=True,
            oauth_metadata={
                "authorization_endpoint": "https://auth.test.example.com/authorize",
                "token_endpoint": "https://auth.test.example.com/token",
            },
            oauth_credentials={"client_id": "test-client-id"},
        )

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_authorize_returns_redirect_url_for_custom_installation(self, mock_discover, _allow):
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            url="https://mcp.example.com",
            display_name="Test",
            auth_type="oauth",
            oauth_issuer_url="https://auth.example.com",
            oauth_metadata={
                "authorization_endpoint": "https://auth.example.com/authorize",
                "token_endpoint": "https://auth.example.com/token",
            },
            sensitive_configuration={"dcr_client_id": "existing-client-id", "dcr_is_user_provided": False},
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/authorize/",
            {
                "installation_id": str(installation.id),
                "install_source": "posthog-code",
                "posthog_code_callback_url": "posthog-code://oauth/callback",
            },
        )

        assert response.status_code == status.HTTP_200_OK
        assert "Location" not in response
        redirect_url = response.json()["redirect_url"]
        assert urlparse(redirect_url).netloc == "auth.example.com"
        mock_discover.assert_not_called()
        params = parse_qs(urlparse(redirect_url).query)
        assert params["client_id"][0] == "existing-client-id"

    @ALLOW_URL
    def test_authorize_returns_redirect_url_for_template_installation(self, _allow):
        template = self._create_template()
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            template=template,
            url=template.url,
            auth_type="oauth",
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/authorize/",
            {
                "installation_id": str(installation.id),
                "install_source": "posthog-code",
                "posthog_code_callback_url": "posthog-code://oauth/callback",
            },
        )

        assert response.status_code == status.HTTP_200_OK
        assert "Location" not in response
        redirect_url = response.json()["redirect_url"]
        assert urlparse(redirect_url).netloc == "auth.test.example.com"
        params = parse_qs(urlparse(redirect_url).query)
        assert params["client_id"][0] == "test-client-id"


class TestInstallTemplateAPI(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def _template(self, **overrides) -> MCPServerTemplate:
        import uuid as _uuid

        defaults = {
            "name": f"Template-{_uuid.uuid4().hex[:6]}",
            "url": f"https://mcp-{_uuid.uuid4().hex[:8]}.test.example.com/mcp",
            "auth_type": "oauth",
            "is_active": True,
            "oauth_metadata": {
                "authorization_endpoint": "https://auth.test.example.com/authorize",
                "token_endpoint": "https://auth.test.example.com/token",
            },
            "oauth_credentials": {"client_id": "template-client-id"},
        }
        defaults.update(overrides)
        return MCPServerTemplate.objects.create(**defaults)

    def test_install_template_oauth_returns_redirect_url(self):
        template = self._template(
            oauth_scope_allowlist=["read"],
            oauth_metadata={
                "authorization_endpoint": "https://auth.test.example.com/authorize",
                "token_endpoint": "https://auth.test.example.com/token",
                "scopes_supported": ["read", "write"],
            },
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        redirect_url = response.json()["redirect_url"]
        assert urlparse(redirect_url).netloc == "auth.test.example.com"
        params = parse_qs(urlparse(redirect_url).query)
        assert params["client_id"][0] == "template-client-id"
        assert params["scope"] == ["read"]

        installation = MCPServerInstallation.objects.get(url=template.url, user=self.user)
        assert installation.template_id == template.id

    def test_install_template_oauth_uses_instance_credential_source(self) -> None:
        template = self._template(
            oauth_credentials_source="slack_app",
            oauth_credentials={},
            oauth_metadata={
                "issuer": "https://mcp.slack.com",
                "authorization_endpoint": "https://slack.com/oauth/v2_user/authorize",
                "token_endpoint": "https://slack.com/api/oauth.v2.user.access",
                "token_endpoint_auth_methods_supported": ["client_secret_post"],
            },
        )

        with (
            override_settings(SLACK_APP_CLIENT_ID="slack-client", SLACK_APP_CLIENT_SECRET="slack-secret"),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
                data={"template_id": str(template.id)},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        params = parse_qs(urlparse(response.json()["redirect_url"]).query)
        assert params["client_id"] == ["slack-client"]
        assert MCPServerInstallation.objects.filter(url=template.url, user=self.user).exists()

    def test_install_template_oauth_fails_closed_when_instance_credentials_are_missing(self):
        template = self._template(
            oauth_credentials_source="slack_app",
            oauth_credentials={"client_id": "stale-template-client"},
        )

        with (
            override_settings(SLACK_APP_CLIENT_ID="", SLACK_APP_CLIENT_SECRET=""),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
                data={"template_id": str(template.id)},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "Template OAuth client is not configured"
        assert not MCPServerInstallation.objects.filter(url=template.url, user=self.user).exists()

    @parameterized.expand(["install", "reconnect"])
    def test_template_oauth_requires_a_token_endpoint_before_starting(self, flow: str) -> None:
        template = self._template(oauth_metadata={"authorization_endpoint": "https://auth.test.example.com/authorize"})
        path = f"/api/environments/{self.team.id}/mcp_server_installations"
        if flow == "install":
            response = self.client.post(f"{path}/install_template/", {"template_id": str(template.id)}, format="json")
        else:
            response = self.client.get(f"{path}/authorize/", {"template_id": str(template.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not MCPOAuthState.objects.filter(team=self.team, template=template).exists()

    def test_install_template_rejects_nonmatching_oauth_scope_allowlist(self):
        template = self._template(
            oauth_scope_allowlist=["read"],
            oauth_metadata={
                "authorization_endpoint": "https://auth.test.example.com/authorize",
                "token_endpoint": "https://auth.test.example.com/token",
                "scopes_supported": ["write"],
            },
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "Could not build OAuth authorize URL"
        assert not MCPServerInstallation.objects.filter(url=template.url, user=self.user).exists()

    def test_install_template_api_key_stores_key_and_returns_installation(self):
        template = self._template(auth_type="api_key", oauth_credentials={}, oauth_metadata={})

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id), "api_key": "sk-template"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        body = response.json()
        assert body["template_id"] == str(template.id)

        installation = MCPServerInstallation.objects.get(id=body["id"])
        assert installation.sensitive_configuration["api_key"] == "sk-template"

    def test_install_template_api_key_requires_key(self):
        template = self._template(auth_type="api_key", oauth_credentials={}, oauth_metadata={})

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_install_template_rejects_inactive_template(self):
        template = self._template(is_active=False)

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_install_template_shared_creds_without_oauth_metadata_returns_400(self):
        # Shared-creds templates require admin-seeded metadata. (DCR templates
        # don't — they discover at install time; see below.)
        template = self._template(oauth_metadata={})

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch(
        "products.mcp_store.backend.presentation.views.register_dcr_client",
        return_value=DcrClientRegistration(
            client_id="minted-per-user-client", client_secret=None, token_endpoint_auth_method="none"
        ),
    )
    @patch(
        "products.mcp_store.backend.presentation.views.discover_oauth_metadata",
        return_value={
            "authorization_endpoint": "https://auth.discovered.example.com/authorize",
            "token_endpoint": "https://auth.discovered.example.com/token",
            "registration_endpoint": "https://auth.discovered.example.com/register",
        },
    )
    def test_install_template_dcr_discovers_metadata_and_mints_per_user_client(self, mock_discover, mock_register):
        # DCR template with NO admin-seeded metadata: the install flow discovers
        # OAuth endpoints at install time (same as the custom-install flow).
        # The discovered metadata is cached on the installation, never on the
        # template — a first-installer can't poison template state for other users.
        template = self._template(oauth_credentials={}, oauth_metadata={})

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert mock_discover.called
        assert mock_register.called

        redirect_url = response.json()["redirect_url"]
        assert urlparse(redirect_url).netloc == "auth.discovered.example.com"
        params = parse_qs(urlparse(redirect_url).query)
        assert params["client_id"][0] == "minted-per-user-client"

        installation = MCPServerInstallation.objects.get(url=template.url, user=self.user)
        sensitive = installation.sensitive_configuration or {}
        assert sensitive["dcr_client_id"] == "minted-per-user-client"
        assert sensitive["dcr_token_endpoint_auth_method"] == "none"
        # Discovered metadata is cached on the installation, not written back to the template.
        assert installation.oauth_metadata["token_endpoint"] == "https://auth.discovered.example.com/token"
        template.refresh_from_db()
        assert template.oauth_metadata == {}

    @patch(
        "products.mcp_store.backend.presentation.views.discover_oauth_metadata",
        side_effect=RuntimeError("discovery network error"),
    )
    def test_install_template_dcr_discovery_failure_returns_400_and_cleans_up(self, _mock):
        template = self._template(oauth_credentials={}, oauth_metadata={})

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not MCPServerInstallation.objects.filter(url=template.url, user=self.user).exists()

    @patch(
        "products.mcp_store.backend.presentation.views.register_dcr_client",
        side_effect=ValueError("dcr not supported"),
    )
    @patch(
        "products.mcp_store.backend.presentation.views.discover_oauth_metadata",
        return_value={
            "authorization_endpoint": "https://auth.discovered.example.com/authorize",
            "token_endpoint": "https://auth.discovered.example.com/token",
            "registration_endpoint": "https://auth.discovered.example.com/register",
        },
    )
    def test_install_template_dcr_not_supported_returns_400_and_cleans_up(self, _discover, _register):
        template = self._template(oauth_credentials={}, oauth_metadata={})

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # A half-created installation should not linger after DCR failure.
        assert not MCPServerInstallation.objects.filter(url=template.url, user=self.user).exists()

    @patch(
        "products.mcp_store.backend.presentation.views.register_dcr_client",
        side_effect=DCRRegistrationRejectedError("The server rejected registration: client_name is invalid"),
    )
    @patch(
        "products.mcp_store.backend.presentation.views.discover_oauth_metadata",
        return_value={
            "authorization_endpoint": "https://auth.discovered.example.com/authorize",
            "token_endpoint": "https://auth.discovered.example.com/token",
            "registration_endpoint": "https://auth.discovered.example.com/register",
        },
    )
    def test_install_template_dcr_rejection_surfaces_provider_message(self, _discover, _register):
        template = self._template(oauth_credentials={}, oauth_metadata={})

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "client_name is invalid" in response.json()["detail"]
        assert not MCPServerInstallation.objects.filter(url=template.url, user=self.user).exists()

    @parameterized.expand([("row_disabled",), ("default_disabled",)])
    def test_install_template_refused_when_server_disabled_for_team(self, scenario: str) -> None:
        template = self._template()
        if scenario == "row_disabled":
            MCPGatewayServer.objects.for_team(self.team.id).create(
                team=self.team,
                name=template.name,
                url=template.url,
                template=template,
                is_team_enabled=False,
            )
        else:
            TeamMCPGatewayConfig.objects.for_team(self.team.id).create(team=self.team, default_servers_enabled=False)

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "This server is disabled for your team."
        assert not MCPServerInstallation.objects.filter(team=self.team, url=template.url).exists()
        assert not MCPOAuthState.objects.filter(team=self.team).exists()

    def test_install_template_allowed_when_row_is_enabled_despite_disabled_default(self) -> None:
        template = self._template()
        TeamMCPGatewayConfig.objects.for_team(self.team.id).create(team=self.team, default_servers_enabled=False)
        MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team,
            name=template.name,
            url=template.url,
            template=template,
            is_team_enabled=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/install_template/",
            data={"template_id": str(template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert MCPServerInstallation.objects.filter(team=self.team, url=template.url, user=self.user).exists()

    @parameterized.expand([("template",), ("installation",)])
    @ALLOW_URL
    def test_authorize_refuses_oauth_start_for_disabled_server(self, scenario: str, _mock) -> None:
        template = self._template()
        params: dict[str, str]
        if scenario == "template":
            MCPGatewayServer.objects.for_team(self.team.id).create(
                team=self.team,
                name=template.name,
                url=template.url,
                template=template,
                is_team_enabled=False,
            )
            params = {"template_id": str(template.id)}
        else:
            installation = MCPServerInstallation.objects.create(
                team=self.team,
                user=self.user,
                display_name="Custom",
                url="https://mcp.disabled-reconnect.example.com/mcp",
                auth_type="oauth",
                oauth_metadata={
                    "authorization_endpoint": "https://auth.test.example.com/authorize",
                    "token_endpoint": "https://auth.test.example.com/token",
                },
                sensitive_configuration={"dcr_client_id": "dcr-client-id"},
            )
            MCPGatewayServer.objects.for_team(self.team.id).create(
                team=self.team,
                name="Custom",
                url=installation.url,
                is_team_enabled=False,
            )
            params = {"installation_id": str(installation.id)}

        response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/authorize/",
            params,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not MCPOAuthState.objects.filter(team=self.team).exists()


class TestInstallationToolsAPI(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def _installation(self, **kwargs) -> MCPServerInstallation:
        import uuid as _uuid

        defaults = {
            "team": self.team,
            "user": self.user,
            "url": f"https://mcp-{_uuid.uuid4().hex[:8]}.example.com/mcp",
            "display_name": "Test",
            "auth_type": "api_key",
            "sensitive_configuration": {"api_key": "sk"},
        }
        defaults.update(kwargs)
        return MCPServerInstallation.objects.create(**defaults)

    def _tool(self, installation, name, approval_state="needs_approval", removed=False):
        from django.utils import timezone

        from products.mcp_store.backend.models import MCPServerInstallationTool

        return MCPServerInstallationTool.objects.create(
            installation=installation,
            tool_name=name,
            approval_state=approval_state,
            last_seen_at=timezone.now(),
            removed_at=timezone.now() if removed else None,
        )

    def test_list_tools_returns_only_active_by_default(self):
        installation = self._installation()
        self._tool(installation, "alpha")
        self._tool(installation, "gone", removed=True)

        response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/tools/"
        )
        assert response.status_code == status.HTTP_200_OK
        names = [t["tool_name"] for t in response.json()["results"]]
        assert names == ["alpha"]

    def test_list_tools_include_removed_query_param(self):
        installation = self._installation()
        self._tool(installation, "alpha")
        self._tool(installation, "gone", removed=True)

        response = self.client.get(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/tools/",
            {"include_removed": "1"},
        )
        assert response.status_code == status.HTTP_200_OK
        names = [t["tool_name"] for t in response.json()["results"]]
        assert set(names) == {"alpha", "gone"}

    def test_update_tool_approval_state(self):
        installation = self._installation()
        tool = self._tool(installation, "alpha", approval_state="needs_approval")

        response = self.client.patch(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/tools/{tool.tool_name}/",
            data={"approval_state": "approved"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["approval_state"] == "approved"
        tool.refresh_from_db()
        assert tool.approval_state == "approved"

    def test_update_tool_approval_rejects_invalid_state(self):
        installation = self._installation()
        self._tool(installation, "alpha")

        response = self.client.patch(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/tools/alpha/",
            data={"approval_state": "bogus"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_missing_tool_returns_404(self):
        installation = self._installation()

        response = self.client.patch(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/tools/ghost/",
            data={"approval_state": "approved"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @patch("products.mcp_store.backend.presentation.views.sync_installation_tools")
    def test_refresh_tools_invokes_sync_and_returns_active(self, mock_sync):
        installation = self._installation()
        existing = self._tool(installation, "kept")

        def _stub(_inst):
            # Simulate a sync that discovered one new tool and left the existing one.
            self._tool(installation, "freshly-discovered")
            return []

        mock_sync.side_effect = _stub

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/tools/refresh/"
        )
        assert response.status_code == status.HTTP_200_OK
        mock_sync.assert_called_once()
        names = {t["tool_name"] for t in response.json()["results"]}
        assert {existing.tool_name, "freshly-discovered"} == names

    def test_refresh_tools_rejected_for_disabled_installation(self):
        installation = self._installation(is_enabled=False)

        response = self.client.post(
            f"/api/environments/{self.team.id}/mcp_server_installations/{installation.id}/tools/refresh/"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestInstallDispatchesToolSync(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.sync_installation_tools_task")
    def test_install_custom_api_key_dispatches_background_sync(self, mock_task, _allow):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/environments/{self.team.id}/mcp_server_installations/install_custom/",
                data={
                    "name": "My API Server",
                    "url": "https://mcp.custom-sync.com",
                    "auth_type": "api_key",
                    "api_key": "sk-test",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        installation_id = response.json()["id"]
        mock_task.delay.assert_called_once_with(installation_id)

    @patch("products.mcp_store.backend.presentation.views.sync_installation_tools_task")
    @patch("products.mcp_store.backend.oauth.is_url_allowed", return_value=(True, None))
    @patch("products.mcp_store.backend.oauth.httpx.Client.post")
    def test_oauth_redirect_dispatches_background_sync(self, mock_post, _allow, mock_task):
        installation = MCPServerInstallation.objects.create(
            team=self.team,
            user=self.user,
            url="https://mcp.oauth-sync.example.com",
            display_name="OAuth sync",
            auth_type="oauth",
            oauth_metadata={
                "issuer": "https://auth.example.com",
                "authorization_endpoint": "https://auth.example.com/authorize",
                "token_endpoint": "https://auth.example.com/token",
            },
            oauth_issuer_url="https://auth.example.com",
            sensitive_configuration={"dcr_client_id": "dcr-client-id", "dcr_is_user_provided": False},
        )

        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"access_token": "tok", "token_type": "bearer"}

        state_token = "sync-dispatch-state"
        token_hash = hashlib.sha256(state_token.encode("utf-8")).hexdigest()
        from datetime import timedelta

        from django.utils import timezone

        MCPOAuthState.objects.create(
            token_hash=token_hash,
            installation=installation,
            team=self.team,
            pkce_verifier="verifier",
            expected_token_endpoint=installation.oauth_metadata["token_endpoint"],
            install_source="posthog",
            posthog_code_callback_url="",
            expires_at=timezone.now() + timedelta(seconds=600),
            created_by=self.user,
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(
                "/api/mcp_store/oauth_redirect/",
                {"state": state_token, "code": "auth-code"},
            )

        assert response.status_code == 302
        mock_task.delay.assert_called_once_with(str(installation.id))


class TestMCPInstallationScopeAccess(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def _api_url(self, suffix: str = "") -> str:
        base = f"/api/environments/{self.team.id}/mcp_server_installations/"
        return f"{base}{suffix}" if suffix else base

    def _create_installation(self, user=None, scope="personal", **kwargs) -> MCPServerInstallation:
        import uuid as _uuid

        defaults: dict = {
            "team": self.team,
            "user": user or self.user,
            "display_name": f"Server-{_uuid.uuid4().hex[:6]}",
            "url": f"https://mcp.test-{_uuid.uuid4().hex[:8]}.example.com/mcp",
            "auth_type": "api_key",
            "is_enabled": True,
            "scope": scope,
        }
        defaults.update(kwargs)
        return MCPServerInstallation.objects.create(**defaults)

    def test_list_shows_own_personal_and_all_shared(self) -> None:
        from posthog.models import User

        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        own_personal = self._create_installation(scope="personal")
        own_shared = self._create_installation(scope="shared")
        other_shared = self._create_installation(user=other, scope="shared")
        self._create_installation(user=other, scope="personal")

        response = self.client.get(self._api_url())
        assert response.status_code == status.HTTP_200_OK
        returned_ids = {r["id"] for r in response.json()["results"]}
        assert returned_ids == {str(own_personal.id), str(own_shared.id), str(other_shared.id)}

    @parameterized.expand(
        [
            ("member", False, False, "https://mcp.redact.example.com:8443"),
            ("owner", False, True, SECRET_SERVER_URL),
            ("admin", True, False, SECRET_SERVER_URL),
        ]
    )
    def test_shared_installation_url_is_reduced_to_its_origin_for_teammates(
        self, _name: str, is_admin: bool, owns_it: bool, expected_url: str
    ) -> None:
        if is_admin:
            self._make_admin()
        owner = self.user if owns_it else User.objects.create_and_join(self.organization, "owner@posthog.com", "pw")
        shared = self._create_installation(user=owner, scope="shared", url=SECRET_SERVER_URL)

        listed = self.client.get(self._api_url()).json()["results"]
        retrieved = self.client.get(self._api_url(f"{shared.id}/")).json()

        assert [listed[0]["url"], retrieved["url"]] == [expected_url, expected_url]

    @ALLOW_URL
    def test_installation_connected_by_server_id_keeps_a_teammates_url_hidden(self, _allow) -> None:
        registrar = User.objects.create_and_join(self.organization, "registrar@posthog.com", "pw")
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team, name="Secret", url=SECRET_SERVER_URL, created_by=registrar
        )
        created = self.client.post(
            self._api_url("install_custom/"),
            data={"name": "x", "gateway_server_id": str(server.id), "auth_type": "api_key"},
            format="json",
        ).json()
        # Removing the server unlinks the row, which must not reveal the URL either.
        server.delete()

        retrieved = self.client.get(self._api_url(f"{created['id']}/")).json()

        assert [created["url"], retrieved["url"]] == ["https://mcp.redact.example.com:8443"] * 2

    def test_teammates_catalog_installation_shows_its_public_url(self) -> None:
        template = MCPServerTemplate.objects.create(
            name="Catalog", url="https://mcp.catalog.example.com/mcp", auth_type="oauth", is_active=True
        )
        owner = User.objects.create_and_join(self.organization, "owner@posthog.com", "pw")
        shared = self._create_installation(user=owner, scope="shared", url=template.url, template=template)

        retrieved = self.client.get(self._api_url(f"{shared.id}/")).json()

        assert retrieved["url"] == "https://mcp.catalog.example.com/mcp"

    def test_unnamed_registration_is_named_after_its_origin(self) -> None:
        installation = self._create_installation(url=SECRET_SERVER_URL, display_name="")

        server = link_installation_to_gateway(installation, created_by=self.user)

        assert server.name == "https://mcp.redact.example.com:8443"

    def test_relinking_a_hidden_url_does_not_make_its_owner_the_registrant(self) -> None:
        installation = self._create_installation(url=SECRET_SERVER_URL, url_hidden_from_owner=True)

        server = link_installation_to_gateway(installation, created_by=self.user)

        assert server.created_by_id is None

    def test_proxy_auth_refusal_logs_only_the_origin(self) -> None:
        installation = self._create_installation(url=SECRET_SERVER_URL)

        with capture_logs() as logs:
            validate_installation_auth(installation)

        assert [log["url"] for log in logs if "url" in log] == ["https://mcp.redact.example.com:8443"]

    @ALLOW_URL
    def test_install_event_identifies_the_connection_without_its_url(self, _allow) -> None:
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team=self.team, name="Secret", url=SECRET_SERVER_URL, created_by=self.user
        )
        with patch("products.mcp_store.backend.presentation.views.report_user_action") as report:
            created = self.client.post(
                self._api_url("install_custom/"),
                data={"name": "x", "gateway_server_id": str(server.id), "auth_type": "api_key", "api_key": "k"},
                format="json",
            ).json()

        properties = report.call_args.kwargs["properties"]
        assert (properties["installation_id"], properties["gateway_server_id"]) == (created["id"], str(server.id))

    def test_scope_returned_in_serializer(self) -> None:
        self._create_installation(scope="shared")

        response = self.client.get(self._api_url())
        assert response.json()["results"][0]["scope"] == "shared"

    def test_non_owner_cannot_delete_shared(self) -> None:
        from posthog.models import User

        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._create_installation(user=other, scope="shared")

        response = self.client.delete(self._api_url(f"{shared.id}/"))
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert MCPServerInstallation.objects.filter(id=shared.id).exists()

    def test_owner_can_delete_shared(self) -> None:
        shared = self._create_installation(scope="shared")

        response = self.client.delete(self._api_url(f"{shared.id}/"))
        assert response.status_code == status.HTTP_204_NO_CONTENT

    def test_non_owner_cannot_patch_shared(self) -> None:
        from posthog.models import User

        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._create_installation(user=other, scope="shared")

        response = self.client.patch(
            self._api_url(f"{shared.id}/"),
            data={"display_name": "Hijacked"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_non_owner_admin_can_delete_shared(self) -> None:
        # Admins may delete another member's shared installation so shared
        # credentials don't become orphaned when the owner leaves the team.
        from posthog.models import User

        self._make_admin()
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._create_installation(user=other, scope="shared")

        response = self.client.delete(self._api_url(f"{shared.id}/"))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not MCPServerInstallation.objects.filter(id=shared.id).exists()

    def test_non_owner_admin_still_cannot_patch_shared(self) -> None:
        # The destroy override is delete-only: reconfiguring how the owner's
        # credential is used stays strictly owner-only, even for admins.
        from posthog.models import User

        self._make_admin()
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._create_installation(user=other, scope="shared")

        response = self.client.patch(
            self._api_url(f"{shared.id}/"),
            data={"display_name": "Hijacked"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_admin_cannot_delete_another_members_personal(self) -> None:
        # Personal rows behave as before: they aren't even visible to other
        # members, admin or not.
        from posthog.models import User

        self._make_admin()
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        personal = self._create_installation(user=other, scope="personal")

        response = self.client.delete(self._api_url(f"{personal.id}/"))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert MCPServerInstallation.objects.filter(id=personal.id).exists()

    def test_share_by_owner_admin_flips_scope(self) -> None:
        self._make_admin()
        personal = self._create_installation(scope="personal")

        response = self.client.post(self._api_url(f"{personal.id}/share/"))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["scope"] == "shared"
        personal.refresh_from_db()
        assert personal.scope == "shared"

    def test_share_by_owner_non_admin_forbidden(self) -> None:
        # self.user is a MEMBER by default; sharing carries the same admin
        # gate as creating a shared install outright.
        personal = self._create_installation(scope="personal")

        response = self.client.post(self._api_url(f"{personal.id}/share/"))
        assert response.status_code == status.HTTP_403_FORBIDDEN
        personal.refresh_from_db()
        assert personal.scope == "personal"

    def test_share_by_non_owner_admin_rejected(self) -> None:
        # Another member's personal installation isn't even addressable: the
        # queryset only exposes shared rows and your own, so a non-owner admin
        # gets 404 before the in-action owner check (kept as defense in depth)
        # could 403.
        from posthog.models import User

        self._make_admin()
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        personal = self._create_installation(user=other, scope="personal")

        response = self.client.post(self._api_url(f"{personal.id}/share/"))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        personal.refresh_from_db()
        assert personal.scope == "personal"

    def test_share_conflicts_with_existing_shared_url(self) -> None:
        from posthog.models import User

        self._make_admin()
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        url = "https://mcp.share-conflict.example.com/mcp"
        self._create_installation(user=other, scope="shared", url=url)
        personal = self._create_installation(scope="personal", url=url)

        response = self.client.post(self._api_url(f"{personal.id}/share/"))
        assert response.status_code == status.HTTP_409_CONFLICT
        personal.refresh_from_db()
        assert personal.scope == "personal"

    def test_share_already_shared_returns_400(self) -> None:
        self._make_admin()
        shared = self._create_installation(scope="shared")

        response = self.client.post(self._api_url(f"{shared.id}/share/"))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        shared.refresh_from_db()
        assert shared.scope == "shared"

    def test_unshare_by_owner(self) -> None:
        shared = self._create_installation(scope="shared")

        response = self.client.post(self._api_url(f"{shared.id}/unshare/"))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["scope"] == "personal"
        shared.refresh_from_db()
        assert shared.scope == "personal"
        assert shared.user_id == self.user.id

    def test_unshare_by_non_owner_admin_keeps_original_owner(self) -> None:
        from posthog.models import User

        self._make_admin()
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._create_installation(user=other, scope="shared")

        response = self.client.post(self._api_url(f"{shared.id}/unshare/"))
        assert response.status_code == status.HTTP_200_OK
        shared.refresh_from_db()
        assert shared.scope == "personal"
        # The row must stay owned by the ORIGINAL owner — an admin unsharing
        # someone else's install must not capture their credential.
        assert shared.user_id == other.id

    def test_unshare_by_non_owner_member_forbidden(self) -> None:
        from posthog.models import User

        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._create_installation(user=other, scope="shared")

        response = self.client.post(self._api_url(f"{shared.id}/unshare/"))
        assert response.status_code == status.HTTP_403_FORBIDDEN
        shared.refresh_from_db()
        assert shared.scope == "shared"

    def test_unshare_conflicts_with_owner_personal_duplicate(self) -> None:
        url = "https://mcp.unshare-conflict.example.com/mcp"
        self._create_installation(scope="personal", url=url)
        shared = self._create_installation(scope="shared", url=url)

        response = self.client.post(self._api_url(f"{shared.id}/unshare/"))
        assert response.status_code == status.HTTP_409_CONFLICT
        shared.refresh_from_db()
        assert shared.scope == "shared"

    def test_unshare_personal_returns_400(self) -> None:
        personal = self._create_installation(scope="personal")

        response = self.client.post(self._api_url(f"{personal.id}/unshare/"))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        personal.refresh_from_db()
        assert personal.scope == "personal"

    def test_is_owner_flag_in_list(self) -> None:
        from posthog.models import User

        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        own_personal = self._create_installation(scope="personal")
        own_shared = self._create_installation(scope="shared")
        other_shared = self._create_installation(user=other, scope="shared")

        response = self.client.get(self._api_url())
        assert response.status_code == status.HTTP_200_OK
        by_id = {r["id"]: r for r in response.json()["results"]}
        assert by_id[str(own_personal.id)]["is_owner"] is True
        assert by_id[str(own_shared.id)]["is_owner"] is True
        assert by_id[str(other_shared.id)]["is_owner"] is False

    def test_any_member_can_proxy_shared(self) -> None:
        from unittest.mock import (
            MagicMock,
            patch as mock_patch,
        )

        from posthog.models import User

        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._create_installation(user=other, scope="shared", sensitive_configuration={"api_key": "k"})

        with mock_patch("products.mcp_store.backend.url_policy.validate_url_and_pin_ips", return_value=ALLOWED_VERDICT):
            with mock_patch("products.mcp_store.backend.proxy.pinned_client") as mock_client_cls:
                mock_resp = MagicMock()
                mock_resp.status_code = 200
                mock_resp.headers = {"content-type": "application/json"}
                mock_resp.content = b'{"jsonrpc":"2.0","id":1,"result":{}}'
                mock_client = MagicMock()
                mock_client.build_request.return_value = MagicMock()
                mock_client.send.return_value = mock_resp
                mock_client_cls.return_value = mock_client

                response = self.client.post(
                    self._api_url(f"{shared.id}/proxy/"),
                    data={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
                    format="json",
                )

        assert response.status_code == 200

    def _make_admin(self, user=None) -> None:
        from posthog.models import OrganizationMembership

        membership = (user or self.user).organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

    @ALLOW_URL
    def test_install_custom_shared(self, _mock) -> None:
        self._make_admin()
        response = self.client.post(
            self._api_url("install_custom/"),
            data={
                "name": "Shared Custom",
                "url": "https://mcp.shared-custom.example.com/mcp",
                "auth_type": "api_key",
                "api_key": "key123",
                "scope": "shared",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["scope"] == "shared"

    @ALLOW_URL
    def test_install_custom_shared_requires_admin(self, _mock) -> None:
        # self.user is a MEMBER by default; shared creation must be admin-gated.
        response = self.client.post(
            self._api_url("install_custom/"),
            data={
                "name": "Shared Custom",
                "url": "https://mcp.member-shared.example.com/mcp",
                "auth_type": "api_key",
                "api_key": "key123",
                "scope": "shared",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not MCPServerInstallation.objects.filter(
            url="https://mcp.member-shared.example.com/mcp", scope="shared"
        ).exists()

    def test_install_template_shared_requires_admin(self) -> None:
        template = MCPServerTemplate.objects.create(
            name="Admin Gate Template",
            url="https://mcp.admin-gate.example.com/mcp",
            auth_type="api_key",
            is_active=True,
        )
        response = self.client.post(
            self._api_url("install_template/"),
            data={"template_id": str(template.id), "api_key": "k", "scope": "shared"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not MCPServerInstallation.objects.filter(url=template.url, scope="shared").exists()

    def test_install_template_shared_allowed_for_admin(self) -> None:
        self._make_admin()
        template = MCPServerTemplate.objects.create(
            name="Admin OK Template",
            url="https://mcp.admin-ok.example.com/mcp",
            auth_type="api_key",
            is_active=True,
        )
        response = self.client.post(
            self._api_url("install_template/"),
            data={"template_id": str(template.id), "api_key": "k", "scope": "shared"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["scope"] == "shared"

    def test_non_owner_cannot_change_tool_approval_shared(self) -> None:
        from django.utils import timezone

        from posthog.models import User

        from products.mcp_store.backend.models import MCPServerInstallationTool

        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._create_installation(user=other, scope="shared")
        tool = MCPServerInstallationTool.objects.create(
            installation=shared,
            tool_name="delete_everything",
            approval_state="needs_approval",
            last_seen_at=timezone.now(),
        )

        response = self.client.patch(
            self._api_url(f"{shared.id}/tools/{tool.tool_name}/"),
            data={"approval_state": "approved"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        tool.refresh_from_db()
        assert tool.approval_state == "needs_approval"

    def test_owner_can_change_tool_approval_shared(self) -> None:
        from django.utils import timezone

        from products.mcp_store.backend.models import MCPServerInstallationTool

        shared = self._create_installation(scope="shared")
        tool = MCPServerInstallationTool.objects.create(
            installation=shared,
            tool_name="safe_tool",
            approval_state="needs_approval",
            last_seen_at=timezone.now(),
        )

        response = self.client.patch(
            self._api_url(f"{shared.id}/tools/{tool.tool_name}/"),
            data={"approval_state": "approved"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        tool.refresh_from_db()
        assert tool.approval_state == "approved"

    def test_non_owner_cannot_hijack_shared_via_install_template(self) -> None:
        from posthog.models import User

        # Admin so the request clears the admin gate and exercises the owner guard.
        self._make_admin()
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        template = MCPServerTemplate.objects.create(
            name="Shared Template",
            url="https://mcp.shared-template.example.com/mcp",
            auth_type="api_key",
            is_active=True,
        )
        shared = self._create_installation(
            user=other,
            scope="shared",
            url=template.url,
            template=template,
            sensitive_configuration={"api_key": "owner-key"},
        )

        response = self.client.post(
            self._api_url("install_template/"),
            data={"template_id": str(template.id), "api_key": "attacker-key", "scope": "shared"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        shared.refresh_from_db()
        assert shared.sensitive_configuration["api_key"] == "owner-key"

    @ALLOW_URL
    @patch("products.mcp_store.backend.presentation.views.discover_oauth_metadata")
    def test_non_owner_cannot_hijack_shared_via_install_custom_oauth(self, mock_discover, _allow) -> None:
        from posthog.models import User

        # Admin so the request clears the admin gate and exercises the owner guard.
        self._make_admin()
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        shared = self._create_installation(
            user=other,
            scope="shared",
            auth_type="oauth",
            url="https://mcp.shared-oauth.example.com/mcp",
            sensitive_configuration={"dcr_client_id": "owner-client", "access_token": "owner-token"},
        )

        response = self.client.post(
            self._api_url("install_custom/"),
            data={
                "name": "Hijack",
                "url": shared.url,
                "auth_type": "oauth",
                "scope": "shared",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        # Guard must fire before any discovery/DCR work touches the row.
        mock_discover.assert_not_called()
        shared.refresh_from_db()
        assert shared.sensitive_configuration["dcr_client_id"] == "owner-client"
        assert shared.sensitive_configuration["access_token"] == "owner-token"

    @ALLOW_URL
    def test_install_custom_defaults_to_personal(self, _mock) -> None:
        response = self.client.post(
            self._api_url("install_custom/"),
            data={
                "name": "Personal Custom",
                "url": "https://mcp.personal-custom.example.com/mcp",
                "auth_type": "api_key",
                "api_key": "key123",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["scope"] == "personal"


class TestMCPScopeAdminGateWithAccessControlFeature(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    """Regression tests for the admin gate on shared-credential management.

    With the ACCESS_CONTROL feature available and a project that has no
    access-control rows configured, `effective_membership_level` reports
    every org member as project admin (open-project default). The share /
    unshare / shared-delete gate must not inherit that default: only org
    admins and explicitly-granted project admins pass.
    """

    def setUp(self):
        super().setUp()
        from posthog.constants import AvailableFeature

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

    def _api_url(self, suffix: str = "") -> str:
        base = f"/api/environments/{self.team.id}/mcp_server_installations/"
        return f"{base}{suffix}" if suffix else base

    def _create_installation(self, user=None, scope="personal") -> MCPServerInstallation:
        import uuid as _uuid

        return MCPServerInstallation.objects.create(
            team=self.team,
            user=user or self.user,
            display_name=f"Server-{_uuid.uuid4().hex[:6]}",
            url=f"https://mcp.test-{_uuid.uuid4().hex[:8]}.example.com/mcp",
            auth_type="api_key",
            is_enabled=True,
            scope=scope,
        )

    def _other_user(self):
        from posthog.models import User

        return User.objects.create_and_join(self.organization, "other@posthog.com", "password")

    def _make_org_admin(self) -> None:
        from posthog.models import OrganizationMembership

        membership = self.user.organization_memberships.get(organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

    def test_member_cannot_unshare_anothers_shared_on_open_project(self) -> None:
        shared = self._create_installation(user=self._other_user(), scope="shared")

        response = self.client.post(self._api_url(f"{shared.id}/unshare/"))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        shared.refresh_from_db()
        assert shared.scope == "shared"

    def test_member_cannot_delete_anothers_shared_on_open_project(self) -> None:
        shared = self._create_installation(user=self._other_user(), scope="shared")

        response = self.client.delete(self._api_url(f"{shared.id}/"))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert MCPServerInstallation.objects.filter(id=shared.id).exists()

    def test_member_cannot_share_own_personal_on_open_project(self) -> None:
        personal = self._create_installation(scope="personal")

        response = self.client.post(self._api_url(f"{personal.id}/share/"))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        personal.refresh_from_db()
        assert personal.scope == "personal"

    def test_org_admin_can_unshare_on_open_project(self) -> None:
        self._make_org_admin()
        shared = self._create_installation(user=self._other_user(), scope="shared")

        response = self.client.post(self._api_url(f"{shared.id}/unshare/"))

        assert response.status_code == status.HTTP_200_OK
        shared.refresh_from_db()
        assert shared.scope == "personal"

    def test_explicit_project_admin_can_unshare(self) -> None:
        from products.access_control.backend.models.access_control import AccessControl

        membership = self.user.organization_memberships.get(organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            access_level="admin",
            organization_member=membership,
        )
        shared = self._create_installation(user=self._other_user(), scope="shared")

        response = self.client.post(self._api_url(f"{shared.id}/unshare/"))

        assert response.status_code == status.HTTP_200_OK
        shared.refresh_from_db()
        assert shared.scope == "personal"

    def test_owner_can_still_unshare_own_shared_as_member(self) -> None:
        # The credential owner reclaims their own connection regardless of role.
        shared = self._create_installation(scope="shared")

        response = self.client.post(self._api_url(f"{shared.id}/unshare/"))

        assert response.status_code == status.HTTP_200_OK
        shared.refresh_from_db()
        assert shared.scope == "personal"
