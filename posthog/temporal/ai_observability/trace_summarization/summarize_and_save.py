"""Activity for generating LLM summary and saving the result."""

import time
from dataclasses import dataclass
from uuid import uuid4

import structlog
import temporalio

from posthog.models.team import Team
from posthog.redis import get_async_client
from posthog.temporal.ai_observability.generated_event_usage import create_generated_ai_event
from posthog.temporal.ai_observability.trace_summarization import constants
from posthog.temporal.ai_observability.trace_summarization.models import (
    SummarizationActivityResult,
    SummarizeAndSaveInput,
    TextReprExpiredError,
)
from posthog.temporal.ai_observability.trace_summarization.state import delete_text_repr, load_text_repr
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.temporal.common.utils import on_asyncify_pool

from products.ai_observability.backend.summarization.llm import summarize
from products.ai_observability.backend.summarization.llm.schema import SummarizationResponse
from products.ai_observability.backend.summarization.models import OpenAIModel, SummarizationMode

from ee.hogai.llm_traces_summaries.constants import LLM_TRACES_SUMMARIES_DOCUMENT_TYPE, LLM_TRACES_SUMMARIES_PRODUCT
from ee.hogai.llm_traces_summaries.tools.embed_summaries import LLMTracesSummarizerEmbedder

logger = structlog.get_logger(__name__)


@dataclass
class SaveSummaryEventContext:
    """Shared context for saving summary events to ClickHouse."""

    summary_result: SummarizationResponse
    text_repr_length: int
    trace_id: str
    trace_first_timestamp: str
    mode: str
    batch_run_id: str
    job_id: str
    job_name: str
    team: Team
    team_id: int
    focus_scope: str = ""


def _save_trace_summary_event(
    ctx: SaveSummaryEventContext,
    event_count: int,
) -> None:
    sr = ctx.summary_result
    summary_bullets_json = [bullet.model_dump() for bullet in sr.summary_bullets]
    summary_notes_json = [note.model_dump() for note in sr.interesting_notes]

    properties = {
        "$ai_trace_id": ctx.trace_id,
        "$ai_batch_run_id": ctx.batch_run_id,
        "$ai_clustering_job_id": ctx.job_id,
        "$ai_clustering_job_name": ctx.job_name,
        "$ai_summary_mode": ctx.mode,
        **({"$ai_pattern_focus_scope": ctx.focus_scope} if ctx.focus_scope else {}),
        "$ai_summary_title": sr.title,
        "$ai_summary_flow_diagram": sr.flow_diagram,
        "$ai_summary_bullets": summary_bullets_json,
        "$ai_summary_interesting_notes": summary_notes_json,
        "$ai_text_repr_length": ctx.text_repr_length,
        "$ai_event_count": event_count,
        "trace_timestamp": ctx.trace_first_timestamp,
    }

    create_generated_ai_event(
        event_uuid=uuid4(),
        event=constants.EVENT_NAME_TRACE_SUMMARY,
        team=ctx.team,
        distinct_id=f"trace_summary_{ctx.team_id}",
        properties=properties,
    )


def _save_generation_summary_event(
    ctx: SaveSummaryEventContext,
    generation_id: str,
) -> None:
    sr = ctx.summary_result
    summary_bullets_json = [bullet.model_dump() for bullet in sr.summary_bullets]
    summary_notes_json = [note.model_dump() for note in sr.interesting_notes]

    properties = {
        "$ai_generation_id": generation_id,
        "$ai_trace_id": ctx.trace_id,
        "$ai_batch_run_id": ctx.batch_run_id,
        "$ai_clustering_job_id": ctx.job_id,
        "$ai_clustering_job_name": ctx.job_name,
        "$ai_summary_mode": ctx.mode,
        **({"$ai_pattern_focus_scope": ctx.focus_scope} if ctx.focus_scope else {}),
        "$ai_summary_title": sr.title,
        "$ai_summary_flow_diagram": sr.flow_diagram,
        "$ai_summary_bullets": summary_bullets_json,
        "$ai_summary_interesting_notes": summary_notes_json,
        "$ai_text_repr_length": ctx.text_repr_length,
        "trace_timestamp": ctx.trace_first_timestamp,
    }

    create_generated_ai_event(
        event_uuid=uuid4(),
        event=constants.EVENT_NAME_GENERATION_SUMMARY,
        team=ctx.team,
        distinct_id=f"generation_summary_{ctx.team_id}",
        properties=properties,
    )


