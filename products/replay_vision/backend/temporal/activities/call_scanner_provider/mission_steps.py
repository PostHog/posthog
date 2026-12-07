"""One mission step: the model call, its validation and the re-prompt on a bad answer."""

import re
import json
import time
import functools
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog
from google.genai import types
from pydantic import BaseModel, ValidationError

from products.replay_vision.backend.core.scanners.base import STEP_LOOKUPS, STEP_MAX_OUTPUT_TOKENS, MissionStep
from products.replay_vision.backend.distinct_ids import replay_vision_distinct_id
from products.replay_vision.backend.gemini_client import hit_output_cap
from products.replay_vision.backend.temporal.errors import FailureKind, ScannerFailureError
from products.replay_vision.backend.temporal.gemini import classify_gemini_error, is_gateway_refusal
from products.replay_vision.backend.temporal.lookups import (
    LookupPlan,
    render_lookup_results,
    render_lookups_unavailable,
)
from products.replay_vision.backend.temporal.metrics import record_provider_call

logger = structlog.get_logger(__name__)


_MAX_LLM_ATTEMPTS = 2  # one initial call + one re-prompt with the validation error appended per step


@dataclass(frozen=True)
class _Rejection:
    """Why an answer was rejected: `message` goes back to the model, `kind` alone goes to the logs, because a message
    can quote the model's answer and with it the session's content."""

    kind: str
    message: str


@dataclass(frozen=True)
class _StepResult:
    """One mission step's outcome: the validated output, or, when exhausted, whether the provider refused to answer."""

    output: BaseModel | None
    provider_refused: bool = False


async def _run_steps(
    *,
    client: Any,
    model: str,
    steps: list[MissionStep],
    video_part: types.Part,
    preamble_text: str,
    cache_name: str | None,
    team_id: int,
    metric_labels: dict[str, str],
    trace_id: str,
    look_up: Callable[[LookupPlan | None], list[dict[str, Any]]],
) -> dict[str, BaseModel]:
    """Run the ordered steps over one growing conversation; return the validated output keyed by step name."""
    # The video + preamble lead the conversation inline unless they're already cached as the prefix.
    convo: list[Any] = [] if cache_name else [video_part, types.Part(text=preamble_text)]
    step_outputs: dict[str, BaseModel] = {}
    run_step = functools.partial(
        _run_step,
        client=client,
        model=model,
        cache_name=cache_name,
        team_id=team_id,
        metric_labels=metric_labels,
        trace_id=trace_id,
    )
    for step in steps:
        checkpoint = len(convo)
        try:
            instruction = step.instruction
            if step.plan_instruction:
                instruction = await _run_lookup_round(
                    run_step, step=step, plan_instruction=step.plan_instruction, convo=convo, look_up=look_up
                )
            convo.append(types.Part(text=instruction))
            result = await run_step(step=step, convo=convo)
        except Exception as exc:
            # A gateway refusal that repeats on every attempt (e.g. a 413) fails the pass even on an optional step.
            # One that can clear (rate limit, budget cap) skips the step instead: a Temporal retry would re-spend
            # the core step's video tokens, and a capped budget would refuse the retry too.
            kind = classify_gemini_error(exc)
            if step.required or (is_gateway_refusal(exc) and not (kind and kind.is_retryable)):
                raise
            # A provider error arrives here, not as an empty output, and must not sink a paid-for scan.
            logger.warning("replay_vision.call_scanner_provider.optional_step_failed", step=step.name, error=str(exc))
            del convo[checkpoint:]
            continue
        if result.output is None:
            # Roll the failed step's half-finished exchange back so the next instruction follows the last good
            # model turn, not a dangling correction (which would leave two user turns in a row).
            del convo[checkpoint:]
            if step.required:
                raise _exhausted_step_error(step, result)
            continue
        step_outputs[step.name] = result.output
    return step_outputs


async def _run_lookup_round(
    run_step: Callable[..., Awaitable["_StepResult"]],
    *,
    step: MissionStep,
    plan_instruction: str,
    convo: list[Any],
    look_up: Callable[[LookupPlan | None], list[dict[str, Any]]],
) -> str:
    """Ask the model which moments to look up for `step`, answer them, and return the instruction for `step`'s turn.

    A plan that fails validation costs the lookups, not the scan: the conversation rolls back and `step` runs
    without them. A provider error propagates, because the answer turn would send the same request.
    """
    plan_step = MissionStep(name=STEP_LOOKUPS, instruction=plan_instruction, response_model=LookupPlan)
    checkpoint = len(convo)
    convo.append(types.Part(text=plan_step.instruction))
    result = await run_step(step=plan_step, convo=convo)
    if not isinstance(result.output, LookupPlan):
        logger.warning("replay_vision.call_scanner_provider.lookup_plan_failed", step=step.name)
        look_up(None)
        del convo[checkpoint:]
        return step.instruction
    try:
        results = look_up(result.output)
    except Exception:
        # A bug in our lookup code must not cost the provider calls already paid for.
        logger.exception("replay_vision.call_scanner_provider.lookups_failed", step=step.name)
        return render_lookups_unavailable()
    return render_lookup_results(results)


