import time
import random
from datetime import timedelta

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import ANY, MagicMock, patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.utils import timezone
from django.utils.timezone import now

from parameterized import parameterized
from rest_framework import status

from posthog.api.organization_invite import parse_invite_source
from posthog.constants import AvailableFeature
from posthog.invite_analytics import invite_distinct_id
from posthog.models import User
from posthog.models.file_system.file_system_shortcut import FileSystemShortcut
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.organization_invite import OrganizationInvite
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team.team import Team
from posthog.models.user import UserType
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.products import Products
from posthog.schema_enums import ProductItemCategory

from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.role import Role, RoleMembership

NAME_SEEDS = ["John", "Jane", "Alice", "Bob", ""]


def _enable_domain_enforcement(organization: Organization, domain: str, acting_user_email: str) -> None:
    # The acting admin's own domain has to be verified too, otherwise per-request enforcement 403s
    # their invite API calls before the code under test runs.
    organization.enforce_verified_domains = True
    organization.save()
    for verified_domain in {domain, acting_user_email.split("@")[1]}:
        OrganizationDomain.objects.create(
            domain=verified_domain,
            organization=organization,
            verified_at=timezone.now(),
        )


class TestOrganizationInvitesAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

    def helper_generate_bulk_invite_payload(self, count: int):
        payload = []

        for i in range(0, count):
            payload.append(
                {
                    "target_email": f"test-{random.randint(1000000, 9999999)}@posthog.com",
                    "first_name": NAME_SEEDS[i % len(NAME_SEEDS)],
                }
            )

        return payload

    # Listing invites

    def test_cant_list_invites_for_an_alien_organization(self):
        org = Organization.objects.create(name="Alien Org")
        invite = OrganizationInvite.objects.create(target_email="siloed@posthog.com", organization=org)

        response = self.client.get(f"/api/organizations/{org.id}/invites/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json(), self.permission_denied_response())

        # Even though there's no retrieve for invites, permissions are validated first
        response = self.client.get(f"/api/organizations/{org.id}/invites/{invite.id}")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json(), self.permission_denied_response())

    def test_member_cannot_list_invites_when_members_can_invite_false(self):
        member_user = self._create_user("member@posthog.com")
        self.client.force_login(member_user)

        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.ORGANIZATION_INVITE_SETTINGS},
        ]
        self.organization.members_can_invite = False
        self.organization.save()

        OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="hidden@posthog.com",
            level=OrganizationMembership.Level.MEMBER,
        )

        response = self.client.get(f"/api/organizations/{self.organization.id}/invites/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], [])

    def test_member_can_list_invites_when_members_can_invite_true(self):
        member_user = self._create_user("member@posthog.com")
        self.client.force_login(member_user)

        self.organization.members_can_invite = True
        self.organization.save()

        invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="visible@posthog.com",
            level=OrganizationMembership.Level.MEMBER,
        )

        response = self.client.get(f"/api/organizations/{self.organization.id}/invites/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [row["id"] for row in response.json()["results"]]
        self.assertIn(str(invite.id), ids)

    def test_member_cannot_list_invites_for_higher_levels(self):
        member_user = self._create_user("member@posthog.com")
        self.client.force_login(member_user)

        self.organization.members_can_invite = True
        self.organization.save()

        member_invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="peer@posthog.com",
            level=OrganizationMembership.Level.MEMBER,
        )
        admin_invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="future-admin@posthog.com",
            level=OrganizationMembership.Level.ADMIN,
        )

        response = self.client.get(f"/api/organizations/{self.organization.id}/invites/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [row["id"] for row in response.json()["results"]]
        self.assertIn(str(member_invite.id), ids)
        self.assertNotIn(str(admin_invite.id), ids)

    def test_admin_can_list_invites_for_all_levels(self):
        admin_user = self._create_user("admin@posthog.com", level=OrganizationMembership.Level.ADMIN)
        self.client.force_login(admin_user)

        member_invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="peer@posthog.com",
            level=OrganizationMembership.Level.MEMBER,
        )
        admin_invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="another-admin@posthog.com",
            level=OrganizationMembership.Level.ADMIN,
        )

        response = self.client.get(f"/api/organizations/{self.organization.id}/invites/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [row["id"] for row in response.json()["results"]]
        self.assertIn(str(member_invite.id), ids)
        self.assertIn(str(admin_invite.id), ids)

    # Creating invites

    @patch("posthoganalytics.capture")
    def test_add_organization_invite_email_required(self, mock_capture):
        response = self.client.post("/api/organizations/@current/invites/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response_data = response.json()
        self.assertDictEqual(
            response_data,
            {
                "type": "validation_error",
                "code": "required",
                "detail": "This field is required.",
                "attr": "target_email",
            },
        )

        mock_capture.assert_not_called()

    @patch("posthoganalytics.capture")
    def test_add_organization_invite_with_email(self, mock_capture):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        email = "x@x.com"

        with self.settings(EMAIL_ENABLED=True, SITE_URL="http://test.posthog.com"):
            response = self.client.post(
                "/api/organizations/@current/invites/",
                {"target_email": email},
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(OrganizationInvite.objects.exists())
        response_data = response.json()
        invite_id = response_data.pop("id")
        response_data.pop("created_at")
        response_data.pop("updated_at")
        self.assertDictEqual(
            response_data,
            {
                "target_email": email,
                "first_name": "",
                "created_by": {
                    "id": self.user.id,
                    "uuid": str(self.user.uuid),
                    "distinct_id": self.user.distinct_id,
                    "email": self.user.email,
                    "first_name": self.user.first_name,
                    "last_name": self.user.last_name,
                    "is_email_verified": self.user.is_email_verified,
                    "hedgehog_config": None,
                    "type": "human",
                    "role_at_organization": None,
                },
                "is_expired": False,
                "level": 1,
                "emailing_attempt_made": True,
                "email_suppressed": False,
                "message": None,
                "private_project_access": [],
            },
        )

        capture_props = {
            "name_provided": False,
            "current_invite_count": 1,
            "current_member_count": 1,
            "email_available": True,
            "is_bulk": False,
        }

        # Assert capture call for invitee
        mock_capture.assert_any_call(
            event="user invited",
            distinct_id=invite_distinct_id(invite_id),
            properties=capture_props,
            groups={"instance": ANY, "organization": str(self.team.organization_id)},
        )

        # Assert capture call for inviting party
        mock_capture.assert_any_call(
            event="team member invited",
            distinct_id=self.user.distinct_id,
            properties={**capture_props, "$current_url": None, "$session_id": None},
            groups={
                "instance": ANY,
                "organization": str(self.team.organization_id),
                "project": str(self.team.uuid),
            },
        )

        self.assertEqual(mock_capture.call_count, 2)

        # Assert invite email is sent
        self.assertEqual(len(mail.outbox), 1)
        self.assertListEqual(mail.outbox[0].to, [email])
        self.assertEqual(mail.outbox[0].reply_to, [self.user.email])  # Reply-To is set to the inviting user

    @parameterized.expand(
        [
            ("suppressed", 422, {"type": "invalid_request", "code": "recipient_suppressed"}, True),
            ("unreachable", 422, {"type": "invalid_request", "code": "recipient_unreachable"}, True),
            ("sent", 202, {"message_id": "m1"}, False),
        ]
    )
    @patch("posthog.email.requests.post")
    @patch("posthog.tasks.email.ph_scoped_capture")
    def test_add_organization_invite_flags_an_address_workflows_refuses(
        self, _name, status_code, body, expected_suppressed, mock_scoped_capture, mock_post
    ):
        mock_post.return_value = MagicMock(status_code=status_code, text="error", json=MagicMock(return_value=body))
        capture = mock_scoped_capture.return_value.__enter__.return_value

        with self.settings(
            EMAIL_ENABLED=True,
            SITE_URL="http://test.posthog.com",
            POSTHOG_TRANSACTIONAL_EMAIL_API_KEY="phs_test",
            POSTHOG_HOST="https://us.posthog.com",
        ):
            response = self.client.post("/api/organizations/@current/invites/", {"target_email": "x@x.com"})

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(mock_post.call_args.kwargs["json"]["to"], "x@x.com")
        list_response = self.client.get("/api/organizations/@current/invites/")
        self.assertEqual(list_response.json()["results"][0]["email_suppressed"], expected_suppressed)
        events = [c.kwargs["event"] for c in capture.call_args_list]
        self.assertEqual(events, ["invite email suppressed"] if expected_suppressed else [])
        if expected_suppressed:
            assert capture.call_args.kwargs["distinct_id"] == str(self.user.distinct_id)
            assert capture.call_args.kwargs["properties"]["$update_person_last_seen_at"] is False

    @patch("posthoganalytics.capture")
    def test_add_organization_invite_with_email_on_instance_but_send_email_prop_false(self, mock_capture):
        """
        Email is available on the instance, but the user creating the invite does not want to send an email to the invitee.
        """
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        email = "x@x.com"

        with self.settings(EMAIL_ENABLED=True, SITE_URL="http://test.posthog.com"):
            response = self.client.post(
                "/api/organizations/@current/invites/", {"target_email": email, "send_email": False}
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(OrganizationInvite.objects.exists())

        # Assert invite email is not sent
        self.assertEqual(len(mail.outbox), 0)

    def test_create_invites_for_the_same_email_multiple_times_deletes_older_invites(self):
        email = "x@posthog.com"
        count = OrganizationInvite.objects.count()

        for _ in range(0, 3):
            response = self.client.post("/api/organizations/@current/invites/", {"target_email": email})
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            obj = OrganizationInvite.objects.get(id=response.json()["id"])
            self.assertEqual(obj.target_email, email)
            self.assertEqual(obj.created_by, self.user)

        self.assertEqual(OrganizationInvite.objects.count(), count + 1)

    def test_can_specify_private_project_access_in_invite(self):
        email = "x@posthog.com"
        count = OrganizationInvite.objects.count()
        private_team = Team.objects.create(organization=self.organization, name="Private Team")

        # Set up new access control system - restrict project to no default access
        AccessControl.objects.create(
            team=private_team,
            access_level="none",
            resource="project",
            resource_id=str(private_team.id),
        )
        # Grant admin access to current user
        AccessControl.objects.create(
            team=private_team,
            access_level="admin",
            resource="project",
            resource_id=str(private_team.id),
            organization_member=self.organization_membership,
        )
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "private_project_access": [{"id": private_team.id, "level": "admin"}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        obj = OrganizationInvite.objects.get(id=response.json()["id"])
        self.assertEqual(obj.level, OrganizationMembership.Level.MEMBER)
        self.assertEqual(obj.private_project_access, [{"id": private_team.id, "level": "admin"}])
        self.assertEqual(OrganizationInvite.objects.count(), count + 1)

        # if member of org but admin of team, should be able to invite new project admins to private project
        org_membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        org_membership.level = OrganizationMembership.Level.MEMBER
        org_membership.save()
        email = "y@posthog.com"
        count = OrganizationInvite.objects.count()
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "private_project_access": [{"id": private_team.id, "level": "admin"}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        obj = OrganizationInvite.objects.get(id=response.json()["id"])
        self.assertEqual(obj.level, OrganizationMembership.Level.MEMBER)
        self.assertEqual(obj.private_project_access, [{"id": private_team.id, "level": "admin"}])
        self.assertEqual(OrganizationInvite.objects.count(), count + 1)

    def test_can_invite_to_private_project_if_user_has_implicit_access_to_team(self):
        """
        Org admins and owners can invite to any private project, even if they're not an explicit admin of the team
        because they have implicit access due to their org membership level.
        """
        org_membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        org_membership.level = OrganizationMembership.Level.ADMIN
        org_membership.save()

        email = "x@posthog.com"
        count = OrganizationInvite.objects.count()
        private_team = Team.objects.create(organization=self.organization, name="Private Team")

        # Set up new access control system - restrict project to no default access
        AccessControl.objects.create(
            team=private_team,
            access_level="none",
            resource="project",
            resource_id=str(private_team.id),
        )
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "private_project_access": [{"id": private_team.id, "level": "admin"}],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        obj = OrganizationInvite.objects.get(id=response.json()["id"])
        self.assertEqual(obj.level, OrganizationMembership.Level.MEMBER)
        self.assertEqual(obj.private_project_access, [{"id": private_team.id, "level": "admin"}])
        self.assertEqual(OrganizationInvite.objects.count(), count + 1)
        # reset the org membership level in case it's used in other tests
        org_membership.level = OrganizationMembership.Level.MEMBER
        org_membership.save()

    def test_invite_fails_if_team_in_private_project_access_not_in_org(self):
        email = "x@posthog.com"
        count = OrganizationInvite.objects.count()
        other_org = Organization.objects.create(name="Other Org")
        team_in_other_org = Team.objects.create(organization=other_org, name="Private Team")

        # Set up new access control system - restrict project to no default access
        AccessControl.objects.create(
            team=team_in_other_org,
            access_level="none",
            resource="project",
            resource_id=str(team_in_other_org.id),
        )
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "private_project_access": [{"id": team_in_other_org.id, "level": "admin"}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response_data = response.json()
        self.assertDictEqual(
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Project does not exist on this organization, or it is private and you do not have access to it.",
                "attr": "private_project_access",
            },
            response_data,
        )
        self.assertEqual(OrganizationInvite.objects.count(), count)

    @parameterized.expand(
        [
            (subject, most_specific, bulk, False)
            for subject in ["default", "default_role", "member"]
            for most_specific in [False, True]
            for bulk in [False, True]
        ]
        + [
            (subject, most_specific, False, True)
            for subject in ["default_role", "member"]
            for most_specific in [False, True]
        ]
    )
    def test_invite_fails_if_inviter_does_not_have_access_to_team(
        self, subject: str, most_specific: bool, bulk: bool, under_member_default: bool
    ) -> None:
        email = "invitee@example.com"
        count = OrganizationInvite.objects.count()
        private_team = Team.objects.create(organization=self.organization, name="Private Team")
        self.organization.uses_most_specific_access_resolution = most_specific
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        role = None
        if subject == "default_role":
            role = Role.objects.create(name="Restricted role", organization=self.organization)
            self.organization.default_role = role
            RoleMembership.objects.create(role=role, user=self.user, organization_member=self.organization_membership)
        self.organization.save()

        AccessControl.objects.create(
            team=private_team,
            access_level="none",
            resource="project",
            resource_id=str(private_team.id),
            role=role,
            organization_member=self.organization_membership if subject == "member" else None,
        )
        if under_member_default:
            AccessControl.objects.create(
                team=private_team, access_level="member", resource="project", resource_id=str(private_team.id)
            )
        denied_response = self.client.get(f"/api/projects/{private_team.id}/")
        self.assertEqual(denied_response.status_code, status.HTTP_404_NOT_FOUND)
        payload = {
            "target_email": email,
            "level": OrganizationMembership.Level.MEMBER,
            "private_project_access": [{"id": private_team.id, "level": "admin"}],
        }
        response = self.client.post(
            "/api/organizations/@current/invites/bulk/" if bulk else "/api/organizations/@current/invites/",
            [{"target_email": "other-invitee@example.com"}, payload] if bulk else payload,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response_data = response.json()
        self.assertDictEqual(
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Project does not exist on this organization, or it is private and you do not have access to it.",
                "attr": "private_project_access",
            },
            response_data,
        )
        self.assertEqual(OrganizationInvite.objects.count(), count)

    def test_invite_fails_if_inviter_level_is_lower_than_requested_level(self):
        email = "x@posthog.com"
        count = OrganizationInvite.objects.count()
        private_team = Team.objects.create(organization=self.organization, name="Private Team")
        organization_membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        organization_membership.level = OrganizationMembership.Level.MEMBER
        organization_membership.save()

        # Set up new access control system - restrict project to no default access
        AccessControl.objects.create(
            team=private_team,
            access_level="none",
            resource="project",
            resource_id=str(private_team.id),
        )
        # Grant member access to current user
        AccessControl.objects.create(
            team=private_team,
            access_level="member",
            resource="project",
            resource_id=str(private_team.id),
            organization_member=self.organization_membership,
        )
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "private_project_access": [{"id": private_team.id, "level": "admin"}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response_data = response.json()
        self.assertDictEqual(
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "You cannot invite to a restricted project with a higher level than your own.",
                "attr": "private_project_access",
            },
            response_data,
        )
        self.assertEqual(OrganizationInvite.objects.count(), count)

    @parameterized.expand(
        [
            (subject, most_specific, False)
            for subject in ["default", "role", "member"]
            for most_specific in [False, True]
        ]
        + [(subject, most_specific, True) for subject in ["role", "member"] for most_specific in [False, True]]
    )
    def test_invite_fails_if_inviter_level_is_lower_than_requested_level_on_member_restricted_project(
        self, subject: str, most_specific: bool, under_admin_default: bool
    ) -> None:
        email = "invitee@example.com"
        count = OrganizationInvite.objects.count()
        restricted_team = Team.objects.create(organization=self.organization, name="Member-Restricted Team")
        organization_membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        organization_membership.level = OrganizationMembership.Level.MEMBER
        organization_membership.save()

        self.organization.uses_most_specific_access_resolution = most_specific
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        role = None
        if subject == "role":
            role = Role.objects.create(name="Member role", organization=self.organization)
            RoleMembership.objects.create(role=role, user=self.user, organization_member=organization_membership)
        AccessControl.objects.create(
            team=restricted_team,
            access_level="member",
            resource="project",
            resource_id=str(restricted_team.id),
            role=role,
            organization_member=organization_membership if subject == "member" else None,
        )
        if under_admin_default:
            AccessControl.objects.create(
                team=restricted_team, access_level="admin", resource="project", resource_id=str(restricted_team.id)
            )
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "private_project_access": [{"id": restricted_team.id, "level": "admin"}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response_data = response.json()
        self.assertDictEqual(
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "You cannot invite to a restricted project with a higher level than your own.",
                "attr": "private_project_access",
            },
            response_data,
        )
        self.assertEqual(OrganizationInvite.objects.count(), count)

    def test_cannot_create_invite_for_another_org(self):
        another_org = Organization.objects.create(name="Another Org")

        count = OrganizationInvite.objects.count()
        email = "x@posthog.com"
        response = self.client.post(f"/api/organizations/{another_org.id}/invites/", {"target_email": email})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json(), self.permission_denied_response())

        self.assertEqual(OrganizationInvite.objects.count(), count)

    def test_invite_creation_rejects_message_over_length_limit(self):
        count = OrganizationInvite.objects.count()
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {"target_email": "x@posthog.com", "message": "a" * 1001},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "message")
        self.assertEqual(response.json()["code"], "max_length")
        self.assertEqual(OrganizationInvite.objects.count(), count)

    @parameterized.expand(
        [
            ("plus_addressed", "newperson+alias@posthog.com", "plus_addressing_not_allowed"),
            ("zero_width_space", "newperson@posthog\u200b.com", "lookalike_characters_not_allowed"),
        ]
    )
    def test_invite_creation_disallowed_with_unsupported_email(self, _name, target_email, code):
        count = OrganizationInvite.objects.count()
        response = self.client.post("/api/organizations/@current/invites/", {"target_email": target_email})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], code)
        self.assertEqual(OrganizationInvite.objects.count(), count)

    @parameterized.expand(
        [
            ("blocks_unverified_domain", "newperson@gmail.com", status.HTTP_400_BAD_REQUEST),
            ("allows_verified_domain", "newperson@hogflix.com", status.HTTP_201_CREATED),
        ]
    )
    def test_invite_restricted_to_verified_domain_when_enforcement_on(self, _name, email, expected_status):
        _enable_domain_enforcement(self.organization, "hogflix.com", self.user.email)

        response = self.client.post("/api/organizations/@current/invites/", {"target_email": email})

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == status.HTTP_400_BAD_REQUEST:
            self.assertEqual(response.json()["code"], "verified_domain_required")
            self.assertFalse(OrganizationInvite.objects.filter(target_email=email).exists())
        else:
            self.assertTrue(OrganizationInvite.objects.filter(target_email=email).exists())

    # Bulk create invites

    @patch("posthoganalytics.capture")
    def test_allow_bulk_creating_invites(self, mock_capture):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))

        count = OrganizationInvite.objects.count()
        payload = self.helper_generate_bulk_invite_payload(7)

        with self.settings(EMAIL_ENABLED=True, SITE_URL="http://test.posthog.com"):
            response = self.client.post(
                "/api/organizations/@current/invites/bulk/?source=dashboard_sharing&access_configured=false",
                payload,
                format="json",
                headers={"X-Posthog-Session-Id": "123", "Referer": "http://test.posthog.com/my-url"},
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        response_data = response.json()

        self.assertEqual(OrganizationInvite.objects.count(), count + 7)

        self.assertEqual(len(response_data), 7)

        # Check objects are properly saved and response matches
        for i, item in enumerate(response_data):
            instance = OrganizationInvite.objects.get(id=item["id"])
            self.assertEqual(instance.target_email, payload[i]["target_email"])
            self.assertEqual(instance.target_email, item["target_email"])
            self.assertEqual(instance.first_name, payload[i]["first_name"])
            self.assertEqual(instance.first_name, item["first_name"])

        # Emails should be sent
        self.assertEqual(len(mail.outbox), 7)

        # Assert capture was called
        mock_capture.assert_any_call(
            event="bulk invite executed",
            distinct_id=self.user.distinct_id,
            properties={
                "invitee_count": 7,
                "name_count": sum(1 for user in payload if user["first_name"]),
                "current_invite_count": 7,
                "current_member_count": 1,
                "email_available": True,
                "$session_id": "123",
                "$current_url": "http://test.posthog.com/my-url",
                "invite_source": "dashboard_sharing",
                "invite_access_configured": False,
            },
            groups={
                "instance": ANY,
                "organization": str(self.team.organization_id),
                "project": str(self.team.uuid),
            },
        )

        team_member_invited = next(c for c in mock_capture.call_args_list if c.kwargs["event"] == "team member invited")
        self.assertEqual(team_member_invited.kwargs["properties"]["invite_source"], "dashboard_sharing")
        self.assertIs(team_member_invited.kwargs["properties"]["invite_access_configured"], False)

        # Assert capture call for invitee
        mock_capture.assert_any_call(
            event="user invited",
            distinct_id=invite_distinct_id(OrganizationInvite.objects.last().id),  # type: ignore
            properties={
                "name_provided": True,
                "current_invite_count": 7,
                "current_member_count": 1,
                "email_available": True,
                "is_bulk": True,
            },
            groups={"instance": ANY, "organization": str(self.team.organization_id)},
        )

    @parameterized.expand(
        [
            ("snake_case_key", "dashboard_sharing", "dashboard_sharing"),
            ("free_text", "Dashboard sharing!", None),
            ("too_long", "a" * 65, None),
            ("missing", None, None),
        ]
    )
    def test_parse_invite_source(self, _name, source, expected):
        self.assertEqual(parse_invite_source(source), expected)

    def test_maximum_20_invites_per_request(self):
        count = OrganizationInvite.objects.count()
        payload = self.helper_generate_bulk_invite_payload(21)

        with self.settings(
            EMAIL_ENABLED=True,
            EMAIL_HOST="localhost",
            SITE_URL="http://test.posthog.com",
        ):
            response = self.client.post("/api/organizations/@current/invites/bulk/", payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "max_length",
                "detail": "A maximum of 20 invites can be sent in a single request.",
                "attr": None,
            },
        )

        # No invites created
        self.assertEqual(OrganizationInvite.objects.count(), count)

        # No emails should be sent
        self.assertEqual(len(mail.outbox), 0)

    def test_invites_are_created_atomically(self):
        count = OrganizationInvite.objects.count()
        payload = self.helper_generate_bulk_invite_payload(5)
        payload[4]["target_email"] = None

        with self.settings(
            EMAIL_ENABLED=True,
            EMAIL_HOST="localhost",
            SITE_URL="http://test.posthog.com",
        ):
            response = self.client.post("/api/organizations/@current/invites/bulk/", payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # No invites created
        self.assertEqual(OrganizationInvite.objects.count(), count)

        # No emails should be sent
        self.assertEqual(len(mail.outbox), 0)

    def test_cannot_bulk_create_invites_for_another_organization(self):
        another_org = Organization.objects.create()

        count = OrganizationInvite.objects.count()
        payload = self.helper_generate_bulk_invite_payload(3)

        with self.settings(
            EMAIL_ENABLED=True,
            EMAIL_HOST="localhost",
            SITE_URL="http://test.posthog.com",
        ):
            response = self.client.post(
                f"/api/organizations/{another_org.id}/invites/bulk/",
                payload,
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json(), self.permission_denied_response())

        # No invites created
        self.assertEqual(OrganizationInvite.objects.count(), count)

        # No emails should be sent
        self.assertEqual(len(mail.outbox), 0)

    # Deleting invites

    def test_delete_organization_invite_if_plain_member(self):
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        invite = OrganizationInvite.objects.create(organization=self.organization)
        response = self.client.delete(f"/api/organizations/@current/invites/{invite.id}")
        # Members should not be able to delete invites
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("Your organization access level is insufficient", response.json()["detail"])
        # Invite should still exist
        self.assertTrue(OrganizationInvite.objects.filter(id=invite.id).exists())

    def test_delete_organization_invite_if_admin(self):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        invite = OrganizationInvite.objects.create(organization=self.organization)
        response = self.client.delete(f"/api/organizations/@current/invites/{invite.id}")
        # Admins should be able to delete invites
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(response.content, b"")  # Empty response
        # Invite should be deleted
        self.assertFalse(OrganizationInvite.objects.filter(id=invite.id).exists())

    def test_delete_organization_invite_if_owner(self):
        self.organization_membership.level = OrganizationMembership.Level.OWNER
        self.organization_membership.save()
        invite = OrganizationInvite.objects.create(organization=self.organization)
        response = self.client.delete(f"/api/organizations/@current/invites/{invite.id}")
        # Owners should be able to delete invites
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(response.content, b"")  # Empty response
        # Invite should be deleted
        self.assertFalse(OrganizationInvite.objects.filter(id=invite.id).exists())

    # Combine pending invites

    def test_combine_pending_invites_combines_levels_and_project_access(self):
        admin_user = self._create_user("admin@posthog.com", level=OrganizationMembership.Level.ADMIN)
        self.client.force_login(admin_user)

        email = "x@posthog.com"
        private_team_1 = Team.objects.create(organization=self.organization, name="Private Team 1")
        private_team_2 = Team.objects.create(organization=self.organization, name="Private Team 2")

        # Set up new access control system for both teams
        for team in [private_team_1, private_team_2]:
            # Restrict project to no default access
            AccessControl.objects.create(
                team=team,
                access_level="none",
                resource="project",
                resource_id=str(team.id),
            )
            # Grant admin access to current user
            AccessControl.objects.create(
                team=team,
                access_level="admin",
                resource="project",
                resource_id=str(team.id),
                organization_member=self.organization_membership,
            )

        # Create first invite with member access to team 1
        first_invite = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "private_project_access": [{"id": private_team_1.id, "level": "member"}],
            },
        ).json()

        # Create second invite with admin access to team 2
        second_invite = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.ADMIN,
                "private_project_access": [{"id": private_team_2.id, "level": "admin"}],
            },
        ).json()

        # Create third invite combining previous invites
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "private_project_access": [{"id": private_team_1.id, "level": "admin"}],
                "combine_pending_invites": True,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        combined_invite = response.json()

        # Check that previous invites are deleted
        self.assertFalse(OrganizationInvite.objects.filter(id=first_invite["id"]).exists())
        self.assertFalse(OrganizationInvite.objects.filter(id=second_invite["id"]).exists())

        # Check that the new invite has the highest level (ADMIN)
        self.assertEqual(combined_invite["level"], OrganizationMembership.Level.ADMIN)

        # Check that private project access is combined with highest levels
        expected_access = [
            {"id": private_team_1.id, "level": "admin"},
            {"id": private_team_2.id, "level": "admin"},
        ]
        self.assertEqual(len(combined_invite["private_project_access"]), 2)
        for access in expected_access:
            self.assertIn(access, combined_invite["private_project_access"])

    def test_combine_pending_invites_with_no_existing_invites(self):
        email = "x@posthog.com"
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "combine_pending_invites": True,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        invite = response.json()
        self.assertEqual(invite["level"], OrganizationMembership.Level.MEMBER)
        self.assertEqual(invite["target_email"], email)
        self.assertEqual(invite["private_project_access"], [])

    @time_machine.travel("2024-01-10", tick=False)
    def test_combine_pending_invites_with_expired_invites(self):
        email = "xyz@posthog.com"

        # Create an expired invite
        with time_machine.travel("2023-01-05", tick=False):
            OrganizationInvite.objects.create(
                organization=self.organization,
                target_email=email,
                level=OrganizationMembership.Level.ADMIN,
            )

        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "combine_pending_invites": True,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        invite = response.json()

        # Check that the new invite uses its own level, not the expired invite's level
        self.assertEqual(invite["level"], OrganizationMembership.Level.MEMBER)
        self.assertEqual(invite["target_email"], email)
        self.assertEqual(invite["private_project_access"], [])

    def test_combine_pending_invites_false_expires_existing_invites(self):
        admin_user = self._create_user("admin@posthog.com", level=OrganizationMembership.Level.ADMIN)
        self.client.force_login(admin_user)

        email = "x@posthog.com"

        # Create first invite
        first_invite = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.ADMIN,
            },
        ).json()

        # Create second invite with combine_pending_invites=False
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {
                "target_email": email,
                "level": OrganizationMembership.Level.MEMBER,
                "combine_pending_invites": False,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        new_invite = response.json()

        # Check that previous invite is deleted
        self.assertFalse(OrganizationInvite.objects.filter(id=first_invite["id"]).exists())

        # Check that new invite uses its own level
        self.assertEqual(new_invite["level"], OrganizationMembership.Level.MEMBER)

    @parameterized.expand(
        [
            ("combine_above_level", True, OrganizationMembership.Level.ADMIN, False),
            ("combine_above_project_access", True, OrganizationMembership.Level.MEMBER, True),
            ("replace_above_level", False, OrganizationMembership.Level.ADMIN, False),
            ("replace_above_project_access", False, OrganizationMembership.Level.MEMBER, True),
        ]
    )
    def test_member_reinvite_keeps_pending_invite_above_their_grant(
        self, _name: str, combine: bool, existing_level: OrganizationMembership.Level, with_private_access: bool
    ) -> None:
        owner = self._create_user("owner@posthog.com", level=OrganizationMembership.Level.OWNER)
        member = self._create_user("member@posthog.com")
        email = "x@posthog.com"
        private_access: list[dict[str, int | str]] = []
        if with_private_access:
            private_team = Team.objects.create(organization=self.organization, name="Private Team")
            AccessControl.objects.create(
                team=private_team, access_level="none", resource="project", resource_id=str(private_team.id)
            )
            private_access = [{"id": private_team.id, "level": "admin"}]
        existing_invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email=email,
            level=existing_level,
            private_project_access=private_access,
            created_by=owner,
        )
        self.client.force_login(member)

        response = self.client.post(
            "/api/organizations/@current/invites/",
            {"target_email": email, "level": OrganizationMembership.Level.MEMBER, "combine_pending_invites": combine},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["level"], OrganizationMembership.Level.MEMBER)
        self.assertEqual(response.json()["private_project_access"], [])
        self.assertTrue(
            OrganizationInvite.objects.filter(
                id=existing_invite.id, level=existing_level, private_project_access=private_access, created_by=owner
            ).exists()
        )

    def test_member_cannot_invite_admin(self):
        # Create a member user
        member_user = self._create_user("member@posthog.com")

        # Login as the member
        self.client.force_login(member_user)

        # Try to invite an admin as an member
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "new_admin@posthog.com",
                "level": OrganizationMembership.Level.ADMIN,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.json()["detail"],
            "You cannot invite a user with a higher permission level than your own.",
        )

        self.assertEqual(OrganizationInvite.objects.filter(target_email="new_admin@posthog.com").count(), 0)

    def test_admin_cannot_invite_owner(self):
        # Create an admin user
        admin_user = self._create_user("admin@posthog.com", level=OrganizationMembership.Level.ADMIN)

        # Login as the admin
        self.client.force_login(admin_user)

        # Try to invite an owner as an admin
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "new_owner@posthog.com",
                "level": OrganizationMembership.Level.OWNER,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.json()["detail"],
            "You cannot invite a user with a higher permission level than your own.",
        )

        # Verify no invite was created
        self.assertEqual(OrganizationInvite.objects.filter(target_email="new_owner@posthog.com").count(), 0)

    def test_member_can_invite_member(self):
        # Create a member user
        member_user = self._create_user("member@posthog.com")

        # Login as the member
        self.client.force_login(member_user)

        # Try to invite a member as a member (same level)
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "new_member@posthog.com",
                "level": OrganizationMembership.Level.MEMBER,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify invite was created
        self.assertEqual(OrganizationInvite.objects.filter(target_email="new_member@posthog.com").count(), 1)
        invite = OrganizationInvite.objects.get(target_email="new_member@posthog.com")
        self.assertEqual(invite.level, OrganizationMembership.Level.MEMBER)

    def test_admin_can_invite_admin(self):
        # Create an admin user
        admin_user = self._create_user("admin@posthog.com", level=OrganizationMembership.Level.ADMIN)

        # Login as the admin
        self.client.force_login(admin_user)

        # Try to invite an admin as an admin (same level)
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "new_admin@posthog.com",
                "level": OrganizationMembership.Level.ADMIN,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify invite was created
        self.assertEqual(OrganizationInvite.objects.filter(target_email="new_admin@posthog.com").count(), 1)
        invite = OrganizationInvite.objects.get(target_email="new_admin@posthog.com")
        self.assertEqual(invite.level, OrganizationMembership.Level.ADMIN)

    def test_bulk_invite_with_higher_permission_level(self):
        # Create a member user
        member_user = self._create_user("member@posthog.com")

        # Login as the member
        self.client.force_login(member_user)

        # Try to bulk invite users with mixed permission levels
        payload = [
            {
                "target_email": "new_member@posthog.com",
                "level": OrganizationMembership.Level.MEMBER,
            },
            {
                "target_email": "new_admin@posthog.com",
                "level": OrganizationMembership.Level.ADMIN,
            },
            {
                "target_email": "another_member@posthog.com",
                "level": OrganizationMembership.Level.MEMBER,
            },
        ]

        response = self.client.post(f"/api/organizations/{self.organization.id}/invites/bulk/", payload)

        # Should be forbidden due to the admin invite
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.json()["detail"],
            "You cannot invite a user with a higher permission level than your own.",
        )

        # Verify no invites were created
        self.assertEqual(
            OrganizationInvite.objects.filter(
                target_email__in=["new_member@posthog.com", "new_admin@posthog.com", "another_member@posthog.com"]
            ).count(),
            0,
        )

    def test_bulk_invite_with_same_permission_level(self):
        # Create a member user
        member_user = self._create_user("member@posthog.com")

        # Login as the member
        self.client.force_login(member_user)

        # Try to bulk invite users with same permission level
        payload = [
            {
                "target_email": "new_member1@posthog.com",
                "level": OrganizationMembership.Level.MEMBER,
            },
            {
                "target_email": "new_member2@posthog.com",
                "level": OrganizationMembership.Level.MEMBER,
            },
        ]

        response = self.client.post(f"/api/organizations/{self.organization.id}/invites/bulk/", payload)

        # Should be successful
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify invites were created
        self.assertEqual(
            OrganizationInvite.objects.filter(
                target_email__in=["new_member1@posthog.com", "new_member2@posthog.com"]
            ).count(),
            2,
        )

    def test_member_cannot_invite_when_members_can_invite_false_and_feature_available(self):
        """Test that members cannot invite when members_can_invite is False and ORGANIZATION_INVITE_SETTINGS is available."""
        # Create a member user
        member_user = self._create_user("member@posthog.com")
        self.client.force_login(member_user)

        # Enable ORGANIZATION_INVITE_SETTINGS feature and set members_can_invite to False
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.ORGANIZATION_INVITE_SETTINGS},
        ]
        self.organization.members_can_invite = False
        self.organization.save()

        # Try to create a single invite
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "test@posthog.com",
                "level": OrganizationMembership.Level.MEMBER,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        # Try to create bulk invites
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/bulk/",
            [
                {
                    "target_email": "test1@posthog.com",
                    "level": OrganizationMembership.Level.MEMBER,
                }
            ],
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_member_cannot_delete_invite_when_members_can_invite_false(self):
        # Create a member user and log in as them
        member_user = self._create_user("member@posthog.com")
        self.client.force_login(member_user)

        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.ORGANIZATION_INVITE_SETTINGS},
        ]
        self.organization.members_can_invite = False
        self.organization.save()

        # Create an invite as an admin (so it exists)
        admin_user = self._create_user("admin@posthog.com", level=OrganizationMembership.Level.ADMIN)
        invite = OrganizationInvite.objects.create(organization=self.organization, created_by=admin_user)

        # Try to delete as member
        response = self.client.delete(f"/api/organizations/@current/invites/{invite.id}")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(OrganizationInvite.objects.filter(id=invite.id).exists())

    def test_member_can_invite_when_members_can_invite_true_and_feature_available(self):
        """Test that members can invite when members_can_invite is True and ORGANIZATION_INVITE_SETTINGS is available."""
        # Create a member user
        member_user = self._create_user("member@posthog.com")
        self.client.force_login(member_user)

        # Enable ORGANIZATION_INVITE_SETTINGS feature and set members_can_invite to True
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.ORGANIZATION_INVITE_SETTINGS},
        ]
        self.organization.members_can_invite = True
        self.organization.save()

        # Try to create a single invite
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "test@posthog.com",
                "level": OrganizationMembership.Level.MEMBER,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Try to create bulk invites
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/bulk/",
            [
                {
                    "target_email": "test1@posthog.com",
                    "level": OrganizationMembership.Level.MEMBER,
                }
            ],
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_admin_can_always_invite_regardless_of_members_can_invite(self):
        """Test that admins can always invite regardless of members_can_invite setting."""
        # Create an admin user
        admin_user = self._create_user("admin@posthog.com", level=OrganizationMembership.Level.ADMIN)
        self.client.force_login(admin_user)

        # Enable ORGANIZATION_INVITE_SETTINGS feature and set members_can_invite to False
        self.organization.available_product_features = [{"key": AvailableFeature.ORGANIZATION_INVITE_SETTINGS}]
        self.organization.members_can_invite = False
        self.organization.save()

        # Try to create a single invite
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "test@posthog.com",
                "level": OrganizationMembership.Level.MEMBER,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Try to create bulk invites
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/bulk/",
            [
                {
                    "target_email": "test1@posthog.com",
                    "level": OrganizationMembership.Level.MEMBER,
                }
            ],
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_member_can_invite_when_feature_not_available(self):
        """Test that members can invite when ORGANIZATION_INVITE_SETTINGS feature is not available."""
        # Create a member user
        member_user = self._create_user("member@posthog.com")
        self.client.force_login(member_user)

        # Ensure ORGANIZATION_INVITE_SETTINGS feature is not available
        self.organization.available_product_features = []
        self.organization.members_can_invite = False  # This should be ignored since feature is not available
        self.organization.save()

        # Try to create a single invite
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "test@posthog.com",
                "level": OrganizationMembership.Level.MEMBER,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Try to create bulk invites
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/bulk/",
            [
                {
                    "target_email": "test1@posthog.com",
                    "level": OrganizationMembership.Level.MEMBER,
                }
            ],
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_can_invite_with_new_access_control_as_org_admin(self):
        """
        Test that organization admins can invite users to teams with the new access control system
        """
        # Create a team using new access control system (no legacy access_control field)
        team = Team.objects.create(organization=self.organization, name="New Team")

        # Create an admin user
        admin_user = self._create_user("admin@posthog.com", level=OrganizationMembership.Level.ADMIN)

        # Login as the admin
        self.client.force_login(admin_user)

        # Try to invite a user to the team
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "test@posthog.com",
                "private_project_access": [{"id": team.id, "level": "member"}],
            },
        )

        # Should be successful
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the invite was created with the correct private project access
        invite = OrganizationInvite.objects.get(target_email="test@posthog.com")
        assert invite.private_project_access is not None
        self.assertEqual(len(invite.private_project_access), 1)
        self.assertEqual(invite.private_project_access[0]["id"], team.id)
        self.assertEqual(invite.private_project_access[0]["level"], "member")

    def test_can_invite_with_new_access_control_as_org_member_to_non_private_team(self):
        """
        Test that organization members can invite users to non-private teams with the new access control system
        """
        # Create a team using new access control system (no legacy access_control field)
        team = Team.objects.create(organization=self.organization, name="New Team")

        # Create a member user
        member_user = self._create_user("member@posthog.com", level=OrganizationMembership.Level.MEMBER)

        # Login as the member
        self.client.force_login(member_user)

        # Try to invite a user to the team
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "test@posthog.com",
                "private_project_access": [{"id": team.id, "level": "member"}],
            },
        )

        # Should be successful since the team is not private
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the invite was created with the correct private project access
        invite = OrganizationInvite.objects.get(target_email="test@posthog.com")
        assert invite.private_project_access is not None
        self.assertEqual(len(invite.private_project_access), 1)
        self.assertEqual(invite.private_project_access[0]["id"], team.id)
        self.assertEqual(invite.private_project_access[0]["level"], "member")

    def test_cannot_invite_with_new_access_control_as_org_member_to_private_team(self):
        """
        Test that organization members cannot invite users to private teams with the new access control system
        """
        # Create a team using new access control system (no legacy access_control field)
        team = Team.objects.create(organization=self.organization, name="New Team")

        # Create a member user
        member_user = self._create_user("member@posthog.com", level=OrganizationMembership.Level.MEMBER)

        # Login as the member
        self.client.force_login(member_user)

        # Make the team private by creating an access control with level 'none'
        AccessControl.objects.create(team=team, resource="project", resource_id=str(team.id), access_level="none")

        # Try to invite a user to the private team
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "test@posthog.com",
                "private_project_access": [{"id": team.id, "level": "member"}],
            },
        )

        # Should fail because the team is private and the user doesn't have access
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "Project does not exist on this organization, or it is private and you do not have access to it",
            response.json()["detail"],
        )

    def test_can_invite_with_new_access_control_as_team_admin(self):
        """
        Test that team admins can invite users to private teams with the new access control system
        """
        # Create a team using new access control system (no legacy access_control field)
        team = Team.objects.create(organization=self.organization, name="New Team")

        # Create a member user
        member_user = self._create_user("member@posthog.com", level=OrganizationMembership.Level.MEMBER)
        member_membership = OrganizationMembership.objects.get(organization=self.organization, user=member_user)

        # Login as the member
        self.client.force_login(member_user)

        # Make the team private by creating an access control with level 'none'
        AccessControl.objects.create(team=team, resource="project", resource_id=str(team.id), access_level="none")

        # Give the member admin access to the team
        AccessControl.objects.create(
            team=team,
            resource="project",
            resource_id=str(team.id),
            organization_member=member_membership,
            access_level="admin",
        )

        # Try to invite a user to the private team
        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/",
            {
                "target_email": "test@posthog.com",
                "private_project_access": [{"id": team.id, "level": "member"}],
            },
        )

        # Should be successful because the user has admin access to the team
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the invite was created with the correct private project access
        invite = OrganizationInvite.objects.get(target_email="test@posthog.com")
        assert invite.private_project_access is not None
        self.assertEqual(len(invite.private_project_access), 1)
        self.assertEqual(invite.private_project_access[0]["id"], team.id)
        self.assertEqual(invite.private_project_access[0]["level"], "member")

    @patch("posthoganalytics.capture")
    def test_add_organization_invite_case_insensitive_email_normalization(self, mock_capture):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        mixed_case_email = "Test.User@Example.COM"
        expected_normalized_email = "test.user@example.com"

        with self.settings(EMAIL_ENABLED=True, SITE_URL="http://test.posthog.com"):
            response = self.client.post(
                "/api/organizations/@current/invites/",
                {"target_email": mixed_case_email},
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        invite = OrganizationInvite.objects.get()
        self.assertEqual(invite.target_email, expected_normalized_email)

        response_data = response.json()
        self.assertEqual(response_data["target_email"], expected_normalized_email)

    def test_add_organization_invite_case_insensitive_duplicate_prevention(self):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        base_email = "user@example.com"

        # Create first invite with lowercase email
        with self.settings(EMAIL_ENABLED=True, SITE_URL="http://test.posthog.com"):
            response1 = self.client.post(
                "/api/organizations/@current/invites/",
                {"target_email": base_email},
            )

        self.assertEqual(response1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(OrganizationInvite.objects.count(), 1)

        mixed_case_email = "User@Example.COM"
        with self.settings(EMAIL_ENABLED=True, SITE_URL="http://test.posthog.com"):
            response2 = self.client.post(
                "/api/organizations/@current/invites/",
                {"target_email": mixed_case_email},
            )

        self.assertEqual(response2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(OrganizationInvite.objects.count(), 1)

    @parameterized.expand(
        [
            ("single", "/api/organizations/@current/invites/", {"target_email": "existing.user@example.com"}),
            (
                "bulk_does_not_save_earlier_rows",
                "/api/organizations/@current/invites/bulk/",
                [{"target_email": "new.user@example.com"}, {"target_email": "existing.user@example.com"}],
            ),
        ]
    )
    def test_add_organization_invite_case_insensitive_existing_member_check(self, _name, url, payload):
        existing_user = User.objects.create_user(
            email="Existing.User@Example.COM", password="password123", first_name="Existing"
        )

        OrganizationMembership.objects.create(
            organization=self.organization, user=existing_user, level=OrganizationMembership.Level.MEMBER
        )

        response = self.client.post(url, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "existing_member")
        self.assertEqual(response.json()["attr"], "target_email")
        self.assertEqual(OrganizationInvite.objects.count(), 0)

    def test_cannot_invite_a_service_account_address(self):
        other_organization = Organization.objects.create(name="Other")
        User.objects.create_and_join(other_organization, "Deploys@Example.com", None, type=UserType.SERVICE_ACCOUNT)

        response = self.client.post("/api/organizations/@current/invites/", {"target_email": "deploys@example.com"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "not_human")
        self.assertEqual(OrganizationInvite.objects.count(), 0)

    def test_user_join_with_default_role(self):
        """Test that new users get assigned the default role when joining an organization"""
        # Create a role
        role = Role.objects.create(name="Test Role", organization=self.organization)

        # Set it as the default role
        self.organization.default_role = role
        self.organization.save()

        # Create a new user and have them join the organization
        new_user = User.objects.create(email="test@example.com", first_name="Test")
        membership = new_user.join(organization=self.organization)

        # Check that the user was assigned to the default role
        assert RoleMembership.objects.filter(role=role, user=new_user, organization_member=membership).exists()

    @patch("posthog.models.user.capture_exception")
    def test_user_join_does_not_assign_default_role_from_another_organization(self, mock_capture_exception):
        other_organization = Organization.objects.create(name="Other organization")
        role = Role.objects.create(name="Other organization role", organization=other_organization)
        self.organization.default_role = role
        self.organization.save()
        new_user = User.objects.create(email="test@example.com", first_name="Test")

        new_user.join(organization=self.organization)

        assert not RoleMembership.objects.filter(role=role, user=new_user).exists()
        mock_capture_exception.assert_called_once()

    def test_user_join_without_default_role(self):
        """Test that new users don't get assigned any role when no default is set"""
        # Create a new user and have them join the organization
        new_user = User.objects.create(email="test@example.com", first_name="Test")
        new_user.join(organization=self.organization)

        # Check that the user was not assigned to any roles
        assert RoleMembership.objects.filter(user=new_user).count() == 0

    def _create_api_key(self, scopes: list[str]) -> str:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=scopes,
        )
        return key_value

    @parameterized.expand(
        [
            (["organization_member:read"], "get", status.HTTP_200_OK, None),
            (["organization_member:read"], "post", status.HTTP_403_FORBIDDEN, "organization_member:write"),
            (["organization_member:write"], "post", status.HTTP_201_CREATED, None),
        ]
    )
    @patch("posthog.api.organization_invite.send_invite")
    def test_invite_api_key_scope_enforcement(self, scopes, http_method, expected_status, error_scope, _):
        api_key = self._create_api_key(scopes)
        self.client.logout()

        url = f"/api/organizations/{self.organization.id}/invites/"
        if http_method == "post":
            response = self.client.post(
                url,
                {"target_email": "scope-test-invite@posthog.com"},
                HTTP_AUTHORIZATION=f"Bearer {api_key}",
            )
        else:
            response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {api_key}")

        assert response.status_code == expected_status
        if error_scope:
            assert error_scope in response.json()["detail"]

    @patch("posthog.api.organization_invite.send_invite")
    def test_invite_delete_api_key_scope_enforcement(self, _):
        invite = OrganizationInvite.objects.create(target_email="todelete@posthog.com", organization=self.organization)
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

        api_key = self._create_api_key(["organization_member:read"])
        self.client.logout()

        response = self.client.delete(
            f"/api/organizations/{self.organization.id}/invites/{invite.id}/",
            HTTP_AUTHORIZATION=f"Bearer {api_key}",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "organization_member:write" in response.json()["detail"]

    @patch("posthog.api.organization_invite.send_invite")
    def test_invite_bulk_api_key_scope_enforcement(self, _):
        api_key = self._create_api_key(["organization_member:read"])
        self.client.logout()

        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/bulk/",
            [{"target_email": "bulk@posthog.com"}],
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {api_key}",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "organization_member:write" in response.json()["detail"]

    def test_cross_org_invite_permission_bypass(self):
        """
        Org A has members_can_invite=True and ORGANIZATION_INVITE_SETTINGS.
        Org B has members_can_invite=False and ORGANIZATION_INVITE_SETTINGS.
        User is member in both, active org = A.
        POST invite to Org B → 403.
        """
        org_b = Organization.objects.create(name="Org B")
        org_b.available_product_features = [
            {"key": AvailableFeature.ORGANIZATION_INVITE_SETTINGS},
            {"key": AvailableFeature.ACCESS_CONTROL},
        ]
        org_b.members_can_invite = False
        org_b.save()
        OrganizationMembership.objects.create(
            user=self.user, organization=org_b, level=OrganizationMembership.Level.MEMBER
        )

        # Org A allows members to invite
        self.organization.available_product_features = [
            {"key": AvailableFeature.ORGANIZATION_INVITE_SETTINGS},
            {"key": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.members_can_invite = True
        self.organization.save()

        # Switch active org to A
        self.user.current_organization = self.organization
        self.user.save()

        response = self.client.post(
            f"/api/organizations/{org_b.id}/invites/",
            {"target_email": "cross_org_test@posthog.com"},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TestOnboardingDelegationInviteAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        # Delegation grants ADMIN-level access on accept; the caller must themselves hold ADMIN+.
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _delegate_url(self) -> str:
        return f"/api/organizations/{self.organization.id}/invites/delegate/"

    def test_delegate_rejects_non_admin(self):
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        response = self.client.post(self._delegate_url(), {"target_email": "engineer@example.com"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @patch("posthog.tasks.email.send_invite.apply_async")
    @patch("posthoganalytics.capture")
    def test_delegate_creates_admin_level_invite_with_flag(self, _mock_capture, _mock_send_invite):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self._delegate_url(),
                {"target_email": "engineer@example.com", "message": "please help"},
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        invite = OrganizationInvite.objects.get(target_email="engineer@example.com")
        self.assertTrue(invite.is_setup_delegation)
        self.assertEqual(invite.level, OrganizationMembership.Level.ADMIN)
        self.assertEqual(invite.message, "please help")

        self.user.refresh_from_db()
        self.assertEqual(self.user.onboarding_delegated_to_invite_id, invite.id)
        self.assertIsNotNone(self.user.onboarding_skipped_at)
        self.assertEqual(self.user.onboarding_skipped_reason, "delegated")
        # The delegator skipped onboarding, so every released product is starred to fill the sidebar.
        released_paths = {
            product.path for product in Products.products() if product.category != ProductItemCategory.UNRELEASED
        }
        starred_paths = set(
            FileSystemShortcut.objects.filter(user=self.user, team=self.team).values_list("path", flat=True)
        )
        self.assertLessEqual(released_paths, starred_paths)

    def test_delegate_rejects_email_outside_enforced_verified_domain(self):
        # Delegation grants admin, so it must respect the same verified-domain rule as a normal invite.
        _enable_domain_enforcement(self.organization, "hogflix.com", self.user.email)
        response = self.client.post(self._delegate_url(), {"target_email": "engineer@gmail.com"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "verified_domain_required")
        self.assertFalse(OrganizationInvite.objects.filter(target_email="engineer@gmail.com").exists())

    def test_delegate_requires_target_email(self):
        response = self.client.post(self._delegate_url(), {})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_delegate_rejects_malformed_email(self):
        response = self.client.post(self._delegate_url(), {"target_email": "not-an-email"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_delegate_rejects_plus_addressed_email(self):
        response = self.client.post(self._delegate_url(), {"target_email": "engineer+alias@example.com"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "plus_addressing_not_allowed")
        self.assertFalse(OrganizationInvite.objects.filter(target_email="engineer+alias@example.com").exists())

    def test_delegate_rejects_self_delegation(self):
        response = self.client.post(self._delegate_url(), {"target_email": self.user.email})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_delegate_rejects_email_already_in_org(self):
        existing = User.objects.create_user(email="member@example.com", password=None, first_name="M")
        existing.join(organization=self.organization, level=OrganizationMembership.Level.MEMBER)

        response = self.client.post(self._delegate_url(), {"target_email": "member@example.com"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_delegate_rejects_when_existing_pending_invite(self):
        # Prior non-delegation invite for this email — don't silently clobber it.
        OrganizationInvite.objects.create(
            organization=self.organization,
            created_by=self.user,
            target_email="engineer@example.com",
            level=OrganizationMembership.Level.MEMBER,
        )
        response = self.client.post(self._delegate_url(), {"target_email": "engineer@example.com"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Generic code used to avoid leaking distinct "existing_member" vs "existing_invite" signals.
        self.assertIn("cannot_delegate_to_email", str(response.content))

    def test_delegate_acceptance_marks_delegator_only(self):
        # _mark_delegators_accepted stamps only users whose FK points at this invite.
        # The delegate is NOT a delegator — their own onboarding_delegation_accepted_at stays null.
        response = self.client.post(self._delegate_url(), {"target_email": "engineer@example.com"})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        invite = OrganizationInvite.objects.get(target_email="engineer@example.com")

        delegate = User.objects.create_user(email="engineer@example.com", password=None, first_name="Eng")
        invite.use(delegate, prevalidated=True)

        self.user.refresh_from_db()
        delegate.refresh_from_db()
        self.assertIsNotNone(self.user.onboarding_delegation_accepted_at)
        # Acceptance must not un-suppress the delegator: they explicitly exited via delegation.
        self.assertIsNotNone(self.user.onboarding_skipped_at)
        self.assertEqual(self.user.onboarding_skipped_reason, "delegated")
        # Delegate was never a delegator; stamping this field here would pollute the meaning
        # for users who happen to be a delegate in one org and a delegator in another.
        self.assertIsNone(delegate.onboarding_delegation_accepted_at)

    def test_delegate_resets_stale_accepted_timestamp_for_new_delegation(self):
        stale_invite = OrganizationInvite.objects.create(
            organization=self.organization,
            created_by=self.user,
            target_email="old-delegate@example.com",
            level=OrganizationMembership.Level.ADMIN,
            is_setup_delegation=True,
        )
        self.user.onboarding_delegated_to_invite = stale_invite
        self.user.onboarding_delegation_accepted_at = timezone.now()
        self.user.save()

        response = self.client.post(self._delegate_url(), {"target_email": "engineer@example.com"})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.onboarding_delegation_accepted_at)
        self.assertEqual(self.user.onboarding_delegated_to_invite.target_email, "engineer@example.com")


class TestOnboardingSkipAPI(APIBaseTest):
    def _skip_url(self) -> str:
        return "/api/users/@me/onboarding/skip/"

    @parameterized.expand(
        [("fresh_session", 0), ("session_older_than_sensitive_window", settings.SESSION_SENSITIVE_ACTIONS_AGE + 60)]
    )
    def test_skip_sets_timestamp_and_reason(self, _name: str, session_age_seconds: int):
        session = self.client.session
        session[settings.SESSION_COOKIE_CREATED_AT_KEY] = time.time() - session_age_seconds
        session[settings.SESSION_LAST_REAUTH_AT_KEY] = time.time() - session_age_seconds
        session.save()

        response = self.client.post(self._skip_url(), {"reason": "later", "step_at_skip": "install"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.onboarding_skipped_at)
        self.assertEqual(self.user.onboarding_skipped_reason, "later")

    def test_skip_is_idempotent_preserves_first_timestamp(self):
        response = self.client.post(self._skip_url(), {"reason": "later"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        first_ts = self.user.onboarding_skipped_at

        response = self.client.post(self._skip_url(), {"reason": "later"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.onboarding_skipped_at, first_ts)

    @patch("posthog.api.user.posthoganalytics.capture")
    def test_skip_captures_one_event(self, mock_capture):
        for _ in range(2):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self._skip_url(), {"reason": "later", "step_at_skip": "install"})
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

        skip_calls = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "onboarding skipped"]
        self.assertEqual(
            [c.kwargs["properties"] for c in skip_calls],
            [{"step_at_skip": "install", "reason": "later"}],
        )
        self.assertEqual(skip_calls[0].kwargs["groups"]["project"], str(self.team.uuid))
        self.assertEqual(skip_calls[0].kwargs["groups"]["organization"], str(self.organization.id))

    def test_skip_rejects_invalid_reason(self):
        response = self.client.post(self._skip_url(), {"reason": "nope"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_skip_rejects_delegated_reason(self):
        # The delegate endpoint is the only path that should produce reason="delegated".
        response = self.client.post(self._skip_url(), {"reason": "delegated"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_skip_clears_stale_delegation_fk(self):
        # If a user previously delegated but then changes their mind to "later",
        # clear the stale delegation link so the redirect-suppression state stays consistent.
        invite = OrganizationInvite.objects.create(
            organization=self.organization,
            created_by=self.user,
            target_email="engineer@example.com",
            level=OrganizationMembership.Level.ADMIN,
            is_setup_delegation=True,
        )
        self.user.onboarding_delegated_to_invite = invite
        self.user.onboarding_skipped_at = timezone.now()
        self.user.onboarding_skipped_reason = "delegated"
        self.user.save()

        response = self.client.post(self._skip_url(), {"reason": "later"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.onboarding_delegated_to_invite_id)
        self.assertEqual(self.user.onboarding_skipped_reason, "later")

    def test_user_patch_cannot_set_onboarding_skipped_reason(self):
        # Regression guard: DRF's Meta.read_only_fields is silently ignored for explicitly
        # declared serializer fields. The dedicated /onboarding/skip/ endpoint rejects
        # reason="delegated" and runs atomic state cleanup; the user PATCH path must NOT
        # be a back door that bypasses those guarantees.
        for attempted_value in ("delegated", "later", "other"):
            response = self.client.patch("/api/users/@me/", {"onboarding_skipped_reason": attempted_value})
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
            self.user.refresh_from_db()
            self.assertIsNone(self.user.onboarding_skipped_reason)
            self.assertIsNone(self.user.onboarding_skipped_at)

    def test_skip_does_not_delete_cross_org_stale_invite_pointer(self):
        other_org = Organization.objects.create(name="Other Org")
        other_invite = OrganizationInvite.objects.create(
            organization=other_org,
            created_by=self.user,
            target_email="cross-org@example.com",
            level=OrganizationMembership.Level.ADMIN,
            is_setup_delegation=True,
        )
        self.user.onboarding_delegated_to_invite = other_invite
        # Pointer says current org; actual invite is in another org.
        self.user.onboarding_delegated_to_organization_id = self.organization.id
        self.user.onboarding_skipped_reason = "delegated"
        self.user.save()

        response = self.client.post(self._skip_url(), {"reason": "later"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertTrue(OrganizationInvite.objects.filter(id=other_invite.id).exists())


class TestDelegationCancellationUnsuppressesRedirect(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def test_cancelling_delegation_invite_unsuppresses_redirect(self):
        delegate_url = f"/api/organizations/{self.organization.id}/invites/delegate/"
        response = self.client.post(delegate_url, {"target_email": "engineer@example.com"})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        invite = OrganizationInvite.objects.get(target_email="engineer@example.com")

        self.user.refresh_from_db()
        self.assertEqual(self.user.onboarding_delegated_to_invite_id, invite.id)
        self.assertIsNotNone(self.user.onboarding_skipped_at)
        self.assertEqual(self.user.onboarding_skipped_reason, "delegated")

        response = self.client.delete(f"/api/organizations/{self.organization.id}/invites/{invite.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        # Full redirect condition: both the FK *and* the skip timestamp/reason must be cleared
        # so the frontend's sceneLogic suppression stops firing and onboarding re-engages.
        self.user.refresh_from_db()
        self.assertIsNone(self.user.onboarding_delegated_to_invite_id)
        self.assertIsNone(self.user.onboarding_skipped_at)
        self.assertIsNone(self.user.onboarding_skipped_reason)


class TestOnboardingDelegationStateTransitionTable(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _delegate_url(self) -> str:
        return f"/api/organizations/{self.organization.id}/invites/delegate/"

    def _skip_url(self) -> str:
        return "/api/users/@me/onboarding/skip/"

    def _assert_user_state(
        self,
        *,
        reason: str | None,
        has_skip_ts: bool,
        has_invite_fk: bool,
        has_accepted_ts: bool,
    ) -> None:
        self.user.refresh_from_db()
        self.assertEqual(self.user.onboarding_skipped_reason, reason)
        self.assertEqual(self.user.onboarding_skipped_at is not None, has_skip_ts)
        self.assertEqual(self.user.onboarding_delegated_to_invite_id is not None, has_invite_fk)
        self.assertEqual(self.user.onboarding_delegation_accepted_at is not None, has_accepted_ts)

    @parameterized.expand(
        [
            (
                "delegate_sets_pending_delegation_state",
                "_run_delegate_only",
                {"reason": "delegated", "has_skip_ts": True, "has_invite_fk": True, "has_accepted_ts": False},
            ),
            (
                "delegate_then_accept_marks_accepted_without_unsuppressing",
                "_run_delegate_then_accept",
                {"reason": "delegated", "has_skip_ts": True, "has_invite_fk": False, "has_accepted_ts": True},
            ),
            (
                "delegate_then_skip_later_clears_delegation_and_keeps_skip",
                "_run_delegate_then_skip_later",
                {"reason": "later", "has_skip_ts": True, "has_invite_fk": False, "has_accepted_ts": False},
            ),
            (
                "delegate_then_cancel_unsuppresses_onboarding",
                "_run_delegate_then_cancel",
                {"reason": None, "has_skip_ts": False, "has_invite_fk": False, "has_accepted_ts": False},
            ),
        ]
    )
    def test_state_transition(self, _name: str, run_method_name: str, expected: dict) -> None:
        """Each parametrised case runs in its own Django test transaction, so DB state is
        reset between cases by the test runner — no manual reset is needed."""
        getattr(self, run_method_name)()
        self._assert_user_state(**expected)

    def _run_delegate_only(self) -> None:
        self._last_delegate_email = f"engineer-{random.randint(100000, 999999)}@example.com"
        response = self.client.post(self._delegate_url(), {"target_email": self._last_delegate_email})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)

    def _run_delegate_then_accept(self) -> None:
        self._run_delegate_only()
        invite = OrganizationInvite.objects.get(target_email=self._last_delegate_email)
        delegate = User.objects.create_user(email=self._last_delegate_email, password=None, first_name="Eng")
        invite.use(delegate, prevalidated=True)

    def _run_delegate_then_skip_later(self) -> None:
        self._run_delegate_only()
        response = self.client.post(self._skip_url(), {"reason": "later"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    def _run_delegate_then_cancel(self) -> None:
        self._run_delegate_only()
        invite = OrganizationInvite.objects.get(target_email=self._last_delegate_email)
        response = self.client.delete(f"/api/organizations/{self.organization.id}/invites/{invite.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)


class TestOnboardingDelegationMigrationIndex(APIBaseTest):
    def test_partial_index_exists_and_is_valid(self):
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT i.indisvalid
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                WHERE c.relname = 'posthog_user_onboarding_delegated_to_invite_id_idx'
                """
            )
            row = cursor.fetchone()

        self.assertIsNotNone(row)
        self.assertTrue(row[0])


@patch("posthog.permissions.TimeSensitiveActionPermission.has_permission", return_value=True)
@patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
class TestOrganizationInviteRateLimits(APIBaseTest):
    # These tests exercise OrganizationInviteBurstThrottle (50/hour) and
    # OrganizationInviteSustainedThrottle (200/day) against the live viewset.
    # Both throttles are keyed per-organization and count invites (not
    # requests), so a 20-item bulk POST consumes 20 slots.

    def setUp(self):
        super().setUp()
        cache.clear()

    def tearDown(self):
        super().tearDown()
        cache.clear()

    def _payload(self, count: int, seed: str = "burst") -> list[dict]:
        return [{"target_email": f"test-{seed}_{i}@posthog.com"} for i in range(count)]

    @patch("posthog.rate_limit.OrganizationInviteBurstThrottle.rate", new="3/hour")
    def test_burst_limit_rejects_single_invites_over_cap(self, _rate_limit_enabled_mock, _time_sensitive_mock):
        for i in range(3):
            response = self.client.post(
                "/api/organizations/@current/invites/",
                {"target_email": f"burst_{i}@posthog.com"},
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        response = self.client.post(
            "/api/organizations/@current/invites/",
            {"target_email": "burst_final@posthog.com"},
        )
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @patch("posthog.rate_limit.OrganizationInviteBurstThrottle.rate", new="10/hour")
    def test_bulk_counts_invites_not_requests(self, _rate_limit_enabled_mock, _time_sensitive_mock):
        # Two bulk requests of 6 each: the second is blocked because 6+6 > 10,
        # even though the second request is only the caller's second HTTP hit.
        response = self.client.post(
            "/api/organizations/@current/invites/bulk/",
            self._payload(6, seed="first"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        response = self.client.post(
            "/api/organizations/@current/invites/bulk/",
            self._payload(6, seed="second"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @patch("posthog.rate_limit.OrganizationInviteBurstThrottle.rate", new="5/hour")
    def test_bulk_request_larger_than_cap_is_rejected_even_on_empty_bucket(
        self, _rate_limit_enabled_mock, _time_sensitive_mock
    ):
        response = self.client.post(
            "/api/organizations/@current/invites/bulk/",
            self._payload(6, seed="oversize"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(OrganizationInvite.objects.count(), 0)

    @patch("posthog.rate_limit.OrganizationInviteBurstThrottle.rate", new="2/hour")
    def test_burst_bucket_resets_after_window(self, _rate_limit_enabled_mock, _time_sensitive_mock):
        base_time = now()
        with time_machine.travel(base_time, tick=False):
            for i in range(2):
                response = self.client.post(
                    "/api/organizations/@current/invites/",
                    {"target_email": f"reset_{i}@posthog.com"},
                )
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            response = self.client.post(
                "/api/organizations/@current/invites/",
                {"target_email": "reset_blocked@posthog.com"},
            )
            self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

        with time_machine.travel(base_time + timedelta(hours=1, seconds=1), tick=False):
            response = self.client.post(
                "/api/organizations/@current/invites/",
                {"target_email": "reset_later@posthog.com"},
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @patch("posthog.rate_limit.OrganizationInviteBurstThrottle.rate", new="1000/hour")
    @patch("posthog.rate_limit.OrganizationInviteSustainedThrottle.rate", new="3/day")
    def test_sustained_limit_caps_invites_over_longer_window(self, _rate_limit_enabled_mock, _time_sensitive_mock):
        base_time = now()
        # Space requests more than 1 hour apart (defeating any burst bucket)
        # but still well within the 24h sustained window.
        for i in range(3):
            with time_machine.travel(base_time + timedelta(hours=2 * i), tick=False):
                response = self.client.post(
                    "/api/organizations/@current/invites/",
                    {"target_email": f"sustained_{i}@posthog.com"},
                )
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        with time_machine.travel(base_time + timedelta(hours=8), tick=False):
            response = self.client.post(
                "/api/organizations/@current/invites/",
                {"target_email": "sustained_blocked@posthog.com"},
            )
            self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @patch("posthog.rate_limit.OrganizationInviteBurstThrottle.rate", new="2/hour")
    def test_rate_limit_is_scoped_per_organization(self, _rate_limit_enabled_mock, _time_sensitive_mock):
        other_org = Organization.objects.create(name="Other Org")
        OrganizationMembership.objects.create(
            user=self.user, organization=other_org, level=OrganizationMembership.Level.OWNER
        )

        for i in range(2):
            response = self.client.post(
                "/api/organizations/@current/invites/",
                {"target_email": f"scoped_{i}@posthog.com"},
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Current org is capped.
        response = self.client.post(
            "/api/organizations/@current/invites/",
            {"target_email": "scoped_over@posthog.com"},
        )
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

        # The other org has its own bucket and can still invite.
        response = self.client.post(
            f"/api/organizations/{other_org.id}/invites/",
            {"target_email": "scoped_other@posthog.com"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
