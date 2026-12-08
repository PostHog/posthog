import json
import time
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import requests
import responses
from parameterized import parameterized

from posthog.egress.dataforseo.transport import DataForSEOEgressBudgetExhausted
from posthog.models.organization import Organization
from posthog.models.team import Team

from products.aeo.backend.dataforseo import (
    ENDPOINTS,
    LiveResult,
    _without_highlights,
    answer_markdown,
    build_engine,
    parse_ai_overview,
    parse_llm_responses,
    post_live,
    source_urls,
)
from products.aeo.backend.engine_settings import list_engine_settings, update_engine_setting
from products.aeo.backend.engines import (
    CHATGPT_APP,
    ENGINE_SPECS,
    GEMINI_APP,
    GEMINI_NO_SEARCH,
    GOOGLE_AI_MODE,
    GOOGLE_AI_OVERVIEW,
    MAX_ANSWER_TEXT_LENGTH,
    PERPLEXITY_API,
    RevocableEngine,
    _ThreadSessions,
)
from products.aeo.backend.facade.contracts import EngineNotFoundError, EngineSettingUpdate
from products.aeo.backend.models import AEOCitationCheck
from products.aeo.backend.runner import revoke_closed_engines, run_citation_checks
from products.aeo.backend.seeding import PromptCandidate, upsert_prompts
from products.aeo.backend.test.factories import create_own_brand

GATEWAY_CONFIG = SimpleNamespace(url="https://gw.test/v1", api_key="k")
# The DataForSEO host the transport pins; the tests assert the exact URL that goes out.
DATAFORSEO_API_URL = "https://api.dataforseo.com"

PATH = "/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced"
URL = f"{DATAFORSEO_API_URL}{PATH}"
RESULT = {"markdown": "An answer.", "sources": []}


def envelope(
    status_code: int = 20000,
    status_message: str = "Ok.",
    *,
    result: list[dict[str, Any]] | None = None,
    cost: float = 0.004,
    top_status_code: int = 20000,
) -> dict[str, Any]:
    """DataForSEO's response shape: a 200 whose envelope and task each carry their own status."""
    return {
        "version": "0.1.20261204",
        "status_code": top_status_code,
        "status_message": "Ok." if top_status_code == 20000 else "Authentication failed.",
        "cost": cost,
        "tasks_count": 1,
        "tasks_error": 0 if status_code == 20000 else 1,
        "tasks": [
            {
                "id": "12051200-0000-0000-0000-000000000000",
                "status_code": status_code,
                "status_message": status_message,
                "cost": cost,
                "result_count": len(result or []),
                "data": {},
                "result": result,
            }
        ],
    }


@pytest.fixture(autouse=True)
def dataforseo_account() -> Iterator[None]:
    # A budget no test can spend, so the shared limiter neither sheds nor paces these calls.
    with (
        override_settings(
            DATAFORSEO_LOGIN="login",
            DATAFORSEO_PASSWORD="password",
            DATAFORSEO_EGRESS_PER_MINUTE_BUDGET=1_000_000,
            DATAFORSEO_EGRESS_HOURLY_BUDGET=1_000_000,
        ),
        patch("products.aeo.backend.dataforseo.DATAFORSEO_BACKOFF", MagicMock()),
    ):
        yield


