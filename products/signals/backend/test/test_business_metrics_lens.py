import importlib.util
from pathlib import Path

from parameterized import parameterized

LENS_PATH = Path(__file__).parents[2] / "skills" / "signals-scout-business-metrics" / "scripts" / "lens.py"
_spec = importlib.util.spec_from_file_location("business_metrics_lens", LENS_PATH)
assert _spec is not None and _spec.loader is not None
lens = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lens)

QUARTERS = ["2024-07-01", "2024-10-01", "2025-01-01", "2025-04-01", "2025-07-01", "2025-10-01", "2026-01-01"]
MONTHS = [f"2025-{month:02d}-01" for month in range(1, 13)] + ["2026-01-01"]


def _judge(grain: str, periods: list[str], values: list[float]) -> dict:
    return lens.handle({"mode": "judge", "grain": grain, "series": [list(row) for row in zip(periods, values)]})


@parameterized.expand(
    [
        ("fresh_step", [100, 104, 108, 112, 116, 120, 250], "move", None),
        ("level_shift_held_one_period", [100, 104, 108, 112, 116, 230, 240], "within", "2025-10-01"),
        ("level_shift_then_another_step", [100, 104, 108, 112, 116, 230, 400], "move", "2025-10-01"),
    ]
)
def test_quarterly_step_after_a_level_shift(_name, values, step_verdict, continuing_since):
    step = _judge("quarterly", QUARTERS, values)["step"]

    assert step["verdict"] == step_verdict
    assert step.get("continuing_since") == continuing_since


@parameterized.expand(
    [
        (
            "step_in_current_window",
            [100, 102, 104, 106, 108, 110, 112, 114, 116, 118, 240, 245, 250],
            "within",
            "2025-11-01",
        ),
        ("step_splits_base_then_holds", [100] * 8 + [150] * 5, "within", "2025-09-01"),
        ("step_splits_base_then_rise", [100] * 8 + [150] * 2 + [175] * 3, "move", "2025-09-01"),
        ("step_at_base_start_then_rise", [100] * 7 + [150] * 3 + [175] * 3, "move", None),
    ]
)
def test_monthly_drift_after_a_level_shift(_name, values, drift_verdict, continuing_since):
    drift = _judge("monthly", MONTHS, values)["drift"]

    assert drift["verdict"] == drift_verdict
    assert drift.get("continuing_since") == continuing_since
