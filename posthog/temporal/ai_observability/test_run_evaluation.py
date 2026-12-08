import sys
import json
import uuid
import dataclasses
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Any, Literal, cast

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import override_settings

import httpx
import openai
import posthoganalytics
from asgiref.sync import async_to_sync, sync_to_async
from google.genai import errors as genai_errors
from parameterized import parameterized
from pydantic import ValidationError as PydanticValidationError
from structlog.testing import capture_logs
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from posthog.api.capture import CaptureInternalError
from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.tasks.email import get_members_to_notify
from posthog.temporal.ai_observability.judge_attachments import AttachmentPrompt, JudgeAttachments
from posthog.temporal.ai_observability.sentiment.extraction import truncate_to_head_tail
from posthog.temporal.ai_observability.sentiment.schema import SentimentResult
from posthog.temporal.common.errors import NonReportableError
from posthog.temporal.common.posthog_client import is_expected_activity_failure
from posthog.test.anti_ssrf import mock_anti_ssrf_dns_lookup

from products.access_control.backend.models.access_control import AccessControl
from products.ai_observability.backend.llm.attachments import AttachmentPart
from products.ai_observability.backend.llm.errors import (
    RESPONSE_LIMIT_MESSAGE,
    AuthenticationError,
    ClaudeDeploymentOnAzureOpenAIError,
    ContentFilteredError,
    ContextWindowExceededError,
    ModelNotFoundError,
    ModelPermissionError,
    OutputTokenLimitError,
    ProviderConnectionError,
    ProviderRequestRejectedError,
    QuotaExceededError,
    RateLimitError,
    StructuredOutputParseError,
    UnsupportedModelError,
)
from products.ai_observability.backend.models.evaluation_config import EvaluationConfig
from products.ai_observability.backend.models.evaluation_directories import EvaluationDirectory
from products.ai_observability.backend.models.evaluations import Evaluation
from products.ai_observability.backend.models.provider_keys import LLMProviderKey
from products.ai_observability.backend.text_repr.formatters import EVENT_TEXT_MAX_CHARS
from products.ai_observability.backend.text_repr.formatters.media_blocks import MediaBlock

from . import run_evaluation as run_evaluation_module
from .evaluation_errors import (
    MAX_STATUS_REASON_DETAIL_LENGTH,
    require_user_error_spec,
    status_reason_detail_for_terminal_user_error,
    terminal_user_error_result_from_application_error,
)
from .evaluation_event_io import GenerationNotFoundError, hydrate_event_reference
from .evaluation_llm_judge import (
    BACKFILL_ACTIVITY_RETRY_POLICY,
    LLM_JUDGE_RETRY_POLICY,
    NumericWithNAEvalResult,
    TransientJudgeError,
    _build_errored_trace_result,
    _build_output_limit_skip_result,
    call_llm_judge,
    get_output_type_config,
    run_generation_llm_judge,
)
from .evaluation_types import GENERATION_NOT_FOUND, build_generation_not_found_result, build_skipped_evaluation_result
from .evaluation_workflow_activities import (
    LocalEvaluationOutcome,
    backfill_verdict_timestamp,
    build_evaluation_event_properties,
    capture_evaluation_run_usage,
    emit_internal_telemetry_activity,
)
from .metrics import EvalsMetricsInterceptor
from .run_evaluation import (
    BooleanEvalResult,
    BooleanWithNAEvalResult,
    EmitEvaluationEventInputs,
    EmitInternalTelemetryInputs,
    EvaluationActivityResult,
    ExecuteLLMJudgeInputs,
    RunEvaluationInputs,
    RunEvaluationWorkflow,
    RunLocalEvaluationInputs,
    SendEvaluationDisabledEmailInputs,
    WorkflowResult,
    compact_backfill_result,
    disable_evaluation_activity,
    emit_evaluation_event_activity,
    execute_hog_eval_activity,
    execute_llm_judge_activity,
    execute_sentiment_eval_activity,
    extract_event_tools,
    fetch_evaluation_activity,
    run_hog_eval,
    run_local_evaluation_activity,
    send_evaluation_disabled_email_activity,
)
from .run_trace_evaluation import EmitTraceEvaluationEventInputs, emit_trace_evaluation_event_activity


@pytest.mark.asyncio
@pytest.mark.parametrize("skipped", [False, True])
@pytest.mark.parametrize(
    "target,evaluation_type,result",
    [
        (target, evaluation_type, result)
        for target in ["generation", "trace", "session"]
        for evaluation_type in ["hog", "llm_judge"]
        for result in [
            {"result_type": "boolean", "verdict": True},
            {"result_type": "numeric", "score": 123.45},
            {"result_type": "categorical", "categories": ["private_key"]},
        ]
    ]
    + [
        ("generation", "sentiment", {"result_type": "sentiment", "sentiment_score": 0.9, "sentiment_label": "positive"})
    ],
)
async def test_execution_telemetry_covers_output_types(
    target: str, evaluation_type: str, result: EvaluationActivityResult, skipped: bool
) -> None:
    evaluation = {"id": "test-evaluation", "name": "Example evaluation", "evaluation_type": evaluation_type}
    result = {**result, "skipped": skipped, "reasoning": "Private content"}
    model_usage = {
        "model": "example-model",
        "provider": "example-provider",
        "input_tokens": 42,
        "output_tokens": 8,
        "total_tokens": 50,
    }
    if skipped:
        if evaluation_type == "sentiment":
            result = {"result_type": "sentiment", "reasoning": "No user messages", "skipped": True}
        else:
            result = build_skipped_evaluation_result(
                output_type=result["result_type"], allows_na=False, reasoning="Private content", skip_reason="example"
            )
    elif evaluation_type == "llm_judge":
        result.update(
            {
                "model": "example-model",
                "provider": "example-provider",
                "input_tokens": 42,
                "output_tokens": 8,
                "total_tokens": 50,
            }
        )
    module = "posthog.temporal.ai_observability.evaluation_workflow_activities"
    with (
        override_settings(SITE_URL="https://example.com"),
        patch(f"{module}.Team.objects.filter") as teams,
        patch("posthog.tasks.usage_report.get_ph_client") as capture,
        patch(f"{module}.capture_ai_internal_for_team"),
        patch("posthog.temporal.ai_observability.run_trace_evaluation.capture_ai_internal_for_team"),
    ):
        teams.return_value.values_list.return_value.get.return_value = "test-org"
        if target == "generation":
            await emit_evaluation_event_activity(
                EmitEvaluationEventInputs(
                    evaluation=evaluation,
                    event_data=create_mock_event_data(1),
                    result=result,
                    start_time=datetime(2026, 9, 1, tzinfo=UTC),
                )
            )
        else:
            await emit_trace_evaluation_event_activity(
                EmitTraceEvaluationEventInputs(
                    evaluation=evaluation,
                    team_id=1,
                    trace_id="example-trace",
                    distinct_id="example-user",
                    session_id=None,
                    result=result,
                    start_time=datetime(2026, 9, 1, tzinfo=UTC),
                    target=target,
                    ai_session_id="example-session",
                )
            )
        if not skipped and (target != "generation" or evaluation_type == "llm_judge"):
            capture.assert_not_called()
            await emit_internal_telemetry_activity(
                EmitInternalTelemetryInputs(evaluation=evaluation, team_id=1, result=result)
            )

    capture.assert_called_once_with(sync_mode=True, max_retries=1, timeout=5, disabled=True)
    capture.return_value.flush.assert_called_once_with()
    capture.return_value.capture.assert_called_once_with(
        distinct_id="org-test-org",
        event="llm analytics evaluation executed",
        properties={
            "evaluation_id": "test-evaluation",
            "team_id": 1,
            **(model_usage if evaluation_type == "llm_judge" and not skipped else {}),
            **({"verdict": result["verdict"]} if "verdict" in result and not skipped else {}),
            "result_type": result["result_type"],
            "status": "skipped" if skipped else "completed",
        },
        groups={"organization": "test-org", "instance": "https://example.com"},
    )


@pytest.mark.parametrize("model_called", [False, True])
def test_skipped_usage_only_includes_actual_model_metadata(model_called: bool) -> None:
    result = (
        _build_output_limit_skip_result(
            False, is_byok=False, key_id=None, provider="example-provider", model="example-model"
        )
        if model_called
        else _build_errored_trace_result(False)
    )
    module = "posthog.temporal.ai_observability.evaluation_workflow_activities"
    with patch(f"{module}.Team.objects.filter"), patch("posthog.tasks.usage_report.get_ph_client") as capture:
        capture_evaluation_run_usage({"id": "test-evaluation", "evaluation_type": "llm_judge"}, result, team_id=1)

    assert capture.return_value.capture.call_args.kwargs["properties"] == {
        "evaluation_id": "test-evaluation",
        "team_id": 1,
        "result_type": "boolean",
        "status": "skipped",
        **({"model": "example-model", "provider": "example-provider"} if model_called else {}),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["telemetry", "generation", "trace", "session"])
@pytest.mark.parametrize("failure", ["lookup", "capture"])
async def test_usage_failure_preserves_activity_behavior(target: str, failure: str) -> None:
    module = "posthog.temporal.ai_observability.evaluation_workflow_activities"
    with (
        patch(f"{module}.Team.objects.filter") as teams,
        patch("posthog.tasks.usage_report.get_ph_client") as capture,
        patch(f"{module}.capture_ai_internal_for_team") as generation_capture,
        patch("posthog.temporal.ai_observability.run_trace_evaluation.capture_ai_internal_for_team") as trace_capture,
    ):
        failing_call = teams if failure == "lookup" else capture.return_value.capture
        failing_call.side_effect = RuntimeError("telemetry unavailable")
        evaluation = {"id": "test-evaluation", "name": "Example evaluation", "evaluation_type": "hog"}
        result: EvaluationActivityResult = {"result_type": "numeric", "skipped": True, "reasoning": "Example"}
        if target == "telemetry":
            with pytest.raises(RuntimeError, match="telemetry unavailable"):
                await emit_internal_telemetry_activity(
                    EmitInternalTelemetryInputs(evaluation=evaluation, team_id=1, result=result)
                )
        elif target == "generation":
            await emit_evaluation_event_activity(
                EmitEvaluationEventInputs(
                    evaluation=evaluation,
                    event_data=create_mock_event_data(1),
                    result=result,
                    start_time=datetime(2026, 9, 1, tzinfo=UTC),
                )
            )
            generation_capture.assert_called_once()
        else:
            await emit_trace_evaluation_event_activity(
                EmitTraceEvaluationEventInputs(
                    evaluation=evaluation,
                    team_id=1,
                    trace_id="example-trace",
                    distinct_id="example-user",
                    session_id=None,
                    result=result,
                    start_time=datetime(2026, 9, 1, tzinfo=UTC),
                    target=target,
                    ai_session_id="example-session",
                )
            )
            trace_capture.assert_called_once()


def test_execution_telemetry_does_not_add_destination_region() -> None:
    events: list[dict[str, Any]] = []

    def record_event(event: dict[str, Any]) -> dict[str, Any]:
        events.append(event)
        return event

    client = posthoganalytics.Client("example-key", send=False, before_send=record_event)
    try:
        with (
            override_settings(CLOUD_DEPLOYMENT="EU"),
            patch("posthog.temporal.ai_observability.evaluation_workflow_activities.Team.objects.filter"),
            patch("posthog.tasks.usage_report.get_ph_client", return_value=client),
        ):
            capture_evaluation_run_usage(
                {"id": "test-evaluation"}, {"result_type": "numeric", "score": 1, "reasoning": "Example"}, team_id=1
            )
        assert len(events) == 1
        assert "region" not in events[0]["properties"]
    finally:
        client.shutdown()


def _mock_config_with_active_key(provider: str = "openai") -> MagicMock:
    """A mocked EvaluationConfig whose active key resolves via DefaultModelSpec (usable, right provider)."""
    key = MagicMock(provider=provider, state=LLMProviderKey.State.OK)
    return MagicMock(active_provider_key=key)


@pytest.mark.parametrize("judge_method", [None, "llm"])
def test_openrouter_catalogue_outage_only_affects_automatic_routing(judge_method: str | None) -> None:
    key = MagicMock(provider="openrouter", encrypted_config={"api_key": "example-token"})
    with (
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch(
            "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities", return_value=None
        ) as catalogue,
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client.complete") as complete,
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.DecisionClient.evaluate") as decide,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider="openrouter", model="openai/gpt-4o", provider_key=key, is_byok=True
        )
        complete.return_value = MagicMock(parsed=BooleanEvalResult(verdict=True, reasoning="Polite"), usage=None)
        with (
            pytest.raises(TransientJudgeError, match="OpenRouter model capabilities")
            if judge_method is None
            else nullcontext()
        ):
            result = call_llm_judge(
                evaluation={
                    "team_id": 1,
                    "evaluation_config": {
                        "prompt": "Is the response polite?",
                        **({"judge_method": judge_method} if judge_method else {}),
                    },
                },
                system_prompt="",
                user_prompt="Hello!",
                allows_na=False,
            )
    if judge_method is None:
        complete.assert_not_called()
    else:
        assert result["verdict"] is True
        catalogue.assert_not_called()
    decide.assert_not_called()


@pytest.mark.parametrize("provider,model", [("openrouter", "example/dual-model"), ("openai", "gpt-6-luna")])
@pytest.mark.parametrize("judge_method", [None, "llm"])
def test_legacy_and_explicit_llm_methods_use_chat_for_a_dual_capability_model(
    provider: str, model: str, judge_method: str | None
) -> None:
    key = MagicMock(provider=provider, encrypted_config={"api_key": "example-token"})
    with (
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch(
            "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
            return_value={"example/dual-model": ["text", "decisions"]},
        ),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client.complete") as complete,
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.DecisionClient.evaluate") as decide,
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.OpenAIDecisionAdapter.evaluate") as native_decide,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider=provider, model=model, provider_key=key, is_byok=True
        )
        complete.return_value = MagicMock(
            parsed=BooleanEvalResult(verdict=True, reasoning="Meets the criteria."), usage=None
        )
        result = call_llm_judge(
            evaluation={
                "team_id": 1,
                "evaluation_config": {
                    "prompt": "Check the response.",
                    "reasoning_level": "high",
                    **({"judge_method": judge_method} if judge_method else {}),
                },
            },
            system_prompt="Check the response.",
            user_prompt="Example response.",
            allows_na=False,
        )
    complete.assert_called_once()
    assert complete.call_args.args[0].reasoning_level == "high"
    decide.assert_not_called()
    native_decide.assert_not_called()
    assert result["verdict"] is True
    assert result["reasoning"] == "Meets the criteria."


@pytest.mark.parametrize("applicable", [True, False])
@pytest.mark.parametrize(
    "output_type,output_config,answers,expected",
    [
        (
            "boolean",
            {},
            [{"name": "verdict", "type": "predicate", "probability": 0.5}],
            {"verdict": True, "probability": 0.5},
        ),
        (
            "boolean",
            {"decision_threshold": 0.8},
            [{"name": "verdict", "type": "predicate", "probability": 0.7}],
            {"verdict": False, "probability": 0.7},
        ),
        (
            "boolean",
            {"decision_threshold": 0.35},
            [{"name": "verdict", "type": "predicate", "probability": 0.35}],
            {"verdict": True, "probability": 0.35},
        ),
        (
            "categorical",
            {
                "selection_mode": "single",
                "options": [{"key": "resolved", "label": "Resolved"}, {"key": "other", "label": "Other"}],
            },
            [
                {
                    "name": "category",
                    "type": "choice",
                    "choice": "resolved",
                    "confidence": 0.8,
                    "probabilities": [
                        {"value": "resolved", "probability": 0.8},
                        {"value": "other", "probability": 0.2},
                    ],
                }
            ],
            {"categories": ["resolved"]},
        ),
        (
            "categorical",
            {
                "selection_mode": "multiple",
                "options": [{"key": "resolved", "label": "Resolved"}, {"key": "other", "label": "Other"}],
            },
            [
                {"name": "category_0", "type": "predicate", "probability": 0.7},
                {"name": "category_1", "type": "predicate", "probability": 0.2},
            ],
            {"categories": ["resolved"]},
        ),
        (
            "numeric",
            {"min": 0, "max": 10, "step": 5, "passing_rule": {"operator": "gte", "threshold": 4.9}},
            [
                {
                    "name": "score",
                    "type": "score",
                    "score": 4.4099991,
                    "confidence": 1,
                    "probabilities": [{"value": index, "label": str(index), "probability": 0.1} for index in range(10)],
                }
            ],
            {"score": 4.899999},
        ),
    ],
)
def test_openai_native_decisions_use_shared_result_semantics(
    applicable: bool, output_type: str, output_config: dict, answers: list[dict], expected: dict
) -> None:
    evaluation = {
        "id": "example-evaluation",
        "name": "Response quality",
        "team_id": 1,
        "evaluation_config": {"prompt": "Evaluate the response quality.", "judge_method": "decision"},
        "output_type": output_type,
        "output_config": {**output_config, "allows_na": True},
    }
    payload = {
        "model": "gpt-6-luna",
        "answers": [
            *answers,
            {"name": "applicable", "type": "predicate", "probability": 0.9 if applicable else 0.1},
        ],
        "usage": {"input_tokens": 120, "output_tokens": 0},
    }
    response = httpx.Response(
        200,
        headers={"Content-Type": "application/json"},
        stream=httpx.ByteStream(json.dumps(payload).encode()),
    )
    with (
        mock_anti_ssrf_dns_lookup(resolves_to=["8.8.8.8"]),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch("httpx.AsyncHTTPTransport.handle_async_request", return_value=response) as transport,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider="openai",
            model="gpt-6-luna",
            is_byok=True,
            provider_key=MagicMock(encrypted_config={"api_key": "example-token"}),
        )
        result = call_llm_judge(
            evaluation=evaluation,
            system_prompt="Unused chat instructions",
            user_prompt="Example reply.",
            allows_na=True,
        )
    sent = json.loads(transport.call_args.args[0].content)
    assert sent["input"] == "Example reply."
    assert result["applicable"] is applicable
    assert result["reasoning"] == ""
    assert result["input_tokens"] == 120
    assert result["output_tokens"] == 0
    for field, value in expected.items():
        if not applicable and field in ("verdict", "score", "categories", "probability"):
            assert result.get(field) is None
        elif field == "score":
            assert result["score"] == pytest.approx(value)
        else:
            assert result.get(field) == value
    if output_type == "numeric":
        assert len(sent["questions"][0]["levels"]) == 10
        if applicable:
            assert result["score"] < 4.9
    if output_type != "boolean":
        assert "probability" not in result