@parameterized.expand(
    [
        ("answered", [{"json": envelope(result=[RESULT])}], LiveResult(result=RESULT, cost_usd=0.004), 1),
        (
            "task_error_keeps_its_cost",
            [{"json": envelope(40210, "Insufficient funds.", cost=0)}],
            LiveResult(cost_usd=0.0, error="dataforseo_40210"),
            1,
        ),
        (
            "envelope_error",
            [{"json": envelope(top_status_code=40100, cost=0)}],
            LiveResult(cost_usd=0.0, error="dataforseo_40100"),
            1,
        ),
        (
            "too_many_simultaneous_requests_retries",
            [{"json": envelope(40209, "Too many simultaneous queries.", cost=0)}, {"json": envelope(result=[RESULT])}],
            LiveResult(result=RESULT, cost_usd=0.004),
            2,
        ),
        (
            "rate_limit_until_the_attempts_run_out",
            [{"json": envelope(40202, "The rate-limit per minute has been exceeded.", cost=0)}] * 3,
            LiveResult(cost_usd=0.0, error="dataforseo_40202"),
            3,
        ),
        (
            "search_engine_error_retries",
            [{"json": envelope(40101, "Internal SE Server Error.", cost=0)}, {"json": envelope(result=[RESULT])}],
            LiveResult(result=RESULT, cost_usd=0.004),
            2,
        ),
        (
            "http_throttle_retries",
            [{"status": 429, "body": "busy"}, {"json": envelope(result=[RESULT])}],
            LiveResult(result=RESULT, cost_usd=0.004),
            2,
        ),
        # A 504 can follow a live task that ran and was billed, so it is not sent again.
        ("gateway_timeout_is_not_retried", [{"status": 504, "body": "timeout"}], LiveResult(error="http_504"), 1),
        ("server_error_is_not_retried", [{"status": 500, "body": "error"}], LiveResult(error="http_500"), 1),
        ("unavailable_is_not_retried", [{"status": 503, "body": "busy"}], LiveResult(error="http_503"), 1),
        ("not_json", [{"body": "<html>"}], LiveResult(error="invalid_response: the body is not JSON"), 1),
        ("timeout_is_not_retried", [{"body": requests.ReadTimeout("read timed out")}], None, 1),
    ]
)
def test_post_live_reads_dataforseo_statuses(
    _name: str, answers: list[dict[str, Any]], expected: LiveResult | None, calls: int
) -> None:
    with (
        responses.RequestsMock() as dataforseo,
        patch("products.aeo.backend.dataforseo.DATAFORSEO_BACKOFF") as backoff,
    ):
        for answer in answers:
            dataforseo.add(responses.POST, URL, **answer)

        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

        assert len(dataforseo.calls) == calls
    # Every worker waits out each throttled answer, longer on each attempt, before the next one goes out.
    assert [call.args[0] for call in backoff.pause.call_args_list] == [10 * 2**attempt for attempt in range(calls - 1)]
    if expected is None:
        assert live == LiveResult(error="ReadTimeout")
    else:
        assert live == expected


def test_post_live_retries_a_call_the_egress_budget_shed_then_gives_up() -> None:
    with (
        patch(
            "products.aeo.backend.dataforseo.dataforseo_request",
            side_effect=DataForSEOEgressBudgetExhausted("spent"),
        ) as request,
        patch("products.aeo.backend.dataforseo.DATAFORSEO_BACKOFF") as backoff,
        patch("products.aeo.backend.dataforseo.time.sleep") as sleep,
    ):
        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

    assert request.call_count == 3
    # PostHog's own budget shed the call, so only this worker waits, and no other worker is held back.
    assert [call.args[0] for call in sleep.call_args_list] == [10, 20]
    backoff.pause.assert_not_called()
    assert live == LiveResult(error="egress_budget_exhausted: PostHog's DataForSEO budget is spent")


def test_post_live_gives_up_at_once_when_the_shared_budget_frees_too_late() -> None:
    with (
        responses.RequestsMock() as dataforseo,
        patch("products.aeo.backend.dataforseo.pace_seconds_dataforseo", return_value=3600.0),
        patch("products.aeo.backend.dataforseo.time.sleep") as sleep,
    ):
        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

        assert len(dataforseo.calls) == 0
    sleep.assert_not_called()
    assert live == LiveResult(error="egress_budget_exhausted: PostHog's DataForSEO budget is spent")


