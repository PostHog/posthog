import json
import uuid
import datetime as dt
from typing import Any

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from parameterized import parameterized
from posthoganalytics.exception_utils import exceptions_from_error_tuple
from temporalio import activity
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    ChildWorkflowError,
    TimeoutError as TemporalTimeoutError,
    TimeoutType,
)

from products.replay_vision.backend.api.observation_progress import _ObservationState, stream_observation_progress
from products.replay_vision.backend.core.scanners.monitor import MonitorOutput
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_scanner import ScannerType
from products.replay_vision.backend.temporal.activities.bump_stuck_counter import (
    bump_stuck_counter_activity,
    legacy_bump_stuck_counter_activity,
)
from products.replay_vision.backend.temporal.activities.call_scanner_provider.provider_activity import (
    call_scanner_provider_activity,
)
from products.replay_vision.backend.temporal.activities.cleanup_gemini_file import cleanup_gemini_file_activity
from products.replay_vision.backend.temporal.activities.create_observation import create_observation_activity
from products.replay_vision.backend.temporal.activities.observation_state import (
    mark_observation_failed_activity,
    mark_observation_ineligible_activity,
)
from products.replay_vision.backend.temporal.activities.observation_steps import (
    finalize_observation_activity,
    prepare_observation_activity,
)
from products.replay_vision.backend.temporal.activities.upload_video_to_gemini import upload_video_to_gemini_activity
from products.replay_vision.backend.temporal.errors import (
    INELIGIBLE_SESSION_ERROR_TYPE,
    SCANNER_FAILURE_ERROR_TYPE,
    FailureKind,
    IneligibleSessionError,
    IneligibleSessionKind,
    ScannerFailureError,
)
from products.replay_vision.backend.temporal.registry import ACTIVITIES
from products.replay_vision.backend.temporal.types import (
    ApplyScannerInputs,
    CreateObservationOutput,
    EnsureSessionAssetOutput,
    PrepareObservationOutput,
    ResolveExperimentVariantOutput,
    ScannerCallOutput,
    UploadedVideo,
)
from products.replay_vision.backend.temporal.workflow import (
    ApplyScannerWorkflow,
    _activity_timeout_kind,
    _extract_kind_for_type,
    _failure_type,
    _root_cause_message,
)
from products.session_replay.backend.facade.contracts import BumpStuckCounterInput

_ATTEMPT = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


def _build_inputs(**overrides: Any) -> ApplyScannerInputs:
    defaults: dict[str, Any] = {
        "scanner_id": uuid.uuid4(),
        "session_id": "sess-1",
        "team_id": 1,
        "triggered_by": ObservationTrigger.ON_DEMAND,
        "triggered_by_user_id": None,
    }
    defaults.update(overrides)
    return ApplyScannerInputs(**defaults)


def _activity_name(activity_fn: Any) -> str:
    if isinstance(activity_fn, str):
        return activity_fn
    definition = activity._Definition.from_callable(activity_fn)
    return definition.name if definition and definition.name else activity_fn.__name__


# The legacy stuck-counter name is registered only when the replay vision queue is its own.
_REPLAY_VISION_ACTIVITY_NAMES = {_activity_name(fn) for fn in [*ACTIVITIES, legacy_bump_stuck_counter_activity]}


class _WorkflowMocks:
    """Tracks `wf.execute_activity` and `wf.execute_child_workflow` calls and dispatches return values per activity."""

    def __init__(
        self,
        *,
        activity_results: dict[Any, Any] | None = None,
        activity_errors: dict[Any, Exception] | None = None,
        child_error: Exception | None = None,
    ) -> None:
        self.activity_results = activity_results or {}
        self.activity_errors = activity_errors or {}
        self.child_error = child_error
        self.activity_calls: list[tuple[Any, Any]] = []
        self.child_calls: list[tuple[tuple, dict]] = []

    async def execute_activity(self, activity_fn: Any, activity_input: Any, **kwargs: Any) -> Any:
        # Without a task_queue the call lands on the Replay Vision queue, so its worker must register the activity.
        # pytest.fail raises a BaseException, which the workflow's fail-soft `except Exception` blocks can't swallow.
        if kwargs.get("task_queue") is None and _activity_name(activity_fn) not in _REPLAY_VISION_ACTIVITY_NAMES:
            pytest.fail(f"{_activity_name(activity_fn)} is not registered on the Replay Vision worker")
        self.activity_calls.append((activity_fn, activity_input))
        if activity_fn in self.activity_errors:
            raise self.activity_errors[activity_fn]
        return self.activity_results.get(activity_fn)

    async def execute_child_workflow(self, *args: Any, **kwargs: Any) -> Any:
        self.child_calls.append((args, kwargs))
        if self.child_error is not None:
            raise self.child_error
        return None


