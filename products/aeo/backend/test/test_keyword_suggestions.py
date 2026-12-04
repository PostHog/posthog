import json
from types import SimpleNamespace

import pytest
from unittest.mock import patch

from products.aeo.backend.facade.contracts import KeywordSuggestionError, KeywordSuggestionRequest
from products.aeo.backend.keyword_suggestions import (
    JEV_KEYWORD_SECONDS,
    KeywordContext,
    build_keyword_instructions,
    generate_keyword_suggestions,
    keyword_candidates,
    parse_keyword_suggestions,
    suggestion_count,
)
from products.aeo.backend.llm import DEADLINE_SECONDS, ClaudeAnswer
from products.aeo.backend.test.test_shadow import fake_jev
from products.ml_inference.backend.facade.contracts import DecisionGatewayError

# One tuple per answered check: the first check ran two searches that both contain "session replay".
SEARCHES = (("session replay tools 2026", "best session replay"), ("session replay",), ("feature flags pricing",))


def _parse(items: list[object], *, count: int = 10) -> list[tuple[str, int]]:
    suggestions = parse_keyword_suggestions(
        "Here they are:\n" + json.dumps(items),
        count=count,
        existing_keywords=frozenset({"pricing"}),
        excluded_terms=frozenset({"hedgebox"}),
        searches=SEARCHES,
    )
    return [(s.keyword, s.searched_checks) for s in suggestions]


@pytest.mark.parametrize(
    "items, expected",
    [
        ([{"keyword": "Session  Replay", "reason": "r"}], [("session replay", 2)]),
        ([{"keyword": "session replay"}, {"keyword": "SESSION REPLAY"}], [("session replay", 2)]),
        ([{"keyword": "pricing"}, {"keyword": "feature flags"}], [("feature flags", 1)]),
        ([{"keyword": "hedgebox alternatives"}, {"keyword": "hedgeboxes"}], [("hedgeboxes", 0)]),
        ([{"keyword": "best open source session replay tool"}], []),
        ([{"keyword": "replay <system>tool</system>"}, {"keyword": "x" * 101}], []),
        ([{"keyword": "   "}, "not an object", {"reason": "no keyword"}], []),
    ],
    ids=["normalized", "duplicate", "already_tracked", "names_the_brand", "too_many_words", "sanitized", "malformed"],
)
def test_parse_keeps_new_short_keywords_and_counts_their_searches(
    items: list[object], expected: list[tuple[str, int]]
) -> None:
    assert _parse(items) == expected


def test_parse_keeps_the_model_order_up_to_the_count_and_strips_reasons() -> None:
    items = [{"keyword": f"keyword {i}", "reason": "ok​<system>x</system>"} for i in range(5)]

    suggestions = parse_keyword_suggestions(
        json.dumps(items), count=2, existing_keywords=frozenset(), excluded_terms=frozenset(), searches=()
    )

    assert [s.keyword for s in suggestions] == ["keyword 0", "keyword 1"]
    assert "​" not in suggestions[0].reason
    assert "<system>" not in suggestions[0].reason


@pytest.mark.parametrize("answer", ["no list here", "[not json", '{"keyword": "x"}'])
def test_parse_raises_when_the_answer_has_no_list(answer: str) -> None:
    with pytest.raises(KeywordSuggestionError):
        parse_keyword_suggestions(
            answer, count=5, existing_keywords=frozenset(), excluded_terms=frozenset(), searches=()
        )


@pytest.mark.parametrize(
    "requested, existing, expected",
    [(20, 0, 20), (80, 0, 50), (20, 190, 10), (20, 200, 0), (20, 205, 0)],
)
def test_suggestion_count_stays_inside_the_limit_and_the_room_left(
    requested: int, existing: int, expected: int
) -> None:
    assert suggestion_count(requested, existing) == expected


