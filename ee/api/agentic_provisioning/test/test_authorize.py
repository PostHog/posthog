from collections.abc import Callable
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs, quote, urlparse

from posthog.test.base import NonAtomicAPIBaseTest
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache

from kombu.exceptions import OperationalError
from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Project, Team
from posthog.models.oauth import OAuthApplication
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.organization_provisioning import OrganizationProvisioning, get_billing_lock_partner
from posthog.models.team.team_provisioning_config import TeamProvisioningConfig
from posthog.models.user import User

from ee.api.agentic_provisioning.constants import AUTH_CODE_CACHE_PREFIX, PENDING_AUTH_CACHE_PREFIX, provisioning_cache
from ee.api.agentic_provisioning.test.base import (
    TEST_PARTNER_JWKS_URI,
    TEST_PARTNER_SCOPES,
    ConcurrentRedeemAfterRead,
    ProvisioningTestBase,
    provisioning_config,
)
from ee.billing.billing_manager import BillingManager
from ee.billing.billing_types import BillingStatus

if TYPE_CHECKING:
    from rest_framework.response import _MonkeyPatchedResponse

PARTNER_CALLBACK = "https://partner.example.com/callback"
UNLIMITED_PROJECTS_FEATURE = {"key": AvailableFeature.ORGANIZATIONS_PROJECTS, "name": "Projects", "limit": None}
ONE_PROJECT_FEATURE = {"key": AvailableFeature.ORGANIZATIONS_PROJECTS, "name": "Projects", "limit": 1}
MEMBERS_CAN_CREATE_PROJECTS_FEATURE = {
    "key": AvailableFeature.ORGANIZATION_INVITE_SETTINGS,
    "name": AvailableFeature.ORGANIZATION_INVITE_SETTINGS,
}


