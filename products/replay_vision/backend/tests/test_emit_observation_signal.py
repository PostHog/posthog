import uuid
import asyncio
import datetime as dt
from typing import Any

import pytest
from unittest.mock import AsyncMock, patch

from products.replay_vision.backend.core.scanners.base import SignalFinding
from products.replay_vision.backend.models.replay_observation import ReplayObservation
from products.replay_vision.backend.temporal.activities.emit_observation_signal import (
    SIGNAL_WEIGHT,
    emit_observation_signal_summaries,
)
from products.replay_vision.backend.temporal.types import (
    EmitObservationSignalInputs,
    EventTable,
    ScannerLlmInputs,
    SessionMetadata,
)
from products.replay_vision.backend.tests.helpers import _make_observation, make_scanner
from products.signals.backend.contracts import ReplayVisionScannerFindingSignalInput

# emit_observation_signal_summaries

_EMIT_SIGNAL_PATCH = "products.replay_vision.backend.temporal.activities.emit_observation_signal.emit_signal"

_LOAD_LLM_INPUTS_PATCH = "products.replay_vision.backend.temporal.activities.emit_observation_signal._load_llm_inputs"


def _emitted_problem_types(inputs: EmitObservationSignalInputs) -> list[str]:
    return [signal.problem_type for signal in emit_observation_signal_summaries(inputs)]


