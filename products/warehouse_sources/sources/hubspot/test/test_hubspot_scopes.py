from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from requests.exceptions import HTTPError

from products.warehouse_sources.sources.hubspot._config import HubspotSourceConfig
from products.warehouse_sources.sources.hubspot.helpers import raise_for_hubspot_status
from products.warehouse_sources.sources.hubspot.scopes import (
    HubspotForbiddenError,
    HubspotMissingScopeError,
    ScopeGatedObject,
    missing_scope_for_endpoint,
    missing_scope_message,
    scope_gated_object_for_url,
)
from products.warehouse_sources.sources.hubspot.settings import (
    AUDIT_LOGS_SCOPE,
    BLOG_POSTS_SCOPE,
    CONVERSATIONS_SCOPE,
    LEADS_SCOPE,
    MARKETING_CAMPAIGNS_SCOPE,
    MARKETING_EVENTS_SCOPE,
    TEAMS_SCOPE,
    USERS_SCOPE,
)
from products.warehouse_sources.sources.hubspot.source import HubspotSource
from products.warehouse_sources.sources.hubspot.test.test_source_routing import _make_inputs
from products.warehouse_sources.sources.sdk import NonReportableError


def _response(status: int) -> MagicMock:
    response = MagicMock()
    response.status_code = status
    response.raise_for_status.side_effect = (
        None if 200 <= status < 300 else HTTPError(f"{status} Client Error", response=response)
    )
    return response


def _integration(config: dict[str, Any]) -> MagicMock:
    integration = MagicMock()
    integration.config = config
    integration.access_token = "access"
    integration.refresh_token = "refresh"
    return integration


class TestMissingScopeForEndpoint:
    @parameterized.expand(
        [
            ("granted", {"scopes": ["tickets", LEADS_SCOPE]}, None),
            ("not_granted", {"scopes": ["tickets", "crm.objects.deals.read"]}, LEADS_SCOPE),
            ("space_separated_string", {"scopes": f"tickets {LEADS_SCOPE}"}, None),
            ("comma_separated_string", {"scopes": "tickets,crm.objects.deals.read"}, LEADS_SCOPE),
            # Connections authorized before we stored scopes say nothing about the grant, so the
            # table must stay available rather than being hidden from a portal that can read it.
            ("field_absent", {"hub_id": 1}, None),
            ("field_empty", {"scopes": []}, None),
        ]
    )
    def test_leads_scope_verdict(self, _name: str, integration_config: dict[str, Any], expected: str | None) -> None:
        assert missing_scope_for_endpoint("leads", integration_config) == expected

    def test_endpoint_without_optional_scope_is_never_gated(self) -> None:
        assert missing_scope_for_endpoint("deals", {"scopes": []}) is None


_GATED_LEADS = ScopeGatedObject(endpoint="leads", scope=LEADS_SCOPE)
_GATED_USERS = ScopeGatedObject(endpoint="users", scope=USERS_SCOPE)
_GATED_TEAMS = ScopeGatedObject(endpoint="teams", scope=TEAMS_SCOPE)


class TestScopeGatedObjectForUrl:
    @parameterized.expand(
        [
            ("properties_v3", "https://api.hubapi.com/crm/v3/properties/leads", _GATED_LEADS),
            ("properties_dated", "https://api.hubapi.com/crm/properties/2026-03/leads", _GATED_LEADS),
            ("objects_dated", "https://api.hubapi.com/crm/objects/2026-03/leads?limit=100", _GATED_LEADS),
            ("search", "https://api.hubapi.com/crm/v3/objects/leads/search", _GATED_LEADS),
            ("other_object", "https://api.hubapi.com/crm/v3/properties/deals", None),
            # "leads" only counts as a whole path segment, not as part of another object's name.
            ("substring_only", "https://api.hubapi.com/crm/v3/objects/leadsources", None),
            ("users_object", "https://api.hubapi.com/crm/objects/2026-09/users", _GATED_USERS),
            ("users_properties", "https://api.hubapi.com/crm/properties/2026-09/users", _GATED_USERS),
            # The teams route sits under /settings/users/, so the deepest segment must win.
            ("teams_under_users", "https://api.hubapi.com/settings/users/2026-03/teams", _GATED_TEAMS),
            ("teams_under_users_v3", "https://api.hubapi.com/settings/v3/users/teams", _GATED_TEAMS),
            # These routes name the object differently from its table.
            (
                "marketing_events",
                "https://api.hubapi.com/marketing/marketing-events/2026-09?limit=100",
                ScopeGatedObject(endpoint="marketing_events", scope=MARKETING_EVENTS_SCOPE),
            ),
            (
                "audit_logs",
                "https://api.hubapi.com/account-info/v3/activity/audit-logs",
                ScopeGatedObject(endpoint="audit_logs", scope=AUDIT_LOGS_SCOPE),
            ),
            (
                "blog_posts",
                "https://api.hubapi.com/cms/blogs/2026-09/posts",
                ScopeGatedObject(endpoint="blog_posts", scope=BLOG_POSTS_SCOPE),
            ),
        ]
    )
    def test_url_attribution(self, _name: str, url: str, expected: ScopeGatedObject | None) -> None:
        assert scope_gated_object_for_url(url) == expected


