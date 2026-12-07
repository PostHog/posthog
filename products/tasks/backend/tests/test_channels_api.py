from datetime import datetime, timedelta
from uuid import UUID, uuid4

from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import override_settings
from django.utils import timezone as django_timezone

from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIClient
from temporalio.service import RPCError, RPCStatusCode

from posthog.integrations import IntegrationManager
from posthog.models import Integration, Organization, OrganizationMembership, PersonalAPIKey, Team, User
from posthog.models.oauth import OAuthAccessToken, OAuthApplication, OAuthRefreshToken
from posthog.models.personal_api_key import hash_key_value
from posthog.models.scoping import team_scope
from posthog.models.utils import generate_random_token_personal
from posthog.temporal.oauth import ARRAY_APP_CLIENT_ID_DEV, resolve_scopes

from products.canvas.backend.facade import testing as canvas_testing
from products.tasks.backend.exceptions import ComputeBillingLimitError
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.onboarding_canvas import TeachingCanvas
from products.tasks.backend.models import (
    Channel,
    ChannelFeedMessage,
    ChannelMembership,
    Task,
    TaskActivity,
    TaskClient,
    TaskClientProvenance,
    TaskRun,
    TaskThreadMessage,
)
from products.tasks.backend.push_dispatcher import (
    notify_task_run_awaiting_input,
    notify_task_run_completed,
    notify_task_run_turn_completed,
)


