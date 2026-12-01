import json
from urllib.parse import parse_qs, urlparse

import pytest
from unittest.mock import patch

from django.core import signing

from posthog.models.integration import Integration

from products.mcp_store.backend.facade.contracts import UnconnectedTeamTool
from products.slack_app.backend.api import _handle_connect_tool_skip
from products.slack_app.backend.logic.connect_tool import (
    CONNECT_OFFERED_EVENT,
    CONNECT_RESOLVED_EVENT,
    CONNECT_TOOL_SKIP_ACTION_ID,
    offer_tool_connections,
    read_connected_state,
)
from products.slack_app.backend.services.workspace_integrations import (
    get_workspace_integration,
    require_workspace_integration,
)
from products.slack_app.backend.tests.conftest import SLACK_TEAM_ID, SLACK_USER_ID
from products.slack_app.backend.tests.helpers import action_ids

CONNECT_TOOL = "products.slack_app.backend.logic.connect_tool"
CAPTURE = "products.slack_app.backend.analytics.ph_background_capture"
THREAD_LINK = "https://example.slack.com/archives/C1/p1000"
TEAM_TOOLS = [
    UnconnectedTeamTool(template_id="t-linear", name="Linear", connects_with_oauth=True),
    UnconnectedTeamTool(template_id="t-notion", name="Notion", connects_with_oauth=True),
    UnconnectedTeamTool(template_id="t-jira", name="Jira", connects_with_oauth=False),
]


def _captured(capture_factory, event: str) -> list[dict]:
    return [c.kwargs["properties"] for c in capture_factory.return_value.call_args_list if c.kwargs["event"] == event]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "flag_on, text, offered_tools",
    [
        # Notion is named too, but one tool goes out at a time, because its connection resumes the task.
        (True, "summarize the open Linear issues and the Notion spec", ["Linear"]),
        (True, "why did signups drop last week?", []),
        (False, "summarize the open Linear issues", []),
    ],
)
def test_offers_a_connect_link_only_for_named_tools_the_person_can_connect(
    flag_on: bool, text: str, offered_tools: list[str], org_team_user
) -> None:
    _, team, user = org_team_user
    row = Integration.objects.create(
        team=team, kind="slack", integration_id=SLACK_TEAM_ID, sensitive_config={"access_token": "xoxb-test"}
    )
    integration = require_workspace_integration(row.id, SLACK_TEAM_ID)

    with (
        patch(f"{CONNECT_TOOL}.is_slack_app_connect_tool_from_chat_enabled", return_value=flag_on),
        patch(f"{CONNECT_TOOL}.team_tools_not_connected", return_value=TEAM_TOOLS),
        patch(CAPTURE) as capture,
        patch("posthog.models.integration.slack.WebClient") as web_client,
    ):
        web_client.return_value.chat_getPermalink.return_value = {"permalink": THREAD_LINK}
        offered = offer_tool_connections(
            integration,
            channel="C1",
            thread_ts="1.0",
            slack_user_id=SLACK_USER_ID,
            user_id=user.id,
            text=text,
            workflow_id="wf-1",
        )

    assert offered is bool(offered_tools)
    post = web_client.return_value.chat_postEphemeral
    if not offered_tools:
        post.assert_not_called()
        return
    blocks = post.call_args.kwargs["blocks"]
    buttons = blocks[1]["elements"]
    assert [button["text"]["text"] for button in buttons[:-1]] == [f"Connect {name}" for name in offered_tools]
    assert action_ids(blocks) == [CONNECT_TOOL_SKIP_ACTION_ID]
    # The button goes through a login page first, because the MCP store API answers 401 without a session.
    connect = urlparse(buttons[0]["url"])
    assert connect.path == "/complete/slack-tool-connect/"
    state = read_connected_state(parse_qs(connect.query)["state"][0])
    assert state == {
        "workflow_id": "wf-1",
        "slack_team_id": SLACK_TEAM_ID,
        "integration_id": row.id,
        "slack_user_id": SLACK_USER_ID,
        "channel": "C1",
        "return_url": THREAD_LINK,
        "team_id": team.id,
        "template_id": "t-linear",
    }
    # The workflow id joins the offer to its outcome, so an offer with no outcome is a timeout.
    [offer] = _captured(capture, CONNECT_OFFERED_EVENT)
    assert (offer["workflow_id"], offer["template_id"]) == ("wf-1", "t-linear")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "query, return_url, legacy_state, resumes, location, outcome",
    [
        ("oauth_complete=true", THREAD_LINK, False, True, THREAD_LINK, "connected"),
        (
            "oauth_complete=true",
            None,
            False,
            True,
            f"https://slack.com/app_redirect?team={SLACK_TEAM_ID}&channel=C1",
            "connected",
        ),
        ("oauth_error=true", THREAD_LINK, False, False, THREAD_LINK, "connect_failed"),
        ("forged", THREAD_LINK, False, False, "/", None),
        # An offer posted before the state carried the integration still resumes, without an event.
        ("oauth_complete=true", THREAD_LINK, True, True, THREAD_LINK, None),
    ],
)
def test_the_connection_callback_resumes_only_a_connected_run_and_returns_to_the_thread(
    query: str,
    return_url: str | None,
    legacy_state: bool,
    resumes: bool,
    location: str,
    outcome: str | None,
    client,
    org_team_user,
    workspace_integration,
) -> None:
    _, _, user = org_team_user
    client.force_login(user)
    state_payload = {"workflow_id": "wf-1", "slack_team_id": SLACK_TEAM_ID, "channel": "C1", "return_url": return_url}
    if not legacy_state:
        state_payload |= {
            "integration_id": workspace_integration.id,
            "slack_user_id": SLACK_USER_ID,
            "template_id": "t-1",
        }
    state = signing.dumps(state_payload, salt="slack_app_connect_tool" if query != "forged" else "another_salt")

    with (
        patch("products.slack_app.backend.views.slack_tool_connected.resume_mention_workflow") as resume,
        patch(CAPTURE) as capture,
    ):
        response = client.get(f"/complete/slack-tool-connected/?state={state}&{query}")

    assert response.status_code == 302 and response["Location"] == location
    assert resume.called is resumes
    resolved = _captured(capture, CONNECT_RESOLVED_EVENT)
    assert [(event["outcome"], event["workflow_id"], event["template_id"]) for event in resolved] == (
        [(outcome, "wf-1", "t-1")] if outcome else []
    )