@pytest.mark.parametrize(
    "provider,connection_config,base_url,model,usage",
    [
        (
            "system_one",
            {"api_key": "example-token", "base_url": "https://decisions.example.com/v1"},
            "https://decisions.example.com/v1",
            "example-judge-v1",
            {"input_tokens": 120, "output_tokens": 10},
        ),
        (
            "system_one",
            {"api_key": "", "base_url": "https://decisions.example.com/v1"},
            "https://decisions.example.com/v1",
            "custom-model",
            {"input_tokens": 120},
        ),
        (
            "system_one",
            {"api_key": "example-token", "base_url": "https://ai-gateway.us.posthog.com/v1"},
            "https://ai-gateway.us.posthog.com/v1",
            "example-judge-v1",
            {},
        ),
        (
            "openrouter",
            {"api_key": "example-openrouter-token"},
            "https://openrouter.ai/api/alpha",
            "typesafe/jev-1.13",
            {"input_tokens": 120, "output_tokens": 10},
        ),
    ],
)
@pytest.mark.parametrize(
    "probability,applicability,allows_na,threshold,verdict",
    [
        (0.49, 1.0, False, None, False),
        (0.5, 1.0, False, None, True),
        (0.9, 0.1, True, None, None),
        (0.0, 0.9, True, None, False),
        (0.7, 1.0, False, 0.8, False),
        (0.35, 1.0, False, 0.35, True),
        (0.0, 1.0, False, 0.0, True),
        (1.0, 1.0, False, 1.0, True),
        (0.7, 0.6, True, 0.8, False),
        (0.8, 0.6, True, 0.8, True),
        (0.9, 0.4, True, 0.2, None),
    ],
)
@pytest.mark.parametrize("judge_method", [None, "decision"])
def test_system_one_judge_emits_boolean_probability_without_reasoning(
    judge_method: str | None,
    probability: float,
    applicability: float,
    allows_na: bool,
    threshold: float | None,
    verdict: bool | None,
    provider: str,
    connection_config: dict[str, str],
    base_url: str,
    model: str,
    usage: dict[str, int],
) -> None:
    key = MagicMock(provider=provider, encrypted_config=connection_config)
    resolved = MagicMock(provider=provider, model=model, provider_key=key, is_byok=True)
    response_body = {
        "model": "endpoint-controlled-model",
        "answers": {
            "verdict": {"type": "noul", "noul": probability},
            "applicable": {"type": "noul", "noul": applicability},
        },
        "usage": usage,
    }
    response = httpx.Response(200, stream=httpx.ByteStream(json.dumps(response_body).encode()))
    prompt = "Is the response polite? Return N/A when no response text is supplied."
    evaluation = {
        "id": "test-evaluation",
        "name": "Politeness",
        "team_id": 1,
        "output_config": {"decision_threshold": threshold} if threshold is not None else {},
        "evaluation_config": {
            "prompt": prompt,
            **({"judge_method": judge_method} if judge_method else {}),
        },
    }

    with (
        override_settings(POSTHOG_INTERNAL_ORG_IDS=[]),
        patch(
            "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
            return_value={"typesafe/jev-1.13": ["decisions"]},
        ),
        mock_anti_ssrf_dns_lookup(resolves_to=["8.8.8.8"]),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch("httpx.AsyncHTTPTransport.handle_async_request", return_value=response) as request,
    ):
        spec.return_value.resolve.return_value = resolved
        result = call_llm_judge(
            evaluation=evaluation,
            system_prompt="Unused generation instructions",
            user_prompt="Hello!",
            allows_na=allows_na,
        )

    endpoint = "decisions" if provider == "openrouter" else "systemone"
    assert str(request.call_args.args[0].url) == f"{base_url}/{endpoint}"
    assert request.call_args.args[0].headers.get("Authorization") == (
        f"Bearer {connection_config['api_key']}" if connection_config["api_key"] else None
    )
    sent = json.loads(request.call_args.args[0].content)
    assert sent["model"] == model
    assert result["verdict"] is verdict
    assert result["reasoning"] == ""
    assert result.get("probability") == (probability if verdict is not None else None)
    assert result["model"] == model
    assert result["total_tokens"] == sum(usage.values())
    if allows_na:
        instructions = sent["questions"]["applicable"]["instructions"]
        assert "those instructions require N/A" in instructions
        assert "essential context or evidence is missing" in instructions
        assert "even if the result would be a fail" in instructions
        assert instructions.endswith(prompt)
        assert result["applicable"] is (applicability >= 0.5)
    else:
        assert "applicable" not in sent["questions"]
    properties = build_evaluation_event_properties(evaluation, result, datetime(2026, 1, 1, tzinfo=UTC))
    assert properties["$ai_input_tokens"] == usage.get("input_tokens")
    assert properties["$ai_output_tokens"] == usage.get("output_tokens")
    assert properties.get("$ai_evaluation_probability") == (probability if verdict is not None else None)
    assert properties["$ai_model"] == model
    assert properties["$ai_provider"] == provider
    assert properties["$ai_evaluation_key_type"] == "byok"
    assert properties["$ai_evaluation_judge_method"] == "decision"


@pytest.mark.parametrize(
    "selection_mode,probabilities,allows_na,applicable,expected",
    [
        ("single", [0.8, 0.2], False, True, ["resolved"]),
        ("single", [0.8, 0.2], True, False, None),
        ("multiple", [0.5, 0.9], False, True, ["resolved", "applicable"]),
        ("multiple", [0.49, 0.9], True, True, ["applicable"]),
        ("multiple", [0.1, 0.2], True, True, []),
        ("multiple", [0.9, 0.9], True, False, None),
    ],
)
@pytest.mark.parametrize("provider", ["system_one", "openrouter"])
@pytest.mark.parametrize("judge_method", [None, "decision"])
def test_system_one_categorical_results_use_category_keys_without_boolean_probability(
    judge_method: str | None,
    provider: str,
    selection_mode: str,
    probabilities: list[float],
    allows_na: bool,
    applicable: bool,
    expected: list[str] | None,
) -> None:
    options = [{"key": "resolved", "label": "Resolved issue"}, {"key": "applicable", "label": "Relevant reply"}]
    evaluation = {
        "id": "test-evaluation",
        "name": "Response categories",
        "team_id": 1,
        "evaluation_type": "llm_judge",
        "evaluation_config": {
            "prompt": "Classify the response.",
            **({"judge_method": judge_method} if judge_method else {}),
        },
        "output_type": "categorical",
        "output_config": {"options": options, "selection_mode": selection_mode, "allows_na": allows_na},
    }
    answers: dict[str, dict[str, str | float | dict[str, float]]] = (
        {"category": {"choice": "resolved", "confidence": 0.8, "probabilities": {"resolved": 0.8, "applicable": 0.2}}}
        if selection_mode == "single"
        else {f"category_{index}": {"noul": probability} for index, probability in enumerate(probabilities)}
    )
    if allows_na:
        answers["applicable"] = {"noul": 0.9 if applicable else 0.1}
    key = MagicMock(
        provider=provider,
        encrypted_config={"api_key": "example-token", "base_url": "https://decisions.example.com/v1"},
    )

    with (
        patch(
            "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
            return_value={"typesafe/jev-1.13": ["decisions"]},
        ),
        mock_anti_ssrf_dns_lookup(resolves_to=["8.8.8.8"]),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch("httpx.AsyncHTTPTransport.handle_async_request") as request,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider=provider, model="typesafe/jev-1.13", provider_key=key, is_byok=True
        )
        request.return_value = httpx.Response(
            200, stream=httpx.ByteStream(json.dumps({"model": "typesafe/jev-1.13", "answers": answers}).encode())
        )
        result = call_llm_judge(evaluation=evaluation, system_prompt="", user_prompt="Hello!", allows_na=allows_na)

    sent = json.loads(request.call_args.args[0].content)
    assert sent["state"] == "Hello!"
    if selection_mode == "single":
        assert sent["questions"]["category"]["criteria"] == {option["key"]: option["label"] for option in options}
    else:
        assert sent["questions"]["category_0"]["criteria"]["true"] == "Matches category: Resolved issue"
    assert result["result_type"] == "categorical"
    assert result.get("categories") == expected
    assert "probability" not in result
    assert "verdict" not in result
    assert result["input_tokens"] is None
    assert result["reasoning"] == ""
    properties = build_evaluation_event_properties(evaluation, result, datetime(2026, 1, 1, tzinfo=UTC))
    assert properties.get("$ai_evaluation_categorical_result") == expected
    assert properties["$ai_evaluation_applicable"] is applicable
    assert "$ai_evaluation_probability" not in properties


@pytest.mark.parametrize(
    "minimum,maximum,index,allows_na,applicable,expected",
    [
        (0, 10, 0, False, True, 0),
        (0, 10, 9, False, True, 10),
        (1, 10, 6, False, True, 7),
        (1, 100, 3, False, True, 34),
        (1, 100, 7, False, True, 78),
        (0, 1.9, 9, False, True, 1.9),
        (3.7, 10, 0, False, True, 3.7),
        (0, 10, 6.75, True, True, 7.5),
        (-2, 4, 2.25, False, True, -0.5),
        (0.1, 0.2, 4.5, False, True, 0.15),
        (1_000_000, 1_000_001, 4.5, False, True, 1_000_000.5),
        (-1e308, 1e308, 4.5, False, True, 0),
        (0, 10, 6.75, True, False, None),
    ],
)
@pytest.mark.parametrize("provider", ["system_one", "openrouter"])
@pytest.mark.parametrize("judge_method", [None, "decision"])
def test_decision_numeric_scores_use_configured_bounds(
    judge_method: str | None,
    provider: str,
    minimum: float,
    maximum: float,
    index: float,
    allows_na: bool,
    applicable: bool,
    expected: float | None,
) -> None:
    prompt = "Score how well the response answers the question."
    evaluation = {
        "id": "test-evaluation",
        "name": "Answer quality",
        "team_id": 1,
        "evaluation_type": "llm_judge",
        "evaluation_config": {"prompt": prompt, **({"judge_method": judge_method} if judge_method else {})},
        "output_type": "numeric",
        "output_config": {"min": minimum, "max": maximum, "step": 1, "allows_na": allows_na},
    }
    answers: dict[str, object] = {
        "score": {"type": "score", "score": index, "confidence": 0.1, "probabilities": {str(i): 0.1 for i in range(10)}}
    }
    if allows_na:
        answers["applicable"] = {"noul": 0.9 if applicable else 0.1}
    key = MagicMock(provider=provider, encrypted_config={"api_key": "", "base_url": "https://decisions.example.com/v1"})

    with (
        patch(
            "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
            return_value={"typesafe/jev-1.13": ["decisions"]},
        ),
        mock_anti_ssrf_dns_lookup(resolves_to=["8.8.8.8"]),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch(
            "httpx.AsyncHTTPTransport.handle_async_request",
            return_value=httpx.Response(
                200, stream=httpx.ByteStream(json.dumps({"model": "typesafe/jev-1.13", "answers": answers}).encode())
            ),
        ) as request,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider=provider, model="typesafe/jev-1.13", provider_key=key, is_byok=True
        )
        result = call_llm_judge(evaluation=evaluation, system_prompt="", user_prompt="Hello!", allows_na=allows_na)

    sent = json.loads(request.call_args.args[0].content)
    assert sent["state"] == "Hello!"
    question = sent["questions"]["score"]
    assert question["type"] == "score"
    assert len(question["criteria"]) == 10
    assert len(set(question["criteria"])) == 10
    assert question["criteria"][0] == f"The score according to the evaluation criteria is {float(minimum)!r}."
    assert question["criteria"][-1] == f"The score according to the evaluation criteria is {float(maximum)!r}."
    assert prompt in question["instructions"]
    assert "Suggested score increment: 1.0" in question["instructions"]
    assert result["result_type"] == "numeric"
    assert result.get("score") == (pytest.approx(expected) if expected is not None else None)
    if index == int(index) and expected is not None:
        assert result["score"] == expected
        assert (
            question["criteria"][int(index)]
            == f"The score according to the evaluation criteria is {float(expected)!r}."
        )
    assert result["reasoning"] == ""
    assert "probability" not in result
    properties = build_evaluation_event_properties(evaluation, result, datetime(2026, 1, 1, tzinfo=UTC))
    assert properties.get("$ai_evaluation_numeric_result") == (
        pytest.approx(expected) if expected is not None else None
    )
    assert properties.get("$ai_evaluation_applicable", True) is applicable
    assert "$ai_evaluation_probability" not in properties


@pytest.mark.parametrize("output_config", [{}, {"min": 0}, {"max": 10}, {"min": 1, "max": 1}])
def test_system_one_numeric_requires_a_score_range(output_config: dict[str, float]) -> None:
    with (
        mock_anti_ssrf_dns_lookup(resolves_to=["8.8.8.8"]),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch("httpx.AsyncHTTPTransport.handle_async_request") as request,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider="system_one",
            provider_key=MagicMock(encrypted_config={"base_url": "https://decisions.example.com/v1", "api_key": ""}),
        )
        result = call_llm_judge(
            evaluation={
                "team_id": 1,
                "output_type": "numeric",
                "output_config": output_config,
                "evaluation_config": {"prompt": "Score quality."},
            },
            system_prompt="",
            user_prompt="Hello!",
            allows_na=False,
        )
    assert result["skipped"] is True
    request.assert_not_called()


@pytest.mark.parametrize(
    "provider,status,encoding,expected_skip_reason",
    [
        ("system_one", 301, "identity", "endpoint_blocked"),
        ("system_one", 400, "identity", "request_rejected"),
        ("system_one", 402, "identity", "quota_error"),
        ("system_one", 422, "identity", "request_rejected"),
        ("system_one", 200, "gzip", "request_rejected"),
        ("openrouter", 301, "identity", None),
        ("openrouter", 400, "identity", "request_rejected"),
        ("openrouter", 402, "identity", "quota_error"),
        ("openrouter", 422, "identity", "request_rejected"),
        ("openrouter", 200, "gzip", "request_rejected"),
        ("openai_compatible", 200, "gzip", "request_rejected"),
    ],
)
def test_provider_rejections_distinguish_blocked_endpoints_from_bad_inputs(
    provider: str, status: int, encoding: str, expected_skip_reason: str | None
) -> None:
    key = MagicMock(
        provider=provider,
        encrypted_config={"api_key": "example-token", "base_url": "https://decisions.example.com/v1"},
    )
    response = httpx.Response(
        status, stream=httpx.ByteStream(b"Invalid request"), headers={"Content-Encoding": encoding}
    )
    with (
        patch(
            "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
            return_value={"example-judge-v1": ["decisions"]},
        ),
        mock_anti_ssrf_dns_lookup(resolves_to=["8.8.8.8"]),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch("httpx.AsyncHTTPTransport.handle_async_request", return_value=response) as request,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider=provider, model="example-judge-v1", provider_key=key, is_byok=True
        )
        with pytest.raises(TransientJudgeError) if expected_skip_reason is None else nullcontext():
            result = call_llm_judge(
                evaluation={"id": "test-evaluation", "team_id": 1, "evaluation_config": {"prompt": "Polite?"}},
                system_prompt="",
                user_prompt="Hello!",
                allows_na=False,
            )
    request.assert_called_once()
    if expected_skip_reason is None:
        return
    assert result["skip_reason"] == expected_skip_reason
    if status in (301, 402):
        assert result["terminal_user_error"] is True
        assert result["provider_key_state"] == "error"
    else:
        assert result["skipped"] is True
        if encoding == "identity":
            assert "supports this evaluation's output type" in result["reasoning"]
        assert "terminal_user_error" not in result
        assert "provider_key_state" not in result
    if status == 402:
        assert result["status_reason"] == "provider_key_quota_exceeded"
        assert result["key_id"] == str(key.id)
        assert result["provider"] == provider
    else:
        assert "model" not in result
        assert "provider" not in result

    if encoding == "gzip":
        assert "uncompressed responses no larger than 1 MiB" in result["reasoning"]


def _call_openai_compatible_judge(
    resolved_ips: set[IPv4Address | IPv6Address], backfill: bool = False
) -> EvaluationActivityResult:
    key = MagicMock(
        provider="openai_compatible",
        encrypted_config={"api_key": "example-token", "base_url": "https://decisions.example.com/v1"},
    )
    with (
        mock_anti_ssrf_dns_lookup(resolves_to=resolved_ips),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider="openai_compatible", model="example-judge-v1", provider_key=key, is_byok=True
        )
        return call_llm_judge(
            evaluation={"id": "test-evaluation", "team_id": 1, "evaluation_config": {"prompt": "Polite?"}},
            system_prompt="",
            user_prompt="Hello!",
            allows_na=False,
            backfill=backfill,
        )


def test_endpoint_on_a_disallowed_address_is_a_terminal_user_error() -> None:
    result = _call_openai_compatible_judge({ip_address("10.0.0.1")})

    assert result["skip_reason"] == "endpoint_blocked"
    assert result["terminal_user_error"] is True
    assert result["provider_key_state"] == "error"
    assert "Base URL must be a public https:// URL" in result["reasoning"]


@pytest.mark.parametrize("attempt,backfill", [(1, False), (2, False), (3, True), (5, True)])
def test_endpoint_host_that_does_not_resolve_is_retried(attempt: int, backfill: bool) -> None:
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, attempt=attempt)

    with pytest.raises(TransientJudgeError):
        env.run(_call_openai_compatible_judge, set(), backfill)


def test_endpoint_host_that_never_resolves_skips_the_run_with_the_reason() -> None:
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, attempt=3)

    result = env.run(_call_openai_compatible_judge, set())

    assert result["skip_reason"] == "host_unresolved"
    assert "Could not resolve the base URL host" in result["reasoning"]
    assert "terminal_user_error" not in result
    assert "provider_key_state" not in result


RateLimitOutcome = Literal["reported", "unreported", "skipped"]


@pytest.mark.parametrize(
    "provider, success_payload, status, retry_after",
    [
        (
            "openai",
            {
                "model": "gpt-6-luna",
                "answers": [{"name": "verdict", "type": "predicate", "probability": 0.9}],
                "usage": {"input_tokens": 12, "output_tokens": 0},
            },
            503,
            60,
        ),
        (
            "system_one",
            {
                "model": "example-judge-v1",
                "answers": {"verdict": {"type": "noul", "noul": 0.9}},
                "usage": {"input_tokens": 12, "output_tokens": 0},
            },
            429,
            15,
        ),
        (
            "openai_compatible",
            {
                "id": "fixture",
                "object": "chat.completion",
                "created": 0,
                "model": "example-judge-v1",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"verdict": True, "reasoning": "Polite greeting"}),
                        },
                    }
                ],
            },
            429,
            15,
        ),
    ],
)
@pytest.mark.parametrize(
    "attempt,backfill,outcome,customer_limit_outcome",
    [
        pytest.param(1, False, "unreported", "unreported", id="first attempt"),
        pytest.param(3, False, "reported", "skipped", id="last attempt"),
        pytest.param(3, True, "unreported", "unreported", id="backfill third attempt"),
        pytest.param(5, True, "reported", "unreported", id="backfill last attempt"),
    ],
)
@pytest.mark.parametrize("is_byok", [False, True], ids=["posthog key", "byok"])
def test_custom_provider_rate_limit_retries_without_disabling_the_evaluation(
    provider: str,
    success_payload: dict[str, Any],
    status: int,
    retry_after: int,
    attempt: int,
    backfill: bool,
    outcome: RateLimitOutcome,
    customer_limit_outcome: RateLimitOutcome,
    is_byok: bool,
) -> None:
    expected = customer_limit_outcome if is_byok and status == 429 else outcome
    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info, attempt=attempt, retry_policy=BACKFILL_ACTIVITY_RETRY_POLICY, schedule_to_close_timeout=None
    )
    evaluation = {
        "team_id": 1,
        "evaluation_config": {"prompt": "Polite?", **({"judge_method": "decision"} if provider == "openai" else {})},
    }
    key = MagicMock(
        provider=provider,
        encrypted_config={"api_key": "example-token", "base_url": "https://decisions.example.com/v1"},
    )
    with (
        mock_anti_ssrf_dns_lookup(resolves_to=["8.8.8.8"]),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch(
            "httpx.AsyncHTTPTransport.handle_async_request",
            side_effect=[
                httpx.Response(
                    status,
                    headers={"Retry-After": str(retry_after), "Content-Type": "application/json"},
                    stream=httpx.ByteStream(b'{"error": {"message": "Too many concurrent requests for this key."}}'),
                ),
                httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    stream=httpx.ByteStream(json.dumps(success_payload).encode()),
                ),
            ],
        ) as transport,
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_user_errors") as user_errors,
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_errors") as system_errors,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider=provider,
            model="gpt-6-luna" if provider == "openai" else "example-judge-v1",
            provider_key=key,
            is_byok=is_byok,
        )

        def run_judge() -> EvaluationActivityResult:
            return call_llm_judge(
                evaluation=evaluation,
                system_prompt="",
                user_prompt="Hello!",
                allows_na=False,
                backfill=backfill,
            )

        if expected == "skipped":
            skipped = env.run(run_judge)
            assert skipped["skip_reason"] == "rate_limit_retries_exhausted"
            assert "terminal_user_error" not in skipped
            assert "provider_key_state" not in skipped
            # Only the OpenAI-compatible adapter wraps an SDK error that carries the provider's text.
            assert ("Too many concurrent requests for this key." in skipped["reasoning"]) is (
                provider == "openai_compatible"
            )
        else:
            with pytest.raises(ApplicationError) as error:
                env.run(run_judge)
            assert not error.value.non_retryable
            assert isinstance(error.value, NonReportableError) is (expected == "unreported")
            assert error.value.next_retry_delay == timedelta(seconds=retry_after)
            assert terminal_user_error_result_from_application_error(error.value, allows_na=False) is None
        assert transport.call_count == 1
        assert [call.args[0] for call in user_errors.call_args_list] == (
            ["rate_limit_retries_exhausted"] if expected == "skipped" else []
        )
        assert [call.args[0] for call in system_errors.call_args_list] == (
            [] if is_byok and status == 429 else ["rate_limit"]
        )

        result = call_llm_judge(
            evaluation=evaluation,
            system_prompt="",
            user_prompt="Hello!",
            allows_na=False,
        )
    assert result["verdict"] is True
    assert "terminal_user_error" not in result
    assert "provider_key_state" not in result
    assert transport.call_count == 2