class TestRaiseForHubspotStatus:
    def test_forbidden_on_scope_gated_object_names_the_scope(self) -> None:
        url = "https://api.hubapi.com/crm/properties/2026-03/leads"
        with pytest.raises(HubspotMissingScopeError) as exc:
            raise_for_hubspot_status(_response(403), url)

        assert str(exc.value) == missing_scope_message("leads", LEADS_SCOPE)
        assert str(exc.value) in HubspotSource().get_non_retryable_errors()

    def test_forbidden_elsewhere_keeps_the_message_the_error_policy_matches(self) -> None:
        url = "https://api.hubapi.com/crm/v3/objects/deals"
        with pytest.raises(HubspotForbiddenError) as exc:
            raise_for_hubspot_status(_response(403), url)

        assert "403 Client Error: Forbidden for url: https://api.hubapi.com" in str(exc.value)

    @parameterized.expand(
        [("missing_scope", "/crm/properties/2026-03/leads"), ("other_object", "/crm/v3/objects/deals")]
    )
    def test_forbidden_stays_out_of_error_tracking(self, _name: str, path: str) -> None:
        # A 403 is a permission problem on the customer's portal, so it must not read as a crash.
        with pytest.raises(NonReportableError):
            raise_for_hubspot_status(_response(403), f"https://api.hubapi.com{path}")

    def test_other_client_errors_still_raise_http_error(self) -> None:
        with pytest.raises(HTTPError):
            raise_for_hubspot_status(_response(404), "https://api.hubapi.com/crm/v3/objects/deals")


class TestScopeGatingInSource:
    def _config(self) -> HubspotSourceConfig:
        return HubspotSourceConfig.from_dict({"hubspot_integration_id": "1"})

    @parameterized.expand(
        [
            ("granted", {"scopes": [LEADS_SCOPE]}, None),
            ("not_granted", {"scopes": ["tickets"]}, LEADS_SCOPE),
            ("unknown", {}, None),
        ]
    )
    def test_leads_is_always_offered_and_names_the_scope_it_needs(
        self, _name: str, integration_config: dict[str, Any], expected_scope: str | None
    ) -> None:
        source = HubspotSource()
        with patch.object(source, "get_oauth_integration", return_value=_integration(integration_config)):
            names = {schema.name for schema in source.get_schemas(self._config(), team_id=1)}
            permissions = source.get_endpoint_permissions(self._config(), 1, ["leads", "deals"])

        assert {"leads", "deals"} <= names
        assert permissions["deals"] is None
        if expected_scope is None:
            assert permissions["leads"] is None
        else:
            assert expected_scope in (permissions["leads"] or "")

    @parameterized.expand(
        [
            ("crm_object", "leads", LEADS_SCOPE),
            ("non_crm_table", "conversation_threads", CONVERSATIONS_SCOPE),
            ("users", "users", USERS_SCOPE),
            ("teams", "teams", TEAMS_SCOPE),
            ("marketing_campaigns", "marketing_campaigns", MARKETING_CAMPAIGNS_SCOPE),
        ]
    )
    def test_sync_fails_with_an_actionable_error_when_the_scope_is_missing(
        self, _name: str, schema_name: str, scope: str
    ) -> None:
        source = HubspotSource()
        inputs = _make_inputs(schema_name=schema_name)

        with (
            patch.object(source, "get_oauth_integration", return_value=_integration({"scopes": ["tickets"]})),
            patch("products.warehouse_sources.sources.hubspot.source.hubspot_source") as hubspot_source_mock,
            pytest.raises(HubspotMissingScopeError) as exc,
        ):
            source.source_for_pipeline(self._config(), MagicMock(), inputs)

        hubspot_source_mock.assert_not_called()
        friendly = HubspotSource().get_non_retryable_errors()[str(exc.value)]
        assert friendly is not None
        assert scope in friendly
