from uuid import uuid4

from django.test import SimpleTestCase

from parameterized import parameterized

from products.data_catalog.backend.facade.contracts import ListedSuggestion, ProposedMetric
from products.data_catalog.backend.logic.metric_suggestion_entries import entries_by_name


def _suggestion(name: str, priority: float) -> ListedSuggestion:
    return ListedSuggestion(
        id=uuid4(),
        proposal=ProposedMetric(
            name=name,
            description="d",
            definition=f"select {priority}",
            measures=1,
            people=1,
            built=1,
            charts=[],
            other_charts=0,
            surfaces=[],
            agents=None,
            priority=priority,
        ),
    )


class TestEntriesByName(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "spellings_of_one_name_share_an_entry_also_from_rows_stored_before_camel_case",
                [("userSignups", 4.0), ("user_signups", 3.0), ("User  Signups", 2.0), (" USER SIGNUPS\n", 1.0)],
                [
                    (
                        "userSignups",
                        [("userSignups", 4.0), ("user_signups", 3.0), ("User  Signups", 2.0), (" USER SIGNUPS\n", 1.0)],
                    )
                ],
            ),
            (
                "an_entry_takes_the_place_of_its_best_variant_and_ranks_its_variants",
                [("trial_starts", 1.0), ("paid_revenue", 2.0), ("paid_revenue", 3.0), ("trial_starts", 4.0)],
                [
                    ("trial_starts", [("trial_starts", 4.0), ("trial_starts", 1.0)]),
                    ("paid_revenue", [("paid_revenue", 3.0), ("paid_revenue", 2.0)]),
                ],
            ),
        ]
    )
    def test_entries_by_name(
        self,
        _name: str,
        suggestions: list[tuple[str, float]],
        expected: list[tuple[str, list[tuple[str, float]]]],
    ) -> None:
        entries = entries_by_name(_suggestion(name, priority) for name, priority in suggestions)

        assert [
            (entry.name, [(variant.proposal.name, variant.proposal.priority) for variant in entry.variants])
            for entry in entries
        ] == expected