class AuthorizeTestBase(ProvisioningTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def _set_pending_auth(self, state: str, email: str, partner: OAuthApplication | None = None, **extra):
        partner = partner or self.partner
        data = {
            "email": email,
            "scopes": ["query:read", "project:read"],
            "partner_id": str(partner.id),
            "partner_name": partner.name,
            "region": "US",
            **extra,
        }
        cache.set(f"{PENDING_AUTH_CACHE_PREFIX}{state}", data, timeout=600)

    def _pending(self, state: str) -> dict:
        return self.client.get(f"/api/agentic/authorize/pending/?state={state}").json()

    def _confirm_as_shown(
        self, state: str, team_id: int | None = None, shown: dict | None = None
    ) -> "_MonkeyPatchedResponse":
        shown = self._pending(state) if shown is None else shown
        body: dict[str, object] = {
            "state": state,
            "pays_for_customers": shown["pays_for_customers"],
            "partner_organization_id": shown["partner_organization_id"],
        }
        if team_id is not None:
            body["team_id"] = team_id
        return self._post_api("/api/agentic/authorize/confirm/", body)

    def _require_two_factor(self, organization: Organization) -> None:
        organization.enforce_2fa = True
        organization.save()
        # Enforcement applies only to sessions created after its rollout date.
        session = self.client.session
        session[settings.SESSION_COOKIE_CREATED_AT_KEY] = 1_800_000_000
        session.save()

    def _make_skip_consent_partner(self) -> OAuthApplication:
        return OAuthApplication.objects.create(
            client_id="authorize-skip-consent-partner",
            name="Skip Consent Partner",
            client_secret="",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            jwks_uri=TEST_PARTNER_JWKS_URI,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris=PARTNER_CALLBACK,
            algorithm="RS256",
            is_first_party=True,
            scopes=TEST_PARTNER_SCOPES,
            is_provisioning_partner=True,
            _provisioning_config=provisioning_config(active=True, skip_existing_user_consent=True),
        )


class TestAgenticAuthorize(AuthorizeTestBase):
    def test_requires_login(self):
        self.client.logout()
        res = self.client.get("/api/agentic/authorize?state=test_state")
        assert res.status_code == 302
        assert "/login" in res["Location"]

    def test_expired_state_redirects_with_error(self):
        res = self.client.get("/api/agentic/authorize?state=nonexistent")
        assert res.status_code == 302
        assert "error=expired_or_invalid_state" in res["Location"]

    def test_missing_state_redirects_with_error(self):
        res = self.client.get("/api/agentic/authorize")
        assert res.status_code == 302
        assert "error=missing_state" in res["Location"]

    def test_email_mismatch_redirects_to_mismatch_page(self):
        self._set_pending_auth("state_mismatch", "other@example.com", partner_name="Test Partner")
        res = self.client.get("/api/agentic/authorize?state=state_mismatch")
        assert res.status_code == 302
        assert "/agentic/account-mismatch" in res["Location"]
        assert "expected_email=other%40example.com" in res["Location"]
        assert f"current_email={quote(self.user.email)}" in res["Location"]
        assert "partner_name=Test+Partner" in res["Location"]
        assert "state=state_mismatch" in res["Location"]

    def test_trusted_partner_auto_redirects_with_code(self):
        partner = self._make_skip_consent_partner()
        self._set_pending_auth("state_ok", self.user.email, partner=partner, consent_required=False)
        res = self.client.get("/api/agentic/authorize?state=state_ok")
        assert res.status_code == 302
        assert res["Location"].startswith(PARTNER_CALLBACK)
        assert "code=" in res["Location"]
        assert "state=state_ok" in res["Location"]

        code = res["Location"].split("code=")[1].split("&")[0]
        code_data = cache.get(f"{AUTH_CODE_CACHE_PREFIX}{code}")
        assert code_data is not None
        assert code_data["user_id"] == self.user.id
        assert code_data["org_id"] == str(self.team.organization.id)
        assert code_data["team_id"] == self.team.id
        assert code_data["scopes"] == ["query:read", "project:read"]
        assert code_data["partner_id"] == str(partner.id)
        assert cache.get(f"{PENDING_AUTH_CACHE_PREFIX}state_ok") is None

    @parameterized.expand(
        [
            ("loses_a_concurrent_approval", True, ConcurrentRedeemAfterRead(), "expired_or_invalid_state"),
            ("partner_deactivated_since_the_request", False, provisioning_cache, "partner_deactivated"),
        ]
    )
    def test_auto_approval_that_fails_keeps_no_code_or_new_project(
        self, _name: str, partner_active: bool, view_cache: object, error: str
    ) -> None:
        partner = self._make_skip_consent_partner()
        partner.update_provisioning(active=partner_active)
        self.team.is_demo = True
        self.team.save()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self._set_pending_auth("state_failed", self.user.email, partner=partner, consent_required=False)
        team_count = Team.objects.count()
        with (
            patch("ee.api.agentic_provisioning.views.authorize.provisioning_cache", view_cache),
            patch("ee.api.agentic_provisioning.accounts.secrets.token_urlsafe", return_value="failed_code"),
        ):
            res = self.client.get("/api/agentic/authorize?state=state_failed")
        assert res["Location"].endswith(f"?error={error}")
        assert cache.get(f"{AUTH_CODE_CACHE_PREFIX}failed_code") is None
        assert Team.objects.count() == team_count

    @parameterized.expand(
        [
            ("member_when_organization_allows_it", True, UNLIMITED_PROJECTS_FEATURE, None),
            ("member", False, UNLIMITED_PROJECTS_FEATURE, "forbidden"),
            ("at_plan_limit", True, ONE_PROJECT_FEATURE, "project_limit_reached"),
        ]
    )
    def test_trusted_partner_auto_redirect_skips_restricted_team(
        self, _name: str, members_can_create_projects: bool, projects_feature: dict, refusal_code: str | None
    ) -> None:
        partner = self._make_skip_consent_partner()
        self._restrict_team_access(self.team)
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            MEMBERS_CAN_CREATE_PROJECTS_FEATURE,
            projects_feature,
        ]
        self.organization.members_can_create_projects = members_can_create_projects
        self.organization.save()
        self._set_pending_auth("state_restricted", self.user.email, partner=partner, consent_required=False)
        team_count = Team.objects.count()

        res = self.client.get("/api/agentic/authorize?state=state_restricted")

        assert res.status_code == 302
        if refusal_code is not None:
            assert res["Location"].endswith(f"/agentic/authorize?state=state_restricted&error={refusal_code}")
            assert Team.objects.count() == team_count
            assert cache.get(f"{PENDING_AUTH_CACHE_PREFIX}state_restricted") is not None
        else:
            assert res["Location"].startswith(PARTNER_CALLBACK)
            code = res["Location"].split("code=")[1].split("&")[0]
            code_data = cache.get(f"{AUTH_CODE_CACHE_PREFIX}{code}")
            assert code_data["team_id"] != self.team.id
            assert Team.objects.count() == team_count + 1

    @parameterized.expand(
        [
            # consent_required=True forces the consent UI for a skip-consent partner whose request
            # fell through to consent (trust not proven), even for a single-org/single-team user.
            ("consent_required_flag_set", {"consent_required": True}),
            # Fail closed: a partner-identified pending state missing the flag (e.g. cached by an
            # older pod mid-deploy) must not auto-approve either.
            ("flag_missing_fails_closed", {}),
            ("two_factor_unmet", {"consent_required": False}),
            ("verified_domain_unmet", {"consent_required": False}),
        ]
    )
    def test_skip_consent_partner_not_auto_approved(self, name, extra):
        partner = self._make_skip_consent_partner()
        policy_unmet = name in ("two_factor_unmet", "verified_domain_unmet")
        if policy_unmet:
            # With no reachable project, the view would otherwise create one in the organization.
            self._restrict_team_access(self.team)
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
                MEMBERS_CAN_CREATE_PROJECTS_FEATURE,
                UNLIMITED_PROJECTS_FEATURE,
            ]
            self.organization.members_can_create_projects = True
            self.organization.save()
        if name == "two_factor_unmet":
            self._require_two_factor(self.organization)
        elif name == "verified_domain_unmet":
            self.organization.enforce_verified_domains = True
            self.organization.save()
        state = f"state_{name}"
        self._set_pending_auth(state, self.user.email, partner=partner, **extra)
        team_count = Team.objects.count()
        res = self.client.get(f"/api/agentic/authorize?state={state}")
        assert res.status_code == 302
        assert "/agentic/authorize?" in res["Location"]
        assert not res["Location"].startswith(PARTNER_CALLBACK)
        assert "code=" not in res["Location"]
        assert cache.get(f"{PENDING_AUTH_CACHE_PREFIX}{state}") is not None
        if policy_unmet:
            assert Team.objects.count() == team_count

    def test_auto_created_project_applies_the_organizations_ip_policy(self) -> None:
        partner = self._make_skip_consent_partner()
        self.team.is_demo = True
        self.team.save()
        self.organization.available_product_features = [UNLIMITED_PROJECTS_FEATURE]
        self.organization.save()
        # The IP middleware checks only the current project's organization, not the one a project goes in.
        elsewhere = Team.objects.create(organization=Organization.objects.create(name="Elsewhere"), is_demo=True)
        self.user.current_team = elsewhere
        self.user.current_organization = elsewhere.organization
        self.user.save()
        with self.captureOnCommitCallbacks(execute=True):
            OrganizationIPRestrictions.objects.create(
                organization=self.organization, ip_restrictions=["203.0.113.0/24"]
            )
        self._set_pending_auth("state_ip_create", self.user.email, partner=partner, consent_required=False)
        team_count = Team.objects.count()

        res = self.client.get("/api/agentic/authorize?state=state_ip_create", REMOTE_ADDR="198.51.100.7")

        assert res.status_code == 302
        assert res["Location"].endswith("/agentic/authorize?state=state_ip_create")
        assert Team.objects.count() == team_count

    def test_paying_partner_goes_to_consent_without_touching_the_users_projects(self) -> None:
        partner = self._make_skip_consent_partner()
        partner.update_provisioning(pays_for_customers=True)
        self._restrict_team_access(self.team)
        self._set_pending_auth("state_paying", self.user.email, partner=partner, consent_required=False)
        team_count = Team.objects.count()

        res = self.client.get("/api/agentic/authorize?state=state_paying")

        assert res.status_code == 302
        assert res["Location"].endswith("/agentic/authorize?state=state_paying")
        assert Team.objects.count() == team_count

    def test_pending_state_without_partner_not_auto_trusted(self):
        self._set_pending_auth("state_no_partner", self.user.email, partner_id="", partner_name="")
        res = self.client.get("/api/agentic/authorize?state=state_no_partner")
        assert res.status_code == 302
        assert "/agentic/authorize?" in res["Location"]
        assert "code=" not in res["Location"]
        assert cache.get(f"{PENDING_AUTH_CACHE_PREFIX}state_no_partner") is not None

    @parameterized.expand(
        [
            ("partner_that_does_not_pay", False, "?error=no_organization"),
            ("partner_that_pays_creates_the_organization_on_confirm", True, "/agentic/authorize?state=state_no_org"),
        ]
    )
    def test_user_without_org(self, _name: str, partner_pays: bool, expected_location_end: str) -> None:
        self.partner.update_provisioning(pays_for_customers=partner_pays)
        orphan = User.objects.create(email="orphan@example.com", first_name="Orphan")
        self.client.force_login(orphan)
        self._set_pending_auth("state_no_org", "orphan@example.com", scopes=[])
        res = self.client.get("/api/agentic/authorize?state=state_no_org")
        assert res.status_code == 302
        assert res["Location"].endswith(expected_location_end)

    def test_full_authorize_flow_with_token_exchange(self):
        partner = self._make_skip_consent_partner()
        verifier, challenge = self._pkce_pair()
        self._set_pending_auth(
            "state_e2e",
            self.user.email,
            partner=partner,
            consent_required=False,
            code_challenge=challenge,
            code_challenge_method="S256",
        )

        res = self.client.get("/api/agentic/authorize?state=state_e2e")
        assert res.status_code == 302
        code = res["Location"].split("code=")[1].split("&")[0]

        token_res = self._post_api(
            "/api/agentic/oauth/token",
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                **self._client_auth(partner),
            },
        )
        assert token_res.status_code == 200
        data = token_res.json()
        assert "access_token" in data
        assert "refresh_token" in data
        assert data["token_type"] == "bearer"