@pytest.mark.django_db(transaction=True)
class TestEmitObservationSignalActivity:
    def _signal(self, confidence: float = 0.8, **overrides) -> SignalFinding:
        defaults: dict = {
            "problem_type": "bug",
            "headline": "Checkout CTA does nothing",
            "start_time": 72,
            "end_time": 78,
            "url": "https://app.example.com/cart",
            "description": "Broken checkout CTA on /cart",
            "confidence": confidence,
        }
        defaults.update(overrides)
        return SignalFinding(**defaults)

    def _inputs(
        self,
        observation: ReplayObservation,
        confidence: float = 0.8,
        signals: list[SignalFinding] | None = None,
        **overrides,
    ) -> EmitObservationSignalInputs:
        defaults: dict = {
            "team_id": observation.team_id,
            "observation_id": observation.id,
            "exported_asset_id": 4242,
            "signals": signals if signals is not None else [self._signal(confidence)],
        }
        defaults.update(overrides)
        return EmitObservationSignalInputs(**defaults)

    def _llm_inputs(self, observation: ReplayObservation) -> ScannerLlmInputs:
        return ScannerLlmInputs(
            session_id=observation.session_id,
            team_id=observation.team_id,
            events=EventTable(columns=["event"], rows=[["$pageview"]]),
            distinct_id="user-distinct-99",
            metadata=SessionMetadata(
                start_time=dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC),
                end_time=dt.datetime(2026, 5, 12, 10, 5, 0, tzinfo=dt.UTC),
                duration_seconds=300.0,
                active_seconds=120.0,
            ),
        )

    def test_emits_via_the_signals_facade(self) -> None:
        scanner = make_scanner(emits_signals=True)
        observation = _make_observation(scanner)

        with (
            patch(_EMIT_SIGNAL_PATCH, new_callable=AsyncMock, return_value=True) as mock_emit,
            patch(_LOAD_LLM_INPUTS_PATCH, return_value=self._llm_inputs(observation)),
        ):
            assert _emitted_problem_types(self._inputs(observation)) == ["bug"]

        assert mock_emit.await_args is not None
        kwargs = mock_emit.await_args.kwargs
        assert kwargs["source_product"] == "replay_vision"
        assert kwargs["source_type"] == "scanner_finding"
        assert kwargs["source_id"] == f"observation:{observation.id}:0"  # unique per finding (index 0)
        assert kwargs["description"] == "Broken checkout CTA on /cart"
        assert kwargs["weight"] == SIGNAL_WEIGHT
        assert kwargs["observed_at"] == dt.datetime(2026, 5, 12, 10, 1, 18, tzinfo=dt.UTC)
        extra = kwargs["extra"]
        assert extra["scanner_id"] == str(scanner.id)
        assert extra["scanner_type"] == "monitor"
        assert extra["session_id"] == observation.session_id
        assert extra["confidence"] == 0.8
        # Stolen from the session-summaries signal shape:
        assert extra["problem_type"] == "bug"
        assert extra["start_time"] == 72
        assert extra["end_time"] == 78
        assert extra["url"] == "https://app.example.com/cart"
        assert extra["exported_asset_id"] == 4242
        assert extra["distinct_id"] == "user-distinct-99"
        # These are the *recording* (snapshot) bounds — the REC_T=0 anchor for start_time/end_time.
        assert extra["recording_start_time"] == "2026-05-12T10:00:00+00:00"
        assert extra["recording_end_time"] == "2026-05-12T10:05:00+00:00"
        assert extra["recording_duration"] == 300.0
        assert extra["recording_active_seconds"] == 120.0

        # The variant is `extra="forbid"`: every emitted key must be declared, or the facade silently
        # drops the signal (fail-soft to 0). Validate the real payload to pin that contract.
        ReplayVisionScannerFindingSignalInput.model_validate(
            {
                "source_product": kwargs["source_product"],
                "source_type": kwargs["source_type"],
                "source_id": kwargs["source_id"],
                "description": kwargs["description"],
                "weight": kwargs["weight"],
                "extra": extra,
            }
        )

    def test_a_stalled_emission_stops_at_the_deadline_and_skips_the_rest(self) -> None:
        scanner = make_scanner(emits_signals=True)
        observation = _make_observation(scanner)

        async def stall(**_: Any) -> None:
            await asyncio.Event().wait()

        inputs = self._inputs(observation, signals=[self._signal(), self._signal()])
        with (
            patch(_EMIT_SIGNAL_PATCH, side_effect=stall) as mock_emit,
            patch(_LOAD_LLM_INPUTS_PATCH, return_value=None),
        ):
            assert emit_observation_signal_summaries(inputs, timeout_s=0.05) == []

        assert mock_emit.call_count == 1

    @pytest.mark.parametrize(
        "llm_inputs,has_recording_start",
        [
            # The Redis state expired, which reads back as a clean None.
            pytest.param({"return_value": None}, True, id="state_lapsed"),
            pytest.param({"side_effect": Exception("redis down")}, True, id="redis_error"),
            pytest.param({"return_value": None}, False, id="no_recording_start"),
        ],
    )
    def test_missing_session_enrichment_does_not_drop_signals(
        self, llm_inputs: dict[str, Any], has_recording_start: bool
    ) -> None:
        # Either way the signal must go out without the session fields, not be dropped.
        scanner = make_scanner(emits_signals=True)
        recording_start = dt.datetime(2026, 5, 12, 10, tzinfo=dt.UTC)
        observation = _make_observation(scanner, session_started_at=recording_start if has_recording_start else None)

        with (
            patch(_EMIT_SIGNAL_PATCH, new_callable=AsyncMock, return_value=True) as mock_emit,
            patch(_LOAD_LLM_INPUTS_PATCH, **llm_inputs),
        ):
            assert _emitted_problem_types(self._inputs(observation)) == ["bug"]

        assert mock_emit.await_args is not None
        expected = recording_start + dt.timedelta(seconds=78) if has_recording_start else observation.created_at
        assert mock_emit.await_args.kwargs["observed_at"] == expected
        extra = mock_emit.await_args.kwargs["extra"]
        assert extra["problem_type"] == "bug"
        assert "recording_start_time" not in extra
        assert "distinct_id" not in extra

    def test_emits_one_signal_per_finding_with_unique_source_ids(self) -> None:
        scanner = make_scanner(emits_signals=True)
        observation = _make_observation(scanner)
        signals = [
            self._signal(url="/one"),
            self._signal(url="/declined", problem_type="crash"),
            self._signal(url="/two", problem_type="ux_friction"),
            self._signal(confidence=0.2, url="/low"),
        ]

        with (
            patch(_EMIT_SIGNAL_PATCH, new_callable=AsyncMock, side_effect=[True, False, True]) as mock_emit,
            patch(_LOAD_LLM_INPUTS_PATCH, return_value=None),
        ):
            # Two emitted; the 0.2-confidence finding is below the floor and skipped.
            assert _emitted_problem_types(self._inputs(observation, signals=signals)) == ["bug", "ux_friction"]

        calls = mock_emit.await_args_list
        assert [c.kwargs["source_id"] for c in calls] == [
            f"observation:{observation.id}:0",
            f"observation:{observation.id}:1",
            f"observation:{observation.id}:2",
        ]
        assert [c.kwargs["extra"]["url"] for c in calls] == ["/one", "/declined", "/two"]

    def test_each_scan_attempt_gets_its_own_idempotency_keys(self) -> None:
        # An abandoned attempt's findings would otherwise hold the keys and silently drop a retry's.
        scanner = make_scanner(emits_signals=True)
        observation = _make_observation(scanner)
        first, retry = observation.created_at, observation.created_at + dt.timedelta(minutes=1)

        with (
            patch(_EMIT_SIGNAL_PATCH, new_callable=AsyncMock) as mock_emit,
            patch(_LOAD_LLM_INPUTS_PATCH, return_value=None),
        ):
            _emitted_problem_types(self._inputs(observation, attempt_created_at=first))
            _emitted_problem_types(self._inputs(observation, attempt_created_at=first))
            _emitted_problem_types(self._inputs(observation, attempt_created_at=retry))

        keys = [c.kwargs["idempotency_key"] for c in mock_emit.await_args_list]
        assert keys[0] == keys[1]
        assert keys[2] != keys[0]

    @pytest.mark.parametrize("confidence", [0.0, 0.39])
    def test_skips_findings_below_the_confidence_floor(self, confidence: float) -> None:
        scanner = make_scanner(emits_signals=True)
        observation = _make_observation(scanner)

        with patch(_EMIT_SIGNAL_PATCH, new_callable=AsyncMock) as mock_emit:
            assert _emitted_problem_types(self._inputs(observation, confidence=confidence)) == []
        mock_emit.assert_not_awaited()

    def test_skips_when_the_snapshot_does_not_emit_signals(self) -> None:
        scanner = make_scanner(emits_signals=False)
        observation = _make_observation(scanner)

        with patch(_EMIT_SIGNAL_PATCH, new_callable=AsyncMock) as mock_emit:
            assert _emitted_problem_types(self._inputs(observation)) == []
        mock_emit.assert_not_awaited()

    def test_skips_when_the_observation_is_missing(self) -> None:
        scanner = make_scanner(emits_signals=True)
        observation = _make_observation(scanner)
        inputs = self._inputs(observation, observation_id=uuid.uuid4())

        with patch(_EMIT_SIGNAL_PATCH, new_callable=AsyncMock) as mock_emit:
            assert _emitted_problem_types(inputs) == []
        mock_emit.assert_not_awaited()

    @pytest.mark.parametrize(
        "error",
        [RuntimeError("signals down"), ValueError("description exceeds the token limit")],
        ids=["facade_down", "description_over_token_cap"],
    )
    def test_fails_soft_when_the_facade_raises(self, error: Exception) -> None:
        scanner = make_scanner(emits_signals=True)
        observation = _make_observation(scanner)

        with patch(_EMIT_SIGNAL_PATCH, new_callable=AsyncMock, side_effect=error) as mock_emit:
            assert _emitted_problem_types(self._inputs(observation)) == []
        mock_emit.assert_awaited_once()
