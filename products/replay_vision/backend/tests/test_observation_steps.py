import uuid
import asyncio
import datetime as dt
from contextlib import ExitStack
from typing import Any

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from parameterized import parameterized
from temporalio.exceptions import ApplicationError

from products.replay_vision.backend.core.scanners.base import SignalFinding
from products.replay_vision.backend.core.scanners.classifier import ClassifierOutput
from products.replay_vision.backend.core.scanners.monitor import MonitorOutput
from products.replay_vision.backend.core.scanners.scorer import ScorerOutput
from products.replay_vision.backend.core.scanners.summarizer import SummarizerOutput
from products.replay_vision.backend.models.replay_scanner import ScannerType
from products.replay_vision.backend.temporal.activities.embed_observation import embed_observation
from products.replay_vision.backend.temporal.activities.emit_classifier_tags import emit_classifier_tags
from products.replay_vision.backend.temporal.activities.observation_steps import (
    finalize_observation_activity,
    prepare_observation_activity,
)
from products.replay_vision.backend.temporal.errors import IneligibleSessionError, IneligibleSessionKind
from products.replay_vision.backend.temporal.types import (
    EmbedObservationInputs,
    EmitClassifierTagsInputs,
    EmittedSignal,
    EnsureSessionAssetOutput,
    FinalizeObservationInputs,
    PrepareObservationInputs,
    ResolveExperimentVariantOutput,
    ScannerCallOutput,
)

_APPLY_STEPS = "products.replay_vision.backend.temporal.activities.observation_steps"