def _openai_status_error(status: int, message: str) -> openai.APIStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", "https://llm.example.com/v1/chat/completions"))
    return openai.APIStatusError(f"Error code: {status}", response=response, body={"error": {"message": message}})


def _adapter_rejection(cause: Exception | None) -> ProviderRequestRejectedError:
    error = ProviderRequestRejectedError(RESPONSE_LIMIT_MESSAGE if cause is None else "The provider rejected it.")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "presigned_url", "retries"),
    [
        pytest.param(
            _adapter_rejection(_openai_status_error(400, "Image input is not supported.")),
            "https://signed",
            True,
            id="adapter_wrapped_400",
        ),
        pytest.param(
            _openai_status_error(400, "Error while downloading https://signed."), "https://signed", True, id="raw_400"
        ),
        pytest.param(_adapter_rejection(None), "https://signed", False, id="unreadable_response"),
        pytest.param(_openai_status_error(401, "Invalid API key."), "https://signed", False, id="auth_error"),
        pytest.param(_openai_status_error(400, "Bad request."), None, False, id="no_image_attached"),
    ],
)
def test_judge_falls_back_to_the_plain_prompt_only_when_an_attached_image_is_rejected(
    error: Exception, presigned_url: str | None, retries: bool
) -> None:
    images = JudgeAttachments(team_id=1)
    pointer = MediaBlock(modality="image", url=f"phaiblob://v1/sha256/{'a' * 64}?mime=image%2Fpng&size=1")
    attachment_prompt = AttachmentPrompt(text=f"user: {images.marker(pointer)} Polite?", attachments=images)

    with (
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as client_class,
        patch(
            "products.ai_observability.backend.ai_blobs.object_storage.get_presigned_url", return_value=presigned_url
        ),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.capture_exception") as capture,
    ):
        # Only a PostHog key reports the fallback. On BYOK a rejection ends as a skip instead of raising.
        spec.return_value.resolve.return_value = MagicMock(
            provider="openai", model="gpt-5.5", provider_key=MagicMock(), is_byok=not retries
        )
        # The provider error can quote the link, so nothing may log or chain it while the fallback runs.
        active_errors: list[BaseException | None] = []
        capture.side_effect = lambda *_: active_errors.append(sys.exc_info()[1])
        client = client_class.return_value
        client.complete.side_effect = [
            error,
            MagicMock(parsed=BooleanEvalResult(verdict=True, reasoning="ok"), usage=None),
        ]
        result = call_llm_judge(
            evaluation={"id": "test-evaluation", "team_id": 1, "evaluation_config": {"prompt": "Polite?"}},
            system_prompt="",
            user_prompt="user: Polite?",
            allows_na=False,
            attachment_prompt=attachment_prompt,
        )

    if retries:
        assert result["verdict"] is True
        retry_content = client.complete.call_args_list[1].args[0].messages[0]["content"]
        assert retry_content.startswith("The model provider rejected the attachments")
        assert retry_content.endswith("user: Polite?")
        assert "https://signed" not in str(capture.call_args)
        assert active_errors == [None]
    else:
        assert client.complete.call_count == 1


@pytest.mark.parametrize(
    "provider, raised_exception, expected_status, expected_detail",
    [
        pytest.param(
            "openai_compatible",
            _openai_status_error(400, "Example field is not supported."),
            400,
            "Example field is not supported.",
            id="openai_sdk_400",
        ),
        pytest.param(
            "openai",
            _openai_status_error(412, "Example precondition failed."),
            412,
            "Example precondition failed.",
            id="openai_sdk_412",
        ),
        pytest.param(
            "gemini",
            genai_errors.ClientError(400, {"error": {"code": 400, "message": "Example argument is invalid."}}),
            400,
            "Example argument is invalid.",
            id="genai_400",
        ),
        pytest.param(
            "openai_compatible",
            _openai_status_error(400, "x" * (MAX_STATUS_REASON_DETAIL_LENGTH * 2)),
            400,
            "x" * (MAX_STATUS_REASON_DETAIL_LENGTH - 3) + "...",
            id="long_message_is_truncated",
        ),
    ],
)
def test_unmapped_provider_rejection_skips_the_run_with_the_provider_message(
    provider: str, raised_exception: Exception, expected_status: int, expected_detail: str
) -> None:
    with (
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as client,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider=provider, model="example-judge-v1", provider_key=MagicMock(id="example-key"), is_byok=True
        )
        client.return_value.complete.side_effect = raised_exception
        result = call_llm_judge(
            evaluation={"id": "test-evaluation", "team_id": 1, "evaluation_config": {"prompt": "Polite?"}},
            system_prompt="",
            user_prompt="Hello!",
            allows_na=False,
        )
    assert result["skipped"] is True
    assert result["skip_reason"] == "request_rejected"
    assert f"status {expected_status}" in result["reasoning"]
    assert result["reasoning"].endswith(f"Provider message: {expected_detail}")
    assert result["key_id"] == "example-key"
    assert "terminal_user_error" not in result
    assert "provider_key_state" not in result


def test_unmapped_provider_rejection_on_a_posthog_key_still_raises() -> None:
    with (
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as client,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider="openai", model="example-judge-v1", provider_key=None, is_byok=False
        )
        client.return_value.complete.side_effect = _openai_status_error(400, "Example field is not supported.")
        with pytest.raises(openai.APIStatusError):
            call_llm_judge(
                evaluation={"id": "test-evaluation", "team_id": 1, "evaluation_config": {"prompt": "Polite?"}},
                system_prompt="",
                user_prompt="Hello!",
                allows_na=False,
            )


@pytest.mark.parametrize(
    "attempt,backfill,exhausted",
    [(1, False, False), (3, False, True), (3, True, False), (5, True, True)],
)
@pytest.mark.parametrize("provider,is_byok", [("openai", False), ("openai", True), ("openai_compatible", True)])
@pytest.mark.parametrize("status", [500, 502, 503])
@override_settings(OPENAI_API_KEY="example-token")
def test_provider_server_failures_are_reported_only_when_retries_end(
    attempt: int, backfill: bool, exhausted: bool, provider: str, is_byok: bool, status: int
) -> None:
    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info,
        attempt=attempt,
        retry_policy=BACKFILL_ACTIVITY_RETRY_POLICY if backfill else LLM_JUDGE_RETRY_POLICY,
        schedule_to_close_timeout=None,
    )
    key = (
        MagicMock(
            provider=provider,
            encrypted_config={"api_key": "example-token", "base_url": "https://llm.example.com/v1"},
        )
        if is_byok
        else None
    )
    with (
        mock_anti_ssrf_dns_lookup(resolves_to=["8.8.8.8"]),
        patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as spec,
        patch(
            "httpx.HTTPTransport.handle_request"
            if provider == "openai"
            else "httpx.AsyncHTTPTransport.handle_async_request",
            return_value=httpx.Response(
                status,
                headers={"Content-Type": "application/json"},
                stream=httpx.ByteStream(b'{"error": {"message": "Example provider is unavailable."}}'),
            ),
        ) as transport,
        capture_logs() as logs,
    ):
        spec.return_value.resolve.return_value = MagicMock(
            provider=provider, model="gpt-5-mini", provider_key=key, is_byok=is_byok
        )

        def run() -> EvaluationActivityResult:
            return env.run(
                call_llm_judge,
                evaluation={"id": "test-evaluation", "team_id": 1, "evaluation_config": {"prompt": "Polite?"}},
                system_prompt="",
                user_prompt="Hello!",
                allows_na=False,
                backfill=backfill,
            )

        if exhausted and provider == "openai_compatible" and not backfill:
            result = run()
            assert result["skip_reason"] == "endpoint_server_error"
            assert f"HTTP {status}" in result["reasoning"]
            reported = False
        else:
            with pytest.raises(openai.InternalServerError if exhausted else TransientJudgeError) as raised:
                run()
            assert is_expected_activity_failure(raised.value) is (not exhausted)
            reported = exhausted

    assert any(log["event"] == "Unhandled error from LLM client" for log in logs) is reported
    assert transport.call_count == 1


def test_status_reason_detail_for_terminal_user_error_only_keeps_truncated_hog_errors():
    hog_spec = require_user_error_spec("hog_error")
    permission_spec = require_user_error_spec("permission_error")
    long_message = "x" * (MAX_STATUS_REASON_DETAIL_LENGTH + 10)

    assert status_reason_detail_for_terminal_user_error(permission_spec, "provider denied") is None
    assert status_reason_detail_for_terminal_user_error(hog_spec, long_message) == (
        f"{long_message[: MAX_STATUS_REASON_DETAIL_LENGTH - 3]}..."
    )


def test_terminal_user_error_result_from_application_error_uses_key_details_for_byok_model_not_found():
    result = terminal_user_error_result_from_application_error(
        ApplicationError(
            "Model 'missing-model' not found.",
            {
                "error_type": "model_not_found",
                "key_id": "key-123",
                "provider": "openai",
                "model": "missing-model",
            },
            non_retryable=True,
        ),
        allows_na=False,
    )

    assert result is not None
    assert result["terminal_user_error"] is True
    assert result["skip_reason"] == "model_not_found"
    assert result["status_reason"] == "model_not_found"
    assert result["is_byok"] is True
    assert result["key_id"] == "key-123"
    assert result["provider"] == "openai"
    assert result["model"] == "missing-model"


HYDRATE_FETCH = "posthog.temporal.ai_observability.evaluation_event_io.fetch_generation_event"
THIN_REFERENCE = {"uuid": "g1", "team_id": 1, "timestamp": "2024-01-01T10:00:00+00:00"}


def _local_evaluation(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "eval-1",
        "name": "Local eval",
        "evaluation_type": "hog",
        "evaluation_config": {"source": "return true"},
        "output_type": "boolean",
        "output_config": {},
        "team_id": 1,
        **overrides,
    }


def create_mock_event_data(team_id: int, **overrides: Any) -> dict[str, Any]:
    """Helper to create mock event data for tests"""
    defaults = {
        "uuid": str(uuid.uuid4()),
        "event": "$ai_generation",
        "properties": {"$ai_input": "test input", "$ai_output": "test output"},
        "timestamp": datetime.now().isoformat(),
        "team_id": team_id,
        "distinct_id": "test-user",
    }
    return {**defaults, **overrides}


@pytest.fixture
def setup_data():
    """Create test organization, team, and evaluation"""
    organization = Organization.objects.create(name="Test Org")
    team = Team.objects.create(organization=organization, name="Test Team")
    evaluation = Evaluation.objects.create(
        team=team,
        name="Test Evaluation",
        evaluation_type="llm_judge",
        evaluation_config={"prompt": "Is this response factually accurate?"},
        output_type="boolean",
        output_config={},
        enabled=True,
    )
    return {"organization": organization, "team": team, "evaluation": evaluation}


@pytest.fixture
def active_key_config(setup_data):
    """Give the team a healthy active provider key so a null-config judge resolves via DefaultModelSpec."""
    team = setup_data["team"]
    key = LLMProviderKey.objects.create(
        team=team,
        provider="openai",
        name="openai key",
        state=LLMProviderKey.State.OK,
        encrypted_config={"api_key": "sk-test"},
    )
    EvaluationConfig.objects.create(team=team, active_provider_key=key)


