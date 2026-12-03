from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.core.cache import cache

from rest_framework.test import APIClient

from posthog.models import OAuthApplication, User
from posthog.models.organization import OrganizationMembership
from posthog.scopes.catalog import SLACK_USER_SCOPE
from posthog.temporal.oauth import MCP_READ_SCOPES

from products.slack_app.backend.logic.daily_focus_slack import RUN_STATE_KEY
from products.slack_app.backend.tests.conftest import SLACK_TEAM_ID, SLACK_USER_ACCESS_TOKEN, SLACK_USER_ID
from products.tasks.backend.facade.testing import create_task_run_oauth_access_token
from products.tasks.backend.models import Task, TaskRun

SLACK = "products.slack_app.backend.logic.daily_focus_slack.SlackWebClient"
RUN_SCOPES = [*MCP_READ_SCOPES, SLACK_USER_SCOPE]
SEARCH_ANSWER = {
    "ok": True,
    "results": {
        "messages": [
            {
                "author_user_id": "U2",
                "channel_id": "C1",
                "channel_name": "launches",
                "message_ts": "1700000000.000100",
                "content": "<@U123> can you check the funnel?",
                "is_author_bot": False,
                "permalink": "https://example.slack.com/archives/C1/p1700000000000100",
                "context_messages": {"before": [{"user_id": "U3", "ts": "1699999999.000100", "text": "Launch at 3"}]},
            }
        ]
    },
    "response_metadata": {"next_cursor": ""},
}
THREAD_ANSWER = {
    "ok": True,
    "messages": [
        {"user": "U2", "ts": "1700000000.000100", "text": "Launch at 3"},
        {
            "user": "U3",
            "ts": "1700000001.000100",
            "text": "Done",
            "reactions": [{"name": "eyes", "users": ["U123"], "count": 1}],
        },
    ],
    "has_more": False,
}


@pytest.fixture
def daily_focus_run(org_team_user, workspace_integration, link_user):
    """Builds a live daily focus run bound to the linked Slack person, and returns an API client with its token."""

    def _run(
        *,
        user_scopes: str = "search:read.public",
        status: str = TaskRun.Status.IN_PROGRESS,
        state: dict[str, Any] | None = None,
        token_scopes: list[str] = RUN_SCOPES,
        link_owner: User | None = None,
    ) -> tuple[APIClient, str]:
        _, team, user = org_team_user
        link_user(link_owner or user, user_scopes=user_scopes)
        task = Task.objects.create(team=team, created_by=user, title="Daily focus", origin_product="slack")
        run = TaskRun.objects.create(
            task=task,
            team=team,
            status=status,
            state={RUN_STATE_KEY: {"slack_team_id": SLACK_TEAM_ID, "slack_user_id": SLACK_USER_ID}}
            if state is None
            else state,
        )
        app = OAuthApplication.objects.create(
            name="Sandbox",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="http://localhost:8237/callback",
            algorithm="RS256",
        )
        with (
            patch("posthog.temporal.oauth.get_sandbox_oauth_app", return_value=app),
            patch("products.tasks.backend.temporal.oauth.is_builtin_agent_enforcement_enabled", return_value=False),
        ):
            token = create_task_run_oauth_access_token(
                team_id=team.id, task_run_id=run.id, user_id=user.id, scopes=token_scopes
            )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client, f"/api/projects/{team.id}/slack/user"

    cache.clear()
    return _run


@pytest.mark.parametrize(
    "user_scopes, channel_types",
    [
        ("search:read.public", "public_channel"),
        ("search:read.public search:read.private search:read.im", "public_channel,private_channel"),
    ],
    ids=["public only", "private allowed, direct messages never"],
)
@pytest.mark.django_db
def test_a_daily_focus_run_searches_its_persons_channels_with_the_link_token(
    daily_focus_run, user_scopes, channel_types
) -> None:
    client, base = daily_focus_run(user_scopes=user_scopes)

    with (
        patch("posthoganalytics.feature_enabled", return_value=True),
        patch(SLACK) as slack,
    ):
        slack.return_value.api_call.return_value = SEARCH_ANSWER
        response = client.get(f"{base}/search/", {"query": "<@U123>", "after": 1699990000})

    assert response.status_code == 200, response.json()
    assert response.json() == {
        "messages": [
            {
                "channel_id": "C1",
                "channel_name": "launches",
                "author_user_id": "U2",
                "author_is_bot": False,
                "ts": "1700000000.000100",
                "text": "<@U123> can you check the funnel?",
                "permalink": "https://example.slack.com/archives/C1/p1700000000000100",
                "context_before": [{"user_id": "U3", "ts": "1699999999.000100", "text": "Launch at 3"}],
                "context_after": [],
            }
        ],
        "next_cursor": None,
    }
    assert slack.call_args.kwargs["token"] == SLACK_USER_ACCESS_TOKEN
    method, kwargs = slack.return_value.api_call.call_args.args[0], slack.return_value.api_call.call_args.kwargs
    assert method == "assistant.search.context"
    assert (kwargs["params"]["channel_types"], kwargs["params"]["after"]) == (channel_types, 1699990000)