async def _run_workflow(
    inputs: ApplyScannerInputs,
    mocks: _WorkflowMocks,
    workflow_id: str = "wf-test",
    patched: bool = True,
) -> None:
    workflow_info = MagicMock()
    workflow_info.workflow_id = workflow_id
    with (
        patch("temporalio.workflow.info", return_value=workflow_info),
        patch("temporalio.workflow.execute_activity", side_effect=mocks.execute_activity),
        patch("temporalio.workflow.execute_child_workflow", side_effect=mocks.execute_child_workflow),
        # `wf.logger` requires a real workflow event loop, which this direct-call harness skips.
        patch("temporalio.workflow.logger"),
        patch("temporalio.workflow.now", return_value=dt.datetime(2026, 1, 1, tzinfo=dt.UTC)),
        # Outside a workflow `wf.patched` raises; False replays a history recorded before the patch.
        patch("temporalio.workflow.patched", return_value=patched),
    ):
        await ApplyScannerWorkflow().run(inputs)


@pytest.mark.asyncio
@pytest.mark.parametrize("finalize_fails", [False, True])
async def test_folded_apply_scanner_workflow_runs_two_activities_around_the_model_call(finalize_fails: bool) -> None:
    inputs = _build_inputs(session_id="sess-1", team_id=99)
    new_observation_id = uuid.uuid4()
    model_output = MonitorOutput(verdict="yes", reasoning="user exported", confidence=0.9)
    mocks = _WorkflowMocks(
        activity_results={
            create_observation_activity: CreateObservationOutput(
                observation_id=new_observation_id, attempt_created_at=_ATTEMPT, scanner_type=ScannerType.MONITOR
            ),
            prepare_observation_activity: PrepareObservationOutput(asset=EnsureSessionAssetOutput(asset_id=42)),
            upload_video_to_gemini_activity: UploadedVideo(
                file_uri="gemini://files/x", mime_type="video/mp4", gemini_file_name="files/x"
            ),
            call_scanner_provider_activity: ScannerCallOutput(model_output=model_output),
        },
        activity_errors={finalize_observation_activity: ApplicationError("db down")} if finalize_fails else {},
    )

    if finalize_fails:
        with pytest.raises(ApplicationError, match="db down"):
            await _run_workflow(inputs, mocks)
    else:
        await _run_workflow(inputs, mocks)

    pipeline = [
        create_observation_activity,
        prepare_observation_activity,
        upload_video_to_gemini_activity,
        call_scanner_provider_activity,
        finalize_observation_activity,
    ]
    # Finalize deletes the Gemini file itself once the result is saved. When finalize fails, the
    # workflow still marks the row failed and deletes the file.
    expected = (
        [*pipeline, mark_observation_failed_activity, cleanup_gemini_file_activity] if finalize_fails else pipeline
    )
    assert [fn for fn, _ in mocks.activity_calls] == expected
    assert mocks.child_calls[0][1]["id"] == f"replay-vision-rasterize-99-sess-1-{inputs.scanner_id}"
    finalize_input = next(arg for fn, arg in mocks.activity_calls if fn is finalize_observation_activity)
    assert finalize_input.gemini_file_name == "files/x"
    assert finalize_input.exported_asset_id == 42
    assert finalize_input.call_output.model_output == model_output