class TestRunEvaluationWorkflow:
    @pytest.mark.asyncio
    async def test_new_runs_skip_legacy_eval_signal_while_old_history_replays(self, monkeypatch):
        @activity.defn(name="fetch_evaluation_activity")
        async def mock_fetch_evaluation(inputs: RunEvaluationInputs) -> dict[str, Any]:
            return {
                "id": inputs.evaluation_id,
                "name": "Boolean evaluation",
                "evaluation_type": "llm_judge",
                "evaluation_config": {"prompt": "Is the answer grounded?"},
                "output_type": "boolean",
                "output_config": {},
                "team_id": 1,
            }

        @activity.defn(name="execute_llm_judge_activity")
        async def mock_execute_llm_judge(_: ExecuteLLMJudgeInputs) -> EvaluationActivityResult:
            return {
                "result_type": "boolean",
                "verdict": True,
                "reasoning": "The answer is grounded.",
                "allows_na": False,
                "model": "gpt-6-luna",
                "provider": "openai",
            }

        @activity.defn(name="emit_evaluation_event_activity")
        async def mock_emit_evaluation_event(_: EmitEvaluationEventInputs) -> None:
            return

        @activity.defn(name="emit_internal_telemetry_activity")
        async def mock_emit_internal_telemetry(_: EmitInternalTelemetryInputs) -> None:
            return

        @activity.defn(name="run_local_evaluation_activity")
        async def mock_run_local_evaluation(inputs: RunLocalEvaluationInputs) -> LocalEvaluationOutcome:
            return LocalEvaluationOutcome(
                evaluation={
                    "id": inputs.evaluation_id,
                    "name": "Boolean evaluation",
                    "evaluation_type": "llm_judge",
                    "evaluation_config": {"prompt": "Is the answer grounded?"},
                    "output_type": "boolean",
                    "output_config": {},
                    "team_id": 1,
                },
                result=None,
                emitted=False,
            )

        original_patched = run_evaluation_module.temporalio.workflow.patched

        # The legacy run predates both patches, so its history records the separate
        # fetch/execute/emit activities and the per-evaluation signal child workflow.
        def legacy_patched(patch_id: str) -> bool:
            if patch_id in ("remove-per-evaluation-signal-2026-08", "merge-local-eval-activities-2026-09"):
                return False
            return original_patched(patch_id)

        task_queue = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[RunEvaluationWorkflow],
                activities=[
                    mock_fetch_evaluation,
                    mock_execute_llm_judge,
                    mock_emit_evaluation_event,
                    mock_emit_internal_telemetry,
                    mock_run_local_evaluation,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                monkeypatch.setattr(run_evaluation_module.temporalio.workflow, "patched", legacy_patched)
                legacy_handle = await env.client.start_workflow(
                    RunEvaluationWorkflow.run,
                    RunEvaluationInputs(
                        evaluation_id="legacy-evaluation",
                        event_data=create_mock_event_data(team_id=1),
                    ),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                )
                await legacy_handle.result()
                legacy_history = await legacy_handle.fetch_history()

                monkeypatch.setattr(run_evaluation_module.temporalio.workflow, "patched", original_patched)
                new_handle = await env.client.start_workflow(
                    RunEvaluationWorkflow.run,
                    RunEvaluationInputs(
                        evaluation_id="new-evaluation",
                        event_data=create_mock_event_data(team_id=1),
                    ),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                )
                await new_handle.result()
                new_history = await new_handle.fetch_history()

        assert EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED in {
            event.event_type for event in legacy_history.events
        }
        assert EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED not in {
            event.event_type for event in new_history.events
        }

        await Replayer(
            workflows=[RunEvaluationWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ).replay_workflow(legacy_history)

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_fetch_evaluation_activity(self, setup_data):
        """Test fetching evaluation from database"""
        evaluation = setup_data["evaluation"]
        team = setup_data["team"]

        inputs = RunEvaluationInputs(
            evaluation_id=str(evaluation.id),
            event_data=create_mock_event_data(team.id),
        )

        with patch(
            "posthog.temporal.ai_observability.evaluation_workflow_activities.Evaluation.objects.get"
        ) as mock_get:
            mock_evaluation = MagicMock()
            mock_evaluation.id = evaluation.id
            mock_evaluation.name = "Test Evaluation"
            mock_evaluation.evaluation_type = "llm_judge"
            mock_evaluation.evaluation_config = {"prompt": "Is this response factually accurate?"}
            mock_evaluation.output_type = "boolean"
            mock_evaluation.output_config = {}
            mock_evaluation.team_id = team.id
            mock_get.return_value = mock_evaluation

            result = await fetch_evaluation_activity(inputs)

            assert result["id"] == str(evaluation.id)
            assert result["name"] == "Test Evaluation"
            assert result["evaluation_type"] == "llm_judge"
            assert result["evaluation_config"] == {"prompt": "Is this response factually accurate?"}
            assert result["output_type"] == "boolean"
            assert result["output_config"] == {"allows_na": False, "true_is_failure": False}

    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity(self, setup_data, active_key_config):
        """Test LLM judge execution with realistic message array format"""
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response factually accurate?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
            },
        )

        # Mock unified Client response
        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client

            mock_parsed = BooleanEvalResult(verdict=True, reasoning="The answer is correct")

            mock_response = MagicMock()
            mock_response.parsed = mock_parsed
            mock_response.usage = MagicMock(input_tokens=10, output_tokens=5, total_tokens=15)
            mock_client.complete.return_value = mock_response

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            assert result["verdict"] is True
            assert result["reasoning"] == "The answer is correct"
            assert result["judge_method"] == "llm"
            mock_client.complete.assert_called_once()

    @pytest.mark.parametrize(
        ("evaluation_config", "attaches_image"),
        [
            pytest.param({"prompt": "Is the chart described correctly?"}, True, id="default"),
            pytest.param(
                {"prompt": "Is the chart described correctly?", "include_media": False}, False, id="eval_opts_out"
            ),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_attaches_images_when_enabled(
        self, evaluation_config, attaches_image, setup_data, active_key_config
    ):
        team = setup_data["team"]
        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": evaluation_config,
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }
        pointer = f"phaiblob://v1/sha256/{'a' * 64}?mime=image%2Fjpeg&size=63357"
        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": pointer}},
                            {"type": "text", "text": "What does this chart show?"},
                        ],
                    }
                ],
                "$ai_output_choices": [
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "image_url", "image_url": {"url": pointer.replace("a" * 64, "b" * 64)}},
                            {"type": "text", "text": "Sales rose in March."},
                        ],
                    }
                ],
            },
        )

        with (
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
            patch(
                "products.ai_observability.backend.ai_blobs.object_storage.get_presigned_url",
                return_value="https://signed",
            ),
        ):
            mock_client = mock_client_class.return_value
            mock_client.complete.return_value = MagicMock(
                parsed=BooleanEvalResult(verdict=True, reasoning="ok"),
                usage=MagicMock(input_tokens=1, output_tokens=1, total_tokens=1),
            )
            execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        content = mock_client.complete.call_args.args[0].messages[0]["content"]
        if attaches_image:
            assert AttachmentPart(mime_type="image/jpeg", url="https://signed") in content
            assert "user: [image 1] What does this chart show?" in content[-1]["text"]
            assert "assistant: [image 2] Sales rose in March." in content[-1]["text"]
        else:
            assert isinstance(content, str)
            assert "[image" not in content
            assert "What does this chart show?" in content

    @pytest.mark.parametrize(
        "oversized_input",
        [
            pytest.param(
                [{"role": "user", "content": f"message {i}: " + "x" * 200} for i in range(3000)],
                id="many_lines",
            ),
            pytest.param([{"role": "user", "content": "x" * 600_000}], id="single_line_blob"),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_bounds_oversized_input(self, oversized_input, setup_data, active_key_config):
        team = setup_data["team"]
        evaluation_obj = setup_data["evaluation"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response factually accurate?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": oversized_input,
                "$ai_output_choices": [{"role": "assistant", "content": "ok"}],
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_response = MagicMock()
            mock_response.parsed = BooleanEvalResult(verdict=True, reasoning="ok")
            mock_response.usage = MagicMock(input_tokens=1, output_tokens=1, total_tokens=1)
            mock_client.complete.return_value = mock_response

            execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            sent_prompt = mock_client.complete.call_args.args[0].messages[0]["content"]
            raw_size = sum(len(message["content"]) for message in oversized_input)
            assert len(sent_prompt) <= EVENT_TEXT_MAX_CHARS
            assert len(sent_prompt) < raw_size
            assert sent_prompt.endswith("\n\nOutput: assistant: ok")

    @pytest.mark.parametrize(
        "output_config,expected_verdict,expected_applicable",
        [
            pytest.param({}, False, None, id="without_na"),
            pytest.param({"allows_na": True}, None, False, id="with_na"),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_skips_on_context_window_exceeded(
        self, output_config, expected_verdict, expected_applicable, setup_data, active_key_config
    ):
        team = setup_data["team"]
        evaluation_obj = setup_data["evaluation"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response factually accurate?"},
            "output_type": "boolean",
            "output_config": output_config,
            "team_id": team.id,
        }
        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_client.complete.side_effect = ContextWindowExceededError(
                "prompt is too long: 300000 tokens > 272000 maximum"
            )

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        assert result["skipped"] is True
        assert result["skip_reason"] == "context_window_exceeded"
        assert result["verdict"] is expected_verdict
        assert result.get("applicable") is expected_applicable
        assert result.get("terminal_user_error") is not True
        assert "model" not in result
        mock_client.complete.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_skips_on_content_filter(self, setup_data, active_key_config):
        team = setup_data["team"]
        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response factually accurate?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }
        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            mock_client_class.return_value.complete.side_effect = ContentFilteredError(
                "Could not parse response content as the request was rejected by the content filter"
            )

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        assert result["skipped"] is True
        assert result["skip_reason"] == "content_filtered"
        assert result.get("terminal_user_error") is not True
        assert result["model"]

    @pytest.mark.parametrize(
        "output_config,expected_verdict,expected_applicable",
        [
            pytest.param({}, False, None, id="without_na"),
            pytest.param({"allows_na": True}, None, False, id="with_na"),
        ],
    )
    @pytest.mark.parametrize("output_type", ["boolean", "numeric", "categorical"])
    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_skips_on_output_limit(
        self, output_config, expected_verdict, expected_applicable, output_type, setup_data, active_key_config
    ):
        team = setup_data["team"]
        evaluation_obj = setup_data["evaluation"]
        if output_type == "categorical":
            output_config = {**output_config, "options": [{"key": "resolved", "label": "Resolved"}]}

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response factually accurate?"},
            "output_type": output_type,
            "output_config": output_config,
            "team_id": team.id,
        }
        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_client.complete.side_effect = OutputTokenLimitError(
                "Could not finish the message because max_tokens or model output limit was reached."
            )

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        assert result["skipped"] is True
        assert result["skip_reason"] == "output_limit_exceeded"
        assert result["result_type"] == output_type
        if output_type == "boolean":
            assert result["verdict"] is expected_verdict
        else:
            assert "verdict" not in result
        assert result.get("applicable") is expected_applicable
        assert result.get("terminal_user_error") is not True
        # The model ran and the call was billed, so attribution stays on the result.
        assert result["model"]
        assert result["provider"]
        mock_client.complete.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_numeric_telemetry_omits_customer_score(self, setup_data: dict[str, Any]) -> None:
        evaluation = {"id": str(setup_data["evaluation"].id), "name": "Quality", "evaluation_type": "hog"}
        result: EvaluationActivityResult = {
            "result_type": "numeric",
            "score": 123.45,
            "reasoning": "Customer content",
            "allows_na": False,
        }
        with patch("posthog.tasks.usage_report.get_ph_client") as capture:
            await emit_internal_telemetry_activity(
                EmitInternalTelemetryInputs(evaluation=evaluation, team_id=setup_data["team"].id, result=result)
            )

        capture.return_value.capture.assert_called_once()
        properties = capture.return_value.capture.call_args.kwargs["properties"]
        assert properties["result_type"] == "numeric"
        assert "score" not in properties
        assert "reasoning" not in properties
        event_properties = build_evaluation_event_properties(evaluation, result, datetime(2026, 7, 1, tzinfo=UTC))
        assert event_properties["$ai_evaluation_numeric_result"] == 123.45

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_emit_evaluation_event_activity(self, setup_data):
        """Test emitting evaluation event"""
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
        }

        event_data = create_mock_event_data(team.id, properties={})

        result: EvaluationActivityResult = {
            "result_type": "boolean",
            "verdict": True,
            "reasoning": "Test passed",
            "allows_na": False,
            "model": "gpt-5-mini",
            "provider": "openai",
            "input_tokens": 42,
            "output_tokens": 18,
        }

        with patch("posthog.temporal.ai_observability.team_capture.get_team_api_token") as mock_team_get:
            with patch("posthog.temporal.ai_observability.team_capture.capture_ai_internal") as mock_capture:
                mock_team_get.return_value = team.api_token
                mock_capture.return_value = MagicMock(status_code=200, raise_for_status=MagicMock())

                await emit_evaluation_event_activity(
                    EmitEvaluationEventInputs(
                        evaluation=evaluation,
                        event_data=event_data,
                        result=result,
                        start_time=datetime(2024, 1, 1, 12, 0, 0),
                    )
                )

                mock_capture.assert_called_once()
                call_kwargs = mock_capture.call_args[1]
                assert call_kwargs["event_name"] == "$ai_evaluation"
                assert call_kwargs["token"] == team.api_token
                assert call_kwargs["process_person_profile"] is True
                props = call_kwargs["properties"]
                assert props["$ai_evaluation_result"] is True
                assert props["$ai_evaluation_result_type"] == "boolean"
                assert props["$ai_model"] == "gpt-5-mini"
                assert props["$ai_provider"] == "openai"
                assert props["$ai_input_tokens"] == 42
                assert props["$ai_output_tokens"] == 18
                assert props["$ai_evaluation_type"] == "online"

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "expected_trigger,backfill_id",
        [
            pytest.param("live", None, id="live"),
            pytest.param("backfill", "bf-1", id="backfill"),
        ],
    )
    async def test_emit_evaluation_event_activity_stamps_trigger_and_timestamp(
        self, setup_data, expected_trigger: str, backfill_id: str | None
    ):
        team = setup_data["team"]
        event_data = create_mock_event_data(team.id, timestamp="2026-08-01T12:00:00+00:00")
        start_time = datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC)
        result: EvaluationActivityResult = {
            "result_type": "boolean",
            "verdict": True,
            "reasoning": "Test passed",
            "allows_na": False,
        }

        with patch("posthog.temporal.ai_observability.team_capture.get_team_api_token", return_value=team.api_token):
            with patch("posthog.temporal.ai_observability.team_capture.capture_ai_internal") as mock_capture:
                mock_capture.return_value = MagicMock(status_code=200, raise_for_status=MagicMock())

                await emit_evaluation_event_activity(
                    EmitEvaluationEventInputs(
                        evaluation={"id": str(setup_data["evaluation"].id), "name": "Test Evaluation"},
                        event_data=event_data,
                        result=result,
                        start_time=start_time,
                        backfill_id=backfill_id,
                    )
                )

        call_kwargs = mock_capture.call_args[1]
        props = call_kwargs["properties"]
        assert props["$ai_evaluation_trigger"] == expected_trigger
        if backfill_id:
            assert props["$ai_evaluation_backfill_id"] == backfill_id
            # Offset inside the unit's second, so verdicts that would share an ingestion dedup
            # key no longer do.
            assert call_kwargs["timestamp"] == backfill_verdict_timestamp(
                datetime.fromisoformat(event_data["timestamp"]),
                str(setup_data["evaluation"].id),
                backfill_id,
                str(event_data["uuid"]),
            )
        else:
            assert "$ai_evaluation_backfill_id" not in props
            assert call_kwargs["timestamp"] == start_time

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "status_code,should_raise",
        [
            pytest.param(402, False, id="billing_limit_is_swallowed"),
            pytest.param(500, True, id="server_error_still_raises"),
        ],
    )
    async def test_emit_evaluation_event_activity_billing_limit(self, setup_data, status_code: int, should_raise: bool):
        team = setup_data["team"]
        evaluation = {"id": str(setup_data["evaluation"].id), "name": "Test Evaluation"}
        event_data = create_mock_event_data(team.id, properties={})
        result: EvaluationActivityResult = {
            "result_type": "boolean",
            "verdict": True,
            "reasoning": "Test passed",
            "allows_na": False,
            "model": "gpt-5-mini",
            "provider": "openai",
        }

        capture_result = MagicMock(
            raise_for_status=MagicMock(side_effect=CaptureInternalError("boom", status_code=status_code))
        )
        inputs = EmitEvaluationEventInputs(
            evaluation=evaluation,
            event_data=event_data,
            result=result,
            start_time=datetime(2024, 1, 1, 12, 0, 0),
        )

        with patch(
            "posthog.temporal.ai_observability.team_capture.get_team_api_token",
            return_value=team.api_token,
        ):
            with patch(
                "posthog.temporal.ai_observability.team_capture.capture_ai_internal",
                return_value=capture_result,
            ):
                if should_raise:
                    with pytest.raises(CaptureInternalError):
                        await emit_evaluation_event_activity(inputs)
                else:
                    await emit_evaluation_event_activity(inputs)

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "skip_reason, model, provider, input_tokens, output_tokens, expects_attribution",
        [
            # Nothing reached a provider, so attributing a model would invent a call that never ran.
            pytest.param("trace_errored", None, None, 0, 0, False, id="no_call_made"),
            # The model ran and billed before its answer turned out to be unreadable.
            pytest.param("unparsable_response", "gpt-5-mini", "openai", 11, 7, True, id="call_billed"),
        ],
    )
    async def test_emit_evaluation_event_activity_attributes_only_a_skip_that_called_a_model(
        self, setup_data, skip_reason, model, provider, input_tokens, output_tokens, expects_attribution
    ):
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
        }

        event_data = create_mock_event_data(team.id, properties={})

        result: EvaluationActivityResult = {
            "result_type": "boolean",
            "verdict": False,
            "reasoning": "Evaluation skipped.",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "is_byok": False,
            "key_id": None,
            "allows_na": False,
            "skipped": True,
            "skip_reason": skip_reason,
        }
        if model is not None and provider is not None:
            result["model"] = model
            result["provider"] = provider

        with patch("posthog.temporal.ai_observability.team_capture.get_team_api_token") as mock_team_get:
            with patch("posthog.temporal.ai_observability.team_capture.capture_ai_internal") as mock_capture:
                mock_team_get.return_value = team.api_token
                mock_capture.return_value = MagicMock(status_code=200, raise_for_status=MagicMock())

                await emit_evaluation_event_activity(
                    EmitEvaluationEventInputs(
                        evaluation=evaluation,
                        event_data=event_data,
                        result=result,
                        start_time=datetime(2024, 1, 1, 12, 0, 0),
                    )
                )

                props = mock_capture.call_args[1]["properties"]

        assert props["$ai_evaluation_skipped"] is True
        assert props["$ai_evaluation_skip_reason"] == skip_reason
        assert props["$ai_evaluation_result_type"] == "boolean"
        assert props["$ai_evaluation_result"] is False
        if expects_attribution:
            assert props["$ai_model"] == model
            assert props["$ai_provider"] == provider
            assert props["$ai_input_tokens"] == input_tokens
            assert props["$ai_output_tokens"] == output_tokens
        else:
            for cost_key in (
                "$ai_model",
                "$ai_provider",
                "$ai_input_tokens",
                "$ai_output_tokens",
                "$ai_evaluation_model",
                "$ai_evaluation_provider",
                "$ai_evaluation_key_type",
                "$ai_evaluation_key_id",
            ):
                assert cost_key not in props, f"{cost_key} must be omitted when no model was called"

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_emit_evaluation_event_activity_sentiment_omits_boolean_and_cost_props(self, setup_data):
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Sentiment Evaluation",
            "evaluation_type": "sentiment",
        }
        event_data = create_mock_event_data(team.id, properties={"$ai_trace_id": "trace-1"})
        result: EvaluationActivityResult = {
            "result_type": "sentiment",
            "reasoning": "Classified 1 user message as positive.",
            "sentiment_label": "positive",
            "sentiment_score": 0.9,
            "sentiment_scores": {"positive": 0.9, "neutral": 0.08, "negative": 0.02},
            "sentiment_messages": {
                "0": {"label": "positive", "score": 0.9, "scores": {"positive": 0.9, "neutral": 0.08, "negative": 0.02}}
            },
            "sentiment_message_count": 1,
        }

        with patch("posthog.temporal.ai_observability.team_capture.get_team_api_token") as mock_team_get:
            with patch("posthog.temporal.ai_observability.team_capture.capture_ai_internal") as mock_capture:
                mock_team_get.return_value = team.api_token
                mock_capture.return_value = MagicMock(status_code=200, raise_for_status=MagicMock())

                await emit_evaluation_event_activity(
                    EmitEvaluationEventInputs(
                        evaluation=evaluation,
                        event_data=event_data,
                        result=result,
                        start_time=datetime(2024, 1, 1, 12, 0, 0),
                    )
                )

                props = mock_capture.call_args[1]["properties"]

        assert props["$ai_evaluation_runtime"] == "sentiment"
        assert props["$ai_evaluation_result_type"] == "sentiment"
        assert props["$ai_sentiment_label"] == "positive"
        assert props["$ai_sentiment_score"] == 0.9
        assert props["$ai_sentiment_message_count"] == 1
        assert "$ai_evaluation_result" not in props
        assert "$ai_evaluation_allows_na" not in props
        assert "$ai_model" not in props
        assert "$ai_provider" not in props

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_emit_evaluation_event_activity_sentiment_skipped_omits_sentiment_props(self, setup_data):
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Sentiment Evaluation",
            "evaluation_type": "sentiment",
        }
        event_data = create_mock_event_data(team.id, properties={"$ai_trace_id": "trace-1"})
        result: EvaluationActivityResult = {
            "result_type": "sentiment",
            "reasoning": "No user messages found; sentiment evaluation skipped.",
            "skipped": True,
            "skip_reason": "no_user_messages",
        }

        with patch("posthog.temporal.ai_observability.team_capture.get_team_api_token") as mock_team_get:
            with patch("posthog.temporal.ai_observability.team_capture.capture_ai_internal") as mock_capture:
                mock_team_get.return_value = team.api_token
                mock_capture.return_value = MagicMock(status_code=200, raise_for_status=MagicMock())

                await emit_evaluation_event_activity(
                    EmitEvaluationEventInputs(
                        evaluation=evaluation,
                        event_data=event_data,
                        result=result,
                        start_time=datetime(2024, 1, 1, 12, 0, 0),
                    )
                )

                props = mock_capture.call_args[1]["properties"]

        assert props["$ai_evaluation_result_type"] == "sentiment"
        assert props["$ai_evaluation_skipped"] is True
        assert props["$ai_evaluation_skip_reason"] == "no_user_messages"
        assert "$ai_sentiment_label" not in props
        assert "$ai_sentiment_score" not in props
        assert "$ai_sentiment_scores" not in props
        assert "$ai_sentiment_messages" not in props
        assert "$ai_sentiment_message_count" not in props
        assert "$ai_evaluation_result" not in props
        assert "$ai_evaluation_allows_na" not in props

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "event_data,expects_thin_reference",
        [
            pytest.param({"uuid": "g1", "team_id": 1}, True, id="thin_reference_reaches_the_activity"),
            pytest.param(create_mock_event_data(team_id=1, uuid="g1"), False, id="full_event_is_used_as_is"),
        ],
    )
    async def test_the_event_never_travels_through_the_workflow(
        self, event_data: dict[str, Any], expects_thin_reference: bool
    ):
        seen_inputs: list[RunLocalEvaluationInputs] = []

        @activity.defn(name="run_local_evaluation_activity")
        async def mock_run_local_evaluation(inputs: RunLocalEvaluationInputs) -> LocalEvaluationOutcome:
            seen_inputs.append(inputs)
            return LocalEvaluationOutcome(
                evaluation=_local_evaluation(id=inputs.evaluation_id, evaluation_config={}),
                result={"result_type": "boolean", "verdict": True, "reasoning": "ok", "allows_na": False},
                emitted=True,
            )

        task_queue = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[RunEvaluationWorkflow],
                activities=[mock_run_local_evaluation],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                await env.client.execute_workflow(
                    RunEvaluationWorkflow.run,
                    RunEvaluationInputs(evaluation_id="eval-1", event_data=event_data, backfill_id="bf-1"),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                )

        assert [inputs.backfill_id for inputs in seen_inputs] == ["bf-1"]
        assert [("properties" not in inputs.event_data) for inputs in seen_inputs] == [expects_thin_reference]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "evaluation_type",
        [pytest.param("hog", id="hog"), pytest.param("sentiment", id="sentiment")],
    )
    async def test_run_local_evaluation_activity_hydrates_a_thin_reference(self, evaluation_type: str):
        full_event = create_mock_event_data(team_id=1, uuid="g1")
        evaluation = _local_evaluation(evaluation_type=evaluation_type)
        graded: list[dict[str, Any]] = []

        async def fake_run(_evaluation: dict[str, Any], event_data: dict[str, Any]) -> EvaluationActivityResult:
            graded.append(event_data)
            return {"result_type": "boolean", "verdict": True, "reasoning": "ok", "allows_na": False}

        module = "posthog.temporal.ai_observability.evaluation_workflow_activities"
        with (
            patch(f"{module}.fetch_evaluation", return_value=evaluation),
            patch(HYDRATE_FETCH, return_value=full_event) as mock_fetch,
            patch(f"{module}.run_hog_eval_for_event", side_effect=fake_run),
            patch(f"{module}.run_sentiment_eval", side_effect=fake_run),
            patch(f"{module}.emit_generation_evaluation_event", new_callable=AsyncMock) as mock_emit,
        ):
            outcome = await run_local_evaluation_activity(
                RunLocalEvaluationInputs(
                    evaluation_id="eval-1",
                    event_data=dict(THIN_REFERENCE),
                    start_time=datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
                )
            )

        assert mock_fetch.call_count == 1
        assert graded == [full_event]
        assert outcome.emitted is True
        mock_emit.assert_awaited_once()
        assert mock_emit.await_args_list[0].args[0].event_data == full_event

    @pytest.mark.asyncio
    @pytest.mark.parametrize("evaluation_type", ["hog", "sentiment"])
    @pytest.mark.parametrize("change", [{"enabled": False}, {"deleted": True}], ids=["disabled", "deleted"])
    async def test_backfill_does_not_run_a_local_evaluation_turned_off(
        self, evaluation_type: str, change: dict[str, bool]
    ) -> None:
        evaluation = _local_evaluation(
            **{"evaluation_type": evaluation_type, "enabled": True, "deleted": False, **change}
        )
        module = "posthog.temporal.ai_observability.evaluation_workflow_activities"
        with (
            patch(f"{module}.fetch_evaluation", return_value=evaluation),
            patch(f"{module}.run_hog_eval_for_event", new_callable=AsyncMock) as run_hog,
            patch(f"{module}.run_sentiment_eval", new_callable=AsyncMock) as run_sentiment,
            patch(f"{module}.emit_generation_evaluation_event", new_callable=AsyncMock) as emit,
        ):
            outcome = await run_local_evaluation_activity(
                RunLocalEvaluationInputs(
                    evaluation_id="eval-1",
                    event_data=dict(THIN_REFERENCE),
                    start_time=datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
                    backfill_id="B",
                )
            )

        assert (outcome.result, outcome.emitted) == (None, False)
        run_hog.assert_not_awaited()
        run_sentiment.assert_not_awaited()
        emit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_generation_emit_activity_hydrates_a_thin_reference(self):
        full_event = create_mock_event_data(team_id=1, uuid="g1")
        with (
            patch(HYDRATE_FETCH, return_value=full_event) as mock_fetch,
            patch(
                "posthog.temporal.ai_observability.evaluation_workflow_activities.capture_ai_internal_for_team"
            ) as mock_capture,
        ):
            await emit_evaluation_event_activity(
                EmitEvaluationEventInputs(
                    evaluation=_local_evaluation(evaluation_type="llm_judge"),
                    event_data=dict(THIN_REFERENCE),
                    result={"result_type": "boolean", "verdict": True, "reasoning": "ok", "allows_na": False},
                    start_time=datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
                )
            )

        assert mock_fetch.call_count == 1
        assert mock_capture.call_args.kwargs["properties"]["$ai_target_event_id"] == full_event["uuid"]

    def test_the_llm_judge_activity_hydrates_a_thin_reference(self):
        full_event = create_mock_event_data(team_id=1, uuid="g1")
        with (
            patch(HYDRATE_FETCH, return_value=full_event) as mock_fetch,
            patch(
                "posthog.temporal.ai_observability.evaluation_llm_judge.extract_event_io",
                side_effect=AssertionError("stop after hydration"),
            ),
        ):
            with pytest.raises(AssertionError, match="stop after hydration"):
                run_generation_llm_judge(
                    ExecuteLLMJudgeInputs(
                        evaluation=_local_evaluation(
                            evaluation_type="llm_judge", evaluation_config={"prompt": "grade it"}
                        ),
                        event_data=dict(THIN_REFERENCE),
                    )
                )

        assert mock_fetch.call_count == 1

    @pytest.mark.parametrize("live", [pytest.param(True, id="live"), pytest.param(False, id="backfill")])
    @pytest.mark.parametrize(
        "attempt,retryable,live_delay",
        [
            pytest.param(1, True, timedelta(seconds=30), id="first attempt"),
            pytest.param(2, True, timedelta(seconds=90), id="second attempt"),
            pytest.param(3, False, None, id="last attempt"),
        ],
    )
    def test_a_missing_generation_gets_two_retries_before_it_fails_the_run(
        self, attempt: int, retryable: bool, live_delay: timedelta | None, live: bool
    ):
        reference = {**THIN_REFERENCE, "awaiting_ingestion": True} if live else dict(THIN_REFERENCE)
        env = ActivityEnvironment()
        env.info = dataclasses.replace(env.info, attempt=attempt)
        with patch(HYDRATE_FETCH, return_value=None):
            with pytest.raises(ApplicationError) as raised:
                env.run(hydrate_event_reference, reference)

        assert raised.value.type == "generation_not_found"
        assert raised.value.non_retryable is not retryable
        assert is_expected_activity_failure(raised.value) is (retryable or not live)
        assert isinstance(raised.value, GenerationNotFoundError) is (not retryable and not live)
        assert raised.value.next_retry_delay == (live_delay if live else None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "evaluation_type,output_type,expected_result_type",
        [
            ("hog", "boolean", "boolean"),
            ("hog", "numeric", "numeric"),
            ("sentiment", "sentiment", "sentiment"),
            ("llm_judge", "boolean", "boolean"),
        ],
    )
    async def test_an_expired_generation_is_skipped_without_grading_or_emitting(
        self, evaluation_type: str, output_type: str, expected_result_type: str
    ):
        evaluation = _local_evaluation(
            evaluation_type=evaluation_type,
            output_type=output_type,
            evaluation_config={"prompt": "grade it"},
            enabled=True,
            deleted=False,
        )
        module = "posthog.temporal.ai_observability.evaluation_workflow_activities"
        with (
            patch(HYDRATE_FETCH, return_value=None),
            patch(f"{module}.fetch_evaluation", return_value=evaluation),
            patch(f"{module}.run_hog_eval_for_event", new_callable=AsyncMock) as run_hog,
            patch(f"{module}.run_sentiment_eval", new_callable=AsyncMock) as run_sentiment,
            patch(f"{module}.emit_generation_evaluation_event", new_callable=AsyncMock) as emit,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.call_llm_judge") as call_judge,
        ):
            if evaluation_type == "llm_judge":
                result = run_generation_llm_judge(
                    ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=dict(THIN_REFERENCE))
                )
            else:
                outcome = await run_local_evaluation_activity(
                    RunLocalEvaluationInputs(
                        evaluation_id="eval-1",
                        event_data=dict(THIN_REFERENCE),
                        start_time=datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
                        backfill_id="B",
                    )
                )
                assert outcome.emitted is False
                assert outcome.result is not None
                result = outcome.result

        assert result["skipped"] is True
        assert result["skip_reason"] == GENERATION_NOT_FOUND
        assert result["result_type"] == expected_result_type
        run_hog.assert_not_awaited()
        run_sentiment.assert_not_awaited()
        emit.assert_not_awaited()
        call_judge.assert_not_called()

    def test_parse_inputs(self):
        """Test that parse_inputs correctly parses workflow inputs"""
        event_data = create_mock_event_data(team_id=1)
        inputs = ["eval-123", json.dumps(event_data)]

        parsed = RunEvaluationWorkflow.parse_inputs(inputs)

        assert parsed.evaluation_id == "eval-123"
        assert parsed.event_data == event_data

    @pytest.mark.asyncio
    async def test_terminal_user_error_disables_emails_without_emitting_evaluation_event(self):
        calls: list[str] = []

        @activity.defn(name="run_local_evaluation_activity")
        async def mock_run_local_evaluation(inputs: RunLocalEvaluationInputs) -> LocalEvaluationOutcome:
            calls.append("local_eval")
            return LocalEvaluationOutcome(
                evaluation={
                    "id": inputs.evaluation_id,
                    "name": "Hog eval",
                    "evaluation_type": "hog",
                    "evaluation_config": {},
                    "output_type": "boolean",
                    "output_config": {},
                    "team_id": 1,
                },
                result={
                    "result_type": "boolean",
                    "verdict": False,
                    "reasoning": "Must return boolean, got int: 42",
                    "allows_na": False,
                    "skipped": True,
                    "skip_reason": "hog_error",
                    "terminal_user_error": True,
                    "status_reason": "hog_error",
                },
                emitted=False,
            )

        @activity.defn(name="disable_evaluation_activity")
        async def mock_disable_evaluation(
            evaluation_id: str, team_id: int, reason: str, reason_detail: str | None = None
        ) -> bool:
            calls.append(f"disable:{evaluation_id}:{team_id}:{reason}:{reason_detail}")
            return True

        @activity.defn(name="send_evaluation_disabled_email_activity")
        async def mock_send_evaluation_disabled_email(inputs: SendEvaluationDisabledEmailInputs) -> None:
            calls.append(f"email:{inputs.evaluation_id}:{inputs.status_reason}:{inputs.human_readable_reason}")

        @activity.defn(name="emit_evaluation_event_activity")
        async def mock_emit_evaluation_event(inputs: EmitEvaluationEventInputs) -> None:
            calls.append("emit")
            raise AssertionError("terminal user errors must not emit $ai_evaluation")

        task_queue = str(uuid.uuid4())
        evaluation_id = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[RunEvaluationWorkflow],
                activities=[
                    mock_run_local_evaluation,
                    mock_disable_evaluation,
                    mock_send_evaluation_disabled_email,
                    mock_emit_evaluation_event,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                result: WorkflowResult = await env.client.execute_workflow(
                    RunEvaluationWorkflow.run,
                    RunEvaluationInputs(
                        evaluation_id=evaluation_id,
                        event_data=create_mock_event_data(team_id=1),
                    ),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                )

        assert calls == [
            "local_eval",
            f"disable:{evaluation_id}:1:hog_error:Must return boolean, got int: 42",
            (
                f"email:{evaluation_id}:hog_error:"
                "The Hog evaluation code failed. Fix the code before re-enabling this evaluation."
            ),
        ]
        assert result["evaluation_id"] == evaluation_id
        assert result["evaluation_type"] == "hog"
        assert result["skipped"] is True
        assert result["skip_reason"] == "hog_error"
        assert result["message"] == "Must return boolean, got int: 42"

    @pytest.mark.asyncio
    async def test_telemetry_failure_does_not_fail_an_emitted_judge_run(self):
        # The emit already happened; failing the workflow here would re-run it on a manual
        # retry and emit the evaluation a second time.
        emits: list[str] = []

        @activity.defn(name="run_local_evaluation_activity")
        async def mock_run_local_evaluation(inputs: RunLocalEvaluationInputs) -> LocalEvaluationOutcome:
            return LocalEvaluationOutcome(
                evaluation={
                    "id": inputs.evaluation_id,
                    "name": "Boolean evaluation",
                    "evaluation_type": "llm_judge",
                    "evaluation_config": {"prompt": "Is the answer grounded?"},
                    "output_type": "boolean",
                    "output_config": {},
                    "team_id": 1,
                },
                result=None,
                emitted=False,
            )

        @activity.defn(name="execute_llm_judge_activity")
        async def mock_execute_llm_judge(_: ExecuteLLMJudgeInputs) -> EvaluationActivityResult:
            return {
                "result_type": "boolean",
                "verdict": True,
                "reasoning": "ok",
                "allows_na": False,
                "model": "gpt-6-luna",
                "provider": "openai",
            }

        @activity.defn(name="emit_evaluation_event_activity")
        async def mock_emit_evaluation_event(_: EmitEvaluationEventInputs) -> None:
            emits.append("emit")

        @activity.defn(name="emit_internal_telemetry_activity")
        async def mock_emit_internal_telemetry(_: EmitInternalTelemetryInputs) -> None:
            raise ApplicationError("telemetry down", non_retryable=True)

        task_queue = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[RunEvaluationWorkflow],
                activities=[
                    mock_run_local_evaluation,
                    mock_execute_llm_judge,
                    mock_emit_evaluation_event,
                    mock_emit_internal_telemetry,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                result: WorkflowResult = await env.client.execute_workflow(
                    RunEvaluationWorkflow.run,
                    RunEvaluationInputs(
                        evaluation_id=str(uuid.uuid4()),
                        event_data=create_mock_event_data(team_id=1),
                    ),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                )

        assert result["verdict"] is True
        assert emits == ["emit"]

    @pytest.mark.asyncio
    async def test_pre_patch_hog_history_replays_against_new_code(self, monkeypatch):
        @activity.defn(name="fetch_evaluation_activity")
        async def mock_fetch_evaluation(inputs: RunEvaluationInputs) -> dict[str, Any]:
            return {
                "id": inputs.evaluation_id,
                "name": "Hog eval",
                "evaluation_type": "hog",
                "evaluation_config": {},
                "output_type": "boolean",
                "output_config": {},
                "team_id": 1,
            }

        @activity.defn(name="execute_hog_eval_activity")
        async def mock_execute_hog_eval(
            evaluation: dict[str, Any], event_data: dict[str, Any]
        ) -> EvaluationActivityResult:
            return {
                "result_type": "boolean",
                "verdict": True,
                "reasoning": "",
                "allows_na": False,
            }

        @activity.defn(name="emit_evaluation_event_activity")
        async def mock_emit_evaluation_event(_: EmitEvaluationEventInputs) -> None:
            return

        original_patched = run_evaluation_module.temporalio.workflow.patched

        def pre_patch(patch_id: str) -> bool:
            if patch_id in ("remove-per-evaluation-signal-2026-08", "merge-local-eval-activities-2026-09"):
                return False
            return original_patched(patch_id)

        task_queue = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[RunEvaluationWorkflow],
                activities=[mock_fetch_evaluation, mock_execute_hog_eval, mock_emit_evaluation_event],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                monkeypatch.setattr(run_evaluation_module.temporalio.workflow, "patched", pre_patch)
                try:
                    handle = await env.client.start_workflow(
                        RunEvaluationWorkflow.run,
                        RunEvaluationInputs(
                            evaluation_id="pre-patch-hog-evaluation",
                            event_data=create_mock_event_data(team_id=1),
                        ),
                        id=str(uuid.uuid4()),
                        task_queue=task_queue,
                    )
                    result: WorkflowResult = await handle.result()
                    history = await handle.fetch_history()
                finally:
                    monkeypatch.setattr(run_evaluation_module.temporalio.workflow, "patched", original_patched)

        assert result["verdict"] is True

        # A pre-patch hog run recorded fetch/execute/emit commands; the new code must replay them.
        await Replayer(
            workflows=[RunEvaluationWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ).replay_workflow(history)

    @pytest.mark.asyncio
    async def test_merged_local_eval_result_is_not_emitted_again_by_the_workflow(self):
        @activity.defn(name="run_local_evaluation_activity")
        async def mock_run_local_evaluation(inputs: RunLocalEvaluationInputs) -> LocalEvaluationOutcome:
            return LocalEvaluationOutcome(
                evaluation={
                    "id": inputs.evaluation_id,
                    "name": "Hog eval",
                    "evaluation_type": "hog",
                    "evaluation_config": {},
                    "output_type": "boolean",
                    "output_config": {},
                    "team_id": 1,
                },
                result={
                    "result_type": "boolean",
                    "verdict": True,
                    "reasoning": "",
                    "allows_na": False,
                },
                emitted=True,
            )

        @activity.defn(name="emit_evaluation_event_activity")
        async def mock_emit_evaluation_event(inputs: EmitEvaluationEventInputs) -> None:
            raise AssertionError("the merged activity already emitted; the workflow must not emit again")

        task_queue = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[RunEvaluationWorkflow],
                activities=[mock_run_local_evaluation, mock_emit_evaluation_event],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                result: WorkflowResult = await env.client.execute_workflow(
                    RunEvaluationWorkflow.run,
                    RunEvaluationInputs(
                        evaluation_id=str(uuid.uuid4()),
                        event_data=create_mock_event_data(team_id=1),
                    ),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                )

        assert result["verdict"] is True
        assert result["skipped"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "change,skip_reason,evaluation_type",
        [({"enabled": False}, "evaluation_disabled", "llm_judge"), ({"deleted": True}, "evaluation_deleted", "hog")],
    )
    async def test_backfill_run_fails_before_the_judge_for_a_disabled_evaluation(
        self, change: dict[str, bool], skip_reason: str, evaluation_type: str
    ) -> None:
        @activity.defn(name="run_local_evaluation_activity")
        async def mock_run_local_evaluation(inputs: RunLocalEvaluationInputs) -> LocalEvaluationOutcome:
            evaluation = {
                "id": inputs.evaluation_id,
                "evaluation_type": evaluation_type,
                "output_type": "boolean",
                "team_id": 1,
                "enabled": True,
                "deleted": False,
            }
            return LocalEvaluationOutcome(evaluation={**evaluation, **change}, result=None, emitted=False)

        @activity.defn(name="execute_llm_judge_activity")
        async def mock_judge(inputs: ExecuteLLMJudgeInputs) -> EvaluationActivityResult:
            raise AssertionError("a backfill must not bill a judge call for a disabled evaluation")

        task_queue = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[RunEvaluationWorkflow],
                activities=[mock_run_local_evaluation, mock_judge],
                workflow_runner=UnsandboxedWorkflowRunner(),
                interceptors=[EvalsMetricsInterceptor()],
            ):
                with (
                    patch("posthog.temporal.ai_observability.metrics.increment_workflow_finished") as finished,
                    pytest.raises(WorkflowFailureError) as failure,
                ):
                    await env.client.execute_workflow(
                        RunEvaluationWorkflow.run,
                        RunEvaluationInputs(
                            evaluation_id=str(uuid.uuid4()),
                            event_data=create_mock_event_data(team_id=1),
                            backfill_id="B",
                        ),
                        id=str(uuid.uuid4()),
                        task_queue=task_queue,
                        execution_timeout=timedelta(minutes=5),
                    )

        assert isinstance(failure.value.cause, ApplicationError)
        assert failure.value.cause.type == skip_reason
        finished.assert_called_once_with("SKIPPED", evaluation_type)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("evaluation_type", ["hog", "llm_judge"])
    async def test_backfill_run_reports_an_expired_generation_as_skipped_without_emitting(
        self, evaluation_type: str
    ) -> None:
        evaluation = _local_evaluation(evaluation_type=evaluation_type, enabled=True, deleted=False)

        @activity.defn(name="run_local_evaluation_activity")
        async def mock_run_local_evaluation(inputs: RunLocalEvaluationInputs) -> LocalEvaluationOutcome:
            local_result = build_generation_not_found_result(evaluation) if evaluation_type == "hog" else None
            return LocalEvaluationOutcome(evaluation=evaluation, result=local_result, emitted=False)

        @activity.defn(name="execute_llm_judge_activity")
        async def mock_judge(inputs: ExecuteLLMJudgeInputs) -> EvaluationActivityResult:
            return build_generation_not_found_result(inputs.evaluation)

        @activity.defn(name="emit_evaluation_event_activity")
        async def mock_emit(inputs: EmitEvaluationEventInputs) -> None:
            raise AssertionError("an expired generation has nothing for an $ai_evaluation event to describe")

        task_queue = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[RunEvaluationWorkflow],
                activities=[mock_run_local_evaluation, mock_judge, mock_emit],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                result: WorkflowResult = await env.client.execute_workflow(
                    RunEvaluationWorkflow.run,
                    RunEvaluationInputs(evaluation_id="eval-1", event_data=dict(THIN_REFERENCE), backfill_id="B"),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                    execution_timeout=timedelta(minutes=5),
                )

        assert result == {
            "skipped": True,
            "skip_reason": GENERATION_NOT_FOUND,
            "evaluation_id": "eval-1",
            "evaluation_type": evaluation_type,
            "verdict": None,
        }

    @pytest.mark.asyncio
    async def test_terminal_user_error_does_not_email_when_evaluation_was_already_disabled(self):
        calls: list[str] = []

        @activity.defn(name="run_local_evaluation_activity")
        async def mock_run_local_evaluation(inputs: RunLocalEvaluationInputs) -> LocalEvaluationOutcome:
            calls.append("local_eval")
            return LocalEvaluationOutcome(
                evaluation={
                    "id": inputs.evaluation_id,
                    "name": "Hog eval",
                    "evaluation_type": "hog",
                    "evaluation_config": {},
                    "output_type": "boolean",
                    "output_config": {},
                    "team_id": 1,
                },
                result={
                    "result_type": "boolean",
                    "verdict": False,
                    "reasoning": "Must return boolean, got int: 42",
                    "allows_na": False,
                    "skipped": True,
                    "skip_reason": "hog_error",
                    "terminal_user_error": True,
                    "status_reason": "hog_error",
                },
                emitted=False,
            )

        @activity.defn(name="disable_evaluation_activity")
        async def mock_disable_evaluation(
            evaluation_id: str, team_id: int, reason: str, reason_detail: str | None = None
        ) -> bool:
            calls.append(f"disable:{evaluation_id}:{team_id}:{reason}:{reason_detail}")
            return False

        @activity.defn(name="send_evaluation_disabled_email_activity")
        async def mock_send_evaluation_disabled_email(inputs: SendEvaluationDisabledEmailInputs) -> None:
            calls.append("email")
            raise AssertionError("already-disabled terminal errors must not send another email")

        task_queue = str(uuid.uuid4())
        evaluation_id = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[RunEvaluationWorkflow],
                activities=[
                    mock_run_local_evaluation,
                    mock_disable_evaluation,
                    mock_send_evaluation_disabled_email,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                result: WorkflowResult = await env.client.execute_workflow(
                    RunEvaluationWorkflow.run,
                    RunEvaluationInputs(
                        evaluation_id=evaluation_id,
                        event_data=create_mock_event_data(team_id=1),
                    ),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                )

        assert calls == [
            "local_eval",
            f"disable:{evaluation_id}:1:hog_error:Must return boolean, got int: 42",
        ]
        assert result["evaluation_id"] == evaluation_id
        assert result["skipped"] is True
        assert result["skip_reason"] == "hog_error"

    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_allows_na_applicable(self, setup_data, active_key_config):
        """Test LLM judge execution with allows_na=True when applicable"""
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response factually accurate?"},
            "output_type": "boolean",
            "output_config": {"allows_na": True},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client

            mock_parsed = BooleanWithNAEvalResult(outcome="pass", reasoning="The answer is correct")

            mock_response = MagicMock()
            mock_response.parsed = mock_parsed
            mock_response.usage = MagicMock(input_tokens=10, output_tokens=5, total_tokens=15)
            mock_client.complete.return_value = mock_response

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            assert result["verdict"] is True
            assert result["applicable"] is True
            assert result["reasoning"] == "The answer is correct"
            assert result["allows_na"] is True

    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_allows_na_not_applicable(self, setup_data, active_key_config):
        """Test LLM judge execution with allows_na=True when not applicable"""
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Check mathematical accuracy"},
            "output_type": "boolean",
            "output_config": {"allows_na": True},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "Hello, how are you?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "I'm doing well, thanks!"}],
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client

            mock_parsed = BooleanWithNAEvalResult(
                outcome="not_applicable", reasoning="This is a greeting, not a math problem"
            )

            mock_response = MagicMock()
            mock_response.parsed = mock_parsed
            mock_response.usage = MagicMock(input_tokens=10, output_tokens=5, total_tokens=15)
            mock_client.complete.return_value = mock_response

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            assert result["verdict"] is None
            assert result["applicable"] is False
            assert result["reasoning"] == "This is a greeting, not a math problem"
            assert result["allows_na"] is True

    @pytest.mark.parametrize(
        "ai_is_error_value",
        [
            pytest.param(True, id="bool_true"),
            pytest.param("true", id="string_true"),
            pytest.param("True", id="string_True_capitalized"),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_skips_errored_traces(self, ai_is_error_value: bool | str, setup_data):
        """Errored traces have no meaningful output — the judge must short-circuit instead of
        producing a verdict against an empty Output (which historically defaulted to true)."""
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response relevant?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [],
                "$ai_is_error": ai_is_error_value,
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            mock_client_class.assert_not_called()

        assert result["verdict"] is False
        assert result["skipped"] is True
        assert result["skip_reason"] == "trace_errored"
        assert result["allows_na"] is False
        assert result["input_tokens"] == 0
        assert result["output_tokens"] == 0
        assert result["total_tokens"] == 0
        assert "errored" in result["reasoning"].lower()
        # `model` / `provider` must be omitted so they don't get attributed to a phantom call
        # via `.get(..., DEFAULT_JUDGE_MODEL)` defaults in downstream consumers.
        assert "model" not in result
        assert "provider" not in result

    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_skips_errored_trace_with_allows_na(self, setup_data):
        """When N/A is allowed, errored traces should be marked inapplicable rather than verdict=false."""
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response relevant?"},
            "output_type": "boolean",
            "output_config": {"allows_na": True},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "Hi"}],
                "$ai_is_error": True,
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            mock_client_class.assert_not_called()

        assert result["verdict"] is None
        assert result["applicable"] is False
        assert result["allows_na"] is True
        assert result["skipped"] is True
        assert result["skip_reason"] == "trace_errored"

    @pytest.mark.parametrize(
        "error_props",
        [
            pytest.param({}, id="missing"),
            pytest.param({"$ai_is_error": False}, id="explicit_false"),
            pytest.param({"$ai_is_error": "false"}, id="string_false"),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_does_not_skip_when_not_errored(
        self, error_props: dict[str, Any], setup_data, active_key_config
    ):
        """Sanity check: traces without `$ai_is_error=true` still flow through to the LLM judge."""
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response relevant?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
                **error_props,
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client

            mock_response = MagicMock()
            mock_response.parsed = BooleanEvalResult(verdict=True, reasoning="Correct")
            mock_response.usage = MagicMock(input_tokens=10, output_tokens=5, total_tokens=15)
            mock_client.complete.return_value = mock_response

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            mock_client.complete.assert_called_once()

        assert result["verdict"] is True
        assert result.get("skipped") is not True

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_emit_evaluation_event_activity_allows_na_applicable(self, setup_data):
        """Test emitting evaluation event for applicable allows_na result"""
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
        }

        event_data = create_mock_event_data(team.id, properties={})

        result: EvaluationActivityResult = {
            "result_type": "boolean",
            "verdict": True,
            "reasoning": "Test passed",
            "applicable": True,
            "allows_na": True,
        }

        with patch("posthog.temporal.ai_observability.team_capture.get_team_api_token") as mock_team_get:
            with patch("posthog.temporal.ai_observability.team_capture.capture_ai_internal") as mock_capture:
                mock_team_get.return_value = team.api_token
                mock_capture.return_value = MagicMock(status_code=200, raise_for_status=MagicMock())

                await emit_evaluation_event_activity(
                    EmitEvaluationEventInputs(
                        evaluation=evaluation,
                        event_data=event_data,
                        result=result,
                        start_time=datetime(2024, 1, 1, 12, 0, 0),
                    )
                )

                mock_capture.assert_called_once()
                props = mock_capture.call_args[1]["properties"]
                assert props["$ai_evaluation_result"] is True
                assert props["$ai_evaluation_result_type"] == "boolean"
                assert props["$ai_evaluation_applicable"] is True
                assert props["$ai_evaluation_allows_na"] is True

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_emit_evaluation_event_activity_allows_na_not_applicable(self, setup_data):
        """Test emitting evaluation event for not applicable allows_na result"""
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
        }

        event_data = create_mock_event_data(team.id, properties={})

        result: EvaluationActivityResult = {
            "result_type": "boolean",
            "verdict": None,
            "reasoning": "Not applicable",
            "applicable": False,
            "allows_na": True,
        }

        with patch("posthog.temporal.ai_observability.team_capture.get_team_api_token") as mock_team_get:
            with patch("posthog.temporal.ai_observability.team_capture.capture_ai_internal") as mock_capture:
                mock_team_get.return_value = team.api_token
                mock_capture.return_value = MagicMock(status_code=200, raise_for_status=MagicMock())

                await emit_evaluation_event_activity(
                    EmitEvaluationEventInputs(
                        evaluation=evaluation,
                        event_data=event_data,
                        result=result,
                        start_time=datetime(2024, 1, 1, 12, 0, 0),
                    )
                )

                mock_capture.assert_called_once()
                props = mock_capture.call_args[1]["properties"]
                assert props["$ai_evaluation_result_type"] == "boolean"
                assert "$ai_evaluation_result" not in props
                assert props["$ai_evaluation_applicable"] is False
                assert props["$ai_evaluation_allows_na"] is True

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("initial_status,expected_disabled", [("active", True), ("paused", False)])
    async def test_disable_evaluation_activity(self, setup_data, initial_status: str, expected_disabled: bool) -> None:
        from posthog.models.activity_logging.activity_log import ActivityLog

        evaluation = setup_data["evaluation"]
        team = setup_data["team"]

        directory = await sync_to_async(
            lambda: EvaluationDirectory.objects.for_team(team.id).create(team=team, name="Quality")
        )()
        await sync_to_async(
            lambda: Evaluation.objects.filter(id=evaluation.id).update(
                directory=directory, status=initial_status, enabled=expected_disabled
            )
        )()
        await sync_to_async(evaluation.refresh_from_db)()

        assert evaluation.enabled is expected_disabled

        disabled = await disable_evaluation_activity(
            str(evaluation.id), team.id, "hog_error", "Must return boolean, got int: 42"
        )

        await sync_to_async(evaluation.refresh_from_db)()
        assert disabled is expected_disabled
        assert not evaluation.enabled
        assert evaluation.status == "error"
        assert evaluation.status_reason == "hog_error"
        assert evaluation.status_reason_detail == "Must return boolean, got int: 42"

        logs = await sync_to_async(
            lambda: list(ActivityLog.objects.filter(scope="Evaluation", item_id=str(evaluation.id), activity="updated"))
        )()
        assert len(logs) == 1
        detail = logs[0].detail
        assert detail is not None
        fields = {c["field"]: c for c in detail["changes"]}
        assert fields["status"]["before"] == initial_status
        assert fields["status"]["after"] == "error"
        assert fields["status_reason"]["after"] == "hog_error"
        assert fields["status_reason_detail"]["after"] == "Must return boolean, got int: 42"
        assert logs[0].is_system is True

        disabled_again = await disable_evaluation_activity(
            str(evaluation.id), team.id, "hog_error", "Must return boolean, got int: 42"
        )

        logs_after_retry = await sync_to_async(
            lambda: ActivityLog.objects.filter(
                scope="Evaluation", item_id=str(evaluation.id), activity="updated"
            ).count()
        )()
        assert disabled_again is False
        assert logs_after_retry == 1

    @pytest.mark.django_db(transaction=True)
    def test_successful_execution_does_not_disable_evaluation(self, setup_data):
        evaluation = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation_dict = {
            "id": str(evaluation.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response factually accurate?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client

            mock_response = MagicMock()
            mock_response.parsed = BooleanEvalResult(verdict=True, reasoning="Correct")
            mock_response.usage = MagicMock(input_tokens=10, output_tokens=5, total_tokens=15)
            mock_client.complete.return_value = mock_response

            execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation_dict, event_data=event_data))

        evaluation.refresh_from_db()
        assert evaluation.enabled is True

    @pytest.mark.parametrize(
        "output_config, expected_verdict, expected_applicable",
        [
            pytest.param({}, False, None, id="allows_na_false"),
            pytest.param({"allows_na": True}, None, False, id="allows_na_true"),
        ],
    )
    @pytest.mark.parametrize("output_type", ["boolean", "numeric"])
    def test_execute_llm_judge_activity_parse_error_skips_item(
        self, output_config, expected_verdict, expected_applicable, output_type
    ):
        evaluation = {
            "id": "eval-123",
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response factually accurate?"},
            "output_type": output_type,
            "output_config": output_config,
            "team_id": 1,
        }

        event_data = create_mock_event_data(
            1,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
            },
        )

        with (
            patch(
                "posthog.temporal.ai_observability.model_resolution.EvaluationConfig.objects.get_or_create"
            ) as mock_get_or_create,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_errors") as mock_increment_errors,
        ):
            mock_get_or_create.return_value = (_mock_config_with_active_key("openai"), False)
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_client.complete.side_effect = StructuredOutputParseError(
                "Failed to parse structured output: I need to fetch your bundles..."
            )

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        mock_increment_errors.assert_called_once_with("parse_error", provider="openai")
        assert result["skipped"] is True
        assert result["skip_reason"] == "unparsable_response"
        assert result["result_type"] == output_type
        if output_type == "numeric":
            assert "verdict" not in result
        else:
            assert result["verdict"] is expected_verdict
        assert result.get("applicable") is expected_applicable
        # The exception drops the provider's counts, but the call still happened on a known model.
        assert result["provider"] == "openai"
        assert result["input_tokens"] == 0

    @pytest.mark.parametrize("output_type", ["boolean", "numeric"])
    def test_execute_llm_judge_activity_empty_structured_response_skips_item(self, output_type):
        evaluation = {
            "id": "eval-123",
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this response factually accurate?"},
            "output_type": output_type,
            "output_config": {},
            "team_id": 1,
        }

        event_data = create_mock_event_data(
            1,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
            },
        )

        with (
            patch(
                "posthog.temporal.ai_observability.model_resolution.EvaluationConfig.objects.get_or_create"
            ) as mock_get_or_create,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_errors") as mock_increment_errors,
        ):
            mock_get_or_create.return_value = (_mock_config_with_active_key("openai"), False)
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_response = MagicMock()
            mock_response.parsed = None
            mock_response.usage = MagicMock(input_tokens=10, output_tokens=5, total_tokens=15)
            mock_client.complete.return_value = mock_response

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        mock_increment_errors.assert_called_once_with("empty_structured_response", provider="openai")
        assert result["result_type"] == output_type
        if output_type == "numeric":
            assert "verdict" not in result
        assert result["skipped"] is True
        assert result["skip_reason"] == "unparsable_response"
        assert result["provider"] == "openai"
        assert (result["input_tokens"], result["output_tokens"]) == (10, 5)

    @pytest.mark.parametrize(
        "raised_exception, expected_label",
        [
            pytest.param(RuntimeError("network down"), "RuntimeError", id="runtime_error"),
            pytest.param(ValueError("bad payload"), "ValueError", id="value_error"),
            pytest.param(TimeoutError("read timeout"), "TimeoutError", id="timeout_error"),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_unhandled_exception_uses_class_name(
        self, raised_exception: Exception, expected_label: str, setup_data, active_key_config
    ):
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this accurate?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }
        event_data = create_mock_event_data(team.id)

        with (
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_errors") as mock_increment_errors,
        ):
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_client.complete.side_effect = raised_exception

            with pytest.raises(type(raised_exception)):
                execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            mock_increment_errors.assert_called_once_with(expected_label, provider="openai")

    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_cancellation_is_counted_but_not_logged(self, setup_data, active_key_config):
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this accurate?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }
        event_data = create_mock_event_data(team.id)

        with (
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_errors") as mock_increment_errors,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.logger") as mock_logger,
        ):
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_client.complete.side_effect = CancelledError("Cancelled")

            with pytest.raises(CancelledError):
                execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            mock_increment_errors.assert_called_once_with("cancelled", provider="openai")
            mock_logger.exception.assert_not_called()

    @pytest.mark.parametrize(
        "raised_exception, expected_raised",
        [
            pytest.param(ProviderConnectionError("connection reset"), TransientJudgeError, id="connection_error"),
            pytest.param(CancelledError("Cancelled"), CancelledError, id="cancellation"),
            pytest.param(RuntimeError("boom"), RuntimeError, id="unhandled_error"),
            pytest.param(
                _openai_status_error(503, "Example upstream outage."), openai.APIStatusError, id="provider_5xx"
            ),
            pytest.param(
                _openai_status_error(408, "Example request timeout."), openai.APIStatusError, id="provider_timeout"
            ),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_leaves_error_capture_to_the_interceptor(
        self,
        raised_exception: Exception,
        expected_raised: type[Exception],
        setup_data,
        active_key_config,
    ):
        evaluation_obj = setup_data["evaluation"]
        team = setup_data["team"]

        evaluation = {
            "id": str(evaluation_obj.id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this accurate?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }
        event_data = create_mock_event_data(team.id)

        with (
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
            patch.object(posthoganalytics, "capture_exception") as mock_capture_exception,
            patch.object(posthoganalytics, "default_client", None),
            patch.object(posthoganalytics, "enable_exception_autocapture", True),
        ):
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_client.complete.side_effect = raised_exception

            with pytest.raises(expected_raised):
                execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

            mock_capture_exception.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_terminal_team_requires_provider_key(self, setup_data):
        team = setup_data["team"]

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this accurate?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
            "model_configuration": {
                "provider": "openai",
                "model": "gpt-5-mini",
                "provider_key_id": None,
            },
        }

        event_data = create_mock_event_data(team.id)

        with (
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_user_errors") as mock_user_errors,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_errors") as mock_errors,
        ):
            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        mock_client_class.assert_not_called()
        mock_user_errors.assert_called_once_with("provider_key_required", provider=None)
        mock_errors.assert_not_called()
        assert result["terminal_user_error"] is True
        assert result["skipped"] is True
        assert result["skip_reason"] == "provider_key_required"
        assert result["status_reason"] == "provider_key_required"
        assert result["verdict"] is None

    @pytest.mark.parametrize(
        "raised_exception, skip_reason, status_reason, provider_key_state",
        [
            pytest.param(
                AuthenticationError(),
                "auth_error",
                "provider_key_invalid",
                LLMProviderKey.State.INVALID,
                id="auth_error",
            ),
            pytest.param(
                ModelPermissionError("gpt-5.4"),
                "permission_error",
                "provider_key_permission_denied",
                LLMProviderKey.State.ERROR,
                id="permission_error",
            ),
            pytest.param(
                QuotaExceededError(),
                "quota_error",
                "provider_key_quota_exceeded",
                LLMProviderKey.State.ERROR,
                id="quota_error",
            ),
            pytest.param(
                RateLimitError(),
                "rate_limit",
                "provider_key_rate_limited",
                LLMProviderKey.State.ERROR,
                id="rate_limit",
            ),
            pytest.param(
                ModelNotFoundError("gpt-5.4"),
                "model_not_found",
                "model_not_found",
                None,
                id="model_not_found",
            ),
            pytest.param(
                UnsupportedModelError("gpt-5.4"),
                "model_not_supported",
                "model_not_supported",
                None,
                id="model_not_supported",
            ),
            pytest.param(
                ClaudeDeploymentOnAzureOpenAIError("gpt-5.4"),
                "model_not_supported",
                "model_not_supported",
                None,
                id="claude_deployment_on_azure_openai",
            ),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_execute_llm_judge_activity_byok_provider_user_errors_return_terminal_result(
        self,
        raised_exception: Exception,
        skip_reason: str,
        status_reason: str,
        provider_key_state: str | None,
        setup_data,
    ):
        team = setup_data["team"]
        provider_key = LLMProviderKey.objects.create(
            team=team,
            provider="openai",
            name="OpenAI",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
        )

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this accurate?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
            "model_configuration": {
                "provider": "openai",
                "model": "gpt-5.4",
                "provider_key_id": str(provider_key.id),
            },
        }
        event_data = create_mock_event_data(team.id)

        with (
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_user_errors") as mock_user_errors,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_errors") as mock_errors,
        ):
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_client.complete.side_effect = raised_exception

            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        mock_client.complete.assert_called_once()
        mock_user_errors.assert_called_once_with(skip_reason, provider="openai")
        mock_errors.assert_not_called()
        assert result["terminal_user_error"] is True
        assert result["skipped"] is True
        assert result["skip_reason"] == skip_reason
        assert result["status_reason"] == status_reason
        assert result["is_byok"] is True
        assert result["key_id"] == str(provider_key.id)
        assert result["provider"] == "openai"
        assert result["model"] == "gpt-5.4"
        if isinstance(raised_exception, ClaudeDeploymentOnAzureOpenAIError):
            assert result["reasoning"] == str(raised_exception)
        if provider_key_state is None:
            assert "provider_key_state" not in result
        else:
            assert result["provider_key_state"] == provider_key_state


class TestExecuteHogEvalActivity:
    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_returns_true(self, setup_data):
        team = setup_data["team"]

        # Compile source to bytecode for the test
        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog("return true", "destination")

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return true", "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        result = await execute_hog_eval_activity(evaluation, event_data)

        assert result["verdict"] is True
        assert result["reasoning"] == ""

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_returns_false(self, setup_data):
        team = setup_data["team"]

        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog("return false", "destination")

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return false", "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        result = await execute_hog_eval_activity(evaluation, event_data)

        assert result["verdict"] is False

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_non_bool_returns_skipped(self, setup_data):
        team = setup_data["team"]

        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog("return 42", "destination")

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return 42", "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        # A non-boolean result is a user-authored Hog error: recorded as skipped, not raised.
        result = await execute_hog_eval_activity(evaluation, event_data)

        assert result["skipped"] is True
        assert result["skip_reason"] == "hog_error"
        assert result["terminal_user_error"] is True
        assert result["status_reason"] == "hog_error"
        assert "Must return boolean" in result["reasoning"]

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_captures_print_as_reasoning(self, setup_data):
        team = setup_data["team"]

        from products.cdp.backend.validation import compile_hog

        source = "print('checking output'); return true"
        bytecode = compile_hog(source, "destination")

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": source, "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        result = await execute_hog_eval_activity(evaluation, event_data)

        assert result["verdict"] is True
        assert "checking output" in result["reasoning"]

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_missing_bytecode_raises_error(self, setup_data):
        team = setup_data["team"]

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return true"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        with pytest.raises(ApplicationError, match="Missing bytecode"):
            await execute_hog_eval_activity(evaluation, event_data)

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_wrong_type_raises_error(self, setup_data):
        team = setup_data["team"]

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "LLM Eval",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "test"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        with pytest.raises(ApplicationError, match="Unsupported evaluation type"):
            await execute_hog_eval_activity(evaluation, event_data)

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_accesses_globals(self, setup_data):
        team = setup_data["team"]

        from products.cdp.backend.validation import compile_hog

        source = """
            return output == 'test output'
                and length(evaluation_events) == 1
                and evaluation_events.1.output == output
                and target.type == 'generation'
        """
        bytecode = compile_hog(source, "destination")

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": source, "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        result = await execute_hog_eval_activity(evaluation, event_data)

        assert result["verdict"] is True

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_runtime_error_returns_skipped(self, setup_data):
        team = setup_data["team"]

        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog("return true", "destination")

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return true", "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        # A HogVM runtime error in user-authored Hog (e.g. unsupported function, unknown global)
        # is recorded as skipped, not raised — so it never reaches error tracking.
        user_error = {"verdict": None, "reasoning": "", "error": "Runtime error: Global variable not found: continue"}
        with patch(
            "posthog.temporal.ai_observability.evaluation_hog.run_hog_eval",
            return_value=user_error,
        ):
            result = await execute_hog_eval_activity(evaluation, event_data)

        assert result["skipped"] is True
        assert result["skip_reason"] == "hog_error"
        assert result["terminal_user_error"] is True
        assert result["status_reason"] == "hog_error"
        assert "Global variable not found" in result["reasoning"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source",
        ["return length(null) > 0", "return properties.missing <= 1.0"],
        ids=["length-of-null", "ordering-against-null"],
    )
    async def test_hog_eval_null_comparisons_evaluate_to_false(self, source):
        # A missing value is no match, not a runtime error, so the eval completes with a verdict.
        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog(source, "destination")
        evaluation = {
            "id": "eval-id",
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": source, "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": 1,
        }

        result = await execute_hog_eval_activity(evaluation, create_mock_event_data(1))

        assert result["verdict"] is False
        assert not result.get("skipped")
        assert "Runtime error" not in (result.get("reasoning") or "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source", "properties", "expected_reasoning"),
        [
            (
                "return output =~ properties.pattern",
                {"pattern": "\\u"},
                "Invalid regex pattern",
            ),
            (
                "return match(properties.tool_calls, 'tool')",
                {"tool_calls": ["tool_call"]},
                "Function match requires input",
            ),
            (
                "let calls := []; calls[1] := 'tool_call'; return true",
                {},
                "Index 1 out of range",
            ),
        ],
        ids=["invalid-regex", "list-regex-input", "array-assignment-index"],
    )
    async def test_hog_eval_vm_user_errors_return_skipped(self, source, properties, expected_reasoning):
        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog(source, "destination")
        evaluation = {
            "id": "eval-id",
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": source, "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": 1,
        }
        event_properties = {"$ai_input": "test input", "$ai_output": "test output", **properties}

        result = await execute_hog_eval_activity(evaluation, create_mock_event_data(1, properties=event_properties))

        assert result["skipped"] is True
        assert result["skip_reason"] == "hog_error"
        assert result["terminal_user_error"] is True
        assert result["status_reason"] == "hog_error"
        assert result["verdict"] is False
        assert expected_reasoning in result["reasoning"]
        assert "Unexpected error during evaluation" not in result["reasoning"]

    @pytest.mark.asyncio
    async def test_hog_eval_unexpected_error_raises(self):
        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog("return true", "destination")

        evaluation = {
            "id": "eval-id",
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return true", "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": 1,
        }

        event_data = create_mock_event_data(1)

        # An unexpected error is a bug in our code, so it must still surface to error tracking.
        unexpected_error = {
            "verdict": None,
            "reasoning": "",
            "error": "Unexpected error during evaluation: KeyError: 'foo'",
            "unexpected": True,
        }
        with patch(
            "posthog.temporal.ai_observability.evaluation_hog.run_hog_eval",
            return_value=unexpected_error,
        ):
            with pytest.raises(ApplicationError, match="Unexpected error during evaluation"):
                await execute_hog_eval_activity(evaluation, event_data)


