from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.integrations.shadow import metrics
from posthog.integrations.shadow.outcomes import ShadowOutcome

READS = "integrations_shadow_read_total"
DURATION_COUNT = "integrations_shadow_read_duration_seconds_count"


def _sample(kind: str, outcome: str) -> float:
    return REGISTRY.get_sample_value(READS, {"kind": kind, "outcome": outcome}) or 0.0


class TestShadowMetrics(SimpleTestCase):
    @parameterized.expand([(outcome.value, outcome) for outcome in ShadowOutcome] + [("plain_string", "match")])
    def test_counts_a_known_outcome(self, _name: str, outcome: ShadowOutcome | str) -> None:
        before = _sample("salesforce", str(outcome))

        metrics.count("salesforce", outcome)

        self.assertEqual(_sample("salesforce", str(outcome)) - before, 1)

    @parameterized.expand([("unknown", "kinda_matches"), ("wrong_case", "MATCH"), ("empty", "")])
    def test_an_unknown_outcome_raises_in_tests(self, _name: str, outcome: str) -> None:
        before = _sample("salesforce", ShadowOutcome.ERROR)

        with self.assertRaises(ValueError):
            metrics.count("salesforce", outcome)

        self.assertEqual(_sample("salesforce", ShadowOutcome.ERROR), before)
        self.assertIsNone(REGISTRY.get_sample_value(READS, {"kind": "salesforce", "outcome": outcome}))

    @override_settings(TEST=False)
    def test_an_unknown_outcome_counts_as_error_outside_tests(self) -> None:
        before = _sample("salesforce", ShadowOutcome.ERROR)

        metrics.count("salesforce", "kinda_matches")

        self.assertEqual(_sample("salesforce", ShadowOutcome.ERROR) - before, 1)
        self.assertIsNone(REGISTRY.get_sample_value(READS, {"kind": "salesforce", "outcome": "kinda_matches"}))

    def test_measure_duration_observes_also_when_the_read_raises(self) -> None:
        before = REGISTRY.get_sample_value(DURATION_COUNT) or 0.0

        with metrics.measure_duration():
            pass
        with self.assertRaises(RuntimeError), metrics.measure_duration():
            raise RuntimeError()

        self.assertEqual((REGISTRY.get_sample_value(DURATION_COUNT) or 0.0) - before, 2)