class TestAgenticAuthorizeCommit(NonAtomicAPIBaseTest):
    def test_auto_approval_keeps_its_code_when_a_commit_hook_fails(self) -> None:
        partner = OAuthApplication.objects.create(
            client_id="authorize-auto-approving-partner",
            name="Auto-approving Partner",
            client_secret="",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            jwks_uri=TEST_PARTNER_JWKS_URI,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris=PARTNER_CALLBACK,
            algorithm="RS256",
            is_first_party=True,
            scopes=TEST_PARTNER_SCOPES,
            is_provisioning_partner=True,
            _provisioning_config=provisioning_config(active=True, skip_existing_user_consent=True),
        )
        self.team.is_demo = True
        self.team.save()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        pending = {
            "email": self.user.email,
            "scopes": ["project:read"],
            "partner_id": str(partner.id),
            "region": "US",
            "consent_required": False,
        }
        cache.set(f"{PENDING_AUTH_CACHE_PREFIX}state_hook_fails", pending, timeout=600)

        with patch(
            "posthog.tasks.remote_config.update_team_remote_config.delay", side_effect=OperationalError("broker down")
        ) as remote_config_update:
            res = self.client.get("/api/agentic/authorize?state=state_hook_fails")

        assert remote_config_update.called
        assert res["Location"].startswith(PARTNER_CALLBACK)
        code = parse_qs(urlparse(res["Location"]).query)["code"][0]
        assert cache.get(f"{AUTH_CODE_CACHE_PREFIX}{code}") is not None


