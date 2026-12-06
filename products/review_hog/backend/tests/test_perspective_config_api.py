from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.organization import OrganizationMembership

from products.access_control.backend.models.access_control import AccessControl
from products.review_hog.backend.models import ReviewSkillConfig
from products.review_hog.backend.reviewer.lazy_seed import sync_canonical_perspectives
from products.review_hog.backend.reviewer.skill_loader import (
    CANONICAL_PERSPECTIVE_SKILL_NAMES,
    REVIEW_HOG_PERSPECTIVE_PREFIX,
    REVIEW_HOG_VALIDATION_SKILL_NAME,
    register_missing_perspective_configs,
)
from products.skills.backend.models.skills import LLMSkill

_CUSTOM = f"{REVIEW_HOG_PERSPECTIVE_PREFIX}custom-x"


class TestReviewPerspectiveConfigAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("posthoganalytics.feature_enabled", return_value=True))
        sync_canonical_perspectives(self.team)
        self.base = f"/api/projects/{self.team.id}/code_review/perspectives"

    def _author_custom(self, created_by: User | None = None) -> None:
        LLMSkill.objects.create(
            team=self.team,
            name=_CUSTOM,
            description="d",
            body="x" * 250,
            version=1,
            is_latest=True,
            created_by=created_by or self.user,
        )

    def test_list_shows_canonicals_enabled_and_custom_disabled(self) -> None:
        # The menu surfaces every perspective skill with this user's enable state — canonicals seed on,
        # a custom not yet switched on shows off — so the future UI can render the full toggle list.
        self._author_custom()

        res = self.client.get(f"{self.base}/")

        assert res.status_code == 200
        by_name = {item["skill_name"]: item["enabled"] for item in res.json()}
        assert all(by_name[name] is True for name in CANONICAL_PERSPECTIVE_SKILL_NAMES)
        assert by_name[_CUSTOM] is False

    def test_enabling_a_custom_perspective_upserts_the_config(self) -> None:
        # Authoring a custom skill then PATCHing it on must create an enabled config in one call — the
        # "create a custom perspective and run it" path.
        self._author_custom()

        res = self.client.patch(f"{self.base}/{_CUSTOM}/", {"enabled": True}, format="json")

        assert res.status_code == 200
        assert res.json()["enabled"] is True
        config = ReviewSkillConfig.objects.for_team(self.team.id).get(user_id=self.user.id, skill_name=_CUSTOM)
        assert config.enabled is True

    def test_cannot_disable_the_last_enabled_perspective(self) -> None:
        # The min-1 floor: a user must always keep ≥1 perspective on, or their reviews would run empty.
        register_missing_perspective_configs(self.team.id, self.user.id)
        names = sorted(CANONICAL_PERSPECTIVE_SKILL_NAMES)
        for name in names[:2]:
            assert self.client.patch(f"{self.base}/{name}/", {"enabled": False}, format="json").status_code == 200

        res = self.client.patch(f"{self.base}/{names[2]}/", {"enabled": False}, format="json")

        assert res.status_code == 400
        last = ReviewSkillConfig.objects.for_team(self.team.id).get(user_id=self.user.id, skill_name=names[2])
        assert last.enabled is True

    def test_an_enabled_validator_does_not_satisfy_the_perspective_floor(self) -> None:
        # The min-1 floor counts only perspectives: an enabled validator in the shared table must not
        # let a user disable their last perspective.
        register_missing_perspective_configs(self.team.id, self.user.id)
        names = sorted(CANONICAL_PERSPECTIVE_SKILL_NAMES)
        for name in names[:2]:
            assert self.client.patch(f"{self.base}/{name}/", {"enabled": False}, format="json").status_code == 200
        ReviewSkillConfig.objects.for_team(self.team.id).create(
            team_id=self.team.id, user_id=self.user.id, skill_name=REVIEW_HOG_VALIDATION_SKILL_NAME, enabled=True
        )

        res = self.client.patch(f"{self.base}/{names[2]}/", {"enabled": False}, format="json")

        assert res.status_code == 400

    @parameterized.expand(
        [
            ("unknown_perspective_skill", f"{REVIEW_HOG_PERSPECTIVE_PREFIX}does-not-exist", 404),
            ("not_a_perspective_name", "review-hog-validation-criteria", 400),
        ]
    )
    def test_patch_rejects_bad_skill(self, _name: str, skill_name: str, expected_status: int) -> None:
        res = self.client.patch(f"{self.base}/{skill_name}/", {"enabled": True}, format="json")
        assert res.status_code == expected_status

    def test_a_teammates_custom_perspective_is_hidden_and_not_enableable(self) -> None:
        # Visibility is author-only: a custom another user authored must not appear in this user's
        # menu, and PATCHing it by exact name (the old backdoor) must 404 as if it didn't exist.
        teammate = User.objects.create(email="teammate-perspectives@example.com")
        self._author_custom(created_by=teammate)

        listing = self.client.get(f"{self.base}/")
        patched = self.client.patch(f"{self.base}/{_CUSTOM}/", {"enabled": True}, format="json")

        assert listing.status_code == 200
        assert _CUSTOM not in {item["skill_name"] for item in listing.json()}
        assert patched.status_code == 404
        assert not ReviewSkillConfig.objects.for_team(self.team.id).filter(skill_name=_CUSTOM).exists()

    def test_a_perspective_the_user_is_denied_is_hidden_and_not_enableable(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "member-perspectives@example.com", None)
        denied = CANONICAL_PERSPECTIVE_SKILL_NAMES[0]
        AccessControl.objects.create(
            team=self.team,
            resource="llm_skill",
            resource_id=str(LLMSkill.objects.get(team=self.team, name=denied, is_latest=True).id),
            access_level="none",
            organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
        )
        self.client.force_login(member)

        listing = self.client.get(f"{self.base}/")
        patched = self.client.patch(f"{self.base}/{denied}/", {"enabled": False}, format="json")

        assert listing.status_code == 200
        names = {item["skill_name"] for item in listing.json()}
        assert names == set(CANONICAL_PERSPECTIVE_SKILL_NAMES) - {denied}
        assert patched.status_code == 404

    def test_environment_url_resolves_to_the_canonical_team(self) -> None:
        # With an environment (child team) id in the URL, the canonicalized `for_team` filter and a
        # raw-id create kwarg used to contradict each other: the config row landed on the parent, the
        # get never matched, and every call after the first 500ed on the unique constraint (and the
        # raw-id LLMSkill lookups 404ed / listed an empty menu).
        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        name = CANONICAL_PERSPECTIVE_SKILL_NAMES[0]
        url = f"/api/projects/{env.id}/code_review/perspectives/{name}/"

        listing = self.client.get(f"/api/projects/{env.id}/code_review/perspectives/")
        first = self.client.patch(url, {"enabled": False}, format="json")
        second = self.client.patch(url, {"enabled": True}, format="json")

        assert listing.status_code == 200
        assert {i["skill_name"] for i in listing.json()} >= set(CANONICAL_PERSPECTIVE_SKILL_NAMES)
        assert first.status_code == 200
        assert second.status_code == 200
        config = ReviewSkillConfig.objects.for_team(self.team.id).get(user_id=self.user.id, skill_name=name)
        assert config.team_id == self.team.id
        assert config.enabled is True

    def test_cold_team_first_list_seeds_the_canonical_menu(self) -> None:
        # Canonical LLMSkill rows used to be created only on the review-run path, so a team that
        # never ran a review rendered an empty, unusable perspective menu. The first list must seed.
        cold = Team.objects.create(organization=self.organization, name="cold")

        res = self.client.get(f"/api/projects/{cold.id}/code_review/perspectives/")

        assert res.status_code == 200
        assert {i["skill_name"] for i in res.json()} >= set(CANONICAL_PERSPECTIVE_SKILL_NAMES)

    @parameterized.expand(
        [
            ("llm_skill_read_allowed", ["llm_skill:read"], 200),
            ("unrelated_scope_denied", ["insight:read"], 403),
        ]
    )
    def test_list_api_key_scope_is_llm_skill(self, _name: str, scopes: list[str], expected_status: int) -> None:
        # The menu returns skill body/description, so the endpoint is scoped `llm_skill` like the
        # skills API — a revert to INTERNAL would reject the read-scoped key here AND silently skip
        # the llm_skill RBAC gate for session users.
        api_key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        res = self.client.get(f"{self.base}/")

        assert res.status_code == expected_status
