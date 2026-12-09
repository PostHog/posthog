from typing import Literal

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.models.integration.github import GitHubIssueState, GitHubLinkedPullRequest, GitHubPullRequestState
from posthog.models.integration.gitlab import GitLabClosingMergeRequest, GitLabIssueState
from posthog.models.integration.jira import JiraIssueStatus
from posthog.models.integration.linear import LinearIssueState

from products.conversations.backend.services.external_issue_status import (
    ExternalIssueStatus,
    github_issue_status,
    github_pull_request_status,
    gitlab_issue_status,
    jira_issue_status,
    linear_issue_status,
)


def _github_pull_request(
    state: Literal["open", "closed", "merged"], *, is_draft: bool = False
) -> GitHubLinkedPullRequest:
    return GitHubLinkedPullRequest(
        repository="web",
        number=9,
        title="Fix checkout",
        url="https://github.com/acme/web/pull/9",
        state=state,
        is_draft=is_draft,
    )


def _gitlab_merge_request(
    state: Literal["opened", "closed", "locked", "merged"], *, draft: bool = False
) -> GitLabClosingMergeRequest:
    return GitLabClosingMergeRequest(
        iid=9,
        title="Fix checkout",
        web_url="https://gitlab.com/acme/app/-/merge_requests/9",
        state=state,
        draft=draft,
    )


