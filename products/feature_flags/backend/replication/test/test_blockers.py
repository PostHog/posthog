from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.feature_flags.backend.replication.blockers import (
    COHORT_BLOCKER,
    CONFIG_VERSION_BLOCKER,
    EARLY_ACCESS_BLOCKER,
    EXPERIMENT_BLOCKER,
    FLAG_DEPENDENCY_BLOCKER,
    GROUP_BLOCKER,
    HOLDOUT_BLOCKER,
    replication_blockers,
)


def _group(*properties: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"properties": list(properties), "rollout_percentage": 50, **extra}


EMAIL = {"key": "email", "type": "person", "value": "a@example.com", "operator": "exact"}


class TestReplicationBlockers(SimpleTestCase):
    @parameterized.expand(
        [
            ("person properties and variants", {"groups": [_group(EMAIL)], "multivariate": None}, False, []),
            (
                "cohort property",
                {"groups": [_group({"key": "id", "type": "cohort", "value": 3})]},
                False,
                [COHORT_BLOCKER],
            ),
            ("frozen exposure cohort", {"groups": [_group(EMAIL, exposure_frozen_cohort=9)]}, False, [COHORT_BLOCKER]),
            (
                "flag dependency",
                {"groups": [_group({"key": "12", "type": "flag", "value": True})]},
                False,
                [FLAG_DEPENDENCY_BLOCKER],
            ),
            (
                "group property",
                {"groups": [_group({"key": "plan", "type": "group", "value": "pro", "group_type_index": 0})]},
                False,
                [GROUP_BLOCKER],
            ),
            (
                "group aggregation on the flag",
                {"groups": [_group()], "aggregation_group_type_index": 0},
                False,
                [GROUP_BLOCKER],
            ),
            (
                "group aggregation on a condition",
                {"groups": [_group(aggregation_group_type_index=1)]},
                False,
                [GROUP_BLOCKER],
            ),
            ("holdout", {"groups": [], "holdout": {"id": 4, "exclusion_percentage": 10}}, False, [HOLDOUT_BLOCKER]),
            ("early access", {"groups": [], "feature_enrollment": True}, False, [EARLY_ACCESS_BLOCKER]),
            ("experiment", {"groups": []}, True, [EXPERIMENT_BLOCKER]),
            ("config version 2", {"version": 2, "rules": []}, False, [CONFIG_VERSION_BLOCKER]),
            (
                "several at once",
                {"groups": [_group({"key": "id", "type": "cohort", "value": 3})], "feature_enrollment": True},
                True,
                [COHORT_BLOCKER, EARLY_ACCESS_BLOCKER, EXPERIMENT_BLOCKER],
            ),
        ]
    )
    def test_blockers(self, _name: str, filters: dict[str, Any], used_by_experiment: bool, expected: list[str]) -> None:
        assert replication_blockers(filters, used_by_experiment=used_by_experiment) == expected