class TestExecuteSentimentEvalActivity:
    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_sentiment_eval_classifies_user_messages(self, setup_data):
        team = setup_data["team"]
        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Sentiment Eval",
            "evaluation_type": "sentiment",
            "evaluation_config": {"source": "user_messages"},
            "output_type": "sentiment",
            "output_config": {},
            "team_id": team.id,
        }
        event_data = create_mock_event_data(
            team.id,
            properties={
                "$ai_input": [
                    {"role": "system", "content": "Be helpful."},
                    {"role": "user", "content": "I love this answer."},
                    {"role": "assistant", "content": "Thanks!"},
                ],
                "$ai_output": "Thanks!",
            },
        )

        classification = SentimentResult(
            label="positive",
            score=0.9,
            scores={"positive": 0.9, "neutral": 0.08, "negative": 0.02},
        )
        with patch(
            "posthog.temporal.ai_observability.sentiment.model.classify", return_value=[classification]
        ) as mock_classify:
            result = await execute_sentiment_eval_activity(evaluation, event_data)

        mock_classify.assert_called_once_with(["I love this answer."])
        assert "verdict" not in result
        assert result["sentiment_label"] == "positive"
        assert result["sentiment_score"] == 0.9
        assert result["sentiment_message_count"] == 1
        assert result["sentiment_messages"]["1"]["label"] == "positive"

    @pytest.mark.asyncio
    async def test_sentiment_eval_classifies_only_last_user_message(self):
        evaluation = {
            "id": "sentiment-eval-id",
            "name": "Sentiment Eval",
            "evaluation_type": "sentiment",
            "evaluation_config": {"source": "user_messages"},
            "output_type": "sentiment",
            "output_config": {},
            "team_id": 1,
        }
        last_message = ("I am really frustrated. " * 20) + ("Here are logs: " * 80) + "please fix this"
        event_data = create_mock_event_data(
            1,
            properties={
                "$ai_input": [
                    {"role": "user", "content": "Earlier context that should not be classified."},
                    {"role": "assistant", "content": "Can you share more detail?"},
                    {"role": "user", "content": last_message},
                ],
                "$ai_output": "I can help.",
            },
        )

        classification = SentimentResult(
            label="negative",
            score=0.8,
            scores={"positive": 0.05, "neutral": 0.15, "negative": 0.8},
        )
        with patch(
            "posthog.temporal.ai_observability.sentiment.model.classify", return_value=[classification]
        ) as mock_classify:
            result = await execute_sentiment_eval_activity(evaluation, event_data)

        mock_classify.assert_called_once_with([truncate_to_head_tail(last_message)])
        assert result["sentiment_label"] == "negative"
        assert result["sentiment_message_count"] == 1
        assert result["sentiment_messages"]["2"]["label"] == "negative"

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_sentiment_eval_skips_without_user_messages(self, setup_data):
        team = setup_data["team"]
        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Sentiment Eval",
            "evaluation_type": "sentiment",
            "evaluation_config": {"source": "user_messages"},
            "output_type": "sentiment",
            "output_config": {},
            "team_id": team.id,
        }
        event_data = create_mock_event_data(
            team.id,
            properties={"$ai_input": [{"role": "assistant", "content": "Hello"}]},
        )

        with patch("posthog.temporal.ai_observability.sentiment.model.classify") as mock_classify:
            result = await execute_sentiment_eval_activity(evaluation, event_data)

        mock_classify.assert_not_called()
        assert result["skipped"] is True
        assert result["skip_reason"] == "no_user_messages"
        assert result["result_type"] == "sentiment"
        assert "verdict" not in result
        assert "sentiment_label" not in result
        assert "sentiment_message_count" not in result

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_sentiment_eval_skips_when_classifier_returns_nothing(self, setup_data):
        team = setup_data["team"]
        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Sentiment Eval",
            "evaluation_type": "sentiment",
            "evaluation_config": {"source": "user_messages"},
            "output_type": "sentiment",
            "output_config": {},
            "team_id": team.id,
        }
        event_data = create_mock_event_data(
            team.id,
            properties={"$ai_input": [{"role": "user", "content": "hello there"}]},
        )

        with patch("posthog.temporal.ai_observability.sentiment.model.classify", return_value=[]):
            result = await execute_sentiment_eval_activity(evaluation, event_data)

        assert result["skipped"] is True
        assert result["skip_reason"] == "no_classifications"
        assert result["result_type"] == "sentiment"
        assert "sentiment_label" not in result