def _exhausted_step_error(step: MissionStep, result: "_StepResult") -> ScannerFailureError:
    """Why a required step ran out of attempts, kept distinct so the user gets advice that matches the cause."""
    if result.provider_refused:
        # An empty candidate list is the provider declining to answer about this video (safety or content policy).
        # Telling the user to reword their prompt would send them editing something that was never the problem.
        return ScannerFailureError(
            f"Provider returned no answer for required step '{step.name}' after {_MAX_LLM_ATTEMPTS} attempts",
            kind=FailureKind.PROVIDER_REJECTED,
        )
    return ScannerFailureError(
        f"Required step '{step.name}' rejected after {_MAX_LLM_ATTEMPTS} attempts",
        kind=FailureKind.VALIDATION_FAILED,
    )


async def _run_step(
    *,
    client: Any,
    model: str,
    step: MissionStep,
    convo: list[Any],
    cache_name: str | None,
    team_id: int,
    metric_labels: dict[str, str],
    trace_id: str,
) -> "_StepResult":
    """Run one step's turn with one re-prompt on failure. Returns the validated output, or why it was exhausted.

    On success the model's answer is appended to `convo` so the next step sees it; on failure a correction is
    appended and we retry.
    """
    config = _step_config(step, cache_name)

    async def _generate(c: list[Any]) -> Any:
        return await client.models.generate_content(
            model=model,
            contents=c,
            config=config,
            posthog_distinct_id=replay_vision_distinct_id(team_id),
            posthog_trace_id=trace_id,
            posthog_properties={"$ai_span_name": step.name},
        )

    last_error: _Rejection | None = None
    # Whether the final attempt came back with no candidate at all, which reads as a provider refusal rather
    # than a schema problem. Tracked on the last attempt only: that is the state we ended up reporting.
    last_was_empty = False
    for attempt in range(_MAX_LLM_ATTEMPTS):
        started = time.monotonic()
        try:
            response = await _generate(convo)
        except ValueError as exc:
            if not _is_runaway_number(exc):
                record_provider_call(**metric_labels, outcome="provider_error", seconds=time.monotonic() - started)
                raise
            # The SDK parses the JSON answer inside `generate_content`, so a number the model never stopped writing
            # raises here instead of reaching validation. It is bad output, so re-prompt rather than re-run inline.
            last_error = _Rejection("runaway_number", "a number in the response had thousands of digits")
            last_was_empty = False
            record_provider_call(**metric_labels, outcome="validation_failed", seconds=time.monotonic() - started)
            logger.warning("replay_vision.call_scanner_provider.runaway_number", step=step.name, attempt=attempt + 1)
            if attempt < _MAX_LLM_ATTEMPTS - 1:
                convo.append(types.Part(text=_RUNAWAY_NUMBER_CORRECTION))
            continue
        except Exception:
            record_provider_call(**metric_labels, outcome="provider_error", seconds=time.monotonic() - started)
            raise

        if not response.candidates:
            # No candidate (safety filter / content policy): record a failed attempt and retry without indexing [0].
            last_error = _Rejection("no_candidates", "model returned no candidates")
            last_was_empty = True
            record_provider_call(**metric_labels, outcome="validation_failed", seconds=time.monotonic() - started)
            logger.warning("replay_vision.call_scanner_provider.empty_response", step=step.name, attempt=attempt + 1)
            continue
        last_was_empty = False

        text = (response.text or "").strip()
        parsed, error = _parse_and_validate(step, text)
        capped = error is not None and hit_output_cap(response)
        if capped:
            # The cap counts thoughts, so the usual "respond with raw JSON" correction would only re-run the
            # same reasoning into the same wall. Name the cause so the re-prompt asks for less thinking.
            error = _Rejection(
                "output_cap", "the response ran out of output tokens before the JSON was complete; reason more briefly"
            )
        answer = response.candidates[0].content
        if parsed is not None and _has_control_chars(parsed.model_dump(mode="json")):
            if attempt < _MAX_LLM_ATTEMPTS - 1:
                parsed, error = None, _CONTROL_CHARS_ERROR
            else:
                # Postgres cannot store some of these characters, so a lost letter is better than a lost observation.
                logger.warning("replay_vision.call_scanner_provider.control_chars_dropped", step=step.name)
                scrubbed = json.dumps(_strip_control_chars(json.loads(text)), ensure_ascii=False)
                parsed, error = _parse_and_validate(step, scrubbed)
                # Later steps re-read this turn, so they get the cleaned answer rather than the broken characters.
                answer = types.Content(role="model", parts=[types.Part(text=scrubbed)])
        record_provider_call(
            **metric_labels,
            outcome="ok" if error is None else "output_cap_hit" if capped else "validation_failed",
            seconds=time.monotonic() - started,
        )

        if error is None:
            convo.append(answer)  # carry the answer into the next turn
            return _StepResult(output=parsed)

        last_error = error
        logger.warning(
            "replay_vision.call_scanner_provider.invalid_response",
            step=step.name,
            attempt=attempt + 1,
            failure=last_error.kind,
            response_chars=len(text),
        )
        if attempt < _MAX_LLM_ATTEMPTS - 1:
            # Keep turn roles alternating on retry: the model's rejected answer is a model turn, then our
            # correction is the user turn.
            # Thinking can consume the whole output cap and leave a candidate with no parts, which the API
            # rejects on resend, so only a turn that carries something goes back into the conversation.
            rejected = response.candidates[0].content
            if rejected is not None and rejected.parts:
                convo.append(rejected)
            convo.append(
                types.Part(
                    text=(
                        f"\n\nYour previous attempt failed: {last_error.message}\n"
                        "Respond with raw JSON only — no markdown fences, no commentary."
                    )
                )
            )

    logger.warning(
        "replay_vision.call_scanner_provider.step_exhausted",
        step=step.name,
        required=step.required,
        failure=last_error.kind if last_error else None,
        provider_refused=last_was_empty,
    )
    return _StepResult(output=None, provider_refused=last_was_empty)


