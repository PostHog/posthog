from datetime import timedelta
from typing import Any

from django.utils import timezone

from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType
from products.replay_vision.backend.tests.helpers import _VisionAPITestCase, create_experiment, snapshot_for


class TestScannerBreakdown(_VisionAPITestCase):
    """The breakdown, over each answer format a scoped scanner can have."""

    def setUp(self) -> None:
        super().setUp()
        self.experiment = create_experiment(self.team, "checkout-flag", launched=True, variants=["control", "test"])
        self._minutes_ago = 100

    def _scoped_scanner(self, scanner_type: str, config: dict[str, Any]) -> ReplayScanner:
        return self._create_scanner(
            name=f"{scanner_type}-scanner",
            scanner_type=scanner_type,
            scanner_config=config,
            scope={"kind": "experiment", "experiment_id": self.experiment.id, "variants": ["control", "test"]},
        )

    def _observation(
        self,
        scanner: ReplayScanner,
        model_output: dict[str, Any],
        *,
        group_key: str | None = None,
        legacy_variant: Any = None,
        distinct_id: str = "person-a",
        status: str = ObservationStatus.SUCCEEDED,
    ) -> ReplayObservation:
        result: dict[str, Any] = {"model_output": model_output}
        if legacy_variant is not None:
            result["experiment_variant"] = legacy_variant
        self._minutes_ago -= 1
        return ReplayObservation.objects.create(
            scanner=scanner,
            team=self.team,
            session_id=f"sess-{self._minutes_ago}",
            distinct_id=distinct_id,
            status=status,
            # A row that has not finished carries no completion time, which the model enforces.
            completed_at=(
                timezone.now() - timedelta(minutes=self._minutes_ago) if status == ObservationStatus.SUCCEEDED else None
            ),
            scanner_snapshot=snapshot_for(scanner),
            scanner_result=result if status == ObservationStatus.SUCCEEDED else {},
            group_key=group_key,
            triggered_by=ObservationTrigger.SCHEDULE,
        )

    def _breakdown(self, scanner: ReplayScanner) -> dict[str, Any]:
        response = self.client.get(f"{self.scanners_url}{scanner.id}/breakdown/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_a_scanner_with_no_scope_has_no_breakdown(self) -> None:
        scanner = self._create_scanner(scanner_type=ScannerType.MONITOR, scanner_config={"prompt": "p"})
        response = self.client.get(f"{self.scanners_url}{scanner.id}/breakdown/")
        self.assertEqual(response.status_code, 400, response.content)

    def test_a_label_the_scope_watches_shows_before_it_has_an_observation(self) -> None:
        scanner = self._scoped_scanner(ScannerType.MONITOR, {"prompt": "p"})
        self._observation(scanner, {"verdict": "yes"}, group_key="control")

        body = self._breakdown(scanner)

        # In the scope's order, so a variant nobody has been scanned for yet is still visibly watched.
        self.assertEqual([row["key"] for row in body["breakdowns"]], ["control", "test"])
        self.assertEqual(body["breakdowns"][1]["observations"], 0)

    def test_the_readout_reads_a_row_the_backfill_has_not_reached(self) -> None:
        """`group_key` is null until the backfill runs, so the label is read from the result."""
        scanner = self._scoped_scanner(ScannerType.MONITOR, {"prompt": "p"})
        self._observation(scanner, {"verdict": "yes"}, group_key=None, legacy_variant="control")

        body = self._breakdown(scanner)

        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        self.assertEqual(control["observations"], 1)
        self.assertEqual(body["unattributed_count"], 0)

    def test_a_session_the_scope_could_not_label_is_counted_apart(self) -> None:
        scanner = self._scoped_scanner(ScannerType.MONITOR, {"prompt": "p"})
        self._observation(scanner, {"verdict": "yes"}, group_key="control")
        self._observation(scanner, {"verdict": "no"}, group_key=None)

        body = self._breakdown(scanner)

        self.assertEqual(body["unattributed_count"], 1)
        self.assertEqual(body["window"]["total_observations"], 2)
        # Counted in the window and apart, never under a label, so the shares stay honest.
        self.assertEqual(sum(row["observations"] for row in body["breakdowns"]), 1)

    def test_a_monitor_reports_its_verdict_mix_per_label(self) -> None:
        scanner = self._scoped_scanner(ScannerType.MONITOR, {"prompt": "p"})
        self._observation(scanner, {"verdict": "yes"}, group_key="control", distinct_id="a")
        self._observation(scanner, {"verdict": "yes"}, group_key="control", distinct_id="b")
        self._observation(scanner, {"verdict": "no"}, group_key="control", distinct_id="c")
        self._observation(scanner, {"verdict": "inconclusive"}, group_key="test", distinct_id="d")

        body = self._breakdown(scanner)

        self.assertEqual(body["output_kind"], ScannerType.MONITOR)
        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        self.assertEqual(control["mix"], {"kind": "monitor", "yes": 2, "no": 1, "inconclusive": 0, "other": 0})
        self.assertEqual(control["distinct_people"], 3)
        test = next(row for row in body["breakdowns"] if row["key"] == "test")
        self.assertEqual(test["mix"], {"kind": "monitor", "yes": 0, "no": 0, "inconclusive": 1, "other": 0})

    def test_a_verdict_outside_the_three_is_counted_rather_than_dropped(self) -> None:
        """The parts have to reconcile with the count beside them, or an arm under-reports in silence."""
        scanner = self._scoped_scanner(ScannerType.MONITOR, {"prompt": "p"})
        self._observation(scanner, {"verdict": "yes"}, group_key="control")
        # Not reachable through today's writers, which validate against the three. A widened verdict
        # list, or a row written before they were enumerated, reaches it.
        self._observation(scanner, {"verdict": "maybe"}, group_key="control")

        body = self._breakdown(scanner)

        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        mix = control["mix"]
        self.assertEqual(mix["other"], 1)
        self.assertEqual(mix["yes"] + mix["no"] + mix["inconclusive"] + mix["other"], control["observations"])

    def test_a_classifier_reports_its_tag_shares_per_label(self) -> None:
        scanner = self._scoped_scanner(
            ScannerType.CLASSIFIER, {"prompt": "p", "tags": ["price", "shipping"], "multi_label": True}
        )
        self._observation(scanner, {"tags": ["price", "shipping"]}, group_key="control")
        self._observation(scanner, {"tags": ["price"]}, group_key="control")
        self._observation(scanner, {"tags": ["shipping"]}, group_key="test")

        body = self._breakdown(scanner)

        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        self.assertEqual(control["mix"]["kind"], "classifier")
        # The denominator is answers, not tags: one answer carried both, so the shares exceed it.
        self.assertEqual(control["mix"]["observations"], 2)
        self.assertEqual(
            control["mix"]["tags"], [{"tag": "price", "observations": 2}, {"tag": "shipping", "observations": 1}]
        )

    def test_a_classifier_counts_a_freeform_tag_beside_a_configured_one(self) -> None:
        scanner = self._scoped_scanner(
            ScannerType.CLASSIFIER, {"prompt": "p", "tags": ["price"], "allow_freeform_tags": True}
        )
        self._observation(scanner, {"tags": ["price"], "tags_freeform": ["slow_page"]}, group_key="control")

        body = self._breakdown(scanner)

        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        self.assertEqual(
            sorted(share["tag"] for share in control["mix"]["tags"]),
            ["price", "slow_page"],
        )

    def test_a_scorer_reports_its_score_spread_per_label(self) -> None:
        scanner = self._scoped_scanner(ScannerType.SCORER, {"prompt": "p", "scale": {"min": 1, "max": 5}})
        self._observation(scanner, {"score": 2}, group_key="control")
        self._observation(scanner, {"score": 4}, group_key="control")
        self._observation(scanner, {"score": 5}, group_key="test")

        body = self._breakdown(scanner)

        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        self.assertEqual(control["mix"], {"kind": "scorer", "mean": 3.0, "minimum": 2.0, "maximum": 4.0})

    def test_a_summarizer_has_a_breakdown_but_no_aggregate(self) -> None:
        """Prose is compared by the scanner's scout, so there is no number to report here."""
        scanner = self._scoped_scanner(ScannerType.SUMMARIZER, {"prompt": "p", "length": "medium"})
        self._observation(scanner, {"title": "t", "summary": "s"}, group_key="control")

        body = self._breakdown(scanner)

        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        self.assertEqual(control["observations"], 1)
        self.assertIsNone(control["mix"])

    def test_an_unfinished_observation_is_left_out(self) -> None:
        scanner = self._scoped_scanner(ScannerType.MONITOR, {"prompt": "p"})
        self._observation(scanner, {"verdict": "yes"}, group_key="control")
        self._observation(scanner, {}, group_key="control", status=ObservationStatus.RUNNING)

        body = self._breakdown(scanner)

        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        self.assertEqual(control["observations"], 1)
        self.assertEqual(body["window"]["total_observations"], 1)

    def test_observations_scanned_for_another_experiment_are_left_out(self) -> None:
        """A scanner keeps its observations when it moves, and two experiments can both have a control."""
        scanner = self._scoped_scanner(ScannerType.MONITOR, {"prompt": "p"})
        self._observation(scanner, {"verdict": "yes"}, group_key="control")
        other = create_experiment(self.team, "other-flag", launched=True, variants=["control"])
        scanned_for_other = self._observation(scanner, {"verdict": "no"}, group_key="control")
        scanned_for_other.scanner_snapshot = {
            **scanned_for_other.scanner_snapshot,
            "scope": {"kind": "experiment", "experiment_id": other.id, "variants": ["control"]},
        }
        scanned_for_other.save(update_fields=["scanner_snapshot"])

        body = self._breakdown(scanner)

        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        self.assertEqual(control["observations"], 1)
        self.assertEqual(control["mix"], {"kind": "monitor", "yes": 1, "no": 0, "inconclusive": 0, "other": 0})

    def test_a_tag_an_answer_repeats_counts_once(self) -> None:
        scanner = self._scoped_scanner(ScannerType.CLASSIFIER, {"prompt": "p", "tags": ["price"]})
        self._observation(scanner, {"tags": ["price", "price"]}, group_key="control")

        body = self._breakdown(scanner)

        control = next(row for row in body["breakdowns"] if row["key"] == "control")
        # One answer carried it, so its share cannot exceed the answers counted.
        self.assertEqual(control["mix"]["tags"], [{"tag": "price", "observations": 1}])
        self.assertEqual(control["mix"]["observations"], 1)

    def test_a_label_no_longer_watched_still_reports_what_it_found(self) -> None:
        scanner = self._scoped_scanner(ScannerType.MONITOR, {"prompt": "p"})
        self._observation(scanner, {"verdict": "yes"}, group_key="retired_arm")

        body = self._breakdown(scanner)

        # After the watched ones, because its answers are still part of what the scanner found.
        self.assertEqual([row["key"] for row in body["breakdowns"]], ["control", "test", "retired_arm"])
