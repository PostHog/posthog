import pytest

from products.replay_vision.backend.core.scanners.base import ChipSegment, Segment, TextSegment
from products.replay_vision.backend.core.scanners.monitor import MonitorOutput, MonitorScanner
from products.replay_vision.backend.core.scanners.summarizer import SummarizerOutput, SummarizerScanner
from products.replay_vision.backend.temporal.activities.call_scanner_provider.scan_result import (
    _extract_segments,
    _resolve_citations,
)
from products.replay_vision.backend.temporal.video_clock import VideoClock

_DURATION_MS = 600_000  # 10-minute recording for the citation tests

_IDENTITY_CLOCK = VideoClock(spans=())


def _monitor_scanner() -> MonitorScanner:
    return MonitorScanner(prompt="p")


def _summarizer_scanner() -> SummarizerScanner:
    return SummarizerScanner(prompt="p")


class TestExtractSegments:
    @pytest.mark.parametrize(
        "text,expected_plain,expected_segments",
        [
            pytest.param(
                "Foo (t 12) bar",
                "Foo bar",
                [TextSegment(value="Foo"), ChipSegment(timestamp_ms=12_000), TextSegment(value=" bar")],
                id="inline",
            ),
            pytest.param(
                "A (t 1) then B (t 5) then C.",
                "A then B then C.",
                [
                    TextSegment(value="A"),
                    ChipSegment(timestamp_ms=1_000),
                    TextSegment(value=" then B"),
                    ChipSegment(timestamp_ms=5_000),
                    TextSegment(value=" then C."),
                ],
                id="multiple",
            ),
            pytest.param(
                "X (t 50) Y (t 99999) Z.",
                "X Y Z.",
                [
                    TextSegment(value="X"),
                    ChipSegment(timestamp_ms=50_000),
                    TextSegment(value=" Y"),
                    TextSegment(value=" Z."),
                ],
                id="out_of_range_dropped",
            ),
            pytest.param(
                "(t 0) was the cause.",
                " was the cause.",
                [ChipSegment(timestamp_ms=0), TextSegment(value=" was the cause.")],
                id="citation_at_start",
            ),
            pytest.param(
                "It ended (t 30)",
                "It ended",
                [TextSegment(value="It ended"), ChipSegment(timestamp_ms=30_000)],
                id="citation_at_end",
            ),
            pytest.param(
                "Nothing to strip.",
                "Nothing to strip.",
                [TextSegment(value="Nothing to strip.")],
                id="no_citations",
            ),
            pytest.param(
                "Filtered repeatedly (t 12, 34, 56), then sorted.",
                "Filtered repeatedly, then sorted.",
                [
                    TextSegment(value="Filtered repeatedly"),
                    ChipSegment(timestamp_ms=12_000),
                    ChipSegment(timestamp_ms=34_000),
                    ChipSegment(timestamp_ms=56_000),
                    TextSegment(value=", then sorted."),
                ],
                id="comma_joined",
            ),
            pytest.param(
                "Clicked (t 39, t 57) twice.",
                "Clicked twice.",
                [
                    TextSegment(value="Clicked"),
                    ChipSegment(timestamp_ms=39_000),
                    ChipSegment(timestamp_ms=57_000),
                    TextSegment(value=" twice."),
                ],
                id="comma_joined_repeated_t",
            ),
            pytest.param(
                "Opened (t 50, 99999) later.",
                "Opened later.",
                [
                    TextSegment(value="Opened"),
                    ChipSegment(timestamp_ms=50_000),
                    TextSegment(value=" later."),
                ],
                id="comma_joined_out_of_range_dropped",
            ),
        ],
    )
    def test_extract_segments(self, text: str, expected_plain: str, expected_segments: list[Segment]) -> None:
        plain, segments = _extract_segments(text, _DURATION_MS, _IDENTITY_CLOCK)
        assert plain == expected_plain
        assert segments == expected_segments


class TestResolveCitations:
    def test_populates_field_and_segments(self) -> None:
        finalized = MonitorOutput(verdict="yes", reasoning="User retried (t 12) twice.", confidence=0.9)
        resolved = _resolve_citations(finalized, _monitor_scanner(), _DURATION_MS, _IDENTITY_CLOCK)
        assert isinstance(resolved, MonitorOutput)
        assert resolved.reasoning == "User retried twice."
        assert resolved.reasoning_segments == [
            TextSegment(value="User retried"),
            ChipSegment(timestamp_ms=12_000),
            TextSegment(value=" twice."),
        ]

    def test_summarizer_uses_summary_field(self) -> None:
        finalized = SummarizerOutput(title="t", summary="They tried X (t 7).", confidence=0.9)
        resolved = _resolve_citations(finalized, _summarizer_scanner(), _DURATION_MS, _IDENTITY_CLOCK)
        assert isinstance(resolved, SummarizerOutput)
        assert resolved.summary == "They tried X."
        assert any(isinstance(s, ChipSegment) and s.timestamp_ms == 7_000 for s in resolved.summary_segments)