class TestAgenticAuthorizePending(AuthorizeTestBase):
    def test_reports_whether_the_partner_pays_and_the_organization_it_already_has(self) -> None:
        self._set_pending_auth("state_unpaid", self.user.email)
        unpaid = self._pending("state_unpaid")

        self.partner.update_provisioning(pays_for_customers=True)
        self._set_pending_auth("state_first", self.user.email)
        first = self._pending("state_first")
        self._confirm_as_shown("state_first", shown=first)
        self._set_pending_auth("state_again", self.user.email)
        again = self._pending("state_again")

        assert [(body["pays_for_customers"], body["partner_organization_name"]) for body in (unpaid, first, again)] == [
            (False, None),
            (True, None),
            (True, f"{self.partner.name} ({self.user.email})"),
        ]


class AgenticAuthorizeMultiOrgBase(AuthorizeTestBase):
    def setUp(self):
        super().setUp()
        self.org2 = Organization.objects.create(name="Second Org")
        OrganizationMembership.objects.create(user=self.user, organization=self.org2, level=15)
        self.team2 = Team.objects.create(organization=self.org2, name="Second Project", api_token="token_2")


class TestAgenticAuthorizeMultiOrg(AgenticAuthorizeMultiOrgBase):
    def test_multi_org_redirects_to_spa(self):
        self._set_pending_auth("state_multi", self.user.email)
        res = self.client.get("/api/agentic/authorize?state=state_multi&scope=query:read+project:read")
        assert res.status_code == 302
        assert "/agentic/authorize?" in res["Location"]
        assert "state=state_multi" in res["Location"]

    def test_multi_org_does_not_consume_state(self):
        self._set_pending_auth("state_preserve", self.user.email)
        self.client.get("/api/agentic/authorize?state=state_preserve")
        assert cache.get(f"{PENDING_AUTH_CACHE_PREFIX}state_preserve") is not None


