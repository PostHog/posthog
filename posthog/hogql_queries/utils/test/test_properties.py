from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql_queries.utils.properties import has_negated_cohort_property


class TestHasNegatedCohortProperty(SimpleTestCase):
    @parameterized.expand(
        [
            ("not_in_cohort", [{"type": "cohort", "key": "id", "value": 1, "operator": "not_in"}], True),
            ("in_cohort", [{"type": "cohort", "key": "id", "value": 1, "operator": "in"}], False),
            ("precalculated_not_in", [{"type": "precalculated-cohort", "value": 1, "operator": "not_in"}], True),
            (
                "negated_static_cohort_in_nested_group",
                {"type": "AND", "values": [{"type": "OR", "values": [{"type": "static-cohort", "negation": True}]}]},
                True,
            ),
            (
                "inside_series_of_a_query",
                {"series": [{"kind": "EventsNode", "properties": [{"type": "cohort", "operator": "not_in"}]}]},
                True,
            ),
            ("person_not_in", [{"type": "person", "key": "email", "value": ["a"], "operator": "not_in"}], False),
            ("hogql_not_in_cohort", [{"type": "hogql", "key": "person_id NOT IN COHORT 5"}], True),
            ("hogql_not_in_cohort_by_name", [{"type": "hogql", "key": "1 = 1 and person_id not in cohort 'x'"}], True),
            ("hogql_in_cohort", [{"type": "hogql", "key": "person_id IN COHORT 5"}], False),
            ("hogql_invalid", [{"type": "hogql", "key": "((("}], False),
            ("none", None, False),
            ("empty", [], False),
        ]
    )
    def test_has_negated_cohort_property(self, _name: str, value: object, expected: bool) -> None:
        assert has_negated_cohort_property(value) is expected