def _inline_sync_to_async(fn: Any, **_: Any) -> Any:
    # Runs the sync step on the test's own thread, so these database-free tests never reach Django connections.
    async def run(*args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing_step, expect_error, stalled_step",
    [
        # The network capture is a side input, so the scan runs without it.
        ("fetch_session_network", False, None),
        ("fetch_session_events", True, None),
        ("resolve_experiment_variant", True, None),
        # An ineligible session must not wait out a stalled sibling, or the retries end it as failed.
        ("fetch_session_events", True, "ensure_session_asset"),
        # The network fetch is not watched for ineligibility, but must still stop when the activity ends.
        ("fetch_session_events", True, "fetch_session_network"),
    ],
)
async def test_prepare_observation_activity_only_absorbs_a_network_failure(
    failing_step: str, expect_error: bool, stalled_step: str | None
) -> None:
    observation_id = uuid.uuid4()
    async_steps = {
        name: AsyncMock()
        for name in (
            "fetch_session_events",
            "fetch_session_network",
            "ensure_session_asset",
            "resolve_experiment_variant",
        )
    }
    async_steps["ensure_session_asset"].return_value = EnsureSessionAssetOutput(asset_id=42)
    async_steps["resolve_experiment_variant"].return_value = ResolveExperimentVariantOutput(
        applicable=True, experiment_variant="test"
    )
    async_steps[failing_step].side_effect = IneligibleSessionError("unexposed", kind=IneligibleSessionKind.NOT_EXPOSED)
    stall_cancelled = asyncio.Event()
    if stalled_step:

        async def stall(_: object) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stall_cancelled.set()
                raise

        async_steps[stalled_step].side_effect = stall
    mark_running = MagicMock()
    with ExitStack() as stack:
        stack.enter_context(patch(f"{_APPLY_STEPS}.mark_observation_running", mark_running))
        stack.enter_context(patch(f"{_APPLY_STEPS}.database_sync_to_async", _inline_sync_to_async))
        stack.enter_context(patch("products.replay_vision.backend.temporal.decorators.close_stale_db_connections"))
        for name, mock in async_steps.items():
            stack.enter_context(patch(f"{_APPLY_STEPS}.{name}", mock))
        call = prepare_observation_activity(
            PrepareObservationInputs(observation_id=observation_id, team_id=1, session_id="s", resolve_experiment=True)
        )
        if expect_error:
            with pytest.raises(IneligibleSessionError):
                await asyncio.wait_for(call, timeout=5)
            assert stall_cancelled.is_set() == bool(stalled_step)
            return
        output = await call

    mark_running.assert_called_once()
    assert output.asset.asset_id == 42
    assert output.experiment_resolution is not None
    assert output.experiment_resolution.experiment_variant == "test"


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", ["mark_succeeded", "event"])
async def test_finalize_observation_activity_only_raises_when_the_result_write_fails(fail: str) -> None:
    calls: list[str] = []

    def record_success(_: object) -> bool:
        calls.append("mark_succeeded")
        return True

    mark_succeeded = MagicMock(side_effect=record_success)
    if fail == "mark_succeeded":
        mark_succeeded.side_effect = RuntimeError("db down")

    async def emit_event(_: object) -> None:
        calls.append("event")
        if fail == "event":
            raise RuntimeError("capture down")

    async def cleanup(_: object) -> None:
        calls.append("cleanup")

    inputs = FinalizeObservationInputs(
        team_id=1,
        session_id="s",
        scanner_id=uuid.uuid4(),
        observation_id=uuid.uuid4(),
        scanner_type=ScannerType.MONITOR,
        exported_asset_id=42,
        call_output=ScannerCallOutput(model_output=MonitorOutput(verdict="yes", reasoning="r", confidence=0.9)),
        gemini_file_name="files/x",
    )
    with (
        patch(f"{_APPLY_STEPS}.attempt_can_publish", return_value=True),
        patch(f"{_APPLY_STEPS}.mark_observation_succeeded", mark_succeeded),
        patch(f"{_APPLY_STEPS}.emit_observation_event", emit_event),
        patch(f"{_APPLY_STEPS}.embed_observation", AsyncMock()),
        patch(f"{_APPLY_STEPS}.cleanup_gemini_file", cleanup),
        patch(f"{_APPLY_STEPS}.database_sync_to_async", _inline_sync_to_async),
        patch(f"{_APPLY_STEPS}.asyncio.sleep", AsyncMock()),
        patch("products.replay_vision.backend.temporal.decorators.close_stale_db_connections"),
    ):
        if fail == "mark_succeeded":
            with pytest.raises(RuntimeError, match="db down"):
                await finalize_observation_activity(inputs)
            # A retry of the activity must not repeat delivery, so nothing runs after a failed write.
            assert calls == []
            return
        await finalize_observation_activity(inputs)

    # The result is saved before any delivery step, and a failed delivery step neither raises nor skips the cleanup.
    assert calls[0] == "mark_succeeded"
    assert sorted(calls[1:]) == ["cleanup", "event", "event", "event"]


def _summarizer_output() -> SummarizerOutput:
    return SummarizerOutput(
        title="Login attempt",
        summary="User tried to authenticate but the form failed twice.",
        confidence=0.9,
    )


def _summarizer_output_without_text() -> SummarizerOutput:
    return SummarizerOutput(title="", summary="   ", confidence=0.9)


def _classifier_output() -> ClassifierOutput:
    return ClassifierOutput(
        tags=["support"],
        tags_freeform=["billing"],
        reasoning="user contacted support about billing",
        confidence=0.85,
    )