@pytest.mark.asyncio
async def test_apply_scanner_workflow_marks_failed_when_fetch_raises() -> None:
    new_observation_id = uuid.uuid4()
    fetch_error = ApplicationError("no events", non_retryable=True)
    mocks = _WorkflowMocks(
        activity_results={
            create_observation_activity: CreateObservationOutput(
                observation_id=new_observation_id, attempt_created_at=_ATTEMPT, scanner_type=ScannerType.MONITOR
            ),
        },
        activity_errors={prepare_observation_activity: fetch_error},
    )

    with pytest.raises(ApplicationError, match="no events"):
        await _run_workflow(_build_inputs(session_id="sess-broken"), mocks)

    called = {fn for fn, _ in mocks.activity_calls}
    assert create_observation_activity in called
    assert prepare_observation_activity in called
    assert mark_observation_failed_activity in called
    assert mocks.child_calls == []

    failed_input = mocks.activity_calls[-1][1]
    assert failed_input.observation_id == new_observation_id
    assert "no events" in failed_input.error_reason.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exposed",
    [
        True,
        # An unexposed session is refused before the model call, as ineligible.
        False,
    ],
)
async def test_apply_scanner_workflow_attributes_an_experiment_scan_end_to_end(exposed: bool) -> None:
    # The workflow hands the prepared resolution to both the provider call and finalize, which no activity-level test sees.
    from products.replay_vision.backend.core.scanners.experiment import ExperimentOutput

    context = {"name": "Checkout test", "feature_flag_key": "checkout-flag"}
    mocks = _WorkflowMocks(
        activity_results={
            create_observation_activity: CreateObservationOutput(
                observation_id=uuid.uuid4(), attempt_created_at=_ATTEMPT, scanner_type=ScannerType.EXPERIMENT
            ),
            prepare_observation_activity: PrepareObservationOutput(
                asset=EnsureSessionAssetOutput(asset_id=42),
                experiment_resolution=ResolveExperimentVariantOutput(
                    applicable=True, experiment_variant="test", session_duration_s=250.0, experiment_context=context
                ),
            ),
            upload_video_to_gemini_activity: UploadedVideo(
                file_uri="gemini://files/x", mime_type="video/mp4", gemini_file_name="files/x"
            ),
            call_scanner_provider_activity: ScannerCallOutput(
                model_output=ExperimentOutput(title="t", summary="s", confidence=0.9)
            ),
        },
        activity_errors=(
            {}
            if exposed
            else {
                prepare_observation_activity: IneligibleSessionError(
                    "not exposed", kind=IneligibleSessionKind.NOT_EXPOSED
                )
            }
        ),
    )

    if exposed:
        await _run_workflow(_build_inputs(session_id="sess-exp"), mocks)
    else:
        with pytest.raises(IneligibleSessionError):
            await _run_workflow(_build_inputs(session_id="sess-exp"), mocks)

    called = [fn for fn, _ in mocks.activity_calls]
    prepare = next(arg for fn, arg in mocks.activity_calls if fn is prepare_observation_activity)
    assert prepare.resolve_experiment is True
    if not exposed:
        ineligible = next(arg for fn, arg in mocks.activity_calls if fn is mark_observation_ineligible_activity)
        assert ineligible.error_reason.startswith(f"{IneligibleSessionKind.NOT_EXPOSED}:")
        assert call_scanner_provider_activity not in called
        return
    provider = next(arg for fn, arg in mocks.activity_calls if fn is call_scanner_provider_activity)
    finalize = next(arg for fn, arg in mocks.activity_calls if fn is finalize_observation_activity)
    assert provider.experiment_variant == "test"
    assert provider.experiment_context == context
    assert finalize.experiment_resolution is not None
    assert finalize.experiment_resolution.experiment_variant == "test"
    assert finalize.experiment_resolution.session_duration_s == 250.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rasterizer_type,expect_ineligible,expected_kind",
    [
        # An unrenderable recording is a gate, so it must not land on the failed path telling the user to retry.
        ("NO_SNAPSHOTS", True, "no_snapshots"),
        # An oversized recording is a permanent gate too, not a broken render.
        ("RECORDING_TOO_LARGE", True, "too_large"),
        ("CAPTURE_ABORTED", False, "rasterization_failed"),
        (None, False, "rasterization_failed"),
    ],
)
async def test_apply_scanner_workflow_splits_rasterizer_failures_by_cause(
    rasterizer_type: str | None, expect_ineligible: bool, expected_kind: str
) -> None:
    new_observation_id = uuid.uuid4()
    leaf = (
        # NO_SNAPSHOTS stays retryable while blocks may still be landing, so it reaches us only once the
        # attempts are spent; RECORDING_TOO_LARGE arrives non-retryable. Classification keys off the type
        # alone, so one shape covers both here.
        ApplicationError("No snapshots after processing", type=rasterizer_type, non_retryable=False)
        if rasterizer_type
        else RuntimeError("browser pod vanished")
    )
    mocks = _WorkflowMocks(
        activity_results={
            create_observation_activity: CreateObservationOutput(
                observation_id=new_observation_id, attempt_created_at=_ATTEMPT, scanner_type=ScannerType.MONITOR
            ),
            prepare_observation_activity: PrepareObservationOutput(asset=EnsureSessionAssetOutput(asset_id=42)),
        },
        # Mirrors how the rasterizer's own error reaches the parent: wrapped twice by Temporal.
        child_error=_wrap_in_child_workflow_error(_wrap_in_activity_error(leaf))
        if isinstance(leaf, ApplicationError)
        else leaf,
    )

    with pytest.raises(Exception):
        await _run_workflow(_build_inputs(session_id="sess-raster"), mocks)

    called = {fn for fn, _ in mocks.activity_calls}
    terminal = mark_observation_ineligible_activity if expect_ineligible else mark_observation_failed_activity
    other = mark_observation_failed_activity if expect_ineligible else mark_observation_ineligible_activity
    assert terminal in called
    assert other not in called
    assert mocks.activity_calls[-1][1].error_reason.startswith(f"{expected_kind}:")
    # The video is never uploaded when the render fails, so there is nothing to bill or clean up.
    assert upload_video_to_gemini_activity not in called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patched,expected_activity",
    [(True, bump_stuck_counter_activity), (False, "bump_stuck_counter_activity")],
    ids=["new_execution", "pre_patch_history"],
)
async def test_apply_scanner_workflow_bumps_the_stuck_counter_when_a_render_times_out(
    patched: bool, expected_activity: object
) -> None:
    mocks = _WorkflowMocks(
        activity_results={
            create_observation_activity: CreateObservationOutput(
                observation_id=uuid.uuid4(), attempt_created_at=_ATTEMPT, scanner_type=ScannerType.MONITOR
            ),
            prepare_observation_activity: PrepareObservationOutput(asset=EnsureSessionAssetOutput(asset_id=42)),
        },
        child_error=_wrap_in_child_workflow_error(
            TemporalTimeoutError("timed out", type=TimeoutType.START_TO_CLOSE, last_heartbeat_details=[])
        ),
    )

    with pytest.raises(Exception):
        await _run_workflow(_build_inputs(session_id="sess-raster"), mocks, patched=patched)

    bumps = [arg for fn, arg in mocks.activity_calls if fn == expected_activity]
    assert bumps == [BumpStuckCounterInput(team_id=1, session_id="sess-raster")]
    assert mocks.activity_calls[-1][1].error_reason.startswith("rasterization_failed:")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "leaf_message,non_retryable,expected_kind,expected_reason",
    [
        # A genuine transport blip (5xx, timeout, dropped connection) reaches the parent as a retryable
        # BLOCK_LISTING_FAILED whose message carries the errno and pod address. It must land as retryable
        # infra_transient with the errno and address dropped, so one outage can't mint a fresh error-tracking
        # issue per variant.
        (
            "Failed to fetch block listing: connect ECONNREFUSED 10.0.0.5:6738",
            False,
            FailureKind.INFRA_TRANSIENT,
            "infra_transient:rasterizer could not reach a PostHog dependency (BLOCK_LISTING_FAILED)",
        ),
        # A permanent 4xx (auth, bad request) or malformed listing reaches the parent as a non-retryable
        # BLOCK_LISTING_FAILED. Retrying can't heal it, so it must keep the recording-level rasterization_failed
        # label with its own message, not a false retry prompt that merges into the transient-outage issue.
        (
            "Failed to fetch block listing: 401 - unauthorized",
            True,
            FailureKind.RASTERIZATION_FAILED,
            "rasterization_failed:Failed to fetch block listing: 401 - unauthorized",
        ),
    ],
)
async def test_apply_scanner_workflow_classifies_rasterizer_dependency_failure_by_retryability(
    leaf_message: str, non_retryable: bool, expected_kind: FailureKind, expected_reason: str
) -> None:
    new_observation_id = uuid.uuid4()
    leaf = ApplicationError(leaf_message, type="BLOCK_LISTING_FAILED", non_retryable=non_retryable)
    mocks = _WorkflowMocks(
        activity_results={
            create_observation_activity: CreateObservationOutput(
                observation_id=new_observation_id, attempt_created_at=_ATTEMPT, scanner_type=ScannerType.MONITOR
            ),
            prepare_observation_activity: PrepareObservationOutput(asset=EnsureSessionAssetOutput(asset_id=42)),
        },
        child_error=_wrap_in_child_workflow_error(_wrap_in_activity_error(leaf)),
    )

    with pytest.raises(ScannerFailureError) as exc_info:
        await _run_workflow(_build_inputs(session_id="sess-blocklist"), mocks)

    assert exc_info.value.kind is expected_kind
    called = {fn for fn, _ in mocks.activity_calls}
    assert mark_observation_failed_activity in called
    assert mark_observation_ineligible_activity not in called
    assert mocks.activity_calls[-1][1].error_reason == expected_reason

    if expected_kind is FailureKind.INFRA_TRANSIENT:
        # `from None` keeps the volatile cause out of the chain error tracking serializes, so the outage
        # groups by the stable message instead of the errno and pod address the leaf still carries.
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True
        # Prove it through the real capture serializer: the errno and pod address must not survive into
        # `$exception_list`, or one outage still fragments into a fresh error-tracking issue per variant.
        serialized = exceptions_from_error_tuple((type(exc_info.value), exc_info.value, exc_info.value.__traceback__))
        captured = " ".join(str(item.get("value")) for item in serialized)
        assert "ECONNREFUSED" not in captured
        assert "10.0.0.5" not in captured


