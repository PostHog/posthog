from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.team import Team
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal

from products.access_control.backend.models.access_control import AccessControl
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

    def test_create_github_issue_links_back_to_the_ticket(self) -> None:
        sent_to_github: list[dict[str, Any]] = []

        def fake_github(_self: GitHubIntegrationBase, method: str, path: str, **kwargs: Any) -> MagicMock:
            sent_to_github.append({"method": method, "path": path, "body": kwargs["json_body"]})
            return MagicMock(status_code=201, json=lambda: {"number": 7})

        with patch.object(GitHubIntegrationBase, "api_request", fake_github):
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
        [request] = sent_to_github
        assert (request["method"], request["path"]) == ("POST", "/repos/acme/web/issues")
        assert request["body"]["title"] == "Checkout fails"
        assert request["body"]["body"].startswith("Steps in the ticket.")
        assert f"/project/{self.team.id}/support/tickets/{self.ticket.ticket_number}" in request["body"]["body"]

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

    @parameterized.expand(
        [
            ("owner_qualified", "other-account/web"),
            ("other_api_path", "web/issues/1/comments?"),
            ("path_traversal", ".."),
        ]
    )
    def test_create_rejects_unsafe_github_repository_before_calling_github(self, _name: str, repository: str) -> None:
        sent_to_github: list[str] = []

        def fake_github(_self: GitHubIntegrationBase, method: str, path: str, **kwargs: Any) -> MagicMock:
            sent_to_github.append(path)
            return MagicMock(status_code=201, json=lambda: {"number": 7})

        with patch.object(GitHubIntegrationBase, "api_request", fake_github):
            response = self.client.post(
                self._url(),
                {"integration_id": self.github.id, "new_issue": {"repository": repository, "title": "Checkout fails"}},
                content_type="application/json",
            )

        assert response.status_code == 400
        assert sent_to_github == []

    @parameterized.expand([("search",), ("link",)])
    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    def test_member_denied_the_integration_cannot_use_it(self, operation: str) -> None:
        member = User.objects.create_and_join(
            self.organization, "support-agent@example.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        AccessControl.objects.create(
            team=self.team, resource="integration", resource_id=str(self.github.id), access_level="none"
        )
        self.client.force_login(member)

        if operation == "search":
            response = self.client.get(
                f"/api/projects/{self.team.id}/conversations/tickets/external_issue_search/",
                {"integration_id": self.github.id, "repository": "web"},
            )
        else:
            response = self._link({"repository": "web", "number": 42})

        assert response.status_code == 403, response.json()

    @parameterized.expand(
        [
            ("search_ticket_scope_only", "get", ["ticket:read"], 403),
            ("search_with_integration_scope", "get", ["ticket:read", "integration:read"], 400),
            ("create_ticket_scope_only", "post", ["ticket:write"], 403),
            ("create_with_integration_scope", "post", ["ticket:write", "integration:read"], 201),
        ]
    )
    def test_api_key_needs_integration_read_to_use_trackers(
        self, _name: str, method: str, scopes: list[str], expected_status: int
    ) -> None:
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="tracker", user=self.user, secure_value=hash_key_value(raw_key), scopes=scopes
        )
        self.client.logout()
        headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}

        if method == "get":
            # No repository, so an allowed search stops at a 400 before calling GitHub.
            response = self.client.get(
                f"/api/projects/{self.team.id}/conversations/tickets/external_issue_search/",
                {"integration_id": self.github.id},
                **headers,
            )
        else:
            response = self.client.post(
                self._url(),
                {"integration_id": self.github.id, "existing_issue": {"repository": "web", "number": 42}},
                content_type="application/json",
                **headers,
            )

        assert response.status_code == expected_status, response.json()

    def test_unlink_with_a_malformed_reference_id_is_not_found(self) -> None:
        response = self.client.delete(f"{self._url()}{'a' * 36}/")

        assert response.status_code == 404
