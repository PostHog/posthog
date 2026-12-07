from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.constants import AvailableFeature
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.models.access_control import AccessControl
from products.feature_flags.backend.facade.replication import create_replication_link
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink


@patch("products.feature_flags.backend.replication.links.feature_enabled_or_false", return_value=True)
class TestFeatureFlagReplicationLinks(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.production = Team.objects.create(organization=self.organization, name="Production")
        self.eu = Team.objects.create(organization=self.organization, name="EU")

    def _links_url(self, team: Team) -> str:
        return f"/api/projects/{team.id}/feature_flag_replication_links/"

    def _link(self, source: Team, target: Team) -> Any:
        return self.client.post(self._links_url(source), {"target_project_id": target.id}, format="json")

    def _hide_production_from_member_admin_of_team(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            organization_member=self.organization_membership,
            access_level="admin",
        )
        AccessControl.objects.create(
            team=self.production, resource="project", resource_id=str(self.production.id), access_level="none"
        )

    def test_link_is_listed_by_both_projects_and_logged_in_both(self, _flag_enabled: Any) -> None:
        response = self._link(self.team, self.production)
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        for team in (self.team, self.production):
            links = self.client.get(self._links_url(team)).json()
            assert [(link["source_project"]["id"], link["target_project"]["id"]) for link in links] == [
                (self.team.id, self.production.id)
            ]
            assert ActivityLog.objects.filter(
                team_id=team.id, scope="Team", detail__changes__0__field="feature_flag_replication_link"
            ).exists()

    @parameterized.expand(
        [
            ("itself", "self", "A project can't send flags to itself."),
            ("a project that sends", "sender", "EU sends flags, so it can't receive them. A project can't do both."),
            ("from a project that receives", "receiver", "receives flags, so it can't send them"),
            ("a project that already receives", "taken", "Production already receives flags from another project."),
            ("an environment of a project", "environment", "Link projects, not their environments."),
        ]
    )
    def test_rejects_link_to(self, _flag_enabled: Any, _name: str, case: str, message: str) -> None:
        source, target = self.team, self.production
        if case == "self":
            target = self.team
        elif case == "sender":
            FeatureFlagReplicationLink.objects.unscoped().create(team=self.eu, target_team=self.production)
            target = self.eu
        elif case == "receiver":
            FeatureFlagReplicationLink.objects.unscoped().create(team=self.eu, target_team=self.team)
        elif case == "taken":
            FeatureFlagReplicationLink.objects.unscoped().create(team=self.eu, target_team=self.production)
        elif case == "environment":
            target = Team.objects.create(organization=self.organization, project=self.production.project)

        response = self._link(source, target)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert message in response.json()["detail"]

    @parameterized.expand([("of another organization",), ("the caller can't access",), ("that doesn't exist",)])
    def test_rejects_project_not_found(self, _flag_enabled: Any, case: str) -> None:
        if case == "of another organization":
            target_id = Team.objects.create(organization=Organization.objects.create(name="Other")).id
        elif case == "the caller can't access":
            self._hide_production_from_member_admin_of_team()
            target_id = self.production.id
        else:
            target_id = 999999

        response = self.client.post(self._links_url(self.team), {"target_project_id": target_id}, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not FeatureFlagReplicationLink.objects.unscoped().exists()

    def test_rejects_a_target_the_caller_can_view_but_not_administer(self, _flag_enabled: Any) -> None:
        self._hide_production_from_member_admin_of_team()
        AccessControl.objects.filter(team=self.production).update(access_level="member")

        response = self._link(self.team, self.production)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not FeatureFlagReplicationLink.objects.unscoped().exists()

    def test_hides_the_other_project_from_a_member_who_cannot_access_it(self, _flag_enabled: Any) -> None:
        FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=self.production)
        self._hide_production_from_member_admin_of_team()

        [link] = self.client.get(self._links_url(self.team)).json()

        assert link["source_project"] == {"id": self.team.id, "name": self.team.name}
        assert link["target_project"] is None

    def test_rejects_projects_that_moved_to_another_organization_after_the_access_check(
        self, _flag_enabled: Any
    ) -> None:
        other_organization = Organization.objects.create(name="Other")
        Team.objects.filter(pk__in=[self.team.pk, self.production.pk]).update(organization=other_organization)

        with self.assertRaises(ValidationError):
            create_replication_link(self.team, self.production, user=self.user, was_impersonated=False)

        assert not FeatureFlagReplicationLink.objects.unscoped().exists()

    def test_members_cannot_link_or_unlink(self, _flag_enabled: Any) -> None:
        link = FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=self.production)
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        assert self._link(self.team, self.eu).status_code == status.HTTP_403_FORBIDDEN
        assert (
            self.client.delete(f"{self._links_url(self.production)}{link.id}/").status_code == status.HTTP_403_FORBIDDEN
        )

    def test_key_scoped_to_one_project_cannot_link_another(self, _flag_enabled: Any) -> None:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Scoped key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["*"],
            scoped_teams=[self.team.id],
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key_value}")

        assert self._link(self.team, self.production).status_code == status.HTTP_404_NOT_FOUND
        assert not FeatureFlagReplicationLink.objects.unscoped().exists()

    def test_cannot_remove_a_link_of_other_projects(self, _flag_enabled: Any) -> None:
        link = FeatureFlagReplicationLink.objects.unscoped().create(team=self.eu, target_team=self.production)

        response = self.client.delete(f"{self._links_url(self.team)}{link.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert FeatureFlagReplicationLink.objects.unscoped().filter(pk=link.pk).exists()

    def test_link_needs_the_feature_flag(self, flag_enabled: Any) -> None:
        flag_enabled.return_value = False

        assert self._link(self.team, self.production).status_code == status.HTTP_403_FORBIDDEN

    def test_receiving_project_removes_the_link(self, _flag_enabled: Any) -> None:
        link = FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=self.production)

        response = self.client.delete(f"{self._links_url(self.production)}{link.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not FeatureFlagReplicationLink.objects.unscoped().exists()
        for team in (self.team, self.production):
            assert ActivityLog.objects.filter(
                team_id=team.id,
                scope="Team",
                detail__changes__0__field="feature_flag_replication_link",
                detail__changes__0__action="deleted",
            ).exists()

    @parameterized.expand([("that sends flags", "sender"), ("that receives flags", "receiver")])
    def test_moving_a_project_to_another_organization_removes_its_links(
        self, _flag_enabled: Any, _name: str, moved: str
    ) -> None:
        FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=self.production)
        source = FeatureFlag.objects.create(team=self.team, key="checkout", condition_ids=[])
        replica = FeatureFlag.objects.create(team=self.production, key="checkout", replica_of=source, condition_ids=[])
        FeatureFlagReplica.objects.unscoped().create(
            team=self.team, source_flag=source, target_team=self.production, replica_flag=replica
        )
        moved_team = self.team if moved == "sender" else self.production
        kept = FeatureFlagReplicationLink.objects.unscoped().create(
            team=self.eu, target_team=Team.objects.create(organization=self.organization)
        )
        other_organization, other_membership, _ = Organization.objects.bootstrap(self.user)
        assert other_membership is not None
        other_membership.level = OrganizationMembership.Level.ADMIN
        other_membership.save()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/projects/{moved_team.project.id}/change_organization/",
                {"organization_id": other_organization.id},
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert list(FeatureFlagReplicationLink.objects.unscoped().values_list("id", flat=True)) == [kept.id]
        replica.refresh_from_db()
        assert replica.replica_of_id is None
        assert replica.condition_ids is None
        source.refresh_from_db()
        assert source.condition_ids is None
        assert not FeatureFlagReplica.objects.unscoped().exists()
