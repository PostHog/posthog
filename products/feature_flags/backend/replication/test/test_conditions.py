from collections.abc import Callable
from typing import Any

import pytest

from django.test import SimpleTestCase

from parameterized import parameterized

from products.feature_flags.backend.facade.enums import FeatureFlagReplicatedPart
from products.feature_flags.backend.replication.conditions import (
    ALL_REPLICATED_PARTS,
    AmbiguousConditionsError,
    adopt_condition_ids,
    assign_condition_ids,
    build_replica_filters,
    replicated_definition,
)


def _group(key: str, value: Any, rollout: int | None = 100, variant: str | None = None) -> dict[str, Any]:
    group: dict[str, Any] = {
        "properties": [{"key": key, "type": "person", "value": value, "operator": "exact"}],
        "rollout_percentage": rollout,
    }
    if variant is not None:
        group["variant"] = variant
    return group


EMAIL = _group("email", "a@example.com")
COUNTRY = _group("country", "BR")
PLAN = _group("plan", "pro")


class TestAssignConditionIds(SimpleTestCase):
    def test_matching_conditions_keep_their_ids_when_reordered_or_rolled_out(self) -> None:
        ids = assign_condition_ids(
            [{**COUNTRY, "rollout_percentage": 10}, EMAIL], stored_groups=[EMAIL, COUNTRY], stored_ids=["a", "b"]
        )

        assert ids == ["b", "a"]

    @parameterized.expand(
        [
            ("an edited value keeps the ID", EMAIL, _group("email", "b@example.com"), True),
            ("another property is a new condition", EMAIL, _group("plan", "pro"), False),
            (
                "a shared variant keeps the ID",
                _group("email", "a@example.com", variant="test"),
                _group("plan", "pro", variant="test"),
                True,
            ),
            (
                "an empty variant on both sides is a new condition",
                {**EMAIL, "variant": ""},
                {**PLAN, "variant": ""},
                False,
            ),
        ]
    )
    def test_single_unmatched_condition(
        self, _name: str, stored: dict[str, Any], edited: dict[str, Any], keeps_id: bool
    ) -> None:
        ids = assign_condition_ids([edited, COUNTRY], stored_groups=[stored, COUNTRY], stored_ids=["a", "b"])

        assert ids[1] == "b"
        assert (ids[0] == "a") is keeps_id

    def test_matches_conditions_whatever_the_key_order(self) -> None:
        stored = [{**EMAIL, "variant": None}, COUNTRY]
        sent = [
            {
                "rollout_percentage": 100,
                "properties": [{"value": "a@example.com", "key": "email", "operator": "exact", "type": "person"}],
                "variant": "",
            },
            {"properties": [dict(reversed(COUNTRY["properties"][0].items()))], "rollout_percentage": 100},
        ]

        assert assign_condition_ids(sent, stored_groups=stored, stored_ids=["a", "b"]) == ["a", "b"]

    def test_removed_and_added_conditions(self) -> None:
        ids = assign_condition_ids([COUNTRY, PLAN], stored_groups=[COUNTRY], stored_ids=["b"])

        assert ids[0] == "b"
        assert ids[1] not in ("b",)

    def test_an_edit_and_a_new_condition_in_one_save(self) -> None:
        ids = assign_condition_ids([_group("email", "b@example.com"), PLAN], stored_groups=[EMAIL], stored_ids=["a"])

        assert ids[0] == "a"
        assert ids[1] != "a"

    @parameterized.expand(
        [
            ("several edits at once", [_group("email", "x"), _group("country", "US")], [EMAIL, COUNTRY]),
            ("one of two identical conditions removed", [EMAIL], [EMAIL, {**EMAIL, "rollout_percentage": 0}]),
            ("one edit that matches two stored conditions", [_group("email", "c")], [EMAIL, _group("email", "b")]),
        ]
    )
    def test_rejects_ambiguous_saves(
        self, _name: str, groups: list[dict[str, Any]], stored_groups: list[dict[str, Any]]
    ) -> None:
        with pytest.raises(AmbiguousConditionsError):
            assign_condition_ids(groups, stored_groups=stored_groups, stored_ids=["a", "b"])

    def test_an_edit_and_a_removal_in_one_save(self) -> None:
        ids = assign_condition_ids(
            [_group("email", "b@example.com")], stored_groups=[EMAIL, COUNTRY], stored_ids=["a", "b"]
        )

        assert ids == ["a"]

    def test_identical_conditions_keep_their_ids_in_order(self) -> None:
        ids = assign_condition_ids([EMAIL, EMAIL, PLAN], stored_groups=[EMAIL, EMAIL], stored_ids=["a", "b"])

        assert ids[:2] == ["a", "b"]

    @parameterized.expand(
        [
            ("assign", lambda: assign_condition_ids([EMAIL], stored_groups=[EMAIL, COUNTRY], stored_ids=["b"])),
            ("adopt", lambda: adopt_condition_ids([EMAIL], source_groups=[EMAIL, COUNTRY], source_ids=["b"])),
        ]
    )
    def test_rejects_ids_that_do_not_match_the_conditions(self, _name: str, call: Callable[[], object]) -> None:
        with pytest.raises(ValueError):
            call()

    def test_sent_ids_that_match_nothing_fall_back_to_content(self) -> None:
        ids = assign_condition_ids(
            [COUNTRY, EMAIL], stored_groups=[EMAIL, COUNTRY], stored_ids=["a", "b"], sent_ids=[None, "lost"]
        )

        assert ids == ["b", "a"]

    @parameterized.expand(
        [
            ("a reorder", [COUNTRY, EMAIL], ["b", "a"]),
            ("a reorder and an edit", [COUNTRY, _group("email", "b@example.com")], ["b", "a"]),
        ]
    )
    def test_stale_sent_ids_from_a_reorder_follow_the_conditions(
        self, _name: str, groups: list[dict[str, Any]], expected: list[str]
    ) -> None:
        ids = assign_condition_ids(groups, stored_groups=[EMAIL, COUNTRY], stored_ids=["a", "b"], sent_ids=["a", "b"])

        assert ids == expected

    def test_a_null_sent_id_is_a_new_condition_and_not_a_lost_one(self) -> None:
        ids = assign_condition_ids(
            [_group("email", "b@example.com")], stored_groups=[EMAIL], stored_ids=["a"], sent_ids=[None]
        )

        assert ids[0] != "a"

    def test_sent_ids_win_and_unknown_ones_become_new(self) -> None:
        ids = assign_condition_ids(
            [_group("plan", "x"), _group("email", "y")],
            stored_groups=[EMAIL, COUNTRY],
            stored_ids=["a", "b"],
            sent_ids=["b", "forged"],
        )

        assert ids[0] == "b"
        assert ids[1] not in ("a", "b", "forged")


