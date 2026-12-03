import json
from uuid import UUID

import pytest
from unittest.mock import Mock, patch

from django.test import override_settings

import httpx

from products.signals.backend.agent_runtime import AgentRuntime
from products.signals.backend.github_identity import history_agent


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
    member_id = UUID(int=175)
    rows.append({"id": str(member_id), "name": "River Example"})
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
            assert str(member_id) not in evidence
            assert json.loads(evidence)["input_sections"]["unlinked_posthog_members"]["count"] == len(rows)
            return _reply("query_history", {"kind": "authors", "repository": "example/widgets"})
        if evidence == "River Example":
            return _reply("query_history", {"kind": "commits", "repository": "example/widgets", "author": evidence})
        if evidence.startswith("widgets/ changed by "):
            return _reply(
                "read_matching_inputs",
                {"section": "unlinked_posthog_members", "search": evidence.removeprefix("widgets/ changed by ")},
            )
        return _reply(
            "submit_matches",
            {"matches": [{"github_login": "river", "organization_member_id": json.loads(evidence)["id"]}]},
        )

    with patch.object(
        httpx.AsyncHTTPTransport, "handle_async_request", side_effect=httpx.MockTransport(respond).handle_async_request
    ):
        answer = history_agent.run_history_agent(
            team_id=123,
            instructions="Match authors.",
            matching_inputs=matching_inputs,
            history=history,
        )

    assert [match.organization_member_id for match in answer.matches] == [member_id]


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
            return _reply(
                "submit_matches", {"matches": [{"github_login": "river", "organization_member_id": ["ambiguous"]}]}
            )
        if len(body["messages"]) > 2 and failure == "oversized_final":
            return _reply(
                "submit_matches",
                {"matches": [{"github_login": "river", "reason": "a" * history_agent.MAX_ANSWER_BYTES}]},
            )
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
            team_id=123, instructions="Match authors.", matching_inputs="{}", history=history
        )


def test_refuses_a_gateway_credential_that_cannot_redact_generation_content() -> None:
    with override_settings(AI_GATEWAY_API_KEY="phe_scoped"), pytest.raises(history_agent.GatewayNotConfiguredError):
        history_agent.run_history_agent(
            team_id=123,
            instructions="Match authors.",
            matching_inputs="{}",
            history=Mock(repositories=()),
        )


@pytest.mark.parametrize(
    "check,keep_proposed",
    [
        ("attributed", True),
        ("other_account", False),
        ("wrong_sha", False),
        ("no_changed_paths", False),
        ("skip", False),
    ],
)
def test_shared_name_members_need_history_from_their_own_github_account(check: str, keep_proposed: bool) -> None:
    repository, sha, other_sha = "example/widgets", "a" * 40, "b" * 40
    proposed_member, exact_member, role = UUID(int=1), UUID(int=2), UUID(int=3)
    evidence = history_agent.MatchEvidence(
        commit_logins={(repository, sha): "river", (repository, other_sha): "another"},
        shared_name_members=frozenset({str(proposed_member), str(exact_member)}),
        exact_email_members={"confirmed": str(exact_member), "river": str(exact_member)},
    )
    proposed = {
        "matches": [
            {"github_login": "@RIVER", "organization_member_id": str(proposed_member)},
            {"github_login": "confirmed", "organization_member_id": str(exact_member)},
        ],
        "teams": [{"provider_organization_id": "example", "slug": "web", "matched_role_id": str(role)}],
    }
    history = Mock(repositories=(repository,))
    history.log.return_value = "Different aliases share the same author name"

    def show_commit(repo: str, commit_sha: str, *, timeout_seconds: int) -> str:
        assert repo == repository and 0 < timeout_seconds <= history_agent.RUN_SECONDS
        assert check in {"attributed", "other_account", "no_changed_paths"}
        assert commit_sha == (other_sha if check == "other_account" else sha)
        return "" if check == "no_changed_paths" else "products/widgets/models.py"

    history.show_commit = show_commit

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        if len(messages) == 2:
            return _reply("query_history", {"repository": repository, "kind": "commits"})
        if len(messages) == 6:
            assert messages[-1]["role"] == "tool"
            assert "river" in messages[-1]["content"] and "kind=contributor" in messages[-1]["content"]
            if check != "skip":
                return _reply(
                    "query_history",
                    {
                        "repository": repository,
                        "kind": "contributor",
                        "github_login": "another" if check == "other_account" else "river",
                        "sha": other_sha if check in {"wrong_sha", "other_account"} else sha,
                    },
                )
        assert len(messages) <= 8
        return _reply("submit_matches", proposed)

    with patch.object(
        httpx.AsyncHTTPTransport, "handle_async_request", side_effect=httpx.MockTransport(respond).handle_async_request
    ):
        answer = history_agent.run_history_agent(
            team_id=123,
            instructions="Match people and teams.",
            matching_inputs="{}",
            history=history,
            evidence=evidence,
        )

    assert [m.organization_member_id for m in answer.matches] == (
        [proposed_member, exact_member] if keep_proposed else [exact_member]
    )
    assert [t.matched_role_id for t in answer.teams] == [role]


@pytest.mark.parametrize(
    "invalid",
    [
        {"kind": "contributor", "github_login": "unsupported"},
        {"kind": "contributor", "github_login": "unsupported", "sha": "not-a-sha"},
        {"kind": "commits", "sha": "a" * 40},
    ],
)
def test_invalid_followup_preserves_verified_matches_without_crediting_another_account(invalid: dict) -> None:
    repository, sha = "example/widgets", "a" * 40
    valid, other = UUID(int=1), UUID(int=2)
    history = Mock(repositories=(repository,))
    reads = []

    def show_commit(repo: str, commit_sha: str, *, timeout_seconds: int) -> str:
        reads.append((repo, commit_sha))
        return "widgets/views.py"

    history.show_commit = show_commit
    history.log.side_effect = AssertionError("Invalid selector reached Git")
    evidence = history_agent.MatchEvidence(
        commit_logins={(repository, sha): "river"},
        shared_name_members=frozenset({str(valid), str(other)}),
        exact_email_members={},
    )
    proposed = {
        "matches": [
            {"github_login": "river", "organization_member_id": str(valid)},
            {"github_login": "unsupported", "organization_member_id": str(other)},
        ]
    }

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        if len(messages) == 2:
            return _reply(
                "query_history", {"kind": "contributor", "repository": repository, "github_login": "river", "sha": sha}
            )
        if len(messages) == 4:
            assert messages[-1]["content"] == "widgets/views.py"
            return _reply("query_history", {"repository": repository, **invalid})
        if len(messages) == 6:
            assert "abstain" in messages[-1]["content"]
        else:
            assert len(messages) == 8
            assert "unsupported" in messages[-1]["content"] and "river" not in messages[-1]["content"]
        return _reply("submit_matches", proposed)

    with patch.object(
        httpx.AsyncHTTPTransport, "handle_async_request", side_effect=httpx.MockTransport(respond).handle_async_request
    ):
        answer = history_agent.run_history_agent(
            team_id=123, instructions="Match people.", matching_inputs="{}", history=history, evidence=evidence
        )

    assert reads == [(repository, sha)]
    assert [(m.github_login, m.organization_member_id) for m in answer.matches] == [("river", valid)]