@pytest.mark.asyncio
async def test_apply_scanner_workflow_cleans_up_gemini_file_when_call_provider_fails() -> None:
    new_observation_id = uuid.uuid4()
    mocks = _WorkflowMocks(
        activity_results={
            create_observation_activity: CreateObservationOutput(
                observation_id=new_observation_id, attempt_created_at=_ATTEMPT, scanner_type=ScannerType.MONITOR
            ),
            prepare_observation_activity: PrepareObservationOutput(asset=EnsureSessionAssetOutput(asset_id=42)),
            upload_video_to_gemini_activity: UploadedVideo(
                file_uri="gemini://files/x", mime_type="video/mp4", gemini_file_name="files/x"
            ),
        },
        activity_errors={call_scanner_provider_activity: ApplicationError("model rejected", non_retryable=True)},
    )

    with pytest.raises(ApplicationError, match="model rejected"):
        await _run_workflow(_build_inputs(session_id="sess-bad"), mocks)

    called = {fn for fn, _ in mocks.activity_calls}
    assert upload_video_to_gemini_activity in called
    assert call_scanner_provider_activity in called
    assert cleanup_gemini_file_activity in called  # cleanup ran despite call_provider raising
    assert mark_observation_failed_activity in called
    # mark_succeeded must NOT have been called
    assert finalize_observation_activity not in called


