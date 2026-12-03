import hmac
import json
import hashlib
from datetime import UTC, datetime
from typing import Any

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import call, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.ingress.contracts import WebhookDelivery
from posthog.ingress.dispatch.loading import reset_consumer_registry
from posthog.models import Team

from products.signals.backend.facade.github import (
    PULL_REQUEST_STATE_REREAD_DELAY_SECONDS,
    accept_github_issue_comment,
    refresh_pull_request_review_decisions,
    update_pull_request_assignments,
)
from products.signals.backend.models import SignalReportPullRequest


class TestRefreshPullRequestReviewDecisions(SimpleTestCase):
    @patch("products.signals.backend.tasks.refresh_pull_request_review_decision.delay")
    @patch("products.signals.backend.facade.github.installation_team_ids", return_value=[1, 2])
    def test_enqueues_remaining_teams_after_one_failure(self, _team_ids, enqueue) -> None:
        enqueue.side_effect = [RuntimeError("queue unavailable"), None]

        refresh_pull_request_review_decisions(
            {
                "repository": {"full_name": "example/app"},
                "pull_request": {"number": 42},
            }
        )

        assert enqueue.call_args_list == [
            call(team_id=1, repository="example/app", pr_number=42),
            call(team_id=2, repository="example/app", pr_number=42),
        ]


class TestUpdatePullRequestAssignments(BaseTest):
    @patch("products.signals.backend.tasks.refresh_linked_pull_request_state.apply_async")
    def test_state_webhook_rereads_github_for_teams_that_store_the_pull_request(self, reread) -> None:
        url = "https://github.com/example/app/pull/42"
        SignalReportPullRequest.objects.for_team(self.team.id).create(
            team=self.team, repository="example/app", number=42, url=url, state="draft"
        )
        other_team = Team.objects.create(organization=self.organization)

        with (
            patch(
                "products.signals.backend.facade.github.installation_team_ids",
                return_value=[self.team.id, other_team.id],
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            update_pull_request_assignments(
                {
                    "repository": {"full_name": "Example/App"},
                    "pull_request": {"number": 42, "html_url": url},
                },
                "draft",
            )

        reread.assert_called_once_with(args=(self.team.id, url), countdown=PULL_REQUEST_STATE_REREAD_DELAY_SECONDS)


_LAST_TOUCHED = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
_COMMENTED_AT = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
_WEBHOOK_SECRET = "test-posthog-app-secret"


def _comment_payload(
    *, action: str = "created", author_type: str = "User", on_pull_request: bool = True, number: int = 42
) -> dict[str, Any]:
    issue: dict[str, Any] = {"number": number, "html_url": f"https://github.com/example/app/pull/{number}"}
    if on_pull_request:
        issue["pull_request"] = {"url": f"https://api.github.com/repos/example/app/pulls/{number}"}
    return {
        "action": action,
        "installation": {"id": 99},
        "repository": {"full_name": "Example/App"},
        "issue": issue,
        "comment": {"user": {"login": "maintainer", "type": author_type}},
    }


def _comment_delivery(**payload_fields: Any) -> WebhookDelivery:
    return WebhookDelivery(
        provider="github",
        app="posthog",
        delivery_id="delivery-comment",
        event_type="issue_comment",
        payload=_comment_payload(**payload_fields),
        received_at=_COMMENTED_AT,
        context={},
    )


class TestRecordPullRequestComment(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.other_team = Team.objects.create(organization=self.organization)
        for team in (self.team, self.other_team):
            pull_requests = SignalReportPullRequest.objects.for_team(team.id)
            pull_requests.create(
                team=team, repository="example/app", number=42, url="https://github.com/example/app/pull/42"
            )
            pull_requests.update(updated_at=_LAST_TOUCHED)
        patcher = patch("products.signals.backend.pull_requests.installation_team_ids", return_value=[self.team.id])
        self.installation_team_ids = patcher.start()
        self.addCleanup(patcher.stop)

    def _last_touched(self, team: Team) -> datetime:
        return SignalReportPullRequest.objects.for_team(team.id).get(repository="example/app", number=42).updated_at

    @parameterized.expand(
        [
            ("comment_from_a_person", {}, True),
            ("comment_from_a_bot", {"author_type": "Bot"}, False),
            ("comment_on_an_issue_with_the_same_number", {"on_pull_request": False}, False),
            ("edited_comment", {"action": "edited"}, False),
            ("comment_on_another_pull_request", {"number": 43}, False),
        ]
    )
    def test_only_a_new_comment_from_a_person_counts_as_pull_request_activity(
        self, _name: str, payload_fields: dict[str, Any], counts: bool
    ) -> None:
        with time_machine.travel(_COMMENTED_AT, tick=False):
            accept_github_issue_comment(_comment_delivery(**payload_fields))

        assert self._last_touched(self.team) == (_COMMENTED_AT if counts else _LAST_TOUCHED)
        assert self._last_touched(self.other_team) == _LAST_TOUCHED

    def test_comment_reaches_the_project_through_one_of_its_environments(self) -> None:
        environment = Team.objects.create(organization=self.organization, parent_team=self.team)
        self.installation_team_ids.return_value = [environment.id]

        with time_machine.travel(_COMMENTED_AT, tick=False):
            accept_github_issue_comment(_comment_delivery())

        assert self._last_touched(self.team) == _COMMENTED_AT
        assert self._last_touched(self.other_team) == _LAST_TOUCHED

    def _serve_the_github_endpoint(self) -> None:
        # The registry is cached for the process and the dedup marks sit in the cache; both would
        # otherwise carry another test's state into this one.
        reset_consumer_registry()
        cache.clear()
        self.addCleanup(reset_consumer_registry)
        self.addCleanup(cache.clear)
        # The other products' comment consumers run on the same delivery and read their own tables.
        for target in (
            "products.commands.backend.facade.api.accept_issue_comment",
            "products.conversations.backend.facade.api.accept_github_event",
            "products.workflows.backend.facade.api.accept_github_event",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post_comment_delivery(self) -> int:
        body = json.dumps(_comment_payload()).encode("utf-8")
        signature = "sha256=" + hmac.new(_WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
        with override_settings(GITHUB_WEBHOOK_SECRET=_WEBHOOK_SECRET), time_machine.travel(_COMMENTED_AT, tick=False):
            response = self.client.post(
                "/webhooks/github",
                data=body,
                content_type="application/json",
                headers={
                    "X-GitHub-Event": "issue_comment",
                    "X-GitHub-Delivery": "delivery-comment",
                    "X-Hub-Signature-256": signature,
                },
            )
        return response.status_code

    def test_issue_comment_delivery_on_the_github_endpoint_reaches_the_pull_request(self) -> None:
        self._serve_the_github_endpoint()

        assert self._post_comment_delivery() == 202
        assert self._last_touched(self.team) == _COMMENTED_AT

    def test_redelivery_records_the_comment_after_the_first_write_failed(self) -> None:
        self._serve_the_github_endpoint()
        self.installation_team_ids.side_effect = RuntimeError("database unavailable")
        self._post_comment_delivery()
        assert self._last_touched(self.team) == _LAST_TOUCHED

        self.installation_team_ids.side_effect = None
        self._post_comment_delivery()

        assert self._last_touched(self.team) == _COMMENTED_AT