class TestAgenticAuthorizeConfirm(AgenticAuthorizeMultiOrgBase):
    def _confirm(self, state: str, team_id):
        return self._post_api("/api/agentic/authorize/confirm/", {"state": state, "team_id": team_id})

    def test_confirm_creates_auth_code_for_selected_team(self):
        self._set_pending_auth("state_confirm", self.user.email)
        res = self._confirm("state_confirm", self.team2.id)
        assert res.status_code == 200
        data = res.json()
        assert data["redirect_url"].startswith(PARTNER_CALLBACK)
        assert "code=" in data["redirect_url"]
        assert "state=state_confirm" in data["redirect_url"]

        code = data["redirect_url"].split("code=")[1].split("&")[0]
        code_data = cache.get(f"{AUTH_CODE_CACHE_PREFIX}{code}")
        assert code_data["team_id"] == self.team2.id
        assert code_data["org_id"] == str(self.org2.id)
        assert not OrganizationProvisioning.objects.exists()

    @parameterized.expand(
        [
            (paid, ip, expected)
            for paid in (False, True)
            for ip, expected in (("203.0.113.7", 200), ("198.51.100.7", 403))
        ]
    )
    def test_confirm_applies_the_resolved_organizations_ip_policy(self, paid: bool, ip: str, expected: int) -> None:
        if paid:
            self.partner.update_provisioning(pays_for_customers=True)
            target = self._partner_organization()
        else:
            target = self.org2
        with self.captureOnCommitCallbacks(execute=True):
            OrganizationIPRestrictions.objects.create(organization=target, ip_restrictions=["203.0.113.0/24"])
        self._set_pending_auth("state_ip_policy", self.user.email)
        organization_count = Organization.objects.count()
        team_count = Team.objects.count()
        response = self._post_api(
            "/api/agentic/authorize/confirm/",
            {
                "state": "state_ip_policy",
                "team_id": self.team2.id,
                "pays_for_customers": paid,
                "partner_organization_id": str(target.id) if paid else None,
            },
            REMOTE_ADDR=ip,
        )
        assert response.status_code == expected, response.content
        if expected == 403:
            assert response.json()["code"] == "ip_not_allowed"
            assert cache.get(f"{PENDING_AUTH_CACHE_PREFIX}state_ip_policy") is not None
            assert Organization.objects.count() == organization_count
            assert Team.objects.count() == team_count
        else:
            assert self._code_data(response)["org_id"] == str(target.id)

    @parameterized.expand(
        [
            (paid, policy, error)
            for paid in (False, True)
            for policy, error in (
                ("2fa", "two_factor_setup_required"),
                ("verified_domain", "verified_domain_required"),
            )
        ]
    )
    def test_confirm_applies_the_resolved_organizations_login_policy(self, paid: bool, policy: str, error: str) -> None:
        if paid:
            self.partner.update_provisioning(pays_for_customers=True)
            target = self._partner_organization()
        else:
            target = self.org2
        if policy == "2fa":
            self._require_two_factor(target)
        else:
            target.enforce_verified_domains = True
            target.save()
        self._set_pending_auth("state_login_policy", self.user.email)

        response = self._post_api(
            "/api/agentic/authorize/confirm/",
            {
                "state": "state_login_policy",
                "team_id": self.team2.id,
                "pays_for_customers": paid,
                "partner_organization_id": str(target.id) if paid else None,
            },
        )

        assert response.status_code == 403, response.content
        assert response.json()["code"] == error
        assert cache.get(f"{PENDING_AUTH_CACHE_PREFIX}state_login_policy") is not None

    def _code_data(self, res) -> dict:
        code = res.json()["redirect_url"].split("code=")[1].split("&")[0]
        return cache.get(f"{AUTH_CODE_CACHE_PREFIX}{code}")

    def _partner_organization(self) -> Organization:
        organization = Organization.objects.create(name="Partner-created organization")
        OrganizationProvisioning.objects.create(
            organization=organization,
            partner=OrganizationProvisioning.Partner.PROVISIONING_API,
            application=self.partner,
        )
        OrganizationMembership.objects.create(
            user=self.user, organization=organization, level=OrganizationMembership.Level.OWNER
        )
        return organization

    def test_paying_partner_confirm_puts_the_project_in_a_new_organization_the_partner_pays_for(self) -> None:
        self.partner.update_provisioning(pays_for_customers=True)
        # Long enough that the app name plus the email overflows Organization.name.
        self.user.email = "a.long.mailbox.name.for.this.test@example.com"
        self.user.save()
        self._set_pending_auth("state_paying", self.user.email)

        res = self._confirm_as_shown("state_paying", self.team.id)

        assert res.status_code == 200
        code_data = self._code_data(res)
        team = Team.objects.select_related("organization").get(id=code_data["team_id"])
        organization = team.organization
        assert code_data["org_id"] == str(organization.id)
        assert organization.id not in (self.organization.id, self.org2.id)
        assert organization.name == f"{self.partner.name} ({self.user.email})"[:64]
        assert organization.memberships.get(user=self.user).level == OrganizationMembership.Level.OWNER
        provisioning = OrganizationProvisioning.objects.get(organization=organization)
        assert (provisioning.partner, provisioning.application_id) == (
            OrganizationProvisioning.Partner.PROVISIONING_API,
            self.partner.id,
        )
        assert get_billing_lock_partner(organization) == self.partner
        assert TeamProvisioningConfig.objects.get(team=team).application == self.partner
        self.user.refresh_from_db()
        assert (self.user.current_organization_id, self.user.current_team_id) == (self.organization.id, self.team.id)

    @parameterized.expand([("before_its_subscription_starts", False), ("after_its_subscription_starts", True)])
    def test_paying_partner_confirm_reuses_the_organization_the_partner_already_provisioned(
        self, _name: str, subscription_started: bool
    ) -> None:
        self.partner.update_provisioning(pays_for_customers=True)
        organization = self._partner_organization()
        team = Team.objects.create_with_data(initiating_user=self.user, organization=organization)
        TeamProvisioningConfig.objects.create(team=team, application=self.partner)
        if subscription_started:
            BillingManager(license=None).update_org_details(
                organization,
                cast(BillingStatus, {"customer": {"customer_id": "cus_partner_subscription", "paid_by_partner": True}}),
            )
            organization.refresh_from_db()
            assert organization.customer_id == "cus_partner_subscription"
        organization_count = Organization.objects.count()

        self._set_pending_auth("state_again", self.user.email)
        again = self._confirm_as_shown("state_again", self.team2.id)

        assert self._code_data(again)["team_id"] == team.id
        assert Organization.objects.count() == organization_count

    @parameterized.expand(
        [
            ("now_pays_for_itself", {"customer_id": "cus_example"}, OrganizationMembership.Level.OWNER),
            ("pending_deletion", {"is_pending_deletion": True}, OrganizationMembership.Level.OWNER),
            ("deactivated", {"is_active": False}, OrganizationMembership.Level.OWNER),
            ("user_is_only_an_admin", {}, OrganizationMembership.Level.ADMIN),
        ]
    )
    def test_paying_partner_confirm_creates_a_new_organization_instead_of_reusing_one(
        self, _name: str, organization_changes: dict[str, object], membership_level: OrganizationMembership.Level
    ) -> None:
        self.partner.update_provisioning(pays_for_customers=True)
        self._set_pending_auth("state_first", self.user.email)
        first_organization_id = self._code_data(self._confirm_as_shown("state_first", self.team.id))["org_id"]
        Organization.objects.filter(id=first_organization_id).update(**organization_changes)
        OrganizationMembership.objects.filter(user=self.user, organization_id=first_organization_id).update(
            level=membership_level
        )

        self._set_pending_auth("state_again", self.user.email)
        team = Team.objects.select_related("organization").get(
            id=self._code_data(self._confirm_as_shown("state_again", self.team2.id))["team_id"]
        )

        assert str(team.organization_id) != first_organization_id
        assert get_billing_lock_partner(team.organization) == self.partner

    @parameterized.expand(
        [
            ("partner_started_paying", False),
            ("partner_stopped_paying", True),
        ]
    )
    def test_confirm_refuses_once_the_partner_changes_whether_it_pays(self, _name: str, pays_when_shown: bool) -> None:
        self.partner.update_provisioning(pays_for_customers=pays_when_shown)
        self._set_pending_auth("state_changed", self.user.email)
        shown = self._pending("state_changed")
        picked_team_id = None if pays_when_shown else self.team2.id
        self.partner.update_provisioning(pays_for_customers=not pays_when_shown)

        refused = self._confirm_as_shown("state_changed", picked_team_id, shown=shown)

        assert (refused.status_code, refused.json()) == (409, {"error": "consent_changed"})
        assert self._confirm_as_shown("state_changed", self.team2.id).status_code == 200

    @parameterized.expand(
        [
            ("shown_organization_now_pays_for_itself_and_another_qualifies", True, True),
            ("shown_organization_now_pays_for_itself", True, False),
            ("an_organization_qualifies_after_a_new_one_was_shown", False, True),
        ]
    )
    def test_paying_partner_confirm_refuses_once_the_project_would_go_in_another_organization(
        self, _name: str, organization_shown: bool, another_qualifies: bool
    ) -> None:
        self.partner.update_provisioning(pays_for_customers=True)
        shown_organization = self._partner_organization() if organization_shown else None
        self._set_pending_auth("state_changed", self.user.email)
        shown = self._pending("state_changed")
        if shown_organization is not None:
            Organization.objects.filter(id=shown_organization.id).update(customer_id="cus_example")
        if another_qualifies:
            self._partner_organization()

        refused = self._confirm_as_shown("state_changed", shown=shown)

        assert shown["partner_organization_id"] == (str(shown_organization.id) if shown_organization else None)
        assert (refused.status_code, refused.json()) == (409, {"error": "consent_changed"})
        assert self._confirm_as_shown("state_changed").status_code == 200

    @parameterized.expand(
        [
            # What removing the partner's project link (ResourceRemoveView) leaves behind.
            ("partner_link_removed", lambda team: TeamProvisioningConfig.objects.filter(team=team).delete()),
            (
                "pending_deletion",
                lambda team: Project.objects.filter(id=team.project_id).update(is_pending_deletion=True),
            ),
        ]
    )
    def test_paying_partner_confirm_creates_a_new_project_instead_of_reusing_one(
        self, _name: str, retire_partner_team: Callable[[Team], object]
    ) -> None:
        self.partner.update_provisioning(pays_for_customers=True)
        self._set_pending_auth("state_first", self.user.email)
        partner_team = Team.objects.get(
            id=self._code_data(self._confirm_as_shown("state_first", self.team.id))["team_id"]
        )
        users_team = Team.objects.create_with_data(initiating_user=self.user, organization=partner_team.organization)
        Organization.objects.filter(id=partner_team.organization_id).update(
            available_product_features=[UNLIMITED_PROJECTS_FEATURE]
        )
        retire_partner_team(partner_team)
        organization_count = Organization.objects.count()

        self._set_pending_auth("state_again", self.user.email)
        again = self._confirm_as_shown("state_again", self.team2.id)

        team = Team.objects.select_related("organization").get(id=self._code_data(again)["team_id"])
        assert team.id not in (partner_team.id, users_team.id)
        assert (team.organization_id, Organization.objects.count()) == (
            partner_team.organization_id,
            organization_count,
        )
        assert get_billing_lock_partner(team.organization) == self.partner
        assert TeamProvisioningConfig.objects.get(team=team).application == self.partner

    def test_paying_partner_confirm_refuses_a_new_project_at_the_project_limit(self) -> None:
        self.partner.update_provisioning(pays_for_customers=True)
        self._set_pending_auth("state_first", self.user.email)
        partner_team = Team.objects.get(
            id=self._code_data(self._confirm_as_shown("state_first", self.team.id))["team_id"]
        )
        Organization.objects.filter(id=partner_team.organization_id).update(
            available_product_features=[ONE_PROJECT_FEATURE]
        )
        TeamProvisioningConfig.objects.filter(team=partner_team).delete()
        team_count = Team.objects.count()

        self._set_pending_auth("state_again", self.user.email)
        refused = self._confirm_as_shown("state_again")

        assert (refused.status_code, refused.json()) == (403, {"error": "project_limit_reached"})
        assert Team.objects.count() == team_count
        assert cache.get(f"{PENDING_AUTH_CACHE_PREFIX}state_again") is not None

    def test_confirm_consumes_pending_state(self):
        self._set_pending_auth("state_consume", self.user.email)
        self._confirm("state_consume", self.team.id)
        assert cache.get(f"{PENDING_AUTH_CACHE_PREFIX}state_consume") is None

    @parameterized.expand([("user_picks_the_project", False), ("partner_pays_for_a_new_organization", True)])
    def test_confirm_that_loses_a_concurrent_confirm_keeps_no_code(self, _name: str, pays_for_customers: bool) -> None:
        self.partner.update_provisioning(pays_for_customers=pays_for_customers)
        self._set_pending_auth("state_raced", self.user.email)
        shown = self._pending("state_raced")
        organization_count, team_count = Organization.objects.count(), Team.objects.count()
        with (
            patch("ee.api.agentic_provisioning.views.authorize.provisioning_cache", ConcurrentRedeemAfterRead()),
            patch("ee.api.agentic_provisioning.accounts.secrets.token_urlsafe", return_value="raced_code"),
        ):
            res = self._confirm_as_shown("state_raced", self.team.id, shown=shown)
        assert (res.status_code, res.json()) == (400, {"error": "expired_or_invalid_state"})
        assert cache.get(f"{AUTH_CODE_CACHE_PREFIX}raced_code") is None
        assert (Organization.objects.count(), Team.objects.count()) == (organization_count, team_count)

    @patch("ee.api.agentic_provisioning.views.authorize.capture_provisioning_event")
    def test_confirm_success_attributes_partner(self, mock_capture_event):
        partner = OAuthApplication.objects.create(
            client_id="confirm-attribution-partner",
            name="Confirm Attribution Client",
            client_secret="",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris=PARTNER_CALLBACK,
            algorithm="RS256",
            is_provisioning_partner=True,
            _provisioning_config=provisioning_config(active=True),
        )
        self._set_pending_auth("state_attr", self.user.email, partner=partner)
        res = self._confirm("state_attr", self.team.id)
        assert res.status_code == 200

        success_calls = [
            call for call in mock_capture_event.call_args_list if call.args[:2] == ("authorize_confirm", "success")
        ]
        assert len(success_calls) == 1
        assert success_calls[0].kwargs["partner"] == partner

    def test_confirm_without_partner_returns_missing_callback(self):
        self._set_pending_auth("state_no_partner", self.user.email, partner_id="")
        res = self._confirm("state_no_partner", self.team.id)
        assert res.status_code == 400
        assert res.json()["error"] == "missing_callback"

    @parameterized.expand(
        [
            ("with_team_id", True),
            # A paying partner's consent page sends no team_id, so an expired state must still read as expired.
            ("without_team_id", False),
        ]
    )
    def test_confirm_rejects_expired_state(self, _name: str, send_team_id: bool) -> None:
        body: dict[str, object] = {"state": "nonexistent"}
        if send_team_id:
            body["team_id"] = self.team.id
        res = self._post_api("/api/agentic/authorize/confirm/", body)
        assert res.status_code == 400
        assert res.json()["error"] == "expired_or_invalid_state"

    def test_confirm_rejects_email_mismatch(self):
        self._set_pending_auth("state_wrong_email", "other@example.com")
        res = self._confirm("state_wrong_email", self.team.id)
        assert res.status_code == 403
        assert res.json()["error"] == "email_mismatch"

    @parameterized.expand(
        [
            ("other_org", {}),
            ("restricted_in_own_org", {}),
            ("deactivated_org", {"is_active": False}),
            ("pending_deletion_org", {"is_pending_deletion": True}),
        ]
    )
    def test_confirm_rejects_inaccessible_team(self, case: str, organization_changes: dict[str, bool]) -> None:
        self._set_pending_auth("state_no_access", self.user.email)
        target = self.team
        if case == "other_org":
            other_org = Organization.objects.create(name="Other Org")
            target = Team.objects.create(organization=other_org, name="Other Project", api_token="token_other")
        elif case == "restricted_in_own_org":
            target = Team.objects.create_with_data(
                initiating_user=self.user, organization=self.organization, name="Restricted project"
            )
            self._restrict_team_access(target)
        Organization.objects.filter(id=target.organization_id).update(**organization_changes)

        res = self._confirm("state_no_access", target.id)
        assert res.status_code == 403
        assert res.json()["error"] == "team_not_accessible"

    def test_confirm_rejects_nonexistent_team(self):
        self._set_pending_auth("state_bad_team", self.user.email)
        res = self._confirm("state_bad_team", 999999)
        assert res.status_code == 404
        assert res.json()["error"] == "team_not_found"

    def test_confirm_rejects_missing_params(self):
        self._set_pending_auth("state_without_team", self.user.email)
        res = self._post_api("/api/agentic/authorize/confirm/", {"state": "state_without_team"})
        assert res.status_code == 400
        assert res.json()["error"] == "state and team_id are required"


