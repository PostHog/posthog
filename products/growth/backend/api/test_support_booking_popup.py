from datetime import timedelta
from uuid import uuid4

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.utils import timezone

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
        first = {"reservation_id": str(uuid4())}
        second = {"reservation_id": str(uuid4())}

        get_flag.return_value = False
        assert self.client.post(url, first).json()["claimed"] is False
        assert not SupportBookingPopupImpression.objects.filter(organization=self.organization).exists()

        get_flag.return_value = True
        assert self.client.post(url, first).json()["claimed"] is True
        assert get_flag.call_args.kwargs["groups"]["organization"] == str(self.organization.id)
        self.client.force_login(other_member)
        assert self.client.post(url, second).json()["claimed"] is False
        assert self.client.post(url, first).json()["claimed"] is True
        assert self.client.post(url, {**first, "shown": True}).json()["claimed"] is True
        assert self.client.post(url, {**first, "shown": True}).json()["claimed"] is True
        assert self.client.post(url, second).json()["claimed"] is False
        assert self.client.post(self._url(other_org), second).json()["claimed"] is True

    def test_non_member_cannot_claim(self) -> None:
        other_org = Organization.objects.create(name="Other organization")

        response = self.client.post(self._url(other_org), {"reservation_id": str(uuid4())})

        assert response.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
        assert not SupportBookingPopupImpression.objects.filter(organization=other_org).exists()

    @time_machine.travel("2026-01-01", tick=False)
    @patch("products.growth.backend.support_booking_popup.get_feature_flag_or_none", return_value=True)
    def test_expired_reservation_can_be_claimed_again(self, get_flag: MagicMock) -> None:
        url = self._url(self.organization)
        first = {"reservation_id": str(uuid4())}
        second = {"reservation_id": str(uuid4())}
        assert self.client.post(url, first).json()["claimed"] is True
        SupportBookingPopupImpression.objects.filter(organization=self.organization).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        assert self.client.post(url, second).json()["claimed"] is True
        assert self.client.post(url, {**first, "shown": True}).json()["claimed"] is False
        assert self.client.post(url, {**second, "shown": True}).json()["claimed"] is True
