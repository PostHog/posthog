import json

import pytest
from unittest.mock import Mock, patch

from django.test import override_settings

import httpx
from pydantic import BaseModel

from products.signals.backend.agent_runtime import AgentRuntime
from products.signals.backend.github_identity import history_agent


class Verdict(BaseModel):
    author: str


@pytest.fixture(autouse=True)
def gateway():
    with (
        override_settings(AI_GATEWAY_URL="https://gateway.example.com/v1", AI_GATEWAY_API_KEY="phs_test"),
        patch.object(history_agent, "resolve_agent_runtime", return_value=AgentRuntime()),
    ):
        yield


def _reply(name: str, arguments: dict, call_id: str = "call_1") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "test",
            "object": "chat.completion",
            "created": 1,
            "model": "research",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(arguments)},
                            }
                        ],
                    },
                }
            ],
        },
    )


def test_agent_investigates_using_observed_results_and_searches_a_large_directory() -> None:
    rows = [{"id": f"member-{number}", "name": "Unrelated"} for number in range(4000)]
    rows.append({"id": "member-z", "name": "River Example"})
    matching_inputs = json.dumps({"github_organization": "example", "unlinked_posthog_members": rows})
    history = Mock(repositories=("example/widgets",))
    history.shortlog.return_value = "River Example"
    history.log.side_effect = lambda repo, path, *, author, timeout_seconds: f"widgets/ changed by {author}"

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/router/chat/completions"
        assert request.headers["Authorization"] == "Bearer phs_test"
        assert request.headers["X-PostHog-Privacy-Mode"] == "true"
        assert request.headers["X-PostHog-Obo"] == "123"
        assert request.headers["X-PostHog-Distinct-Id"] == "team-123"
        assert json.loads(request.headers["X-PostHog-Properties"]) == {
            "team_id": "123",
            "ai_agent_name": "github_identity",
            "ai_stage": "custom_agent",
            "ai_product": "signals_custom_agent",
        }
        payload = json.loads(request.content)
        assert payload["model"].startswith("claude")
        assert payload["tool_choice"] == "auto"
        messages = payload["messages"]
        evidence = messages[-1]["content"]
        if len(messages) == 2:
            assert "member-z" not in evidence
            assert json.loads(evidence)["input_sections"]["unlinked_posthog_members"]["count"] == len(rows)
            return _reply("query_history", {"kind": "authors", "repository": "example/widgets"})
        if evidence == "River Example":
            return _reply("query_history", {"kind": "commits", "repository": "example/widgets", "author": evidence})
        if evidence.startswith("widgets/ changed by "):
            return _reply(
                "read_matching_inputs",
                {"section": "unlinked_posthog_members", "search": evidence.removeprefix("widgets/ changed by ")},
            )
        return _reply("submit_matches", {"author": json.loads(evidence)["id"]})

    with patch.object(
        httpx.AsyncHTTPTransport, "handle_async_request", side_effect=httpx.MockTransport(respond).handle_async_request
    ):
        answer = history_agent.run_history_agent(
            team_id=123,
            instructions="Match authors.",
            matching_inputs=matching_inputs,
            history=history,
            output_model=Verdict,
        )

    assert answer.author == "member-z"


@pytest.mark.parametrize(
    "failure", ["outside_repository", "malformed_final", "oversized_final", "query_budget", "unknown_tool", "deadline"]
)
def test_invalid_or_over_budget_investigations_return_no_result(monkeypatch, failure: str) -> None:
    history = Mock(repositories=("example/widgets",))

    def shortlog(repository: str, *, timeout_seconds: int) -> str:
        assert repository == "example/widgets"
        assert failure != "deadline"
        assert 0 < timeout_seconds <= history_agent.RUN_SECONDS
        return "River"

    history.shortlog = shortlog
    monkeypatch.setattr(history_agent, "MAX_QUERIES", 2)

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert len(body["messages"]) <= 6
        if failure == "outside_repository":
            return _reply("query_history", {"kind": "authors", "repository": "another/private"})
        if failure == "unknown_tool":
            return _reply("run_command", {"command": "git status"})
        if failure == "deadline":
            monkeypatch.setattr(history_agent, "monotonic", lambda: float("inf"))
        if len(body["messages"]) > 2 and failure == "malformed_final":
            return _reply("submit_matches", {"author": ["ambiguous"]})
        if len(body["messages"]) > 2 and failure == "oversized_final":
            return _reply("submit_matches", {"author": "a" * history_agent.MAX_ANSWER_BYTES})
        return _reply("query_history", {"kind": "authors", "repository": "example/widgets"})

    with (
        patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            side_effect=httpx.MockTransport(respond).handle_async_request,
        ),
        pytest.raises((ValueError, TimeoutError)),
    ):
        history_agent.run_history_agent(
            team_id=123, instructions="Match authors.", matching_inputs="{}", history=history, output_model=Verdict
        )


def test_refuses_a_gateway_credential_that_cannot_redact_generation_content() -> None:
    with override_settings(AI_GATEWAY_API_KEY="phe_scoped"), pytest.raises(history_agent.GatewayNotConfiguredError):
        history_agent.run_history_agent(
            team_id=123,
            instructions="Match authors.",
            matching_inputs="{}",
            history=Mock(repositories=()),
            output_model=Verdict,
        )