def _embedding_metadata(batch_run_id: str, job_id: str, job_scope: str = "") -> dict[str, str]:
    """Ids carried in the embedding's `metadata` JSON so `rendering` can stay a fixed enum.

    `batch_run_id` pairs the embedding to its summary event ($ai_batch_run_id); `job_id`
    scopes a clustering read to one ClusteringJob (read back via JSONExtractString).
    """
    return {
        constants.EMBEDDING_METADATA_BATCH_RUN_ID_KEY: batch_run_id,
        constants.EMBEDDING_METADATA_JOB_ID_KEY: job_id,
        **({"job_scope": job_scope} if job_scope else {}),
    }


def _embedding_document_id(item_id: str, job_id: str, job_scope: str = "") -> str:
    """Scope the embedding's `document_id` per (item, job) so overlapping jobs don't collapse on
    the document_embeddings ReplacingMergeTree key — see EMBEDDING_DOCUMENT_ID_JOB_DELIMITER.
    """
    suffix = f"::{job_scope}" if job_scope else ""
    return f"{item_id}{constants.EMBEDDING_DOCUMENT_ID_JOB_DELIMITER}{job_id}{suffix}"


def _embed_trace_summary(
    summary_result: SummarizationResponse,
    trace_id: str,
    mode: str,
    batch_run_id: str,
    job_id: str,
    team: Team,
    job_scope: str = "",
) -> None:
    summary_text = _format_summary_for_embedding(summary_result)
    document_type_with_mode = f"{LLM_TRACES_SUMMARIES_DOCUMENT_TYPE}-{mode}"

    embedder = LLMTracesSummarizerEmbedder(team=team)
    embedder.embed_document(
        content=summary_text,
        document_id=_embedding_document_id(trace_id, job_id, job_scope),
        document_type=document_type_with_mode,
        rendering=mode,
        product=LLM_TRACES_SUMMARIES_PRODUCT,
        metadata=_embedding_metadata(batch_run_id, job_id, job_scope),
    )


def _embed_generation_summary(
    summary_result: SummarizationResponse,
    generation_id: str,
    mode: str,
    batch_run_id: str,
    job_id: str,
    team: Team,
    job_scope: str = "",
) -> None:
    summary_text = _format_summary_for_embedding(summary_result)

    embedder = LLMTracesSummarizerEmbedder(team=team)
    embedder.embed_document(
        content=summary_text,
        document_id=_embedding_document_id(generation_id, job_id, job_scope),
        document_type=constants.GENERATION_DOCUMENT_TYPE,
        rendering=mode,
        product="llm-analytics",
        metadata=_embedding_metadata(batch_run_id, job_id, job_scope),
    )


def _format_summary_for_embedding(summary_result: SummarizationResponse) -> str:
    parts = []
    if summary_result.title:
        parts.append(f"Title: {summary_result.title}")
    if summary_result.flow_diagram:
        parts.append(f"\nFlow:\n{summary_result.flow_diagram}")
    if summary_result.summary_bullets:
        bullets_text = "\n".join(f"- {b.text}" for b in summary_result.summary_bullets)
        parts.append(f"\nSummary:\n{bullets_text}")
    if summary_result.interesting_notes:
        notes_text = "\n".join(f"- {n.text}" for n in summary_result.interesting_notes)
        parts.append(f"\nInteresting Notes:\n{notes_text}")
    return "\n".join(parts)


