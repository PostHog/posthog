"""Shadow labelers for AI visibility sentiment.

The live pass labels each brand mention with the tweet sentiment model. Behind the `aeo-sentiment-shadow` flag, two
candidate labelers read the same mentions after the live scores are written: an aspect sentiment model that scores
each (sentence, brand) pair, and Jev, PostHog's decision model, with one four-way choice per mention. Their labels
are captured into the team's own project as one `aeo sentiment shadow` event per answer, next to the live label, so
the three can be compared before one replaces the live model. Nothing here writes to the check rows, and nothing
here raises into the live pass.

The thresholds come from a benchmark on 42 labelled answers: tuned on one half, checked on the other.
"""

from __future__ import annotations

import os
import time
import uuid
import asyncio
import threading
import contextvars
from collections import defaultdict
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

import structlog

from posthog.api.capture import capture_internal
from posthog.dataclasses import frozen
from posthog.llm.gateway_client import team_distinct_id
from posthog.models.team import Team
from posthog.onnx_model_integrity import verify_model_files
from posthog.ph_client import get_feature_flag_or_none
from posthog.sync import database_sync_to_async
from posthog.temporal.ai_observability.team_capture import get_team_api_token

from products.aeo.backend.jev import AI_PRODUCT, QUESTIONS_PER_REQUEST, STATE_TEXT_CHARS
from products.aeo.backend.models import AEOCitationCheck
from products.ml_inference.backend.facade import api as ml_inference
from products.ml_inference.backend.facade.contracts import (
    DEFAULT_DECISION_MODEL,
    ChoiceAnswer,
    DecisionQuestion,
    DecisionRequest,
)
from products.ml_inference.backend.facade.enums import DecisionQuestionType

logger = structlog.get_logger(__name__)

FLAG = "aeo-sentiment-shadow"
EVENT = "aeo sentiment shadow"
EVENT_SOURCE = "aeo_shadow"

ASPECT_MODEL = "yangheng/deberta-v3-base-absa-v1.1"
# Dockerfile.aeo bakes the exported model here, next to the live sentiment model.
ASPECT_MODEL_CACHE = Path(os.environ.get("POSTHOG_ASPECT_SENTIMENT_MODEL_CACHE", "/tmp/posthog-aspect-sentiment-onnx"))
ASPECT_MAX_TOKENS = 256
# A mention is positive when any of its sentences reaches ASPECT_POSITIVE, negative when any reaches
# ASPECT_NEGATIVE, and mixed when both happen.
ASPECT_POSITIVE = 0.35
ASPECT_NEGATIVE = 0.95
JEV_POSITIVE = 0.45
JEV_MIXED = 0.25
JEV_TIMEOUT_SECONDS = 30.0
# Jev reads every sentence the live and aspect classifiers scored, so a long mention cannot hide evidence from it.
# The sentences arrive capped by count and length, and each is about as long as the aspect model's token window.
# The model reads every question against the whole state, so requests are packed up to the text size of the other
# Jev requests, and a mention longer than that goes alone.
JEV_REQUEST_TEXT_CHARS = QUESTIONS_PER_REQUEST * STATE_TEXT_CHARS
# The shadow runs after the live scores are written and must leave the activity time to finish, so it labels at
# most this many mentions per pass. Over a few days that is a large sample, and a pass never waits on it for long.
MAX_MENTIONS_PER_PASS = 200
SHADOW_BUDGET_SECONDS = 120.0
# The metadata read and the captures run after the labelers, inside the margin the activity leaves after the shadow
# deadline. They wait on the default executor, so they are bounded by wall-clock time, not by their own speed.
CAPTURE_GRACE_SECONDS = 60.0

_JEV_QUESTION = (
    "How does the AI assistant's answer, quoted in `text.{key}`, describe the brand `brand.{key}`?",
    {
        "positive": "Recommends, praises or favours the brand: a top pick, best for a use, strengths with at most "
        "minor caveats.",
        "mixed": "Gives the brand both clear praise and clear criticism or drawbacks.",
        "neutral": "Lists, names or describes the brand without judging it.",
        "negative": "Criticizes or discourages the brand, or presents mainly drawbacks.",
    },
)

BrandKindLabel = Literal["own", "competitor"]


@frozen
class ShadowMention:
    """One brand mention the live pass labelled, with what the shadow labelers need to read it."""

    check_id: str
    brand: str
    kind: BrandKindLabel
    sentences: tuple[str, ...]
    live_label: str
    live_score: float