class TestExternalIssueStatus(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "github_open",
                github_issue_status(GitHubIssueState(state="open", state_reason=None, pull_requests=())),
                "open",
                "Open",
            ),
            (
                "github_reopened",
                github_issue_status(GitHubIssueState(state="open", state_reason="reopened", pull_requests=())),
                "open",
                "Open",
            ),
            (
                "github_completed",
                github_issue_status(GitHubIssueState(state="closed", state_reason="completed", pull_requests=())),
                "done",
                "Closed",
            ),
            (
                "github_closed_without_reason",
                github_issue_status(GitHubIssueState(state="closed", state_reason=None, pull_requests=())),
                "done",
                "Closed",
            ),
            (
                "github_not_planned",
                github_issue_status(GitHubIssueState(state="closed", state_reason="not_planned", pull_requests=())),
                "canceled",
                "Closed as not planned",
            ),
            (
                "github_duplicate",
                github_issue_status(GitHubIssueState(state="closed", state_reason="duplicate", pull_requests=())),
                "canceled",
                "Closed as duplicate",
            ),
            (
                "github_pull_request_draft",
                github_pull_request_status(
                    GitHubPullRequestState(state="open", is_draft=True, review_decision="review_required")
                ),
                "open",
                "Draft",
            ),
            (
                "github_pull_request_open_without_reviews",
                github_pull_request_status(GitHubPullRequestState(state="open", is_draft=False, review_decision=None)),
                "in_progress",
                "Open",
            ),
            (
                "github_pull_request_review_required",
                github_pull_request_status(
                    GitHubPullRequestState(state="open", is_draft=False, review_decision="review_required")
                ),
                "in_progress",
                "Review required",
            ),
            (
                "github_pull_request_changes_requested",
                github_pull_request_status(
                    GitHubPullRequestState(state="open", is_draft=False, review_decision="changes_requested")
                ),
                "in_progress",
                "Changes requested",
            ),
            (
                "github_pull_request_approved",
                github_pull_request_status(
                    GitHubPullRequestState(state="open", is_draft=False, review_decision="approved")
                ),
                "in_progress",
                "Approved",
            ),
            (
                "github_pull_request_merged",
                github_pull_request_status(
                    GitHubPullRequestState(state="merged", is_draft=False, review_decision="approved")
                ),
                "done",
                "Merged",
            ),
            (
                "github_pull_request_closed",
                github_pull_request_status(GitHubPullRequestState(state="closed", is_draft=True, review_decision=None)),
                "canceled",
                "Closed",
            ),
            (
                "gitlab_opened",
                gitlab_issue_status(GitLabIssueState(state="opened", merge_requests_count=0), []),
                "open",
                "Open",
            ),
            (
                "gitlab_closed",
                gitlab_issue_status(GitLabIssueState(state="closed", merge_requests_count=0), []),
                "done",
                "Closed",
            ),
            ("linear_triage", linear_issue_status(LinearIssueState(name="Triage", type="triage")), "open", "Triage"),
            ("linear_backlog", linear_issue_status(LinearIssueState(name="Icebox", type="backlog")), "open", "Icebox"),
            (
                "linear_started",
                linear_issue_status(LinearIssueState(name="In review", type="started")),
                "in_progress",
                "In review",
            ),
            (
                "linear_completed",
                linear_issue_status(LinearIssueState(name="Shipped", type="completed")),
                "done",
                "Shipped",
            ),
            (
                "linear_canceled",
                linear_issue_status(LinearIssueState(name="Won't do", type="canceled")),
                "canceled",
                "Won't do",
            ),
            (
                "linear_duplicate",
                linear_issue_status(LinearIssueState(name="Duplicate", type="duplicate")),
                "canceled",
                "Duplicate",
            ),
            ("jira_new", jira_issue_status(JiraIssueStatus(name="To do", category_key="new")), "open", "To do"),
            (
                "jira_indeterminate",
                jira_issue_status(JiraIssueStatus(name="In review", category_key="indeterminate")),
                "in_progress",
                "In review",
            ),
            ("jira_done", jira_issue_status(JiraIssueStatus(name="Released", category_key="done")), "done", "Released"),
            (
                "jira_no_category",
                jira_issue_status(JiraIssueStatus(name="Parked", category_key="undefined")),
                "open",
                "Parked",
            ),
        ]
    )
    def test_tracker_state_maps_to_category_and_label(
        self, _name: str, status: ExternalIssueStatus, category: str, label: str
    ) -> None:
        assert (status.category.value, status.label) == (category, label)

    @parameterized.expand(
        [
            (
                "github_open",
                github_issue_status(
                    GitHubIssueState(state="open", state_reason=None, pull_requests=(_github_pull_request("open"),))
                ),
                "open",
            ),
            (
                "github_draft",
                github_issue_status(
                    GitHubIssueState(
                        state="open", state_reason=None, pull_requests=(_github_pull_request("open", is_draft=True),)
                    )
                ),
                "draft",
            ),
            (
                "github_merged",
                github_issue_status(
                    GitHubIssueState(
                        state="closed", state_reason="completed", pull_requests=(_github_pull_request("merged"),)
                    )
                ),
                "merged",
            ),
            (
                "github_closed_draft",
                github_issue_status(
                    GitHubIssueState(
                        state="open", state_reason=None, pull_requests=(_github_pull_request("closed", is_draft=True),)
                    )
                ),
                "closed",
            ),
            (
                "gitlab_opened",
                gitlab_issue_status(
                    GitLabIssueState(state="opened", merge_requests_count=1), [_gitlab_merge_request("opened")]
                ),
                "open",
            ),
            (
                "gitlab_draft",
                gitlab_issue_status(
                    GitLabIssueState(state="opened", merge_requests_count=1),
                    [_gitlab_merge_request("opened", draft=True)],
                ),
                "draft",
            ),
            (
                "gitlab_locked",
                gitlab_issue_status(
                    GitLabIssueState(state="opened", merge_requests_count=1), [_gitlab_merge_request("locked")]
                ),
                "open",
            ),
            (
                "gitlab_merged",
                gitlab_issue_status(
                    GitLabIssueState(state="closed", merge_requests_count=1), [_gitlab_merge_request("merged")]
                ),
                "merged",
            ),
            (
                "gitlab_closed",
                gitlab_issue_status(
                    GitLabIssueState(state="opened", merge_requests_count=1), [_gitlab_merge_request("closed")]
                ),
                "closed",
            ),
        ]
    )
    def test_pull_request_state(self, _name: str, status: ExternalIssueStatus, state: str) -> None:
        assert [pull_request.state.value for pull_request in status.pull_requests] == [state]
