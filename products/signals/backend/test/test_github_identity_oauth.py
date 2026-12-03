from posthog.test.base import BaseTest

from social_django.models import UserSocialAuth

from posthog.models import User
from posthog.models.user_integration import UserIntegration

from products.signals.backend.github_identity.oauth_sync import (
    find_live_oauth_identities_for_logins,
    seed_verified_oauth_member_mappings,
)
from products.signals.backend.models import GitHubMemberMapping


class TestPersonalGitHubIdentities(BaseTest):
    def test_prefers_personal_integration_and_ignores_ambiguous_logins(self) -> None:
        UserSocialAuth.objects.create(user=self.user, provider="github", uid="100", extra_data={"login": "previous"})
        UserIntegration.objects.create(
            user=self.user, kind="github", integration_id="123", config={"github_user": {"login": "Current", "id": 200}}
        )
        logins = frozenset({"previous", "current"})
        identities = find_live_oauth_identities_for_logins(self.organization.id, logins)
        assert list(identities) == ["current"]
        assert identities["current"].github_user_id == 200

        other = User.objects.create_and_join(self.organization, "other@example.com", None)
        UserSocialAuth.objects.create(user=other, provider="github", uid="201", extra_data={"login": "current"})
        assert find_live_oauth_identities_for_logins(self.organization.id, logins) == {}
        assert seed_verified_oauth_member_mappings(self.organization.id) == 0

    def test_account_id_preserves_a_renamed_mapping_and_disconnect_clears_it(self) -> None:
        social = UserSocialAuth.objects.create(
            user=self.user, provider="github", uid="100", extra_data={"login": "FirstName"}
        )
        assert seed_verified_oauth_member_mappings(self.organization.id) == 1
        row = GitHubMemberMapping.objects.get(organization=self.organization, github_login="firstname")
        assert row.github_user_id == 100

        social.extra_data = {"login": "SecondName"}
        social.save()
        assert seed_verified_oauth_member_mappings(self.organization.id) == 1
        row.refresh_from_db()
        assert row.github_login == "secondname"

        social.delete()
        assert seed_verified_oauth_member_mappings(self.organization.id) == 0
        assert not GitHubMemberMapping.objects.filter(organization=self.organization).exists()

    def test_oauth_for_a_reused_login_preserves_the_original_account_approval(self) -> None:
        mapping = GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=self.organization_membership,
            github_login="old-name",
            github_user_id=100,
            status=GitHubMemberMapping.Status.CONFIRMED,
            role_sync_approved_by=self.user,
        )
        other = User.objects.create_and_join(self.organization, "other@example.com", None)
        UserSocialAuth.objects.create(user=other, provider="github", uid="200", extra_data={"login": "old-name"})
        seed_verified_oauth_member_mappings(self.organization.id)
        mapping.refresh_from_db()
        assert mapping.status == GitHubMemberMapping.Status.CONFIRMED
        assert mapping.github_user_id == 100
        assert mapping.organization_member_id == self.organization_membership.id
        assert (
            find_live_oauth_identities_for_logins(self.organization.id, frozenset({"old-name"}))[
                "old-name"
            ].membership.user_id
            == other.id
        )
