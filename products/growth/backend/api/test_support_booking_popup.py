from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from rest_framework import status

from posthog.models.organization import Organization
from posthog.models.user import User

from products.growth.backend.models import SupportBookingPopupImpression


class TestSupportBookingPopup(APIBaseTest):
    def _url(self, organization: Organization) -> str:
        return f"/api/organizations/{organization.id}/support_booking_popup/claim/"

    @patch("products.growth.backend.support_booking_popup.get_feature_flag_or_none")
    def test_one_claim_per_organization_across_members(self, get_flag: MagicMock) -> None:
        url = self._url(self.organization)
        other_member = User.objects.create_and_join(self.organization, email="member@example.com", password=None)
        other_org = Organization.objects.create(name="Other organization")
        other_member.join(organization=other_org)

        get_flag.return_value = False
        assert self.client.post(url).json() == {"claimed": False}
        assert not SupportBookingPopupImpression.objects.filter(organization=self.organization).exists()

        get_flag.return_value = True
        assert self.client.post(url).json() == {"claimed": True}
        assert get_flag.call_args.kwargs["groups"]["organization"] == str(self.organization.id)
        self.client.force_login(other_member)
        assert self.client.post(url).json() == {"claimed": False}
        assert self.client.post(self._url(other_org)).json() == {"claimed": True}

    def test_non_member_cannot_claim(self) -> None:
        other_org = Organization.objects.create(name="Other organization")

        response = self.client.post(self._url(other_org))

        assert response.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
        assert not SupportBookingPopupImpression.objects.filter(organization=other_org).exists()