class TestAgenticAuthorizeConfirmCommit(NonAtomicAPIBaseTest):
    def test_paying_confirm_keeps_its_code_when_a_commit_hook_fails(self) -> None:
        partner = OAuthApplication.objects.create(
            client_id="authorize-committing-partner",
            name="Committing Partner",
            client_secret="",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            jwks_uri=TEST_PARTNER_JWKS_URI,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris=PARTNER_CALLBACK,
            algorithm="RS256",
            scopes=TEST_PARTNER_SCOPES,
            is_provisioning_partner=True,
            _provisioning_config=provisioning_config(active=True, pays_for_customers=True),
        )
        pending = {"email": self.user.email, "scopes": ["project:read"], "partner_id": str(partner.id), "region": "US"}
        cache.set(f"{PENDING_AUTH_CACHE_PREFIX}state_hook_fails", pending, timeout=600)

        with (
            patch("posthog.models.organization.is_cloud", return_value=True),
            patch(
                "posthog.tasks.sync_billing.sync_members_to_billing.delay", side_effect=OperationalError("broker down")
            ) as billing_sync,
        ):
            res = self.client.post(
                "/api/agentic/authorize/confirm/",
                {"state": "state_hook_fails", "pays_for_customers": True, "partner_organization_id": None},
                format="json",
            )

        assert billing_sync.called
        assert res.status_code == 200
        code = parse_qs(urlparse(res.json()["redirect_url"]).query)["code"][0]
        assert cache.get(f"{AUTH_CODE_CACHE_PREFIX}{code}") is not None
