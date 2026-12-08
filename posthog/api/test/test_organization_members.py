from datetime import timedelta

from posthog.test.base import APIBaseTest, QueryMatchingTest
from unittest.mock import ANY, patch

from django.test import override_settings
from django.utils import timezone

from django_otp.plugins.otp_totp.models import TOTPDevice
from parameterized import parameterized
from rest_framework import status
from social_django.models import UserSocialAuth

from posthog.constants import AvailableFeature
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.user import User, UserType
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.models.webauthn_credential import WebauthnCredential


class TestOrganizationMembersAPI(APIBaseTest, QueryMatchingTest):
    def test_list_organization_members(self) -> None:
        member = User.objects.create_and_join(self.organization, "member@example.com", None)
        User.objects.create_and_join(self.organization, "2@posthog.com", None, is_active=False)
        User.objects.create_and_join(self.organization, "service@example.com", None, type=UserType.SERVICE_ACCOUNT)

        response = self.client.get("/api/organizations/@current/members/", {"limit": 2})
        response_data = response.json()["results"]

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        instance = OrganizationMembership.objects.get(id=response_data[0]["id"])
        self.assertEqual(response.json()["count"], 2)
        self.assertIsNone(response.json()["next"])
        self.assertEqual(len(response_data), 2)
        self.assertEqual(response_data[0]["user"]["uuid"], str(instance.user.uuid))
        self.assertEqual(response_data[0]["user"]["first_name"], instance.user.first_name)
        self.assertEqual(
            {item["user"]["uuid"]: item["user"]["type"] for item in response_data},
            {str(self.user.uuid): UserType.HUMAN, str(member.uuid): UserType.HUMAN},
        )

    # def test_list_organization_members_is_not_nplus1(self):
    #     self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore
    #     with self.assertNumQueries(9), snapshot_postgres_queries_context(self):
    #         response = self.client.get("/api/organizations/@current/members/")

    #     assert len(response.json()["results"]) == 1

    #     User.objects.create_and_join(self.organization, "1@posthog.com", None)

    #     with self.assertNumQueries(9), snapshot_postgres_queries_context(self):
    #         response = self.client.get("/api/organizations/@current/members/")

    #     assert len(response.json()["results"]) == 2

    def _restrict_member_list_visibility(self) -> tuple[User, User, User]:
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        project_mate = User.objects.create_and_join(self.organization, "mate@posthog.com", None)
        outsider = User.objects.create_and_join(self.organization, "outsider@posthog.com", None)
        admin = User.objects.create_and_join(
            self.organization, "admin@posthog.com", None, level=OrganizationMembership.Level.ADMIN
        )
        # Private project: default "none" with explicit grants for the requester and one project mate
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.id), access_level="none"
        )
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            organization_member=self.organization_membership,
            access_level="member",
        )
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            organization_member=project_mate.organization_memberships.get(organization=self.organization),
            access_level="member",
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.members_can_see_org_members = False
        self.organization.save()
        return project_mate, outsider, admin

    def test_members_only_see_project_mates_when_org_restricts_member_list_visibility(self):
        project_mate, outsider, admin = self._restrict_member_list_visibility()

        # Restricted members see themselves and their project mates — not org admins or other members
        response = self.client.get("/api/organizations/@current/members/")
        assert {m["user"]["email"] for m in response.json()["results"]} == {self.user.email, project_mate.email}

        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

        response = self.client.get("/api/organizations/@current/members/")
        assert {m["user"]["email"] for m in response.json()["results"]} == {
            self.user.email,
            project_mate.email,
            outsider.email,
            admin.email,
        }

    def test_stale_access_control_rules_are_ignored_without_the_entitlement(self):
        project_mate, outsider, admin = self._restrict_member_list_visibility()
        # Plan downgrade: the private-project rows stay in the DB but must stop being enforced
        self.organization.available_product_features = []
        self.organization.save()

        response = self.client.get("/api/organizations/@current/members/")
        assert {m["user"]["email"] for m in response.json()["results"]} == {
            self.user.email,
            project_mate.email,
            outsider.email,
            admin.email,
        }

    def test_open_project_keeps_members_visible_except_those_explicitly_denied(self):
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        other = User.objects.create_and_join(self.organization, "1@posthog.com", None)
        demoted = User.objects.create_and_join(self.organization, "demoted@posthog.com", None)
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.id), access_level="member"
        )
        # An explicit "none" override wins over the open default (the member's own rule is the most
        # specific), so the demoted member has no access to the project and is hidden from it
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            organization_member=demoted.organization_memberships.get(organization=self.organization),
            access_level="none",
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.members_can_see_org_members = False
        self.organization.save()

        response = self.client.get("/api/organizations/@current/members/")
        assert {m["user"]["email"] for m in response.json()["results"]} == {
            self.user.email,
            other.email,
        }

    def test_cant_list_members_for_an_alien_organization(self):
        org = Organization.objects.create(name="Alien Org")
        user = User.objects.create(email="another_user@posthog.com")
        user.join(organization=org)

        response = self.client.get(f"/api/organizations/{org.id}/members/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json(), self.permission_denied_response())

        # Even though there's no retrieve for invites, permissions are validated first
        response = self.client.get(f"/api/organizations/{org.id}/members/{user.uuid}")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json(), self.permission_denied_response())

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("posthoganalytics.capture")
    @patch("posthog.tasks.sync_billing.sync_members_to_billing.delay")
    def test_delete_organization_member(self, mock_sync_delay, mock_capture):
        user = User.objects.create_and_join(self.organization, "test@x.com", None, "X")
        membership_queryset = OrganizationMembership.objects.filter(user=user, organization=self.organization)
        self.assertTrue(membership_queryset.exists())
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        response = self.client.delete(f"/api/organizations/@current/members/{user.uuid}/")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(membership_queryset.exists())
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        mock_sync_delay.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(f"/api/organizations/@current/members/{user.uuid}/")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(membership_queryset.exists(), False)

        mock_capture.assert_called_with(
            distinct_id=self.user.distinct_id,  # requesting user
            event="organization member removed",
            properties={
                "removed_member_id": user.distinct_id,
                "removed_by_id": self.user.distinct_id,
                "organization_id": self.organization.id,
                "organization_name": self.organization.name,
                "removal_type": "removed_by_other",
                "removed_email": user.email,
                "removed_user_id": user.id,
            },
            groups={"instance": "http://localhost:8010", "organization": str(self.organization.id)},
        )
        mock_sync_delay.assert_called_once_with(str(self.organization.id))

    def test_github_login_endpoint(self):
        # A different member than the requester — proves the lookup is org-scoped, not self-only
        member = User.objects.create_and_join(self.organization, "gh@x.com", None, "X")

        response = self.client.get(f"/api/organizations/@current/members/{member.uuid}/github_login/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"github_login": None})

        UserSocialAuth.objects.create(user=member, provider="github", uid="123", extra_data={"login": "octocat"})

        response = self.client.get(f"/api/organizations/@current/members/{member.uuid}/github_login/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"github_login": "octocat"})

        # `@me` resolves the requesting user via a separate branch in safely_get_object
        UserSocialAuth.objects.create(user=self.user, provider="github", uid="456", extra_data={"login": "hedgehog"})

        response = self.client.get("/api/organizations/@current/members/@me/github_login/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"github_login": "hedgehog"})

    def test_scoped_api_keys_endpoint(self):
        # Create a user who is a member of the organization
        user = User.objects.create_and_join(self.organization, "test@x.com", None, "X")

        # Initially, the user has no scoped API keys
        response = self.client.get(f"/api/organizations/@current/members/{user.uuid}/scoped_api_keys/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["has_keys"], False)
        self.assertEqual(response_data["has_keys_active_last_week"], False)
        self.assertEqual(response_data["keys"], [])

        # Create a personal API key with scoped organizations
        from django.utils import timezone

        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.models.team.team import Team

        # Create a key that hasn't been used recently - scoped to organization
        old_key = PersonalAPIKey.objects.create(
            user=user,
            label="Old Org Key",
            scoped_organizations=[str(self.organization.id)],
            last_used_at=timezone.now() - timedelta(days=14),
            scopes=["*"],
        )

        # Check response with one inactive key
        response = self.client.get(f"/api/organizations/@current/members/{user.uuid}/scoped_api_keys/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["has_keys"], True)
        self.assertEqual(response_data["has_keys_active_last_week"], False)
        self.assertEqual(len(response_data["keys"]), 1)
        self.assertEqual(response_data["keys"][0]["name"], "Old Org Key")
        self.assertEqual(
            response_data["keys"][0]["last_used_at"],
            old_key.last_used_at.isoformat().replace("+00:00", "Z") if old_key.last_used_at else None,
        )

        # Create a key that has been used recently - scoped to team
        team_key = PersonalAPIKey.objects.create(
            user=user,
            label="Team Key",
            scoped_teams=[self.team.id],
            last_used_at=timezone.now() - timedelta(days=2),
            scopes=["*"],
        )

        # Create a key with no scoped teams or organizations (applies to all orgs/teams)
        global_key = PersonalAPIKey.objects.create(
            user=user,
            label="Global Key",
            scoped_teams=[],
            scoped_organizations=[],
            last_used_at=timezone.now() - timedelta(days=1),
            scopes=["*"],
        )

        # Check response with all keys (one org-scoped, one team-scoped, one global)
        response = self.client.get(f"/api/organizations/@current/members/{user.uuid}/scoped_api_keys/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["has_keys"], True)
        self.assertEqual(response_data["has_keys_active_last_week"], True)
        self.assertEqual(len(response_data["keys"]), 3)

        # Verify all keys are in the response with correct data
        key_names = [k["name"] for k in response_data["keys"]]
        self.assertIn("Old Org Key", key_names)
        self.assertIn("Team Key", key_names)
        self.assertIn("Global Key", key_names)

        # Find each key in the response and verify its last_used_at
        for key_data in response_data["keys"]:
            if key_data["name"] == "Old Org Key":
                self.assertEqual(
                    key_data["last_used_at"],
                    old_key.last_used_at.isoformat().replace("+00:00", "Z") if old_key.last_used_at else None,
                )
            elif key_data["name"] == "Team Key":
                self.assertEqual(
                    key_data["last_used_at"],
                    team_key.last_used_at.isoformat().replace("+00:00", "Z") if team_key.last_used_at else None,
                )
            elif key_data["name"] == "Global Key":
                self.assertEqual(
                    key_data["last_used_at"],
                    global_key.last_used_at.isoformat().replace("+00:00", "Z") if global_key.last_used_at else None,
                )

        # Create a key with null scoped teams and organizations (also applies to all orgs/teams)
        PersonalAPIKey.objects.create(
            user=user,
            label="Null Scoped Key",
            scoped_teams=None,
            scoped_organizations=None,
            last_used_at=timezone.now() - timedelta(days=3),
            scopes=["*"],
        )

        # Check response with all keys including the null scoped key
        response = self.client.get(f"/api/organizations/@current/members/{user.uuid}/scoped_api_keys/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(len(response_data["keys"]), 4)
        key_names = [k["name"] for k in response_data["keys"]]
        self.assertIn("Null Scoped Key", key_names)

        # Test with a user who doesn't have scoped API keys for this organization or its teams
        other_org = Organization.objects.create(name="Other Org")
        other_user = User.objects.create_and_join(other_org, "other@x.com", None, "Other")
        other_team = Team.objects.create(organization=other_org, name="Other Team", project=self.team.project)

        # Create a key scoped to the other organization
        PersonalAPIKey.objects.create(
            user=other_user, label="Other Org Key", scoped_organizations=[str(other_org.id)], scopes=["*"]
        )

        # Create a key scoped to the other team
        PersonalAPIKey.objects.create(
            user=other_user, label="Other Team Key", scoped_teams=[other_team.id], scopes=["*"]
        )

        # Add the other user to our organization
        other_user.join(organization=self.organization)

        # The endpoint should return empty data since the API keys are not scoped to our organization or its teams
        response = self.client.get(f"/api/organizations/@current/members/{other_user.uuid}/scoped_api_keys/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["has_keys"], False)
        self.assertEqual(response_data["has_keys_active_last_week"], False)
        self.assertEqual(response_data["keys"], [])

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("posthoganalytics.capture")
    @patch("posthog.tasks.sync_billing.sync_members_to_billing.delay")
    def test_leave_organization(self, mock_sync_delay, mock_capture):
        membership_queryset = OrganizationMembership.objects.filter(user=self.user, organization=self.organization)
        self.assertEqual(membership_queryset.count(), 1)
        mock_sync_delay.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(f"/api/organizations/@current/members/{self.user.uuid}/")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(membership_queryset.count(), 0)

        mock_capture.assert_called_with(
            distinct_id=self.user.distinct_id,
            event="organization member removed",
            properties={
                "removed_member_id": self.user.distinct_id,
                "removed_by_id": self.user.distinct_id,
                "organization_id": self.organization.id,
                "organization_name": self.organization.name,
                "removal_type": "self_removal",
                "removed_email": self.user.email,
                "removed_user_id": self.user.id,
            },
            groups={"instance": ANY, "organization": str(self.organization.id)},
        )

        mock_sync_delay.assert_called_once_with(str(self.organization.id))

    @parameterized.expand(
        [
            ("member", OrganizationMembership.Level.MEMBER, 204),
            ("admin", OrganizationMembership.Level.ADMIN, 204),
            ("owner", OrganizationMembership.Level.OWNER, 400),
        ]
    )
    def test_leave_organization_unless_owner(self, _name, level, expected_status):
        self.organization_membership.level = level
        self.organization_membership.save()

        response = self.client.delete(f"/api/organizations/@current/members/{self.user.uuid}/")

        self.assertEqual(response.status_code, expected_status)
        still_member = OrganizationMembership.objects.filter(user=self.user, organization=self.organization).exists()
        self.assertEqual(still_member, expected_status == 400)

    @parameterized.expand(
        [
            ("admin_removes_owner", OrganizationMembership.Level.ADMIN, OrganizationMembership.Level.OWNER, None, 403),
            (
                "admin_demotes_owner",
                OrganizationMembership.Level.ADMIN,
                OrganizationMembership.Level.OWNER,
                OrganizationMembership.Level.MEMBER,
                403,
            ),
            ("admin_removes_admin", OrganizationMembership.Level.ADMIN, OrganizationMembership.Level.ADMIN, None, 204),
            (
                "owner_demotes_owner",
                OrganizationMembership.Level.OWNER,
                OrganizationMembership.Level.OWNER,
                OrganizationMembership.Level.ADMIN,
                200,
            ),
        ]
    )
    def test_member_changes_need_a_level_at_least_the_target_level(
        self, _name, requester_level, target_level, new_level, expected_status
    ):
        self.organization_membership.level = requester_level
        self.organization_membership.save()
        user = User.objects.create_and_join(self.organization, "target@x.com", None, "X", level=target_level)

        if new_level is None:
            response = self.client.delete(f"/api/organizations/@current/members/{user.uuid}/")
        else:
            response = self.client.patch(f"/api/organizations/@current/members/{user.uuid}/", {"level": new_level})

        self.assertEqual(response.status_code, expected_status)
        membership = OrganizationMembership.objects.filter(user=user, organization=self.organization).first()
        if expected_status == 204:
            self.assertIsNone(membership)
        else:
            assert membership is not None
            self.assertEqual(membership.level, new_level if expected_status == 200 else target_level)

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("posthog.tasks.sync_billing.sync_members_to_billing.delay")
    def test_change_organization_member_level(self, mock_sync_delay):
        self.organization_membership.level = OrganizationMembership.Level.OWNER
        self.organization_membership.save()
        user = User.objects.create_user("test@x.com", None, "X")
        membership = OrganizationMembership.objects.create(user=user, organization=self.organization)
        self.assertEqual(membership.level, OrganizationMembership.Level.MEMBER)
        mock_sync_delay.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/organizations/@current/members/{user.uuid}",
                {"level": OrganizationMembership.Level.ADMIN},
            )
        self.assertEqual(response.status_code, 200)
        updated_membership = OrganizationMembership.objects.get(user=user, organization=self.organization)
        self.assertEqual(updated_membership.level, OrganizationMembership.Level.ADMIN)
        response_data = response.json()
        response_data.pop("joined_at")
        response_data.pop("updated_at")
        response_data.pop("last_login")
        self.assertDictEqual(
            response_data,
            {
                "id": str(updated_membership.id),
                "is_2fa_enabled": False,
                "has_social_auth": False,
                "user": {
                    "id": user.id,
                    "uuid": str(user.uuid),
                    "distinct_id": str(user.distinct_id),
                    "type": UserType.HUMAN,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "email": user.email,
                    "is_email_verified": None,
                    "hedgehog_config": None,
                    "role_at_organization": None,
                },
                "level": OrganizationMembership.Level.ADMIN.value,
            },
        )
        mock_sync_delay.assert_called_once_with(str(self.organization.id))

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("posthog.tasks.sync_billing.sync_members_to_billing.delay")
    def test_admin_can_promote_to_admin(self, mock_sync_delay):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        user = User.objects.create_user("test@x.com", None, "X")
        membership = OrganizationMembership.objects.create(user=user, organization=self.organization)
        self.assertEqual(membership.level, OrganizationMembership.Level.MEMBER)
        mock_sync_delay.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/organizations/@current/members/{user.uuid}",
                {"level": OrganizationMembership.Level.ADMIN},
            )
        self.assertEqual(response.status_code, 200)
        updated_membership = OrganizationMembership.objects.get(user=user, organization=self.organization)
        self.assertEqual(updated_membership.level, OrganizationMembership.Level.ADMIN)

        mock_sync_delay.assert_called_once_with(str(self.organization.id))

    @parameterized.expand(
        [
            ("admin", OrganizationMembership.Level.ADMIN, True, False, status.HTTP_200_OK),
            ("member", OrganizationMembership.Level.MEMBER, True, False, status.HTTP_403_FORBIDDEN),
            ("admin_without_entitlement", OrganizationMembership.Level.ADMIN, False, False, status.HTTP_403_FORBIDDEN),
            (
                "admin_with_organization_scoped_key",
                OrganizationMembership.Level.ADMIN,
                True,
                True,
                status.HTTP_403_FORBIDDEN,
            ),
        ]
    )
    def test_list_members_in_other_organizations(self, _name, level, entitled, scoped_key, expected_status):
        self.organization_membership.level = level
        self.organization_membership.save()
        self.organization.available_product_features = (
            [{"key": AvailableFeature.MEMBER_GOVERNANCE, "name": "Member governance"}] if entitled else []
        )
        self.organization.save()
        other_organization = Organization.objects.create(name="Other org")
        for email in ("both-a@posthog.com", "both-b@posthog.com"):
            User.objects.create_and_join(self.organization, email, None).join(organization=other_organization)
        User.objects.create_and_join(self.organization, "only@posthog.com", None)
        deactivated = User.objects.create_and_join(self.organization, "deactivated@posthog.com", None)
        deactivated.join(organization=other_organization)
        deactivated.is_active = False
        deactivated.save()
        if scoped_key:
            token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                user=self.user,
                label="Scoped key",
                secure_value=hash_key_value(token),
                scopes=["organization_member:read"],
                scoped_organizations=[str(self.organization.id)],
            )
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        response = self.client.get("/api/organizations/@current/members/in_other_organizations/?limit=1")

        self.assertEqual(response.status_code, expected_status, response.json())
        if scoped_key:
            self.assertIn("limited to specific organizations", response.json()["detail"])
        if expected_status == status.HTTP_200_OK:
            first_page = response.json()
            second_page = self.client.get(first_page["next"]).json()
            self.assertEqual(first_page["count"], 2)
            self.assertEqual(
                [user["email"] for user in first_page["results"] + second_page["results"]],
                ["both-a@posthog.com", "both-b@posthog.com"],
            )
            self.assertIsNone(second_page["next"])
            self.assertNotIn("Other org", response.content.decode())

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("posthog.tasks.sync_billing.sync_members_to_billing.delay")
    def test_change_organization_member_level_requires_admin(self, mock_sync_delay):
        user = User.objects.create_user("test@x.com", None, "X")
        membership = OrganizationMembership.objects.create(user=user, organization=self.organization)
        self.assertEqual(membership.level, OrganizationMembership.Level.MEMBER)
        mock_sync_delay.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/organizations/@current/members/{user.uuid}/",
                {"level": OrganizationMembership.Level.ADMIN},
            )

        updated_membership = OrganizationMembership.objects.get(user=user, organization=self.organization)
        self.assertEqual(updated_membership.level, OrganizationMembership.Level.MEMBER)
        self.assertDictEqual(
            response.json(),
            {
                "attr": None,
                "code": "permission_denied",
                "detail": "You can only edit others if you are an admin.",
                "type": "authentication_error",
            },
        )
        self.assertEqual(response.status_code, 403)

        mock_sync_delay.assert_not_called()

    @parameterized.expand(["patch", "delete"])
    def test_service_accounts_are_not_found_through_the_members_api(self, method: str) -> None:
        self.organization_membership.level = OrganizationMembership.Level.OWNER
        self.organization_membership.save()
        service_account = User.objects.create_and_join(
            self.organization, "deploys@example.com", None, type=UserType.SERVICE_ACCOUNT
        )

        response = getattr(self.client, method)(
            f"/api/organizations/@current/members/{service_account.uuid}/",
            {"level": OrganizationMembership.Level.ADMIN},
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, response.content)
        membership = OrganizationMembership.objects.get(user=service_account, organization=self.organization)
        self.assertEqual(membership.level, OrganizationMembership.Level.MEMBER)

    def test_cannot_change_own_organization_member_level(self):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        response = self.client.patch(
            f"/api/organizations/@current/members/{self.user.uuid}",
            {"level": OrganizationMembership.Level.MEMBER},
        )
        self.organization_membership.refresh_from_db()
        self.assertEqual(self.organization_membership.level, OrganizationMembership.Level.ADMIN)
        self.assertDictEqual(
            response.json(),
            {
                "attr": None,
                "code": "permission_denied",
                "detail": "You can't change your own access level.",
                "type": "authentication_error",
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_add_another_owner(self):
        user = User.objects.create_user("test@x.com", None, "X")
        membership: OrganizationMembership = OrganizationMembership.objects.create(
            user=user, organization=self.organization
        )
        self.organization_membership.level = OrganizationMembership.Level.OWNER
        self.organization_membership.save()
        response = self.client.patch(
            f"/api/organizations/@current/members/{user.uuid}/",
            {"level": OrganizationMembership.Level.OWNER},
        )
        self.organization_membership.refresh_from_db()
        membership.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.organization_membership.level, OrganizationMembership.Level.OWNER)
        self.assertEqual(membership.level, OrganizationMembership.Level.OWNER)
        self.assertEqual(
            OrganizationMembership.objects.filter(
                organization=self.organization, level=OrganizationMembership.Level.OWNER
            ).count(),
            2,
        )

    def test_add_owner_only_if_owner(self):
        user = User.objects.create_user("test@x.com", None, "X")
        membership: OrganizationMembership = OrganizationMembership.objects.create(
            user=user, organization=self.organization
        )
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        response = self.client.patch(
            f"/api/organizations/@current/members/{user.uuid}/",
            {"level": OrganizationMembership.Level.OWNER},
        )
        self.organization_membership.refresh_from_db()
        membership.refresh_from_db()
        self.assertDictEqual(
            response.json(),
            {
                "attr": None,
                "code": "permission_denied",
                "detail": "You can only make another member owner if you're this organization's owner.",
                "type": "authentication_error",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.organization_membership.level, OrganizationMembership.Level.ADMIN)
        self.assertEqual(membership.level, OrganizationMembership.Level.MEMBER)

    def test_list_organization_members_filter_by_email(self):
        # Create additional users
        user1 = User.objects.create_and_join(self.organization, "specific@posthog.com", None)
        User.objects.create_and_join(self.organization, "another@posthog.com", None)

        # Test filtering by email
        response = self.client.get("/api/organizations/@current/members/?email=specific@posthog.com")
        response_data = response.json()["results"]

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response_data), 1)
        self.assertEqual(response_data[0]["user"]["email"], "specific@posthog.com")
        self.assertEqual(response_data[0]["user"]["uuid"], str(user1.uuid))

    @parameterized.expand(
        [
            # No order param -> default -joined_at (newest first)
            ("default", None, "alice@posthog.com"),
            # Whitelisted orderings applied as-is
            ("joined_at_desc", "-joined_at", "alice@posthog.com"),
            ("joined_at_asc", "joined_at", "user1@posthog.com"),
            # Previously allowed but unindexed -> falls back to default
            ("disallowed_first_name", "user__first_name", "alice@posthog.com"),
            # Attempt at exfiltration via ordering -> falls back to default
            ("disallowed_password", "user__password", "alice@posthog.com"),
        ]
    )
    def test_list_organization_members_order_param(self, _name, order, expected_first_email):
        User.objects.create_and_join(self.organization, "alice@posthog.com", None, first_name="Alice")

        url = "/api/organizations/@current/members/"
        if order is not None:
            url += f"?order={order}"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()["results"]
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]["user"]["email"], expected_first_email)

    @parameterized.expand(
        [
            ("default", None, True),
            ("joined_at_desc", "-joined_at", True),
            ("joined_at_asc", "joined_at", False),
        ]
    )
    def test_list_organization_members_pages_tied_joined_at(self, _name, order, newest_first):
        for index in range(11):
            User.objects.create_and_join(self.organization, f"tied{index}@posthog.com", None)
        memberships = OrganizationMembership.objects.filter(organization=self.organization)
        memberships.update(joined_at=timezone.now())
        expected_ids = sorted(
            (str(membership_id) for membership_id in memberships.values_list("id", flat=True)), reverse=newest_first
        )

        url = "/api/organizations/@current/members/?limit=2"
        if order is not None:
            url += f"&order={order}"

        paged_ids: list[str] = []
        for offset in range(0, len(expected_ids), 2):
            response = self.client.get(f"{url}&offset={offset}")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            paged_ids += [member["id"] for member in response.json()["results"]]

        # Order-sensitive, so it catches a repeated member and a missing one together
        self.assertEqual(paged_ids, expected_ids)

    @parameterized.expand(
        [
            ("first name match", "Marketing", "marketing@example.com"),
            ("typo / transposition still matches", "marekting", "marketing@example.com"),
            ("prefix-as-you-type on first name", "Marke", "marketing@example.com"),
            ("case-insensitive", "MARKETING", "marketing@example.com"),
            ("email match", "engineering", "engineering@example.com"),
            ("last name match", "Smith", "smith@example.com"),
        ]
    )
    def test_list_organization_members_filter_by_search(self, _name, search, expected_email):
        User.objects.create_and_join(
            self.organization, "marketing@example.com", None, first_name="Marketing", last_name="Director"
        )
        User.objects.create_and_join(
            self.organization, "engineering@example.com", None, first_name="Engineering", last_name="Manager"
        )
        User.objects.create_and_join(self.organization, "smith@example.com", None, first_name="Bob", last_name="Smith")

        response = self.client.get(f"/api/organizations/@current/members/?search={search}")
        assert response.status_code == status.HTTP_200_OK
        emails = [r["user"]["email"] for r in response.json()["results"]]

        assert emails, f"expected at least one match for {search!r}, got nothing"
        assert expected_email in emails, f"expected {expected_email!r} in results, got {emails}"

    @parameterized.expand(
        [
            ("whitespace-only", "   "),
            ("empty", ""),
        ]
    )
    def test_list_organization_members_blank_search_returns_all(self, _name, search):
        User.objects.create_and_join(self.organization, "extra@posthog.com", None)

        response = self.client.get(f"/api/organizations/@current/members/?search={search}")
        assert response.status_code == status.HTTP_200_OK
        emails = {r["user"]["email"] for r in response.json()["results"]}
        # Self-user + the one we just added should both be present
        assert "extra@posthog.com" in emails

    @parameterized.expand(
        [
            ("plain symbols", "&|!"),
            ("sql-injection-shaped", "'; DROP TABLE--"),
            ("nul bytes", "\x00\x00\x00"),
        ]
    )
    def test_list_organization_members_pathological_search_does_not_500(self, _name, search):
        response = self.client.get("/api/organizations/@current/members/", {"search": search})
        assert response.status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("at cap (200)", 200, status.HTTP_200_OK),
            ("just over cap (201)", 201, status.HTTP_400_BAD_REQUEST),
            ("very long (10k)", 10_000, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_list_organization_members_search_enforces_length_cap(self, _name, length, expected_status):
        response = self.client.get("/api/organizations/@current/members/", {"search": "a" * length})
        assert response.status_code == expected_status

        if expected_status == status.HTTP_400_BAD_REQUEST:
            body = response.json()
            assert body["attr"] == "search", f"expected error scoped to 'search', got {body}"
            assert "200 characters" in body["detail"], f"expected error detail to mention the cap, got {body['detail']}"

    @parameterized.expand(
        [
            ("email with plus tag", "alice+ops@example.com"),
            ("dotted email local part", "jane.q.public@example.com"),
        ]
    )
    def test_list_organization_members_search_matches_literal_substring_below_trigram_threshold(self, _name, email):
        User.objects.create_and_join(self.organization, email, None, first_name="Real", last_name="Person")
        User.objects.create_and_join(
            self.organization, "nomatch@unrelated.test", None, first_name="Bob", last_name="Jones"
        )

        response = self.client.get("/api/organizations/@current/members/", {"search": email})
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        match_type_by_email = {r["user"]["email"]: r["search_match_type"] for r in results}
        assert match_type_by_email.get(email) == "exact", (
            "a literal email substring must match and be labelled exact even when it scores below the trigram thresholds"
        )
        assert "nomatch@unrelated.test" not in match_type_by_email

    def test_list_organization_members_search_hides_similar_matches_when_exact_matches_exist(self):
        User.objects.create_and_join(
            self.organization, "marketing@example.com", None, first_name="Marketing", last_name="Director"
        )
        User.objects.create_and_join(
            self.organization, "promo@example.com", None, first_name="Marekting", last_name="Lead"
        )
        User.objects.create_and_join(
            self.organization, "unrelated@example.com", None, first_name="Bob", last_name="Jones"
        )

        response = self.client.get("/api/organizations/@current/members/?search=marketing")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        assert [r["user"]["email"] for r in results] == ["marketing@example.com"], (
            "similar matches must be hidden when exact matches exist"
        )
        assert results[0]["search_match_type"] == "exact"

    def test_list_organization_members_search_match_type_absent_without_search(self):
        User.objects.create_and_join(self.organization, "extra@posthog.com", None)

        response = self.client.get("/api/organizations/@current/members/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        assert results
        assert all("search_match_type" not in r for r in results)

    @parameterized.expand(
        [
            # (name, has_totp, passkeys_enabled_for_2fa, passkey_verified, expected)
            ("totp_only", True, False, False, True),
            ("passkeys_enabled_and_verified", False, True, True, True),
            ("both_totp_and_passkeys", True, True, True, True),
            ("passkeys_not_enabled_for_2fa", False, False, True, False),
            ("passkeys_unverified", False, True, False, False),
            ("no_2fa", False, False, False, False),
        ]
    )
    def test_is_2fa_enabled(self, _name, has_totp, passkeys_enabled_for_2fa, passkey_verified, expected):
        user = User.objects.create_and_join(self.organization, f"{_name}@posthog.com", None)

        if has_totp:
            TOTPDevice.objects.create(user=user, name="default", confirmed=True)

        if passkeys_enabled_for_2fa or passkey_verified:
            user.passkeys_enabled_for_2fa = passkeys_enabled_for_2fa
            user.save()
            WebauthnCredential.objects.create(
                user=user,
                credential_id=b"test_credential_id",
                label="Test Passkey",
                public_key=b"test_public_key",
                algorithm=-7,
                verified=passkey_verified,
            )

        response = self.client.get("/api/organizations/@current/members/")
        results = response.json()["results"]
        member = next(m for m in results if m["user"]["email"] == f"{_name}@posthog.com")

        self.assertEqual(member["is_2fa_enabled"], expected)

    @parameterized.expand(
        [
            # `@`-anchored, so a domain that merely ends with the filter value must not match.
            (
                "email_domain",
                True,
                {"email_domain": "posthog.com"},
                {"user1@posthog.com", "inside@posthog.com"},
            ),
            (
                "outside_verified_domains",
                True,
                {"outside_verified_domains": "true"},
                {"outside@hedgebox.net", "lookalike@notposthog.com"},
            ),
            # Pins which way the empty case reads: no verified domain admits nobody, so everyone is
            # outside. The opposite reading (nobody is outside) is the one that silently blocks an org.
            (
                "outside_verified_domains_with_nothing_verified",
                False,
                {"outside_verified_domains": "true"},
                {"user1@posthog.com", "inside@posthog.com", "outside@hedgebox.net", "lookalike@notposthog.com"},
            ),
        ]
    )
    def test_list_organization_members_filter_by_domain(self, _name, verify_domain, params, expected_emails):
        User.objects.create_and_join(self.organization, "inside@posthog.com", None)
        User.objects.create_and_join(self.organization, "outside@hedgebox.net", None)
        User.objects.create_and_join(self.organization, "lookalike@notposthog.com", None)
        OrganizationDomain.objects.create(
            domain="posthog.com",
            organization=self.organization,
            verified_at=timezone.now() if verify_domain else None,
        )

        response = self.client.get("/api/organizations/@current/members/", params)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertSetEqual({member["user"]["email"] for member in response.json()["results"]}, expected_emails)
