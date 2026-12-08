import re
import json
import time
import uuid
import datetime
from datetime import timedelta
from typing import Any, Literal, cast
from urllib.parse import quote, unquote, urlparse

import pytest
import time_machine
from posthog.test.base import APIBaseTest, NonAtomicBaseTest
from unittest import mock
from unittest.mock import ANY, patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.signing import TimestampSigner
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.text import slugify

import responses
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice
from loginas import settings as la_settings
from parameterized import parameterized
from rest_framework import status
from social_django.models import UserSocialAuth

from posthog.api.email_verification import email_verification_code_verifier
from posthog.api.notification_settings import MAX_MESSAGING_FAILURE_PROJECTS, MAX_PIPELINE_NOTIFICATIONS
from posthog.api.oauth.toolbar_service import ToolbarOAuthState, build_toolbar_oauth_state, new_state_nonce
from posthog.api.test.test_code_based_verification import workflows_refuses_the_recipient
from posthog.api.user import MAX_PRODUCT_INTROS_SEEN, UserSerializer
from posthog.auth import SessionAuthentication
from posthog.constants import AvailableFeature
from posthog.helpers.two_factor_session import CodeBasedVerificationTokenGenerator
from posthog.models import Team, User
from posthog.models.id_jag_identity import IdJagIdentity
from posthog.models.identity_provider_config import IdentityProviderConfig
from posthog.models.oauth import OAuthAccessToken, OAuthApplication, OAuthGrant, OAuthRefreshToken
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.organization_integration import OrganizationIntegration
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.organization_provisioning import OrganizationProvisioning
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team.team_provisioning_config import TeamProvisioningConfig
from posthog.models.user import UserType
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.models.webauthn_credential import WebauthnCredential
from posthog.session.activity import session_public_id
from posthog.temporal.tests.delete_teams.inline import execute_deletion_workflows_inline
from posthog.test.authentication_checks import covers_authentication

from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.models.dashboard import Dashboard


def create_user(email: str, password: str, organization: Organization):
    """
    Helper that just creates a user. It currently uses the orm, but we
    could use either the api, or django admin to create, to get better parity
    with real world scenarios.
    """
    return User.objects.create_and_join(organization, email, password)


def issue_verification_code(user: User, target_email: str | None = None) -> str:
    """Issue a code for `user` and capture it at the send boundary instead of reading the email."""
    with patch("posthog.api.email_verification.send_email_verification_code") as mock_send:
        email_verification_code_verifier.send_code(user, target_email=target_email)
    return mock_send.call_args[0][1]


ProvisionedBy = Literal["organization", "team", "vercel_installation", "vercel_connectable"]