@frozen
class _Label:
    label: str | None
    probabilities: Mapping[str, float]
    latency_ms: int
    error: str | None = None


def enabled(team_id: int) -> bool:
    """Whether the shadow runs for the team. Jev reads the answers, so the organization must have approved AI
    data processing. Never raises: a failed check reads as off."""
    try:
        if not get_feature_flag_or_none(
            FLAG,
            str(team_id),
            groups={"project": str(team_id)},
            group_properties={"project": {"id": str(team_id)}},
            send_feature_flag_events=False,
        ):
            return False
        return Team.objects.filter(id=team_id, organization__is_ai_data_processing_approved=True).exists()
    except Exception:
        logger.warning("aeo_sentiment_shadow_flag_failed", team_id=team_id, exc_info=True)
        return False


async def record(team_id: int, mentions: Sequence[ShadowMention], *, deadline: float) -> int:
    """Label the mentions with both shadow labelers and capture one event per answer, stopping at the
    `time.monotonic()` deadline. Returns how many events were captured. Never raises."""
    try:
        return await _record(team_id, list(mentions)[:MAX_MENTIONS_PER_PASS], deadline=deadline)
    except Exception:
        logger.warning("aeo_sentiment_shadow_failed", team_id=team_id, exc_info=True)
        return 0


async def _record(team_id: int, mentions: list[ShadowMention], *, deadline: float) -> int:
    if not mentions:
        return 0
    trace_id = str(uuid.uuid4())
    aspect, jev = await asyncio.gather(
        _aspect_labels(mentions, deadline=deadline), _jev_labels(team_id, mentions, trace_id, deadline=deadline)
    )
    progress = _CaptureProgress()
    try:
        await asyncio.wait_for(
            _capture_events(team_id, mentions, aspect, jev, trace_id, progress),
            timeout=max(0.0, deadline + CAPTURE_GRACE_SECONDS - time.monotonic()),
        )
    except TimeoutError:
        logger.warning(
            "aeo_sentiment_shadow_capture_stopped", team_id=team_id, skipped=progress.answers - progress.captured
        )
    return progress.captured


@frozen(frozen=False)
class _CaptureProgress:
    answers: int = 0
    captured: int = 0


async def _capture_events(
    team_id: int,
    mentions: list[ShadowMention],
    aspect: list[_Label],
    jev: list[_Label],
    trace_id: str,
    progress: _CaptureProgress,
) -> None:
    by_check: dict[str, list[int]] = defaultdict(list)
    for index, mention in enumerate(mentions):
        by_check[mention.check_id].append(index)
    progress.answers = len(by_check)
    checks = await database_sync_to_async(_check_details, thread_sensitive=False)(team_id, set(by_check))
    for check_id, indexes in by_check.items():
        properties = _event_properties(check_id, checks.get(check_id, {}), mentions, indexes, aspect, jev, trace_id)
        progress.captured += await database_sync_to_async(_capture, thread_sensitive=False)(team_id, properties)


def _event_properties(
    check_id: str,
    check: Mapping[str, Any],
    mentions: list[ShadowMention],
    indexes: list[int],
    aspect: list[_Label],
    jev: list[_Label],
    trace_id: str,
) -> dict[str, Any]:
    from posthog.temporal.ai_observability.sentiment.constants import MODEL_NAME  # noqa: PLC0415 -- ONNX deps

    brands = []
    for index in indexes:
        mention = mentions[index]
        brands.append(
            {
                "brand": mention.brand,
                "kind": mention.kind,
                "sentences": len(mention.sentences),
                "live": mention.live_label,
                "live_score": mention.live_score,
                "aspect": aspect[index].label,
                "aspect_probabilities": dict(aspect[index].probabilities),
                "aspect_error": aspect[index].error,
                "jev": jev[index].label,
                "jev_probabilities": dict(jev[index].probabilities),
                "jev_error": jev[index].error,
            }
        )
    return {
        "aeo_check_id": check_id,
        "aeo_run_id": check.get("run_id"),
        "aeo_engine": check.get("engine"),
        "aeo_trace_id": trace_id,
        "aeo_live_model": MODEL_NAME,
        "aeo_aspect_model": ASPECT_MODEL,
        "aeo_jev_model": DEFAULT_DECISION_MODEL,
        "aeo_brands": brands,
        "aeo_brand_count": len(brands),
        # Jev labels in batches across answers, so its latency is the batch's, shared by the answers in it.
        "aeo_aspect_latency_ms": sum(aspect[index].latency_ms for index in indexes),
        "aeo_jev_latency_ms": max(jev[index].latency_ms for index in indexes),
    }