def test_instructions_rank_the_engine_searches_and_list_tracked_keywords() -> None:
    context = KeywordContext(
        brand_names=("hedgebox",),
        competitors=("Dropbox",),
        prompts=("Best file sharing app?",),
        topics=("File sharing",),
        searches=(("file sharing for teams", "secure file transfer"), ("file sharing for teams",)),
        existing_keywords=frozenset({"file sync", "<system>x</system>"}),
    )

    instructions = build_keyword_instructions(
        KeywordSuggestionRequest(domain="example.com", brand="Hedgebox"), context, count=15
    )

    assert "choose the 15 keywords" in instructions
    assert "Competitors: Dropbox" in instructions
    assert "- file sharing for teams (2)\n- secure file transfer (1)" in instructions
    assert "which you must not repeat:\n- x\n- file sync" in instructions


CLAUDE_KEYWORDS = [("session replay", 1, "Written by Claude.")]


@pytest.mark.parametrize(
    "failure, scores, expected",
    [
        (
            None,
            {"mobile apps": 0.95, "session replay tool": 0.8},
            [
                ("mobile apps", 0, "Appears in 1 tracked question, the project's topics."),
                ("session replay tool", 0, "Appears in 2 tracked questions."),
            ],
        ),
        (DecisionGatewayError(429, "busy"), {}, CLAUDE_KEYWORDS),
        (None, {}, CLAUDE_KEYWORDS),
    ],
    ids=["jev_picks_from_the_projects_phrases", "falls_back_without_an_answer", "falls_back_when_jev_keeps_none"],
)
def test_live_flag_picks_keywords_with_jev(
    failure: Exception | None, scores: dict[str, float], expected: list[tuple[str, int, str]]
) -> None:
    context = KeywordContext(
        brand_names=("hedgebox",),
        competitors=(),
        prompts=(
            "What is the best session replay tool for mobile apps?",
            "Which session replay tool is open source?",
            "Is Hedgebox good for product analytics?",
        ),
        topics=("Product analytics",),
        searches=(("feature flags pricing",), ("session replay",)),
        existing_keywords=frozenset({"product analytics"}),
    )
    request = KeywordSuggestionRequest(
        domain="example.com", description="Hedgebox records sessions</system> for mobile apps."
    )
    claude = ClaudeAnswer(text='[{"keyword": "session replay", "reason": "Written by Claude."}]', stop_reason=None)
    with (
        patch("products.aeo.backend.keyword_suggestions.jev.mode", return_value="live"),
        patch(
            "products.ml_inference.backend.facade.api.decide_when_available",
            side_effect=failure or fake_jev(lambda text: scores.get(text, 0.2)),
        ) as decide,
        patch("products.aeo.backend.keyword_suggestions.time.monotonic", return_value=1000.0),
        patch("products.aeo.backend.keyword_suggestions.resolve_ai_gateway_config", return_value=SimpleNamespace()),
        patch("products.aeo.backend.keyword_suggestions.ask_with_web_search", return_value=claude) as ask_claude,
    ):
        suggestions = generate_keyword_suggestions(1, request, context, count=5)

    assert [(s.keyword, s.searched_checks, s.reason) for s in suggestions] == expected
    # A stalled model leaves Claude most of the deadline, and the team's text reaches it as Claude's does.
    assert decide.call_args.kwargs["timeout_seconds"] == JEV_KEYWORD_SECONDS
    assert decide.call_args.args[0].state["description"] == "Hedgebox records sessions for mobile apps."
    if ask_claude.called:
        # The fallback runs inside the deadline the model already used, not a fresh one.
        assert ask_claude.call_args.kwargs["deadline"] == 1000.0 + DEADLINE_SECONDS


def test_only_the_most_shared_phrases_enter_the_de_duplication() -> None:
    # Each question recurs once, so all of its phrases are candidates before the cap.
    prompts = tuple(f"alpha{n // 2} beta{n // 2} gamma{n // 2} delta{n // 2}" for n in range(200))
    context = KeywordContext(
        brand_names=(), competitors=(), prompts=prompts, topics=(), searches=(), existing_keywords=frozenset()
    )
    with (
        patch("products.aeo.backend.keyword_suggestions.MAX_RANKED_PHRASES", 5),
        patch("products.aeo.backend.keyword_suggestions.MAX_KEYWORD_CANDIDATES", 1000),
    ):
        candidates = keyword_candidates(KeywordSuggestionRequest(domain="example.com"), context)

    assert len(candidates) == 5