@temporalio.activity.defn
async def summarize_and_save_activity(input: SummarizeAndSaveInput) -> SummarizationActivityResult:
    """Read text_repr from Redis, call LLM, save event, embed, and clean up."""
    from products.ai_observability.backend.facade.clustering_runtime import require_current_job

    is_generation = input.generation_id is not None
    log = logger.bind(
        trace_id=input.trace_id, generation_id=input.generation_id, team_id=input.team_id, redis_key=input.redis_key
    )

    activity_start = time.monotonic()

    async with Heartbeater():
        # Step 1: Load text_repr from Redis
        redis_client = get_async_client()
        text_repr = await load_text_repr(redis_client, input.redis_key)
        if text_repr is None:
            raise TextReprExpiredError(f"Redis key expired or missing: {input.redis_key}")

        # Step 2: Generate summary using LLM
        mode_enum = SummarizationMode(input.mode)
        model_enum = OpenAIModel(input.model) if input.model else None

        t0 = time.monotonic()
        job_scope = await on_asyncify_pool(require_current_job)(input.team_id, input.job_id, input.job_scope)
        summary_result = await on_asyncify_pool(summarize)(
            text_repr=text_repr,
            team_id=input.team_id,
            mode=mode_enum,
            focus=input.focus,
            model=model_enum,
            user_id=f"temporal-workflow-team-{input.team_id}",
            # The batch pipeline can wait for its summaries, so it takes the cheaper flex tier.
            # The provider falls back to the standard tier when flex is refused or stalls.
            flex=True,
            final_attempt=temporalio.activity.info().attempt
            >= constants.SUMMARIZE_AND_SAVE_RETRY_POLICY.maximum_attempts,
        )
        llm_duration_s = time.monotonic() - t0
        log.info(
            "LLM summary generated",
            llm_duration_s=round(llm_duration_s, 2),
            text_repr_length=len(text_repr),
            model=input.model,
        )

        # Step 3: Save event to ClickHouse
        await on_asyncify_pool(require_current_job)(input.team_id, input.job_id, input.job_scope)
        team = await on_asyncify_pool(Team.objects.get)(id=input.team_id)
        t0 = time.monotonic()
        save_ctx = SaveSummaryEventContext(
            summary_result=summary_result,
            text_repr_length=len(text_repr),
            trace_id=input.trace_id,
            trace_first_timestamp=input.trace_first_timestamp,
            mode=input.mode,
            batch_run_id=input.batch_run_id,
            job_id=input.job_id,
            job_name=input.job_name,
            focus_scope=job_scope if input.focus else "",
            team=team,
            team_id=input.team_id,
        )
        if is_generation:
            assert input.generation_id is not None
            await on_asyncify_pool(_save_generation_summary_event)(save_ctx, input.generation_id)
        else:
            await on_asyncify_pool(_save_trace_summary_event)(save_ctx, input.event_count)
        save_duration_s = time.monotonic() - t0

        # Step 4: Request embedding
        embedding_requested = False
        embedding_request_error = None
        t0 = time.monotonic()
        try:
            if is_generation:
                assert input.generation_id is not None
                await on_asyncify_pool(_embed_generation_summary)(
                    summary_result, input.generation_id, input.mode, input.batch_run_id, input.job_id, team, job_scope
                )
            else:
                await on_asyncify_pool(_embed_trace_summary)(
                    summary_result, input.trace_id, input.mode, input.batch_run_id, input.job_id, team, job_scope
                )
            embedding_requested = True
        except Exception as e:
            embedding_request_error = str(e)
            log.exception("Failed to request embedding", error=embedding_request_error)
        embed_duration_s = time.monotonic() - t0

        # Step 5: Clean up Redis key
        await delete_text_repr(redis_client, input.redis_key)

        total_duration_s = time.monotonic() - activity_start
        log.info(
            "Activity completed",
            total_duration_s=round(total_duration_s, 2),
            llm_duration_s=round(llm_duration_s, 2),
            save_duration_s=round(save_duration_s, 2),
            embed_duration_s=round(embed_duration_s, 2),
            text_repr_length=len(text_repr),
            embedding_requested=embedding_requested,
        )

    return SummarizationActivityResult(
        trace_id=input.trace_id,
        success=True,
        generation_id=input.generation_id,
        text_repr_length=len(text_repr),
        event_count=input.event_count,
        embedding_requested=embedding_requested,
        embedding_request_error=embedding_request_error,
    )