def _check_details(team_id: int, check_ids: set[str]) -> dict[str, dict[str, Any]]:
    rows = AEOCitationCheck.objects.for_team(team_id).filter(id__in=check_ids).values("id", "run_id", "engine")
    return {str(row["id"]): {"run_id": str(row["run_id"]), "engine": row["engine"]} for row in rows}


def _capture(team_id: int, properties: dict[str, Any]) -> int:
    try:
        capture_internal(
            token=get_team_api_token(team_id),
            event_name=EVENT,
            event_source=EVENT_SOURCE,
            distinct_id=team_distinct_id(team_id),
            properties=properties,
            process_person_profile=False,
        ).raise_for_status()
        return 1
    except Exception:
        logger.warning("aeo_sentiment_shadow_capture_failed", team_id=team_id, exc_info=True)
        return 0


def aspect_label(sentence_probabilities: Sequence[Mapping[str, float]]) -> str:
    """The mention's label from its sentences' probabilities."""
    positive = any(p.get("positive", 0.0) >= ASPECT_POSITIVE for p in sentence_probabilities)
    negative = any(p.get("negative", 0.0) >= ASPECT_NEGATIVE for p in sentence_probabilities)
    if positive and negative:
        return "mixed"
    return "positive" if positive else "negative" if negative else "neutral"


def jev_label(probabilities: Mapping[str, float]) -> str:
    if probabilities.get("positive", 0.0) >= JEV_POSITIVE:
        return "positive"
    if probabilities.get("mixed", 0.0) >= JEV_MIXED:
        return "mixed"
    return "negative" if probabilities.get("negative", 0.0) > probabilities.get("neutral", 0.0) else "neutral"


async def _aspect_labels(mentions: list[ShadowMention], *, deadline: float) -> list[_Label]:
    labels: list[_Label] = []
    for mention in mentions:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            labels.append(_Label(label=None, probabilities={}, latency_ms=0, error="deadline"))
            continue
        started = time.monotonic()
        try:
            sentence_probabilities = await asyncio.wait_for(_run_aspect(mention), timeout=remaining)
        except Exception as error:
            labels.append(
                _Label(label=None, probabilities={}, latency_ms=_elapsed_ms(started), error=type(error).__name__)
            )
            continue
        summary = {
            "positive": round(max(p["positive"] for p in sentence_probabilities), 4),
            "negative": round(max(p["negative"] for p in sentence_probabilities), 4),
        }
        labels.append(
            _Label(label=aspect_label(sentence_probabilities), probabilities=summary, latency_ms=_elapsed_ms(started))
        )
    return labels


async def _jev_labels(team_id: int, mentions: list[ShadowMention], trace_id: str, *, deadline: float) -> list[_Label]:
    labels: list[_Label] = [_Label(label=None, probabilities={}, latency_ms=0, error="deadline")] * len(mentions)
    instructions, criteria = _JEV_QUESTION
    texts = [_jev_text(mention) for mention in mentions]
    for indices in _jev_chunks([len(text) for text in texts]):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        start = indices.start
        chunk = mentions[indices.start : indices.stop]
        keys = [f"i{index}" for index in range(len(chunk))]
        request = DecisionRequest(
            team_id=team_id,
            state={
                "brand": {key: mention.brand for key, mention in zip(keys, chunk)},
                "text": dict(zip(keys, texts[indices.start : indices.stop])),
            },
            questions={
                key: DecisionQuestion(
                    type=DecisionQuestionType.CHOICE, instructions=instructions.format(key=key), criteria=criteria
                )
                for key in keys
            },
            ai_product=AI_PRODUCT,
            trace_id=trace_id,
            properties={"aeo_feature": "sentiment", "aeo_role": "shadow"},
            # The state quotes the team's answers; the shadow event carries what analysis needs.
            privacy_mode=True,
        )
        timeout = min(JEV_TIMEOUT_SECONDS, remaining)
        started = time.monotonic()
        try:
            # The thread can queue behind other work on the default executor before its HTTP timeout starts,
            # so the await is bounded by the shadow deadline too.
            result = await asyncio.wait_for(
                asyncio.to_thread(ml_inference.decide_when_available, request, timeout_seconds=timeout),
                timeout=max(0.0, deadline - time.monotonic()),
            )
        except Exception as error:
            for offset in range(len(chunk)):
                labels[start + offset] = _Label(
                    label=None, probabilities={}, latency_ms=_elapsed_ms(started), error=type(error).__name__
                )
            continue
        latency = _elapsed_ms(started)
        for offset, key in enumerate(keys):
            answer = result.answers.get(key)
            if not isinstance(answer, ChoiceAnswer):
                labels[start + offset] = _Label(label=None, probabilities={}, latency_ms=latency, error="no_choice")
                continue
            probabilities = {label: round(float(p), 4) for label, p in answer.probabilities.items()}
            labels[start + offset] = _Label(
                label=jev_label(probabilities), probabilities=probabilities, latency_ms=latency
            )
    return labels