def test_post_live_sends_nothing_once_the_engine_is_turned_off_during_a_wait() -> None:
    turned_off = iter([False, True])
    with responses.RequestsMock() as dataforseo:
        dataforseo.add(responses.POST, URL, json=envelope(40209, "Too many simultaneous queries.", cost=0))

        live = post_live(
            PATH,
            {"keyword": "q"},
            _ThreadSessions(trust_env=False),
            team_id=str(uuid.uuid4()),
            turned_off=lambda: next(turned_off),
        )

        assert len(dataforseo.calls) == 1
    assert live == LiveResult(error="engine_turned_off: the engine was turned off during the run")


def test_post_live_reads_a_status_that_is_not_a_number_as_a_failed_call() -> None:
    body = envelope(result=[RESULT])
    body["tasks"][0]["status_code"] = [40209]
    with responses.RequestsMock() as dataforseo:
        dataforseo.add(responses.POST, URL, json=body)

        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

    assert live.result is None and live.error is not None and live.error.startswith("dataforseo_None")


@override_settings(DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET=1)
def test_a_project_past_its_daily_dataforseo_budget_makes_no_call() -> None:
    team_id, other_team_id = str(uuid.uuid4()), str(uuid.uuid4())
    sessions = _ThreadSessions(trust_env=False)
    with responses.RequestsMock() as dataforseo:
        dataforseo.add(responses.POST, URL, json=envelope(result=[RESULT]))

        first = post_live(PATH, {"keyword": "q"}, sessions, team_id=team_id)
        second = post_live(PATH, {"keyword": "q"}, sessions, team_id=team_id)
        other = post_live(PATH, {"keyword": "q"}, sessions, team_id=other_team_id)

        assert len(dataforseo.calls) == 2
    assert first.error is None and other.error is None
    assert second == LiveResult(error="team_budget_exhausted: the project's daily DataForSEO budget is spent")


@parameterized.expand([("one_call_a_day", 1, 1), ("no_calls_a_day", 0, 0)])
def test_every_request_that_goes_out_costs_the_project_one_call(_name: str, daily_calls: int, sent: int) -> None:
    with (
        override_settings(DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET=daily_calls),
        responses.RequestsMock(assert_all_requests_are_fired=False) as dataforseo,
    ):
        dataforseo.add(responses.POST, URL, json=envelope(40209, "Too many simultaneous queries.", cost=0))
        dataforseo.add(responses.POST, URL, json=envelope(result=[RESULT]))

        live = post_live(PATH, {"keyword": "q"}, _ThreadSessions(trust_env=False), team_id=str(uuid.uuid4()))

        assert len(dataforseo.calls) == sent
    assert live == LiveResult(error="team_budget_exhausted: the project's daily DataForSEO budget is spent")


def test_a_dataforseo_check_without_a_project_makes_no_call() -> None:
    with responses.RequestsMock() as dataforseo:
        check = build_engine(CHATGPT_APP).run("q?", trace_id="trace-1", custom_properties={})

        assert len(dataforseo.calls) == 0
    assert check.error is not None and check.error.startswith("no_team")


# A prompt with the characters DataForSEO would otherwise decode, `%` and `+`.
PRIVACY_PROMPT = "Is 100% uptime + backups worth it for a design studio?"
ENCODED_PRIVACY_PROMPT = "Is 100%25 uptime %2B backups worth it for a design studio?"
KEYWORD_TASK = {"keyword": ENCODED_PRIVACY_PROMPT, "location_code": 2840, "language_code": "en"}