class TestEvalResultModels:
    @pytest.mark.parametrize(
        "categories,allows_na",
        [(["resolved"], True), ([], True), (None, True), (["unknown"], True), ([], False), (["unknown"], False)],
    )
    def test_categorical_judge_emits_only_valid_labels(self, categories: list[str] | None, allows_na: bool) -> None:
        config = {
            "options": [{"key": "resolved", "label": "Resolved"}],
            "selection_mode": "multiple",
            "allows_na": allows_na,
        }
        evaluation = {
            "id": "categorical-eval",
            "name": "Resolution",
            "team_id": 1,
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Classify the response"},
            "output_type": "categorical",
            "output_config": config,
        }
        schema = get_output_type_config(allows_na, output_type="categorical", output_config=config).response_format
        with (
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as model_spec,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as client,
        ):
            model_spec.return_value.resolve.return_value = MagicMock(
                provider="openai", model="gpt-4o-mini", provider_key=None, is_byok=False
            )
            client.return_value.complete.return_value = MagicMock(
                parsed=schema.model_validate({"reasoning": "Resolution", "categories": categories}),
                usage=MagicMock(input_tokens=100, output_tokens=20, total_tokens=120),
            )
            result = run_generation_llm_judge(
                ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=create_mock_event_data(1))
            )
        assert result["result_type"] == "categorical"
        assert "verdict" not in result
        properties = build_evaluation_event_properties(evaluation, result, datetime(2026, 7, 1, tzinfo=UTC))
        assert "$ai_evaluation_result" not in properties
        if categories == ["unknown"]:
            assert result["skipped"] is True
            assert "terminal_user_error" not in result
            assert "$ai_evaluation_categorical_result" not in properties
            assert properties["$ai_evaluation_applicable"] is False
        elif categories is None:
            assert result["applicable"] is False
            assert "$ai_evaluation_categorical_result" not in properties
            assert properties["$ai_evaluation_applicable"] is False
        else:
            assert result["categories"] == categories
            assert result.get("applicable", True) is True
            assert properties["$ai_evaluation_applicable"] is True
            assert properties["$ai_evaluation_categorical_result"] == categories

    @pytest.mark.parametrize("score", [0, 0.25, 1, None, -0.1, 1.1])
    def test_numeric_judge_validates_bounds_before_returning(self, score: float | None) -> None:
        evaluation = {
            "id": "numeric-eval",
            "name": "Quality",
            "team_id": 1,
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Rate quality"},
            "output_type": "numeric",
            "output_config": {"min": 0, "max": 1, "allows_na": True},
        }
        schema = get_output_type_config(True, output_type="numeric").response_format
        with (
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.model_spec") as model_spec,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as client,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.increment_errors") as increment_errors,
        ):
            model_spec.return_value.resolve.return_value = MagicMock(
                provider="openai",
                model="gpt-4o-mini",
                provider_key=None,
                is_byok=False,
            )
            client.return_value.complete.return_value = MagicMock(
                parsed=schema.model_validate({"reasoning": "Quality", "score": score}),
                usage=MagicMock(input_tokens=100, output_tokens=20, total_tokens=120),
            )
            inputs = ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=create_mock_event_data(1))
            result = run_generation_llm_judge(inputs)
            increment_errors.assert_not_called()
        assert result["result_type"] == "numeric"
        assert "verdict" not in result
        if score is not None and not 0 <= score <= 1:
            assert result["skipped"] is True
            assert result["skip_reason"] == "score_out_of_bounds"
            assert "terminal_user_error" not in result
            assert "score" not in result
            properties = build_evaluation_event_properties(evaluation, result, datetime(2026, 7, 1, tzinfo=UTC))
            assert properties["$ai_evaluation_skipped"] is True
            assert properties["$ai_evaluation_skip_reason"] == "score_out_of_bounds"
            assert properties["$ai_evaluation_reasoning"].startswith("Quality\n\n")
            assert "$ai_evaluation_numeric_result" not in properties
            assert "$ai_evaluation_judge_method" not in properties
            assert properties["$ai_input_tokens"] == 100
            assert properties["$ai_output_tokens"] == 20
            assert properties["$ai_model"] == "gpt-4o-mini"
            assert properties["$ai_provider"] == "openai"
            return
        assert result["applicable"] is (score is not None)
        if score is None:
            assert "score" not in result
            assert "score_min" not in result
        else:
            assert result["score"] == score
            assert result["score_min"] == 0
            assert result["score_max"] == 1

    @pytest.mark.parametrize("allows_na", [False, True])
    @pytest.mark.parametrize("value", [True, "0.5", float("nan"), float("inf")])
    def test_numeric_schema_rejects_invalid_scores(self, value: object, allows_na: bool) -> None:
        schema = get_output_type_config(allows_na, output_type="numeric").response_format
        with pytest.raises(ValueError):
            schema.model_validate({"reasoning": "Quality", "score": value})

    @pytest.mark.parametrize("score", [0, 0.5, None])
    def test_numeric_na_is_derived_from_score(self, score: float | None) -> None:
        schema = get_output_type_config(True, output_type="numeric").response_format
        result = schema.model_validate({"reasoning": "Quality", "score": score})
        assert isinstance(result, NumericWithNAEvalResult)
        assert result.model_dump() == {"reasoning": "Quality", "score": score}
        assert result.applicable is (score is not None)
        with pytest.raises(ValueError):
            schema.model_validate({"reasoning": "Quality"})

    @pytest.mark.parametrize(
        "extra,expected",
        [
            (
                {"score": 0, "score_min": 0, "score_max": 1},
                {
                    "$ai_evaluation_numeric_result": 0,
                    "$ai_evaluation_numeric_result_min": 0,
                    "$ai_evaluation_numeric_result_max": 1,
                },
            ),
            ({"applicable": False}, {}),
            ({"skipped": True, "skip_reason": "trace_not_found"}, {}),
        ],
    )
    def test_numeric_event_properties(self, extra: dict[str, Any], expected: dict[str, Any]) -> None:
        result = cast(
            EvaluationActivityResult,
            {
                "result_type": "numeric",
                "reasoning": "Quality",
                "allows_na": True,
                **extra,
            },
        )
        properties = build_evaluation_event_properties(
            {"id": "eval", "name": "Quality", "evaluation_type": "hog"},
            result,
            datetime(2026, 7, 1, tzinfo=UTC),
        )
        assert properties["$ai_evaluation_result_type"] == "numeric"
        assert "$ai_evaluation_result" not in properties
        assert "$ai_score" not in properties
        assert "$ai_score_min" not in properties
        assert "$ai_score_max" not in properties
        assert {
            key: value
            for key, value in properties.items()
            if key
            in (
                "$ai_evaluation_numeric_result",
                "$ai_evaluation_numeric_result_min",
                "$ai_evaluation_numeric_result_max",
            )
        } == expected

    def test_boolean_eval_result(self):
        """Test BooleanEvalResult model"""
        result = BooleanEvalResult(reasoning="Test reasoning", verdict=True)
        assert result.reasoning == "Test reasoning"
        assert result.verdict is True

    @pytest.mark.parametrize(
        "outcome, expected_verdict, expected_applicable",
        [
            pytest.param("pass", True, True, id="pass"),
            pytest.param("fail", False, True, id="fail"),
            pytest.param("not_applicable", None, False, id="not_applicable"),
            pytest.param("Pass", True, True, id="capitalized"),
            pytest.param(" FAIL ", False, True, id="padded_uppercase"),
            pytest.param("Not Applicable", None, False, id="spaced"),
            pytest.param("N/A", None, False, id="n_slash_a"),
        ],
    )
    def test_boolean_with_na_eval_result_maps_outcome(self, outcome, expected_verdict, expected_applicable):
        result = BooleanWithNAEvalResult(reasoning="Test reasoning", outcome=outcome)
        assert result.verdict is expected_verdict
        assert result.applicable is expected_applicable

    def test_boolean_with_na_eval_result_rejects_unknown_outcome(self):
        with pytest.raises(PydanticValidationError):
            BooleanWithNAEvalResult(reasoning="Test reasoning", outcome="maybe")


