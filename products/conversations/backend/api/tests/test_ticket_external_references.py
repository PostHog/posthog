from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.models.integration import Integration
from posthog.models.team import Team

from products.conversations.backend.models import Ticket, TicketExternalReference
from products.conversations.backend.models.constants import Channel, Status


class TestTicketExternalReferencesAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.team.conversations_enabled = True
        self.team.save()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="customer-1",
            status=Status.NEW,
        )
        self.github = Integration.objects.create(
            team=self.team, kind="github", integration_id="111", config={"account": {"name": "acme"}}
        )

    def _url(self, ticket: Ticket | None = None) -> str:
        return f"/api/projects/{self.team.id}/conversations/tickets/{(ticket or self.ticket).id}/external_references/"

    def _link(self, link: dict[str, Any], integration_id: int | None = None) -> Any:
        return self.client.post(
            self._url(),
            {"integration_id": integration_id or self.github.id, "existing_issue": link, "title": "Checkout fails"},
            content_type="application/json",
        )

    def test_linking_the_same_issue_twice_keeps_one_link(self) -> None:
        first = self._link({"repository": "web", "number": 42})
        second = self._link({"repository": "web", "number": "42"})

        assert first.status_code == 201, first.json()
        assert first.json()["url"] == "https://github.com/acme/web/issues/42"
        assert first.json()["external_id"] == "web#42"
        assert second.status_code == 200
        assert second.json()["id"] == first.json()["id"]
        listed = self.client.get(self._url()).json()
        assert [reference["id"] for reference in listed] == [first.json()["id"]]

    @parameterized.expand(
        [
            ("path_traversal", {"repository": "../../settings", "number": 1}),
            ("owner_qualified", {"repository": "evil/web", "number": 1}),
            ("missing_number", {"repository": "web"}),
        ]
    )
    def test_link_rejects_unsafe_identifiers(self, _name: str, link: dict[str, Any]) -> None:
        response = self._link(link)

        assert response.status_code == 400
        assert not TicketExternalReference.objects.for_team(self.team.id).filter(ticket=self.ticket).exists()

    def test_link_rejects_another_teams_integration(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_github = Integration.objects.create(
            team=other_team, kind="github", integration_id="222", config={"account": {"name": "other"}}
        )

        response = self._link({"repository": "web", "number": 42}, integration_id=other_github.id)

        assert response.status_code == 400
        assert not TicketExternalReference.objects.for_team(self.team.id).filter(ticket=self.ticket).exists()

    @patch.object(GitHubIntegrationBase, "api_request")
    def test_create_github_issue_links_back_to_the_ticket(self, api_request: MagicMock) -> None:
        api_request.return_value = MagicMock(status_code=201, json=lambda: {"number": 7})

        response = self.client.post(
            self._url(),
            {
                "integration_id": self.github.id,
                "new_issue": {"repository": "web", "title": "Checkout fails", "body": "Steps in the ticket."},
            },
            content_type="application/json",
        )

        assert response.status_code == 201, response.json()
        assert response.json()["url"] == "https://github.com/acme/web/issues/7"
        sent = api_request.call_args.kwargs["json_body"]
        assert sent["title"] == "Checkout fails"
        assert sent["body"].startswith("Steps in the ticket.")
        assert f"/project/{self.team.id}/support/tickets/{self.ticket.ticket_number}" in sent["body"]

    def test_unlink_only_removes_links_on_that_ticket(self) -> None:
        reference_id = self._link({"repository": "web", "number": 42}).json()["id"]
        other_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-2",
            distinct_id="customer-2",
            status=Status.NEW,
        )

        wrong_ticket = self.client.delete(f"{self._url(other_ticket)}{reference_id}/")
        right_ticket = self.client.delete(f"{self._url()}{reference_id}/")

        assert wrong_ticket.status_code == 404
        assert right_ticket.status_code == 204
        assert not TicketExternalReference.objects.for_team(self.team.id).filter(id=reference_id).exists()