_RUNAWAY_NUMBER_CORRECTION = (
    "\n\nYour previous answer could not be read: a number in it ran on for thousands of digits. Write every "
    "number as a short value, such as whole seconds of video time. Respond with raw JSON only."
)


def _is_runaway_number(exc: ValueError) -> bool:
    return "integer string conversion" in str(exc)


# The model sometimes writes an accented letter as a wrong `\u` escape, which decodes to a control character.
# Tab, newline and carriage return are left out because a real answer can contain them.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

_CONTROL_CHARS_ERROR = _Rejection(
    "control_chars",
    "the answer contains control characters where letters belong; write accented and non-English letters "
    "directly, never as \\u escapes",
)


def _has_control_chars(value: Any) -> bool:
    if isinstance(value, str):
        return _CONTROL_CHARS_RE.search(value) is not None
    if isinstance(value, dict):
        return any(_has_control_chars(key) or _has_control_chars(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_has_control_chars(item) for item in value)
    return False


def _strip_control_chars(value: Any) -> Any:
    if isinstance(value, str):
        return _CONTROL_CHARS_RE.sub("", value)
    if isinstance(value, dict):
        return {_strip_control_chars(key): _strip_control_chars(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_strip_control_chars(item) for item in value]
    return value


def _step_config(step: MissionStep, cache_name: str | None) -> types.GenerateContentConfig:
    """Generation config for one step: its JSON schema, plus the cached video + preamble when there is a cache."""
    kwargs: dict[str, Any] = {
        "response_mime_type": "application/json",
        "response_json_schema": step.response_model.model_json_schema(),
        # Return thought summaries so the model's reasoning is visible in LLM analytics. Answer parsing is
        # unaffected (`response.text` skips thought parts); models with thinking off just return none.
        "thinking_config": types.ThinkingConfig(include_thoughts=True),
        "max_output_tokens": STEP_MAX_OUTPUT_TOKENS,
    }
    if cache_name:
        kwargs["cached_content"] = cache_name
    return types.GenerateContentConfig(**kwargs)


def _parse_and_validate(step: MissionStep, text: str) -> tuple[BaseModel | None, _Rejection | None]:
    """Parse `text` against the step schema and run its semantic check; return (parsed, None) or (None, error)."""
    if not text:
        return None, _Rejection("empty", "Empty response from model")
    try:
        parsed = step.response_model.model_validate_json(text)
    except ValidationError as e:
        return None, _Rejection("schema", f"Schema validation failed: {e}")
    if step.validate is not None:
        semantic_error = step.validate(parsed)
        if semantic_error is not None:
            return None, _Rejection("semantic", f"Semantic validation failed: {semantic_error}")
    return parsed, None
