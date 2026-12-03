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
