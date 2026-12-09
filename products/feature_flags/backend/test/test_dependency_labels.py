from typing import Any

from parameterized import parameterized

from products.feature_flags.backend.dependency_labels import without_flag_dependency_labels

FLAG_PROPERTY: dict[str, Any] = {"key": "7", "type": "flag", "value": True, "operator": "flag_evaluates_to"}
COHORT_PROPERTY: dict[str, Any] = {"key": "id", "type": "cohort", "value": 42}
PAYLOAD_SHAPED_LIKE_DEPENDENCY: dict[str, Any] = {"type": "flag", "label": "Germany", "code": "de"}


def _v2_document(properties: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "version": 2,
        "return_type": "boolean",
        "default_value": False,
        "rules": [
            {
                "id": "11111111-1111-4111-8111-111111111111",
                "rule_type": "targeted_release",
                "targeting": {"properties": properties},
                "value": True,
            }
        ],
    }


class TestWithoutFlagDependencyLabels:
    @parameterized.expand(
        [
            (
                "v1_groups",
                {"groups": [{"properties": [{**FLAG_PROPERTY, "label": "upstream"}, COHORT_PROPERTY]}]},
                {"groups": [{"properties": [FLAG_PROPERTY, COHORT_PROPERTY]}]},
            ),
            (
                "v2_rule_targeting",
                _v2_document([{**FLAG_PROPERTY, "label": "upstream"}]),
                _v2_document([FLAG_PROPERTY]),
            ),
            (
                "v1_super_groups",
                {"super_groups": [{"properties": [{**FLAG_PROPERTY, "label": "upstream"}]}]},
                {"super_groups": [{"properties": [FLAG_PROPERTY]}]},
            ),
            (
                "label_of_another_property_type_stays",
                {"groups": [{"properties": [{**COHORT_PROPERTY, "label": "kept"}]}]},
                {"groups": [{"properties": [{**COHORT_PROPERTY, "label": "kept"}]}]},
            ),
        ]
    )
    def test_drops_only_flag_dependency_labels(self, _name: str, filters: dict, expected: dict) -> None:
        assert without_flag_dependency_labels(filters) == expected

    @parameterized.expand(
        [
            ("v1_payload", {"groups": [], "payloads": {"true": PAYLOAD_SHAPED_LIKE_DEPENDENCY}}),
            ("unsupported_version", {"version": 3, "groups": [{"properties": [PAYLOAD_SHAPED_LIKE_DEPENDENCY]}]}),
            (
                "v1_field_named_like_v2_rules",
                {"groups": [], "rules": [{"targeting": {"properties": [PAYLOAD_SHAPED_LIKE_DEPENDENCY]}}]},
            ),
            (
                "v2_field_named_like_v1_groups",
                {**_v2_document([]), "groups": [{"properties": [PAYLOAD_SHAPED_LIKE_DEPENDENCY]}]},
            ),
            (
                "v2_values",
                {
                    **_v2_document([]),
                    "return_type": "object",
                    "default_value": PAYLOAD_SHAPED_LIKE_DEPENDENCY,
                    "rules": [
                        {
                            **_v2_document([])["rules"][0],
                            "value": PAYLOAD_SHAPED_LIKE_DEPENDENCY,
                            "metadata": PAYLOAD_SHAPED_LIKE_DEPENDENCY,
                        }
                    ],
                },
            ),
        ]
    )
    def test_keeps_customer_values_shaped_like_a_dependency(self, _name: str, filters: dict) -> None:
        assert without_flag_dependency_labels(filters) == filters