@pytest.mark.asyncio
async def test_embed_observation_emits_title_and_summary_as_one_document() -> None:
    out = SummarizerOutput(
        title="Investigation",
        summary="User browsed dashboards and clicked through several insights.",
        confidence=0.8,
    )
    scanner_id = uuid.uuid4()
    inputs = EmbedObservationInputs(
        team_id=99, session_id="sess-abc", observation_id=uuid.uuid4(), scanner_id=scanner_id, model_output=out
    )
    with patch(
        "products.replay_vision.backend.temporal.activities.embed_observation.emit_embedding_request"
    ) as mock_emit:
        await embed_observation(inputs)

    assert [call.kwargs["rendering"] for call in mock_emit.call_args_list] == ["summary"]
    assert mock_emit.call_args.kwargs["content"] == (
        "Investigation\n\nUser browsed dashboards and clicked through several insights."
    )
    for call in mock_emit.call_args_list:
        assert call.kwargs["team_id"] == 99
        assert call.kwargs["product"] == "replay-vision"
        assert call.kwargs["document_type"] == "replay-observation"
        assert call.kwargs["document_id"] == str(inputs.observation_id)
        assert call.kwargs["models"] == ["text-embedding-3-large-3072"]
        # session_id + scanner_id are carried in metadata so search results map embeddings → sessions, scoped to a scanner.
        assert call.kwargs["metadata"]["session_id"] == "sess-abc"
        assert call.kwargs["metadata"]["team_id"] == 99
        assert call.kwargs["metadata"]["observation_id"] == str(inputs.observation_id)
        assert call.kwargs["metadata"]["scanner_id"] == str(scanner_id)


@parameterized.expand(
    [
        (
            "monitor",
            MonitorOutput(verdict="no", reasoning="checkout button never rendered", confidence=0.9),
            {"verdict": "no"},
        ),
        (
            "scorer",
            ScorerOutput(score=0.0, reasoning="user rage-clicked a broken button", confidence=0.7),
            {"score": 0.0},
        ),
        ("classifier", _classifier_output(), {"tags": ["support", "billing"]}),
    ]
)
@pytest.mark.asyncio
async def test_embed_observation_emits_reasoning_for_non_summarizer(_name, model_output, expected_metadata) -> None:
    scanner_id = uuid.uuid4()
    inputs = EmbedObservationInputs(
        team_id=99, session_id="sess-r", observation_id=uuid.uuid4(), scanner_id=scanner_id, model_output=model_output
    )
    with patch(
        "products.replay_vision.backend.temporal.activities.embed_observation.emit_embedding_request"
    ) as mock_emit:
        await embed_observation(inputs)

    assert [call.kwargs["rendering"] for call in mock_emit.call_args_list] == ["reasoning"]
    call = mock_emit.call_args_list[0]
    assert call.kwargs["content"] == model_output.reasoning
    assert call.kwargs["document_id"] == str(inputs.observation_id)
    metadata = call.kwargs["metadata"]
    assert metadata["scanner_id"] == str(scanner_id)
    # The exact outcome is stamped into metadata so search can filter on it inside ClickHouse.
    for key, value in expected_metadata.items():
        assert metadata[key] == value


@pytest.mark.asyncio
async def test_emit_classifier_tags_produces_kafka_payload() -> None:
    inputs = EmitClassifierTagsInputs(
        team_id=99, session_id="sess-classify", observation_id=uuid.uuid4(), classifier_output=_classifier_output()
    )
    session_start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)

    with (
        patch(
            "products.replay_vision.backend.temporal.activities.emit_classifier_tags._load_session_identity",
            return_value=("user-77", session_start),
        ),
        patch(
            "products.replay_vision.backend.temporal.activities.emit_classifier_tags.producer_scope"
        ) as mock_producer_scope,
    ):
        producer = mock_producer_scope.return_value.__enter__.return_value

        await emit_classifier_tags(inputs)

    producer.produce.assert_called_once()
    payload = producer.produce.call_args.kwargs["data"]
    assert payload["session_id"] == "sess-classify"
    assert payload["team_id"] == 99
    assert payload["distinct_id"] == "user-77"
    assert payload["ai_tags_fixed"] == ["support"]
    assert payload["ai_tags_freeform"] == ["billing"]
    assert "ai_highlighted" not in payload
    assert payload["click_count"] == 0
    assert payload["keypress_count"] == 0
    assert payload["urls"] == []
    assert payload["first_url"] is None


@pytest.mark.asyncio
async def test_emit_classifier_tags_raises_when_metadata_missing() -> None:
    inputs = EmitClassifierTagsInputs(
        team_id=99, session_id="sess-missing", observation_id=uuid.uuid4(), classifier_output=_classifier_output()
    )
    with patch(
        "products.replay_vision.backend.temporal.activities.emit_classifier_tags._load_session_identity",
        return_value=None,
    ):
        with pytest.raises(ApplicationError, match="No persisted session metadata"):
            await emit_classifier_tags(inputs)


