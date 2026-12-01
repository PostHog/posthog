from posthog.test.base import APIBaseTest

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.api.team.marketing_config import MAX_BRAND_NAMES, TeamMarketingAnalyticsConfigSerializer
from posthog.models import TeamMarketingAnalyticsConfig
from posthog.models.organization import OrganizationMembership


class TestBrandNamesValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("null_uses_the_site_domain", None, None),
            ("empty_list_is_kept", [], []),
            ("trimmed_and_deduplicated_ignoring_case", [" Acme ", "acme", "Acme Labs"], ["Acme", "Acme Labs"]),
        ]
    )
    def test_valid_brand_names(self, _name: str, brand_names: list[str] | None, expected: list[str] | None) -> None:
        serializer = TeamMarketingAnalyticsConfigSerializer(data={"brand_names": brand_names}, partial=True)

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["brand_names"] == expected

    @parameterized.expand(
        [
            ("blank_name", [" "]),
            ("too_many_names", [f"brand {index}" for index in range(MAX_BRAND_NAMES + 1)]),
        ]
    )
    def test_invalid_brand_names(self, _name: str, brand_names: object) -> None:
        serializer = TeamMarketingAnalyticsConfigSerializer(data={"brand_names": brand_names}, partial=True)

        assert not serializer.is_valid()
        assert "brand_names" in serializer.errors


class TestTargetCpaValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("not_a_customer_id", {"abc": {"value": 50, "currency": "USD", "conversionUnit": "google:primary"}}),
            ("zero_target", {"123": {"value": 0, "currency": "USD", "conversionUnit": "google:primary"}}),
            ("missing_unit", {"123": {"value": 50, "currency": "USD"}}),
            ("unsorted_actions", {"123": {"value": 50, "currency": "USD", "conversionUnit": "google:actions:b,a"}}),
            ("unknown_unit", {"123": {"value": 50, "currency": "USD", "conversionUnit": "conversions"}}),
            ("lowercase_currency", {"123": {"value": 50, "currency": "usd", "conversionUnit": "google:primary"}}),
        ]
    )
    def test_invalid_targets(self, _name: str, targets: object) -> None:
        serializer = TeamMarketingAnalyticsConfigSerializer(data={"target_cpa_by_account": targets}, partial=True)

        assert not serializer.is_valid()
        assert "target_cpa_by_account" in serializer.errors


class TestBrandNamesApi(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _patch(self, brand_names: list[str] | None) -> list[str] | None:
        response = self.client.patch(
            f"/api/projects/{self.team.pk}/",
            {"marketing_analytics_config": {"brand_names": brand_names}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        return response.json()["marketing_analytics_config"]["brand_names"]

    def test_saved_brand_names_reach_the_config_and_null_clears_them(self) -> None:
        assert self._patch(["Acme"]) == ["Acme"]
        assert TeamMarketingAnalyticsConfig.objects.get(team=self.team).brand_names == ["Acme"]

        assert self._patch(None) is None
        assert TeamMarketingAnalyticsConfig.objects.get(team=self.team).brand_names is None

    def test_suggestions_without_connected_sources_offer_the_project_name(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.pk}/marketing_analytics/brand_name_suggestions/")

        assert response.status_code == 200, response.json()
        assert response.json() == {
            "suggestions": [{"name": self.team.name, "origin": "project_name", "search_spend_share": None}]
        }

    def test_saved_target_cpa_reaches_the_config(self) -> None:
        targets = {"1234567890": {"value": 50.0, "currency": "USD", "conversionUnit": "google:primary"}}
        response = self.client.patch(
            f"/api/projects/{self.team.pk}/",
            {"marketing_analytics_config": {"target_cpa_by_account": targets}},
            format="json",
        )

        assert response.status_code == 200, response.json()
        assert TeamMarketingAnalyticsConfig.objects.get(team=self.team).target_cpa_by_account == targets

    def test_target_cpa_accounts_without_connected_sources_are_empty(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.pk}/marketing_analytics/target_cpa_accounts/")

        assert response.status_code == 200, response.json()
        assert response.json() == {"accounts": []}