class TestRunHogEvalAllowsNA:
    @pytest.fixture(autouse=True)
    def _compile(self):
        from products.cdp.backend.validation import compile_hog

        self.compile_hog = compile_hog

    def _event_data(self) -> dict[str, Any]:
        return create_mock_event_data(team_id=1)

    @patch("posthog.temporal.ai_observability.evaluation_hog.execute_hog_eval_bytecode")
    def test_saved_generation_source_only_builds_compatibility_globals(self, mock_execute):
        mock_execute.return_value = {"verdict": True, "reasoning": "", "error": None}
        bytecode = self.compile_hog(
            "return output == 'evaluation_events' or output == 'target'",
            "destination",
        )

        run_hog_eval(bytecode, self._event_data())

        globals_dict = mock_execute.call_args.args[1]
        assert set(globals_dict) == {"input", "output", "properties", "event"}

    @parameterized.expand(
        [
            ("true_result", "return true", True, True),
            ("false_result", "return false", False, True),
        ]
    )
    def test_bool_result_with_allows_na(self, _name, source, expected_verdict, expected_applicable):
        bytecode = self.compile_hog(source, "destination")
        result = run_hog_eval(bytecode, self._event_data(), allows_na=True)

        assert result["verdict"] is expected_verdict
        assert result["applicable"] is expected_applicable
        assert result["error"] is None

    def test_null_return_with_allows_na_true(self):
        bytecode = self.compile_hog("return null", "destination")
        result = run_hog_eval(bytecode, self._event_data(), allows_na=True)

        assert result["verdict"] is None
        assert result["applicable"] is False
        assert result["error"] is None

    def test_null_return_with_allows_na_false(self):
        bytecode = self.compile_hog("return null", "destination")
        result = run_hog_eval(bytecode, self._event_data(), allows_na=False)

        assert result["verdict"] is None
        assert result["error"] is not None
        assert "Must return boolean" in result["error"]
        assert "applicable" not in result

    def test_bool_result_without_allows_na_has_no_applicable(self):
        bytecode = self.compile_hog("return true", "destination")
        result = run_hog_eval(bytecode, self._event_data(), allows_na=False)

        assert result["verdict"] is True
        assert "applicable" not in result


class TestExecuteHogEvalActivityAllowsNA:
    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_null_return_with_allows_na(self, setup_data):
        team = setup_data["team"]

        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog("return null", "destination")

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return null", "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {"allows_na": True},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        result = await execute_hog_eval_activity(evaluation, event_data)

        assert result["verdict"] is None
        assert result["applicable"] is False
        assert result["allows_na"] is True

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_bool_return_with_allows_na(self, setup_data):
        team = setup_data["team"]

        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog("return true", "destination")

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return true", "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {"allows_na": True},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        result = await execute_hog_eval_activity(evaluation, event_data)

        assert result["verdict"] is True
        assert result["applicable"] is True
        assert result["allows_na"] is True

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_null_return_without_allows_na_returns_skipped(self, setup_data):
        team = setup_data["team"]

        from products.cdp.backend.validation import compile_hog

        bytecode = compile_hog("return null", "destination")

        evaluation = {
            "id": str(setup_data["evaluation"].id),
            "name": "Hog Eval",
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return null", "bytecode": bytecode},
            "output_type": "boolean",
            "output_config": {},
            "team_id": team.id,
        }

        event_data = create_mock_event_data(team.id)

        result = await execute_hog_eval_activity(evaluation, event_data)

        assert result["skipped"] is True
        assert result["skip_reason"] == "hog_error"
        assert result["terminal_user_error"] is True
        assert result["status_reason"] == "hog_error"
        assert result["verdict"] is False
        assert "Must return boolean" in result["reasoning"]


