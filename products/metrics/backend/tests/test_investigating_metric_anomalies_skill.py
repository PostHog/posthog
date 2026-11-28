from pathlib import Path

from products.metrics.backend.presentation.api import _MetricAnomalyReportSerializer

SKILL_PATH = Path(__file__).parents[2] / "skills" / "investigating-metric-anomalies" / "SKILL.md"


def skill_section(start: str, end: str) -> str:
    text = " ".join(SKILL_PATH.read_text().split())
    assert start in text, f"section start not found: {start!r}"
    return text.split(start, 1)[1].split(end, 1)[0]


def test_guide_has_a_fallback_when_onset_time_is_null() -> None:
    assert _MetricAnomalyReportSerializer().fields["onset_time"].allow_null

    characterize = skill_section("### 2. Characterize first", "### 3.")
    assert "When `onset_time` is null" in characterize
    assert "suspected window" in characterize
    assert "`series`" in characterize

    correlate = skill_section("### 4. Correlate across signals", "### 5.")
    assert "suspected window" in correlate

    conclude = skill_section("### 5. Conclude", "## Worked example")
    assert "onset is uncertain" in conclude