@pytest.mark.asyncio
async def test_embed_observation_raises_when_kafka_delivery_fails() -> None:
    inputs = EmbedObservationInputs(
        team_id=99,
        session_id="sess-x",
        observation_id=uuid.uuid4(),
        scanner_id=uuid.uuid4(),
        model_output=_summarizer_output(),
    )
    failed_result = MagicMock()
    failed_result.get.side_effect = RuntimeError("broker timeout")
    with patch(
        "products.replay_vision.backend.temporal.activities.embed_observation.emit_embedding_request",
        return_value=failed_result,
    ):
        with pytest.raises(RuntimeError, match="broker timeout"):
            await embed_observation(inputs)


@pytest.mark.asyncio
async def test_emit_classifier_tags_raises_when_kafka_delivery_fails() -> None:
    inputs = EmitClassifierTagsInputs(
        team_id=99, session_id="sess-classify", observation_id=uuid.uuid4(), classifier_output=_classifier_output()
    )
    session_start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)
    failed_result = MagicMock()
    failed_result.get.side_effect = RuntimeError("broker timeout")

    with (
        patch(
            "products.replay_vision.backend.temporal.activities.emit_classifier_tags._load_session_identity",
            return_value=("user-77", session_start),
        ),
        patch(
            "products.replay_vision.backend.temporal.activities.emit_classifier_tags.producer_scope"
        ) as mock_producer_scope,
    ):
        producer = mock_producer_scope.return_value.__enter__.return_value
        producer.produce.return_value = failed_result

        with pytest.raises(RuntimeError, match="broker timeout"):
            await emit_classifier_tags(inputs)


def _finalize_inputs(call_output: ScannerCallOutput) -> FinalizeObservationInputs:
    return FinalizeObservationInputs(
        team_id=1,
        session_id="s",
        scanner_id=uuid.uuid4(),
        observation_id=uuid.uuid4(),
        scanner_type=ScannerType.MONITOR,
        exported_asset_id=42,
        call_output=call_output,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_output, expected_deliveries",
    [
        (_summarizer_output(), ["embed", "event"]),
        (_summarizer_output_without_text(), ["event"]),
        (_classifier_output(), ["embed", "event", "tags"]),
        # Monitors embed their reasoning, but only classifiers fan out tags.
        (MonitorOutput(verdict="yes", reasoning="user exported", confidence=0.9), ["embed", "event"]),
    ],
)
async def test_finalize_observation_activity_dispatches_deliveries_by_output_type(
    model_output: Any, expected_deliveries: list[str]
) -> None:
    delivered: list[tuple[str, Any]] = []

    def record(step: str) -> Any:
        async def run(step_inputs: Any) -> None:
            delivered.append((step, step_inputs))

        return run

    with (
        patch(f"{_APPLY_STEPS}.attempt_can_publish", return_value=True),
        patch(f"{_APPLY_STEPS}.mark_observation_succeeded"),
        patch(f"{_APPLY_STEPS}.emit_observation_event", record("event")),
        patch(f"{_APPLY_STEPS}.embed_observation", record("embed")),
        patch(f"{_APPLY_STEPS}.emit_classifier_tags", record("tags")),
        patch(f"{_APPLY_STEPS}.database_sync_to_async", _inline_sync_to_async),
        patch("products.replay_vision.backend.temporal.decorators.close_stale_db_connections"),
    ):
        await finalize_observation_activity(_finalize_inputs(ScannerCallOutput(model_output=model_output)))

    assert sorted(step for step, _ in delivered) == expected_deliveries
    for step, step_inputs in delivered:
        assert (step_inputs.classifier_output if step == "tags" else step_inputs.model_output) == model_output