class TestUserAPI(APIBaseTest):
    new_org: Organization = None  # type: ignore
    new_project: Team = None  # type: ignore
    CONFIG_PASSWORD = "testpassword12345"

    def _assert_current_org_and_team_unchanged(self):
        self.user.refresh_from_db()
        self.assertEqual(self.user.current_team, self.team)
        self.assertEqual(self.user.current_organization, self.organization)

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.new_org = Organization.objects.create(name="New Organization")
        cls.new_project = Team.objects.create(name="New Project", organization=cls.new_org)
        cls.user.join(organization=cls.new_org)
        cls.user.current_organization = cls.organization
        cls.user.current_team = cls.team
        cls.user.save()

    def setUp(self):
        # prevent throttling of user requests to pass on from one test
        # to the next
        cache.clear()
        return super().setUp()

    # RETRIEVING USER

    @covers_authentication(SessionAuthentication)
    def test_retrieve_current_user(self):
        response = self.client.get("/api/users/@me/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        self.assertEqual(response_data["uuid"], str(self.user.uuid))
        self.assertEqual(response_data["type"], UserType.HUMAN)
        self.assertEqual(response_data["distinct_id"], self.user.distinct_id)
        self.assertEqual(response_data["first_name"], self.user.first_name)
        self.assertEqual(response_data["email"], self.user.email)
        self.assertEqual(response_data["has_password"], True)
        self.assertEqual(response_data["is_staff"], False)
        self.assertNotIn("password", response_data)
        self.assertNotIn("current_password", response_data)
        self.assertNotIn("set_current_team", response_data)
        self.assertEqual(response_data["team"]["id"], self.team.id)
        self.assertEqual(response_data["team"]["name"], self.team.name)
        self.assertEqual(response_data["team"]["api_token"], "token123")
        self.assertNotIn("test_account_filters", response_data["team"])  # Ensure we're not returning the full `Team`
        self.assertNotIn("event_names", response_data["team"])
        self.assertEqual(response_data["role_at_organization"], self.user.role_at_organization)

        self.assertEqual(response_data["organization"]["name"], self.organization.name)
        self.assertEqual(response_data["organization"]["membership_level"], 1)
        self.assertEqual(
            response_data["organization"]["membership_joined_at"],
            self.organization_membership.joined_at.isoformat(),
        )
        self.assertEqual(response_data["organization"]["teams"][0]["id"], self.team.id)
        self.assertEqual(response_data["organization"]["teams"][0]["name"], self.team.name)
        self.assertNotIn(
            "test_account_filters", response_data["organization"]["teams"][0]
        )  # Ensure we're not returning the full `Team`
        self.assertNotIn("event_names", response_data["organization"]["teams"][0])

        self.assertCountEqual(
            response_data["organizations"],
            [
                {
                    "id": str(self.organization.id),
                    "name": self.organization.name,
                    "slug": slugify(self.organization.name),
                    "logo_media_id": None,
                    "membership_level": 1,
                    "members_can_use_personal_api_keys": True,
                    "is_active": True,
                    "is_not_active_reason": None,
                    "is_pending_deletion": False,
                },
                {
                    "id": str(self.new_org.id),
                    "name": "New Organization",
                    "slug": "new-organization",
                    "logo_media_id": None,
                    "membership_level": 1,
                    "members_can_use_personal_api_keys": True,
                    "is_active": True,
                    "is_not_active_reason": None,
                    "is_pending_deletion": False,
                },
            ],
        )

    def test_me_membership_queries_do_not_scale_with_org_count(self):
        def me_membership_queries(user: User) -> tuple[int, dict]:
            self.client.force_login(user)
            with CaptureQueriesContext(connection) as ctx:
                response = self.client.get("/api/users/@me/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            count = sum(
                1
                for q in ctx.captured_queries
                if "posthog_organizationmembership" in q["sql"] and q["sql"].lstrip()[:6].upper() == "SELECT"
            )
            return count, response.json()

        user_in_one_org = create_user(
            "one-org@example.com", self.CONFIG_PASSWORD, Organization.objects.create(name="Solo Org")
        )

        owner_org = Organization.objects.create(name="Owner Org")
        user_in_many_orgs = create_user("many-orgs@example.com", self.CONFIG_PASSWORD, owner_org)
        OrganizationMembership.objects.filter(organization=owner_org, user=user_in_many_orgs).update(
            level=OrganizationMembership.Level.OWNER
        )
        member_orgs = [Organization.objects.create(name=f"Member Org {i}") for i in range(5)]
        for org in member_orgs:
            OrganizationMembership.objects.create(
                organization=org, user=user_in_many_orgs, level=OrganizationMembership.Level.MEMBER
            )

        few, _ = me_membership_queries(user_in_one_org)
        many, many_body = me_membership_queries(user_in_many_orgs)

        assert few > 0, "membership query predicate matched nothing; the table/SELECT filter is wrong"
        assert many == few, f"membership_level is N+1: {many} membership queries for 6 orgs vs {few} for 1 org"

        levels_by_org = {org["id"]: org["membership_level"] for org in many_body["organizations"]}
        assert levels_by_org[str(owner_org.id)] == OrganizationMembership.Level.OWNER
        assert levels_by_org[str(member_orgs[0].id)] == OrganizationMembership.Level.MEMBER

    def test_current_user_includes_pending_invites(self):
        from posthog.models import OrganizationInvite

        other_org = Organization.objects.create(name="Other Org For Pending Invites Test")
        matching_invite = OrganizationInvite.objects.create(
            organization=other_org,
            target_email=self.user.email,
            created_by=self.user,
        )

        # Invite for a different email — should be ignored.
        OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="someone-else@example.com",
            created_by=self.user,
        )

        # Invite to an org the user already belongs to — should be ignored.
        OrganizationInvite.objects.create(
            organization=self.organization,
            target_email=self.user.email,
            created_by=self.user,
        )

        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        pending_invites = response.json()["pending_invites"]
        self.assertEqual(len(pending_invites), 1)
        self.assertEqual(pending_invites[0]["id"], str(matching_invite.id))
        self.assertEqual(pending_invites[0]["organization_id"], str(other_org.id))
        self.assertEqual(pending_invites[0]["organization_name"], "Other Org For Pending Invites Test")
        self.assertEqual(pending_invites[0]["target_email"], self.user.email)

    def test_current_user_pending_invites_matches_email_case_insensitively(self):
        from posthog.models import OrganizationInvite

        other_org = Organization.objects.create(name="Other Org For Pending Invites Test")
        OrganizationInvite.objects.create(
            organization=other_org,
            target_email=self.user.email.upper(),
            created_by=self.user,
        )

        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["pending_invites"]), 1)

    def test_current_user_pending_invites_excludes_expired(self):
        from posthog.constants import INVITE_DAYS_VALIDITY
        from posthog.models import OrganizationInvite

        other_org = Organization.objects.create(name="Other Org For Pending Invites Test")
        with time_machine.travel(timezone.now() - timedelta(days=INVITE_DAYS_VALIDITY + 1), tick=False):
            OrganizationInvite.objects.create(
                organization=other_org,
                target_email=self.user.email,
                created_by=self.user,
            )

        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["pending_invites"]), 0)

    def test_hedgehog_config_is_unset(self):
        self.user.hedgehog_config = None
        self.user.save()

        response = self.client.get(f"/api/users/@me/hedgehog_config/")
        assert response.status_code == status.HTTP_200_OK
        # the front end assumes it will _always_ get JSON
        assert response.json() == {}

    def test_hedgehog_config_is_set(self):
        self.user.hedgehog_config = {"a bag": "of data"}
        self.user.save()

        response = self.client.get(f"/api/users/@me/hedgehog_config/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"a bag": "of data"}

    @parameterized.expand(
        [
            ("profile", "/api/users/@me/", {"first_name": "Alex"}, "first_name", "Alex"),
            ("avatar", "/api/users/@me/hedgehog_config/", {"color": "blue"}, "hedgehog_config", {"color": "blue"}),
        ]
    )
    def test_profile_write_preserves_account_status(self, _name, url, payload, field, expected):
        self.user.is_active = False
        self.client.force_authenticate(user=self.user)

        response = self.client.patch(url, payload, format="json")

        assert response.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        assert getattr(self.user, field) == expected
        assert self.user.is_active

    def test_can_update_ui_configuration(self):
        configuration = {"version": 1, "sql_editor": {"vim_mode_enabled": True, "vimrc": "imap jj <Esc>"}}

        response = self.client.patch("/api/users/@me/", {"ui_configuration": configuration})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["ui_configuration"], configuration)
        self.user.refresh_from_db()
        self.assertEqual(self.user.ui_configuration, configuration)

    def test_cannot_update_ui_configuration_not_matching_schema(self):
        configuration_before = self.user.ui_configuration

        response = self.client.patch(
            "/api/users/@me/",
            {"ui_configuration": {"version": 1, "sql_editor": {"vim_mode_enabled": "nope"}}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "ui_configuration")
        self.user.refresh_from_db()
        self.assertEqual(self.user.ui_configuration, configuration_before)

    @parameterized.expand(
        [
            ("flag_on", True, [], True),
            ("flag_off", False, [], False),
            ("definitions_unloaded", True, None, False),
        ]
    )
    def test_users_me_includes_active_realtime_notification_types(
        self, _name: str, failure_notices: bool, definitions: list | None, expected: bool
    ) -> None:
        def evaluate(key: str, *args, only_evaluate_locally: bool = False, **kwargs) -> bool:
            if key != "messaging-failure-notices":
                return False
            if definitions is None:
                raise AssertionError("@me must not call feature_enabled before local flag definitions are loaded")
            if not only_evaluate_locally:
                raise AssertionError("@me must not wait on a remote flag request")
            return failure_notices

        self.client.force_login(self.user)
        with (
            patch("posthoganalytics.feature_flag_definitions", return_value=definitions),
            patch("posthoganalytics.feature_enabled", side_effect=evaluate),
        ):
            response = self.client.get("/api/users/@me/")
        assert response.status_code == 200
        types = response.json()["active_realtime_notification_types"]
        assert "comment_mention" in types
        assert ("messaging_workflow_failing" in types) is expected

    def _provision_organization(self, provisioned_by: ProvisionedBy | None = "organization") -> None:
        if provisioned_by == "organization":
            OrganizationProvisioning.objects.create(
                organization=self.organization, partner=OrganizationProvisioning.Partner.VERCEL
            )
        elif provisioned_by == "team":
            TeamProvisioningConfig.objects.create(team=self.team)
        elif provisioned_by in ("vercel_installation", "vercel_connectable"):
            OrganizationIntegration.objects.create(
                organization=self.organization,
                kind=OrganizationIntegration.OrganizationIntegrationKind.VERCEL,
                integration_id="icfg_test",
                config={"type": "connectable"} if provisioned_by == "vercel_connectable" else {},
            )

    @parameterized.expand(
        [
            ("unreviewed_nothing", "organization", False, False, False, False),
            ("unreviewed_pat_only", "organization", False, True, False, True),
            ("unreviewed_passkey_only", "organization", False, False, True, True),
            ("unreviewed_pat_and_passkey", "organization", False, True, True, True),
            ("unreviewed_pat_only_legacy_team_provisioning", "team", False, True, False, True),
            ("unreviewed_pat_only_legacy_vercel_installation", "vercel_installation", False, True, False, True),
            ("unreviewed_pat_only_vercel_connected_own_organization", "vercel_connectable", False, True, False, False),
            ("unreviewed_pat_and_passkey_not_provisioned", None, False, True, True, False),
            ("reviewed_pat_only", "organization", True, True, False, False),
            ("reviewed_passkey_only", "organization", True, False, True, False),
            ("reviewed_pat_and_passkey", "organization", True, True, True, False),
            ("reviewed_nothing", "organization", True, False, False, False),
        ]
    )
    def test_requires_credential_review(
        self,
        _name: str,
        provisioned_by: ProvisionedBy | None,
        reviewed: bool,
        with_key: bool,
        with_passkey: bool,
        expected: bool,
    ):
        self._provision_organization(provisioned_by)
        self.user.credentials_reviewed_at = timezone.now() if reviewed else None
        self.user.save(update_fields=["credentials_reviewed_at"])
        if with_key:
            PersonalAPIKey.objects.create(
                user=self.user,
                label="Test key",
                secure_value=hash_key_value("phx_test_value_1234567890"),
                scopes=["*"],
            )
        if with_passkey:
            WebauthnCredential.objects.create(
                user=self.user,
                label="Test passkey",
                credential_id=b"test-credential-id",
                public_key=b"test-public-key",
                algorithm=-7,
                transports=["internal"],
                verified=True,
            )
        response = self.client.get("/api/users/@me/")
        assert response.status_code == 200
        assert response.json()["requires_credential_review"] is expected

    def test_requires_credential_review_skipped_when_impersonating_via_session(self):
        self._provision_organization()
        User.objects.filter(pk=self.user.pk).update(credentials_reviewed_at=None)
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Test key",
            secure_value=hash_key_value("phx_test_value_impersonated"),
            scopes=["*"],
        )
        with patch("posthog.helpers.impersonation.is_impersonated_session", return_value=True):
            response = self.client.get("/api/users/@me/")
        assert response.status_code == 200
        assert response.json()["requires_credential_review"] is False

    def test_requires_credential_review_skipped_when_impersonating_via_oauth_token(self):
        self._provision_organization()
        User.objects.filter(pk=self.user.pk).update(credentials_reviewed_at=None)
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Test key",
            secure_value=hash_key_value("phx_test_value_impersonated_oauth"),
            scopes=["*"],
        )
        staff = User.objects.create_user(email="staff@example.com", password="x", first_name="Staff", is_staff=True)
        app = OAuthApplication.objects.create(
            name="MCP client",
            client_id="test_impersonation_client_id",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            user=self.user,
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=app,
            token="pha_test_impersonated_access_token",
            scope="user:read",
            expires=timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
            impersonated_by=staff,
        )
        self.client.logout()
        response = self.client.get("/api/users/@me/", headers={"authorization": f"Bearer {token.token}"})
        assert response.status_code == 200
        assert response.json()["requires_credential_review"] is False
        assert response.json()["is_impersonated"] is False

    @parameterized.expand(
        [
            ("one_organization", "organization", None, True),
            ("one_team", "team", None, True),
            ("two_teams", "two_teams", None, False),
            ("one_team_in_an_ip_blocked_organization", "team", "ip_restrictions", False),
            ("one_team_in_a_domain_enforcing_organization", "team", "verified_domains", False),
            ("one_team_where_member_keys_are_off", "team", "member_personal_api_keys_off", False),
        ]
    )
    @override_settings(IS_BEHIND_PROXY=False, TRUST_ALL_PROXIES=False)
    def test_me_with_a_scoped_key_hides_other_organizations_and_names_a_sole_reachable_project(
        self, _name: str, scope: str, restriction: str | None, names_the_reachable_project: bool
    ) -> None:
        other_organization, _, other_team = Organization.objects.bootstrap(self.user)
        self.user.current_team = other_team
        self.user.current_organization = other_organization
        self.user.save()
        if restriction == "ip_restrictions":
            OrganizationIPRestrictions.objects.create(
                organization=self.organization, ip_restrictions=["203.0.113.0/24"], enabled=True
            )
        elif restriction == "verified_domains":
            self.organization.enforce_verified_domains = True
            self.organization.save()
            OrganizationDomain.objects.create(
                domain="verified.example.com", organization=self.organization, verified_at=timezone.now()
            )
        elif restriction == "member_personal_api_keys_off":
            self.organization.available_product_features = [{"key": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS}]
            self.organization.members_can_use_personal_api_keys = False
            self.organization.save()
        scope_fields: dict[str, dict[str, list]] = {
            "organization": {"scoped_organizations": [str(self.organization.id)]},
            "team": {"scoped_teams": [self.team.id]},
            "two_teams": {"scoped_teams": [self.team.id, self.new_project.id]},
        }
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Scoped key",
            secure_value=hash_key_value(token),
            scopes=["user:read"],
            **scope_fields[scope],
        )
        self.client.logout()

        response = self.client.get(
            "/api/users/@me/", headers={"authorization": f"Bearer {token}"}, REMOTE_ADDR="198.51.100.7"
        )

        assert response.status_code == 200, response.content
        body = response.json()
        if names_the_reachable_project:
            assert body["team"]["id"] == self.team.id
            assert body["organization"]["id"] == str(self.organization.id)
        else:
            assert body["team"] is None
            assert body["organization"] is None
        assert str(other_organization.id) not in [organization["id"] for organization in body["organizations"]]

    def _authenticate_with_scoped_key(self, **scope: list) -> None:
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Scoped key",
            secure_value=hash_key_value(token),
            scopes=["user:read", "user:write"],
            **scope,
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_team_scoped_key_cannot_reach_a_sibling_project(self) -> None:
        sibling_team = Team.objects.create(organization=self.organization, name="Sibling")
        self._authenticate_with_scoped_key(scoped_teams=[self.team.id])

        switch = self.client.patch("/api/users/@me/", {"set_current_team": sibling_team.id}, format="json")
        self.user.current_team = sibling_team
        self.user.save()
        me = self.client.get("/api/users/@me/")

        assert switch.status_code == 400, switch.content
        assert me.status_code == 200, me.content
        assert me.json()["team"]["id"] == self.team.id
        assert [team["id"] for team in me.json()["organization"]["teams"]] == [self.team.id]

    @parameterized.expand(
        [
            ("email", lambda team_id: {"messaging_failures_disabled": {team_id: True}}),
            ("email_to_an_environment", lambda team_id: {"messaging_failures_disabled": {team_id: True}}),
            (
                "bell",
                lambda team_id: {"realtime_notifications_disabled": {"messaging_workflow_failing": {team_id: True}}},
            ),
        ]
    )
    def test_team_scoped_key_cannot_mute_workflow_failures_of_another_project(self, name, mute) -> None:
        sibling_project = Team.objects.create(organization=self.organization, name="Sibling")
        sibling_team = (
            Team.objects.create(
                organization=self.organization,
                project=sibling_project.project,
                parent_team=sibling_project,
                name="Sibling staging",
            )
            if name == "email_to_an_environment"
            else sibling_project
        )
        self._authenticate_with_scoped_key(scoped_teams=[self.team.id])

        own = self.client.patch("/api/users/@me/", {"notification_settings": mute(str(self.team.id))}, format="json")
        self.user.refresh_from_db()
        after_own = self.user.partial_notification_settings
        sibling = self.client.patch(
            "/api/users/@me/", {"notification_settings": mute(str(sibling_team.id))}, format="json"
        )

        assert own.status_code == 200, own.content
        assert sibling.status_code == 403, sibling.content
        self.user.refresh_from_db()
        assert self.user.partial_notification_settings == after_own

    def test_member_api_key_cannot_mute_workflow_failures_when_org_disables_member_keys(self) -> None:
        self.organization.available_product_features = [
            {
                "key": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS,
                "name": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS,
            }
        ]
        self.organization.members_can_use_personal_api_keys = False
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        self._authenticate_with_scoped_key(scoped_teams=[self.team.id])

        response = self.client.patch(
            "/api/users/@me/",
            {"notification_settings": {"messaging_failures_disabled": {str(self.team.id): True}}},
            format="json",
        )

        assert response.status_code == 403, response.content

    def test_scoped_key_checks_failure_notice_type_on_scoped_team_not_out_of_scope_current_team(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        self.user.current_team = other_team
        self.user.save()
        self._authenticate_with_scoped_key(scoped_teams=[self.team.id])

        with patch(
            "products.workflows.backend.facade.api.messaging_failure_notices_enabled",
            side_effect=lambda team, **_kwargs: team.id == other_team.id,
        ):
            response = self.client.get("/api/users/@me/")
        assert response.status_code == 200, response.content
        assert "messaging_workflow_failing" not in response.json()["active_realtime_notification_types"]

        with patch(
            "products.workflows.backend.facade.api.messaging_failure_notices_enabled",
            side_effect=lambda team, **_kwargs: team.id == self.team.id,
        ):
            response = self.client.get("/api/users/@me/")
        assert response.status_code == 200, response.content
        assert "messaging_workflow_failing" in response.json()["active_realtime_notification_types"]

    def test_environment_scoped_key_cannot_mute_project_with_unscoped_sibling_environment(self) -> None:
        Team.objects.create(
            organization=self.organization, project=self.project, parent_team=self.team, name="Sibling staging"
        )
        self._authenticate_with_scoped_key(scoped_teams=[self.team.id])

        response = self.client.patch(
            "/api/users/@me/",
            {"notification_settings": {"messaging_failures_disabled": {str(self.team.project_id): True}}},
            format="json",
        )

        assert response.status_code == 403, response.content

    def test_scoped_key_ignores_noop_clear_of_unmuted_other_project(self) -> None:
        sibling_team = Team.objects.create(organization=self.organization, name="Sibling")
        self._authenticate_with_scoped_key(scoped_teams=[self.team.id])

        response = self.client.patch(
            "/api/users/@me/",
            {"notification_settings": {"messaging_failures_disabled": {str(sibling_team.id): False}}},
            format="json",
        )

        assert response.status_code == 200, response.content
        self.user.refresh_from_db()
        assert (self.user.partial_notification_settings or {}).get("messaging_failures_disabled") == {}

    def test_switching_organization_with_a_team_scoped_key_picks_a_scoped_project(self) -> None:
        other_organization, _, first_team = Organization.objects.bootstrap(self.user)
        scoped_team = Team.objects.create(organization=other_organization, name="Scoped")
        self._authenticate_with_scoped_key(scoped_teams=[self.team.id, scoped_team.id])

        response = self.client.patch(
            "/api/users/@me/", {"set_current_organization": str(other_organization.id)}, format="json"
        )

        assert response.status_code == 200, response.content
        self.user.refresh_from_db()
        assert self.user.current_team_id == scoped_team.id
        assert first_team.id != scoped_team.id

    def test_scoped_key_of_a_staff_user_reaches_only_itself(self) -> None:
        self.user.is_staff = True
        self.user.save()
        other_user = create_user("other@example.com", "password12345", self.new_org)
        self._authenticate_with_scoped_key(scoped_organizations=[str(self.organization.id)])

        other = self.client.get(f"/api/users/{other_user.uuid}/")
        listed = self.client.get("/api/users/")
        integrations = self.client.get(f"/api/users/{other_user.uuid}/integrations/")

        assert other.status_code == 403, other.content
        assert integrations.status_code == 403, integrations.content
        assert listed.status_code == 200, listed.content
        assert [user["uuid"] for user in listed.json()["results"]] == [str(self.user.uuid)]

    def test_requires_credential_review_unverified_passkey(self):
        # Unverified passkeys are the realistic pre-claim attack artifact - a partner
        # session can register a credential without ever completing verification.
        self._provision_organization()
        self.user.credentials_reviewed_at = None
        self.user.save(update_fields=["credentials_reviewed_at"])
        WebauthnCredential.objects.create(
            user=self.user,
            label="Unverified passkey",
            credential_id=b"unverified-credential-id",
            public_key=b"test-public-key",
            algorithm=-7,
            transports=["internal"],
            verified=False,
        )
        response = self.client.get("/api/users/@me/")
        assert response.status_code == 200
        assert response.json()["requires_credential_review"] is True

    @parameterized.expand(
        [
            ("live_access_token", True, 1, False, False, True),
            ("live_refresh_token_only", True, -1, True, False, True),
            ("expired_access_token_only", True, -1, False, False, False),
            ("live_access_token_first_party", True, 1, False, True, False),
            ("live_refresh_token_only_first_party", True, -1, True, True, False),
            ("live_access_token_not_provisioned", False, 1, False, False, False),
            ("live_refresh_token_only_not_provisioned", False, -1, True, False, False),
        ]
    )
    def test_requires_credential_review_for_oauth_access(
        self,
        _name: str,
        provisioned: bool,
        expires_hours: int,
        with_refresh_token: bool,
        is_first_party: bool,
        expected: bool,
    ):
        if provisioned:
            self._provision_organization()
        User.objects.filter(pk=self.user.pk).update(credentials_reviewed_at=None)
        app = OAuthApplication.objects.create(
            name="Provisioning partner",
            client_id="test_credential_review_client_id",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
            is_first_party=is_first_party,
        )
        access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=app,
            token="test_credential_review_access_token",
            scope="openid",
            expires=timezone.now() + timedelta(hours=expires_hours),
        )
        if with_refresh_token:
            OAuthRefreshToken.objects.create(
                user=self.user,
                application=app,
                token="test_credential_review_refresh_token",
                access_token=access_token,
            )

        response = self.client.get("/api/users/@me/")
        assert response.status_code == 200
        assert response.json()["requires_credential_review"] is expected

    def test_credentials_review_complete_endpoint(self):
        self._provision_organization()
        User.objects.filter(pk=self.user.pk).update(credentials_reviewed_at=None)
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Test key",
            secure_value=hash_key_value("phx_test_value_1234567890"),
            scopes=["*"],
        )

        response = self.client.get("/api/users/@me/")
        assert response.json()["requires_credential_review"] is True

        response = self.client.post("/api/users/@me/credentials_review_complete/")
        assert response.status_code == 204

        refreshed = User.objects.get(pk=self.user.pk)
        assert refreshed.credentials_reviewed_at is not None

        response = self.client.get("/api/users/@me/")
        assert response.json()["requires_credential_review"] is False

        first_ts = refreshed.credentials_reviewed_at
        response = self.client.post("/api/users/@me/credentials_review_complete/")
        assert response.status_code == 204
        assert User.objects.get(pk=self.user.pk).credentials_reviewed_at == first_ts

    def test_credentials_review_complete_requires_auth(self):
        self.client.logout()
        response = self.client.post("/api/users/@me/credentials_review_complete/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_credentials_review_complete_rejects_personal_api_key_auth(self):
        # The partner-issued wildcard PAK is the thing this feature surfaces;
        # accepting it as auth here would let the attacker silently dismiss
        # their own review before the legit owner ever logs in.
        api_key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Partner-minted key",
            secure_value=hash_key_value(api_key_value),
            scopes=["*"],
        )
        User.objects.filter(pk=self.user.pk).update(credentials_reviewed_at=None)

        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key_value}")
        response = self.client.post("/api/users/@me/credentials_review_complete/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

        assert User.objects.get(pk=self.user.pk).credentials_reviewed_at is None

    def test_can_only_list_yourself(self):
        """
        At this moment only the current user can be retrieved from this endpoint.
        """
        response = self.client.get("/api/users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["uuid"], str(self.user.uuid))

        user = self._create_user("newtest@posthog.com")
        response = self.client.get(f"/api/users/{user.uuid}")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.json(),
            {
                "type": "authentication_error",
                "code": "permission_denied",
                "detail": "As a non-staff user you're only allowed to access the `@me` user instance.",
                "attr": None,
            },
        )

    def test_unauthenticated_user_cannot_fetch_endpoint(self):
        self.client.logout()
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json(), self.unauthenticated_response())

    def test_non_admin_filter_users_by_email(self):
        org = Organization.objects.create()
        team = Team.objects.create(organization=org, name="Another team")
        user = User.objects.create_and_join(
            org, "foo@bar.com", "<PASSWORD>", first_name="", level=OrganizationMembership.Level.MEMBER
        )
        user.current_team = team
        user.save(update_fields=["current_team"])

        response = self.client.get(f"/api/users/?email={user.email}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 0, "Should not return users from another orgs")

    def test_admin_filter_users_by_email(self):
        admin = User.objects.create_and_join(
            self.organization, "admin@admin.com", "pw", first_name="", level=OrganizationMembership.Level.MEMBER
        )
        admin.current_team = self.team
        admin.is_staff = True
        admin.save(update_fields=["current_team", "is_staff"])
        self.client.force_authenticate(admin)
        org = Organization.objects.create()
        team = Team.objects.create(organization=org, name="Another team")
        user = User.objects.create_and_join(
            org, "foo@bar.com", "<PASSWORD>", first_name="", level=OrganizationMembership.Level.MEMBER
        )
        user.current_team = team
        user.save(update_fields=["current_team"])

        response = self.client.get(f"/api/users/?email={user.email}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1, "Admin users should be able to list users from other orgs")
        response_user = response.json()["results"][0]
        self.assertEqual(response_user["email"], user.email)
        self.assertEqual(response_user["id"], user.id, "User id should be returned")

    # CREATING USERS

    def test_creating_users_on_this_endpoint_is_not_supported(self):
        """
        At this moment we don't support creating users on this endpoint. Refer to /api/signup or
        /api/organization/@current/members to add users.
        """
        count = User.objects.count()

        response = self.client.post("/api/users/", {"first_name": "James", "email": "test+james@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(response.json(), self.method_not_allowed_response("POST"))

        self.assertEqual(User.objects.count(), count)

    @parameterized.expand(
        [
            ("unrestricted", False, False, True),
            ("exclusive_membership", True, False, False),
            ("exclusive_membership_organization_scoped_key", True, True, None),
        ]
    )
    def test_retrieve_current_user_can_create_organization(self, _name, exclusive, scoped_key, expected):
        self.organization.available_product_features = [
            {"key": AvailableFeature.MEMBER_GOVERNANCE, "name": "Member governance"}
        ]
        self.organization.enforce_exclusive_membership = exclusive
        self.organization.save()
        if scoped_key:
            self._authenticate_with_scoped_key(scoped_organizations=[str(self.organization.id)])

        with self.is_cloud(True):
            response = self.client.get("/api/users/@me/")

        self.assertEqual(response.json()["can_create_organization"], expected)

    @parameterized.expand(
        [
            ("same_project", [False, False], 1),
            ("switched_project", [False, True], 2),
            ("switched_back_to_earlier_project", [False, True, False], 3),
        ]
    )
    @patch("posthoganalytics.capture")
    def test_retrieve_current_user_refreshes_person_properties_once_per_project(
        self, _name, use_new_project_per_request, expected_refreshes, mock_capture
    ):
        for use_new_project in use_new_project_per_request:
            if use_new_project:
                User.objects.filter(pk=self.user.pk).update(
                    current_organization=self.new_org, current_team=self.new_project
                )
            else:
                User.objects.filter(pk=self.user.pk).update(
                    current_organization=self.organization, current_team=self.team
                )
            self.client.get("/api/users/@me/")

        refreshes = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "update user properties"]
        assert len(refreshes) == expected_refreshes

    # UPDATING USER

    @patch("posthoganalytics.capture")
    def test_update_current_user(self, mock_capture):
        another_org = Organization.objects.create(name="Another Org")
        another_team = Team.objects.create(name="Another Team", organization=another_org)
        user = self._create_user("old@posthog.com", password="12345678")
        self.client.force_login(user)
        response = self.client.patch(
            "/api/users/@me/",
            {
                "first_name": "Cooper",
                "anonymize_data": True,
                "events_column_config": {"active": ["column_1", "column_2"]},
                "notification_settings": {"plugin_disabled": False},
                "has_seen_product_intro_for": {"feature_flags": True},
                "uuid": 1,  # should be ignored
                "id": 1,  # should be ignored
                "organization": str(another_org.id),  # should be ignored
                "team": str(another_team.id),  # should be ignored
                "role_at_organization": "engineering",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        self.assertNotEqual(response_data["uuid"], 1)
        self.assertEqual(response_data["first_name"], "Cooper")
        self.assertEqual(response_data["anonymize_data"], True)
        self.assertEqual(response_data["events_column_config"], {"active": ["column_1", "column_2"]})
        self.assertEqual(response_data["organization"]["id"], str(self.organization.id))
        self.assertEqual(response_data["team"]["id"], self.team.id)
        self.assertEqual(response_data["has_seen_product_intro_for"], {"feature_flags": True})
        self.assertEqual(response_data["role_at_organization"], "engineering")

        user.refresh_from_db()
        self.assertNotEqual(user.pk, 1)
        self.assertNotEqual(user.uuid, 1)
        self.assertEqual(user.first_name, "Cooper")
        self.assertEqual(user.anonymize_data, True)
        self.assertLessEqual({"plugin_disabled": False}.items(), user.notification_settings.items())
        self.assertEqual(user.has_seen_product_intro_for, {"feature_flags": True})
        self.assertEqual(user.role_at_organization, "engineering")

        # UserSerializer.to_representation also fires posthoganalytics.capture
        # for the "update user properties" identify, so use assert_any_call to
        # find the "user updated" event we actually care about here.
        mock_capture.assert_any_call(
            event="user updated",
            distinct_id=user.distinct_id,
            properties={
                "updated_attrs": [
                    "anonymize_data",
                    "events_column_config",
                    "first_name",
                    "has_seen_product_intro_for",
                    "partial_notification_settings",
                    "role_at_organization",
                ],
                "$set": mock.ANY,
            },
            groups={
                "instance": ANY,
                "organization": str(self.team.organization_id),
                "project": str(self.team.uuid),
            },
        )

    @patch("posthoganalytics.capture")
    def test_user_can_cancel_own_email_change_request(self, _mock_capture):
        self.user.pending_email = "another@email.com"
        self.user.save()

        response = self.client.patch("/api/users/cancel_email_change_request")

        response_data = response.json()
        assert response.status_code == status.HTTP_200_OK
        assert response_data["pending_email"] is None

    @patch("posthoganalytics.capture")
    def test_user_cannot_cancel_email_change_request_if_it_doesnt_exist(self, _mock_capture):
        # Fire a call to the endpoint without priming the User with a pending_email field

        response = self.client.patch("/api/users/cancel_email_change_request")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("posthoganalytics.capture")
    def test_set_scene_personalisation_for_user_dashboard_must_be_in_current_team(self, _mock_capture):
        a_third_team = Team.objects.create(name="A Third Team", organization=self.organization)

        dashboard_one = Dashboard.objects.create(team=a_third_team, name="Dashboard 1")

        response = self.client.post(
            "/api/users/@me/scene_personalisation",
            # even if someone tries to send a different user or team they are ignored
            {
                "user": 12345,
                "team": 12345,
                "dashboard": str(dashboard_one.id),
                "scene": "Person",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "Dashboard must belong to the user's current team."

    @patch("posthoganalytics.capture")
    def test_set_scene_personalisation_for_user_dashboard_must_exist(self, _mock_capture):
        response = self.client.post(
            "/api/users/@me/scene_personalisation",
            # even if someone tries to send a different user or team they are ignored
            {"user": 12345, "team": 12345, "dashboard": 12345, "scene": "Person"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "Dashboard must belong to the user's current team."

    @patch("posthoganalytics.capture")
    def test_set_scene_personalisation_for_user_must_send_dashboard(self, _mock_capture):
        response = self.client.post(
            "/api/users/@me/scene_personalisation",
            # even if someone tries to send a different user or team they are ignored
            {"user": 12345, "team": 12345, "scene": "Person"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("posthoganalytics.capture")
    def test_set_scene_personalisation_for_user_must_send_scene(self, _mock_capture):
        dashboard_one = Dashboard.objects.create(team=self.team, name="Dashboard 1")

        response = self.client.post(
            "/api/users/@me/scene_personalisation",
            # even if someone tries to send a different user or team they are ignored
            {
                "user": 12345,
                "team": 12345,
                "dashboard": str(dashboard_one.id),
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("posthoganalytics.capture")
    def test_set_scene_personalisation_for_user(self, _mock_capture):
        another_org = Organization.objects.create(name="Another Org")
        another_team = Team.objects.create(name="Another Team", organization=another_org)
        user = self._create_user("the-user@posthog.com", password="12345678")
        user.current_team = another_team
        user.save()
        self.client.force_login(user)

        dashboard_one = Dashboard.objects.create(team=another_team, name="Dashboard 1")
        dashboard_two = Dashboard.objects.create(team=another_team, name="Dashboard 2")

        self._assert_set_scene_choice(
            "Person",
            dashboard_one,
            user,
            [
                {
                    "dashboard": dashboard_one.pk,
                    "scene": "Person",
                },
            ],
        )

        self._assert_set_scene_choice(
            "Person",
            dashboard_two,
            user,
            [
                {
                    "dashboard": dashboard_two.pk,
                    "scene": "Person",
                },
            ],
        )

        self._assert_set_scene_choice(
            "Group",
            dashboard_two,
            user,
            [
                {
                    "dashboard": dashboard_two.pk,
                    "scene": "Person",
                },
                {
                    "dashboard": dashboard_two.pk,
                    "scene": "Group",
                },
            ],
        )

    def test_marking_a_product_intro_seen_keeps_the_other_keys(self):
        # The map is shared by every product intro. A write that replaced it wholesale would re-trigger
        # every other intro the user has already dismissed.
        self.user.has_seen_product_intro_for = {"session_replay": True}
        self.user.save()

        response = self.client.patch(
            "/api/users/@me/product_intro_seen",
            {"product_key": "posthog_ai_onboarding"},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"session_replay": True, "posthog_ai_onboarding": True}

    def test_marking_a_product_intro_unseen_shows_it_again(self):
        self.user.has_seen_product_intro_for = {"session_replay": True}
        self.user.save()

        response = self.client.patch(
            "/api/users/@me/product_intro_seen",
            {"product_key": "session_replay", "seen": False},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"session_replay": False}

    @parameterized.expand(
        [
            ("missing_key", {}),
            ("blank_key", {"product_key": ""}),
            ("oversized_key", {"product_key": "x" * 129}),
        ]
    )
    def test_marking_a_product_intro_seen_rejects_bad_keys(self, _name: str, payload: dict):
        # This action skips the re-auth gate, so an unbounded key would let a stolen session grow the
        # blob on the user row without ever re-authenticating.
        response = self.client.patch("/api/users/@me/product_intro_seen", payload, content_type="application/json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        self.user.refresh_from_db()
        assert not self.user.has_seen_product_intro_for

    @parameterized.expand([("user:write", 200), ("user:read", 403)])
    def test_marking_a_product_intro_seen_over_token_auth(self, scope: str, expected_status: int):
        # A custom @action resolves to no scopes unless it declares them, and `APIScopePermission` refuses
        # that outright — so without `required_scopes` every intro dismissal 403s in standalone OAuth mode,
        # which is the failure this endpoint exists to remove. Session auth skips scopes, so only a token
        # exercises this.
        key = self.create_personal_api_key_with_scopes([scope])
        self.client.logout()

        response = self.client.patch(
            "/api/users/@me/product_intro_seen",
            {"product_key": "posthog_ai_onboarding"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

        assert response.status_code == expected_status, response.content

    def test_marking_a_product_intro_seen_locks_the_row(self):
        # The whole map is rewritten on every write, so two concurrent dismissals both read the pre-merge
        # map and the later save drops the earlier key. Asserting the lock is a proxy for that race, which
        # a single-threaded test cannot reproduce.
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.patch(
                "/api/users/@me/product_intro_seen",
                {"product_key": "posthog_ai_onboarding"},
                content_type="application/json",
            )

        assert response.status_code == status.HTTP_200_OK
        locking_selects = [
            q["sql"] for q in ctx.captured_queries if "posthog_user" in q["sql"] and "FOR UPDATE" in q["sql"]
        ]
        assert locking_selects, "the merge must read the user row FOR UPDATE"

    def test_marking_a_product_intro_seen_caps_the_map(self):
        self.user.has_seen_product_intro_for = {f"product_{i}": True for i in range(MAX_PRODUCT_INTROS_SEEN)}
        self.user.save()

        response = self.client.patch(
            "/api/users/@me/product_intro_seen",
            {"product_key": "one_too_many"},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

        # A key already in the map still updates at the cap, or a full map would freeze every intro.
        assert (
            self.client.patch(
                "/api/users/@me/product_intro_seen",
                {"product_key": "product_0", "seen": False},
                content_type="application/json",
            ).status_code
            == status.HTTP_200_OK
        )

    def _assert_set_scene_choice(
        self, scene: str, dashboard: Dashboard, user: User, expected_choices: list[dict]
    ) -> None:
        response = self.client.post(
            "/api/users/@me/scene_personalisation",
            # even if someone tries to send a different user or team they are ignored
            {
                "user": 12345,
                "team": 12345,
                "dashboard": str(dashboard.id),
                "scene": scene,
            },
        )
        assert response.status_code == status.HTTP_200_OK
        response_data = response.json()
        assert response_data["uuid"] == str(user.uuid)
        assert response_data["scene_personalisation"] == expected_choices

    @patch("posthog.api.user.is_email_available", return_value=False)
    @patch("posthog.tasks.email.send_email_change_emails.delay")
    def test_no_notifications_when_user_email_is_changed_and_email_not_available(
        self, mock_send_email_change_emails, mock_is_email_available
    ):
        self.user.email = "alpha@example.com"
        self.user.save()

        response = self.client.patch(
            "/api/users/@me/",
            {
                "email": "beta@example.com",
            },
        )
        response_data = response.json()
        self.user.refresh_from_db()

        assert response.status_code == status.HTTP_200_OK
        assert response_data["email"] == "beta@example.com"
        assert self.user.email == "beta@example.com"
        mock_is_email_available.assert_called_once()
        mock_send_email_change_emails.assert_not_called()

    @patch("posthog.api.user.is_email_available", return_value=True)
    @patch("posthog.tasks.email.send_email_change_emails.delay")
    @patch("posthog.api.email_verification.send_email_verification_code")
    def test_notifications_sent_when_user_email_is_changed_and_email_available(
        self,
        mock_send_code,
        mock_send_email_change_emails,
        mock_is_email_available,
    ):
        """Test that when a user updates their email, they receive a verification code before the switch actually happens."""
        self.user.email = "alpha@example.com"
        self.user.is_email_verified = True
        self.user.save()
        with self.is_cloud(True):
            with time_machine.travel("2020-01-01T21:37:00+00:00", tick=False):
                response = self.client.patch(
                    "/api/users/@me/",
                    {
                        "email": "beta@example.com",
                    },
                )
            response_data = response.json()
            self.user.refresh_from_db()

            assert response.status_code == status.HTTP_200_OK
            assert response_data["email"] == "alpha@example.com"
            assert response_data["pending_email"] == "beta@example.com"
            assert self.user.email == "alpha@example.com"
            assert self.user.pending_email == "beta@example.com"

            mock_is_email_available.assert_called_once()
            mock_send_code.assert_called_once_with(self.user.pk, ANY, "beta@example.com")

            with time_machine.travel("2020-01-01T21:37:00+00:00", tick=False):
                response = self.client.post(
                    f"/api/users/verify_email/",
                    {"uuid": self.user.uuid, "code": mock_send_code.call_args[0][1]},
                )
            self.assertEqual(response.status_code, status.HTTP_200_OK)

            self.user.refresh_from_db()
            assert self.user.email == "beta@example.com"
            self.assertIsNone(self.user.pending_email)
            mock_is_email_available.assert_called_once()
            mock_send_email_change_emails.assert_called_once_with(
                "2020-01-01T21:37:00+00:00",
                self.user.first_name,
                "alpha@example.com",
                "beta@example.com",
            )

    def _create_bearer_token(self, credential: str) -> str:
        if credential == "key":
            return self.create_personal_api_key_with_scopes(["user:write"])
        if credential == "full_access_key":
            return self.create_personal_api_key_with_scopes(["*"])
        app = OAuthApplication.objects.create(
            name="Third-party app",
            client_id="test_identity_guard_client_id",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=app,
            token="pha_test_identity_guard_access_token",
            scope="user:write",
            expires=timezone.now() + timedelta(hours=1),
        )
        return token.token

    @parameterized.expand(
        [
            ("email", {"email": "beta@example.com", "current_password": "testpassword12345"}, "key", True, 403),
            ("password", {"password": "a_new_password", "current_password": "testpassword12345"}, "key", True, 403),
            ("taken_email", {"email": "taken@example.com"}, "key", True, 403),
            ("invalid_email", {"email": "not-an-email"}, "key", True, 403),
            ("same_email_in_other_case", {"email": "ALPHA@example.com"}, "key", True, 200),
            ("profile_field", {"first_name": "Newname"}, "key", True, 200),
            ("non_object_body", ["email", "password"], "key", True, 400),
            ("email_with_full_access_key", {"email": "beta@example.com"}, "full_access_key", True, 403),
            ("email_with_oauth_token", {"email": "beta@example.com"}, "oauth_token", True, 403),
            ("password_with_oauth_token", {"password": "a_new_password"}, "oauth_token", True, 403),
            ("first_password_on_passwordless_account", {"password": "a_new_password"}, "key", False, 403),
            (
                "first_password_on_passwordless_account_with_oauth_token",
                {"password": "a_new_password"},
                "oauth_token",
                False,
                403,
            ),
        ]
    )
    @patch("posthog.api.email_verification.send_email_verification_code")
    @patch("posthog.api.user.is_email_available", return_value=True)
    def test_token_auth_cannot_change_email_or_password(
        self,
        _name: str,
        payload: Any,
        credential: str,
        has_password: bool,
        expected_status: int,
        _mock_is_email_available,
        mock_send_code,
    ):
        self.user.email = "alpha@example.com"
        if not has_password:
            self.user.set_unusable_password()
        self.user.save()
        User.objects.create_user("taken@example.com", "pwd1234*", "Other")
        token = self._create_bearer_token(credential)
        self.client.logout()

        response = self.client.patch(
            "/api/users/@me/", payload, content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert response.status_code == expected_status, response.content
        self.user.refresh_from_db()
        assert self.user.email == "alpha@example.com"
        assert self.user.pending_email is None
        if has_password:
            assert self.user.check_password(self.CONFIG_PASSWORD)
        else:
            assert not self.user.has_usable_password()
        mock_send_code.assert_not_called()

    @parameterized.expand(
        [
            ("fresh_reauth", True, False, 200),
            ("stale_reauth", True, True, 403),
            ("passwordless_fresh_reauth", False, False, 200),
            ("passwordless_stale_reauth", False, True, 403),
        ]
    )
    @patch("posthog.api.email_verification.send_email_verification_code")
    @patch("posthog.api.user.is_email_available", return_value=True)
    def test_email_change_requires_a_fresh_reauth(
        self,
        _name: str,
        has_password: bool,
        stale: bool,
        expected_status: int,
        _mock_is_email_available,
        mock_send_code,
    ):
        self.user.email = "alpha@example.com"
        if not has_password:
            self.user.set_unusable_password()
        self.user.save()
        self.client.force_login(self.user)
        if stale:
            session = self.client.session
            session[settings.SESSION_LAST_REAUTH_AT_KEY] = time.time() - settings.SESSION_FRESH_REAUTH_AGE - 1
            session.save()

        response = self.client.patch("/api/users/@me/", {"email": "beta@example.com"})

        assert response.status_code == expected_status, response.content
        self.user.refresh_from_db()
        if expected_status == 200:
            assert self.user.pending_email == "beta@example.com"
            mock_send_code.assert_called_once()
        else:
            assert response.json()["code"] == "sensitive_action_required_reauth"
            assert self.user.pending_email is None
            mock_send_code.assert_not_called()

    @parameterized.expand(
        [
            ("email_service_available", True, True),
            ("email_service_unavailable", False, False),
        ]
    )
    @patch("posthog.api.email_verification.send_email_verification_code")
    @patch("posthog.api.user.report_user_email_change_requested")
    def test_staging_an_email_change_reports_it(
        self,
        _name: str,
        email_available: bool,
        verification_required: bool,
        mock_report,
        _mock_send_code,
    ):
        self.user.email = "alpha@example.com"
        self.user.save()

        with patch("posthog.api.user.is_email_available", return_value=email_available):
            response = self.client.patch("/api/users/@me/", {"email": "beta@example.com"})

        assert response.status_code == status.HTTP_200_OK, response.content
        mock_report.assert_called_once_with(self.user, verification_required=verification_required)

    @patch("posthog.api.user.is_email_available", return_value=True)
    @patch("posthog.api.user.report_user_email_change_requested")
    def test_an_unchanged_email_reports_nothing(self, mock_report, _mock_is_email_available):
        self.user.email = "alpha@example.com"
        self.user.save()

        response = self.client.patch("/api/users/@me/", {"email": "ALPHA@example.com", "first_name": "Newname"})

        assert response.status_code == status.HTTP_200_OK, response.content
        mock_report.assert_not_called()

    @staticmethod
    def _identity_change_refused_properties(mock_capture) -> dict:
        [properties] = [
            call.kwargs["properties"]
            for call in mock_capture.call_args_list
            if call.kwargs.get("event") == "user identity change refused"
        ]
        return properties

    @patch("posthoganalytics.capture")
    def test_refusing_a_token_identity_change_reports_the_reason(self, mock_capture):
        self.user.email = "alpha@example.com"
        self.user.save()
        key = self.create_personal_api_key_with_scopes(["user:write"])
        self.client.logout()

        response = self.client.patch(
            "/api/users/@me/",
            {"email": "beta@example.com"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert self._identity_change_refused_properties(mock_capture) == {
            "field": "email",
            "reason": "token_auth",
            "$set": ANY,
            "$ip": "127.0.0.1",
        }

    @patch("posthoganalytics.capture")
    def test_refusing_a_stale_session_email_change_reports_the_reason(self, mock_capture):
        self.user.email = "alpha@example.com"
        self.user.save()
        self.client.force_login(self.user)
        session = self.client.session
        session[settings.SESSION_LAST_REAUTH_AT_KEY] = time.time() - settings.SESSION_FRESH_REAUTH_AGE - 1
        session.save()

        response = self.client.patch("/api/users/@me/", {"email": "beta@example.com"})

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        session_key = session.session_key
        assert session_key
        assert self._identity_change_refused_properties(mock_capture) == {
            "field": "email",
            "reason": "stale_reauth",
            "$set": ANY,
            "$ip": "127.0.0.1",
            "session_public_id": str(session_public_id(session_key)),
        }

    @parameterized.expand(
        [
            ("plus_addressed", "alpha+alias@example.com", "plus_addressing_not_allowed"),
            ("lookalike_dot", "alpha@ph\uff0eexample.com", "lookalike_characters_not_allowed"),
        ]
    )
    def test_email_change_rejected_when_new_email_is_unsupported(self, _name, new_email, code):
        self.user.email = "alpha@example.com"
        self.user.save()

        response = self.client.patch("/api/users/@me/", {"email": new_email})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == code
        self.user.refresh_from_db()
        assert self.user.email == "alpha@example.com"
        assert self.user.pending_email is None

    def test_email_change_allowed_when_current_plus_addressed_email_is_unchanged(self):
        # Grandfathers legacy plus-addressed accounts, which can't edit their profile otherwise.
        self.user.email = "alpha+legacy@example.com"
        self.user.save()

        response = self.client.patch("/api/users/@me/", {"email": "alpha+legacy@example.com", "first_name": "Newname"})

        assert response.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        assert self.user.email == "alpha+legacy@example.com"
        assert self.user.first_name == "Newname"

    @parameterized.expand(
        [
            ("plus_alias", "beta+old@example.com", "beta@example.com"),
            ("gmail_dots", "beta@gmail.com", "b.e.t.a@gmail.com"),
            ("gmail_stored_dots_and_alias", "b.e.t.a+old@gmail.com", "beta@gmail.com"),
            ("googlemail", "beta@gmail.com", "b.e.t.a@googlemail.com"),
        ]
    )
    def test_email_change_rejected_when_another_account_holds_the_same_mailbox(
        self, _name: str, other_email: str, new_email: str
    ) -> None:
        self.user.email = "alpha@example.com"
        self.user.save()
        User.objects.create(email=other_email, first_name="Beta")

        response = self.client.patch("/api/users/@me/", {"email": new_email})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "unique"
        self.user.refresh_from_db()
        assert self.user.email == "alpha@example.com"
        assert self.user.pending_email is None

    @patch("posthog.api.user.is_email_available", return_value=True)
    @patch("posthog.api.email_verification.send_email_verification_code")
    def test_email_change_stages_the_normalized_address(self, mock_send_code, _mock_is_email_available):
        self.user.email = "alpha@example.com"
        self.user.save()

        response = self.client.patch("/api/users/@me/", {"email": "Beta.Gamma@Example.COM"})

        assert response.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        assert self.user.pending_email == "beta.gamma@example.com"
        assert mock_send_code.call_args[0][2] == "beta.gamma@example.com"

    def test_email_change_to_a_refused_address_reports_it(self):
        with workflows_refuses_the_recipient():
            response = self.client.patch("/api/users/@me/", {"email": "refused@example.com"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["code"] == "email_verification_code_undeliverable"

    @patch("posthog.api.user.is_email_available", return_value=False)
    def test_email_change_without_email_configured_writes_the_normalized_address(self, _mock_is_email_available):
        self.user.email = "alpha@example.com"
        self.user.save()

        response = self.client.patch("/api/users/@me/", {"email": "Beta@Example.com"})

        assert response.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        assert self.user.email == "beta@example.com"

    @patch("posthog.api.user.is_email_available", return_value=True)
    @patch("posthog.api.email_verification.send_email_verification_code")
    def test_email_edit_differing_by_a_non_ascii_capital_still_needs_verification(
        self, mock_send_code, _mock_is_email_available
    ):
        # Python lowercases `É`, so a guard that compares on `str.lower()` reads this edit as
        # unchanged and writes it straight to `email`, with no code and no SSO check.
        self.user.email = "bill@josé.example"
        self.user.save()

        response = self.client.patch("/api/users/@me/", {"email": "bill@JOSÉ.example"})

        assert response.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        assert self.user.email == "bill@josé.example"
        assert self.user.pending_email == "bill@josÉ.example"
        mock_send_code.assert_called_once()

    @parameterized.expand([("email_configured", True), ("no_email_configured", False)])
    def test_email_change_rejected_when_a_deactivated_account_holds_the_folded_address(self, _name, email_available):
        self.user.email = "alpha@example.com"
        self.user.save()
        User.objects.create(email="beta@example.com", first_name="Gone", is_active=False)

        with patch("posthog.api.user.is_email_available", return_value=email_available):
            response = self.client.patch("/api/users/@me/", {"email": "Beta@Example.com"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "unique"
        self.user.refresh_from_db()
        assert self.user.email == "alpha@example.com"
        assert self.user.pending_email is None

    @parameterized.expand(
        [
            ("plus_alias", "alpha+legacy@example.com", "alpha@example.com"),
            ("gmail_dots", "a.l.p.h.a@gmail.com", "alpha@gmail.com"),
            ("googlemail", "alpha@googlemail.com", "a.l.p.h.a@gmail.com"),
        ]
    )
    @patch("posthog.api.user.is_email_available", return_value=False)
    def test_email_change_allowed_within_own_mailbox(
        self, _name: str, current_email: str, new_email: str, _mock_is_email_available: mock.Mock
    ) -> None:
        # The collision check must skip the editor's own row, or a legacy alias holder can never clean it up.
        self.user.email = current_email
        self.user.save()

        response = self.client.patch("/api/users/@me/", {"email": new_email})

        assert response.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        assert self.user.email == new_email

    @parameterized.expand(
        [
            ("single_google", [("google-oauth2", "google-sub-1")]),
            (
                "multiple_providers",
                [
                    ("google-oauth2", "google-sub-1"),
                    ("google-oauth2", "google-sub-2"),
                    ("github", "octocat"),
                    ("gitlab", "12345"),
                ],
            ),
        ]
    )
    def test_verified_email_change_removes_social_auth_connections(self, _, social_auths: list[tuple[str, str]]):
        self.user.email = "alpha@example.com"
        self.user.is_email_verified = True
        self.user.save()

        social_auth_ids = [
            UserSocialAuth.objects.create(user=self.user, provider=provider, uid=uid).id
            for provider, uid in social_auths
        ]
        other_user = User.objects.create_user("other@example.com", "pwd1234*", "Other")
        other_user_social_auth_id = UserSocialAuth.objects.create(
            user=other_user, provider="google-oauth2", uid="other-google-sub"
        ).id
        OrganizationDomain.objects.create(
            organization=self.organization, domain="example.com", verified_at="2024-01-01T00:00:00Z"
        )
        other_organization = Organization.objects.create(name="Other")
        id_jag_bindings = {
            organization.pk: IdJagIdentity.objects.create(
                identity_provider_config=IdentityProviderConfig.objects.create(
                    organization=organization, id_jag_issuer_url="https://idp.example.com"
                ),
                issuer="https://idp.example.com",
                subject="alpha",
                user=self.user,
            )
            for organization in (self.organization, other_organization)
        }

        with (
            patch("posthog.api.user.is_email_available", return_value=True) as mock_is_email_available,
            patch("posthog.tasks.email.send_email_change_emails.delay") as mock_send_email_change_emails,
            patch("posthog.api.email_verification.send_email_verification_code") as mock_send_code,
        ):
            with self.is_cloud(True):
                response = self.client.patch(
                    "/api/users/@me/",
                    {
                        "email": "beta@example.com",
                    },
                )

            assert response.status_code == status.HTTP_200_OK
            mock_is_email_available.assert_called_once()
            mock_send_code.assert_called_once()

            response = self.client.post(
                "/api/users/verify_email/",
                {"uuid": self.user.uuid, "code": mock_send_code.call_args[0][1]},
            )
            assert response.status_code == status.HTTP_200_OK

            self.user.refresh_from_db()
            assert self.user.email == "beta@example.com"
            assert self.user.pending_email is None
            for social_auth_id in social_auth_ids:
                assert not UserSocialAuth.objects.filter(id=social_auth_id).exists()
            assert UserSocialAuth.objects.filter(id=other_user_social_auth_id).exists()
            assert not IdJagIdentity.objects.filter(pk=id_jag_bindings[self.organization.pk].pk).exists()
            assert IdJagIdentity.objects.filter(pk=id_jag_bindings[other_organization.pk].pk).exists()
            mock_send_email_change_emails.assert_called_once_with(
                ANY,
                self.user.first_name,
                "alpha@example.com",
                "beta@example.com",
            )

    @parameterized.expand(
        [
            ("current_email_enforced", "alpha@example.com", "sso_enforced_current_email"),
            ("new_email_enforced", "beta@example.com", "sso_enforced_new_email"),
        ]
    )
    @patch("posthog.api.user.is_email_available", return_value=True)
    @patch("posthog.tasks.email.send_email_change_emails.delay")
    def test_email_change_blocked_when_sso_is_enforced(
        self,
        _,
        enforced_email: str,
        expected_code: str,
        mock_send_email_change_emails,
        mock_is_email_available,
    ):
        self.user.email = "alpha@example.com"
        self.user.save()

        with patch(
            "posthog.models.organization_domain.OrganizationDomainManager.get_sso_enforcement_for_email_address",
            side_effect=lambda email, organization=None: "google-oauth2" if email == enforced_email else None,
        ):
            with self.is_cloud(True):
                response = self.client.patch("/api/users/@me/", {"email": "beta@example.com"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == expected_code
        self.user.refresh_from_db()
        assert self.user.email == "alpha@example.com"
        assert self.user.pending_email is None
        mock_send_email_change_emails.assert_not_called()

    @patch("posthog.api.user.is_email_available", return_value=True)
    @patch("posthog.api.email_verification.send_email_verification_code")
    def test_email_change_allowed_between_two_sso_enforced_domains_of_same_org(
        self,
        mock_send_code,
        mock_is_email_available,
    ):
        self.user.email = "alice@example.com"
        self.user.save()
        for domain in ("example.com", "example.org"):
            OrganizationDomain.objects.create(
                organization=self.organization,
                domain=domain,
                verified_at=timezone.now(),
                sso_enforcement="google-oauth2",
            )

        with patch(
            "posthog.models.organization_domain.OrganizationDomainManager.get_sso_enforcement_for_email_address",
            side_effect=lambda email, organization=None: (
                "google-oauth2" if email.split("@")[-1] in ("example.com", "example.org") else None
            ),
        ):
            with self.is_cloud(True):
                response = self.client.patch("/api/users/@me/", {"email": "alice@example.org"})

        assert response.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        assert self.user.pending_email == "alice@example.org"
        mock_send_code.assert_called_once()

    @patch("posthog.api.user.is_email_available", return_value=True)
    @patch("posthog.tasks.email.send_email_change_emails.delay")
    def test_email_change_blocked_to_sso_enforced_domain_of_another_org(
        self,
        mock_send_email_change_emails,
        mock_is_email_available,
    ):
        self.user.email = "alice@example.com"
        self.user.save()
        OrganizationDomain.objects.create(
            organization=self.organization,
            domain="example.com",
            verified_at=timezone.now(),
            sso_enforcement="google-oauth2",
        )
        other_org = Organization.objects.create(name="Attacker Org")
        OrganizationDomain.objects.create(
            organization=other_org,
            domain="example.net",
            verified_at=timezone.now(),
            sso_enforcement="google-oauth2",
        )

        with patch(
            "posthog.models.organization_domain.OrganizationDomainManager.get_sso_enforcement_for_email_address",
            side_effect=lambda email, organization=None: (
                "google-oauth2" if email.split("@")[-1] in ("example.com", "example.net") else None
            ),
        ):
            with self.is_cloud(True):
                response = self.client.patch("/api/users/@me/", {"email": "alice@example.net"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "sso_enforced_current_email"
        self.user.refresh_from_db()
        assert self.user.email == "alice@example.com"
        assert self.user.pending_email is None

    @patch("posthog.tasks.email.send_email_change_emails.delay")
    def test_verify_email_without_pending_email_keeps_social_auth_connections(self, mock_send_email_change_emails):
        social_auth = UserSocialAuth.objects.create(
            user=self.user,
            provider="google-oauth2",
            uid="google-sub-1",
        )

        code = issue_verification_code(self.user)
        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})

        assert response.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        assert UserSocialAuth.objects.filter(id=social_auth.id).exists()
        mock_send_email_change_emails.assert_not_called()

    @patch("posthog.api.user.login")
    @patch("posthog.tasks.email.send_email_change_emails.delay")
    def test_email_change_verification_skips_auto_login_for_sso_enforced_domain(self, _, mock_login):
        self.user.is_email_verified = True
        self.user.pending_email = "alice@example.com"
        self.user.save()
        code = issue_verification_code(self.user)

        with patch(
            "posthog.models.organization_domain.OrganizationDomainManager.get_sso_enforcement_for_email_address",
            side_effect=lambda email, organization=None: "google-oauth2" if email == "alice@example.com" else None,
        ):
            response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["requires_sso"] is True
        self.user.refresh_from_db()
        assert self.user.email == "alice@example.com"
        # No password-backend session is handed out for an SSO-enforced account; they must log in via SSO.
        mock_login.assert_not_called()

    @patch("posthog.api.user.login")
    @patch("posthog.tasks.email.send_email_change_emails.delay")
    def test_initial_email_verification_skips_auto_login_for_sso_enforced_domain(self, _, mock_login):
        self.user.email = "alice@example.com"
        self.user.pending_email = None
        self.user.save()
        code = issue_verification_code(self.user)

        with patch(
            "posthog.models.organization_domain.OrganizationDomainManager.get_sso_enforcement_for_email_address",
            side_effect=lambda email, organization=None: "google-oauth2" if email == "alice@example.com" else None,
        ):
            response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["requires_sso"] is True
        mock_login.assert_not_called()

    @patch("posthog.api.user.login")
    def test_email_verification_skips_auto_login_for_blocked_member(self, mock_login):
        # A blocked member gets their email verified but no session; only blocked admins get the
        # gated session (covered in the password login tests).
        self.client.logout()
        # The class fixture joins the user to a second organization; drop it so no organization
        # admits them and the blocked path is the one exercised.
        OrganizationMembership.objects.filter(user=self.user).exclude(organization=self.organization).delete()
        self.organization.enforce_verified_domains = True
        self.organization.save()
        OrganizationDomain.objects.create(
            domain="hogflix.com", organization=self.organization, verified_at=timezone.now()
        )

        code = issue_verification_code(self.user)
        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["requires_login"] is True
        self.user.refresh_from_db()
        assert self.user.is_email_verified is True
        mock_login.assert_not_called()

    @parameterized.expand(
        [
            ("email_configured", True, "alpha@example.com"),
            ("no_email_configured", False, "alpha@example.com"),
            # A legacy row holds the address in the case it was typed in years ago.
            ("legacy_stored_uppercase", True, "Alpha@Example.com"),
        ]
    )
    @patch("posthog.tasks.email.send_email_change_emails.delay")
    def test_no_notifications_when_user_email_is_changed_and_only_case_differs(
        self, _name, email_available, stored_email, mock_send_email_change_emails
    ):
        self.user.email = stored_email
        self.user.save()

        with patch("posthog.api.user.is_email_available", return_value=email_available) as mock_is_email_available:
            response = self.client.patch(
                "/api/users/@me/",
                {
                    "email": "ALPHA@example.com",
                },
            )
        response_data = response.json()
        self.user.refresh_from_db()

        assert response.status_code == status.HTTP_200_OK
        assert response_data["email"] == stored_email
        assert self.user.email == stored_email
        assert self.user.pending_email is None
        mock_is_email_available.assert_not_called()
        mock_send_email_change_emails.assert_not_called()

    def test_cannot_upgrade_yourself_to_staff_user(self):
        response = self.client.patch("/api/users/@me/", {"is_staff": True})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.json(),
            self.permission_denied_response("You are not a staff user, contact your instance admin."),
        )

        self.user.refresh_from_db()
        self.assertEqual(self.user.is_staff, False)

    @patch("posthoganalytics.capture")
    def test_can_update_current_organization(self, mock_capture):
        response = self.client.patch("/api/users/@me/", {"set_current_organization": str(self.new_org.id)})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["organization"]["id"], str(self.new_org.id))
        self.assertEqual(response_data["organization"]["name"], self.new_org.name)

        # Team is set too
        self.assertEqual(response_data["team"]["id"], self.new_project.id)
        self.assertEqual(response_data["team"]["name"], self.new_project.name)

        self.user.refresh_from_db()
        self.assertEqual(self.user.current_organization, self.new_org)
        self.assertEqual(self.user.current_team, self.new_project)

        mock_capture.assert_any_call(
            event="user updated",
            distinct_id=self.user.distinct_id,
            properties={"updated_attrs": ["current_organization", "current_team"], "$set": mock.ANY},
            groups={
                "instance": ANY,
                "organization": str(self.new_org.id),
                "project": str(self.new_project.uuid),
            },
        )

    @patch("posthoganalytics.capture")
    def test_can_update_current_project(self, mock_capture):
        team = Team.objects.create(name="Local Team", organization=self.new_org)
        response = self.client.patch("/api/users/@me/", {"set_current_team": team.id})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["team"]["id"], team.id)
        self.assertEqual(response_data["team"]["name"], "Local Team")

        # Org is updated too
        self.assertEqual(response_data["organization"]["id"], str(self.new_org.id))

        self.user.refresh_from_db()
        self.assertEqual(self.user.current_organization, self.new_org)
        self.assertEqual(self.user.current_team, team)

        mock_capture.assert_any_call(
            event="user updated",
            distinct_id=self.user.distinct_id,
            properties={"updated_attrs": ["current_organization", "current_team"], "$set": mock.ANY},
            groups={
                "instance": ANY,
                "organization": str(self.new_org.id),
                "project": str(team.uuid),
            },
        )

    def test_cannot_set_mismatching_org_and_team(self):
        org = Organization.objects.create(name="Isolated Org")
        first_team = Team.objects.create(name="Isolated Team", organization=org)
        team = Team.objects.create(name="Isolated Team 2", organization=org)
        self.user.join(organization=org)

        response = self.client.patch(
            "/api/users/@me/",
            {
                "set_current_team": team.id,
                "set_current_organization": self.organization.id,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Team must belong to the same organization in set_current_organization.",
                "attr": "set_current_team",
            },
        )

        self.user.refresh_from_db()
        self.assertEqual(self.user.current_team, first_team)
        self.assertEqual(self.user.current_organization, org)

    def test_cannot_switch_current_organization_into_one_that_blocks_the_member(self):
        # /api/users/@me/ is on the enforcement whitelist, so the switch must refuse on its own —
        # otherwise a blocked member could point their session back at the org that moved them off.
        blocking_org = Organization.objects.create(name="Enforcing org", enforce_verified_domains=True)
        OrganizationMembership.objects.create(organization=blocking_org, user=self.user)
        OrganizationDomain.objects.create(domain="hogflix.com", organization=blocking_org, verified_at=timezone.now())

        response = self.client.patch("/api/users/@me/", {"set_current_organization": str(blocking_org.id)})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "verified_domain_required")
        self.user.refresh_from_db()
        self.assertEqual(self.user.current_organization, self.organization)

    def test_cannot_set_an_organization_without_permissions(self):
        org = Organization.objects.create(name="Isolated Org")

        response = self.client.patch("/api/users/@me/", {"set_current_organization": org.id})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "does_not_exist",
                "detail": f"Object with id={org.id} does not exist.",
                "attr": "set_current_organization",
            },
        )

        self._assert_current_org_and_team_unchanged()

    def test_cannot_set_a_team_without_permissions(self):
        org = Organization.objects.create(name="Isolated Org")
        team = Team.objects.create(name="Isolated Team", organization=org)

        response = self.client.patch("/api/users/@me/", {"set_current_team": team.id})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "does_not_exist",
                "detail": f"Object with id={team.id} does not exist.",
                "attr": "set_current_team",
            },
        )

        self._assert_current_org_and_team_unchanged()

    def test_cannot_set_a_non_existent_org_or_team(self):
        response = self.client.patch("/api/users/@me/", {"set_current_team": 3983838})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "does_not_exist",
                "detail": f"Object with id=3983838 does not exist.",
                "attr": "set_current_team",
            },
        )

        _uuid = str(uuid.uuid4())
        response = self.client.patch("/api/users/@me/", {"set_current_organization": _uuid})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "does_not_exist",
                "detail": f"Object with id={_uuid} does not exist.",
                "attr": "set_current_organization",
            },
        )

        self._assert_current_org_and_team_unchanged()

    def test_current_team_prefer_current_organization(self):
        """
        If current_organization is set but current_team isn't (for example when a team is deleted), make sure we set the team in the current organization
        """
        org2 = Organization.objects.create(name="bla")
        OrganizationMembership.objects.create(organization=org2, user=self.user)
        team2 = Team.objects.create(organization=org2)

        # select current organization
        self.user.current_organization = org2
        self.user.current_team = None
        self.user.save()

        response = self.client.get("/api/users/@me/").json()
        self.assertEqual(response["team"]["id"], team2.pk)

    def test_team_property_does_not_save_when_no_teams_found(self):
        """
        Test that the team property doesn't trigger a save when the teams query returns None
        """
        # Create a brand new user that belongs to no organizations or teams
        new_user = User.objects.create_user(
            email="newuser@posthog.com", password="testpass123", first_name="New", last_name="User"
        )

        # Clear the cached properties to force re-evaluation
        if hasattr(new_user, "_cached_team"):
            delattr(new_user, "_cached_team")
        if hasattr(new_user, "_cached_organization"):
            delattr(new_user, "_cached_organization")

        # Now test the team property - this should not trigger a save since no teams exist
        with mock.patch.object(new_user, "save") as mock_save:
            team = new_user.team  # Property access, but it can actually perform a save

            # Verify no save was called for the team property
            mock_save.assert_not_called()

            # Verify team is None
            self.assertIsNone(team)
            self.assertIsNone(new_user.current_team)

    def test_team_property_saves_when_team_found(self):
        """
        Test that the team property does trigger a save when a team is found
        """
        # Set current organization but no current team
        self.user.current_team = None
        self.user.save()

        # Clear the cached property to force re-evaluation
        if hasattr(self.user, "_cached_team"):
            delattr(self.user, "_cached_team")

        # Mock the save method to track if it's called
        with mock.patch.object(self.user, "save") as mock_save:
            # Access the team property - this should trigger a save since a team exists
            result_team = self.user.team

            # Verify save was called with correct parameters
            mock_save.assert_called_once_with(update_fields=["current_team"])

            # Verify team is set correctly
            self.assertEqual(result_team, self.team)
            self.assertEqual(self.user.current_team, self.team)

    def test_organization_property_does_not_save_when_no_organizations_found(self):
        """
        Test that the organization property doesn't trigger a save when no organizations exist
        """
        # Create a brand new user that belongs to no organizations or teams
        new_user = User.objects.create_user(
            email="newuser2@posthog.com", password="testpass123", first_name="New", last_name="User"
        )

        # Access the organization property - this should NOT trigger a save since no organizations exist
        with mock.patch.object(new_user, "save") as mock_save:
            organization = new_user.organization

            # Verify no save was called for the organization property
            mock_save.assert_not_called()

            # Verify organization is None
            self.assertIsNone(organization)
            self.assertIsNone(new_user.current_organization)

    def test_organization_property_saves_when_organization_found(self):
        """
        Test that the organization property does trigger a save when an organization is found
        """
        # Create a new organization and add the user to it
        new_org = Organization.objects.create(name="Test Organization")
        self.user.join(organization=new_org)

        # Set current organization to None to simulate the property needing to find and set it
        self.user.current_organization = None
        self.user.save()

        # Clear the cached property to force re-evaluation
        if hasattr(self.user, "_cached_organization"):
            delattr(self.user, "_cached_organization")

        # Mock the save method to track if it's called
        with mock.patch.object(self.user, "save") as mock_save:
            # Access the organization property - this should trigger a save since an organization exists
            result_organization = self.user.organization

            # Verify save was called with correct parameters
            mock_save.assert_called_once_with(update_fields=["current_organization"])

            # Verify organization is set correctly (should be one of the user's organizations)
            self.assertIsNotNone(result_organization)
            self.assertIn(result_organization, [self.organization, new_org])
            self.assertEqual(self.user.current_organization, result_organization)

    @patch("posthoganalytics.capture")
    @patch("posthog.tasks.email.send_password_changed_email.delay")
    def test_user_can_update_password(self, mock_send_password_changed_email, mock_capture):
        user = self._create_user("bob@posthog.com", password="A12345678")
        self.client.force_login(user)

        response = self.client.patch(
            "/api/users/@me/",
            {"current_password": "A12345678", "password": "a_new_password"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["email"], "bob@posthog.com")
        self.assertNotIn("password", response_data)
        self.assertNotIn("current_password", response_data)

        # Assert session is still valid
        get_response = self.client.get("/api/users/@me/")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK)

        # Password was successfully changed
        user.refresh_from_db()
        self.assertTrue(user.check_password("a_new_password"))

        mock_capture.assert_any_call(
            event="user updated",
            distinct_id=user.distinct_id,
            properties={"updated_attrs": ["password"], "$set": mock.ANY},
            groups={
                "instance": ANY,
                "organization": str(self.team.organization_id),
                "project": str(self.team.uuid),
            },
        )

        # User can log in with new password
        response = self.client.post("/api/login", {"email": "bob@posthog.com", "password": "a_new_password"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Assert password changed email was sent
        mock_send_password_changed_email.assert_called_once_with(user.id)

    @patch("posthoganalytics.capture")
    @patch("posthog.tasks.email.send_password_changed_email.delay")
    def test_user_with_no_password_set_can_set_password(self, mock_send_password_changed_email, mock_capture):
        user = self._create_user("no_password@posthog.com", password=None)
        self.client.force_login(user)

        response = self.client.patch(
            "/api/users/@me/",
            {"password": "a_new_password"},  # note we don't send current password
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["email"], "no_password@posthog.com")
        self.assertNotIn("password", response_data)
        self.assertNotIn("current_password", response_data)

        # Assert session is still valid
        get_response = self.client.get("/api/users/@me/")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK)

        # Password was successfully changed
        user.refresh_from_db()
        self.assertTrue(user.check_password("a_new_password"))

        mock_capture.assert_any_call(
            event="user updated",
            distinct_id=user.distinct_id,
            properties={"updated_attrs": ["password"], "$set": mock.ANY},
            groups={
                "instance": ANY,
                "organization": str(self.team.organization_id),
                "project": str(self.team.uuid),
            },
        )

        # User can log in with new password
        response = self.client.post(
            "/api/login",
            {"email": "no_password@posthog.com", "password": "a_new_password"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Assert password changed email was sent
        mock_send_password_changed_email.assert_called_once_with(user.id)

    @patch("posthog.tasks.email.send_password_changed_email.delay")
    def test_user_with_unusable_password_set_can_set_password(self, mock_send_password_changed_email):
        user = self._create_user("no_password@posthog.com", password="123456789")
        user.set_unusable_password()
        user.save()
        self.client.force_login(user)

        response = self.client.patch("/api/users/@me/", {"password": "a_new_password"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Assert session is still valid
        get_response = self.client.get("/api/users/@me/")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK)

        # Password was successfully changed
        user.refresh_from_db()
        self.assertTrue(user.check_password("a_new_password"))

    @patch("posthoganalytics.capture")
    def test_cannot_update_to_insecure_password(self, mock_capture):
        response = self.client.patch(
            "/api/users/@me/",
            {"current_password": self.CONFIG_PASSWORD, "password": "123"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "This password is too short. It must contain at least 8 characters.",
                "attr": "password",
            },
        )

        # Assert session is still valid
        get_response = self.client.get("/api/users/@me/")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK)

        # Password was not changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.CONFIG_PASSWORD))
        # The GET on /api/users/@me/ fires the inline identify ("update user properties")
        # via UserSerializer.to_representation. The 4xx PATCH must NOT fire "user updated"
        # because the update was rejected.
        update_calls = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "user updated"]
        assert update_calls == []

    def test_user_cannot_update_password_without_current_password(self):
        response = self.client.patch("/api/users/@me/", {"password": "12345678"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "required",
                "detail": "This field is required when updating your password.",
                "attr": "current_password",
            },
        )

        # Password was not changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.CONFIG_PASSWORD))

    def test_user_cannot_update_password_with_incorrect_current_password(self):
        response = self.client.patch("/api/users/@me/", {"current_password": "wrong", "password": "12345678"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "incorrect_password",
                "detail": "Your current password is incorrect.",
                "attr": "current_password",
            },
        )

        # Password was not changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.CONFIG_PASSWORD))

    @patch("posthog.api.user.send_password_changed_email.delay")
    def test_user_without_password_can_set_password(self, mock_send_email):
        # Create a user without a password (e.g., SSO user)
        self.user.set_unusable_password()
        self.user.save()

        # Re-authenticate with force_login since password is now unusable
        self.client.force_login(self.user)

        # User should be able to set password without providing current_password
        # Use a strong password that meets validation requirements
        new_password = "NewSecurePassword123!"
        response = self.client.patch("/api/users/@me/", {"password": new_password})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Password should be set
        self.user.refresh_from_db()
        self.assertTrue(self.user.has_usable_password())
        self.assertTrue(self.user.check_password(new_password))

    def test_unauthenticated_user_cannot_update_anything(self):
        self.client.logout()
        response = self.client.patch(
            "/api/users/@me/",
            {
                "id": str(self.user.uuid),
                "email": "new@posthog.com",
                "password": "hijacked",
                "current_password": self.CONFIG_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json(), self.unauthenticated_response())

        self.user.refresh_from_db()
        self.assertNotEqual(self.user.email, "new@posthog.com")
        self.assertFalse(self.user.check_password("hijacked"))

    def test_user_cannot_update_password_with_incorrect_current_password_and_ratelimit_to_prevent_attacks(self):
        for _ in range(7):
            response = self.client.patch("/api/users/@me/", {"current_password": "wrong", "password": "12345678"})
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertLessEqual(
            {"attr": None, "code": "throttled", "type": "throttled_error"}.items(),
            response.json().items(),
        )

        # Password was not changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.CONFIG_PASSWORD))

    def test_no_ratelimit_for_get_requests_for_users(self):
        for _ in range(6):
            response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        for _ in range(4):
            # below rate limit, so shouldn't be throttled
            response = self.client.patch("/api/users/@me/", {"current_password": "wrong", "password": "12345678"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        for _ in range(2):
            response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        for _ in range(2):
            # finally above rate limit, so should be throttled
            response = self.client.patch("/api/users/@me/", {"current_password": "wrong", "password": "12345678"})
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_no_ratelimit_for_updates_that_are_not_password_changes(self):
        for _ in range(10):
            response = self.client.patch("/api/users/@me/", {"organization_name": "new name"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_cannot_delete_user_with_organization_memberships(self):
        user = self._create_user("activeorgmemberships@posthog.com", password="test")

        self.client.force_login(user)

        user.join(organization=self.new_org, level=OrganizationMembership.Level.MEMBER)

        assert OrganizationMembership.objects.filter(user=user, organization=self.new_org).exists()

        response = self.client.delete(f"/api/users/@me/")
        assert response.status_code == status.HTTP_409_CONFLICT

    @override_settings(
        CLOUD_DEPLOYMENT="US",
        POSTHOG_HOST="https://us.posthog.com",
        POSTHOG_PROJECT_ID=2,
        POSTHOG_USER_DELETION_API_KEY="phs_fake_deletion_key",
    )
    @responses.activate
    @patch("posthoganalytics.capture")
    def test_can_delete_user_with_no_organization_memberships(self, mock_capture):
        responses.post(
            "https://us.posthog.com/api/projects/2/persons/bulk_delete/", json={"deletion_errors": []}, status=202
        )
        user = self._create_user("noactiveorgmemberships@posthog.com", password="test")

        self.client.force_login(user)

        user.join(organization=self.new_org, level=OrganizationMembership.Level.MEMBER)

        assert OrganizationMembership.objects.filter(user=user, organization=self.new_org).exists()

        OrganizationMembership.objects.filter(user=user).delete()

        assert not OrganizationMembership.objects.filter(user=user).exists()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(f"/api/users/@me/")
            assert not responses.calls
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not User.objects.filter(uuid=user.uuid).exists()
        assert len(responses.calls) == 1
        assert responses.calls[0].request.headers["Authorization"] == "Bearer phs_fake_deletion_key"
        assert json.loads(responses.calls[0].request.body) == {
            "distinct_ids": [user.distinct_id],
            "delete_events": True,
            "delete_recordings": True,
        }

        mock_capture.assert_called_once_with(
            distinct_id=user.distinct_id,
            event="user account deleted",
            properties=mock.ANY,
        )

    def test_cannot_delete_another_user_with_no_org_memberships(self):
        user = self._create_user("deleteanotheruser@posthog.com", password="test")

        user_with_no_org_memberships = self._create_user("userwithnoorgmemberships@posthog.com", password="test")

        OrganizationMembership.objects.filter(user=user_with_no_org_memberships).delete()

        assert not OrganizationMembership.objects.filter(user=user_with_no_org_memberships).exists()

        self.client.force_login(user)

        response = self.client.delete(f"/api/users/{user_with_no_org_memberships.uuid}/")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert User.objects.filter(uuid=user_with_no_org_memberships.uuid).exists()

    def test_forbidden_to_delete_another_user_with_org_memberships(self):
        user = self._create_user("deleteanotheruser@posthog.com", password="test")

        user_with_org_memberships = self._create_user("userwithorgmemberships@posthog.com", password="test")

        assert OrganizationMembership.objects.filter(user=user_with_org_memberships).exists()

        self.client.force_login(user)

        response = self.client.delete(f"/api/users/{user_with_org_memberships.uuid}/")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert User.objects.filter(uuid=user_with_org_memberships.uuid).exists()

    def test_cannot_delete_own_user_account_with_personal_api_key(self):
        api_key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Test Delete User Account Key",
            user=self.user,
            secure_value=hash_key_value(api_key_value),
            scopes=["*"],
        )

        OrganizationMembership.objects.filter(user=self.user).delete()

        assert not OrganizationMembership.objects.filter(user=self.user).exists()

        self.client.logout()

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key_value}")
        response = self.client.delete(f"/api/users/@me/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @parameterized.expand([(True, None), (True, 123), (False, None), (False, 123)])
    @responses.activate
    def test_redirect_to_website(self, impersonated: bool, strapi_id: int | None) -> None:
        self.user.strapi_id = strapi_id
        self.user.save(update_fields=["strapi_id"])
        if impersonated:
            staff = User.objects.create_user(
                email="website-staff@example.com", password="x", first_name="Staff", is_staff=True
            )
            session = self.client.session
            session[la_settings.USER_SESSION_FLAG] = TimestampSigner().sign(str(staff.pk))
            session.save()

        responses.post(
            "https://squeak.posthog.cc/api/auth/local/register",
            json={"jwt": "website-token", "user": {"id": 456}},
        )

        response = self.client.get("/api/user/redirect_to_website?appUrl=https://posthog.com/handbook")

        self.user.refresh_from_db()
        if impersonated:
            assert response.status_code == 403
            assert "Location" not in response
            assert response.json()["detail"] == "End impersonation before signing in to posthog.com."
            assert not responses.calls
            assert self.user.strapi_id == strapi_id
        else:
            assert response.status_code == 302
            assert response["Location"].startswith("https://posthog.com/auth?userData=")
            assert self.user.strapi_id == (strapi_id or 456)
            assert len(responses.calls) == (0 if strapi_id else 1)

    def test_redirect_user_to_site_with_toolbar(self):
        self.team.app_urls = ["http://127.0.0.1:8010"]
        self.team.save()

        response = self.client.get(
            "/api/user/redirect_to_site/?userIntent=add-action&appUrl=http%3A%2F%2F127.0.0.1%3A8010"
        )
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        locationHeader = response.headers.get("location", "not found")
        self.assertIn("22apiURL%22%3A%20%22http%3A%2F%2Ftestserver%22", locationHeader)
        self.maxDiff = None
        assert (
            unquote(locationHeader)
            == 'http://127.0.0.1:8010#__posthog={"action": "ph_authorize", "token": "token123", "actionId": null, "experimentId": null, "userIntent": "add-action", "toolbarVersion": "toolbar", "apiURL": "http://testserver", "dataAttributes": ["data-attr"]}'
        )

    def test_generate_params_for_user_to_load_toolbar(self):
        self.team.app_urls = ["http://127.0.0.1:8010"]
        self.team.save()

        response = self.client.get(
            "/api/user/redirect_to_site/?userIntent=add-action&appUrl=http%3A%2F%2F127.0.0.1%3A8010&generateOnly=1"
        )
        assert response.status_code == status.HTTP_200_OK
        assert (
            unquote(response.json()["toolbarParams"])
            == '{"action": "ph_authorize", "token": "token123", "actionId": null, "experimentId": null, "userIntent": "add-action", "toolbarVersion": "toolbar", "apiURL": "http://testserver", "dataAttributes": ["data-attr"]}'
        )

    def test_generate_only_param_can_be_falsy(self):
        self.team.app_urls = ["http://127.0.0.1:8010"]
        self.team.save()

        response = self.client.get(
            "/api/user/redirect_to_site/?userIntent=add-action&appUrl=http%3A%2F%2F127.0.0.1%3A8010&generateOnly=0"
        )
        assert response.status_code == status.HTTP_302_FOUND

    def test_redirect_user_to_site_with_experiments_toolbar(self):
        self.team.app_urls = ["http://127.0.0.1:8010"]
        self.team.save()

        response = self.client.get(
            "/api/user/redirect_to_site/?userIntent=edit-experiment&experimentId=12&appUrl=http%3A%2F%2F127.0.0.1%3A8010"
        )
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        locationHeader = response.headers.get("location", "not found")
        self.assertIn("22apiURL%22%3A%20%22http%3A%2F%2Ftestserver%22", locationHeader)
        self.maxDiff = None
        self.assertEqual(
            unquote(locationHeader),
            'http://127.0.0.1:8010#__posthog={"action": "ph_authorize", "token": "token123", "actionId": null, "experimentId": "12", "userIntent": "edit-experiment", "toolbarVersion": "toolbar", "apiURL": "http://testserver", "dataAttributes": ["data-attr"]}',
        )

    def test_redirect_only_to_allowed_urls(self):
        self.team.app_urls = [
            "https://www.example.com",
            "https://*.otherexample.com",
            "https://anotherexample.com",
        ]
        self.team.save()

        def assert_allowed_url(url):
            response = self.client.get(f"/api/user/redirect_to_site/?appUrl={quote(url)}")
            location = cast(str | None, response.headers.get("location")) or ""
            self.assertEqual(response.status_code, status.HTTP_302_FOUND)
            self.assertTrue(f"{url}#__posthog=" in location)

        def assert_forbidden_url(url):
            response = self.client.get(f"/api/user/redirect_to_site/?appUrl={quote(url)}", follow=True)
            self.assertEqual(response.redirect_chain, [("/toolbar_oauth/error", 302)])
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(
                response.context["posthog_app_context"]["toolbar_oauth_error"],
                {
                    "title": "Domain not authorized",
                    "message": "The toolbar cannot load on this domain because it is not in your project's authorized URLs.",
                    "detail": (
                        f"The hostname {urlparse(url).hostname} needs to be added to your project's "
                        "authorized URLs before the toolbar can be used on this site."
                    ),
                    "links_to_authorized_urls": True,
                },
            )

        # hostnames
        assert_allowed_url("https://www.example.com")
        assert_forbidden_url("https://www.notexample.com")
        # www.anotherexample.com is equivalent to anotherexample.com
        assert_allowed_url("https://www.anotherexample.com")

        # bare domain matches www entry
        assert_allowed_url("https://example.com")

        # wildcard domains and folders
        assert_forbidden_url("https://subdomain.example.com")
        assert_allowed_url("https://subdomain.otherexample.com")
        assert_allowed_url("https://sub.subdomain.otherexample.com")

    @parameterized.expand(
        [
            ("encoded_slash", "%2F"),
            ("encoded_question_mark", "%3F"),
            ("encoded_hash", "%23"),
            ("raw_backslash", "\\"),
        ]
    )
    def test_redirect_to_site_rejects_encoded_authority_terminator(self, _name: str, terminator: str) -> None:
        self.team.app_urls = ["https://www.example.com"]
        self.team.save()

        app_url = f"https://www.example.com{terminator}@evil.example.net/"
        response = self.client.get(f"/api/user/redirect_to_site/?appUrl={quote(app_url, safe='')}", follow=True)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.redirect_chain == [("/toolbar_oauth/error", 302)]

    @parameterized.expand(
        [
            ("unterminated_ipv6_literal", "https://[::1"),
            ("nfkc_unstable_host", "https://exa℀mple.com/"),
            ("free_text", "Your session expired. Sign in again at signin.example.net"),
        ]
    )
    def test_redirect_to_site_rejects_an_unparseable_app_url(self, _name: str, app_url: str) -> None:
        self.team.app_urls = ["https://www.example.com"]
        self.team.save()

        response = self.client.get(f"/api/user/redirect_to_site/?appUrl={quote(app_url, safe='')}", follow=True)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.redirect_chain == [("/toolbar_oauth/error", 302)]
        assert response.context["posthog_app_context"]["toolbar_oauth_error"]["detail"] is None

    @parameterized.expand([("http", "http%3A%2F%2Fwww.example.com"), ("https", "https%3A%2F%2Fwww.example.com")])
    def test_redirect_to_site_accepts_a_fully_encoded_app_url(self, _name: str, encoded: str) -> None:
        # Some browsers encode the whole redirect target (#23504). The redirect has to go to the
        # decoded form, so the URL that passed the allowlist is the URL the browser resolves.
        self.team.app_urls = ["https://www.example.com"]
        self.team.save()

        response = self.client.get(f"/api/user/redirect_to_site/?appUrl={quote(encoded, safe='')}")

        assert response.status_code == status.HTTP_302_FOUND
        location = response.headers["location"]
        assert location.startswith("http")
        assert urlparse(location).hostname == "www.example.com"

    @patch("posthog.api.user.secrets.token_urlsafe")
    @patch("posthog.api.user.get_flags_from_service")
    def test_prepare_toolbar_preloaded_flags_with_feature_flags(self, mock_get_flags, patched_token):
        """Test that prepare_toolbar_preloaded_flags creates a cache entry with feature flags"""
        from django.core.cache import cache

        from products.feature_flags.backend.models.feature_flag import FeatureFlag

        patched_token.return_value = "test-cache-key-123"

        # Mock the Rust service V2 response format
        mock_get_flags.return_value = {
            "flags": {
                "test-flag-1": {"enabled": True, "variant": None},
                "test-flag-2": {"enabled": True, "variant": "test-variant"},
            }
        }

        # Create some feature flags
        FeatureFlag.objects.create(team=self.team, key="test-flag-1", created_by=self.user)
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag-2",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100, "variant": "test-variant"}]},
        )

        response = self.client.post(
            "/api/user/prepare_toolbar_preloaded_flags/", {"distinct_id": "user123"}, content_type="application/json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Should return cache key and flag count
        self.assertIn("key", data)
        self.assertIn("flag_count", data)
        self.assertEqual(data["key"], "test-cache-key-123")
        self.assertGreater(data["flag_count"], 0)

        # Verify flags are cached with security metadata
        cached_data = cache.get(f"toolbar_flags_{data['key']}")
        self.assertIsNotNone(cached_data)
        self.assertIn("feature_flags", cached_data)
        self.assertIn("team_id", cached_data)
        self.assertEqual(cached_data["team_id"], self.team.id)
        self.assertIn("test-flag-1", cached_data["feature_flags"])
        self.assertIn("test-flag-2", cached_data["feature_flags"])

    @patch("posthog.api.user.get_flags_from_service")
    def test_prepare_toolbar_preloaded_flags_passes_internal_request_token(self, mock_get_flags):
        """The toolbar prep handler is internal PostHog traffic, not customer SDK
        traffic — it must forward INTERNAL_REQUEST_TOKEN so the Rust service skips
        the per-team billing limiter."""
        mock_get_flags.return_value = {"flags": {}}

        with self.settings(INTERNAL_REQUEST_TOKEN="test-internal-token"):
            response = self.client.post(
                "/api/user/prepare_toolbar_preloaded_flags/",
                {"distinct_id": "user123"},
                content_type="application/json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_get_flags.call_args.kwargs["internal_request_token"], "test-internal-token")

    def test_get_toolbar_preloaded_flags_retrieves_from_cache(self):
        """Test that get_toolbar_preloaded_flags retrieves flags from cache"""
        from django.core.cache import cache

        # Set up cached flags with metadata
        test_flags = {"flag1": True, "flag2": "variant-a", "flag3": False}
        cache_data = {"feature_flags": test_flags, "team_id": self.team.id}
        cache_key = "toolbar_flags_test-key-456"
        cache.set(cache_key, cache_data, timeout=300)

        response = self.client.get("/api/user/get_toolbar_preloaded_flags/?key=test-key-456")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["featureFlags"], test_flags)

    def test_get_toolbar_preloaded_flags_returns_404_for_missing_key(self):
        """Test that get_toolbar_preloaded_flags returns 404 for expired/missing cache key"""
        response = self.client.get("/api/user/get_toolbar_preloaded_flags/?key=nonexistent-key")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertIn("error", response.json())

    def test_get_toolbar_preloaded_flags_prevents_cross_team_access(self):
        """Test that users cannot access flags from other teams"""
        from django.core.cache import cache

        # Create flags for a different team
        other_team = Team.objects.create(name="Other Team", organization=self.organization)
        test_flags = {"secret-flag": True}
        cache_data = {"feature_flags": test_flags, "team_id": other_team.id}
        cache_key = "toolbar_flags_test-key-789"
        cache.set(cache_key, cache_data, timeout=300)

        # Try to access with current user (who belongs to self.team, not other_team)
        response = self.client.get("/api/user/get_toolbar_preloaded_flags/?key=test-key-789")

        # Should be forbidden
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("error", response.json())

    def test_redirect_to_site_with_toolbar_flags_key(self):
        self.team.app_urls = ["http://127.0.0.1:8010"]
        self.team.save()

        response = self.client.get(
            "/api/user/redirect_to_site/?userIntent=add-action&appUrl=http%3A%2F%2F127.0.0.1%3A8010&toolbarFlagsKey=test-key-789"
        )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        location_header = response.headers.get("location", "not found")

        # Verify toolbarFlagsKey is in the redirect URL params
        self.assertIn("toolbarFlagsKey", unquote(location_header))
        self.assertIn("test-key-789", unquote(location_header))

        # Verify the full params structure
        decoded_location = unquote(location_header)
        self.assertIn('"toolbarFlagsKey": "test-key-789"', decoded_location)

    def test_user_cannot_update_protected_fields(self):
        self.user.is_staff = False
        self.user.save()
        fields = {
            "date_joined": "2021-01-01T00:00:00Z",
            "uuid": str(uuid.uuid4()),
            "distinct_id": "distinct_id",
            "pending_email": "changed@example.com",
            "type": UserType.SERVICE_ACCOUNT,
            "is_email_verified": True,
        }

        initial_user = self.client.get("/api/users/@me/").json()

        for field, value in fields.items():
            response = self.client.patch("/api/users/@me/", {field: value})
            assert response.json()[field] == initial_user[field], (
                f"Updating field '{field}' to '{value}' worked when it shouldn't! Was {initial_user[field]} and is now {response.json()[field]}"
            )

    @parameterized.expand(
        [
            ({"mobile_push_chat_enabled": True}, True, False),
            ({"mobile_push_loops_enabled": True}, False, True),
            ({"mobile_push_tasks_enabled": True}, True, True),
            ({"mobile_push_tasks_enabled": True, "mobile_push_loops_enabled": False}, True, False),
        ]
    )
    def test_notification_settings_preserve_legacy_opt_outs_and_feature_independence(
        self, update: dict[str, bool], chat: bool, loops: bool
    ) -> None:
        self.user.partial_notification_settings = {"mobile_push_tasks_enabled": False}
        self.user.save(update_fields=["partial_notification_settings"])
        current = self.client.get("/api/users/@me/").json()["notification_settings"]
        self.assertFalse(current["mobile_push_chat_enabled"])
        self.assertFalse(current["mobile_push_loops_enabled"])
        response = self.client.patch("/api/users/@me/", {"notification_settings": update})
        self.assertEqual(response.status_code, 200)
        saved = response.json()["notification_settings"]
        self.assertEqual(saved["mobile_push_chat_enabled"], chat)
        self.assertEqual(saved["mobile_push_loops_enabled"], loops)
        self.user.refresh_from_db()
        self.assertEqual(self.user.notification_settings["mobile_push_chat_enabled"], chat)
        self.assertEqual(self.user.notification_settings["mobile_push_loops_enabled"], loops)

    def test_can_update_notification_settings(self):
        response = self.client.patch(
            "/api/users/@me/",
            {
                "notification_settings": {
                    "plugin_disabled": False,
                    "mobile_push_tasks_enabled": False,
                    "discussions_mentioned": False,
                    "error_tracking_issue_assigned": False,
                    "project_weekly_digest_disabled": {123: True},
                    "all_weekly_digest_disabled": True,
                    "data_pipeline_error_threshold": 0.1,
                    "materialized_view_sync_failed": True,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(
            response_data["notification_settings"],
            {
                "plugin_disabled": False,
                "discussions_mentioned": False,
                "task_comments_slack_dm": True,
                "mobile_push_enabled": True,
                "mobile_push_tasks_enabled": False,
                "mobile_push_reports_enabled": True,
                "mobile_push_report_updates_enabled": True,
                "mobile_push_chat_enabled": False,
                "mobile_push_loops_enabled": False,
                "mobile_push_chat_attention_enabled": True,
                "mobile_push_chat_mentions_enabled": True,
                "mobile_push_chat_replies_enabled": True,
                "mobile_push_chat_completions_enabled": True,
                "mobile_push_chat_pr_outcomes_enabled": True,
                "mobile_push_report_attention_enabled": True,
                "mobile_push_report_completions_enabled": True,
                "mobile_push_report_pr_ready_enabled": True,
                "mobile_push_report_pr_outcomes_enabled": True,
                "mobile_push_snooze_enabled": True,
                "project_weekly_digest_disabled": {"123": True},  # Note: JSON converts int keys to strings
                "all_weekly_digest_disabled": True,
                "error_tracking_issue_assigned": False,
                "error_tracking_weekly_digest": True,
                "data_pipeline_error_threshold": 0.1,
                "project_api_key_exposed": True,
                "ai_evaluation_disabled": True,
                "workflow_suggestions": True,
                "materialized_view_sync_failed": True,
                "materialized_view_sync_failed_daily": True,
                "materialized_view_sync_failed_immediate": False,
                "web_analytics_weekly_digest": True,
                "data_catalog_weekly_digest": True,
                "approval_requested": True,
                "approval_resolved": True,
                "organization_member_join_email_disabled": {},
                "realtime_notifications_disabled": {},
                "pipeline_notifications_disabled": {},
            },
        )

        self.user.refresh_from_db()
        self.assertEqual(
            self.user.partial_notification_settings,
            {
                "plugin_disabled": False,
                "discussions_mentioned": False,
                "task_comments_slack_dm": True,
                "mobile_push_enabled": True,
                "mobile_push_tasks_enabled": False,
                "mobile_push_reports_enabled": True,
                "mobile_push_report_updates_enabled": True,
                "mobile_push_chat_enabled": False,
                "mobile_push_loops_enabled": False,
                "mobile_push_chat_attention_enabled": True,
                "mobile_push_chat_mentions_enabled": True,
                "mobile_push_chat_replies_enabled": True,
                "mobile_push_chat_completions_enabled": True,
                "mobile_push_chat_pr_outcomes_enabled": True,
                "mobile_push_report_attention_enabled": True,
                "mobile_push_report_completions_enabled": True,
                "mobile_push_report_pr_ready_enabled": True,
                "mobile_push_report_pr_outcomes_enabled": True,
                "mobile_push_snooze_enabled": True,
                "project_weekly_digest_disabled": {"123": True},
                "all_weekly_digest_disabled": True,
                "error_tracking_issue_assigned": False,
                "error_tracking_weekly_digest": True,
                "data_pipeline_error_threshold": 0.1,
                "project_api_key_exposed": True,
                "ai_evaluation_disabled": True,
                "workflow_suggestions": True,
                "materialized_view_sync_failed": True,
                "materialized_view_sync_failed_daily": True,
                "materialized_view_sync_failed_immediate": False,
                "web_analytics_weekly_digest": True,
                "data_catalog_weekly_digest": True,
                "approval_requested": True,
                "approval_resolved": True,
                "organization_member_join_email_disabled": {},
                "realtime_notifications_disabled": {},
                "pipeline_notifications_disabled": {},
            },
        )

    @parameterized.expand([("project_weekly_digest_disabled",), ("messaging_failures_disabled",)])
    def test_notification_settings_project_settings_are_merged_not_replaced(self, key):
        # First update
        response = self.client.patch("/api/users/@me/", {"notification_settings": {key: {123: True}}})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Second update with different project
        response = self.client.patch("/api/users/@me/", {"notification_settings": {key: {456: True}}})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_data = response.json()
        self.assertEqual(response_data["notification_settings"][key], {"123": True, "456": True})

    @parameterized.expand(
        [
            ("namespaced", "hog_flow:1"),
            ("leading_zero", "00123"),
            ("superscript_digit", "\u00b2"),
            ("past_the_int_conversion_limit", "9" * 5000),
            ("above_bigint_max", str(2**63)),
        ]
    )
    def test_messaging_failures_disabled_rejects_keys_that_are_not_project_ids(self, _name, key):
        for payload in (
            {"messaging_failures_disabled": {key: True}},
            {"realtime_notifications_disabled": {"messaging_workflow_failing": {key: True}}},
        ):
            response = self.client.patch("/api/users/@me/", {"notification_settings": payload}, format="json")

            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["code"], "invalid_input")

    @parameterized.expand(
        [
            ("email", lambda entries: {"messaging_failures_disabled": entries}),
            ("bell", lambda entries: {"realtime_notifications_disabled": {"messaging_workflow_failing": entries}}),
        ]
    )
    def test_workflow_mute_maps_reject_oversized_incoming_payloads(self, _name, build_payload):
        entries = {str(i + 1): False for i in range(MAX_MESSAGING_FAILURE_PROJECTS + 1)}

        response = self.client.patch(
            "/api/users/@me/", {"notification_settings": build_payload(entries)}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "invalid_input")

    def test_unmuting_a_project_frees_a_slot_in_the_failure_mute_map(self):
        self.user.partial_notification_settings = {
            "messaging_failures_disabled": {str(i + 1): True for i in range(MAX_MESSAGING_FAILURE_PROJECTS)}
        }
        self.user.save()
        newcomer = str(MAX_MESSAGING_FAILURE_PROJECTS + 1)

        response = self.client.patch(
            "/api/users/@me/",
            {"notification_settings": {"messaging_failures_disabled": {"1": False, newcomer: True}}},
            format="json",
        )

        assert response.status_code == 200, response.content
        stored = response.json()["notification_settings"]["messaging_failures_disabled"]
        assert "1" not in stored and stored[newcomer] is True

    def test_notification_settings_organization_member_join_settings_are_merged_not_replaced(self):
        # First update
        response = self.client.patch(
            "/api/users/@me/",
            {
                "notification_settings": {
                    "organization_member_join_email_disabled": {"00000000-0000-0000-0000-000000000001": True}
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Second update with different organization
        response = self.client.patch(
            "/api/users/@me/",
            {
                "notification_settings": {
                    "organization_member_join_email_disabled": {"00000000-0000-0000-0000-000000000002": True}
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_data = response.json()
        self.assertEqual(
            response_data["notification_settings"]["organization_member_join_email_disabled"],
            {
                "00000000-0000-0000-0000-000000000001": True,
                "00000000-0000-0000-0000-000000000002": True,
            },
        )

    def test_notification_settings_default_includes_realtime_disabled_empty_dict(self):
        user = self._create_user("rt-defaults@test.com")
        assert user.notification_settings["realtime_notifications_disabled"] == {}

    def test_realtime_notifications_disabled_accepts_valid_payload(self):
        self.client.force_login(self.user)
        response = self.client.patch(
            "/api/users/@me/",
            {
                "notification_settings": {
                    "realtime_notifications_disabled": {"comment_mention": {str(self.team.id): True}}
                }
            },
            format="json",
        )
        assert response.status_code == 200, response.json()
        self.user.refresh_from_db()
        assert self.user.partial_notification_settings is not None
        assert self.user.partial_notification_settings["realtime_notifications_disabled"] == {
            "comment_mention": {str(self.team.id): True}
        }

    @parameterized.expand(
        [
            ("unknown_type", {"made_up_type": {"1": True}}, "Unknown notification type"),
            ("non_bool_value", {"comment_mention": {"1": "yes"}}, "must be boolean"),
            ("non_dict_top_level", "not_a_dict", "must be a dict"),
            ("non_dict_inner", {"comment_mention": "not_a_dict"}, "must be a dict of team_id"),
        ]
    )
    def test_realtime_notifications_disabled_rejects_invalid_payload(self, _name, payload, expected_message_substr):
        self.client.force_login(self.user)
        response = self.client.patch(
            "/api/users/@me/",
            {"notification_settings": {"realtime_notifications_disabled": payload}},
            format="json",
        )
        assert response.status_code == 400, response.json()
        assert expected_message_substr in response.json()["detail"], response.json()

    def test_realtime_notifications_disabled_false_overwrites_true_for_same_pair(self):
        self.user.partial_notification_settings = {"realtime_notifications_disabled": {"comment_mention": {"1": True}}}
        self.user.save()
        self.client.force_login(self.user)
        response = self.client.patch(
            "/api/users/@me/",
            {"notification_settings": {"realtime_notifications_disabled": {"comment_mention": {"1": False}}}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        self.user.refresh_from_db()
        assert self.user.partial_notification_settings is not None
        assert self.user.partial_notification_settings["realtime_notifications_disabled"] == {
            "comment_mention": {"1": False}
        }

    def test_realtime_notifications_disabled_two_level_merge_preserves_other_pairs(self):
        self.user.partial_notification_settings = {
            "realtime_notifications_disabled": {
                "comment_mention": {"7": True, "8": True},
                "alert_firing": {"7": True},
            }
        }
        self.user.save()
        self.client.force_login(self.user)
        response = self.client.patch(
            "/api/users/@me/",
            {"notification_settings": {"realtime_notifications_disabled": {"comment_mention": {"9": True}}}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        self.user.refresh_from_db()
        assert self.user.partial_notification_settings is not None
        assert self.user.partial_notification_settings["realtime_notifications_disabled"] == {
            "comment_mention": {"7": True, "8": True, "9": True},
            "alert_firing": {"7": True},
        }

    @parameterized.expand(
        [
            ("bool_scalar", "all_weekly_digest_disabled", False),
            ("plugin_disabled_bool", "plugin_disabled", True),
            ("project_dict", "project_weekly_digest_disabled", {"99": True}),
            ("org_dict", "organization_member_join_email_disabled", {"00000000-0000-0000-0000-000000000099": True}),
            ("realtime_two_level_dict", "realtime_notifications_disabled", {"comment_mention": {"99": True}}),
            ("float_threshold", "data_pipeline_error_threshold", 0.99),
        ]
    )
    def test_partial_notification_settings_patch_preserves_unrelated_keys(self, _name, patched_key, patched_value):
        # Pre-seed every key with a non-default value so any clobber is visible.
        pre_seeded = {
            "plugin_disabled": False,
            "error_tracking_issue_assigned": False,
            "discussions_mentioned": False,
            "project_weekly_digest_disabled": {"1": True, "2": True},
            "all_weekly_digest_disabled": True,
            "data_pipeline_error_threshold": 0.42,
            "project_api_key_exposed": False,
            "materialized_view_sync_failed": True,
            "web_analytics_weekly_digest": False,
            "organization_member_join_email_disabled": {"00000000-0000-0000-0000-000000000001": True},
            "realtime_notifications_disabled": {"comment_mention": {"1": True}},
        }
        self.user.partial_notification_settings = pre_seeded
        self.user.save()
        self.client.force_login(self.user)

        response = self.client.patch(
            "/api/users/@me/",
            {"notification_settings": {patched_key: patched_value}},
            format="json",
        )

        assert response.status_code == 200, response.json()
        self.user.refresh_from_db()
        assert self.user.partial_notification_settings is not None
        for unrelated_key, original_value in pre_seeded.items():
            if unrelated_key == patched_key:
                continue
            assert self.user.partial_notification_settings[unrelated_key] == original_value, (
                f"Patching {patched_key!r} clobbered {unrelated_key!r}"
            )

    def test_pipeline_notifications_rejects_malformed_pipeline_ids(self):
        for bad_key in [
            "<script>alert(1)</script>",
            "random_garbage_key",
            "hog_function:",
            "hog_function:not a uuid",
            "unknown_type:abc",
            "",
        ]:
            response = self.client.patch(
                "/api/users/@me/",
                {"notification_settings": {"pipeline_notifications_disabled": {bad_key: True}}},
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, f"key {bad_key!r} was accepted")
            self.assertEqual(response.json()["code"], "invalid_input")

    def test_pipeline_notifications_accepts_valid_pipeline_ids(self):
        for good_key in [
            "hog_function:019dcf05-db1d-0000-682a-935c8e1ad2c9",
            "batch_export:019dcf05-dac4-0000-07d4-cf53026deba6",
            "plugin_config:42",
        ]:
            response = self.client.patch(
                "/api/users/@me/",
                {"notification_settings": {"pipeline_notifications_disabled": {good_key: True}}},
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, f"key {good_key!r} was rejected")

    @parameterized.expand(
        [
            ("pipeline_notifications_disabled", MAX_PIPELINE_NOTIFICATIONS, "hog_function:fake-{}", "more than"),
            (
                "messaging_failures_disabled",
                MAX_MESSAGING_FAILURE_PROJECTS,
                "{}",
                "You can turn off messaging failure emails for at most 1,000 projects.",
            ),
        ]
    )
    def test_notification_maps_cap_total_entries(self, key, cap, key_format, expected_detail):
        too_many = {key_format.format(i + 1): True for i in range(cap + 1)}
        response = self.client.patch(
            "/api/users/@me/",
            {"notification_settings": {key: too_many}},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(expected_detail, response.json()["detail"])

    def test_invalid_notification_settings_returns_error(self):
        response = self.client.patch("/api/users/@me/", {"notification_settings": {"invalid_key": True}})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Key invalid_key is not valid as a key for notification settings",
                "attr": "notification_settings",
            },
        )

    def test_notification_settings_wrong_type_returns_error(self):
        response = self.client.patch(
            "/api/users/@me/",
            {
                "notification_settings": {
                    "project_weekly_digest_disabled": {"123": "not a boolean"}  # This should be True or False
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Notification setting values must be boolean, got <class 'str'> instead",
                "attr": "notification_settings",
            },
        )

    def test_can_disable_all_notifications(self):
        response = self.client.patch("/api/users/@me/", {"notification_settings": {"all_weekly_digest_disabled": True}})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(
            response_data["notification_settings"],
            {
                "plugin_disabled": True,  # Default value
                "discussions_mentioned": True,  # Default value
                "task_comments_slack_dm": True,
                "mobile_push_enabled": True,
                "mobile_push_tasks_enabled": True,
                "mobile_push_reports_enabled": True,
                "mobile_push_report_updates_enabled": True,
                "mobile_push_chat_enabled": True,
                "mobile_push_loops_enabled": True,
                "mobile_push_chat_attention_enabled": True,
                "mobile_push_chat_mentions_enabled": True,
                "mobile_push_chat_replies_enabled": True,
                "mobile_push_chat_completions_enabled": True,
                "mobile_push_chat_pr_outcomes_enabled": True,
                "mobile_push_report_attention_enabled": True,
                "mobile_push_report_completions_enabled": True,
                "mobile_push_report_pr_ready_enabled": True,
                "mobile_push_report_pr_outcomes_enabled": True,
                "mobile_push_snooze_enabled": True,
                "project_weekly_digest_disabled": {},  # Default value
                "all_weekly_digest_disabled": True,
                "error_tracking_issue_assigned": True,  # Default value
                "error_tracking_weekly_digest": True,  # Default value
                "data_pipeline_error_threshold": 0.01,  # Default value
                "project_api_key_exposed": True,  # Default value
                "ai_evaluation_disabled": True,  # Default value
                "workflow_suggestions": True,  # Default value
                "materialized_view_sync_failed": False,  # Default value
                "materialized_view_sync_failed_daily": True,  # Default value
                "materialized_view_sync_failed_immediate": False,  # Default value
                "web_analytics_weekly_digest": True,  # Default value
                "data_catalog_weekly_digest": True,  # Default value
                "approval_requested": True,  # Default value
                "approval_resolved": True,  # Default value
                "organization_member_join_email_disabled": {},  # Default value
                "realtime_notifications_disabled": {},  # Default value
                "pipeline_notifications_disabled": {},  # Default value
            },
        )


class TestUserUIConfigurationValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("not_an_object", ["version"]),
            ("missing_version", {"sql_editor": {}}),
            ("non_boolean_vim_mode", {"version": 1, "sql_editor": {"vim_mode_enabled": "nope"}}),
            ("non_string_vimrc", {"version": 1, "sql_editor": {"vimrc": ["imap jj <Esc>"]}}),
            ("vimrc_too_long", {"version": 1, "sql_editor": {"vimrc": "x" * 10001}}),
            ("unknown_analytics_list_sort", {"version": 1, "analytics_list": {"default_sort": "name"}}),
            ("unknown_analytics_list_key", {"version": 1, "analytics_list": {"columns": ["owner"]}}),
            ("non_boolean_hide_insights", {"version": 1, "analytics_list": {"hide_insights": "nope"}}),
            ("non_list_ticket_sidebar_order", {"version": 1, "ticket_sidebar": {"order": "activity"}}),
            (
                "non_boolean_session_replay_filter_test_accounts",
                {"version": 1, "session_replay": {"filter_test_accounts": "nope"}},
            ),
            (
                "coercible_string_session_replay_filter_test_accounts",
                {"version": 1, "session_replay": {"filter_test_accounts": "false"}},
            ),
            (
                "coercible_int_session_replay_filter_test_accounts",
                {"version": 1, "session_replay": {"filter_test_accounts": 1}},
            ),
        ]
    )
    def test_invalid_ui_configuration_is_rejected(self, _name, value):
        serializer = UserSerializer(data={"ui_configuration": value}, partial=True)

        self.assertFalse(serializer.is_valid())
        self.assertIn("ui_configuration", serializer.errors)

    @parameterized.expand(
        [
            ("null", None),
            ("minimal", {"version": 1}),
            ("unknown_top_level_key", {"version": 1, "surprise": True}),
            (
                "analytics_list",
                {"version": 1, "analytics_list": {"hide_insights": True, "default_sort": "-created_at"}},
            ),
            ("session_replay", {"version": 1, "session_replay": {"filter_test_accounts": False}}),
            (
                # A layout can name a widget that a later release removed. Rejecting it would block every later save.
                "ticket_sidebar_with_removed_widget",
                {
                    "version": 1,
                    "ticket_sidebar": {"order": ["removed_widget", "activity"], "hidden": ["removed_widget"]},
                },
            ),
            (
                # Sidebar settings an older client stored. Rejecting them would block every later save.
                "stored_sidebar_settings",
                {
                    "version": 1,
                    "sidebar": {
                        "sections": {"project": {"visible": True}, "recents": {}, "my_tools": {"visible": False}},
                        "items": {
                            "home": {"visible": False},
                            "inbox": {"visible": False},
                            "data": {"visible": False},
                            "files": {"visible": False},
                            "tools": {"visible": False},
                            "starred": {"visible": False},
                            "notifications": {"visible": False},
                            "help": {"visible": False},
                        },
                    },
                },
            ),
            (
                "sql_editor",
                {
                    "version": 1,
                    "sql_editor": {"vim_mode_enabled": True, "vimrc": "imap jj <Esc>\nset cursorblink"},
                },
            ),
        ]
    )
    def test_valid_ui_configuration_is_accepted(self, _name, value):
        serializer = UserSerializer(data={"ui_configuration": value}, partial=True)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["ui_configuration"], value)


@pytest.mark.ee
class TestToolbarAccessControl(APIBaseTest):
    """The toolbar launch endpoints must respect the `toolbar` resource's access control."""

    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.team.app_urls = ["http://127.0.0.1:8010"]
        self.team.save()

    def _deny_toolbar_access(self):
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="toolbar",
            resource_id=None,
            access_level="none",
            organization_member=membership,
        )

    def test_redirect_to_site_denied_without_toolbar_access(self):
        self._deny_toolbar_access()

        response = self.client.get("/api/user/redirect_to_site/?appUrl=http%3A%2F%2F127.0.0.1%3A8010")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @parameterized.expand(
        [
            ("cloud_feature_absent", True, [], False),
            (
                "cloud_feature_available",
                True,
                [{"key": AvailableFeature.TOOLBAR_HEATMAPS, "name": AvailableFeature.TOOLBAR_HEATMAPS}],
                True,
            ),
            ("self_hosted_feature_absent", False, [], True),
        ]
    )
    def test_get_toolbar_entitlements_reflects_org_features(self, _name, cloud, extra_features, expected):
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            *extra_features,
        ]
        self.organization.save()

        with self.is_cloud(cloud):
            response = self.client.get("/api/user/toolbar_entitlements/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["entitlements"]["toolbar_heatmaps"], expected)

    @parameterized.expand([("toolbar_access", status.HTTP_403_FORBIDDEN), ("session", status.HTTP_401_UNAUTHORIZED)])
    def test_get_toolbar_entitlements_denied_without_required_access(self, missing_access: str, expected: int) -> None:
        if missing_access == "session":
            self.client.logout()
        else:
            self._deny_toolbar_access()

        response = self.client.get("/api/user/toolbar_entitlements/")

        self.assertEqual(response.status_code, expected)

    def test_redirect_to_site_allowed_with_default_access(self):
        response = self.client.get("/api/user/redirect_to_site/?appUrl=http%3A%2F%2F127.0.0.1%3A8010")

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

    def test_redirect_to_site_returns_404_without_crashing_when_user_has_no_team(self):
        """`team.app_urls` must not be dereferenced before the `team is None` guard, or a
        session-authed user with no current project crashes with an AttributeError instead of
        getting the expected 404."""
        new_user = User.objects.create_user(email="no-team@posthog.com", password="testpass123", first_name="")
        self.client.force_login(new_user)

        response = self.client.get("/api/user/redirect_to_site/?appUrl=http%3A%2F%2F127.0.0.1%3A8010")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @patch("posthog.api.user.get_or_create_toolbar_oauth_application")
    def test_toolbar_oauth_authorize_denied_without_toolbar_access(self, mock_get_or_create_app):
        self._deny_toolbar_access()

        response = self.client.get(
            "/toolbar_oauth/authorize/?redirect=http%3A%2F%2F127.0.0.1%3A8010&code_challenge=abc"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_get_or_create_app.assert_not_called()

    def test_get_toolbar_preloaded_flags_denied_without_toolbar_access(self):
        cache.set("toolbar_flags_test-key", {"feature_flags": {"a-flag": True}, "team_id": self.team.id}, timeout=300)
        self._deny_toolbar_access()

        response = self.client.get("/api/user/get_toolbar_preloaded_flags/?key=test-key")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @patch("posthog.api.user.get_flags_from_service")
    def test_prepare_toolbar_preloaded_flags_denied_without_toolbar_access(self, mock_get_flags):
        mock_get_flags.return_value = {"flags": {}}
        self._deny_toolbar_access()

        response = self.client.post(
            "/api/user/prepare_toolbar_preloaded_flags/", {"distinct_id": "user123"}, content_type="application/json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_get_flags.assert_not_called()

    def test_toolbar_oauth_callback_denied_without_toolbar_access(self):
        self._deny_toolbar_access()

        response = self.client.get("/toolbar_oauth/callback?code=abc123&state=fake-state")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_toolbar_oauth_callback_narrows_grant_to_verified_team(self):
        """The generic first-party OAuth auto-approval issues the grant with scoped_teams=[]
        (unrestricted across every team in the org) since it has no notion of which team a toolbar
        launch was verified for. The callback must narrow it to that team, or the resulting tokens
        could be replayed against a different team in the same org where toolbar access is denied."""
        oauth_app = OAuthApplication.objects.create(
            name="Test Toolbar OAuth App",
            client_id="test_toolbar_client_id_scoping",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            user=self.user,
        )
        grant = OAuthGrant.objects.create(
            application=oauth_app,
            user=self.user,
            code="test-grant-code",
            expires=timezone.now() + timedelta(minutes=10),
            redirect_uri="https://example.com/callback",
            scope="openid",
            code_challenge="abc",
            code_challenge_method="S256",
            scoped_teams=[],
            scoped_organizations=[str(self.organization.id)],
        )
        signed_state, _ = build_toolbar_oauth_state(
            ToolbarOAuthState(
                nonce=new_state_nonce(),
                user_id=self.user.id,
                team_id=self.team.id,
                app_url="http://127.0.0.1:8010",
            )
        )

        with patch("posthog.api.user.get_or_create_toolbar_oauth_application", return_value=oauth_app):
            response = self.client.get(f"/toolbar_oauth/callback?code={grant.code}&state={signed_state}")

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        grant.refresh_from_db()
        self.assertEqual(grant.scoped_teams, [self.team.id])

    def test_toolbar_oauth_refresh_denied_after_access_revoked(self):
        """A refresh token minted before access was revoked must not be usable to mint new
        tokens afterwards - the refresh endpoint has no session auth, so it must re-check
        the token owner's current toolbar access itself."""
        oauth_app = OAuthApplication.objects.create(
            name="Test Toolbar OAuth App",
            client_id="test_toolbar_client_id",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            user=self.user,
        )
        refresh_token = OAuthRefreshToken.objects.create(
            user=self.user,
            application=oauth_app,
            token="test_toolbar_refresh_token",
            scoped_teams=[self.team.id],
        )
        self._deny_toolbar_access()

        with patch("posthog.api.user.refresh_tokens") as mock_refresh_tokens:
            response = self.client.post(
                "/api/user/toolbar_oauth_refresh/",
                {"refresh_token": refresh_token.token, "client_id": oauth_app.client_id},
                content_type="application/json",
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_refresh_tokens.assert_not_called()

    def test_toolbar_oauth_refresh_denied_when_access_revoked_in_scoped_team_despite_switching_active_team(self):
        """The refresh check must gate on the token's scoped team, not the user's mutable current
        team - otherwise a user whose access was revoked in the project the token is scoped to
        could keep refreshing it by switching their active team to one where access remains."""
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        oauth_app = OAuthApplication.objects.create(
            name="Test Toolbar OAuth App",
            client_id="test_toolbar_client_id_team_switch",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            user=self.user,
        )
        refresh_token = OAuthRefreshToken.objects.create(
            user=self.user,
            application=oauth_app,
            token="test_toolbar_refresh_token_team_switch",
            scoped_teams=[self.team.id],
        )
        self._deny_toolbar_access()
        self.user.current_team = other_team
        self.user.save()

        with patch("posthog.api.user.refresh_tokens") as mock_refresh_tokens:
            response = self.client.post(
                "/api/user/toolbar_oauth_refresh/",
                {"refresh_token": refresh_token.token, "client_id": oauth_app.client_id},
                content_type="application/json",
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_refresh_tokens.assert_not_called()

    def test_toolbar_oauth_refresh_denied_when_token_owner_has_no_team(self):
        """A refresh token with no scoped team (e.g. one minted before grants were narrowed to a
        single verified team) must be denied rather than allowed through - the check fails closed
        when it can't resolve exactly one scoped team to verify access against."""
        no_team_user = User.objects.create_user(
            email="no-team-refresh@posthog.com", password="testpass123", first_name=""
        )
        oauth_app = OAuthApplication.objects.create(
            name="Test Toolbar OAuth App",
            client_id="test_toolbar_client_id_no_team",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            user=no_team_user,
        )
        refresh_token = OAuthRefreshToken.objects.create(
            user=no_team_user,
            application=oauth_app,
            token="test_toolbar_refresh_token_no_team",
        )

        with patch("posthog.api.user.refresh_tokens") as mock_refresh_tokens:
            response = self.client.post(
                "/api/user/toolbar_oauth_refresh/",
                {"refresh_token": refresh_token.token, "client_id": oauth_app.client_id},
                content_type="application/json",
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_refresh_tokens.assert_not_called()


class TestSessionAuthEndpoints(APIBaseTest):
    """
    Tests that certain endpoints require session authentication and reject Personal API Keys.

    These endpoints (redirect_to_site, etc.) are browser-interactive
    features that should not be accessible via API keys.
    """

    def setUp(self):
        super().setUp()
        self.api_key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Test API Key",
            user=self.user,
            secure_value=hash_key_value(self.api_key_value),
            scopes=["*"],
        )
        self.team.app_urls = ["http://127.0.0.1:8010"]
        self.team.save()

    def test_redirect_to_site_rejects_personal_api_key(self):
        """Personal API Keys should not be able to call redirect_to_site."""
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.api_key_value}")

        response = self.client.get("/api/user/redirect_to_site/?appUrl=http%3A%2F%2F127.0.0.1%3A8010")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["detail"], "Authentication credentials were not provided.")

    def test_redirect_to_site_works_with_session_auth(self):
        """Session authentication should still work for redirect_to_site."""
        response = self.client.get("/api/user/redirect_to_site/?appUrl=http%3A%2F%2F127.0.0.1%3A8010")

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

    def test_prepare_toolbar_preloaded_flags_rejects_personal_api_key(self):
        """Personal API Keys should not be able to call prepare_toolbar_preloaded_flags."""
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.api_key_value}")

        response = self.client.post(
            "/api/user/prepare_toolbar_preloaded_flags/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["detail"], "Authentication credentials were not provided.")

    def test_get_toolbar_preloaded_flags_rejects_personal_api_key(self):
        """Personal API Keys should not be able to call get_toolbar_preloaded_flags."""
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.api_key_value}")

        response = self.client.get("/api/user/get_toolbar_preloaded_flags/?key=test-key")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["detail"], "Authentication credentials were not provided.")


class TestLoginViews(APIBaseTest):
    def test_redirect_to_preflight_when_no_users(self):
        User.objects.all().delete()
        response = self.client.get("/", follow=True)
        self.assertRedirects(response, "/preflight")


class TestStaffUserAPI(APIBaseTest):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user.is_staff = True
        cls.user.save()

    def test_can_list_staff_users(self):
        response = self.client.get("/api/users/?is_staff=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["count"], 1)
        self.assertEqual(response_data["results"][0]["is_staff"], True)
        self.assertEqual(response_data["results"][0]["email"], self.CONFIG_EMAIL)

    def test_only_staff_can_list_other_users(self):
        self.user.is_staff = False
        self.user.save()

        response = self.client.get("/api/users")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["uuid"], str(self.user.uuid))

    def test_update_staff_user(self):
        user = self._create_user("newuser@posthog.com", password="12345678")
        self.assertEqual(user.is_staff, False)

        # User becomes staff
        response = self.client.patch(f"/api/users/{user.uuid}/", {"is_staff": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["is_staff"], True)
        user.refresh_from_db()
        self.assertEqual(user.is_staff, True)

        # User is no longer staff
        response = self.client.patch(f"/api/users/{user.uuid}/", {"is_staff": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["is_staff"], False)
        user.refresh_from_db()
        self.assertEqual(user.is_staff, False)

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_cannot_make_a_user_without_a_posthog_email_staff(self) -> None:
        user = self._create_user("newuser@example.com", password="12345678")

        response = self.client.patch(f"/api/users/{user.uuid}/", {"is_staff": True})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "is_staff")
        user.refresh_from_db()
        self.assertEqual(user.is_staff, False)

    def test_only_staff_user_can_update_staff_prop(self):
        user = self._create_user("newuser@posthog.com", password="12345678")

        self.user.is_staff = False
        self.user.save()

        response = self.client.patch(f"/api/users/{user.uuid}/", {"is_staff": True})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.json(),
            {
                "type": "authentication_error",
                "code": "permission_denied",
                "detail": "As a non-staff user you're only allowed to access the `@me` user instance.",
                "attr": None,
            },
        )

        user.refresh_from_db()
        self.assertEqual(user.is_staff, False)


class TestEmailVerificationAPI(APIBaseTest):
    CONFIG_AUTO_LOGIN = False

    def setUp(self):
        # prevent throttling of user requests to pass on from one test
        # to the next
        cache.clear()
        super().setUp()

        self.enterContext(override_settings(EMAIL_HOST="localhost"))

        self.other_user = self._create_user("otheruser@posthog.com", password="12345678")
        assert not self.other_user.is_email_verified
        assert not self.other_user.is_email_verified

    # Email verification request

    @patch("posthog.tasks.email.ph_scoped_capture")
    def test_request_reports_an_address_workflows_refuses(self, mock_scoped_capture):
        with workflows_refuses_the_recipient():
            response = self.client.post("/api/users/request_email_verification/", {"uuid": self.other_user.uuid})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "email_verification_code_undeliverable")
        mock_scoped_capture.assert_not_called()

    @patch("posthoganalytics.capture")
    def test_user_can_request_verification_email(self, mock_capture):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
            response = self.client.post(f"/api/users/request_email_verification/", {"uuid": self.user.uuid})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content.decode(), '{"success":true}')
        self.assertSetEqual({",".join(outmail.to) for outmail in mail.outbox}, {self.CONFIG_EMAIL})

        self.assertEqual(mail.outbox[0].subject, "Verify your email address")
        self.assertEqual(mail.outbox[0].body, "")  # no plain-text version support yet

        html_message = cast(str, mail.outbox[0].alternatives[0][0])  # type: ignore
        code = re.search(r"(\d{6}) is your code\.", html_message).group(1)  # type: ignore[union-attr]
        self.validate_basic_html(html_message, "https://my.posthog.net", preheader=f"{code} is your code.")

        response = self.client.post(f"/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # check is_email_verified is changed to True
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_email_verified)

        # assert events were captured
        session_key = self.client.session.session_key
        assert session_key
        mock_capture.assert_any_call(
            event="user logged in",
            distinct_id=self.user.distinct_id,
            properties={
                "social_provider": "",
                "$ip": "127.0.0.1",
                "session_public_id": str(session_public_id(session_key)),
            },
            groups={
                "instance": ANY,
                "organization": str(self.team.organization_id),
                "project": str(self.team.uuid),
            },
        )
        mock_capture.assert_any_call(
            event="user verified email",
            distinct_id=self.user.distinct_id,
            properties={"$set": ANY},
        )

        self.assertEqual(mock_capture.call_count, 2)

    def test_cant_verify_if_email_is_not_configured(self):
        self.enterContext(override_settings(EMAIL_HOST=""))
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
            response = self.client.post(f"/api/users/request_email_verification/", {"uuid": self.user.uuid})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "email_not_available",
                "detail": "Cannot verify email address because email is not configured for your instance. Please contact your administrator.",
                "attr": None,
            },
        )

    def test_cant_verify_more_than_six_times(self):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))

        for i in range(7):
            with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
                response = self.client.post(
                    f"/api/users/request_email_verification/",
                    {"uuid": self.user.uuid},
                )
            if i < 6:
                self.assertEqual(response.status_code, status.HTTP_200_OK)
            else:
                # Fourth request should fail
                self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
                self.assertLessEqual(
                    {"attr": None, "code": "throttled", "type": "throttled_error"}.items(),
                    response.json().items(),
                )

        # Three emails should be sent, fourth should not
        self.assertEqual(len(mail.outbox), 6)

    # Code validation

    def test_cant_verify_email_without_a_code(self):
        response = self.client.post(f"/api/users/verify_email/", {"uuid": self.user.uuid})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "required",
                "detail": "This field is required.",
                "attr": "code",
            },
        )

    def test_already_verified_user_gets_success_even_with_a_wrong_code(self):
        self.user.is_email_verified = True
        self.user.save()

        response = self.client.post(f"/api/users/verify_email/", {"uuid": self.user.uuid, "code": "000000"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True, "requires_login": True})
        assert self.client.session.get("_auth_user_id") is None

    def test_email_verification_does_not_apply_to_current_logged_in_user(self):
        other_code = issue_verification_code(self.other_user)

        res = self.client.post(f"/api/users/verify_email/", {"uuid": self.other_user.uuid, "code": other_code})
        assert res.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        self.other_user.refresh_from_db()
        # Should now be logged in as other user
        assert self.client.session.get("_auth_user_id") == str(self.other_user.id)
        assert not self.user.is_email_verified
        assert self.other_user.is_email_verified

    def test_email_verification_fails_if_using_other_accounts_code(self):
        code = issue_verification_code(self.user)
        other_code = issue_verification_code(self.other_user)
        self.client.logout()

        assert (
            self.client.post(f"/api/users/verify_email/", {"uuid": self.other_user.uuid, "code": code}).status_code
            == status.HTTP_400_BAD_REQUEST
        )

        assert (
            self.client.post(f"/api/users/verify_email/", {"uuid": self.user.uuid, "code": other_code}).status_code
            == status.HTTP_400_BAD_REQUEST
        )

    def test_email_verification_does_not_log_in_user_with_2fa_totp(self):
        # If the user has a TOTP device configured, verifying their email must
        # NOT silently establish an authenticated session — otherwise an
        # attacker with access to the email inbox could bypass 2FA entirely.
        TOTPDevice.objects.create(user=self.user, name="default", confirmed=True)

        code = issue_verification_code(self.user)
        self.client.logout()
        assert self.client.session.get("_auth_user_id") is None

        response = self.client.post(f"/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"success": True, "requires_2fa": True}

        # Email should still be marked verified, but the session must remain unauthenticated.
        self.user.refresh_from_db()
        assert self.user.is_email_verified
        assert self.client.session.get("_auth_user_id") is None

    def test_cant_request_verification_for_already_verified_email(self):
        self.user.is_email_verified = True
        self.user.save()

        with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
            response = self.client.post(f"/api/users/request_email_verification/", {"uuid": self.user.uuid})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "already_verified",
                "detail": "Email is already verified.",
                "attr": None,
            },
        )
        # No email should have been sent for an already-verified address.
        self.assertEqual(len(mail.outbox), 0)

    def test_can_request_verification_for_pending_email_change(self):
        # An already-verified user who initiated an email change still needs to
        # verify the new address, so re-requesting the code must work.
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        self.user.is_email_verified = True
        self.user.pending_email = "new-address@posthog.com"
        self.user.save()

        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
            response = self.client.post(f"/api/users/request_email_verification/", {"uuid": self.user.uuid})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["new-address@posthog.com"])


class TestEmailVerificationCodeAPI(APIBaseTest):
    CONFIG_AUTO_LOGIN = False

    def setUp(self):
        cache.clear()
        super().setUp()
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        email_verification_code_verifier.invalidate(self.user)

    def _request_code(self) -> str:
        """Trigger a resend and capture the emailed code at the send boundary."""
        with patch("posthog.api.email_verification.send_email_verification_code") as mock_send:
            with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
                response = self.client.post("/api/users/request_email_verification/", {"uuid": self.user.uuid})
        assert response.status_code == status.HTTP_200_OK
        mock_send.assert_called_once()
        return mock_send.call_args[0][1]

    def test_code_verifies_email_and_logs_in(self):
        code = self._request_code()

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.user.refresh_from_db()
        assert self.user.is_email_verified
        assert self.client.session.get("_auth_user_id") == str(self.user.id)

    def test_email_verification_refuses_service_account(self) -> None:
        code = self._request_code()
        User.objects.filter(pk=self.user.pk).update(type=UserType.SERVICE_ACCOUNT)
        original_verified = self.user.is_email_verified

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "invalid_code")
        self.assertNotIn("_auth_user_id", self.client.session)
        self.user.refresh_from_db()
        self.assertEqual(self.user.is_email_verified, original_verified)
        self.assertIsNone(self.user.last_login)

    def test_code_with_pasted_noise_verifies(self):
        code = self._request_code()
        noisy = f"  {code[:3]}-{code[3:]} "

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": noisy})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        assert self.user.is_email_verified

    def test_wrong_code_is_rejected_but_correct_code_still_works_within_budget(self):
        code = self._request_code()
        wrong = "000000" if code != "000000" else "000001"

        for _ in range(4):
            response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": wrong})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["code"], "invalid_code")

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_attempt_cap_refuses_checks_but_keeps_the_code_alive(self):
        code = self._request_code()
        wrong = "000000" if code != "000000" else "000001"

        for _ in range(5):
            self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": wrong})

        # A stranger who knows the uuid can exhaust the budget, but must not be able to destroy
        # the real user's code: once the budget expires, the same code still verifies.
        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "too_many_attempts")

        email_verification_code_verifier._clear_attempts_for_test(self.user)
        cache.clear()
        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_resend_does_not_restore_guesses(self):
        code = self._request_code()
        wrong = "000000" if code != "000000" else "000001"
        for _ in range(4):
            self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": wrong})

        # A public resend must not hand the guesser a fresh budget.
        new_code = self._request_code()
        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": wrong})
        self.assertEqual(response.json()["code"], "invalid_code")
        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": new_code})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "too_many_attempts")

    @parameterized.expand([("letters", "aaaaaa"), ("short", "12345"), ("list", ["1"]), ("object", {"a": 1})])
    def test_malformed_code_is_rejected_without_spending_an_attempt(self, _name, bad_code):
        code = self._request_code()

        for _ in range(6):
            response = self.client.post(
                "/api/users/verify_email/", {"uuid": str(self.user.uuid), "code": bad_code}, format="json"
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Six junk submissions later, the budget is untouched and the real code still works.
        cache.clear()
        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_guesses_are_capped_per_source_across_target_accounts(self):
        # Rotating target uuids must not multiply the guess budget: the per-source cap holds.
        self._request_code()
        for _ in range(30):
            self.client.post("/api/users/verify_email/", {"uuid": uuid.uuid4(), "code": "000000"})

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": "000000"})
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @parameterized.expand([("not_a_uuid", "notauuid"), ("truncated", "0199a1b2-3c4d-7e8f")])
    def test_malformed_uuid_answers_like_an_unknown_user(self, _name, bad_uuid):
        response = self.client.post("/api/users/verify_email/", {"uuid": bad_uuid, "code": "123456"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "invalid_code")

        response = self.client.post("/api/users/request_email_verification/", {"uuid": bad_uuid})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

    def test_request_email_verification_without_uuid_is_not_an_error(self):
        response = self.client.post("/api/users/request_email_verification/", {})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

    def test_numeric_json_code_is_a_normal_guess(self):
        # A client that sends the six digits as a JSON number must get a 400, not a 500, and the
        # coerced string counts as an ordinary attempt.
        code = self._request_code()
        if code.startswith("0"):
            # A JSON number cannot carry a leading zero; the real client sends a string in that case.
            self.skipTest("code has a leading zero")
        response = self.client.post(
            "/api/users/verify_email/", {"uuid": str(self.user.uuid), "code": int(code)}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_expired_code_is_rejected(self):
        code = self._request_code()

        with time_machine.travel(timezone.now() + datetime.timedelta(minutes=31), tick=False):
            response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "invalid_code")

    def test_code_is_single_use(self):
        code = self._request_code()

        assert (
            self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code}).status_code
            == status.HTTP_200_OK
        )

        # The user is now verified, so a replay reports already-verified instead of consuming anything.
        self.client.logout()
        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True, "requires_login": True})
        assert self.client.session.get("_auth_user_id") is None

    @parameterized.expand(
        [
            ("verified", True, "new-address@posthog.com", "old@example.com"),
            ("legacy_never_verified", None, "new-address@posthog.com", "old@example.com"),
            ("staged_before_normalization", True, "New-Address@PostHog.com", "old@example.com"),
            ("own_gmail_dots", True, "alpha@gmail.com", "a.l.p.h.a@gmail.com"),
            ("own_googlemail", True, "alpha@gmail.com", "a.l.p.h.a@googlemail.com"),
        ]
    )
    def test_email_change_code_goes_to_the_pending_address_and_completes_the_swap(
        self, _name: str, is_email_verified: bool | None, staged_email: str, current_email: str
    ) -> None:
        self.user.email = current_email
        self.user.is_email_verified = is_email_verified
        self.user.pending_email = staged_email
        self.user.save()

        with patch("posthog.api.email_verification.send_email_verification_code") as mock_send:
            with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
                response = self.client.post("/api/users/request_email_verification/", {"uuid": self.user.uuid})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        code = mock_send.call_args[0][1]
        assert mock_send.call_args[0][2] == staged_email

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        assert self.user.email == staged_email.lower()
        assert self.user.pending_email is None

    @parameterized.expand(
        [
            # A case variant passes the unique index on `email`, so only the fold check catches it.
            ("active_case_variant", "New-Address@posthog.com", True, "new-address@posthog.com"),
            # An exact match reaches the write, because the fold check reads active accounts only.
            ("deactivated_exact_match", "new-address@posthog.com", False, "new-address@posthog.com"),
            ("gmail_dots", "b.e.t.a@gmail.com", True, "beta@gmail.com"),
            ("googlemail", "beta@gmail.com", True, "b.e.t.a@googlemail.com"),
        ]
    )
    def test_pending_address_taken_while_the_change_waited_is_not_promoted(
        self, _name: str, other_email: str, other_is_active: bool, staged_email: str
    ) -> None:
        self.user.is_email_verified = True
        self.user.pending_email = staged_email
        self.user.save()
        account_email = self.user.email

        with patch("posthog.api.email_verification.send_email_verification_code") as mock_send:
            with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
                self.client.post("/api/users/request_email_verification/", {"uuid": self.user.uuid})
        code = mock_send.call_args[0][1]

        User.objects.create(email=other_email, first_name="Other", is_active=other_is_active)

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "email_taken")
        self.user.refresh_from_db()
        assert self.user.email == account_email
        # The staged address stays, so a repeat request cannot read as a completed change.
        assert self.user.pending_email == staged_email

        repeat = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})

        self.assertEqual(repeat.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        assert self.user.email == account_email

    def test_signup_code_does_not_authorize_an_email_change(self):
        code = self._request_code()
        self.user.is_email_verified = True
        self.user.pending_email = "new-address@posthog.com"
        self.user.save()

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "invalid_code")
        self.user.refresh_from_db()
        assert self.user.pending_email == "new-address@posthog.com"

    def test_unverified_user_with_staged_change_verifies_only_the_account_address(self):
        # A signup code for an unverified user must go to the account address and prove that one,
        # even if a change to another address is staged: the staged address is itself unproven.
        # False means an unverified signup; None (a legacy account) is trusted as verified.
        self.user.is_email_verified = False
        self.user.pending_email = "staged@posthog.com"
        self.user.save()

        with patch("posthog.api.email_verification.send_email_verification_code") as mock_send:
            with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
                self.client.post("/api/users/request_email_verification/", {"uuid": self.user.uuid})
        assert mock_send.call_args[0][2] is None
        code = mock_send.call_args[0][1]

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        assert self.user.is_email_verified
        assert self.user.email != "staged@posthog.com"

    @parameterized.expand(
        [
            ("mailboxes", "owned@example.com", "other@example.com", "", ""),
            ("identities", "member@example.com", "member@example.com", "identity-a", "identity-b"),
        ]
    )
    @time_machine.travel("2023-11-14T22:13:20Z", tick=False)
    def test_codes_bind_to_the_mailbox_and_identity(
        self, _name: str, target: str, other_target: str, identity: str, other_identity: str
    ):
        user = User.objects.create(pk=2_000_000_001, email="member@example.com", password="", is_active=True)
        generator = CodeBasedVerificationTokenGenerator()
        generator.secret = "example-code-binding-secret"
        issued_at = 1_700_000_000
        code = generator.make_code(user, issued_at, target, identity)
        assert generator.check_code(user, code, issued_at, target, identity)
        assert not generator.check_code(user, code, issued_at, other_target, other_identity)

    def test_code_dies_when_a_different_pending_address_is_staged(self):
        self.user.is_email_verified = True
        self.user.pending_email = "first@posthog.com"
        self.user.save()
        with patch("posthog.api.email_verification.send_email_verification_code") as mock_send:
            with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
                self.client.post("/api/users/request_email_verification/", {"uuid": self.user.uuid})
        code_for_first = mock_send.call_args[0][1]

        self.user.pending_email = "second@posthog.com"
        self.user.save()

        response = self.client.post("/api/users/verify_email/", {"uuid": self.user.uuid, "code": code_for_first})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "invalid_code")
        self.user.refresh_from_db()
        assert self.user.email != "first@posthog.com"
        assert self.user.pending_email == "second@posthog.com"


class TestUserTwoFactor(APIBaseTest):
    def setUp(self):
        super().setUp()
        # prevent throttling of user requests to pass on from one test
        # to the next
        cache.clear()

    @patch("posthog.api.user.TOTPDeviceForm")
    def test_two_factor_start_setup(self, mock_totp_form):
        response = self.client.get(f"/api/users/@me/two_factor_start_setup/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True, "secret": ANY})

        # Verify session contains required keys
        self.assertIn("django_two_factor-hex", self.client.session)
        self.assertIn("django_two_factor-qr_secret_key", self.client.session)
        self.assertEqual(len(self.client.session["django_two_factor-hex"]), 40)  # 20 bytes hex = 40 chars

    @patch("posthog.api.user.send_two_factor_auth_enabled_email")
    @patch("posthog.api.user.TOTPDeviceForm")
    def test_two_factor_validation_with_valid_token(self, mock_totp_form, mock_send_email):
        # Setup form mock
        mock_form_instance = mock_totp_form.return_value
        mock_form_instance.is_valid.return_value = True

        # Setup session state
        session = self.client.session
        session["django_two_factor-hex"] = "1234567890abcdef1234"
        session.save()

        response = self.client.post(f"/api/users/@me/two_factor_validate/", {"token": "123456"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

        # Verify form was created with correct params
        mock_totp_form.assert_called_once_with("1234567890abcdef1234", self.user, data={"token": "123456"})
        mock_form_instance.save.assert_called_once()

        # Verify email was triggered
        mock_send_email.delay.assert_called_once_with(self.user.id)

    @patch("posthog.api.user.TOTPDeviceForm")
    def test_two_factor_validation_with_invalid_token(self, mock_totp_form):
        # Setup form mock to fail validation
        mock_form_instance = mock_totp_form.return_value
        mock_form_instance.is_valid.return_value = False

        # Setup session state
        session = self.client.session
        session["django_two_factor-hex"] = "1234567890abcdef1234"
        session.save()

        response = self.client.post(f"/api/users/@me/two_factor_validate/", {"token": "invalid"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "token_invalid",
                "detail": "Token is not valid",
                "attr": None,
            },
        )

    def test_two_factor_status_when_disabled(self):
        response = self.client.get(f"/api/users/@me/two_factor_status/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "is_enabled": False,
                "backup_codes_remaining": 0,
                "method": None,
                "has_passkeys": False,
                "has_totp": False,
                "passkeys_enabled_for_2fa": False,
            },
        )

    @patch("posthog.api.user.default_device")
    def test_two_factor_status_when_enabled(self, mock_default_device):
        # Mock TOTP device
        totp_device = TOTPDevice.objects.create(user=self.user, name="default")
        mock_default_device.return_value = totp_device

        # Create backup codes
        static_device = StaticDevice.objects.create(user=self.user, name="backup")
        static_device.token_set.create(token="123456")
        static_device.token_set.create(token="789012")

        response = self.client.get(f"/api/users/@me/two_factor_status/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "is_enabled": True,
                "backup_codes_remaining": 2,
                "method": "TOTP",
                "has_passkeys": False,
                "has_totp": True,
                "passkeys_enabled_for_2fa": False,
            },
        )

    def test_two_factor_status_with_passkeys_only(self):
        """Test two_factor_status when user has passkeys but no TOTP"""
        from posthog.models.webauthn_credential import WebauthnCredential

        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        response = self.client.get(f"/api/users/@me/two_factor_status/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "is_enabled": True,
                "backup_codes_remaining": 0,
                "method": "passkey",
                "has_passkeys": True,
                "has_totp": False,
                "passkeys_enabled_for_2fa": True,
            },
        )

    def test_two_factor_status_with_both_totp_and_passkeys(self):
        """Test two_factor_status when user has both TOTP and passkeys (TOTP takes precedence)"""
        from posthog.models.webauthn_credential import WebauthnCredential

        # Create TOTP device
        totp_device = TOTPDevice.objects.create(user=self.user, name="default")

        # Create passkey
        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        # Create backup codes
        static_device = StaticDevice.objects.create(user=self.user, name="backup")
        static_device.token_set.create(token="123456")

        with patch("posthog.api.user.default_device", return_value=totp_device):
            response = self.client.get(f"/api/users/@me/two_factor_status/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(
                response.json(),
                {
                    "is_enabled": True,
                    "backup_codes_remaining": 1,
                    "method": "TOTP",
                    "has_passkeys": True,
                    "has_totp": True,
                    "passkeys_enabled_for_2fa": True,
                },
            )

    def test_two_factor_status_with_unverified_passkeys(self):
        """Test two_factor_status when user has unverified passkeys (should not count as 2FA)"""
        from posthog.models.webauthn_credential import WebauthnCredential

        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=False,  # Unverified
        )

        response = self.client.get(f"/api/users/@me/two_factor_status/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "is_enabled": False,
                "backup_codes_remaining": 0,
                "method": None,
                "has_passkeys": False,
                "has_totp": False,
                "passkeys_enabled_for_2fa": False,
            },
        )

    def test_two_factor_status_with_passkeys_disabled_for_2fa(self):
        """Test two_factor_status when user has passkeys but passkeys_enabled_for_2fa is False"""
        from posthog.models.webauthn_credential import WebauthnCredential

        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Ensure passkeys_enabled_for_2fa is False (default)
        self.user.passkeys_enabled_for_2fa = False
        self.user.save()

        response = self.client.get(f"/api/users/@me/two_factor_status/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "is_enabled": False,
                "backup_codes_remaining": 0,
                "method": None,
                "has_passkeys": True,
                "has_totp": False,
                "passkeys_enabled_for_2fa": False,
            },
        )

    @parameterized.expand(
        [
            # name, has_totp, passkey_state, passkeys_enabled_for_2fa, expected_is_2fa_enabled
            ("no_factor", False, None, False, False),
            ("totp_only", True, None, False, True),
            ("passkey_enabled_for_2fa", False, "verified", True, True),
            ("passkey_present_but_disabled_for_2fa", False, "verified", False, False),
            ("unverified_passkey_enabled_for_2fa", False, "unverified", True, False),
        ]
    )
    def test_user_me_is_2fa_enabled(
        self,
        _name: str,
        has_totp: bool,
        passkey_state: str | None,
        passkeys_enabled_for_2fa: bool,
        expected_is_2fa_enabled: bool,
    ):
        """
        /api/users/@me/.is_2fa_enabled must reflect passkey-2FA, not only TOTP — otherwise the
        frontend keeps reopening the enforce-2FA setup modal even after the user has a passkey
        configured as their second factor.
        """
        from posthog.models.webauthn_credential import WebauthnCredential

        if has_totp:
            TOTPDevice.objects.create(user=self.user, name="default", confirmed=True)
        if passkey_state is not None:
            WebauthnCredential.objects.create(
                user=self.user,
                credential_id=b"cred",
                label="Test Passkey",
                public_key=b"pk",
                algorithm=-7,
                counter=0,
                transports=["internal"],
                verified=(passkey_state == "verified"),
            )
        self.user.passkeys_enabled_for_2fa = passkeys_enabled_for_2fa
        self.user.save(update_fields=["passkeys_enabled_for_2fa"])

        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["is_2fa_enabled"], expected_is_2fa_enabled)

    @patch("posthog.api.user.default_device")
    def test_two_factor_backup_codes_generation(self, mock_default_device):
        # Mock TOTP device to simulate 2FA being enabled
        totp_device = TOTPDevice.objects.create(user=self.user, name="default")
        mock_default_device.return_value = totp_device

        response = self.client.post(f"/api/users/@me/two_factor_backup_codes/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        backup_codes = response.json()["backup_codes"]
        self.assertEqual(len(backup_codes), 10)  # Verify 10 backup codes are generated

        # Verify codes are stored in database
        static_device = StaticDevice.objects.get(user=self.user)
        stored_codes = [token.token for token in static_device.token_set.all()]
        self.assertEqual(sorted(backup_codes), sorted(stored_codes))

    def test_two_factor_backup_codes_requires_2fa_enabled(self):
        response = self.client.post(f"/api/users/@me/two_factor_backup_codes/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "2fa_not_enabled",
                "detail": "2FA must be enabled first",
                "attr": None,
            },
        )

    @patch("posthog.api.user.send_two_factor_auth_disabled_email")
    def test_two_factor_disable(self, mock_send_email):
        # Setup 2FA devices
        TOTPDevice.objects.create(user=self.user, name="default")
        static_device = StaticDevice.objects.create(user=self.user, name="backup")
        static_device.token_set.create(token="123456")

        response = self.client.post(f"/api/users/@me/two_factor_disable/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

        # Verify all 2FA devices are removed
        self.assertEqual(TOTPDevice.objects.filter(user=self.user).count(), 0)
        self.assertEqual(StaticDevice.objects.filter(user=self.user).count(), 0)

        # Verify email was triggered
        mock_send_email.delay.assert_called_once_with(self.user.id)

    def test_team_scoped_oauth_token_with_user_read_can_access_me_endpoint(self):
        oauth_app = OAuthApplication.objects.create(
            name="Test OAuth App",
            client_id="test_client_id",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            user=self.user,
        )

        access_token = OAuthAccessToken.objects.create(
            application=oauth_app,
            user=self.user,
            token="test_oauth_token",
            scope="user:read project:read",
            expires=timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
        )

        response = self.client.get("/api/users/@me/", headers={"authorization": f"Bearer {access_token.token}"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["uuid"], str(self.user.uuid))


class TestUserDeletionAfterOrgDeletion(NonAtomicBaseTest):
    """Deleting a user's only organization (which runs on Temporal) must let them delete their account.

    The org-deletion workflow runs inline so the membership cascade actually completes; that requires a
    non-atomic test case, since the workflow's activities run on their own database connections.
    """

    CLASS_DATA_LEVEL_SETUP = False
    databases = {"default", "ui_customization_db_writer", "ui_customization_db_reader"}

    @patch("posthoganalytics.capture")
    def test_can_delete_account_after_deleting_only_organization(self, mock_capture):
        org = Organization.objects.create(name="Solo Org")
        user = User.objects.create(email="solo@posthog.com", password="testpassword")
        OrganizationMembership.objects.create(
            user=user,
            organization=org,
            level=OrganizationMembership.Level.OWNER,
        )
        self.client.force_login(user)

        # User belongs to exactly one organization
        response = self.client.get("/api/users/@me/")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["organizations"]) == 1

        # Cannot delete account while still a member of an organization
        response = self.client.delete("/api/users/@me/")
        assert response.status_code == status.HTTP_409_CONFLICT

        # Delete the organization (runs the deletion workflow to completion)
        with execute_deletion_workflows_inline():
            response = self.client.delete(f"/api/organizations/{org.id}")
        assert response.status_code == status.HTTP_204_NO_CONTENT

        # The membership cascade removed the user's memberships, so they now see zero organizations
        assert not OrganizationMembership.objects.filter(user=user).exists()
        response = self.client.get("/api/users/@me/")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["organizations"]) == 0

        # Now the user can delete their account
        response = self.client.delete("/api/users/@me/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not User.objects.filter(pk=user.pk).exists()