@pytest.mark.asyncio
async def test_apply_scanner_workflow_exits_when_create_returns_no_attempt() -> None:
    mocks = _WorkflowMocks(
        activity_results={
            create_observation_activity: CreateObservationOutput(
                observation_id=uuid.uuid4(), scanner_type=ScannerType.MONITOR
            ),
        },
    )

    await _run_workflow(_build_inputs(session_id="sess-dup"), mocks)

    assert [fn for fn, _ in mocks.activity_calls] == [create_observation_activity]
    assert mocks.child_calls == []


_PROGRESS_MODULE = "products.replay_vision.backend.api.observation_progress"


def test_workflow_get_progress_advances_through_phases() -> None:
    workflow = ApplyScannerWorkflow()
    assert workflow.get_progress() == {
        "phase": "queued",
        "step": 0,
        "total_steps": 6,
        "rasterizer_workflow_id": None,
        "phase_started_at": None,
    }

    rendering_started = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC)
    with patch("temporalio.workflow.now", return_value=rendering_started):
        workflow._advance_phase("rendering", rasterizer_workflow_id="rast-1")
    progress = workflow.get_progress()
    assert progress["phase"] == "rendering"
    assert progress["step"] == 2
    assert progress["rasterizer_workflow_id"] == "rast-1"
    assert progress["phase_started_at"] == rendering_started.timestamp()

    # A later phase without an id keeps the previously recorded rasterizer id.
    with patch("temporalio.workflow.now", return_value=rendering_started):
        workflow._advance_phase("analyzing")
    assert workflow.get_progress()["phase"] == "analyzing"
    assert workflow.get_progress()["rasterizer_workflow_id"] == "rast-1"