@parameterized.expand(
    [
        (
            CHATGPT_APP,
            "/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced",
            {**KEYWORD_TASK, "force_web_search": True},
        ),
        (GOOGLE_AI_MODE, "/v3/serp/google/ai_mode/live/advanced", KEYWORD_TASK),
        (GEMINI_APP, "/v3/ai_optimization/gemini/llm_scraper/live/advanced", KEYWORD_TASK),
        (
            GOOGLE_AI_OVERVIEW,
            "/v3/serp/google/organic/live/advanced",
            {**KEYWORD_TASK, "load_async_ai_overview": True},
        ),
        (
            PERPLEXITY_API,
            "/v3/ai_optimization/perplexity/llm_responses/live",
            {"user_prompt": PRIVACY_PROMPT, "model_name": "sonar", "web_search_country_iso_code": "US"},
        ),
    ]
)
def test_a_dataforseo_engine_sends_only_the_prompt_and_the_market(engine: str, path: str, task: dict[str, Any]) -> None:
    with responses.RequestsMock() as dataforseo:
        dataforseo.add(responses.POST, f"{DATAFORSEO_API_URL}{path}", json=envelope(result=[RESULT]))

        build_engine(engine).run(
            PRIVACY_PROMPT,
            trace_id="trace-1",
            custom_properties={"team_id": "4242", "aeo_prompt_id": "prompt-1", "aeo_run_id": "run-1"},
        )

        sent = dataforseo.calls[0].request
    assert json.loads(sent.body) == [task]
    assert not [header for header in sent.headers if header.lower().startswith("x-")]


@parameterized.expand(
    [
        (
            "dataforseo_error_keeps_its_cost",
            CHATGPT_APP,
            "q?",
            envelope(40203, "The cost limit has been exceeded.", cost=0),
            "dataforseo_40203",
            1,
            0.0,
        ),
        (
            "result_without_an_answer_keeps_its_cost",
            CHATGPT_APP,
            "q?",
            envelope(result=[{"markdown": "", "sources": None}]),
            "no_answer",
            1,
            0.004,
        ),
        ("prompt_longer_than_the_engine_takes", GOOGLE_AI_MODE, "q" * 701, None, "prompt_too_long", 0, None),
        ("prompt_longer_than_perplexity_takes", PERPLEXITY_API, "q" * 501, None, "prompt_too_long", 0, None),
        (
            "perplexity_reply_in_an_unexpected_shape_keeps_its_cost",
            PERPLEXITY_API,
            "q?",
            envelope(result=[{"items": [{"type": "message", "sections": 3}], "search_results": 7}]),
            "no_answer",
            1,
            0.004,
        ),
        # Organic search bills five times for a search operator, so the prompt is not sent.
        ("search_operator", GOOGLE_AI_OVERVIEW, "best storage site:example.com", None, "search_operator", 0, None),
        ("file_type_alias", GOOGLE_AI_OVERVIEW, "storage comparison ext:pdf", None, "search_operator", 0, None),
        ("related_operator", GOOGLE_AI_OVERVIEW, "related:example.com", None, "search_operator", 0, None),
        (
            "all_in_title_with_a_space",
            GOOGLE_AI_OVERVIEW,
            "allintitle: renewable energy",
            None,
            "search_operator",
            0,
            None,
        ),
        ("date_operator", GOOGLE_AI_OVERVIEW, "storage reviews before:2025", None, "search_operator", 0, None),
        ("source_operator", GOOGLE_AI_OVERVIEW, "storage source:example.com", None, "search_operator", 0, None),
        ("ai_mode_search_operator", GOOGLE_AI_MODE, "best storage site:example.com", None, "search_operator", 0, None),
        # Without a search result the reply cannot say whether Google showed an overview.
        ("overview_without_a_search_result", GOOGLE_AI_OVERVIEW, "q?", envelope(result=None), "no_result", 1, 0.004),
    ]
)
def test_a_dataforseo_check_that_did_not_answer_is_a_failed_check(
    _name: str, engine: str, prompt: str, body: dict[str, Any] | None, error: str, calls: int, cost: float | None
) -> None:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as dataforseo:
        dataforseo.add(responses.POST, f"{DATAFORSEO_API_URL}{ENDPOINTS[engine].path}", json=body or {})

        check = build_engine(engine).run(prompt, trace_id="trace-1", custom_properties={"team_id": str(uuid.uuid4())})

        assert len(dataforseo.calls) == calls
    assert check.error is not None and check.error.startswith(error)
    assert check.cost_usd == cost


