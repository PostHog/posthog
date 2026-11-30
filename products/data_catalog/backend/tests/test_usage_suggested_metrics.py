import dataclasses
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from products.data_catalog.backend.facade.contracts import ProposedMetric, UncoveredGroup
from products.data_catalog.backend.facade.enums import ShapeOutcome, UsageSnapshotStatus
from products.data_catalog.backend.logic import usage_suggested_metrics
from products.data_catalog.backend.logic.usage_snapshots import STORED_SAMPLE_SQL_CHARS
from products.data_catalog.backend.logic.usage_suggested_metrics import build_suggested_metrics, write_suggested_metrics
from products.data_catalog.backend.models import UsageSnapshot

_EVENTS_SQL = "SELECT count() FROM events"
_CHARGES_SQL = "SELECT sum(amount) FROM stripe.charges"
_WINDOW_END = datetime(2026, 11, 29, tzinfo=UTC)


def _group(
    digest: str,
    *,
    outcome: ShapeOutcome = ShapeOutcome.UNCOVERED,
    priority: float = 1.0,
    complexity: int = 1,
    sample_sql: str = _EVENTS_SQL,
    draft_name: str | None = None,
    draft_definition: str | None = None,
) -> UncoveredGroup:
    return UncoveredGroup(
        fingerprint_digest=digest,
        measure=digest,
        outcome=outcome,
        matched_metric_id=None,
        distinct_people=2,
        built=2,
        sample_sql=sample_sql,
        draft_name=draft_name,
        draft_description=None,
        draft_definition=draft_definition,
        complexity=complexity,
        priority=priority,
    )


def _proposal(
    name: str, *, priority: float = 1.0, definition: str = _EVENTS_SQL, digests: list[str] | None = None
) -> ProposedMetric:
    return ProposedMetric(
        name=name,
        description="d",
        definition=definition,
        measures=len(digests or []),
        people=2,
        built=2,
        charts=[],
        other_charts=0,
        surfaces=[],
        agents=None,
        complexity=1,
        priority=priority,
        fingerprint_digests=digests or [],
    )


class TestBuildSuggestedMetrics(SimpleTestCase):
    def test_ranks_proposals_and_measures_together_without_covered_measures_up_to_the_stored_rows(self) -> None:
        uncovered = [
            _group("covered", outcome=ShapeOutcome.COVERED, priority=9),
            _group("uncovered", priority=7),
            _group("merged", priority=3, draft_name="revenue", draft_definition=_EVENTS_SQL),
            _group("slice", outcome=ShapeOutcome.SLICE, priority=1, complexity=3),
            _group("slice_simple", outcome=ShapeOutcome.SLICE, priority=1, complexity=1),
        ]
        proposed = [_proposal("revenue", priority=5, digests=["merged"])]

        with patch.object(usage_suggested_metrics, "STORED_SUGGESTED_METRICS", 4):
            rows = build_suggested_metrics(uncovered, proposed)

        assert [(row.key, row.is_proposal) for row in rows] == [
            ("uncovered", False),
            ("proposal-revenue", True),
            ("merged", False),
            ("slice", False),
        ]

    def test_stores_the_proposal_of_a_stored_measure_even_past_the_cut(self) -> None:
        uncovered = [
            _group("merged_a", complexity=3, draft_name="revenue", draft_definition=_EVENTS_SQL),
            _group("merged_b", complexity=3, draft_name="revenue", draft_definition=_EVENTS_SQL),
            _group("other", complexity=1),
        ]
        proposed = [_proposal("revenue", digests=["merged_a", "merged_b"])]

        with patch.object(usage_suggested_metrics, "STORED_SUGGESTED_METRICS", 2):
            rows = build_suggested_metrics(uncovered, proposed)

        assert [row.key for row in rows] == ["merged_a", "merged_b", "proposal-revenue"]

    @parameterized.expand(
        [
            (
                "measure_reads_its_sample_and_its_draft",
                [_group("a", sample_sql=_EVENTS_SQL, draft_definition=_CHARGES_SQL)],
                [],
                "a",
                ["events", "stripe.charges"],
            ),
            (
                "long_sample_may_be_cut",
                [_group("a", sample_sql=_EVENTS_SQL + " " * STORED_SAMPLE_SQL_CHARS)],
                [],
                "a",
                None,
            ),
            ("sample_that_does_not_parse", [_group("a", sample_sql="SELEC nothing FROM")], [], "a", None),
            (
                "proposal_reads_its_measures_too",
                [_group("a", sample_sql=_CHARGES_SQL, draft_name="revenue")],
                [_proposal("revenue", definition=_EVENTS_SQL, digests=["a"])],
                "proposal-revenue",
                ["events", "stripe.charges"],
            ),
            (
                "proposal_with_a_measure_that_does_not_parse",
                [_group("a", sample_sql="SELEC nothing FROM", draft_name="revenue")],
                [_proposal("revenue", digests=["a"])],
                "proposal-revenue",
                None,
            ),
            ("proposal_without_its_measures", [], [_proposal("revenue", digests=["a"])], "proposal-revenue", None),
            ("proposal_from_a_scan_without_digests", [], [_proposal("revenue")], "proposal-revenue", None),
        ]
    )
    def test_each_row_stores_the_tables_a_read_checks(
        self,
        _name: str,
        uncovered: list[UncoveredGroup],
        proposed: list[ProposedMetric],
        key: str,
        expected: list[str] | None,
    ) -> None:
        rows = {row.key: row for row in build_suggested_metrics(uncovered, proposed)}

        assert rows[key].tables == expected


class TestWriteSuggestedMetrics(BaseTest):
    def _snapshot(self, snapshot_status: UsageSnapshotStatus) -> UsageSnapshot:
        return UsageSnapshot.objects.for_team(self.team.id).create(
            team=self.team,
            status=snapshot_status.value,
            window_start=_WINDOW_END - timedelta(days=28),
            window_end=_WINDOW_END,
        )

    def test_stores_the_rows_as_json_on_the_scan_it_names(self) -> None:
        computing = self._snapshot(UsageSnapshotStatus.COMPUTING)
        finished = self._snapshot(UsageSnapshotStatus.DONE)
        matched = uuid4()
        group = dataclasses.replace(_group("a", outcome=ShapeOutcome.SLICE), matched_metric_id=matched)

        write_suggested_metrics(self.team.id, computing.id, build_suggested_metrics([group], []))

        computing.refresh_from_db()
        finished.refresh_from_db()
        assert finished.suggested_metrics is None
        assert [
            (row["key"], row["outcome"], row["matched_metric_id"], row["tables"])
            for row in computing.suggested_metrics or []
        ] == [("a", "slice", str(matched), ["events"])]
