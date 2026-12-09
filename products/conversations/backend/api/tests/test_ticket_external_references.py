import json
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache

import requests
from parameterized import parameterized

from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.models.integration import GitLabIntegration, Integration
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.team import Team
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal

from products.access_control.backend.facade.testing import create_access_control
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
            ("number_beyond_a_graphql_int", {"repository": "web", "number": 2**31}),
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
        create_access_control(
            team_id=self.team.id, resource="integration", resource_id=str(self.github.id), access_level="none"
        )
        self.client.force_login(member)

        if operation == "search":
            response = self.client.get(
                f"/api/projects/{self.team.id}/conversations/tickets/external_issue_search/",
                {"integration_id": str(self.github.id), "repository": "web"},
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
            ("statuses_ticket_scope_only", "statuses", ["ticket:read"], 403),
            ("statuses_with_integration_scope", "statuses", ["ticket:read", "integration:read"], 200),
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
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")

        if method == "get":
            # No repository, so an allowed search stops at a 400 before calling GitHub.
            response = self.client.get(
                f"/api/projects/{self.team.id}/conversations/tickets/external_issue_search/",
                {"integration_id": str(self.github.id)},
            )
        elif method == "statuses":
            # No linked issues, so an allowed read answers without calling a tracker.
            response = self.client.get(f"{self._url()}statuses/")
        else:
            response = self.client.post(
                self._url(),
                {"integration_id": self.github.id, "existing_issue": {"repository": "web", "number": 42}},
                content_type="application/json",
            )

        assert response.status_code == expected_status, response.json()

    def test_unlink_with_a_malformed_reference_id_is_not_found(self) -> None:
        response = self.client.delete(f"{self._url()}{'a' * 36}/")

        assert response.status_code == 404

    def test_statuses_read_every_github_link_in_one_request_and_reuse_the_answer(self) -> None:
        open_issue = self._link({"repository": "web", "number": 42}).json()
        missing_issue = self._link({"repository": "web", "number": 43}).json()
        pull_request = self._link({"repository": "web", "number": 44, "resource_type": "pull_request"}).json()
        assert pull_request["url"] == "https://github.com/acme/web/pull/44"
        sent_to_github: list[dict[str, Any]] = []
        found = {
            44: {"__typename": "PullRequest", "state": "OPEN", "isDraft": False, "reviewDecision": "CHANGES_REQUESTED"}
        }
        found[42] = {
            "__typename": "Issue",
            "state": "OPEN",
            "stateReason": None,
            "closedByPullRequestsReferences": {
                "nodes": [
                    {
                        "number": 50,
                        "title": "Fix checkout",
                        "url": "https://github.com/acme/web/pull/50",
                        "state": "MERGED",
                        "isDraft": False,
                        "repository": {"name": "web"},
                    },
                    {
                        "number": 7,
                        "title": "Retry the payment call",
                        "url": "https://github.com/acme/api/pull/7",
                        "state": "OPEN",
                        "isDraft": True,
                        "repository": {"name": "api"},
                    },
                    None,
                ]
            },
        }

        def fake_github(_self: GitHubIntegrationBase, method: str, path: str, **kwargs: Any) -> MagicMock:
            variables = kwargs["json_body"]["variables"]
            sent_to_github.append({"method": method, "path": path, "variables": variables})
            numbers = {name[1:]: number for name, number in variables.items() if name.startswith("n")}
            # GitHub answers a null alias and an error for a number it does not have, here number 43.
            answer = {
                "data": {f"i{index}": {"issueOrPullRequest": found.get(number)} for index, number in numbers.items()},
                "errors": [{"type": "NOT_FOUND", "path": [f"i{index}", "issueOrPullRequest"]} for index in numbers],
            }
            return MagicMock(status_code=200, json=lambda: answer)

        with patch.object(GitHubIntegrationBase, "api_request", fake_github):
            first = self.client.get(f"{self._url()}statuses/")
            second = self.client.get(f"{self._url()}statuses/")

        assert first.status_code == 200, first.json()
        assert first.json() == [
            {
                "reference_id": open_issue["id"],
                "category": "open",
                "label": "Open",
                "pull_requests": [
                    {
                        "external_id": "web#50",
                        "title": "Fix checkout",
                        "url": "https://github.com/acme/web/pull/50",
                        "state": "merged",
                    },
                    {
                        "external_id": "api#7",
                        "title": "Retry the payment call",
                        "url": "https://github.com/acme/api/pull/7",
                        "state": "draft",
                    },
                ],
            },
            {
                "reference_id": pull_request["id"],
                "category": "in_progress",
                "label": "Changes requested",
                "pull_requests": [],
            },
        ]
        assert second.json() == first.json()
        # The second read reuses every answer, including the answer that GitHub has no issue 43.
        assert [(request["method"], request["path"]) for request in sent_to_github] == [("POST", "/graphql")]
        assert sent_to_github[0]["variables"] == {
            "owner": "acme",
            "r0": "web",
            "n0": 42,
            "r1": "web",
            "n1": 43,
            "r2": "web",
            "n2": 44,
        }
        cached_miss = cache.get(f"conversations:external_issue_status:v1:{missing_issue['id']}")
        assert json.loads(cached_miss) == {"status": None}

    def test_statuses_repeat_a_github_read_that_answers_with_a_transient_graphql_error(self) -> None:
        issue = self._link({"repository": "web", "number": 42}).json()
        answers: list[dict[str, Any]] = [
            {"data": None, "errors": [{"type": "SERVICE_UNAVAILABLE", "message": "Try again later"}]},
            {"data": {"i0": {"issueOrPullRequest": {"__typename": "Issue", "state": "CLOSED", "stateReason": None}}}},
        ]

        def fake_github(_self: GitHubIntegrationBase, method: str, path: str, **kwargs: Any) -> MagicMock:
            answer = answers.pop(0)
            return MagicMock(status_code=200, json=lambda: answer)

        with patch.object(GitHubIntegrationBase, "api_request", fake_github):
            response = self.client.get(f"{self._url()}statuses/")

        assert response.json() == [
            {"reference_id": issue["id"], "category": "done", "label": "Closed", "pull_requests": []}
        ]

    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    def test_member_denied_the_integration_sees_neither_its_links_nor_their_statuses(self) -> None:
        self._link({"repository": "web", "number": 42})
        member = User.objects.create_and_join(
            self.organization, "support-agent@example.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        create_access_control(
            team_id=self.team.id, resource="integration", resource_id=str(self.github.id), access_level="none"
        )
        self.client.force_login(member)

        sent_to_github: list[str] = []

        def fake_github(_self: GitHubIntegrationBase, method: str, path: str, **kwargs: Any) -> MagicMock:
            sent_to_github.append(path)
            return MagicMock(status_code=200, json=lambda: {"data": {}})

        with patch.object(GitHubIntegrationBase, "api_request", fake_github):
            response = self.client.get(f"{self._url()}statuses/")
        listed = self.client.get(self._url())

        assert response.status_code == 200, response.json()
        assert response.json() == []
        assert sent_to_github == []
        assert listed.status_code == 200, listed.json()
        assert listed.json() == []

    @parameterized.expand(
        [
            ("forbidden", None),
            ("no_answer_in_time", requests.ConnectTimeout("GitLab did not answer")),
        ]
    )
    @patch("posthog.models.integration.gitlab.is_url_allowed", return_value=(True, None))
    def test_statuses_survive_a_failing_tracker_and_unreadable_merge_requests(
        self, _name: str, merge_requests_error: Exception | None, _is_url_allowed: MagicMock
    ) -> None:
        gitlab = Integration.objects.create(
            team=self.team,
            kind="gitlab",
            integration_id="gitlab-1",
            config={"hostname": "https://gitlab.com", "project_id": 1, "path_with_namespace": "acme/app"},
            sensitive_config={"access_token": "token"},
        )
        self._link({"repository": "web", "number": 42})
        gitlab_issue = self._link({"issue_id": 7}, integration_id=gitlab.id).json()

        def fake_gitlab(method: str, hostname: str, path: str, access_token: str, **kwargs: Any) -> MagicMock:
            if path.endswith("/closed_by"):
                if merge_requests_error is not None:
                    raise merge_requests_error
                return MagicMock(status_code=403, text="insufficient_scope")
            return MagicMock(status_code=200, json=lambda: [{"iid": 7, "state": "closed", "merge_requests_count": 2}])

        with (
            patch.object(GitHubIntegrationBase, "api_request", side_effect=ConnectionError("GitHub is down")),
            patch.object(GitLabIntegration, "_request", side_effect=fake_gitlab),
        ):
            response = self.client.get(f"{self._url()}statuses/")

        assert response.status_code == 200, response.json()
        assert response.json() == [
            {"reference_id": gitlab_issue["id"], "category": "done", "label": "Closed", "pull_requests": []}
        ]

    @patch("posthog.models.integration.gitlab.is_url_allowed", return_value=(True, None))
    def test_statuses_stop_asking_trackers_when_the_read_runs_out_of_time(self, _is_url_allowed: MagicMock) -> None:
        gitlab = Integration.objects.create(
            team=self.team,
            kind="gitlab",
            integration_id="gitlab-1",
            config={"hostname": "https://gitlab.com", "project_id": 1, "path_with_namespace": "acme/app"},
            sensitive_config={"access_token": "token"},
        )
        github_issue = self._link({"repository": "web", "number": 42}).json()
        gitlab_issue = self._link({"issue_id": 7}, integration_id=gitlab.id).json()
        clock = [1000.0]
        allowed_seconds: list[tuple[str, float]] = []

        def fake_github(_self: GitHubIntegrationBase, method: str, path: str, **kwargs: Any) -> MagicMock:
            allowed_seconds.append(("github", kwargs["timeout"]))
            clock[0] += 7
            answer = {"data": {"i0": {"issueOrPullRequest": {"__typename": "Issue", "state": "OPEN"}}}}
            return MagicMock(status_code=200, json=lambda: answer)

        def fake_gitlab(method: str, hostname: str, path: str, access_token: str, **kwargs: Any) -> MagicMock:
            allowed_seconds.append((path.rsplit("/", 1)[-1], kwargs["timeout"]))
            clock[0] += 4
            return MagicMock(status_code=200, json=lambda: [{"iid": 7, "state": "closed", "merge_requests_count": 2}])

        with (
            patch(
                "products.conversations.backend.services.external_issue_status.monotonic",
                side_effect=lambda: clock[0],
            ),
            patch.object(GitHubIntegrationBase, "api_request", fake_github),
            patch.object(GitLabIntegration, "_request", side_effect=fake_gitlab),
        ):
            response = self.client.get(f"{self._url()}statuses/")

        assert response.json() == [
            {"reference_id": github_issue["id"], "category": "open", "label": "Open", "pull_requests": []},
            {"reference_id": gitlab_issue["id"], "category": "done", "label": "Closed", "pull_requests": []},
        ]
        assert allowed_seconds == [("github", 4.0), ("issues", 3.0)]