@parameterized.expand([("label_with_a_colon", "Link: compare these storage tools"), ("id_in_prose", "my user id: 42")])
def test_a_colon_in_prose_is_not_a_search_operator(_name: str, prompt: str) -> None:
    with responses.RequestsMock() as dataforseo:
        dataforseo.add(
            responses.POST,
            f"{DATAFORSEO_API_URL}{ENDPOINTS[GOOGLE_AI_OVERVIEW].path}",
            json=envelope(result=[{"items": []}]),
        )

        check = build_engine(GOOGLE_AI_OVERVIEW).run(prompt, trace_id="trace-1", custom_properties={"team_id": "4242"})

        assert len(dataforseo.calls) == 1
    assert check.error is None


def test_an_overview_with_malformed_lists_parses_to_what_it_can_read() -> None:
    parsed = parse_ai_overview(
        {"items": [{"type": "ai_overview", "markdown": "An overview.", "items": [{"components": True}]}]}
    )

    assert parsed.answer_text == "An overview." and parsed.cited_urls == []


def _perplexity_answer(text: str, search_results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "items": [{"type": "message", "sections": [{"type": "text", "text": text}]}],
        "search_results": search_results,
    }


@parameterized.expand(
    [
        ("no_marker_cites_nothing", "Sparrowsync is cheapest.", [], ["https://a.example.com", "https://b.example.com"]),
        (
            "a_result_without_a_url_keeps_the_numbering",
            "Sparrowsync is cheapest[2].",
            ["https://b.example.com"],
            [None, "https://b.example.com"],
        ),
        (
            "a_result_that_is_not_a_web_link_keeps_the_numbering",
            "Sparrowsync is cheapest[1][2].",
            ["https://b.example.com"],
            ["javascript:alert(1)", "https://b.example.com"],
        ),
        (
            "a_reference_definition_is_not_a_marker",
            "See the spec[1].\n\n[2]: https://b.example.com",
            ["https://a.example.com"],
            ["https://a.example.com", "https://b.example.com"],
        ),
    ]
)
def test_perplexity_cites_only_the_results_its_markers_point_at(
    _name: str, text: str, cited: list[str], urls: list[str | None]
) -> None:
    parsed = parse_llm_responses(_perplexity_answer(text, [{"url": url} if url else {"title": "x"} for url in urls]))

    assert parsed.cited_urls == cited
    assert parsed.retrieved_urls == [url for url in urls if url and url.startswith("https://")]


def test_an_overview_cites_its_component_sources_and_drops_only_google_redirects() -> None:
    parsed = parse_ai_overview(
        {
            "items": [
                {
                    "type": "ai_overview",
                    "markdown": "An overview.",
                    "items": [
                        {
                            "references": [{"url": "https://a.example.com/1"}],
                            "components": [{"references": [{"url": "https://b.example.com/2"}]}],
                        }
                    ],
                    "references": [
                        {"url": "https://Www.Google.com/url?q=https://hidden.example.com"},
                        {"url": "https://google.example.org/url"},
                        {"url": "https://[malformed/url"},
                    ],
                }
            ]
        }
    )

    assert parsed.cited_urls == [
        "https://a.example.com/1",
        "https://b.example.com/2",
        "https://google.example.org/url",
    ]


def test_an_overview_keeps_only_the_first_fifty_cited_pages() -> None:
    references = [{"url": f"https://site{n}.example.com/page"} for n in range(60)]

    parsed = parse_ai_overview(
        {"items": [{"type": "ai_overview", "markdown": "An overview.", "references": references}]}
    )

    assert parsed.cited_urls == [f"https://site{n}.example.com/page" for n in range(50)]


def test_highlight_cleanup_takes_one_pass_over_a_long_run_of_spaces() -> None:
    text = "a" + " " * 100_000 + "b [Highlight end]."
    started = time.perf_counter()

    cleaned = _without_highlights(text)

    assert cleaned == "a b."
    assert time.perf_counter() - started < 1


