import dataclasses
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from products.data_catalog.backend.facade.contracts import ProposedMetric, SuggestedMetric, UncoveredGroup
from products.data_catalog.backend.facade.enums import ShapeOutcome, UsageSnapshotStatus
from products.data_catalog.backend.logic import usage_suggested_metrics
from products.data_catalog.backend.logic.usage_snapshots import STORED_SAMPLE_SQL_CHARS, UsageReader
from products.data_catalog.backend.logic.usage_suggested_metrics import (
    build_suggested_metrics,
    visible_suggested_metrics,
    write_uncovered_sections,
)
from products.data_catalog.backend.models import UsageSnapshot

_EVENTS_SQL = "SELECT count() FROM events"
_CHARGES_SQL = "SELECT sum(amount) FROM stripe.charges"
_WINDOW_END = datetime(2026, 11, 29, tzinfo=UTC)


def _group(
    digest: str,
    *,
    outcome: ShapeOutcome = ShapeOutcome.UNCOVERED,
    matched: UUID | None = None,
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
        matched_metric_id=matched,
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


def _label(row: SuggestedMetric) -> str:
    return f"proposal-{row.name}" if row.is_proposal else row.key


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

        assert [(_label(row), row.is_proposal) for row in rows] == [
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

        assert [_label(row) for row in rows] == ["merged_a", "merged_b", "proposal-revenue"]

    def test_proposals_that_share_a_name_get_their_own_keys_and_measures(self) -> None:
        uncovered = [
            _group("a", complexity=3, draft_name="revenue", draft_definition=_EVENTS_SQL),
            _group("b", complexity=3, draft_name="revenue", draft_definition=_CHARGES_SQL),
        ]
        proposed = [
            _proposal("revenue", definition=_EVENTS_SQL, digests=["a"]),
            _proposal("revenue", definition=_CHARGES_SQL, digests=["b"]),
        ]

        with patch.object(usage_suggested_metrics, "STORED_SUGGESTED_METRICS", 1):
            rows = build_suggested_metrics(uncovered, proposed)

        [measure, proposal] = rows
        assert proposal.key == measure.proposal_key
        assert proposal.sql == _EVENTS_SQL
        assert len({row.key for row in build_suggested_metrics(uncovered, proposed)}) == 4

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
        rows = {_label(row): row for row in build_suggested_metrics(uncovered, proposed)}

        assert rows[key].tables == expected


_VISIBLE = UUID(int=1)
_HIDDEN = UUID(int=2)
_AMOUNT_SQL = "SELECT sum(amount) FROM events"


def _ranked_rows() -> list[SuggestedMetric]:
    return build_suggested_metrics(
        [
            _group("revenue_measure", priority=8, draft_name="revenue", draft_definition=_EVENTS_SQL),
            _group("slice_hidden", outcome=ShapeOutcome.SLICE, matched=_HIDDEN, priority=7),
            _group("slice_visible", outcome=ShapeOutcome.SLICE, matched=_VISIBLE, priority=6),
            _group("long", sample_sql=_EVENTS_SQL + " " * STORED_SAMPLE_SQL_CHARS, priority=5),
            _group(
                "billing_measure",
                sample_sql="SELECT sum(amount) FROM billing",
                draft_name="amount",
                draft_definition=_AMOUNT_SQL,
                priority=3,
            ),
            _group("amount_measure", draft_name="amount", draft_definition=_AMOUNT_SQL, priority=2),
        ],
        [
            _proposal("revenue", priority=10, digests=["revenue_measure"]),
            _proposal("amount", priority=4, definition=_AMOUNT_SQL, digests=["billing_measure", "amount_measure"]),
        ],
    )


class TestVisibleSuggestedMetrics(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_denied_table", frozenset(), 70, ["proposal-revenue", "slice_visible", "long", "proposal-amount"]),
            (
                "a_hidden_proposal_lets_its_readable_measure_show",
                frozenset({"billing"}),
                70,
                ["proposal-revenue", "slice_visible", "amount_measure"],
            ),
            ("up_to_the_rows_the_list_shows", frozenset(), 2, ["proposal-revenue", "slice_visible"]),
        ]
    )
    def test_reader_sees_the_ranked_rows_they_may_read(
        self, _name: str, denied_tables: frozenset[str], shown: int, expected: list[str]
    ) -> None:
        reader = UsageReader(
            visible_metric_ids=frozenset({_VISIBLE}), denied_tables=denied_tables, may_read_queries=True
        )

        with patch.object(usage_suggested_metrics, "SHOWN_SUGGESTED_METRICS", shown):
            rows = visible_suggested_metrics(_ranked_rows(), reader)

        assert [_label(row) for row in rows] == expected

    def test_a_proposal_past_the_stored_rows_still_hides_its_measures(self) -> None:
        uncovered = [
            _group("merged_a", complexity=3, draft_name="revenue", draft_definition=_EVENTS_SQL),
            _group("merged_b", complexity=3, draft_name="revenue", draft_definition=_EVENTS_SQL),
        ]
        with patch.object(usage_suggested_metrics, "STORED_SUGGESTED_METRICS", 1):
            stored = build_suggested_metrics(uncovered, [_proposal("revenue", digests=["merged_a", "merged_b"])])

        rows = visible_suggested_metrics(
            stored, UsageReader(visible_metric_ids=frozenset(), denied_tables=frozenset(), may_read_queries=True)
        )

        assert [_label(row) for row in rows] == ["proposal-revenue"]


class TestWriteSuggestedMetrics(BaseTest):
    def _snapshot(self, snapshot_status: UsageSnapshotStatus) -> UsageSnapshot:
        return UsageSnapshot.objects.for_team(self.team.id).create(
            team=self.team,
            status=snapshot_status.value,
            window_start=_WINDOW_END - timedelta(days=28),
            window_end=_WINDOW_END,
        )

    def test_stores_the_sections_and_the_list_on_the_scan_it_names(self) -> None:
        computing = self._snapshot(UsageSnapshotStatus.COMPUTING)
        finished = self._snapshot(UsageSnapshotStatus.DONE)
        matched = uuid4()
        group = dataclasses.replace(_group("a", outcome=ShapeOutcome.SLICE), matched_metric_id=matched)

        write_uncovered_sections(
            self.team.id,
            computing.id,
            uncovered=[group],
            proposed_metrics=[],
            suggested_metrics=build_suggested_metrics([group], []),
        )

        computing.refresh_from_db()
        finished.refresh_from_db()
        assert finished.suggested_metrics is None
        assert [section["fingerprint_digest"] for section in computing.payload["uncovered"]] == ["a"]
        assert [
            (row["key"], row["outcome"], row["matched_metric_id"], row["tables"])
            for row in computing.suggested_metrics or []
        ] == [("a", "slice", str(matched), ["events"])]
