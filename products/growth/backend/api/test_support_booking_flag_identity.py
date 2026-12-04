from posthog.test.base import APIBaseTest
from unittest.mock import patch

from posthog.models.user import User


class TestSupportBookingFlagIdentity(APIBaseTest):
    def test_claim_uses_same_organization_counts_as_app(self) -> None:
        User.objects.create_and_join(self.organization, email="member@example.com", password=None)
        inactive_user = User.objects.create_and_join(self.organization, email="inactive@example.com", password=None)
        inactive_user.is_active = False
        inactive_user.save(update_fields=["is_active"])
        app_organization = self.client.get("/api/users/@me/").json()["organization"]

        def evaluate_flag(*args, group_properties, **kwargs):
            organization_properties = group_properties["organization"]
            return organization_properties["member_count"] == app_organization[
                "member_count"
            ] and organization_properties["project_count"] == len(app_organization["teams"])

        with patch("products.growth.backend.support_booking_popup.get_feature_flag_or_none", side_effect=evaluate_flag):
            response = self.client.post(
                f"/api/organizations/{self.organization.id}/support_booking_popup/claim/",
                {"reservation_id": "00000000-0000-4000-8000-000000000001"},
            )

        assert response.status_code == 200, response.json()
        assert response.json()["claimed"] is True