class ChannelsAPITestCase(TestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Growth Team")
        self.user = User.objects.create_user(email="author@example.com", first_name="Ann", password="password")
        self.other_user = User.objects.create_user(email="peer@example.com", first_name="Bob", password="password")
        for user in (self.user, self.other_user):
            self.organization.members.add(user)
            OrganizationMembership.objects.filter(user=user, organization=self.organization).update(
                level=OrganizationMembership.Level.ADMIN
            )

        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _provision(self, client=None) -> dict:
        response = (client or self.client).post(f"{self._channels_url()}provision_defaults/")
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()

    def _channels_url(self) -> str:
        return f"/api/projects/{self.team.id}/task_channels/"

    def _tasks_url(self) -> str:
        return f"/api/projects/{self.team.id}/tasks/"

    def test_provision_creates_personal_channel(self):
        provisioned = self._provision()
        self.assertTrue(provisioned["personal_created"])
        personal = [c for c in provisioned["channels"] if c["channel_type"] == "personal"]
        self.assertEqual(len(personal), 1)
        self.assertEqual(personal[0]["name"], "me")
        self.assertEqual(personal[0]["created_by"]["id"], self.user.id)

        again = self._provision()
        self.assertFalse(again["personal_created"])
        self.assertEqual(
            [c["id"] for c in again["channels"] if c["channel_type"] == "personal"],
            [personal[0]["id"]],
        )

    @parameterized.expand(
        [
            ("write_scope", "task:write", status.HTTP_200_OK),
            ("read_scope", "task:read", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_provisioning_over_a_scoped_token_needs_task_write(self, _name, scope, expected_status):
        # Desktop authenticates with an OAuth bearer token, so an action missing from the
        # write-scope list is refused before its scopes are even read.
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label=f"provisioning {scope}", secure_value=hash_key_value(key), scopes=[scope]
        )

        response = APIClient().post(
            f"{self._channels_url()}provision_defaults/", headers={"authorization": f"Bearer {key}"}
        )
        self.assertEqual(response.status_code, expected_status, response.content)

    def test_list_does_not_provision(self):
        response = self.client.get(self._channels_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), [])
        self.assertFalse(Channel.objects.for_team(self.team.id).exists())

    def test_list_pages_when_limit_is_given(self):
        for name in ("alpha", "bravo", "charlie"):
            self.client.post(self._channels_url(), {"name": name})

        first = self.client.get(self._channels_url(), {"limit": 2})
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        body = first.json()
        self.assertEqual(body["count"], 3)
        self.assertEqual([channel["name"] for channel in body["results"]], ["alpha", "bravo"])
        self.assertIsNotNone(body["next"])

        second = self.client.get(self._channels_url(), {"limit": 2, "offset": 2})
        self.assertEqual([channel["name"] for channel in second.json()["results"]], ["charlie"])
        self.assertIsNone(second.json()["next"])

    def test_list_returns_every_channel_without_a_limit(self):
        for name in ("alpha", "bravo", "charlie"):
            self.client.post(self._channels_url(), {"name": name})

        response = self.client.get(self._channels_url())
        self.assertEqual([channel["name"] for channel in response.json()], ["alpha", "bravo", "charlie"])

    def test_personal_channels_are_per_user(self):
        mine = self._provision()["channels"]
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        theirs = self._provision(other_client)["channels"]

        my_personal = [c["id"] for c in mine if c["channel_type"] == "personal"]
        their_personal = [c["id"] for c in theirs if c["channel_type"] == "personal"]
        self.assertNotEqual(my_personal, their_personal)
        self.assertNotIn(my_personal[0], [c["id"] for c in theirs])

    def test_resolve_or_create_public_channel(self):
        first = self.client.post(self._channels_url(), {"name": "Growth Ideas"})
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(first.json()["name"], "growth-ideas")
        second = self.client.post(self._channels_url(), {"name": "growth ideas"})
        self.assertEqual(second.json()["id"], first.json()["id"])

    def test_personal_channel_cannot_be_renamed_or_deleted(self):
        self._provision()
        # Direct ORM reads in tests bypass the DRF-set team context, so opt out
        # of the fail-closed scoping explicitly (see test_presence.py).
        personal = Channel.objects.unscoped().get(team=self.team, channel_type=Channel.ChannelType.PERSONAL)
        rename = self.client.patch(f"{self._channels_url()}{personal.id}/", {"name": "not-me"})
        self.assertEqual(rename.status_code, status.HTTP_403_FORBIDDEN)
        open_up = self.client.patch(f"{self._channels_url()}{personal.id}/", {"channel_type": "public"})
        self.assertEqual(open_up.status_code, status.HTTP_403_FORBIDDEN)
        delete = self.client.delete(f"{self._channels_url()}{personal.id}/")
        self.assertEqual(delete.status_code, status.HTTP_403_FORBIDDEN)

    def test_provision_creates_general_channel_once(self):
        first = self._provision()
        self.assertTrue(first["general_created"])
        general = [c for c in first["channels"] if c["system_role"] == "general"]
        self.assertEqual(len(general), 1)
        self.assertEqual(general[0]["name"], "general")
        self.assertEqual(general[0]["channel_type"], "public")
        self.assertFalse(general[0]["starred"])

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        again = self._provision(other_client)
        self.assertFalse(again["general_created"])
        self.assertEqual(
            [c["id"] for c in again["channels"] if c["system_role"] == "general"],
            [general[0]["id"]],
        )

    @patch("products.tasks.backend.presentation.views.channels_api.onboarding_test_tools_enabled", return_value=False)
    def test_onboarding_test_tools_require_the_feature_flag(self, _enabled):
        for action in ("onboarding_session_test", "teaching_canvas_test"):
            response = self.client.post(f"{self._channels_url()}{action}/", {}, format="json")
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @override_settings(DEBUG=False)
    @patch("products.tasks.backend.feature_flags.posthoganalytics.feature_enabled", return_value=True)
    @patch("products.tasks.backend.presentation.views.channels_api.onboarding_test_tools_enabled", return_value=True)
    def test_flagged_user_can_create_test_onboarding_artifacts(self, _enabled, _model_enabled):
        personal_id = next(
            channel["id"] for channel in self._provision()["channels"] if channel["system_role"] == "personal"
        )
        task_id = uuid4()
        canvas_id = uuid4()

        with patch(
            "products.tasks.backend.presentation.views.channels_api.start_onboarding_test_session", return_value=task_id
        ) as start:
            response = self.client.post(
                f"{self._channels_url()}onboarding_session_test/",
                {
                    "joining_existing_organization": True,
                    "other_members": ["Max"],
                    "has_events": True,
                    "model": "zai-org/glm-5.3",
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json(), {"task_id": str(task_id), "channel_id": personal_id})
        self.assertTrue(start.call_args.kwargs["joining_existing_organization"])
        self.assertEqual(start.call_args.kwargs["other_members"], ["Max"])
        self.assertEqual(start.call_args.kwargs["model"], "zai-org/glm-5.3")

        teaching = TeachingCanvas(channel_id=uuid4(), canvas_id=canvas_id)
        with patch(
            "products.tasks.backend.presentation.views.channels_api.ensure_teaching_canvas", return_value=teaching
        ):
            response = self.client.post(f"{self._channels_url()}teaching_canvas_test/", {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json(), {"canvas_id": str(canvas_id), "channel_id": str(teaching.channel_id)})

    @parameterized.expand(
        [
            ("rename", lambda client, url: client.patch(url, {"name": "not-general"})),
            ("delete", lambda client, url: client.delete(url)),
        ]
    )
    def test_general_channel_cannot_be_renamed_or_deleted(self, _name, act):
        self._provision()
        general = Channel.objects.unscoped().get(team=self.team, system_role=Channel.SystemRole.GENERAL)
        response = act(self.client, f"{self._channels_url()}{general.id}/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_legacy_personal_channel_is_stamped_with_system_role_on_provision(self):
        # A row from before the role existed is identified by channel_type alone.
        legacy = Channel.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name=Channel.PERSONAL_CHANNEL_NAME,
            channel_type=Channel.ChannelType.PERSONAL,
        )

        provisioned = self._provision()
        self.assertFalse(provisioned["personal_created"])
        personal = [c for c in provisioned["channels"] if c["channel_type"] == "personal"]
        self.assertEqual([c["id"] for c in personal], [str(legacy.id)])
        self.assertEqual(personal[0]["system_role"], "personal")

        legacy.refresh_from_db()
        self.assertEqual(legacy.system_role, Channel.SystemRole.PERSONAL)

    def test_legacy_general_channel_is_adopted_and_stamped_on_provision(self):
        legacy = Channel.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name=Channel.GENERAL_CHANNEL_NAME,
            channel_type=Channel.ChannelType.PUBLIC,
        )

        provisioned = self._provision()
        self.assertFalse(provisioned["general_created"])
        general = [c for c in provisioned["channels"] if c["system_role"] == "general"]
        self.assertEqual([c["id"] for c in general], [str(legacy.id)])

        legacy.refresh_from_db()
        self.assertEqual(legacy.system_role, Channel.SystemRole.GENERAL)

    @parameterized.expand(
        [
            ("hash_prefix", "#growth", "growth"),
            ("spaces", "Growth Ideas", "growth-ideas"),
            ("punctuation", "team.core!", "team-core"),
            ("surrounding_separators", "  --growth--  ", "growth"),
        ]
    )
    def test_a_created_space_takes_the_name_desktop_showed(self, _name, sent, stored):
        # The field normalizes as the user types, so the server has to agree with it.
        response = self.client.post(self._channels_url(), {"name": sent})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["name"], stored)

    def test_a_name_with_nothing_usable_in_it_is_rejected(self):
        response = self.client.post(self._channels_url(), {"name": "###"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_finding_the_general_space_never_provisions_one(self):
        # Products that file work into #general gate on it existing, so a lookup that
        # created one would put a space in every team that never asked for Desktop.
        self.assertIsNone(tasks_facade.find_general_channel_id(self.team.id))

        provisioned = self._provision()
        general = next(c for c in provisioned["channels"] if c["system_role"] == "general")
        self.assertEqual(str(tasks_facade.find_general_channel_id(self.team.id)), general["id"])

    def test_finding_the_general_space_matches_an_unstamped_row(self):
        legacy = Channel.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name=Channel.GENERAL_CHANNEL_NAME,
            channel_type=Channel.ChannelType.PUBLIC,
        )

        self.assertEqual(tasks_facade.find_general_channel_id(self.team.id), legacy.id)

    def test_creating_a_space_named_general_resolves_the_system_space(self):
        created = self.client.post(self._channels_url(), {"name": "General"})
        self.assertEqual(created.status_code, status.HTTP_200_OK)
        self.assertEqual(created.json()["system_role"], "general")

        provisioned = self._provision()
        self.assertFalse(provisioned["general_created"])
        self.assertEqual(
            [c["id"] for c in provisioned["channels"] if c["system_role"] == "general"],
            [created.json()["id"]],
        )

    @parameterized.expand([("stored_name", "Me"), ("display_label", " personal ")])
    def test_a_shared_space_cannot_claim_a_personal_space_name(self, _name, name):
        response = self.client.post(self._channels_url(), {"name": name})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand([("personal_name", "me"), ("personal_label", "personal"), ("general", "General")])
    def test_a_space_cannot_be_renamed_to_a_reserved_name(self, _name, name):
        channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]

        response = self.client.patch(f"{self._channels_url()}{channel_id}/", {"name": name})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("rename", lambda client, url: client.patch(url, {"name": "not-general"})),
            ("delete", lambda client, url: client.delete(url)),
        ]
    )
    def test_unstamped_general_channel_cannot_be_renamed_or_deleted(self, _name, act):
        # Desktop reads an unstamped row named "general" as the team's general space, so
        # the server has to protect it on the same terms.
        legacy = Channel.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            created_by=self.user,
            name=Channel.GENERAL_CHANNEL_NAME,
            channel_type=Channel.ChannelType.PUBLIC,
        )

        response = act(self.client, f"{self._channels_url()}{legacy.id}/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_cached_repositories")
    def test_cannot_configure_someone_elses_personal_channel_repositories(self, list_repositories):
        list_repositories.return_value = [{"full_name": "posthog/posthog"}]
        integration = Integration.objects.create(team=self.team, kind="github", integration_id="1", config={})
        self._provision()
        personal = Channel.objects.unscoped().get(team=self.team, channel_type=Channel.ChannelType.PERSONAL)

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        sneaky = other_client.patch(
            f"{self._channels_url()}{personal.id}/",
            {"github_integration": integration.id, "repositories": ["posthog/posthog"]},
            format="json",
        )
        self.assertEqual(sneaky.status_code, status.HTTP_404_NOT_FOUND)
        personal.refresh_from_db()
        self.assertEqual(personal.repositories, [])

        owned = self.client.patch(
            f"{self._channels_url()}{personal.id}/",
            {"github_integration": integration.id, "repositories": ["posthog/posthog"]},
            format="json",
        )
        self.assertEqual(owned.status_code, status.HTTP_200_OK, owned.content)
        self.assertEqual(owned.json()["repositories"], ["posthog/posthog"])

    def test_task_created_in_public_channel_is_team_visible(self):
        channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]
        created = self.client.post(
            self._tasks_url(),
            {"title": "Ship it", "description": "Do the thing", "channel": channel_id},
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.content)
        self.assertEqual(created.json()["channel"], channel_id)

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        listed = other_client.get(self._tasks_url(), {"channel": channel_id}).json()["results"]
        self.assertEqual([t["id"] for t in listed], [created.json()["id"]])

    def _create_private_channel(self, name: str = "squad", member_ids: list[int] | None = None, client=None) -> dict:
        response = (client or self.client).post(
            self._channels_url(),
            {"name": name, "channel_type": "private", "member_ids": member_ids or []},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()

    def _third_member_client(self) -> APIClient:
        third = User.objects.create_user(email="third@example.com", first_name="Cy", password="password")
        self.organization.members.add(third)
        client = APIClient()
        client.force_authenticate(third)
        return client

    def test_private_channel_is_visible_only_to_members(self):
        created = self._create_private_channel()
        channel_id = created["id"]
        self.assertEqual(created["channel_type"], "private")

        self.assertIn(channel_id, [c["id"] for c in self.client.get(self._channels_url()).json()])
        self.assertEqual(self.client.get(f"{self._channels_url()}{channel_id}/").status_code, status.HTTP_200_OK)

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        self.assertNotIn(channel_id, [c["id"] for c in other_client.get(self._channels_url()).json()])
        self.assertEqual(
            other_client.get(f"{self._channels_url()}{channel_id}/").status_code, status.HTTP_404_NOT_FOUND
        )

    def test_creating_a_private_channel_seeds_memberships_including_creator(self):
        created = self._create_private_channel(member_ids=[self.other_user.id])
        members = {m["id"] for m in self.client.get(f"{self._channels_url()}{created['id']}/members/").json()}
        self.assertEqual(members, {self.user.id, self.other_user.id})

    def test_task_in_a_private_channel_inherits_its_visibility(self):
        channel_id = self._create_private_channel()["id"]
        created = self.client.post(
            self._tasks_url(),
            {"title": "Secret", "description": "d", "channel": channel_id},
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.content)
        task_id = created.json()["id"]

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        self.assertEqual(other_client.get(f"{self._tasks_url()}{task_id}/").status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(other_client.get(self._tasks_url(), {"channel": channel_id}).json()["results"], [])

    def test_a_non_member_cannot_create_a_task_in_a_private_channel(self):
        channel_id = self._create_private_channel()["id"]
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        response = other_client.post(
            self._tasks_url(),
            {"title": "Sneak in", "description": "d", "channel": channel_id},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)

    def test_setting_members_adds_and_removes_but_keeps_the_creator(self):
        channel_id = self._create_private_channel(member_ids=[self.other_user.id])["id"]
        members_url = f"{self._channels_url()}{channel_id}/members/"

        response = self.client.put(members_url, {"user_ids": []}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual({m["id"] for m in response.json()}, {self.user.id})

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        self.assertEqual(
            other_client.get(f"{self._channels_url()}{channel_id}/").status_code, status.HTTP_404_NOT_FOUND
        )

        response = self.client.put(members_url, {"user_ids": [self.other_user.id]}, format="json")
        self.assertEqual({m["id"] for m in response.json()}, {self.user.id, self.other_user.id})

    def test_making_a_private_channel_public_opens_it_and_drops_its_members(self):
        channel_id = self._create_private_channel(member_ids=[self.other_user.id])["id"]

        response = self.client.patch(f"{self._channels_url()}{channel_id}/", {"channel_type": "public"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["channel_type"], "public")
        self.assertFalse(ChannelMembership.objects.unscoped().filter(channel_id=channel_id).exists())

        third_client = self._third_member_client()
        self.assertIn(channel_id, [c["id"] for c in third_client.get(self._channels_url()).json()])

    def test_making_a_public_channel_private_keeps_only_the_requester_and_creator(self):
        channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)

        response = other_client.patch(f"{self._channels_url()}{channel_id}/", {"channel_type": "private"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["channel_type"], "private")
        members = {m["id"] for m in other_client.get(f"{self._channels_url()}{channel_id}/members/").json()}
        self.assertEqual(members, {self.user.id, self.other_user.id})

        third_client = self._third_member_client()
        self.assertNotIn(channel_id, [c["id"] for c in third_client.get(self._channels_url()).json()])

    def test_making_a_private_channel_public_rejects_a_taken_name(self):
        self.client.post(self._channels_url(), {"name": "squad"})
        channel_id = self._create_private_channel(name="squad")["id"]

        response = self.client.patch(f"{self._channels_url()}{channel_id}/", {"channel_type": "public"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(self.client.get(f"{self._channels_url()}{channel_id}/").json()["channel_type"], "private")

    def test_setting_members_rejects_a_public_channel(self):
        channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]
        response = self.client.put(f"{self._channels_url()}{channel_id}/members/", {"user_ids": []}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)

    def test_a_non_member_cannot_reach_the_members_endpoints(self):
        channel_id = self._create_private_channel()["id"]
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        members_url = f"{self._channels_url()}{channel_id}/members/"
        self.assertEqual(other_client.get(members_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            other_client.put(members_url, {"user_ids": [self.other_user.id]}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_setting_members_rejects_a_user_without_project_access(self):
        outsider = User.objects.create_user(email="outsider@example.com", first_name="Cy", password="password")
        channel_id = self._create_private_channel()["id"]
        response = self.client.put(
            f"{self._channels_url()}{channel_id}/members/", {"user_ids": [outsider.id]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertFalse(
            ChannelMembership.objects.unscoped().filter(channel_id=channel_id, user_id=outsider.id).exists()
        )

    def test_a_non_member_cannot_patch_or_delete_a_private_channel(self):
        channel_id = self._create_private_channel()["id"]
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        self.assertEqual(
            other_client.patch(f"{self._channels_url()}{channel_id}/", {"name": "hijack"}).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            other_client.delete(f"{self._channels_url()}{channel_id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

        listed = {c["id"]: c["name"] for c in self.client.get(self._channels_url()).json()}
        self.assertEqual(listed.get(channel_id), "squad")

        renamed = self.client.patch(f"{self._channels_url()}{channel_id}/", {"name": "squad-2"})
        self.assertEqual(renamed.status_code, status.HTTP_200_OK, renamed.content)

    def test_setting_members_requires_the_user_ids_field(self):
        channel_id = self._create_private_channel(member_ids=[self.other_user.id])["id"]
        members_url = f"{self._channels_url()}{channel_id}/members/"

        self.assertEqual(self.client.put(members_url, {}, format="json").status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.put(members_url, {"user_ids": []}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual({m["id"] for m in response.json()}, {self.user.id})

    def test_members_can_be_managed_after_the_creator_leaves_the_project(self):
        creator = User.objects.create_user(email="creator@example.com", first_name="Cara", password="password")
        self.organization.members.add(creator)
        OrganizationMembership.objects.filter(user=creator, organization=self.organization).update(
            level=OrganizationMembership.Level.ADMIN
        )
        creator_client = APIClient()
        creator_client.force_authenticate(creator)
        channel_id = self._create_private_channel(member_ids=[self.user.id], client=creator_client)["id"]

        OrganizationMembership.objects.filter(user=creator, organization=self.organization).delete()

        response = self.client.put(
            f"{self._channels_url()}{channel_id}/members/", {"user_ids": [self.other_user.id]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual({m["id"] for m in response.json()}, {creator.id, self.other_user.id})

    def test_contributors_list_task_and_canvas_owners_in_visible_channels(self):
        public_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]
        private_id = self._create_private_channel()["id"]
        third = User.objects.create_user(email="third@example.com", first_name="Cy", password="password")
        now = django_timezone.now()

        def task(channel_id: str, owner: User, minutes_ago: int, **extra) -> None:
            Task.objects.create(
                team=self.team,
                created_by=owner,
                channel_id=channel_id,
                title="t",
                description="d",
                origin_product=Task.OriginProduct.USER_CREATED,
                last_activity_at=now - timedelta(minutes=minutes_ago),
                **extra,
            )

        task(public_id, self.user, 30)
        task(public_id, self.user, 90, archived=True)
        task(public_id, third, 5, deleted=True)
        task(private_id, self.user, 1)
        canvas_testing.create_canvas(
            team_id=self.team.id, channel_id=UUID(public_id), name="Board", created_by_id=self.other_user.id
        )
        canvas_testing.create_canvas(
            team_id=self.team.id, channel_id=UUID(public_id), name="Gone", created_by_id=third.id, deleted=True
        )

        response = self.client.get(f"{self._channels_url()}contributors/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(
            {row["channel"]: [person["id"] for person in row["people"]] for row in response.json()},
            {public_id: [self.other_user.id, self.user.id], private_id: [self.user.id]},
        )

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        self.assertEqual(
            [row["channel"] for row in other_client.get(f"{self._channels_url()}contributors/").json()], [public_id]
        )

    def test_deleting_github_integration_clears_channel_repositories(self):
        integration = Integration.objects.create(team=self.team, kind="github", integration_id="1", config={})
        channel = Channel.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            name="growth",
            github_integration=integration,
            repositories=["posthog/posthog"],
        )

        Integration.objects.filter(id=integration.id).delete()

        channel.refresh_from_db()
        self.assertIsNone(channel.github_integration_id)
        self.assertEqual(channel.repositories, [])

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_cached_repositories")
    def test_new_tasks_inherit_channel_repositories(self, list_repositories):
        list_repositories.return_value = [
            {"full_name": "posthog/posthog"},
            {"full_name": "posthog/posthog-js"},
        ]
        integration = Integration.objects.create(team=self.team, kind="github", integration_id="1", config={})
        channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]
        configured = self.client.patch(
            f"{self._channels_url()}{channel_id}/",
            {
                "github_integration": integration.id,
                "repositories": ["posthog/posthog", "posthog/posthog-js"],
            },
            format="json",
        )
        self.assertEqual(configured.status_code, status.HTTP_200_OK, configured.content)

        created = self.client.post(
            self._tasks_url(),
            {"title": "Ship it", "description": "Do the thing", "channel": channel_id},
        )

        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.content)
        self.assertEqual(created.json()["repositories"], ["posthog/posthog", "posthog/posthog-js"])
        self.assertEqual(created.json()["github_integration"], integration.id)

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_cached_repositories")
    def test_project_member_can_configure_or_rename_public_channel(self, list_repositories):
        list_repositories.return_value = [{"full_name": "posthog/posthog"}]
        integration = Integration.objects.create(team=self.team, kind="github", integration_id="1", config={})
        channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        response = other_client.patch(
            f"{self._channels_url()}{channel_id}/",
            {"github_integration": integration.id, "repositories": ["posthog/posthog"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        channel = Channel.objects.unscoped().get(id=channel_id)
        self.assertEqual(channel.repositories, ["posthog/posthog"])
        self.assertEqual(channel.github_integration_id, integration.id)

        renamed = other_client.patch(f"{self._channels_url()}{channel_id}/", {"name": "renamed"}, format="json")
        self.assertEqual(renamed.status_code, status.HTTP_200_OK, renamed.content)
        self.assertEqual(Channel.objects.unscoped().get(id=channel_id).name, "renamed")

    def test_project_admin_can_configure_shared_space_auto_archive(self):
        channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)

        configured = other_client.patch(
            f"{self._channels_url()}{channel_id}/", {"auto_archive_after_days": 45}, format="json"
        )

        self.assertEqual(configured.status_code, status.HTTP_200_OK, configured.content)
        self.assertEqual(configured.json()["auto_archive_after_days"], 45)
        listed = self.client.get(self._channels_url())
        self.assertEqual(listed.json()[0]["auto_archive_after_days"], 45)

        for invalid_days in (0, 366):
            invalid = self.client.patch(
                f"{self._channels_url()}{channel_id}/",
                {"auto_archive_after_days": invalid_days},
                format="json",
            )
            self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST, invalid.content)
        self.assertEqual(Channel.objects.unscoped().get(id=channel_id).auto_archive_after_days, 45)

        disabled = self.client.patch(
            f"{self._channels_url()}{channel_id}/", {"auto_archive_after_days": None}, format="json"
        )
        self.assertEqual(disabled.status_code, status.HTTP_200_OK, disabled.content)
        self.assertIsNone(disabled.json()["auto_archive_after_days"])

    def test_project_member_can_only_configure_their_personal_space_auto_archive(self):
        OrganizationMembership.objects.filter(user=self.other_user, organization=self.organization).update(
            level=OrganizationMembership.Level.MEMBER
        )
        shared_channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        personal_channel_id = next(
            channel["id"]
            for channel in self._provision(other_client)["channels"]
            if channel["channel_type"] == "personal"
        )

        shared = other_client.patch(
            f"{self._channels_url()}{shared_channel_id}/", {"auto_archive_after_days": 1}, format="json"
        )
        personal = other_client.patch(
            f"{self._channels_url()}{personal_channel_id}/", {"auto_archive_after_days": 1}, format="json"
        )

        self.assertEqual(shared.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(personal.status_code, status.HTTP_200_OK, personal.content)
        self.assertIsNone(Channel.objects.unscoped().get(id=shared_channel_id).auto_archive_after_days)
        self.assertEqual(personal.json()["auto_archive_after_days"], 1)

    def test_public_channel_task_is_readable_but_not_controllable_by_teammates(self):
        channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]
        created = self.client.post(
            self._tasks_url(),
            {"title": "Ship it", "description": "d", "channel": channel_id},
        )
        task_id = created.json()["id"]

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        # Channel visibility grants reads: detail and the runs list.
        self.assertEqual(other_client.get(f"{self._tasks_url()}{task_id}/").status_code, status.HTTP_200_OK)
        self.assertEqual(other_client.get(f"{self._tasks_url()}{task_id}/runs/").status_code, status.HTTP_200_OK)
        # But never control: edits, deletes, and run creation stay author-only.
        self.assertEqual(
            other_client.patch(f"{self._tasks_url()}{task_id}/", {"title": "hijack"}).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            other_client.delete(f"{self._tasks_url()}{task_id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            other_client.post(f"{self._tasks_url()}{task_id}/runs/", {}).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    @parameterized.expand(
        [
            ("explicit", True),
            ("default", False),
        ]
    )
    def test_task_in_private_space_stays_private(self, _name: str, select_channel: bool):
        self._provision()
        personal = Channel.objects.unscoped().get(team=self.team, channel_type=Channel.ChannelType.PERSONAL)
        payload = {"title": "Secret", "description": "mine"}
        if select_channel:
            payload["channel"] = str(personal.id)
        created = self.client.post(self._tasks_url(), payload)
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.content)
        self.assertEqual(created.json()["channel"], str(personal.id))

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        listed = other_client.get(self._tasks_url(), {"channel": str(personal.id)}).json()["results"]
        self.assertEqual(listed, [])
        self.assertEqual(
            other_client.get(f"{self._tasks_url()}{created.json()['id']}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_team_readable_origin_does_not_widen_private_space(self):
        self._provision()
        personal = Channel.objects.unscoped().get(team=self.team, channel_type=Channel.ChannelType.PERSONAL)
        task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            channel=personal,
            title="Private signal task",
            description="private",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )

        other_client = APIClient()
        other_client.force_authenticate(self.other_user)

        self.assertEqual(
            other_client.get(f"{self._tasks_url()}{task.id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_task_controller_can_move_task_between_public_spaces(self):
        first = self.client.post(self._channels_url(), {"name": "first"}).json()["id"]
        second = self.client.post(self._channels_url(), {"name": "second"}).json()["id"]
        task = self.client.post(
            self._tasks_url(),
            {"title": "Move me", "description": "d", "channel": first},
        ).json()

        response = self.client.patch(f"{self._tasks_url()}{task['id']}/", {"channel": second}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(str(Task.objects.get(id=task["id"]).channel_id), second)

    def test_task_controller_can_move_public_task_to_private_space(self):
        public_space_id = self.client.post(self._channels_url(), {"name": "shared"}).json()["id"]
        private_space_id = next(
            space["id"] for space in self._provision()["channels"] if space["channel_type"] == "personal"
        )
        task = self.client.post(
            self._tasks_url(),
            {"title": "Move private", "description": "d", "channel": public_space_id},
        ).json()

        moved = self.client.patch(
            f"{self._tasks_url()}{task['id']}/",
            {"channel": private_space_id},
            format="json",
        )
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)

        self.assertEqual(moved.status_code, status.HTTP_200_OK, moved.content)
        self.assertEqual(moved.json()["channel"], private_space_id)
        self.assertEqual(
            other_client.get(f"{self._tasks_url()}{task['id']}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

        clear = self.client.patch(f"{self._tasks_url()}{task['id']}/", {"channel": None}, format="json")
        self.assertEqual(clear.status_code, status.HTTP_200_OK)
        self.assertIsNone(Task.objects.get(id=task["id"]).channel_id)

    def test_project_member_can_delete_an_empty_public_space(self):
        channel_id = self.client.post(self._channels_url(), {"name": "empty"}).json()["id"]
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)

        self.assertEqual(
            other_client.delete(f"{self._channels_url()}{channel_id}/").status_code,
            status.HTTP_204_NO_CONTENT,
        )

    def test_non_empty_public_space_cannot_be_deleted(self):
        channel_id = self.client.post(self._channels_url(), {"name": "active"}).json()["id"]
        self.client.post(
            self._tasks_url(),
            {"title": "Keep me", "description": "d", "channel": channel_id},
        )

        response = self.client.delete(f"{self._channels_url()}{channel_id}/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertFalse(Channel.objects.unscoped().get(id=channel_id).deleted)

    def test_space_holding_only_archived_tasks_can_be_deleted(self):
        channel_id = self.client.post(self._channels_url(), {"name": "wrapped-up"}).json()["id"]
        task_id = self.client.post(
            self._tasks_url(),
            {"title": "Done with this", "description": "d", "channel": channel_id},
        ).json()["id"]
        self.client.patch(f"{self._tasks_url()}{task_id}/", {"archived": True}, format="json")

        response = self.client.delete(f"{self._channels_url()}{channel_id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.content)
        self.assertTrue(Channel.objects.unscoped().get(id=channel_id).deleted)
        self.assertIsNone(Task.objects.get(id=task_id).channel_id)
        listed = self.client.get(f"{self._tasks_url()}?archived=true").json()["results"]
        self.assertEqual([task["id"] for task in listed], [task_id])

    def test_task_without_a_channel_creates_and_lands_in_the_personal_channel(self):
        self.assertFalse(Channel.objects.unscoped().filter(team=self.team).exists())

        task_id = self.client.post(
            self._tasks_url(),
            {"title": "First chat", "description": "d", "origin_product": "posthog_ai"},
        ).json()["id"]

        channel = Task.objects.select_related("channel").get(id=task_id).channel
        assert channel is not None
        self.assertEqual(channel.channel_type, Channel.ChannelType.PERSONAL)
        self.assertEqual(channel.created_by_id, self.user.id)

    def test_cannot_file_task_into_someone_elses_personal_channel(self):
        self._provision()
        personal = Channel.objects.unscoped().get(team=self.team, channel_type=Channel.ChannelType.PERSONAL)
        other_client = APIClient()
        other_client.force_authenticate(self.other_user)
        response = other_client.post(
            self._tasks_url(),
            {"title": "Sneaky", "description": "nope", "channel": str(personal.id)},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class ChannelTaskAPITestCase(TestCase):
    """Shared fixture: an org with two members, a public channel, and a task in it."""

    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Growth Team")
        self.author = User.objects.create_user(email="author@example.com", first_name="Ann", password="password")
        self.peer = User.objects.create_user(email="peer@example.com", first_name="Bob", password="password")
        for user in (self.author, self.peer):
            self.organization.members.add(user)
            OrganizationMembership.objects.filter(user=user, organization=self.organization).update(
                level=OrganizationMembership.Level.ADMIN
            )

        # Direct instantiation sidesteps the fail-closed TeamScopedManager so
        # setUp doesn't need a team_scope wrapper (see test_presence.py).
        self.channel = Channel(team=self.team, name="growth", created_by=self.author)
        self.channel.save()
        self.task = Task.objects.create(
            team=self.team,
            created_by=self.author,
            channel=self.channel,
            title="A Task",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
        )

        self.author_client = APIClient()
        self.author_client.force_authenticate(self.author)
        self.peer_client = APIClient()
        self.peer_client.force_authenticate(self.peer)


class ThreadMessagesAPITestCase(ChannelTaskAPITestCase):
    def _thread_url(self) -> str:
        return f"/api/projects/{self.team.id}/tasks/{self.task.id}/thread_messages/"

    def test_post_and_list_thread_messages(self):
        posted = self.peer_client.post(self._thread_url(), {"content": "What about mobile?"})
        self.assertEqual(posted.status_code, status.HTTP_201_CREATED, posted.content)
        self.assertEqual(posted.json()["author"]["id"], self.peer.id)
        self.assertIsNone(posted.json()["forwarded_to_agent_at"])

        listed = self.author_client.get(self._thread_url()).json()
        self.assertEqual([m["content"] for m in listed], ["What about mobile?"])

    def test_delete_is_author_only(self):
        message_id = self.peer_client.post(self._thread_url(), {"content": "mine"}).json()["id"]
        forbidden = self.author_client.delete(f"{self._thread_url()}{message_id}/")
        self.assertEqual(forbidden.status_code, status.HTTP_403_FORBIDDEN)
        allowed = self.peer_client.delete(f"{self._thread_url()}{message_id}/")
        self.assertEqual(allowed.status_code, status.HTTP_204_NO_CONTENT)

    def test_send_to_agent_is_task_author_only(self):
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        response = self.peer_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_send_to_agent_requires_live_run(self):
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        response = self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_send_to_agent_forwards_and_stamps(self):
        run = TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]

        with patch("products.tasks.backend.facade.api.signal_task_run_user_message", return_value=True) as signal:
            response = self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertIsNotNone(response.json()["forwarded_to_agent_at"])
        self.assertEqual(response.json()["forwarded_by"]["id"], self.author.id)
        signal.assert_called_once()
        self.assertIn("Bob", signal.call_args.kwargs["content"])
        self.assertIn("try X", signal.call_args.kwargs["content"])
        self.assertEqual(
            TaskThreadMessage.objects.unscoped().get(id=message_id).forwarded_run_id,
            run.id,
        )

        again = self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")
        self.assertEqual(again.status_code, status.HTTP_400_BAD_REQUEST)

    def test_send_to_agent_signals_warm_run_after_releasing_locks(self):
        run = TaskRun.objects.create(
            task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS, state={"await_user_message": True}
        )
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        depths: list[int] = []
        outside = len(connection.atomic_blocks)

        with patch(
            "products.tasks.backend.temporal.client.signal_task_followup_message",
            side_effect=lambda *args, **kwargs: depths.append(len(connection.atomic_blocks)),
        ):
            response = self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertIsNotNone(response.json()["forwarded_to_agent_at"])
        run.refresh_from_db()
        self.assertTrue(run.state["warm_activation_started"])
        self.assertEqual(depths, [outside])

    @parameterized.expand([("cold_run", {}), ("warm_run", {"await_user_message": True})])
    def test_send_to_agent_signals_a_secret_id_stable_across_retries(self, _name: str, state: dict):
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS, state=state)
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        url = f"{self._thread_url()}{message_id}/send_to_agent/"
        signal = "products.tasks.backend.temporal.client.signal_task_followup_message"
        sent_ids: list[str] = []

        def unavailable(*args: str, **kwargs: object) -> None:
            sent_ids.append(args[3])
            raise RPCError("signal failed", RPCStatusCode.UNAVAILABLE, b"")

        with patch(signal, side_effect=unavailable):
            self.author_client.post(url)
        with patch(signal, side_effect=lambda *args, **kwargs: sent_ids.append(args[3])):
            response = self.author_client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(len(set(sent_ids)), 1)
        self.assertNotIn(message_id, sent_ids[0])
        self.assertNotIn(sent_ids[0], self.peer_client.get(self._thread_url()).content.decode())

    def test_send_to_agent_recovers_a_warm_claim_left_by_a_dead_forward(self):
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        run = TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={
                "await_user_message": True,
                "warm_activation_started": True,
                "warm_activation_message_id": "thread-forward:dead-forward",
            },
        )
        TaskThreadMessage.objects.unscoped().filter(id=message_id).update(
            forwarded_to_agent_at=django_timezone.now() - timedelta(minutes=10),
            forwarded_by=self.author,
            payload={"forward_signal_id": "thread-forward:dead-forward", "forward_signal_run_id": str(run.id)},
        )

        with patch("products.tasks.backend.temporal.client.signal_task_followup_message"):
            response = self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    @parameterized.expand(
        [
            ("cold_run_workflow_gone", {}, RPCStatusCode.NOT_FOUND, status.HTTP_502_BAD_GATEWAY),
            (
                "warm_run_temporal_unavailable",
                {"await_user_message": True},
                RPCStatusCode.UNAVAILABLE,
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            ),
        ]
    )
    def test_send_to_agent_can_retry_after_signal_failure(
        self, _name: str, state: dict, code: RPCStatusCode, failed_status: int
    ):
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS, state=state)
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        url = f"{self._thread_url()}{message_id}/send_to_agent/"
        signal = "products.tasks.backend.temporal.client.signal_task_followup_message"

        with patch(signal, side_effect=RPCError("signal failed", code, b"")):
            failed = self.author_client.post(url)
        self.assertEqual(failed.status_code, failed_status)
        self.assertIsNone(TaskThreadMessage.objects.unscoped().get(id=message_id).forwarded_to_agent_at)

        with patch(signal):
            retried = self.author_client.post(url)
        self.assertEqual(retried.status_code, status.HTTP_200_OK, retried.content)
        self.assertIsNotNone(retried.json()["forwarded_to_agent_at"])

    @parameterized.expand(
        [
            ("own_claim_after_temporal_unavailable", {}, False, status.HTTP_200_OK),
            ("own_claim_of_a_comment_deleted_mid_signal", {}, True, status.HTTP_200_OK),
            (
                "claim_of_another_message",
                {"warm_activation_started": True, "warm_activation_message_id": "another-message"},
                False,
                status.HTTP_502_BAD_GATEWAY,
            ),
        ]
    )
    def test_send_to_agent_releases_only_its_own_warm_claim(
        self, _name: str, claim: dict, delete_mid_signal: bool, expected_status: int
    ):
        TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={"await_user_message": True, **claim},
        )
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        signal = "products.tasks.backend.temporal.client.signal_task_followup_message"

        def unavailable(*args: object, **kwargs: object) -> None:
            if delete_mid_signal:
                self.peer_client.delete(f"{self._thread_url()}{message_id}/")
            raise RPCError("signal failed", RPCStatusCode.UNAVAILABLE, b"")

        with patch(signal, side_effect=unavailable):
            self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")

        other_id = self.peer_client.post(self._thread_url(), {"content": "try Y"}).json()["id"]
        with patch(signal):
            response = self.author_client.post(f"{self._thread_url()}{other_id}/send_to_agent/")
        self.assertEqual(response.status_code, expected_status, response.content)

    @parameterized.expand(
        [
            ("crashed_forward_of_a_deleted_comment", timedelta(minutes=10), status.HTTP_200_OK),
            ("forward_still_in_flight", timedelta(seconds=5), status.HTTP_502_BAD_GATEWAY),
        ]
    )
    def test_send_to_agent_takes_over_only_an_abandoned_forward_warm_claim(
        self, _name: str, age: timedelta, expected_status: int
    ):
        TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=TaskRun.Status.IN_PROGRESS,
            state={
                "await_user_message": True,
                "warm_activation_started": True,
                "warm_activation_message_id": "thread-forward:deleted-comment",
                "warm_activation_claimed_at": (django_timezone.now() - age).isoformat(),
            },
        )
        message_id = self.peer_client.post(self._thread_url(), {"content": "try Y"}).json()["id"]

        with patch("products.tasks.backend.temporal.client.signal_task_followup_message"):
            response = self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")

        self.assertEqual(response.status_code, expected_status, response.content)

    def test_send_to_agent_does_not_report_a_forward_another_attempt_took_over(self):
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]

        def reclaimed_mid_signal(*args: object, **kwargs: object) -> None:
            TaskThreadMessage.objects.unscoped().filter(id=message_id).update(
                forwarded_to_agent_at=django_timezone.now()
            )

        with patch(
            "products.tasks.backend.temporal.client.signal_task_followup_message", side_effect=reclaimed_mid_signal
        ):
            response = self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)

    def test_send_to_agent_signals_a_new_id_to_a_successor_run(self):
        first_run = TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        url = f"{self._thread_url()}{message_id}/send_to_agent/"
        signal = "products.tasks.backend.temporal.client.signal_task_followup_message"
        sent_ids: list[str] = []

        def unavailable(*args: str, **kwargs: object) -> None:
            sent_ids.append(args[3])
            raise RPCError("signal failed", RPCStatusCode.UNAVAILABLE, b"")

        with patch(signal, side_effect=unavailable):
            self.author_client.post(url)
        TaskRun.objects.filter(id=first_run.id).update(status=TaskRun.Status.COMPLETED)
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        with patch(signal, side_effect=lambda *args, **kwargs: sent_ids.append(args[3])):
            response = self.author_client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(len(set(sent_ids)), 2)

    @parameterized.expand(
        [
            ("stale_unconfirmed_claim", timedelta(minutes=10), False, status.HTTP_200_OK),
            ("fresh_unconfirmed_claim", timedelta(seconds=5), False, status.HTTP_400_BAD_REQUEST),
            ("old_confirmed_forward", timedelta(minutes=10), True, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_send_to_agent_reclaims_only_stale_unconfirmed_claims(
        self, _name: str, age: timedelta, confirmed: bool, expected_status: int
    ):
        run = TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        TaskThreadMessage.objects.unscoped().filter(id=message_id).update(
            forwarded_to_agent_at=django_timezone.now() - age,
            forwarded_by=self.author,
            forwarded_run=run if confirmed else None,
        )
        listed = self.author_client.get(self._thread_url()).json()
        self.assertEqual(listed[0]["forwarded_to_agent_at"] is not None, confirmed)

        with patch("products.tasks.backend.temporal.client.signal_task_followup_message"):
            response = self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")

        self.assertEqual(response.status_code, expected_status, response.content)

    def test_send_to_agent_records_last_client(self):
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        earlier = django_timezone.now() - timedelta(days=1)
        Task.objects.filter(id=self.task.id).update(last_client=TaskClient.SLACK, last_client_at=earlier)
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]
        application = OAuthApplication.objects.create(
            name="Desktop",
            client_id=ARRAY_APP_CLIENT_ID_DEV,
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.author,
        )
        token = OAuthAccessToken.objects.create(
            user=self.author,
            application=application,
            token=f"pha_thread_{uuid4().hex}",
            scope="task:read task:write",
            expires=django_timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
        )
        OAuthRefreshToken.objects.create(
            user=self.author, application=application, token=f"phr_thread_{uuid4().hex}", access_token=token
        )
        desktop_client = APIClient()
        desktop_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")

        with patch("products.tasks.backend.facade.api.signal_task_run_user_message", return_value=True):
            response = desktop_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.task.refresh_from_db()
        self.assertEqual(self.task.last_client, TaskClientProvenance.POSTHOG_DESKTOP)
        assert self.task.last_client_at is not None
        self.assertGreater(self.task.last_client_at, earlier)

    def test_send_to_agent_returns_structured_compute_quota_denial(self):
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        message_id = self.peer_client.post(self._thread_url(), {"content": "try X"}).json()["id"]

        with patch(
            "products.tasks.backend.facade.api.signal_task_run_user_message",
            side_effect=ComputeBillingLimitError({"team_id": self.team.id}),
        ):
            response = self.author_client.post(f"{self._thread_url()}{message_id}/send_to_agent/")

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()["code"], "posthog_code_billing_limit_exceeded")
        self.assertIsNone(TaskThreadMessage.objects.unscoped().get(id=message_id).forwarded_to_agent_at)

    def test_thread_hidden_when_task_not_visible(self):
        private_task = Task.objects.create(
            team=self.team,
            created_by=self.author,
            title="Private",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        url = f"/api/projects/{self.team.id}/tasks/{private_task.id}/thread_messages/"
        response = self.peer_client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("own_trial", "scout-trial:", "own", False, status.HTTP_200_OK),
            ("sibling_trial", "scout-trial:", "other", False, status.HTTP_404_NOT_FOUND),
            ("unbound_trial", "scout-trial:", "unbound", False, status.HTTP_404_NOT_FOUND),
            ("sibling_judge", "scout-trial-judge:", "other", False, status.HTTP_404_NOT_FOUND),
            ("ordinary_task", "", "other", False, status.HTTP_200_OK),
            ("internal_scope_only", "scout-trial:", "own", True, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_sandbox_thread_reads_respect_trial_task_binding(
        self, _name: str, origin_prefix: str, binding: str, internal_scope_only: bool, expected_status: int
    ) -> None:
        task = Task.objects.create(
            team=self.team,
            created_by=self.author,
            title="Thread target",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT if origin_prefix else Task.OriginProduct.USER_CREATED,
            origin_key=f"{origin_prefix}{uuid4()}" if origin_prefix else None,
        )
        message = TaskThreadMessage.objects.for_team(self.team.id).create(
            team=self.team, task=task, author=self.author, content="Saved thread message"
        )
        url = f"/api/projects/{self.team.id}/tasks/{task.id}/thread_messages/"
        self.assertEqual(self.author_client.get(url).status_code, status.HTTP_200_OK)
        self.task.origin_product = Task.OriginProduct.SIGNALS_SCOUT
        self.task.origin_key = f"scout-trial:{uuid4()}"
        self.task.save(update_fields=["origin_product", "origin_key"])
        application = OAuthApplication.objects.create(
            name="Thread sandbox",
            client_id=ARRAY_APP_CLIENT_ID_DEV,
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.author,
        )
        token = OAuthAccessToken.objects.create(
            user=self.author,
            application=application,
            token=f"pha_thread_{uuid4().hex}",
            scope="scout_experiment_internal:read"
            if internal_scope_only
            else " ".join(resolve_scopes("signals_scout_experiment")),
            expires=django_timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
            sandbox_task_id=task.id if binding == "own" else self.task.id if binding == "other" else None,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")

        response = client.get(url)

        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == status.HTTP_200_OK:
            self.assertEqual([row["id"] for row in response.json()], [str(message.id)])


class TaskMentionsAPITestCase(ChannelTaskAPITestCase):
    def _mentions_url(self) -> str:
        return f"/api/projects/{self.team.id}/task_mentions/"

    def _thread_url(self, task) -> str:
        return f"/api/projects/{self.team.id}/tasks/{task.id}/thread_messages/"

    def _post_message(self, client, content: str, task=None) -> dict:
        response = client.post(self._thread_url(task or self.task), {"content": content})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        return response.json()

    def test_mention_appears_in_mentioned_users_feed(self):
        message = self._post_message(self.author_client, "ping @[Bob](peer@example.com), thoughts?")

        mentions = self.peer_client.get(self._mentions_url()).json()
        self.assertEqual(len(mentions), 1)
        self.assertEqual(mentions[0]["message_id"], message["id"])
        self.assertEqual(mentions[0]["task_id"], str(self.task.id))
        self.assertEqual(mentions[0]["task_title"], "A Task")
        self.assertEqual(mentions[0]["channel_id"], str(self.channel.id))
        self.assertEqual(mentions[0]["channel_name"], "growth")
        self.assertEqual(mentions[0]["author"]["id"], self.author.id)
        self.assertEqual(mentions[0]["content"], "ping @[Bob](peer@example.com), thoughts?")
        # The author wasn't mentioned, so their own feed stays empty.
        self.assertEqual(self.author_client.get(self._mentions_url()).json(), [])

    @parameterized.expand([("mobile", True), ("web", False), ("slack", False), ("picked_up_web", True)])
    @patch("products.tasks.backend.push_dispatcher.send_user_push.delay")
    def test_thread_message_notifies_creator_and_mentions_only(self, source, eligible, mock_delay):
        self.task.state = {"created_on_mobile": source == "mobile"}
        if source == "picked_up_web":
            self.task.state["mobile_push_user_ids"] = [self.author.id, self.peer.id]
        if source == "slack":
            self.task.origin_product = Task.OriginProduct.SLACK
        self.task.save(update_fields=["state", "origin_product"])
        mentioned = User.objects.create_user(email="mentioned@example.com", first_name="Mina", password="password")
        unmentioned = User.objects.create_user(email="other@example.com", first_name="Other", password="password")
        self.organization.members.add(mentioned, unmentioned)

        with self.captureOnCommitCallbacks(execute=True):
            message = self._post_message(self.peer_client, "ping @[Mina](mentioned@example.com)")

        if not eligible:
            mock_delay.assert_not_called()
            return

        calls_by_user_id = {call.args[0]: call.args for call in mock_delay.call_args_list}
        self.assertEqual(
            set(calls_by_user_id), {self.author.id} if source == "picked_up_web" else {self.author.id, mentioned.id}
        )
        self.assertEqual(calls_by_user_id[self.author.id][3]["messageId"], message["id"])
        self.assertIn("replied", calls_by_user_id[self.author.id][2])
        if source != "picked_up_web":
            self.assertIn("mentioned you", calls_by_user_id[mentioned.id][2])

    @patch("products.tasks.backend.push_dispatcher._enqueue_user")
    def test_thread_message_recipient_failures_are_isolated(self, mock_enqueue):
        mentioned = User.objects.create_user(email="mentioned@example.com", first_name="Mina", password="password")
        self.organization.members.add(mentioned)
        mock_enqueue.side_effect = [RuntimeError("redis is down"), None]

        self._post_message(self.peer_client, "ping @[Mina](mentioned@example.com)")

        self.assertEqual(mock_enqueue.call_count, 2)

    @patch("products.tasks.backend.facade.api.TaskActivity.record", side_effect=RuntimeError("db is down"))
    @patch("products.tasks.backend.push_dispatcher.send_user_push.delay")
    def test_mention_activity_failure_does_not_discard_push_recipients(self, mock_delay, _record):
        self.task.state = {"created_on_mobile": True}
        self.task.save(update_fields=["state"])
        mentioned = User.objects.create_user(email="mentioned@example.com", first_name="Mina", password="password")
        self.organization.members.add(mentioned)

        with self.captureOnCommitCallbacks(execute=True):
            self._post_message(self.peer_client, "ping @[Mina](mentioned@example.com)")

        self.assertEqual({call.args[0] for call in mock_delay.call_args_list}, {self.author.id, mentioned.id})

    def test_mentions_resolve_case_insensitively(self):
        self._post_message(self.author_client, "cc @[Bob](Peer@Example.COM)")
        self.assertEqual(len(self.peer_client.get(self._mentions_url()).json()), 1)

    def test_self_mentions_and_non_members_are_not_indexed(self):
        self._post_message(self.peer_client, "note to self @[Bob](peer@example.com)")
        self._post_message(self.author_client, "ask @[Sam](sam@other-org.example.com)")
        self.assertEqual(self.peer_client.get(self._mentions_url()).json(), [])
        self.assertEqual(self.author_client.get(self._mentions_url()).json(), [])

    def test_since_filters_by_created_at(self):
        self._post_message(self.author_client, "hey @[Bob](peer@example.com)")
        created_at = self.peer_client.get(self._mentions_url()).json()[0]["created_at"]

        after = self.peer_client.get(self._mentions_url(), {"since": created_at}).json()
        self.assertEqual(after, [])
        before = self.peer_client.get(self._mentions_url(), {"since": "2020-01-01T00:00:00Z"}).json()
        self.assertEqual(len(before), 1)

    def test_mentions_are_newest_first(self):
        first = self._post_message(self.author_client, "one @[Bob](peer@example.com)")
        second = self._post_message(self.author_client, "two @[Bob](peer@example.com)")
        ids = [m["message_id"] for m in self.peer_client.get(self._mentions_url()).json()]
        self.assertEqual(ids, [second["id"], first["id"]])

        limited = self.peer_client.get(self._mentions_url(), {"limit": 1}).json()
        self.assertEqual([m["message_id"] for m in limited], [second["id"]])

    def test_unparseable_since_is_a_400(self):
        response = self.peer_client.get(self._mentions_url(), {"since": "not-a-date"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand([("private",), ("scout_trial",)])
    @patch("products.tasks.backend.push_dispatcher.send_user_push.delay")
    def test_mention_on_invisible_task_is_hidden(self, kind, mock_delay):
        private_task = Task.objects.create(
            team=self.team,
            created_by=self.author,
            title="Private",
            description="d",
            origin_product=(
                Task.OriginProduct.SIGNALS_SCOUT if kind == "scout_trial" else Task.OriginProduct.USER_CREATED
            ),
            origin_key="scout-trial:11111111-1111-1111-1111-111111111111" if kind == "scout_trial" else None,
        )
        with self.captureOnCommitCallbacks(execute=True):
            self._post_message(self.author_client, "fyi @[Bob](peer@example.com)", task=private_task)
        self.assertEqual(self.peer_client.get(self._mentions_url()).json(), [])
        mock_delay.assert_not_called()

    def test_mentions_are_team_scoped(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_channel = Channel(team=other_team, name="growth", created_by=self.author)
        other_channel.save()
        other_task = Task.objects.create(
            team=other_team,
            created_by=self.author,
            channel=other_channel,
            title="Elsewhere",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        response = self.author_client.post(
            f"/api/projects/{other_team.id}/tasks/{other_task.id}/thread_messages/",
            {"content": "over here @[Bob](peer@example.com)"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)

        self.assertEqual(self.peer_client.get(self._mentions_url()).json(), [])
        other_team_mentions = self.peer_client.get(f"/api/projects/{other_team.id}/task_mentions/").json()
        self.assertEqual(len(other_team_mentions), 1)


class TaskActivityAPITestCase(ChannelTaskAPITestCase):
    def _activity_url(self) -> str:
        return f"/api/projects/{self.team.id}/task_activity/"

    def _thread_url(self, task=None) -> str:
        return f"/api/projects/{self.team.id}/tasks/{(task or self.task).id}/thread_messages/"

    def _post_message(self, client, content: str, task=None) -> dict:
        response = client.post(self._thread_url(task), {"content": content})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        return response.json()

    def _mark_read(self, client, activities) -> dict:
        response = client.post(self._activity_url() + "mark_read/", {"activities": activities}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return response.json()

    def _rows(self, client) -> list[dict]:
        return client.get(self._activity_url()).json()["results"]

    def _row_for(self, client, task) -> dict:
        rows = [row for row in self._rows(client) if row["task_id"] == str(task.id)]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def _awaiting_input(self, task=None) -> None:
        run = TaskRun.objects.create(team=self.team, task=task or self.task, status=TaskRun.Status.IN_PROGRESS)
        # Go through the real notifier so the feed stays wired to whatever the product
        # treats as "the agent is waiting", but leave the push side (flag, cooldown,
        # Expo call) out of it.
        with patch("products.tasks.backend.push_dispatcher._enqueue"):
            notify_task_run_awaiting_input(run)

    def test_creator_sees_the_task_they_created(self):
        row = self._row_for(self.author_client, self.task)
        self.assertEqual(row["activity_kind"], "created")
        self.assertEqual(row["snippet"], "")
        self.assertEqual(row["channel_name"], "growth")
        # A teammate with no relationship to the task sees nothing.
        self.assertEqual(self._rows(self.peer_client), [])

    @parameterized.expand(
        [
            ("internal", {"internal": True}),
            ("archived", {"archived": True}),
            ("scout", {"origin_product": Task.OriginProduct.SIGNALS_SCOUT}),
        ]
    )
    def test_tasks_outside_the_feed_are_excluded_from_activity(self, _name, task_updates):
        Task.objects.filter(id=self.task.id).update(**task_updates)
        self._awaiting_input()

        page = self.author_client.get(self._activity_url()).json()

        self.assertEqual(page["results"], [])
        self.assertEqual(page["unread_count"], 0)

    def test_authored_message_shows_as_message_with_snippet(self):
        self._post_message(self.peer_client, "looking into this")
        row = self._row_for(self.peer_client, self.task)
        self.assertEqual(row["activity_kind"], "message")
        self.assertEqual(row["snippet"], "looking into this")
        self.assertEqual(row["latest_author"]["id"], self.peer.id)

    def test_agent_message_is_unread_for_the_task_creator(self):
        tasks_facade._create_agent_thread_message(self.task, "Hello!", event="agent_message")

        row = self._row_for(self.author_client, self.task)
        self.assertEqual(row["activity_kind"], "message")
        self.assertEqual(row["snippet"], "Hello!")
        self.assertIsNone(row["latest_author"])
        self.assertTrue(row["is_unread"])

    def test_mention_shows_as_mention_with_snippet(self):
        self._post_message(self.author_client, "cc @[Bob](peer@example.com) please look")
        row = self._row_for(self.peer_client, self.task)
        self.assertEqual(row["activity_kind"], "mention")
        self.assertEqual(row["snippet"], "cc @[Bob](peer@example.com) please look")
        self.assertEqual(row["latest_author"]["id"], self.author.id)

    def test_awaiting_input_projects_from_the_run_awaiting_notification(self):
        self._awaiting_input()
        row = self._row_for(self.author_client, self.task)
        self.assertEqual(row["activity_kind"], "awaiting_input")
        self.assertTrue(row["is_unread"])
        # Only the task's creator is being waited on.
        self.assertEqual(self._rows(self.peer_client), [])

    def test_completed_run_replaces_awaiting_input_activity(self):
        run = TaskRun.objects.create(team=self.team, task=self.task, status=TaskRun.Status.IN_PROGRESS)
        with patch("products.tasks.backend.push_dispatcher._enqueue"):
            notify_task_run_awaiting_input(run)
            notify_task_run_completed(run)

        row = self._row_for(self.author_client, self.task)
        self.assertEqual(row["activity_kind"], "completed")
        self.assertTrue(row["is_unread"])

    def test_completed_turn_is_unread_for_the_task_creator(self):
        run = TaskRun.objects.create(
            team=self.team,
            task=self.task,
            state={"mode": "interactive"},
            status=TaskRun.Status.IN_PROGRESS,
        )
        with patch("products.tasks.backend.push_dispatcher._enqueue"):
            notify_task_run_turn_completed(run)

        row = self._row_for(self.author_client, self.task)
        self.assertEqual(row["activity_kind"], "completed")
        self.assertTrue(row["is_unread"])

    def test_multiple_signals_collapse_to_one_row_with_the_newest_winning(self):
        self._post_message(self.author_client, "cc @[Bob](peer@example.com)")
        self._post_message(self.peer_client, "on it")
        row = self._row_for(self.peer_client, self.task)
        self.assertEqual(row["activity_kind"], "message")
        self.assertEqual(row["snippet"], "on it")

    def test_out_of_order_projection_does_not_move_the_row_backwards(self):
        self._awaiting_input()
        latest = self._row_for(self.author_client, self.task)["activity_at"]
        # A retried write replaying an older event must not overwrite newer activity.
        TaskActivity.record(
            team_id=self.team.id,
            user_id=self.author.id,
            task_id=self.task.id,
            kind=TaskActivity.Kind.CREATED,
            activity_at=django_timezone.now() - timedelta(hours=1),
        )
        row = self._row_for(self.author_client, self.task)
        self.assertEqual(row["activity_kind"], "awaiting_input")
        self.assertEqual(row["activity_at"], latest)

    @parameterized.expand(
        [
            ("own_task_creation", None),
            ("own_reply", "just thinking out loud"),
        ]
    )
    def test_activity_the_user_caused_themselves_is_never_unread(self, _name, own_message):
        if own_message is not None:
            self._post_message(self.author_client, own_message)
        page = self.author_client.get(self._activity_url()).json()
        self.assertEqual(page["unread_count"], 0)
        self.assertFalse(page["results"][0]["is_unread"])

    @parameterized.expand(
        [
            ("mention", lambda self: self._post_message(self.author_client, "@[Bob](peer@example.com) ping")),
            ("awaiting_input", lambda self: self._awaiting_input()),
        ]
    )
    def test_activity_someone_else_caused_is_unread(self, name, trigger):
        trigger(self)
        client = self.peer_client if name == "mention" else self.author_client
        page = client.get(self._activity_url()).json()
        self.assertEqual(page["unread_count"], 1)
        self.assertTrue(self._row_for(client, self.task)["is_unread"])

    def test_mark_read_clears_only_the_named_tasks(self):
        second = Task.objects.create(
            team=self.team,
            created_by=self.author,
            channel=self.channel,
            title="Second",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        self._awaiting_input()
        self._awaiting_input(second)
        self.assertEqual(self.author_client.get(self._activity_url()).json()["unread_count"], 2)

        row = self._row_for(self.author_client, self.task)
        body = self._mark_read(
            self.author_client,
            [{"task_id": str(self.task.id), "seen_before": row["activity_at"]}],
        )
        self.assertEqual(body, {"marked_read": 1, "unread_count": 1})
        self.assertFalse(self._row_for(self.author_client, self.task)["is_unread"])
        self.assertTrue(self._row_for(self.author_client, second)["is_unread"])

    def test_reading_the_thread_does_not_mutate_activity(self):
        self._awaiting_input()
        self.assertTrue(self._row_for(self.author_client, self.task)["is_unread"])
        self.assertEqual(self.author_client.get(self._thread_url()).status_code, status.HTTP_200_OK)
        self.assertTrue(self._row_for(self.author_client, self.task)["is_unread"])

    def test_mark_read_does_not_clear_newer_activity(self):
        self._awaiting_input()
        listed = self._row_for(self.author_client, self.task)
        TaskActivity.record(
            team_id=self.team.id,
            user_id=self.author.id,
            task_id=self.task.id,
            kind=TaskActivity.Kind.MENTION,
            activity_at=django_timezone.now() + timedelta(seconds=1),
        )

        body = self._mark_read(
            self.author_client,
            [{"task_id": str(self.task.id), "seen_before": listed["activity_at"]}],
        )

        self.assertEqual(body["marked_read"], 0)
        self.assertTrue(self._row_for(self.author_client, self.task)["is_unread"])

    def test_replaying_the_same_activity_preserves_read_state(self):
        self._awaiting_input()
        listed = self._row_for(self.author_client, self.task)
        self._mark_read(
            self.author_client,
            [{"task_id": str(self.task.id), "seen_before": listed["activity_at"]}],
        )

        TaskActivity.record(
            team_id=self.team.id,
            user_id=self.author.id,
            task_id=self.task.id,
            kind=TaskActivity.Kind.AWAITING_INPUT,
            activity_at=datetime.fromisoformat(listed["activity_at"]),
        )

        self.assertFalse(self._row_for(self.author_client, self.task)["is_unread"])

    def test_unread_count_covers_the_whole_feed_not_just_the_page(self):
        for index in range(2):
            task = Task.objects.create(
                team=self.team,
                created_by=self.author,
                channel=self.channel,
                title=f"Extra {index}",
                description="d",
                origin_product=Task.OriginProduct.USER_CREATED,
            )
            self._awaiting_input(task)
        self._awaiting_input()
        page = self.author_client.get(self._activity_url(), {"limit": 1}).json()
        self.assertEqual(len(page["results"]), 1)
        self.assertEqual(page["unread_count"], 3)

    def test_newest_activity_first_and_limit_applies(self):
        second = Task.objects.create(
            team=self.team,
            created_by=self.author,
            channel=self.channel,
            title="Second",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        # A fresh message makes `second` the most recently active task.
        self._post_message(self.author_client, "kickoff", task=second)
        rows = self._rows(self.author_client)
        self.assertEqual([row["task_id"] for row in rows], [str(second.id), str(self.task.id)])
        first_page = self.author_client.get(self._activity_url(), {"limit": 1}).json()
        self.assertEqual([row["task_id"] for row in first_page["results"]], [str(second.id)])
        second_page = self.author_client.get(first_page["next"]).json()
        self.assertEqual([row["task_id"] for row in second_page["results"]], [str(self.task.id)])
        self.assertIsNone(second_page["next_before"])
        self.assertIsNone(second_page["next_before_id"])
        self.assertIsNone(second_page["next"])

    def test_mark_read_rejects_an_empty_task_list(self):
        response = self.author_client.post(self._activity_url() + "mark_read/", {"activities": []}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)

    def test_activity_projection_failure_does_not_fail_message_creation(self):
        with patch.object(TaskActivity, "record", side_effect=RuntimeError("projection unavailable")):
            response = self.author_client.post(self._thread_url(), {"content": "still persisted"})

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        self.assertEqual(
            TaskThreadMessage.objects.for_team(self.team.id).filter(task=self.task, content="still persisted").count(),
            1,
        )


class ChannelFeedMessageAPITestCase(TestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Feed Org")
        self.team = Team.objects.create(organization=self.organization, name="Feed Team")
        self.user = User.objects.create_user(email="owner@example.com", first_name="Ann", password="password")
        self.other_user = User.objects.create_user(email="peer@example.com", first_name="Bob", password="password")
        for user in (self.user, self.other_user):
            self.organization.members.add(user)
            OrganizationMembership.objects.filter(user=user, organization=self.organization).update(
                level=OrganizationMembership.Level.ADMIN
            )

        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.other_client = APIClient()
        self.other_client.force_authenticate(self.other_user)

    def _channels_url(self) -> str:
        return f"/api/projects/{self.team.id}/task_channels/"

    def _feed_url(self, channel_id) -> str:
        return f"/api/projects/{self.team.id}/task_channels/{channel_id}/feed/"

    def _public_channel(self) -> str:
        return self.client.post(self._channels_url(), {"name": "mobile"}).json()["id"]

    def test_post_and_list_feed_message(self):
        channel_id = self._public_channel()
        response = self.client.post(
            self._feed_url(channel_id),
            {"event": "context_created", "payload": {"context_name": "mobile"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        body = response.json()
        self.assertEqual(body["event"], "context_created")
        # Client posts are marked human-authored; system/agent kinds are reserved
        # for server-side writers so a member can't forge trusted rows.
        self.assertEqual(body["author_kind"], "human")
        self.assertEqual(body["author"]["id"], self.user.id)
        self.assertEqual(body["payload"], {"context_name": "mobile"})

        listing = self.client.get(self._feed_url(channel_id)).json()
        # Creating the channel auto-emits a channel_created row, so the feed holds
        # both that and the posted context_created.
        self.assertEqual([m["event"] for m in listing], ["channel_created", "context_created"])
        self.assertIn(body["id"], [m["id"] for m in listing])

    def test_feed_message_is_visible_to_the_team(self):
        channel_id = self._public_channel()
        self.client.post(
            self._feed_url(channel_id),
            {"event": "context_md_building", "payload": {"context_name": "mobile"}},
            format="json",
        )
        peer_listing = self.other_client.get(self._feed_url(channel_id)).json()
        events = [m["event"] for m in peer_listing]
        # The peer sees the team-visible feed: the auto channel_created + the post.
        self.assertEqual(events, ["channel_created", "context_md_building"])

    def test_invalid_event_is_rejected(self):
        channel_id = self._public_channel()
        response = self.client.post(self._feed_url(channel_id), {"event": "nope"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unknown_channel_is_404(self):
        response = self.client.get(self._feed_url("00000000-0000-0000-0000-000000000000"))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_personal_channel_feed_is_owner_only(self):
        mine = self.client.post(f"{self._channels_url()}provision_defaults/").json()
        personal_id = next(c["id"] for c in mine["channels"] if c["channel_type"] == "personal")
        self.client.post(
            self._feed_url(personal_id),
            {"event": "context_created", "payload": {"context_name": "me"}},
            format="json",
        )
        # A peer cannot read someone else's personal channel feed.
        peer = self.other_client.get(self._feed_url(personal_id))
        self.assertEqual(peer.status_code, status.HTTP_404_NOT_FOUND)

    def test_channel_creation_emits_channel_created(self):
        channel_id = self._public_channel()
        feed = self.client.get(self._feed_url(channel_id)).json()
        created = [m for m in feed if m["event"] == "channel_created"]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["author_kind"], "system")
        self.assertEqual(created[0]["author"]["id"], self.user.id)
        self.assertEqual(created[0]["payload"], {"channel_name": "mobile"})

    def test_resolving_existing_channel_does_not_reemit(self):
        channel_id = self._public_channel()
        # Resolve the same name again — must not add a second channel_created.
        self.client.post(self._channels_url(), {"name": "mobile"})
        feed = self.client.get(self._feed_url(channel_id)).json()
        self.assertEqual(len([m for m in feed if m["event"] == "channel_created"]), 1)

    def test_client_created_at_orders_a_burst(self):
        channel_id = self._public_channel()
        now = django_timezone.now()
        # Post out of order with explicit timestamps; the feed must sort by created_at.
        second = (now + timedelta(seconds=2)).isoformat()
        first = (now + timedelta(seconds=1)).isoformat()
        self.client.post(
            self._feed_url(channel_id),
            {"event": "context_md_building", "payload": {}, "created_at": second},
            format="json",
        )
        self.client.post(
            self._feed_url(channel_id),
            {"event": "context_created", "payload": {}, "created_at": first},
            format="json",
        )
        events = [m["event"] for m in self.client.get(self._feed_url(channel_id)).json()]
        self.assertEqual(events, ["channel_created", "context_created", "context_md_building"])

    def test_created_at_outside_window_is_rejected(self):
        channel_id = self._public_channel()
        for delta in (timedelta(hours=-1), timedelta(hours=1)):
            stamp = (django_timezone.now() + delta).isoformat()
            response = self.client.post(
                self._feed_url(channel_id),
                {"event": "context_created", "created_at": stamp},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, stamp)

    def test_oversized_payload_is_rejected(self):
        channel_id = self._public_channel()
        response = self.client.post(
            self._feed_url(channel_id),
            {"event": "context_created", "payload": {"context_name": "x" * 9000}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_post_to_full_feed_is_rejected(self):
        channel_id = self._public_channel()
        # channel_created already occupies one slot; a cap of 2 leaves room for one post.
        with patch("products.tasks.backend.facade.api.CHANNEL_FEED_MAX_MESSAGES", 2):
            ok = self.client.post(self._feed_url(channel_id), {"event": "context_created"}, format="json")
            self.assertEqual(ok.status_code, status.HTTP_201_CREATED)
            full = self.client.post(self._feed_url(channel_id), {"event": "context_md_building"}, format="json")
            self.assertEqual(full.status_code, status.HTTP_400_BAD_REQUEST)

    def test_list_returns_newest_rows_ascending_when_over_cap(self):
        channel_id = self._public_channel()
        now = django_timezone.now()
        for i, event in enumerate(["context_created", "context_md_building"]):
            ChannelFeedMessage(
                team=self.team, channel_id=channel_id, event=event, created_at=now + timedelta(seconds=i + 1)
            ).save()
        with patch("products.tasks.backend.facade.api.CHANNEL_FEED_MAX_MESSAGES", 2):
            events = [m["event"] for m in self.client.get(self._feed_url(channel_id)).json()]
        # Three rows, cap 2: the oldest (channel_created) drops, newest two stay ascending.
        self.assertEqual(events, ["context_created", "context_md_building"])

    def test_feed_is_team_scoped(self):
        channel_id = self._public_channel()
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        # Same org, wrong team in the URL — the channel must not resolve.
        response = self.client.get(f"/api/projects/{other_team.id}/task_channels/{channel_id}/feed/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class RepositoryConfigAnalyticsTestCase(TestCase):
    """Repository and CONTEXT.md changes are the only durable record of who reconfigured a
    Space, so these assert the event fires exactly once per real change and never on a no-op."""

    CAPTURE = "products.tasks.backend.repository_config_analytics.posthoganalytics.capture"

    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Growth Team")
        self.user = User.objects.create_user(email="author@example.com", first_name="Ann", password="password")
        self.organization.members.add(self.user)
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=OrganizationMembership.Level.ADMIN
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.integration = Integration.objects.create(team=self.team, kind="github", integration_id="1", config={})

    def _channels_url(self) -> str:
        return f"/api/projects/{self.team.id}/task_channels/"

    def _tasks_url(self) -> str:
        return f"/api/projects/{self.team.id}/tasks/"

    @staticmethod
    def _rows(capture, event: str) -> list[dict]:
        return [call.kwargs["properties"] for call in capture.call_args_list if call.kwargs.get("event") == event]

    def _channel_with_repos(self, repositories: list[str], name: str = "growth") -> Channel:
        return Channel.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            name=name,
            github_integration=self.integration,
            repositories=repositories,
        )

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_cached_repositories")
    def test_space_repository_patch_emits_one_row(self, list_repositories):
        list_repositories.return_value = [{"full_name": "posthog/posthog"}]
        channel_id = self.client.post(self._channels_url(), {"name": "growth"}).json()["id"]

        with patch(self.CAPTURE) as capture:
            response = self.client.patch(
                f"{self._channels_url()}{channel_id}/",
                {"github_integration": self.integration.id, "repositories": ["posthog/posthog"]},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

        rows = self._rows(capture, "repository_config_changed")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["subject"], "space")
        self.assertEqual(rows[0]["trigger"], "space_settings_edit")
        self.assertEqual(rows[0]["previous_repository_count"], 0)
        self.assertEqual(rows[0]["repository_count"], 1)
        self.assertEqual(rows[0]["added_count"], 1)
        self.assertNotIn("added_repositories", rows[0])
        self.assertNotIn("removed_repositories", rows[0])
        self.assertTrue(rows[0]["is_first_configuration"])
        self.assertTrue(rows[0]["github_integration_changed"])

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_cached_repositories")
    def test_resubmitting_the_same_repositories_emits_nothing(self, list_repositories):
        list_repositories.return_value = [{"full_name": "posthog/posthog"}]
        channel = self._channel_with_repos(["posthog/posthog"])

        with patch(self.CAPTURE) as capture:
            response = self.client.patch(
                f"{self._channels_url()}{channel.id}/",
                {"github_integration": self.integration.id, "repositories": ["posthog/posthog"]},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(self._rows(capture, "repository_config_changed"), [])

    def test_task_inheriting_the_space_list_emits_nothing_but_an_override_emits_one_row(self):
        channel = self._channel_with_repos(["posthog/posthog"])

        with patch(self.CAPTURE) as capture:
            tasks_facade.create_task(
                self.team.id,
                self.user.id,
                validated_data={"title": "Inherit", "description": "d", "channel": channel},
            )
        self.assertEqual(self._rows(capture, "repository_config_changed"), [])

        with patch(self.CAPTURE) as capture:
            tasks_facade.create_task(
                self.team.id,
                self.user.id,
                validated_data={
                    "title": "Override",
                    "description": "d",
                    "channel": channel,
                    "repositories": ["posthog/posthog.com"],
                },
            )
        rows = self._rows(capture, "repository_config_changed")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trigger"], "task_created")
        self.assertEqual(rows[0]["subject"], "task")
        self.assertTrue(rows[0]["diverged_from_space"])
        self.assertEqual(rows[0]["space_repository_count"], 1)

    @parameterized.expand(
        [
            ("model_delete", lambda team_id, row_id: Integration.objects.filter(id=row_id).delete()),
            ("sdk_delete", lambda team_id, row_id: IntegrationManager.github.oauth.delete(team_id, row_id)),
            (
                "sdk_delete_by_external_id",
                lambda team_id, row_id: IntegrationManager.github.oauth.delete_by_external_id("1"),
            ),
        ]
    )
    def test_deleting_the_github_integration_emits_one_aggregate_row(self, _name, delete):
        growth = self._channel_with_repos(["posthog/posthog"], name="growth")
        editorial = self._channel_with_repos(["posthog/posthog.com", "posthog/marketing"], name="editorial")

        with patch(self.CAPTURE) as capture:
            delete(self.team.id, self.integration.id)

        rows = self._rows(capture, "repository_config_changed")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trigger"], "github_integration_disconnected")
        self.assertEqual(rows[0]["affected_space_count"], 2)
        self.assertEqual(rows[0]["previous_repository_count"], 3)
        self.assertTrue(rows[0]["is_cleared"])
        for channel in (growth, editorial):
            channel.refresh_from_db()
            self.assertEqual((channel.github_integration_id, channel.repositories), (None, []))

    def test_context_publish_records_whether_a_person_or_a_loop_wrote_it(self):
        channel = self._channel_with_repos([])

        # The view sets the scope from the request; a direct facade call must set it itself.
        with patch(self.CAPTURE) as capture, team_scope(self.team.id):
            tasks_facade.publish_channel_instructions(
                channel.id, self.team.id, self.user.id, content="# Context", source="user"
            )
            tasks_facade.publish_channel_instructions(
                channel.id, self.team.id, self.user.id, content="# Context, revised", source="agent"
            )

        rows = self._rows(capture, "space_context_changed")
        self.assertEqual([row["source"] for row in rows], ["user", "agent"])
        self.assertEqual([row["new_version"] for row in rows], [1, 2])
        self.assertTrue(rows[0]["is_first_version"])
        self.assertFalse(rows[1]["is_first_version"])
        self.assertEqual(rows[1]["previous_content_bytes"], len(b"# Context"))
        self.assertNotIn("content", rows[0])
