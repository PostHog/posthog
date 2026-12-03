from datetime import UTC, datetime

from parameterized import parameterized

from products.signals.evals.world_catalog import WORLDS
from products.signals.evals.world_synthesizer import MetricUnit, MetricWindow, WorldSpec, synthesize_world

ANCHOR = datetime(2026, 6, 3, tzinfo=UTC)


def _shift(window: MetricWindow, unit: MetricUnit) -> float:
    change = abs(window.current - window.baseline)
    return change if unit == "share" else change / window.baseline


@parameterized.expand([(spec.name, spec) for spec in WORLDS])
def test_only_the_planted_segment_moves(_name: str, spec: WorldSpec) -> None:
    key = synthesize_world(spec, ANCHOR).key
    planted_floor, noise_ceiling = (0.15, 0.12) if key.unit == "share" else (0.25, 0.15)

    assert _shift(key.control, key.unit) < noise_ceiling
    if spec.quiet:
        assert _shift(key.affected, key.unit) < noise_ceiling
    else:
        assert _shift(key.affected, key.unit) >= planted_floor


def test_a_world_is_reproducible_from_its_spec() -> None:
    assert synthesize_world(WORLDS[0], ANCHOR) == synthesize_world(WORLDS[0], ANCHOR)