def test_a_dataforseo_engine_revoked_while_it_waits_to_retry_sends_nothing_more() -> None:
    engine = build_engine(CHATGPT_APP)
    with (
        responses.RequestsMock(assert_all_requests_are_fired=False) as dataforseo,
        patch("products.aeo.backend.dataforseo.DATAFORSEO_BACKOFF") as backoff,
    ):
        backoff.pause.side_effect = lambda _seconds: engine.revoke()
        dataforseo.add(responses.POST, URL, json=envelope(40209, "Too many simultaneous queries.", cost=0))

        check = engine.run("q?", trace_id="trace-1", custom_properties={"team_id": str(uuid.uuid4())})

        assert len(dataforseo.calls) == 1
    assert check.error == "engine_turned_off: the engine was turned off during the run"


def test_once_a_projects_share_is_spent_the_engine_makes_no_more_calls_that_run() -> None:
    engine = build_engine(CHATGPT_APP)
    spent = LiveResult(error="team_budget_exhausted: the project's daily DataForSEO budget is spent")
    with patch("products.aeo.backend.dataforseo.post_live", return_value=spent) as live:
        first = engine.run("q1?", trace_id="trace-1", custom_properties={"team_id": "4242"})
        second = engine.run("q2?", trace_id="trace-2", custom_properties={"team_id": "4242"})

    assert live.call_count == 1
    assert first.error == second.error == spent.error


def test_a_dataforseo_model_name_is_cleaned_and_fits_the_model_column() -> None:
    with responses.RequestsMock() as dataforseo:
        dataforseo.add(responses.POST, URL, json=envelope(result=[{**RESULT, "model": "gpt" + "-x" * 200}]))

        check = build_engine(CHATGPT_APP).run("q?", trace_id="trace-1", custom_properties={"team_id": "4242"})

    assert check.error is None and check.model.startswith("gpt-x") and len(check.model) <= 128


def test_only_web_links_count_as_sources() -> None:
    entries = [
        {"url": "https://a.example.com"},
        {"url": "javascript:alert(1)"},
        {"url": "HTTP://b.example.com"},
        {"url": "https://outside.example\\@own.example/page"},
        {"url": "https://user@own.example/page"},
    ]

    assert source_urls(entries) == ["https://a.example.com", "HTTP://b.example.com"]


def test_an_answer_of_unclosed_image_markers_is_cut_before_its_images_are_removed() -> None:
    assert len(answer_markdown("![" * 200_000)) <= 2 * MAX_ANSWER_TEXT_LENGTH


@pytest.fixture
def team(db: None) -> Team:
    team = Team.objects.create(organization=Organization.objects.create(name="aeo dataforseo org"), name="aeo team")
    create_own_brand(team, "example.com")
    upsert_prompts(team, [PromptCandidate(text="best cloud storage?", source="manual")])
    return team


def _in_flag(on: bool):
    return patch("products.aeo.backend.engine_settings.feature_enabled_or_false", return_value=on)


@pytest.mark.parametrize(
    "flag_on, engine_on, calls",
    [
        pytest.param(False, True, 0, id="flag_off_with_the_engine_turned_on_before"),
        pytest.param(True, None, 0, id="flag_on_with_the_engine_left_at_its_default"),
        pytest.param(True, False, 0, id="flag_on_with_the_engine_turned_off"),
        pytest.param(True, True, 1, id="flag_on_with_the_engine_turned_on"),
    ],
)
def test_a_run_calls_dataforseo_only_for_an_engine_turned_on_inside_the_flag(
    team: Team, flag_on: bool, engine_on: bool | None, calls: int
) -> None:
    if engine_on is not None:
        with _in_flag(True):
            update_engine_setting(team.id, CHATGPT_APP, EngineSettingUpdate(enabled=engine_on))
    with (
        patch("products.aeo.backend.engines.resolve_ai_gateway_config", return_value=None),
        _in_flag(flag_on),
        responses.RequestsMock(assert_all_requests_are_fired=False) as dataforseo,
    ):
        dataforseo.add(
            responses.POST, f"{DATAFORSEO_API_URL}{ENDPOINTS[CHATGPT_APP].path}", json=envelope(result=[RESULT])
        )

        run_citation_checks(team)

        sent = [json.loads(call.request.body) for call in dataforseo.calls]
    assert len(sent) == calls
    assert list(AEOCitationCheck.objects.for_team(team.id).values_list("engine", flat=True)) == [CHATGPT_APP] * calls
    identifiers = {str(team.id), str(team.uuid), str(team.organization_id), "example.com"}
    assert not [value for task in sent for value in task[0].values() if str(value) in identifiers]