class TestAdoptConditionIds(SimpleTestCase):
    def test_only_identical_conditions_keep_their_rollout(self) -> None:
        replica_groups = [{**COUNTRY, "rollout_percentage": 30}, _group("email", "other")]

        ids = adopt_condition_ids(replica_groups, source_groups=[EMAIL, COUNTRY], source_ids=["a", "b"])
        result = build_replica_filters(
            {"groups": [EMAIL, COUNTRY]},
            ["a", "b"],
            replica_filters={"groups": replica_groups},
            replica_ids=ids,
            parts=ALL_REPLICATED_PARTS,
        )

        assert [group["rollout_percentage"] for group in result.filters["groups"]] == [0, 30]


class TestBuildReplicaFilters(SimpleTestCase):
    def test_keeps_replica_rollout_and_sends_new_conditions_at_zero(self) -> None:
        source = {
            "groups": [_group("email", "edited", rollout=100), PLAN],
            "multivariate": {"variants": [{"key": "a", "rollout_percentage": 100}]},
            "payloads": {"a": '"x"'},
            "early_exit": True,
        }
        replica = {
            "groups": [_group("email", "old", rollout=10), COUNTRY],
            "holdout": None,
            "aggregation_group_type_index": 0,
        }

        result = build_replica_filters(
            source, ["a", "new"], replica_filters=replica, replica_ids=["a", "removed"], parts=ALL_REPLICATED_PARTS
        )

        assert [group["rollout_percentage"] for group in result.filters["groups"]] == [10, 0]
        assert result.filters["groups"][0]["properties"][0]["value"] == "edited"
        assert result.filters["multivariate"] == source["multivariate"]
        assert result.filters["payloads"] == source["payloads"]
        assert "holdout" in result.filters
        assert result.filters["early_exit"] is True
        assert result.filters["aggregation_group_type_index"] is None
        assert result.condition_ids == ["a", "new"]

    def test_rejects_ids_that_do_not_match_the_conditions(self) -> None:
        with pytest.raises(ValueError):
            build_replica_filters(
                {"groups": [EMAIL]}, [], replica_filters={"groups": []}, replica_ids=[], parts=ALL_REPLICATED_PARTS
            )

    def test_source_without_variants_clears_the_replica_variants(self) -> None:
        replica = {"groups": [], "multivariate": {"variants": [{"key": "a", "rollout_percentage": 100}]}}

        result = build_replica_filters(
            {"groups": []}, [], replica_filters=replica, replica_ids=[], parts=ALL_REPLICATED_PARTS
        )

        assert result.filters["multivariate"] is None

    def test_parts_left_out_keep_the_replica_values(self) -> None:
        def variants(*keys: str) -> dict[str, Any]:
            return {"variants": [{"key": key, "rollout_percentage": 100 // len(keys)} for key in keys]}

        source = {"groups": [PLAN], "multivariate": variants("a", "b"), "payloads": {"a": '"source a"', "b": '"b"'}}
        replica = {"groups": [COUNTRY], "multivariate": variants("a", "c"), "payloads": {"a": '"own a"', "c": '"c"'}}

        result = build_replica_filters(source, ["s"], replica_filters=replica, replica_ids=["r"], parts=[])

        assert result.filters["groups"] == [COUNTRY]
        assert result.condition_ids == ["r"]
        assert result.filters["multivariate"] == source["multivariate"]
        assert result.filters["payloads"] == {"a": '"own a"', "b": '"b"'}

    @parameterized.expand(
        [
            ("an override of a removed variant is cleared", "c", None),
            ("an override of a kept variant stays", "a", "a"),
        ]
    )
    def test_kept_conditions_lose_overrides_of_removed_variants(
        self, _name: str, override: str, expected: str | None
    ) -> None:
        source = {"groups": [PLAN], "multivariate": {"variants": [{"key": "a", "rollout_percentage": 100}]}}
        replica = {"groups": [_group("country", "BR", variant=override)]}

        result = build_replica_filters(source, ["s"], replica_filters=replica, replica_ids=["r"], parts=[])

        assert result.filters["groups"][0]["variant"] == expected

    def test_a_replica_rollout_of_none_stays_none(self) -> None:
        replica = {"groups": [_group("email", "a@example.com", rollout=None)]}

        result = build_replica_filters(
            {"groups": [EMAIL]}, ["a"], replica_filters=replica, replica_ids=["a"], parts=ALL_REPLICATED_PARTS
        )

        assert result.filters["groups"][0]["rollout_percentage"] is None


class TestReplicatedDefinition(SimpleTestCase):
    def test_rollout_is_not_part_of_the_definition(self) -> None:
        def definition(filters: dict[str, Any]) -> dict[str, Any]:
            return replicated_definition(
                key="k",
                name="n",
                bucketing_identifier=None,
                filters=filters,
                parts=ALL_REPLICATED_PARTS,
                condition_ids=None,
                is_remote_configuration=False,
            )

        assert definition({"groups": [EMAIL]}) == definition({"groups": [{**EMAIL, "rollout_percentage": 5}]})
        assert definition({"groups": [EMAIL]}) != definition({"groups": [COUNTRY]})
        assert definition({"groups": [EMAIL]}) == definition(
            {"groups": [{**EMAIL, "aggregation_group_type_index": None}]}
        )

    @parameterized.expand(
        [
            ("conditions", FeatureFlagReplicatedPart.CONDITIONS, {"groups": [COUNTRY]}),
            ("payloads", FeatureFlagReplicatedPart.PAYLOADS, {"payloads": {"true": '"other"'}}),
            ("early exit", FeatureFlagReplicatedPart.CONDITIONS, {"early_exit": True}),
        ]
    )
    def test_a_part_is_part_of_the_definition_only_when_it_replicates(
        self, _name: str, part: FeatureFlagReplicatedPart, change: dict[str, Any]
    ) -> None:
        before = {"groups": [EMAIL], "payloads": {"true": '"x"'}}

        def definition(filters: dict[str, Any], parts: frozenset[str]) -> dict[str, Any]:
            return replicated_definition(
                key="k",
                name="n",
                bucketing_identifier=None,
                filters=filters,
                parts=parts,
                condition_ids=None,
                is_remote_configuration=False,
            )

        assert definition(before, ALL_REPLICATED_PARTS) != definition({**before, **change}, ALL_REPLICATED_PARTS)
        parts_left = ALL_REPLICATED_PARTS - {part}
        assert definition(before, parts_left) == definition({**before, **change}, parts_left)

    @parameterized.expand(
        [
            ("condition IDs with the conditions", ALL_REPLICATED_PARTS, {"condition_ids": ["b"]}, True),
            ("condition IDs without the conditions", frozenset({"payloads"}), {"condition_ids": ["b"]}, False),
            ("remote configuration", frozenset(), {"is_remote_configuration": True}, True),
        ]
    )
    def test_flag_fields_in_the_definition(
        self, _name: str, parts: frozenset[str], change: dict[str, Any], changes_the_definition: bool
    ) -> None:
        fields: dict[str, Any] = {"condition_ids": ["a"], "is_remote_configuration": False}

        def definition(values: dict[str, Any]) -> dict[str, Any]:
            return replicated_definition(
                key="k", name="n", bucketing_identifier=None, filters={"groups": [EMAIL]}, parts=parts, **values
            )

        assert (definition(fields) != definition({**fields, **change})) is changes_the_definition