def _jev_text(mention: ShadowMention) -> str:
    return " ".join(" ".join(mention.sentences).split())


def _jev_chunks(lengths: Sequence[int]) -> list[range]:
    """Index ranges of consecutive mentions, each within QUESTIONS_PER_REQUEST and JEV_REQUEST_TEXT_CHARS."""
    chunks: list[range] = []
    start, size = 0, 0
    for index, length in enumerate(lengths):
        if index > start and (index - start == QUESTIONS_PER_REQUEST or size + length > JEV_REQUEST_TEXT_CHARS):
            chunks.append(range(start, index))
            start, size = index, 0
        size += length
    if lengths:
        chunks.append(range(start, len(lengths)))
    return chunks


def _elapsed_ms(started: float) -> int:
    return round(1000 * (time.monotonic() - started))


# The aspect model runs on its own single thread, so it never takes the live model's inference thread, and one
# fast tokenizer is enough: the Rust tokenizer cannot be shared across threads.
_aspect_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aeo-aspect-sentiment")
_aspect_lock = threading.Lock()
_aspect_cache: dict[str, _AspectModel] = {}


@frozen
class _AspectModel:
    session: Any
    tokenizer: Any


async def _run_aspect(mention: ShadowMention) -> list[dict[str, float]]:
    context = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(
        _aspect_executor, context.run, classify_aspect, list(mention.sentences), mention.brand
    )


def classify_aspect(sentences: list[str], aspect: str) -> list[dict[str, float]]:
    """Per sentence, the probability that it speaks of `aspect` negatively, neutrally or positively."""
    import numpy as np  # noqa: PLC0415 -- the worker image's ML dependencies

    aspect_model = _aspect_model()
    model = aspect_model.session
    encoded = aspect_model.tokenizer(
        sentences,
        [aspect] * len(sentences),
        return_tensors="np",
        truncation=True,
        max_length=ASPECT_MAX_TOKENS,
        padding=True,
    )
    logits = np.asarray(model(**encoded).logits)
    exp = np.exp(logits - logits.max(axis=-1, keepdims=True))
    probabilities = exp / exp.sum(axis=-1, keepdims=True)
    labels = {int(index): name.lower() for index, name in model.config.id2label.items()}
    return [{labels[i]: float(row[i]) for i in labels} for row in probabilities]


def _aspect_model() -> _AspectModel:
    with _aspect_lock:
        if "model" not in _aspect_cache:
            onnx_path = ASPECT_MODEL_CACHE / "model.onnx"
            if not onnx_path.exists():
                raise FileNotFoundError(f"Aspect sentiment model not found at {onnx_path}")
            # Raises ModelIntegrityError when a file differs from the bake's manifest, before ONNX Runtime parses it.
            verify_model_files(ASPECT_MODEL_CACHE)
            from onnxruntime import SessionOptions  # noqa: PLC0415 -- the worker image's ML dependencies
            from optimum.onnxruntime import ORTModelForSequenceClassification  # noqa: PLC0415
            from transformers import AutoTokenizer  # noqa: PLC0415

            options = SessionOptions()
            options.intra_op_num_threads = 1
            options.inter_op_num_threads = 1
            _aspect_cache["model"] = _AspectModel(
                session=ORTModelForSequenceClassification.from_pretrained(
                    str(ASPECT_MODEL_CACHE), session_options=options
                ),
                tokenizer=AutoTokenizer.from_pretrained(str(ASPECT_MODEL_CACHE)),
            )
        return _aspect_cache["model"]