def test_outside_the_flag_a_dataforseo_engine_is_not_listed_and_cannot_be_turned_on(team: Team) -> None:
    with _in_flag(False):
        listed = {setting.engine for setting in list_engine_settings(team.id)}
        with pytest.raises(EngineNotFoundError):
            update_engine_setting(team.id, CHATGPT_APP, EngineSettingUpdate(enabled=True))
    with _in_flag(True):
        inside = {setting.engine: setting.enabled for setting in list_engine_settings(team.id)}

    alpha_engines = {*ENDPOINTS, GEMINI_NO_SEARCH}
    assert not listed & alpha_engines
    assert {engine: inside[engine] for engine in alpha_engines} == dict.fromkeys(alpha_engines, False)


def test_every_engine_behind_a_flag_can_be_revoked_by_a_run() -> None:
    with patch("products.aeo.backend.engines.resolve_ai_gateway_config", return_value=GATEWAY_CONFIG):
        flagged = {spec.engine: spec.build() for spec in ENGINE_SPECS if spec.feature_flag is not None}

    assert GEMINI_NO_SEARCH in flagged
    assert [engine for engine, built in flagged.items() if not isinstance(built, RevocableEngine)] == []


def test_a_run_started_by_hand_sends_nothing_without_the_organizations_ai_approval(team: Team) -> None:
    team.organization.is_ai_data_processing_approved = False
    team.organization.save(update_fields=["is_ai_data_processing_approved"])
    with responses.RequestsMock() as dataforseo:
        summary, checks = run_citation_checks(team, engines=[build_engine(GOOGLE_AI_MODE)], record=False)

        assert len(dataforseo.calls) == 0
    assert checks == [] and summary.error is not None and "not approved" in summary.error


@pytest.mark.parametrize(
    "flag_on, engine_on, organization, calls",
    [
        pytest.param(True, True, {}, 1, id="still_allowed"),
        pytest.param(False, True, {}, 0, id="flag_pulled_during_the_run"),
        pytest.param(True, False, {}, 0, id="engine_turned_off_during_the_run"),
        pytest.param(
            True,
            True,
            {"is_ai_data_processing_approved": False},
            0,
            id="ai_processing_approval_withdrawn_during_the_run",
        ),
        pytest.param(True, True, {"is_pending_deletion": True}, 0, id="organization_deleted_during_the_run"),
    ],
)
def test_a_run_stops_calling_an_engine_its_gate_closed_on(
    team: Team, flag_on: bool, engine_on: bool, organization: dict[str, bool], calls: int
) -> None:
    with _in_flag(True):
        update_engine_setting(team.id, CHATGPT_APP, EngineSettingUpdate(enabled=True))
    engine = build_engine(CHATGPT_APP)
    with _in_flag(True):
        update_engine_setting(team.id, CHATGPT_APP, EngineSettingUpdate(enabled=engine_on))
    for field, value in organization.items():
        setattr(team.organization, field, value)
    team.organization.save()

    with _in_flag(flag_on):
        revoke_closed_engines(team, [engine])
    with responses.RequestsMock(assert_all_requests_are_fired=False) as dataforseo:
        dataforseo.add(
            responses.POST, f"{DATAFORSEO_API_URL}{ENDPOINTS[CHATGPT_APP].path}", json=envelope(result=[RESULT])
        )

        check = engine.run("q?", trace_id="trace-1", custom_properties={"team_id": str(team.id)})

        assert len(dataforseo.calls) == calls
    assert (check.error is None) is bool(calls)