@pytest.mark.asyncio
@pytest.mark.parametrize("superseded_at", ["start", "result_write"])
async def test_finalize_observation_activity_publishes_nothing_for_an_attempt_a_retry_superseded(
    superseded_at: str,
) -> None:
    # Signals and deliveries key on the observation id, so the stale attempt's would shadow the retry's.
    emit_signals = MagicMock(return_value=[])
    emit_event = AsyncMock()
    cleanup = AsyncMock()
    call_output = ScannerCallOutput(
        model_output=MonitorOutput(verdict="yes", reasoning="stale", confidence=0.9),
        signals=[
            SignalFinding(
                problem_type="bug",
                headline="Stale finding",
                start_time=1,
                end_time=2,
                url="https://app.example.com/",
                description="From the superseded attempt",
                confidence=0.8,
            )
        ],
    )
    with (
        patch(f"{_APPLY_STEPS}.attempt_can_publish", return_value=superseded_at != "start"),
        patch(f"{_APPLY_STEPS}.mark_observation_succeeded", return_value=False) as mark_succeeded,
        patch(f"{_APPLY_STEPS}.emit_observation_signal_summaries", emit_signals),
        patch(f"{_APPLY_STEPS}.emit_observation_event", emit_event),
        patch(f"{_APPLY_STEPS}.embed_observation", AsyncMock()),
        patch(f"{_APPLY_STEPS}.cleanup_gemini_file", cleanup),
        patch(f"{_APPLY_STEPS}.database_sync_to_async", _inline_sync_to_async),
        patch("products.replay_vision.backend.temporal.decorators.close_stale_db_connections"),
    ):
        await finalize_observation_activity(
            _finalize_inputs(call_output).model_copy(update={"gemini_file_name": "files/x"})
        )

    assert mark_succeeded.called is (superseded_at == "result_write")
    assert emit_signals.called is (superseded_at == "result_write")
    emit_event.assert_not_called()
    # The skipped result still leaves an uploaded video behind, which nothing else in the run deletes.
    cleanup.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("emission_times_out", [False, True])
async def test_finalize_observation_activity_records_the_emitted_signals_on_the_result(
    emission_times_out: bool,
) -> None:
    emitted = [EmittedSignal(problem_type="bug", headline="Checkout CTA does nothing", confidence=0.8)]
    emit = MagicMock(side_effect=TimeoutError() if emission_times_out else None, return_value=emitted)
    mark_succeeded = MagicMock()
    call_output = ScannerCallOutput(
        model_output=MonitorOutput(verdict="yes", reasoning="user hit the broken CTA", confidence=0.9),
        signals=[
            SignalFinding(
                problem_type="bug",
                headline="Checkout CTA does nothing",
                start_time=30,
                end_time=35,
                url="https://app.example.com/cart",
                description="Checkout CTA is broken on /cart",
                confidence=0.8,
            )
        ],
    )

    with (
        patch(f"{_APPLY_STEPS}.attempt_can_publish", return_value=True),
        patch(f"{_APPLY_STEPS}.emit_observation_signal_summaries", emit),
        patch(f"{_APPLY_STEPS}.mark_observation_succeeded", mark_succeeded),
        patch(f"{_APPLY_STEPS}.emit_observation_event", AsyncMock()),
        patch(f"{_APPLY_STEPS}.embed_observation", AsyncMock()),
        patch(f"{_APPLY_STEPS}.database_sync_to_async", _inline_sync_to_async),
        patch("products.replay_vision.backend.temporal.decorators.close_stale_db_connections"),
    ):
        await finalize_observation_activity(_finalize_inputs(call_output))

    assert emit.call_args.args[0].exported_asset_id == 42
    result = mark_succeeded.call_args.args[0].scanner_result
    if emission_times_out:
        assert (result.signals_count, result.signal_problem_types, result.signal_summaries) == (0, [], [])
    else:
        assert result.signals_count == 1
        assert result.signal_problem_types == ["bug"]
        assert [(s.problem_type, s.headline) for s in result.signal_summaries] == [("bug", "Checkout CTA does nothing")]