async def test_progress_stream_completes_immediately_for_terminal_observation() -> None:
    # Fast path: opening the stream for a settled observation emits a single complete event and closes.
    observation = ReplayObservation(id=uuid.uuid4(), status=ObservationStatus.SUCCEEDED)
    events = [event async for event in stream_observation_progress(observation)]
    assert len(events) == 1
    assert "event: observation-complete" in events[0]
    assert '"status": "succeeded"' in events[0]


async def test_progress_stream_repeats_last_tick_when_query_fails() -> None:
    observation = ReplayObservation(id=uuid.uuid4(), team_id=1, status=ObservationStatus.RUNNING)
    analyzing = {"phase": "analyzing", "step": 4, "total_steps": 6, "rasterizer_workflow_id": None}
    states = iter(
        [
            _ObservationState(status=ObservationStatus.RUNNING, workflow_id="wf-1"),
            _ObservationState(status=ObservationStatus.RUNNING, workflow_id="wf-1"),
            _ObservationState(status=ObservationStatus.SUCCEEDED, workflow_id="wf-1"),
        ]
    )
    with (
        patch(f"{_PROGRESS_MODULE}.async_connect", AsyncMock(return_value=MagicMock())),
        patch(f"{_PROGRESS_MODULE}._read_observation_state", AsyncMock(side_effect=lambda *_: next(states))),
        patch(f"{_PROGRESS_MODULE}._query_progress", AsyncMock(side_effect=[analyzing, None])),
        patch(f"{_PROGRESS_MODULE}.asyncio.sleep", AsyncMock()),
    ):
        events = [event async for event in stream_observation_progress(observation)]

    phases = [json.loads(e.split("data: ", 1)[1])["phase"] for e in events if "observation-progress" in e]
    assert phases == ["analyzing", "analyzing"]
    assert "observation-complete" in events[-1]


@pytest.mark.asyncio
async def test_apply_scanner_workflow_propagates_workflow_id_to_create() -> None:
    mocks = _WorkflowMocks(
        activity_results={
            create_observation_activity: CreateObservationOutput(
                observation_id=uuid.uuid4(), scanner_type=ScannerType.MONITOR
            ),
        },
    )
    inputs = _build_inputs(
        scanner_id=uuid.uuid4(),
        session_id="sess-id",
        team_id=7,
        triggered_by=ObservationTrigger.SCHEDULE,
        triggered_by_user_id=42,
    )

    await _run_workflow(inputs, mocks, workflow_id="wf-from-info")

    create_input = mocks.activity_calls[0][1]
    assert create_input.scanner_id == inputs.scanner_id
    assert create_input.session_id == "sess-id"
    assert create_input.team_id == 7
    assert create_input.triggered_by == ObservationTrigger.SCHEDULE
    assert create_input.triggered_by_user_id == 42
    assert create_input.workflow_id == "wf-from-info"


def _wrap_in_activity_error(cause: ApplicationError) -> ActivityError:
    """Build a minimal ActivityError shaped like what Temporal raises into a workflow's `except` block."""
    activity_err = ActivityError.__new__(ActivityError)
    activity_err.__cause__ = cause
    return activity_err


def _wrap_in_child_workflow_error(cause: BaseException) -> ChildWorkflowError:
    """Same idea one level up: what a failing child workflow raises into the parent's `except` block."""
    child_err = ChildWorkflowError.__new__(ChildWorkflowError)
    child_err.__cause__ = cause
    return child_err


