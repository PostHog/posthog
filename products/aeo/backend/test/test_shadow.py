import time
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from products.aeo.backend import jev, shadow
from products.aeo.backend.tasks.tasks import shadow_aeo_competitors_task
from products.ml_inference.backend.facade.contracts import (
    DEFAULT_DECISION_MODEL,
    DecisionRequest,
    DecisionResult,
    NoulAnswer,
)


def fake_jev(score: Callable[[str], float]) -> Callable[[DecisionRequest], DecisionResult]:
    def decide(request: DecisionRequest, timeout_seconds: float | None = None) -> DecisionResult:
        # The state holds the team's questions and brands, which the gateway must not record.
        assert request.privacy_mode
        assert isinstance(request.state, dict)
        items = next(value for value in request.state.values() if isinstance(value, dict))
        answers = {key: NoulAnswer(probability=score(str(items[key]))) for key in request.questions}
        return DecisionResult(model=request.model, answers=dict(answers), input_tokens=10)

    return decide


TRACE_ID = "5d9c3a1e-2b4f-4c6d-8e7f-0a1b2c3d4e5f"
SITE = {"site": "example.com", "brand": "Example"}
PAYLOAD = {
    "trace_id": TRACE_ID,
    "site": SITE,
    "brands": [{"name": "Lantern", "domain": "lantern.example.org"}, {"name": "Dev", "domain": "dev.to"}],
    "live_model": shadow.HEURISTIC,
    "live": {"lantern.example.org": True, "dev.to": True},
}


def test_shadow_captures_one_generation_per_model_with_the_decision_per_brand() -> None:
    claude = MagicMock()
    claude.messages.create.return_value = SimpleNamespace(
        content=[SimpleNamespace(type="text", text='[{"domain": "lantern.example.org", "competitor": true}]')],
        usage=SimpleNamespace(input_tokens=500, output_tokens=40),
    )
    with (
        patch(
            "products.ml_inference.backend.facade.api.decide_when_available",
            side_effect=fake_jev(lambda text: 0.9 if text.startswith("Lantern") else 0.2),
        ),
        patch("products.aeo.backend.shadow.build_anthropic_client", return_value=claude) as build,
        patch("products.aeo.backend.shadow.capture_ai_internal_for_team") as capture,
    ):
        shadow.run(1, PAYLOAD)

    # The prompt holds the team's site and brands, which the gateway must not record.
    assert build.call_args.kwargs["privacy_mode"] is True
    events = [call.kwargs["properties"] for call in capture.call_args_list]
    assert [(e["aeo_role"], e["$ai_model"], e["aeo_decisions"]) for e in events] == [
        ("live", "heuristic", {"lantern.example.org": True, "dev.to": True}),
        ("shadow", DEFAULT_DECISION_MODEL, {"lantern.example.org": True, "dev.to": False}),
        ("shadow", "claude-sonnet-5", {"lantern.example.org": True, "dev.to": False}),
    ]
    assert {e["$ai_trace_id"] for e in events} == {TRACE_ID}
    assert events[1]["$ai_output_choices"][0]["content"][1] == {"domain": "dev.to", "competitor": False, "p": 0.2}
    assert (events[2]["$ai_input_tokens"], events[2]["$ai_output_tokens"]) == (500, 40)


def test_a_model_that_fails_is_captured_as_an_error_and_the_others_still_are() -> None:
    with (
        patch("products.ml_inference.backend.facade.api.decide_when_available", side_effect=TimeoutError),
        patch("products.aeo.backend.shadow.build_anthropic_client", side_effect=RuntimeError),
        patch("products.aeo.backend.shadow.capture_ai_internal_for_team") as capture,
    ):
        shadow.run(1, PAYLOAD)

    events = [call.kwargs["properties"] for call in capture.call_args_list]
    assert [(e["aeo_role"], e["$ai_is_error"], e.get("$ai_error")) for e in events] == [
        ("live", False, None),
        ("shadow", True, "TimeoutError"),
        ("shadow", True, "RuntimeError"),
    ]


def test_a_cache_failure_never_fails_the_read_that_queues_a_shadow_run() -> None:
    cache = MagicMock()
    cache.add.side_effect = ConnectionError
    cache.delete.side_effect = ConnectionError
    with patch("products.aeo.backend.shadow.caches", {shadow.SUGGESTION_CACHE_ALIAS: cache}):
        shadow.queue(1, SITE, [jev.BrandInput(name="Dev", domain="dev.to")], shadow.HEURISTIC, {})


def test_a_passed_deadline_stops_before_asking_the_model() -> None:
    with (
        patch("products.ml_inference.backend.facade.api.decide_when_available") as decide,
        pytest.raises(TimeoutError),
    ):
        jev.competitor_probabilities(
            1, SITE, [jev.BrandInput(name="Dev", domain="dev.to")], role="live", deadline=time.monotonic()
        )
    assert not decide.called


class TestShadowTask(BaseTest):
    def test_a_run_queued_before_ai_approval_was_revoked_asks_no_model(self) -> None:
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        with (
            patch("posthog.ph_client.posthoganalytics.get_feature_flag", return_value="shadow"),
            patch("products.ml_inference.backend.facade.api.decide_when_available") as decide,
            patch("products.aeo.backend.shadow.build_anthropic_client") as build,
            patch("products.aeo.backend.shadow.capture_ai_internal_for_team") as capture,
        ):
            shadow_aeo_competitors_task(self.team.id, PAYLOAD)

        assert (decide.called, build.called, capture.called) == (False, False, False)
