from datetime import datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.utils import timezone

from parameterized import parameterized
from pydantic import JsonValue

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, PersonalAPIKey, User
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.scout_report_extensions import get_report_publication_handler

from products.access_control.backend.facade.testing import create_access_control
from products.customer_analytics.backend.facade.testing import create_account
from products.signals.backend.facade.testing import create_scout_report_for_test


class TestAccountScoutReportViewSet(APIBaseTest):
    def _link_reports(self, account_id: UUID, report_ids: tuple[UUID, ...], published_at: datetime) -> None:
        context: dict[str, JsonValue] = {"account_ids": [str(account_id)]}
        handler = get_report_publication_handler({"kind": "customer_analytics.account_links", "data": context})
        for report_id in report_ids:
            handler(self.team.id, report_id, published_at, context)

    def _endpoint(self, account_id: UUID) -> str:
        return f"/api/projects/{self.team.id}/accounts/{account_id}/scout_reports/"

    def test_list_returns_only_visible_reports_linked_to_the_account(self) -> None:
        account = create_account(team_id=self.team.id, name="Cedar")
        other_account = create_account(team_id=self.team.id, name="Juniper")
        linked = create_scout_report_for_test(team_id=self.team.id, title="Usage shifted")
        hidden = create_scout_report_for_test(team_id=self.team.id, title="Hidden", status="suppressed")
        create_scout_report_for_test(team_id=self.team.id, title="Report that mentions Cedar")
        self._link_reports(account.id, (linked, hidden), timezone.now())

        response = self.client.get(self._endpoint(account.id), {"include_all_statuses": "true"})
        empty = self.client.get(self._endpoint(other_account.id))

        assert response.status_code == 200, response.json()
        assert [row["id"] for row in response.json()["results"]] == [str(linked)]
        assert response.json()["next"] is None
        assert empty.status_code == 200, empty.json()
        assert empty.json() == {"results": [], "next": None}

    def test_list_paginates_visible_reports_with_equal_timestamps(self) -> None:
        account = create_account(team_id=self.team.id, name="Cedar")
        older = create_scout_report_for_test(team_id=self.team.id, title="Older report")
        hidden = create_scout_report_for_test(team_id=self.team.id, title="Hidden report", status="suppressed")
        newer = create_scout_report_for_test(team_id=self.team.id, title="Newer report")
        self._link_reports(account.id, (older, hidden, newer), timezone.now())

        first = self.client.get(self._endpoint(account.id), {"limit": 1})
        assert first.status_code == 200, first.json()
        assert [row["id"] for row in first.json()["results"]] == [str(newer)]
        next_page = urlsplit(first.json()["next"])
        second = self.client.get(f"{next_page.path}?{next_page.query}")
        assert second.status_code == 200, second.json()
        assert [row["id"] for row in second.json()["results"]] == [str(older)]
        assert second.json()["next"] is None

    def test_list_can_continue_after_a_page_of_hidden_reports(self) -> None:
        account = create_account(team_id=self.team.id, name="Cedar")
        visible = create_scout_report_for_test(team_id=self.team.id, title="Older visible report")
        first_hidden = create_scout_report_for_test(team_id=self.team.id, title="Hidden", status="suppressed")
        second_hidden = create_scout_report_for_test(team_id=self.team.id, title="Also hidden", status="suppressed")
        now = timezone.now()
        self._link_reports(account.id, (visible,), now - timedelta(seconds=1))
        self._link_reports(account.id, (first_hidden, second_hidden), now)

        with patch("products.customer_analytics.backend.logic.scout_reports.REPORT_LINK_BATCH_SIZE", 2):
            first = self.client.get(self._endpoint(account.id))
            assert first.status_code == 200, first.json()
            assert first.json()["results"] == []
            next_page = urlsplit(first.json()["next"])
            second = self.client.get(f"{next_page.path}?{next_page.query}")

        assert second.status_code == 200, second.json()
        assert [row["id"] for row in second.json()["results"]] == [str(visible)]
        assert second.json()["next"] is None

    @parameterized.expand([("account", 404), ("task", 403)])
    def test_list_enforces_account_and_inbox_access(self, resource: str, expected_status: int) -> None:
        self.organization.available_product_features = [
            {"key": feature, "name": feature}
            for feature in (AvailableFeature.ACCESS_CONTROL, AvailableFeature.ROLE_BASED_ACCESS)
        ]
        self.organization.save(update_fields=["available_product_features"])
        viewer = User.objects.create_and_join(self.organization, "viewer@example.com", "testtest")
        member = OrganizationMembership.objects.get(user=viewer, organization=self.organization)
        account = create_account(team_id=self.team.id, name="Cedar")
        create_access_control(
            team_id=self.team.id,
            resource=resource,
            resource_id=str(account.id) if resource == "account" else None,
            access_level="none",
            organization_member_id=member.id,
        )
        self.client.force_login(viewer)

        response = self.client.get(self._endpoint(account.id))

        assert response.status_code == expected_status, response.json()
        assert "results" not in response.json()

    @parameterized.expand([("account:read",), ("inbox:read",)])
    def test_list_requires_both_api_scopes(self, scope: str) -> None:
        account = create_account(team_id=self.team.id, name="Cedar")
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="read key",
            user=self.user,
            secure_value=hash_key_value(token),
            scopes=[scope],
            scoped_teams=[],
            scoped_organizations=[],
        )
        self.client.logout()

        response = self.client.get(self._endpoint(account.id), headers={"authorization": f"Bearer {token}"})

        assert response.status_code == 403, response.json()
