from posthog.test.base import APIBaseTest

from posthog.models import TeamMarketingAnalyticsConfig
from posthog.models.organization import OrganizationMembership


class TestRecommendationThresholdSettings(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _patch(self, settings: dict[str, int | None]) -> dict:
        response = self.client.patch(
            f"/api/projects/{self.team.pk}/", {"marketing_analytics_config": settings}, format="json"
        )
        assert response.status_code == 200, response.json()
        return response.json()["marketing_analytics_config"]

    def test_saved_floors_reach_the_config_and_null_restores_the_defaults(self) -> None:
        saved = self._patch({"recommendation_min_campaign_conversions": 50, "recommendation_min_clicks": 200})
        config = TeamMarketingAnalyticsConfig.objects.get(team=self.team)

        assert (config.recommendation_min_campaign_conversions, config.recommendation_min_clicks) == (50, 200)
        assert saved["recommendation_threshold_defaults"] == {"min_campaign_conversions": 30, "min_clicks": 100}

        cleared = self._patch({"recommendation_min_campaign_conversions": None})
        config.refresh_from_db()

        assert (config.recommendation_min_campaign_conversions, config.recommendation_min_clicks) == (None, 200)
        assert cleared["recommendation_min_campaign_conversions"] is None