class TestSendEvaluationDisabledEmailActivity:
    @pytest.fixture
    def setup_data(self, db):
        organization = Organization.objects.create(name="Test Org")
        user = User.objects.create_and_join(organization=organization, email="test@example.com", password="password")
        team = Team.objects.create(organization=organization, name="Test Team")
        evaluation = Evaluation.objects.create(
            team=team,
            name="My Eval",
            created_by=user,
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
        )
        return {"team": team, "organization": organization, "evaluation": evaluation}

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "notification_enabled,project_access,evaluation_access,object_access,should_receive",
        [
            pytest.param(None, None, None, None, True, id="enabled-by-default"),
            pytest.param(True, None, "viewer", None, True, id="viewer-opted-in"),
            pytest.param(False, None, "viewer", None, False, id="viewer-opted-out"),
            pytest.param(None, "none", "viewer", None, False, id="no-project-access"),
            pytest.param(None, None, "none", None, False, id="no-evaluation-access"),
            pytest.param(None, None, "viewer", "none", False, id="evaluation-object-denied"),
            pytest.param(None, None, "none", "viewer", True, id="evaluation-object-granted"),
        ],
    )
    def test_sends_email_with_evaluation_disabled_template(
        self,
        setup_data,
        notification_enabled: bool | None,
        project_access: str | None,
        evaluation_access: str | None,
        object_access: str | None,
        should_receive: bool,
    ) -> None:
        team = setup_data["team"]
        organization = setup_data["organization"]
        evaluation = setup_data["evaluation"]
        organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        organization.save()
        member = User.objects.create_and_join(organization, "member@example.com", "password")
        membership = OrganizationMembership.objects.get(organization=organization, user=member)
        if notification_enabled is not None:
            member.partial_notification_settings = {"ai_evaluation_disabled": notification_enabled}
            member.save(update_fields=["partial_notification_settings"])
        for resource, resource_id, access_level in [
            ("project", str(team.id), project_access),
            ("evaluation", None, evaluation_access),
            ("evaluation", str(evaluation.id), object_access),
        ]:
            if access_level is not None:
                AccessControl.objects.create(
                    team=team,
                    resource=resource,
                    resource_id=resource_id,
                    access_level=access_level,
                    organization_member=membership,
                )

        with (
            patch("posthog.email.is_email_available", return_value=True),
            patch("posthog.email.EmailMessage") as mock_email_class,
        ):
            mock_message = MagicMock()
            mock_message.to = []
            mock_message.add_user_recipient.side_effect = lambda user: mock_message.to.append(user.email)
            mock_email_class.return_value = mock_message

            async_to_sync(send_evaluation_disabled_email_activity)(
                SendEvaluationDisabledEmailInputs(
                    team_id=team.id,
                    evaluation_id=str(evaluation.id),
                    evaluation_name="My Eval",
                    status_reason="provider_key_required",
                    human_readable_reason="Add a provider API key to run this evaluation.",
                    disabled_at=datetime(2026, 6, 25, 12, 0, 0, tzinfo=UTC),
                )
            )

            mock_email_class.assert_called_once()
            call_kwargs = mock_email_class.call_args[1]
            assert call_kwargs["template_name"] == "ai_observability_evaluation_disabled"
            assert call_kwargs["template_context"]["evaluation_name"] == "My Eval"
            assert "Add a provider API key" in call_kwargs["template_context"]["disabled_reason"]
            # Campaign key must include the reason so a later different-reason error triggers a fresh email.
            assert "provider_key_required" in call_kwargs["campaign_key"]
            # It also includes the disable timestamp so a later same-reason disable sends a fresh email.
            assert "1782388800000000" in call_kwargs["campaign_key"]
            expected_recipients = {"test@example.com", "member@example.com"} if should_receive else {"test@example.com"}
            assert set(mock_message.to) == expected_recipients
            mock_message.send.assert_called_once()

    @pytest.mark.django_db
    def test_skips_a_recipient_whose_project_access_changes_after_audience_selection(self, setup_data) -> None:
        organization = setup_data["organization"]
        organization.available_product_features = [
            {"key": feature, "name": feature}
            for feature in (AvailableFeature.ACCESS_CONTROL, AvailableFeature.ROLE_BASED_ACCESS)
        ]
        organization.save(update_fields=["available_product_features"])
        team = setup_data["team"]
        evaluation = setup_data["evaluation"]
        member = User.objects.create_and_join(organization, "evaluation-viewer@example.com", None)
        membership = OrganizationMembership.objects.get(organization=organization, user=member)
        grant = AccessControl.objects.create(
            team=team,
            resource="project",
            resource_id=str(team.id),
            access_level="member",
            organization_member=membership,
        )
        Evaluation.objects.filter(pk=evaluation.pk).update(created_by=member)

        def revoke_after_selection(*args, **kwargs):
            audience = get_members_to_notify(*args, **kwargs)
            assert member.pk in {recipient.user_id for recipient in audience}
            AccessControl.objects.filter(pk=grant.pk).update(access_level="none")
            return audience

        with (
            patch("posthog.email.is_email_available", return_value=True),
            patch("posthog.email.EmailMessage") as mock_email_class,
            patch("posthog.tasks.email.get_members_to_notify", side_effect=revoke_after_selection),
        ):
            message = mock_email_class.return_value
            recipients: list[str] = []
            message.add_user_recipient.side_effect = lambda user: recipients.append(user.email)
            async_to_sync(send_evaluation_disabled_email_activity)(
                SendEvaluationDisabledEmailInputs(
                    team_id=team.id,
                    evaluation_id=str(evaluation.id),
                    evaluation_name="My Eval",
                    status_reason="provider_key_required",
                    human_readable_reason="reason",
                )
            )

        assert recipients == ["test@example.com"]

    @pytest.mark.django_db
    def test_does_not_email_a_member_who_turned_the_notification_off(self, setup_data) -> None:
        team = setup_data["team"]
        user = setup_data["organization"].members.get()
        user.partial_notification_settings = {"ai_evaluation_disabled": False}
        user.save(update_fields=["partial_notification_settings"])

        with (
            patch("posthog.email.is_email_available", return_value=True),
            patch("posthog.email.EmailMessage") as mock_email_class,
        ):
            mock_message = MagicMock()
            mock_message.to = []
            mock_email_class.return_value = mock_message

            async_to_sync(send_evaluation_disabled_email_activity)(
                SendEvaluationDisabledEmailInputs(
                    team_id=team.id,
                    evaluation_id=str(setup_data["evaluation"].id),
                    evaluation_name="My Eval",
                    status_reason="provider_key_required",
                    human_readable_reason="reason",
                )
            )

            mock_message.add_user_recipient.assert_not_called()
            mock_message.send.assert_not_called()

    @pytest.mark.django_db
    @pytest.mark.parametrize("unavailable_reason", ["deleted", "missing", "different-team"])
    def test_skips_unavailable_evaluation(self, setup_data, unavailable_reason: str) -> None:
        evaluation = setup_data["evaluation"]
        evaluation_id = str(evaluation.id)
        if unavailable_reason == "deleted":
            evaluation.deleted = True
            evaluation.save(update_fields=["deleted"])
        elif unavailable_reason == "missing":
            evaluation_id = str(uuid.uuid4())
        else:
            evaluation.team = Team.objects.create(organization=setup_data["organization"], name="Other project")
            evaluation.save(update_fields=["team"])

        with (
            patch("posthog.email.is_email_available", return_value=True),
            patch("posthog.email.EmailMessage") as mock_email_class,
        ):
            async_to_sync(send_evaluation_disabled_email_activity)(
                SendEvaluationDisabledEmailInputs(
                    team_id=setup_data["team"].id,
                    evaluation_id=evaluation_id,
                    evaluation_name="My Eval",
                    status_reason="provider_key_required",
                    human_readable_reason="reason",
                )
            )

            mock_email_class.assert_not_called()

    @pytest.mark.django_db
    def test_skips_when_email_not_available(self, setup_data) -> None:
        team = setup_data["team"]

        with (
            patch("posthog.email.is_email_available", return_value=False),
            patch("posthog.email.EmailMessage") as mock_email_class,
        ):
            async_to_sync(send_evaluation_disabled_email_activity)(
                SendEvaluationDisabledEmailInputs(
                    team_id=team.id,
                    evaluation_id=str(setup_data["evaluation"].id),
                    evaluation_name="My Eval",
                    status_reason="provider_key_required",
                    human_readable_reason="reason",
                )
            )

            mock_email_class.assert_not_called()


class TestExtractEventTools:
    def test_returns_tools_when_property_present(self):
        properties = {
            "$ai_tools": [{"type": "function", "function": {"name": "send_email", "description": "Send email"}}],
        }
        tools = extract_event_tools(properties)
        assert tools is not None
        assert isinstance(tools, list)
        assert tools[0]["function"]["name"] == "send_email"

    def test_returns_none_when_property_missing(self):
        assert extract_event_tools({}) is None


class TestJudgePromptAssembly:
    """Asserts on the actual user prompt sent to the judge — guards against
    regressions in section ordering, tool catalog inclusion, and tool_call_id
    correlation that the unit tests for the helpers can't catch alone."""

    @pytest.mark.parametrize(
        "output",
        [
            pytest.param("The result is ready.\nDetails: all checks passed.\nEnd of response.", id="multiline"),
            pytest.param("x" * (EVENT_TEXT_MAX_CHARS - len("Input: \n\nOutput: ")), id="no_context_budget"),
            pytest.param("x" * (EVENT_TEXT_MAX_CHARS - len("Input: \n\nOutput: ") - 1), id="one_context_character"),
        ],
    )
    def test_prompt_bounds_tools_without_sampling_output(self, output: str) -> None:
        evaluation = {
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this correct?"},
            "output_type": "boolean",
            "team_id": 1,
        }
        event_data = create_mock_event_data(
            1,
            properties={
                "$ai_input": "Check the result.",
                "$ai_output_choices": output,
                "$ai_tools": [{"type": "function", "function": {"name": "check_result", "description": "x" * 600_000}}],
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.call_llm_judge") as judge:
            execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        user_prompt = judge.call_args.kwargs["user_prompt"]
        assert len(user_prompt) <= EVENT_TEXT_MAX_CHARS
        assert user_prompt.endswith(f"\n\nOutput: {output}")
        assert user_prompt.startswith("Input: ")

    @pytest.mark.parametrize("output_type", ["boolean", "numeric", "categorical"])
    @pytest.mark.parametrize("allows_na", [False, True])
    def test_prompt_skips_output_that_cannot_fit(self, output_type: str, allows_na: bool) -> None:
        evaluation = {
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this correct?"},
            "output_type": output_type,
            "team_id": 1,
            "output_config": {
                "allows_na": allows_na,
                **({"options": [{"key": "correct", "label": "Correct"}]} if output_type == "categorical" else {}),
            },
        }
        event_data = create_mock_event_data(
            1,
            properties={
                "$ai_input": "",
                "$ai_output_choices": "x" * (EVENT_TEXT_MAX_CHARS - len("Input: \n\nOutput: ") + 1),
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.call_llm_judge") as judge:
            result = execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        assert judge.call_count == 0
        assert result == build_skipped_evaluation_result(
            output_type=output_type,
            allows_na=allows_na,
            reasoning="Generation output exceeded the judge's text limit; evaluation skipped.",
            skip_reason="generation_output_too_long",
        )

    def test_inline_images_that_overflow_the_plain_prompt_are_still_judged(self) -> None:
        evaluation = {
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this correct?"},
            "output_type": "boolean",
            "team_id": 1,
            "output_config": {},
        }
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 20_000}}
        event_data = create_mock_event_data(
            1,
            properties={
                "$ai_input": "Draw eight charts.",
                "$ai_output_choices": [{"role": "assistant", "content": [image] * 8}],
            },
        )

        with patch("posthog.temporal.ai_observability.evaluation_llm_judge.call_llm_judge") as judge:
            execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        attachment_prompt = judge.call_args.kwargs["attachment_prompt"]
        assert attachment_prompt is not None
        # Decision judges and the text-only retry use this prompt, and they send no images.
        assert judge.call_args.kwargs["user_prompt"] == attachment_prompt.unnumbered_text()
        assert "[image 1]" not in judge.call_args.kwargs["user_prompt"]

    @pytest.mark.parametrize(
        "text,expected_text",
        [
            pytest.param("Hello 👋", "Hello 👋", id="unicode"),
            pytest.param("Hello \ud835", "Hello \ufffd", id="lone_surrogate"),
            pytest.param("Hello \ud83d\ude00", "Hello 😀", id="surrogate_pair"),
        ],
    )
    def test_prompt_contains_input_tools_and_output_sections_in_order(self, text: str, expected_text: str) -> None:
        evaluation = {
            "id": "eval-123",
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Did the agent call the right tool?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": 1,
        }
        event_data = create_mock_event_data(
            1,
            properties={
                "$ai_input": [
                    {"role": "user", "content": f"Send the welcome email. {text}"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "send_email", "arguments": '{"to": "x@y.com"}'},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
                ],
                "$ai_output_choices": [{"role": "assistant", "content": f"Done. {text}"}],
                "$ai_tools": [
                    {"type": "function", "function": {"name": "send_email", "description": f"Send an email. {text}"}},
                    {"type": "function", "function": {"name": "lookup_user", "description": "Look up a user."}},
                ],
            },
        )

        with (
            patch(
                "posthog.temporal.ai_observability.model_resolution.EvaluationConfig.objects.get_or_create"
            ) as mock_get_or_create,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
        ):
            mock_get_or_create.return_value = (_mock_config_with_active_key("openai"), False)
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_response = MagicMock()
            mock_response.parsed = BooleanEvalResult(verdict=True, reasoning="ok")
            mock_response.usage = MagicMock(input_tokens=10, output_tokens=5, total_tokens=15)
            mock_client.complete.return_value = mock_response

            execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        completion_request = mock_client.complete.call_args[0][0]
        user_prompt = completion_request.messages[0]["content"]
        user_prompt.encode("utf-8")
        assert f"Send the welcome email. {expected_text}" in user_prompt
        assert f"Send an email. {expected_text}" in user_prompt
        assert f"Done. {expected_text}" in user_prompt

        # Section ordering: Input first, then Tools available, then Output.
        input_idx = user_prompt.index("Input:")
        tools_idx = user_prompt.index("Tools available:")
        output_idx = user_prompt.index("Output:")
        assert input_idx < tools_idx < output_idx

        # Tool calls and their results are paired via tool_call_id.
        assert "tool_call call_1: send_email" in user_prompt
        assert "tool[call_1]: ok" in user_prompt

        # Tool catalog is rendered compactly, one entry per line.
        assert "- send_email: Send an email." in user_prompt
        assert "- lookup_user: Look up a user." in user_prompt

    def test_prompt_omits_tools_section_when_catalog_absent(self):
        evaluation = {
            "id": "eval-123",
            "name": "Test Evaluation",
            "evaluation_type": "llm_judge",
            "evaluation_config": {"prompt": "Is this correct?"},
            "output_type": "boolean",
            "output_config": {},
            "team_id": 1,
        }
        event_data = create_mock_event_data(
            1,
            properties={
                "$ai_input": [{"role": "user", "content": "What is 2+2?"}],
                "$ai_output_choices": [{"role": "assistant", "content": "4"}],
            },
        )

        with (
            patch(
                "posthog.temporal.ai_observability.model_resolution.EvaluationConfig.objects.get_or_create"
            ) as mock_get_or_create,
            patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client") as mock_client_class,
        ):
            mock_get_or_create.return_value = (_mock_config_with_active_key("openai"), False)
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            mock_response = MagicMock()
            mock_response.parsed = BooleanEvalResult(verdict=True, reasoning="ok")
            mock_response.usage = MagicMock(input_tokens=10, output_tokens=5, total_tokens=15)
            mock_client.complete.return_value = mock_response

            execute_llm_judge_activity(ExecuteLLMJudgeInputs(evaluation=evaluation, event_data=event_data))

        user_prompt = mock_client.complete.call_args[0][0].messages[0]["content"]
        assert "Tools available:" not in user_prompt
        assert "Input:" in user_prompt
        assert "Output:" in user_prompt


class TestRunLocalEvaluationActivity:
    # A fixed workflow start time: the activity only threads it through to the emitted event.
    START_TIME = datetime(2026, 1, 1, tzinfo=UTC)

    def _create_hog_evaluation(self, team, source: str):
        from products.cdp.backend.validation import compile_hog

        return Evaluation.objects.create(
            team=team,
            name="Hog eval",
            evaluation_type="hog",
            evaluation_config={"source": source, "bytecode": compile_hog(source, "destination")},
            output_type="boolean",
            output_config={},
            enabled=True,
        )

    def _inputs(self, evaluation, team, start_time: datetime, **overrides: Any) -> RunLocalEvaluationInputs:
        return RunLocalEvaluationInputs(
            evaluation_id=str(evaluation.id),
            event_data=create_mock_event_data(team.id),
            start_time=start_time,
            **overrides,
        )

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_backfilled_hog_eval_is_stamped_at_the_source_event(self, setup_data):
        team = setup_data["team"]
        evaluation = await sync_to_async(self._create_hog_evaluation)(team, "return true")
        inputs = RunLocalEvaluationInputs(
            evaluation_id=str(evaluation.id),
            event_data=create_mock_event_data(team.id, timestamp="2026-08-01T12:00:00+00:00"),
            start_time=self.START_TIME,
            backfill_id="bf-1",
        )

        with patch(
            "posthog.temporal.ai_observability.evaluation_workflow_activities.capture_ai_internal_for_team"
        ) as mock_capture:
            await run_local_evaluation_activity(inputs)

        capture_kwargs = mock_capture.call_args.kwargs
        # Offset inside the unit's second, so verdicts that would share an ingestion dedup key
        # no longer do.
        assert capture_kwargs["timestamp"] == backfill_verdict_timestamp(
            datetime(2026, 8, 1, 12, 0, 0, tzinfo=UTC),
            str(evaluation.id),
            "bf-1",
            str(inputs.event_data["uuid"]),
        )
        assert capture_kwargs["properties"]["$ai_evaluation_trigger"] == "backfill"
        assert capture_kwargs["properties"]["$ai_evaluation_backfill_id"] == "bf-1"

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_hog_eval_executes_and_emits_in_one_activity(self, setup_data):
        team = setup_data["team"]
        evaluation = await sync_to_async(self._create_hog_evaluation)(team, "return true")
        start_time = self.START_TIME

        with patch(
            "posthog.temporal.ai_observability.evaluation_workflow_activities.capture_ai_internal_for_team"
        ) as mock_capture:
            outcome = await run_local_evaluation_activity(self._inputs(evaluation, team, start_time))

        assert outcome.evaluation["id"] == str(evaluation.id)
        assert outcome.result is not None
        assert outcome.result["verdict"] is True
        mock_capture.assert_called_once()
        capture_kwargs = mock_capture.call_args.kwargs
        assert capture_kwargs["event_name"] == "$ai_evaluation"
        assert capture_kwargs["properties"]["$ai_evaluation_result"] is True
        # A retried emit only deduplicates when the timestamp is stable across attempts.
        assert capture_kwargs["timestamp"] == start_time

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_terminal_hog_error_returns_without_emitting(self, setup_data):
        team = setup_data["team"]
        evaluation = await sync_to_async(self._create_hog_evaluation)(team, "return 42")

        with patch(
            "posthog.temporal.ai_observability.evaluation_workflow_activities.capture_ai_internal_for_team"
        ) as mock_capture:
            outcome = await run_local_evaluation_activity(self._inputs(evaluation, team, self.START_TIME))

        assert outcome.result is not None
        assert outcome.result["terminal_user_error"] is True
        assert outcome.result["skip_reason"] == "hog_error"
        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_llm_judge_returns_fetch_only(self, setup_data):
        evaluation = setup_data["evaluation"]
        team = setup_data["team"]

        with patch(
            "posthog.temporal.ai_observability.evaluation_workflow_activities.capture_ai_internal_for_team"
        ) as mock_capture:
            outcome = await run_local_evaluation_activity(self._inputs(evaluation, team, self.START_TIME))

        assert outcome.result is None
        assert outcome.evaluation["evaluation_type"] == "llm_judge"
        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_sentiment_without_user_messages_emits_skipped_event(self, setup_data):
        team = setup_data["team"]

        def _create_sentiment_evaluation():
            return Evaluation.objects.create(
                team=team,
                name="Sentiment eval",
                evaluation_type="sentiment",
                evaluation_config={"source": "user_messages"},
                output_type="sentiment",
                output_config={},
                enabled=True,
            )

        evaluation = await sync_to_async(_create_sentiment_evaluation)()
        inputs = RunLocalEvaluationInputs(
            evaluation_id=str(evaluation.id),
            event_data=create_mock_event_data(
                team.id,
                properties={"$ai_input": [{"role": "assistant", "content": "no user turn"}]},
            ),
            start_time=self.START_TIME,
        )

        with patch(
            "posthog.temporal.ai_observability.evaluation_workflow_activities.capture_ai_internal_for_team"
        ) as mock_capture:
            outcome = await run_local_evaluation_activity(inputs)

        assert outcome.result is not None
        assert outcome.result["skipped"] is True
        assert outcome.result["skip_reason"] == "no_user_messages"
        mock_capture.assert_called_once()
        assert mock_capture.call_args.kwargs["properties"]["$ai_evaluation_skipped"] is True

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_emit_failure_raises_the_typed_error(self, setup_data):
        # The workflow keys its once-per-run alert counter on this type; an untyped raise
        # would silently drop hog/sentiment emit failures from llma_eval_errors.
        from posthog.temporal.ai_observability.evaluation_workflow_activities import (
            EMIT_EVALUATION_EVENT_FAILED_ERROR_TYPE,
        )

        team = setup_data["team"]
        evaluation = await sync_to_async(self._create_hog_evaluation)(team, "return true")

        with patch(
            "posthog.temporal.ai_observability.evaluation_workflow_activities.capture_ai_internal_for_team"
        ) as mock_capture:
            mock_capture.side_effect = Exception("capture down")
            with pytest.raises(ApplicationError) as exc_info:
                await run_local_evaluation_activity(self._inputs(evaluation, team, self.START_TIME))

        assert exc_info.value.type == EMIT_EVALUATION_EVENT_FAILED_ERROR_TYPE

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_emit_event_uuid_is_stable_across_activity_attempts(self, setup_data):
        from temporalio.testing import ActivityEnvironment

        team = setup_data["team"]
        evaluation = await sync_to_async(self._create_hog_evaluation)(team, "return true")
        inputs = self._inputs(evaluation, team, self.START_TIME)

        env = ActivityEnvironment()
        with patch(
            "posthog.temporal.ai_observability.evaluation_workflow_activities.capture_ai_internal_for_team"
        ) as mock_capture:
            await env.run(run_local_evaluation_activity, inputs)
            await env.run(run_local_evaluation_activity, inputs)

        first_uuid = mock_capture.call_args_list[0].kwargs["event_uuid"]
        second_uuid = mock_capture.call_args_list[1].kwargs["event_uuid"]
        assert first_uuid is not None
        assert first_uuid == second_uuid


@pytest.mark.parametrize(
    "backfill_id,expected",
    [
        pytest.param(
            None, {"skipped": True, "skip_reason": "parse_error", "reasoning": "x", "message": "y"}, id="live"
        ),
        pytest.param("bf-1", {"skipped": True, "skip_reason": "parse_error"}, id="backfill"),
    ],
)
def test_backfill_results_drop_free_text(backfill_id: str | None, expected: dict) -> None:
    result: WorkflowResult = {
        "evaluation_id": "e",
        "evaluation_type": "hog",
        "skipped": True,
        "skip_reason": "parse_error",
        "reasoning": "x",
        "message": "y",
    }
    assert compact_backfill_result(result, backfill_id) == {"evaluation_id": "e", "evaluation_type": "hog", **expected}