class TestWorkflowErrorHelpers:
    """Unit tests for the workflow's exception-classification helpers."""

    @pytest.mark.parametrize(
        "make_error, error_type, expected",
        [
            pytest.param(
                lambda: IneligibleSessionError("session is too short", kind=IneligibleSessionKind.TOO_SHORT),
                INELIGIBLE_SESSION_ERROR_TYPE,
                "too_short",
                id="ineligible_direct",
            ),
            pytest.param(
                lambda: _wrap_in_activity_error(
                    IneligibleSessionError("no recording", kind=IneligibleSessionKind.NO_RECORDING)
                ),
                INELIGIBLE_SESSION_ERROR_TYPE,
                "no_recording",
                id="ineligible_wrapped_by_the_worker",
            ),
            pytest.param(
                lambda: ScannerFailureError("gemini rejected", kind=FailureKind.PROVIDER_REJECTED),
                SCANNER_FAILURE_ERROR_TYPE,
                "provider_rejected",
                id="failure_direct",
            ),
            pytest.param(
                lambda: _wrap_in_activity_error(ScannerFailureError("missing asset", kind=FailureKind.INTERNAL_ERROR)),
                SCANNER_FAILURE_ERROR_TYPE,
                "internal_error",
                id="failure_wrapped_by_the_worker",
            ),
            pytest.param(
                lambda: ApplicationError("something broke", type="RuntimeError", non_retryable=True),
                INELIGIBLE_SESSION_ERROR_TYPE,
                None,
                id="unrelated_error_is_not_ineligible",
            ),
            pytest.param(
                lambda: ApplicationError("something broke", type="RuntimeError", non_retryable=True),
                SCANNER_FAILURE_ERROR_TYPE,
                None,
                id="unrelated_error_is_not_a_failure",
            ),
        ],
    )
    def test_extract_kind_for_type(self, make_error: Any, error_type: str, expected: str | None) -> None:
        assert _extract_kind_for_type(make_error(), error_type) == expected

    def test_root_cause_message_strips_temporal_wrapper(self) -> None:
        leaf = ApplicationError("Gemini file files/abc reached state FAILED", type="RuntimeError")
        wrapped = _wrap_in_activity_error(leaf)
        assert _root_cause_message(wrapped) == "Gemini file files/abc reached state FAILED"

    def test_root_cause_message_falls_back_to_str_for_bare_exceptions(self) -> None:
        assert _root_cause_message(ValueError("bad arg")) == "bad arg"

    def test_failure_type_survives_a_child_workflow_wrap(self) -> None:
        # The rasterizer's code reaches the parent through ChildWorkflowError -> ActivityError -> ApplicationError.
        # Losing it to that wrapping is what makes an unrenderable recording look like a generic render failure.
        leaf = ApplicationError("No snapshots after processing", type="NO_SNAPSHOTS", non_retryable=True)
        wrapped = _wrap_in_child_workflow_error(_wrap_in_activity_error(leaf))
        assert _failure_type(wrapped) == "NO_SNAPSHOTS"

    @parameterized.expand(
        [
            ("provider_call_timeout", "call_scanner_provider_activity", True, "provider_transient"),
            ("upload_timeout", "replay_vision_upload_video_to_gemini_activity", True, "provider_transient"),
            ("other_activity_timeout", "prepare_observation_activity", True, "infra_transient"),
            ("provider_call_non_timeout", "call_scanner_provider_activity", False, None),
        ]
    )
    def test_activity_timeout_kind_separates_provider_from_our_own_infra(
        self, _label: str, activity_type: str, timed_out: bool, expected: str | None
    ) -> None:
        err = ActivityError(
            "activity failed",
            scheduled_event_id=1,
            started_event_id=2,
            identity="worker",
            activity_type=activity_type,
            activity_id="a1",
            retry_state=None,
        )
        if timed_out:
            err.__cause__ = TemporalTimeoutError(
                "timed out", type=TimeoutType.START_TO_CLOSE, last_heartbeat_details=[]
            )
        else:
            err.__cause__ = ApplicationError("boom", type="RuntimeError")
        assert _activity_timeout_kind(err) == expected