@pytest.mark.parametrize(
    "case",
    ["link of another user", "run finished", "run not bound", "token without the scope", "flag off"],
)
@pytest.mark.django_db
def test_only_the_live_daily_focus_run_of_the_linked_person_reads_slack(daily_focus_run, case) -> None:
    other = None
    if case == "link of another user":
        org = OrganizationMembership.objects.first().organization  # type: ignore[union-attr]
        other = User.objects.create(email="other@example.com", distinct_id="user-2")
        OrganizationMembership.objects.create(user=other, organization=org)
    client, base = daily_focus_run(
        link_owner=other,
        status=TaskRun.Status.COMPLETED if case == "run finished" else TaskRun.Status.IN_PROGRESS,
        state={} if case == "run not bound" else None,
        token_scopes=list(MCP_READ_SCOPES) if case == "token without the scope" else RUN_SCOPES,
    )

    with (
        patch("posthoganalytics.feature_enabled", return_value=case != "flag off"),
        patch(SLACK) as slack,
    ):
        response = client.get(f"{base}/search/", {"query": "launch"})

    assert response.status_code == 403
    slack.return_value.api_call.assert_not_called()


@pytest.mark.parametrize(
    "user_scopes, expected_status",
    [("search:read.public", 403), ("search:read.public channels:history groups:history", 200)],
    ids=["no history scope", "history scope"],
)
@pytest.mark.django_db
def test_a_thread_read_needs_the_history_scope_and_returns_reactions(
    daily_focus_run, user_scopes, expected_status
) -> None:
    client, base = daily_focus_run(user_scopes=user_scopes)

    with (
        patch("posthoganalytics.feature_enabled", return_value=True),
        patch(SLACK) as slack,
    ):
        slack.return_value.api_call.return_value = THREAD_ANSWER
        response = client.get(f"{base}/thread/", {"channel_id": "C1", "ts": "1700000000.000100"})

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json()["messages"][1]["reactions"] == [{"name": "eyes", "user_ids": ["U123"], "count": 1}]
    else:
        slack.return_value.api_call.assert_not_called()


@pytest.mark.django_db
def test_a_run_stops_reading_slack_once_its_budget_is_spent(daily_focus_run) -> None:
    client, base = daily_focus_run()

    with (
        patch("posthoganalytics.feature_enabled", return_value=True),
        patch("products.slack_app.backend.logic.daily_focus_slack.MAX_SLACK_CALLS_PER_RUN", 2),
        patch(SLACK) as slack,
    ):
        slack.return_value.api_call.return_value = SEARCH_ANSWER
        statuses = [client.get(f"{base}/search/", {"query": "launch"}).status_code for _ in range(3)]

    assert statuses == [200, 200, 429]
    assert slack.return_value.api_call.call_count == 2


def test_a_slack_rate_limit_tells_the_agent_when_to_retry() -> None:
    from slack_sdk.errors import SlackApiError

    from products.slack_app.backend.facade.types import DailyFocusSlackUnavailable
    from products.slack_app.backend.logic.daily_focus_slack import DailyFocusSlackReader, search_messages

    reader = DailyFocusSlackReader(task_id="task", access_token="xoxp", scopes=frozenset({"search:read.public"}))
    limited = MagicMock(headers={"Retry-After": "30"})
    limited.get.return_value = "ratelimited"
    cache.clear()

    with patch(SLACK) as slack, pytest.raises(DailyFocusSlackUnavailable) as raised:
        slack.return_value.api_call.side_effect = SlackApiError("ratelimited", limited)
        search_messages(reader, query="launch", after=None, cursor=None)

    assert raised.value.retry_after == 30