@pytest.mark.django_db
@pytest.mark.parametrize("logged_in", [True, False])
def test_the_connect_button_logs_in_then_starts_the_tool_oauth(logged_in: bool, client, org_team_user) -> None:
    _, team, user = org_team_user
    if logged_in:
        client.force_login(user)
    state = signing.dumps(
        {"workflow_id": "wf-1", "slack_team_id": "T1", "channel": "C1", "team_id": team.id, "template_id": "t-1"},
        salt="slack_app_connect_tool",
    )

    response = client.get(f"/complete/slack-tool-connect/?state={state}")

    location = urlparse(response["Location"])
    if not logged_in:
        assert response.status_code == 302 and "login" in location.path
        return
    assert location.path == f"/api/projects/{team.id}/mcp_server_installations/authorize/"
    query = parse_qs(location.query)
    assert query["template_id"] == ["t-1"]
    assert parse_qs(urlparse(query["return_path"][0]).query)["state"] == [state]


@pytest.mark.django_db
def test_a_failed_attribution_lookup_still_returns_the_person_to_the_thread(client, org_team_user) -> None:
    _, _, user = org_team_user
    client.force_login(user)
    state = signing.dumps(
        {"workflow_id": "wf-1", "slack_team_id": SLACK_TEAM_ID, "channel": "C1", "return_url": THREAD_LINK},
        salt="slack_app_connect_tool",
    )

    with (
        patch("products.slack_app.backend.views.slack_tool_connected.resume_mention_workflow") as resume,
        patch(f"{CONNECT_TOOL}.get_workspace_integration", side_effect=RuntimeError("database is down")),
    ):
        response = client.get(f"/complete/slack-tool-connected/?state={state}&oauth_complete=true")

    assert response.status_code == 302 and response["Location"] == THREAD_LINK
    resume.assert_called_once_with("wf-1")


@pytest.mark.django_db
@pytest.mark.parametrize("lookup_fails", [False, True])
def test_continue_without_the_tool_resumes_the_run_and_removes_the_offer(
    lookup_fails: bool, workspace_integration
) -> None:
    payload = {
        "response_url": "https://hooks.slack.example/response",
        "team": {"id": SLACK_TEAM_ID},
        "user": {"id": SLACK_USER_ID},
        "actions": [
            {
                "action_id": CONNECT_TOOL_SKIP_ACTION_ID,
                "value": json.dumps(
                    {"integration_id": workspace_integration.id, "workflow_id": "wf-1", "template_id": "t-1"}
                ),
            }
        ],
    }

    with (
        patch("products.slack_app.backend.api.resume_mention_workflow") as resume,
        patch("products.slack_app.backend.api._delete_ephemeral_via_response_url") as delete,
        patch(CAPTURE) as capture,
        patch(
            f"{CONNECT_TOOL}.get_workspace_integration",
            side_effect=RuntimeError("database is down") if lookup_fails else get_workspace_integration,
        ),
    ):
        _handle_connect_tool_skip(payload)

    resume.assert_called_once_with("wf-1")
    delete.assert_called_once_with("https://hooks.slack.example/response")
    resolved = _captured(capture, CONNECT_RESOLVED_EVENT)
    assert [(event["outcome"], event["workflow_id"], event["template_id"]) for event in resolved] == (
        [] if lookup_fails else [("continued", "wf-1", "t-1")]
    )
