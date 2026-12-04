from typing import Any

from posthog.test.base import APIBaseTest

from parameterized import parameterized

from common.hogvm.python.operation import HOGQL_BYTECODE_VERSION


class TestCohortBytecodeScenarios(APIBaseTest):
    def _create_and_fetch(self, name: str, filters: dict[str, Any]):
        from products.cohorts.backend.models.cohort import Cohort

        resp = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": name, "filters": filters},
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        cohort = Cohort.objects.get(id=resp.json()["id"])
        return cohort

    def _patch_and_fetch(self, cohort_id: int, filters: dict[str, Any]):
        from products.cohorts.backend.models.cohort import Cohort

        resp = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}/",
            {"filters": filters},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        cohort = Cohort.objects.get(id=cohort_id)
        return cohort

    def test_and_filter_realtime(self):
        # 1. AND filter that should be realtime
        filters = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "AND",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event_multiple",
                                "negation": False,
                                "operator": "gte",
                                "event_type": "events",
                                "operator_value": 5,
                                "explicit_datetime": "-30d",
                            },
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "negation": False,
                                "event_type": "events",
                                "explicit_datetime": "-30d",
                            },
                            {"key": "$browser", "type": "person", "negation": False, "operator": "is_set"},
                        ],
                    }
                ],
            }
        }

        cohort = self._create_and_fetch("AND realtime", filters)
        self.assertEqual(cohort.cohort_type, "realtime")
        and_group = cohort.filters["properties"]["values"][0]["values"]
        # behavioral[0]
        self.assertEqual(and_group[0]["type"], "behavioral")
        self.assertEqual(
            and_group[0]["bytecode"], ["_H", HOGQL_BYTECODE_VERSION, 32, "$pageview", 32, "event", 1, 1, 11]
        )
        self.assertEqual(and_group[0]["conditionHash"], "f9c616030a87e68f")
        # behavioral[1]
        self.assertEqual(and_group[1]["type"], "behavioral")
        self.assertEqual(
            and_group[1]["bytecode"], ["_H", HOGQL_BYTECODE_VERSION, 32, "$pageview", 32, "event", 1, 1, 11]
        )
        self.assertEqual(and_group[1]["conditionHash"], "f9c616030a87e68f")
        # person
        self.assertEqual(and_group[2]["type"], "person")
        self.assertEqual(
            and_group[2]["bytecode"],
            ["_H", HOGQL_BYTECODE_VERSION, 31, 32, "$browser", 32, "properties", 32, "person", 1, 3, 12],
        )
        self.assertEqual(and_group[2]["conditionHash"], "623236814d537b73")

        # Update should keep the same inline bytecode
        cohort2 = self._patch_and_fetch(cohort.id, filters)
        self.assertEqual(cohort2.cohort_type, "realtime")
        and_group2 = cohort2.filters["properties"]["values"][0]["values"]
        self.assertEqual(
            and_group2[0]["bytecode"], ["_H", HOGQL_BYTECODE_VERSION, 32, "$pageview", 32, "event", 1, 1, 11]
        )
        self.assertEqual(and_group2[0]["conditionHash"], "f9c616030a87e68f")

    def test_or_realtime(self):
        # 2. OR that should be realtime
        filters = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event_multiple",
                                "negation": False,
                                "operator": "gte",
                                "event_type": "events",
                                "operator_value": 5,
                                "explicit_datetime": "-30d",
                            },
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "negation": False,
                                "event_type": "events",
                                "explicit_datetime": "-30d",
                            },
                            {"key": "$browser", "type": "person", "negation": False, "operator": "is_set"},
                        ],
                    }
                ],
            }
        }

        cohort = self._create_and_fetch("OR realtime", filters)
        self.assertEqual(cohort.cohort_type, "realtime")
        or_group = cohort.filters["properties"]["values"][0]["values"]
        self.assertEqual(
            or_group[0]["bytecode"], ["_H", HOGQL_BYTECODE_VERSION, 32, "$pageview", 32, "event", 1, 1, 11]
        )
        self.assertEqual(or_group[0]["conditionHash"], "f9c616030a87e68f")
        self.assertEqual(
            or_group[1]["bytecode"], ["_H", HOGQL_BYTECODE_VERSION, 32, "$pageview", 32, "event", 1, 1, 11]
        )
        self.assertEqual(or_group[1]["conditionHash"], "f9c616030a87e68f")
        self.assertEqual(
            or_group[2]["bytecode"],
            ["_H", HOGQL_BYTECODE_VERSION, 31, 32, "$browser", 32, "properties", 32, "person", 1, 3, 12],
        )
        self.assertEqual(or_group[2]["conditionHash"], "623236814d537b73")

        cohort2 = self._patch_and_fetch(cohort.id, filters)
        self.assertEqual(cohort2.cohort_type, "realtime")
        or_group2 = cohort2.filters["properties"]["values"][0]["values"]
        self.assertEqual(
            or_group2[0]["bytecode"], ["_H", HOGQL_BYTECODE_VERSION, 32, "$pageview", 32, "event", 1, 1, 11]
        )

    def test_or_not_realtime(self):
        # 3. OR that should not be realtime
        filters = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event_multiple",
                                "negation": False,
                                "operator": "gte",
                                "event_type": "events",
                                "operator_value": 5,
                                "explicit_datetime": "-30d",
                            }
                        ],
                    },
                    {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$groupidentify",
                                "type": "behavioral",
                                "value": "performed_event_regularly",
                                "negation": False,
                                "operator": "exact",
                                "event_type": "events",
                                "time_value": 1,
                                "min_periods": 3,
                                "time_interval": "day",
                                "total_periods": 5,
                                "operator_value": 5,
                            }
                        ],
                    },
                    {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$browser",
                                "type": "person",
                                "value": ["Chrome"],
                                "negation": False,
                                "operator": "exact",
                            }
                        ],
                    },
                ],
            }
        }

        cohort = self._create_and_fetch("OR not realtime", filters)
        self.assertIsNone(cohort.cohort_type)
        values = cohort.filters["properties"]["values"]
        # first OR group's first behavioral bytecode
        self.assertEqual(
            values[0]["values"][0]["bytecode"], ["_H", HOGQL_BYTECODE_VERSION, 32, "$pageview", 32, "event", 1, 1, 11]
        )
        # person property bytecode
        self.assertEqual(
            values[2]["values"][0]["bytecode"],
            [
                "_H",
                HOGQL_BYTECODE_VERSION,
                32,
                "Chrome",
                32,
                "$browser",
                32,
                "properties",
                32,
                "person",
                1,
                3,
                11,
            ],
        )

        cohort2 = self._patch_and_fetch(cohort.id, filters)
        self.assertIsNone(cohort2.cohort_type)
        values2 = cohort2.filters["properties"]["values"]
        self.assertEqual(
            values2[0]["values"][0]["bytecode"], ["_H", HOGQL_BYTECODE_VERSION, 32, "$pageview", 32, "event", 1, 1, 11]
        )

    def test_event_properties_realtime(self):
        # 4. with event properties should be realtime
        filters = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event_multiple",
                                "negation": False,
                                "operator": "gte",
                                "event_type": "events",
                                "event_filters": [
                                    {
                                        "key": "$active_feature_flags",
                                        "type": "event",
                                        "value": "is_set",
                                        "operator": "is_set",
                                    },
                                    {
                                        "key": "$feature/active-hours-heatmap",
                                        "type": "event",
                                        "value": "is_set",
                                        "operator": "is_set",
                                    },
                                    {"key": "text", "type": "element", "value": "is_set", "operator": "is_set"},
                                ],
                                "operator_value": 5,
                                "explicit_datetime": "-30d",
                            }
                        ],
                    }
                ],
            }
        }

        cohort = self._create_and_fetch("Event props realtime", filters)
        self.assertEqual(cohort.cohort_type, "realtime")
        node = cohort.filters["properties"]["values"][0]["values"][0]
        self.assertEqual(node["type"], "behavioral")
        self.assertEqual(
            node["bytecode"],
            [
                "_H",
                HOGQL_BYTECODE_VERSION,
                32,
                "$pageview",
                32,
                "event",
                1,
                1,
                11,
                31,
                32,
                "$active_feature_flags",
                32,
                "properties",
                1,
                2,
                12,
                31,
                32,
                "$feature/active-hours-heatmap",
                32,
                "properties",
                1,
                2,
                12,
                52,
                "lambda",
                1,
                0,
                5,
                31,
                36,
                0,
                12,
                38,
                53,
                0,
                32,
                "elements_chain_texts",
                1,
                1,
                2,
                "arrayExists",
                2,
                3,
                3,
                3,
                2,
            ],
        )
        self.assertEqual(node["conditionHash"], "827d18e80726ed84")

        cohort2 = self._patch_and_fetch(cohort.id, filters)
        self.assertEqual(cohort2.cohort_type, "realtime")
        node2 = cohort2.filters["properties"]["values"][0]["values"][0]
        self.assertEqual(node2["conditionHash"], "827d18e80726ed84")

    def test_cohort_referencing_non_realtime_cohort(self):
        # 5. Cohort referencing a non-realtime cohort should not generate bytecode

        # Create a non-realtime cohort first
        base_cohort_filters = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$groupidentify",
                                "type": "behavioral",
                                "value": "performed_event_regularly",
                                "negation": False,
                                "operator": "exact",
                                "event_type": "events",
                                "time_value": 1,
                                "min_periods": 3,
                                "time_interval": "day",
                                "total_periods": 5,
                                "operator_value": 5,
                            }
                        ],
                    }
                ],
            }
        }
        base_cohort = self._create_and_fetch("Non-realtime base cohort", base_cohort_filters)
        self.assertIsNone(base_cohort.cohort_type)  # Should not be realtime

        # Create a cohort that references the non-realtime cohort
        referencing_filters = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "AND",
                        "values": [
                            {"type": "cohort", "key": "id", "value": base_cohort.id, "negation": False},
                            {"key": "$browser", "type": "person", "negation": False, "operator": "is_set"},
                        ],
                    }
                ],
            }
        }

        referencing_cohort = self._create_and_fetch("Cohort referencing non-realtime", referencing_filters)
        # The cohort itself might be marked as realtime based on other filters
        # but the cohort filter should not have bytecode
        and_group = referencing_cohort.filters["properties"]["values"][0]["values"]

        # The cohort filter should not have bytecode
        cohort_filter = and_group[0]
        self.assertEqual(cohort_filter["type"], "cohort")
        self.assertIsNone(cohort_filter.get("bytecode"))
        self.assertIsNone(cohort_filter.get("conditionHash"))

        # The person property filter should still have bytecode
        person_filter = and_group[1]
        self.assertEqual(person_filter["type"], "person")
        self.assertIsNotNone(person_filter.get("bytecode"))
        self.assertIsNotNone(person_filter.get("conditionHash"))

    def test_cohort_referencing_realtime_cohort(self):
        # 6. Cohort referencing a realtime cohort should generate bytecode

        # Create a realtime cohort first
        base_cohort_filters = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "AND",
                        "values": [
                            {"key": "$browser", "type": "person", "negation": False, "operator": "is_set"},
                        ],
                    }
                ],
            }
        }
        base_cohort = self._create_and_fetch("Realtime base cohort", base_cohort_filters)
        self.assertEqual(base_cohort.cohort_type, "realtime")  # Should be realtime

        # Create a cohort that references the realtime cohort
        referencing_filters = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "AND",
                        "values": [
                            {"type": "cohort", "key": "id", "value": base_cohort.id, "negation": False},
                            {"key": "$country", "type": "person", "value": "US", "operator": "exact"},
                        ],
                    }
                ],
            }
        }

        referencing_cohort = self._create_and_fetch("Cohort referencing realtime", referencing_filters)
        and_group = referencing_cohort.filters["properties"]["values"][0]["values"]

        # The cohort filter should have bytecode (in_cohort operation)
        cohort_filter = and_group[0]
        self.assertEqual(cohort_filter["type"], "cohort")
        self.assertIsNotNone(cohort_filter.get("bytecode"))
        # Should contain IN_COHORT operation
        self.assertIn("inCohort", cohort_filter["bytecode"])
        self.assertIsNotNone(cohort_filter.get("conditionHash"))

        # The person property filter should also have bytecode
        person_filter = and_group[1]
        self.assertEqual(person_filter["type"], "person")
        self.assertIsNotNone(person_filter.get("bytecode"))
        self.assertIsNotNone(person_filter.get("conditionHash"))

    def test_cohort_exceeding_20m_person_threshold_not_realtime(self):
        # 7. Cohort with more than 20M persons should not be realtime

        # Create a realtime-eligible cohort
        filters: dict[str, Any] = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "AND",
                        "values": [
                            {"key": "$browser", "type": "person", "negation": False, "operator": "is_set"},
                        ],
                    }
                ],
            }
        }

        # Create the cohort first (it will be realtime by default)
        cohort = self._create_and_fetch("Large cohort", filters)
        self.assertEqual(cohort.cohort_type, "realtime")

        # Now update the cohort's count to exceed 20M
        cohort.count = 20_000_001
        cohort.save()

        filters["properties"]["values"][0]["values"][0]["key"] = "$os"
        cohort2 = self._patch_and_fetch(cohort.id, filters)
        self.assertIsNone(cohort2.cohort_type)

    def test_cohort_at_20m_person_threshold_is_realtime(self):
        # 8. Cohort with exactly 20M persons should still be realtime

        # Create a realtime-eligible cohort
        filters = {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "AND",
                        "values": [
                            {"key": "$browser", "type": "person", "negation": False, "operator": "is_set"},
                        ],
                    }
                ],
            }
        }

        # Create the cohort first
        cohort = self._create_and_fetch("At threshold cohort", filters)
        self.assertEqual(cohort.cohort_type, "realtime")

        # Set count to exactly 20M
        cohort.count = 20_000_000
        cohort.save()

        # Update the cohort - should still be realtime (at threshold, not over)
        cohort2 = self._patch_and_fetch(cohort.id, filters)
        self.assertEqual(cohort2.cohort_type, "realtime")

    def test_null_safe_comparisons_in_cohort_bytecode(self):
        # Test that cohort bytecode generation wraps comparison operations with null checks
        from posthog.api.cohort import generate_cohort_filter_bytecode

        from common.hogvm.python.operation import Operation

        # Test GT operator with person property
        filter_data_gt = {
            "key": "age",
            "type": "person",
            "value": 13,
            "operator": "gt",
        }
        result_gt = generate_cohort_filter_bytecode(filter_data_gt, self.team)
        self.assertIsNone(result_gt.error)
        self.assertIsNotNone(result_gt.bytecode)
        # The bytecode should contain null-safe wrapping operations
        assert result_gt.bytecode is not None  # Type narrowing for mypy
        self.assertIn("isNull", result_gt.bytecode)  # isNull function calls
        self.assertIn(Operation.OR, result_gt.bytecode)  # OR operation for combining null checks
        self.assertIn(Operation.JUMP_IF_FALSE, result_gt.bytecode)  # Conditional jump
        self.assertIn(Operation.FALSE, result_gt.bytecode)  # Return false if null
        self.assertIn(Operation.GT, result_gt.bytecode)  # The actual GT comparison

        # Test LT operator
        filter_data_lt = {
            "key": "age",
            "type": "person",
            "value": 100,
            "operator": "lt",
        }
        result_lt = generate_cohort_filter_bytecode(filter_data_lt, self.team)
        self.assertIsNone(result_lt.error)
        self.assertIsNotNone(result_lt.bytecode)
        assert result_lt.bytecode is not None  # Type narrowing for mypy
        self.assertIn("isNull", result_lt.bytecode)
        self.assertIn(Operation.OR, result_lt.bytecode)
        self.assertIn(Operation.JUMP_IF_FALSE, result_lt.bytecode)
        self.assertIn(Operation.LT, result_lt.bytecode)

        # Test GTE operator
        filter_data_gte = {
            "key": "age",
            "type": "person",
            "value": 18,
            "operator": "gte",
        }
        result_gte = generate_cohort_filter_bytecode(filter_data_gte, self.team)
        self.assertIsNone(result_gte.error)
        self.assertIsNotNone(result_gte.bytecode)
        assert result_gte.bytecode is not None  # Type narrowing for mypy
        self.assertIn("isNull", result_gte.bytecode)
        self.assertIn(Operation.OR, result_gte.bytecode)
        self.assertIn(Operation.JUMP_IF_FALSE, result_gte.bytecode)
        self.assertIn(Operation.GT_EQ, result_gte.bytecode)

        # Test LTE operator
        filter_data_lte = {
            "key": "age",
            "type": "person",
            "value": 65,
            "operator": "lte",
        }
        result_lte = generate_cohort_filter_bytecode(filter_data_lte, self.team)
        self.assertIsNone(result_lte.error)
        self.assertIsNotNone(result_lte.bytecode)
        assert result_lte.bytecode is not None  # Type narrowing for mypy
        self.assertIn("isNull", result_lte.bytecode)
        self.assertIn(Operation.OR, result_lte.bytecode)
        self.assertIn(Operation.JUMP_IF_FALSE, result_lte.bytecode)
        self.assertIn(Operation.LT_EQ, result_lte.bytecode)

        # Test that EQ operator does NOT get wrapped (should not have null-safe wrapping)
        filter_data_eq = {
            "key": "age",
            "type": "person",
            "value": 25,
            "operator": "exact",
        }
        result_eq = generate_cohort_filter_bytecode(filter_data_eq, self.team)
        self.assertIsNone(result_eq.error)
        self.assertIsNotNone(result_eq.bytecode)
        assert result_eq.bytecode is not None  # Type narrowing for mypy
        # EQ should not have the null-safe wrapping
        self.assertIn(Operation.EQ, result_eq.bytecode)
        # Should NOT have the wrapping pattern (no JUMP_IF_FALSE for null checks)
        # Should NOT have the wrapping pattern (no isNull function for null checks)
        self.assertNotIn("isNull", result_eq.bytecode)

    @staticmethod
    def _hogql_event_filter_cohort(expression: str) -> dict[str, Any]:
        return {
            "properties": {
                "type": "OR",
                "values": [
                    {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "negation": False,
                                "event_type": "events",
                                "event_filters": [{"key": expression, "type": "hogql"}],
                                "explicit_datetime": "-30d",
                            }
                        ],
                    }
                ],
            }
        }

    @parameterized.expand(
        [
            ("uppercase NOT is a library function", "NOT (properties.x ILIKE '%a%')", None),
            ("function only the realtime evaluator has", "tryBase64Decode(properties.a) = 'x'", None),
            ("function the VM lacks", "lengthUTF8(properties.a) > 3", "lengthUTF8"),
            ("function only the Python library has", "sleep(1) = 'x'", "sleep"),
        ]
    )
    def test_hogql_event_filter_function_call(self, _name: str, expression: str, refused_function: str | None):
        cohort = self._create_and_fetch("HogQL function call", self._hogql_event_filter_cohort(expression))

        leaf = cohort.filters["properties"]["values"][0]["values"][0]
        if refused_function is None:
            self.assertEqual(cohort.cohort_type, "realtime")
            self.assertIsNone(leaf.get("bytecode_error"))
            self.assertNotIn("NOT", leaf["bytecode"])
        else:
            self.assertIsNone(cohort.cohort_type)
            self.assertEqual(leaf["bytecode_error"], f"Hog function `{refused_function}` is not implemented")
            self.assertIsNone(leaf.get("bytecode"))
            self.assertIsNone(leaf.get("conditionHash"))

    def test_resaved_leaf_replaces_stored_bytecode_and_error(self):
        cohort = self._create_and_fetch("Resaved leaf", self._hogql_event_filter_cohort("length(properties.a) > 3"))
        self.assertEqual(cohort.cohort_type, "realtime")

        refused = cohort.filters
        refused["properties"]["values"][0]["values"][0]["event_filters"][0]["key"] = "lengthUTF8(properties.a) > 3"
        cohort = self._patch_and_fetch(cohort.id, refused)
        leaf = cohort.filters["properties"]["values"][0]["values"][0]
        self.assertIsNone(cohort.cohort_type)
        self.assertIsNone(leaf.get("bytecode"))
        self.assertIsNone(leaf.get("conditionHash"))
        self.assertEqual(leaf["bytecode_error"], "Hog function `lengthUTF8` is not implemented")

        fixed = cohort.filters
        fixed["properties"]["values"][0]["values"][0]["event_filters"][0]["key"] = "length(properties.a) > 3"
        cohort = self._patch_and_fetch(cohort.id, fixed)
        leaf = cohort.filters["properties"]["values"][0]["values"][0]
        self.assertEqual(cohort.cohort_type, "realtime")
        self.assertIsNone(leaf.get("bytecode_error"))
        self.assertIsNotNone(leaf["bytecode"])
        self.assertIsNotNone(leaf["conditionHash"])

    @parameterized.expand(
        [
            ("person relative date", "person", "is_date_before", "-7d", False),
            ("person fixed date", "person", "is_date_before", "2024-01-15", True),
            ("event filter relative date", "behavioral", "is_date_after", "-7d", False),
            ("event filter fixed date", "behavioral", "is_date_after", "2024-01-15T00:00:00Z", True),
        ]
    )
    def test_relative_date_leaf_is_not_realtime(
        self, _name: str, leaf_type: str, operator: str, value: str, realtime: bool
    ):
        date_filter = {"key": "signup_date", "operator": operator, "value": value}
        if leaf_type == "person":
            leaf = {**date_filter, "type": "person", "negation": False}
        else:
            leaf = {
                "key": "$pageview",
                "type": "behavioral",
                "value": "performed_event",
                "negation": False,
                "event_type": "events",
                "event_filters": [{**date_filter, "type": "event"}],
                "explicit_datetime": "-30d",
            }

        cohort = self._create_and_fetch(
            "Date leaf", {"properties": {"type": "OR", "values": [{"type": "OR", "values": [leaf]}]}}
        )

        stored = cohort.filters["properties"]["values"][0]["values"][0]
        if realtime:
            self.assertEqual(cohort.cohort_type, "realtime")
            self.assertIsNone(stored.get("bytecode_error"))
            self.assertIsNotNone(stored["bytecode"])
        else:
            self.assertIsNone(cohort.cohort_type)
            self.assertIsNone(stored.get("bytecode"))
            self.assertIsNone(stored.get("conditionHash"))
            self.assertIn("Relative dates", stored["bytecode_error"])
