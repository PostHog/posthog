import re
import sys
from copy import deepcopy
from itertools import pairwise

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import connection
from django.db.models import JSONField, Value
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized
from pydantic import JsonValue
from rest_framework.exceptions import ValidationError

from posthog.api.utils import ServiceRequest
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.team.team import Team

from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer
from products.feature_flags.backend.api.test.feature_flag_write_test_helpers import TURN_ON_MODES, turn_flag_on
from products.feature_flags.backend.dependency_formats import DEPENDENCY_BATCH_SIZE, validate_dependency_formats
from products.feature_flags.backend.facade.api import create_flag, set_flag_active, update_flag
from products.feature_flags.backend.flags_cache import _omit_unsupported_flags
from products.feature_flags.backend.models.feature_flag import FeatureFlag


def dependency_filters(
    *targets: FeatureFlag,
    value: bool | str = True,
    aggregation_group_type_index: int | None = None,
    by_key: bool = False,
    rollout_percentage: int = 100,
) -> dict[str, JsonValue]:
    group: dict[str, JsonValue] = {
        "properties": [
            {
                "key": target.key if by_key else target.id,
                "type": "flag",
                "value": value,
                "operator": "flag_evaluates_to",
            }
            for target in targets
        ],
        "rollout_percentage": rollout_percentage,
    }
    if aggregation_group_type_index is not None:
        group["aggregation_group_type_index"] = aggregation_group_type_index
    return {"groups": [group]}


# The last two items say whether the Python builder and the Rust builder of the flags cache keep an active flag
# that stores these filters. The Rust column follows the typed decoder in rust/feature-flags/src/flags/flag_models.rs.
STORED_FILTER_SHAPES: list[tuple[str, JsonValue, bool, bool]] = [
    ("absent_groups", {}, True, True),
    ("null_properties", {"groups": [{"properties": None}]}, True, True),
    ("null_groups", {"groups": None}, True, False),
    ("empty_object_groups", {"groups": {}}, True, False),
    ("empty_object_properties", {"groups": [{"properties": {}}]}, True, False),
    ("false_properties", {"groups": [{"properties": False}]}, True, False),
    ("null_filters", None, False, False),
    ("null_group", {"groups": [None]}, False, False),
    ("null_property", {"groups": [{"properties": [None]}]}, False, False),
    ("string_groups", {"groups": "invalid"}, False, False),
    ("number_groups", {"groups": 5}, False, False),
    ("object_groups", {"groups": {"properties": []}}, False, False),
    ("string_properties", {"groups": [{"properties": "invalid"}]}, False, False),
    ("object_properties", {"groups": [{"properties": {"key": "value"}}]}, False, False),
    ("list_property", {"groups": [{"properties": [[]]}]}, False, False),
]


class TestFeatureFlagDependencyFormats(APIBaseTest):
    def make_flag(self, key: str, **kwargs: object) -> FeatureFlag:
        return FeatureFlag.objects.create(team=self.team, key=key, **kwargs)

    def make_flag_storing(self, key: str, filters: JsonValue) -> FeatureFlag:
        flag = self.make_flag(key)
        # Assigning None to the field stores SQL NULL, which the column refuses. Value stores the JSON literal.
        FeatureFlag.objects.filter(pk=flag.pk).update(filters=Value(filters, JSONField()))
        flag.refresh_from_db()
        return flag

    @parameterized.expand(
        [
            (f"{method}_{index}_{mode}", method, version, rules)
            for method in ["post", "put", "patch"]
            for index, version in enumerate([2, 2.0, 3, 1.5, "1", "2", True, False, None])
            for mode, rules in [
                ("log", set()),
                ("partial", {"cross_field.variant_rollout_sum_not_100"}),
                ("full", {"*"}),
            ]
        ]
    )
    def test_non_v1_target_is_rejected_without_writes(
        self, _name: str, method: str, version: int | float | str | bool | None, rules: set[str]
    ) -> None:
        target_filters: dict[str, JsonValue] = {
            "version": version,
            "groups": "invalid",
            "rules": [],
            "seed": "invented-seed",
        }
        target = self.make_flag("target", filters=target_filters, version=42)
        source = self.make_flag("source", filters=dependency_filters(), version=7)
        before = deepcopy(source.filters)
        history_count = ActivityLog.objects.filter(team_id=self.team.id).count()
        url = f"/api/projects/{self.team.id}/feature_flags/"
        if method != "post":
            url += f"{source.id}/"
        with (
            override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=rules),
            patch("products.feature_flags.backend.api.feature_flag.report_user_action") as report,
        ):
            response = getattr(self.client, method)(
                url,
                {"key": "new-source" if method == "post" else source.key, "filters": dependency_filters(target)},
                format="json",
            )
        assert response.status_code == 400, response.json()
        assert response.json()["code"] == "unsupported_dependency_config_version"
        assert response.json()["attr"] == "filters"
        assert response.json()["detail"] == (
            f"Flag dependency with ID {target.id} uses an unsupported configuration format. "
            "Remove this dependency to continue."
        )
        report.assert_not_called()
        assert ActivityLog.objects.filter(team_id=self.team.id).count() == history_count
        assert not FeatureFlag.objects.filter(team=self.team, key="new-source").exists()
        source.refresh_from_db()
        target.refresh_from_db()
        assert (source.filters, source.version) == (before, 7)
        assert (target.filters, target.version) == (target_filters, 42)

    @parameterized.expand([(None, True), (1, False), (1.0, "blue")])
    def test_v1_targets_keep_normalization_and_expected_values(
        self, version: int | float | None, value: bool | str
    ) -> None:
        target = self.make_flag(
            "target", filters={"groups": [], **({"version": version} if version else {})}, version=42
        )
        filters = dependency_filters(target, value=value)
        created = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/", {"key": "source", "filters": filters}, format="json"
        )
        assert created.status_code == 201, created.json()
        updated = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{created.json()['id']}/",
            {"filters": {"payloads": {"true": '"sample"'}}},
            format="json",
        )
        assert updated.status_code == 200, updated.json()
        prop = updated.json()["filters"]["groups"][0]["properties"][0]
        assert prop == {"key": str(target.id), "type": "flag", "value": value, "operator": "flag_evaluates_to"}

    @parameterized.expand(
        [("leaf", {}), ("misleading", {"groups": [{"properties": []}]}), ("malformed", {"groups": [None]})]
    )
    def test_transitive_non_v1_target_is_not_a_leaf(self, _name: str, shape: dict[str, JsonValue]) -> None:
        target = self.make_flag("target", filters={"version": 2, **shape})
        middle = self.make_flag("middle", filters=dependency_filters(target))
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "source", "filters": dependency_filters(middle)},
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "unsupported_dependency_config_version"
        assert response.json()["detail"] == (
            f"Flag dependency with ID {target.id} uses an unsupported configuration format. "
            "Remove this dependency to continue."
        )

    @parameterized.expand(
        [
            ("group", False, False, "source"),
            ("mixed", True, False, "source"),
            ("malformed", False, True, "source"),
            ("numeric_zero_key", False, False, 0),
        ]
    )
    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_aggregation_and_log_only_shapes_cannot_bypass_format_check(
        self, _name: str, mixed: bool, malformed: bool, key: str | int
    ) -> None:
        target = self.make_flag("target", filters={"version": 2})
        filters = dependency_filters(target, aggregation_group_type_index=0)
        groups = filters["groups"]
        assert isinstance(groups, list)
        if mixed:
            groups.append({"properties": [], "rollout_percentage": 100})
        if malformed:
            groups.append(None)
            source = self.make_flag("source", filters=filters)
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{source.id}/",
                {"filters": {"payloads": {"true": "1"}}},
                format="json",
            )
        else:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/", {"key": key, "filters": filters}, format="json"
            )
        assert response.status_code == 400, response.json()
        assert response.json()["code"] == "unsupported_dependency_config_version"
        assert response.json()["detail"] == (
            f"Flag dependency with ID {target.id} uses an unsupported configuration format. "
            "Remove this dependency to continue."
        )

    @parameterized.expand(
        [
            ("key", "Flag dependencies must reference flag IDs (integers), not flag keys."),
            ("inactive", "Cannot create dependency on disabled flag"),
            ("self", "cannot depend on itself"),
            ("cycle", "Circular dependency detected"),
        ]
    )
    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_group_only_conditions_get_the_dependency_reference_checks(self, case: str, error: str) -> None:
        source = self.make_flag("source", filters={"groups": []})
        target = self.make_flag("target", active=case != "inactive")
        if case == "cycle":
            target.filters = dependency_filters(source)
            target.save()
        filters = dependency_filters(
            source if case == "self" else target, aggregation_group_type_index=0, by_key=case == "key"
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{source.id}/", {"filters": filters}, format="json"
        )

        assert response.status_code == 400, response.json()
        assert error in response.json()["detail"]
        source.refresh_from_db()
        assert source.filters == {"groups": []}

    @parameterized.expand([("person", None), ("group", 0)])
    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_dependency_on_a_key_a_sibling_team_shares_saves(self, _name: str, aggregation: int | None) -> None:
        sibling_team = Team.objects.create(organization=self.organization, project=self.team.project)
        FeatureFlag.objects.create(team=sibling_team, key="shared")
        leaf = self.make_flag("leaf")
        target = self.make_flag("shared", filters=dependency_filters(leaf))

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "source", "filters": dependency_filters(target, aggregation_group_type_index=aggregation)},
            format="json",
        )

        assert response.status_code == 201, response.json()

    @parameterized.expand([("person", None), ("group", 0)])
    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_stored_key_reference_does_not_block_a_filter_edit(self, _name: str, aggregation: int | None) -> None:
        target = self.make_flag("target")
        source = self.make_flag(
            "source", filters=dependency_filters(target, aggregation_group_type_index=aggregation, by_key=True)
        )
        edited = dependency_filters(
            target, aggregation_group_type_index=aggregation, by_key=True, rollout_percentage=50
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{source.id}/", {"filters": edited}, format="json"
        )

        assert response.status_code == 200, response.json()

    @parameterized.expand(
        [
            (f"{aggregation_name}_{hops}_{shape_name}", aggregation, hops == "transitive", stored, python, rust)
            for aggregation_name, aggregation in [("person", None), ("group", 0)]
            for hops in ["direct", "transitive"]
            for shape_name, stored, python, rust in STORED_FILTER_SHAPES
        ]
    )
    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_dependency_saves_only_on_a_target_both_cache_builders_keep(
        self,
        _name: str,
        aggregation: int | None,
        transitive: bool,
        stored: JsonValue,
        python_keeps: bool,
        rust_keeps: bool,
    ) -> None:
        malformed = self.make_flag_storing("malformed", stored)
        target = self.make_flag("target", filters=dependency_filters(malformed)) if transitive else malformed
        filters = dependency_filters(target, aggregation_group_type_index=aggregation)

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/", {"key": "source", "filters": filters}, format="json"
        )

        assert (malformed in _omit_unsupported_flags(self.team.id, [malformed])) == python_keeps
        if python_keeps and rust_keeps:
            assert response.status_code == 201, response.json()
        else:
            assert response.status_code == 400, response.json()
            assert response.json()["detail"] == (
                f"Flag dependency with ID {malformed.id} has release conditions that can't be read. "
                "Remove this dependency to continue."
            )
            assert not FeatureFlag.objects.filter(key="source").exists()

    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_group_only_dependency_on_a_chain_deeper_than_the_recursion_limit_saves(self) -> None:
        chain = FeatureFlag.objects.bulk_create(
            [FeatureFlag(team=self.team, key=f"link-{index}") for index in range(sys.getrecursionlimit())]
        )
        for flag, dependency in pairwise(chain):
            flag.filters = dependency_filters(dependency)
        FeatureFlag.objects.bulk_update(chain, ["filters"])

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "source", "filters": dependency_filters(chain[0], aggregation_group_type_index=0)},
            format="json",
        )

        assert response.status_code == 201, response.json()

    @parameterized.expand(
        [
            ("omitted", {}, 200),
            ("empty", {"filters": {}}, 200),
            ("merge", {"filters": {"payloads": {"true": "1"}}}, 400),
            ("remove", {"filters": {"groups": []}}, 200),
        ]
    )
    def test_merged_candidate_and_metadata_compatibility(
        self, _name: str, data: dict[str, JsonValue], expected: int
    ) -> None:
        target = self.make_flag("target", filters={"version": 2})
        source = self.make_flag("source", filters=dependency_filters(target), version=7)
        before = deepcopy(source.filters)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{source.id}/", {"name": "Changed", **data}, format="json"
        )
        assert response.status_code == expected, response.json()
        source.refresh_from_db()
        assert source.version == (7 if expected == 400 else 8)
        assert source.filters == ({"groups": []} if _name == "remove" else before)

    @parameterized.expand(
        [(mode, mode, False, {"version": 2}) for mode in TURN_ON_MODES]
        + [
            ("action_transitive", "action", True, {"version": 2}),
            ("patch_unreadable", "patch", False, {"groups": [None]}),
            ("action_transitive_unreadable", "action", True, {"groups": None}),
        ]
    )
    def test_enabling_or_restoring_checks_stored_reachable_targets(
        self, _name: str, mode: str, transitive: bool, target_filters: dict[str, JsonValue]
    ) -> None:
        target = self.make_flag("target", filters=target_filters)
        dependency = self.make_flag("middle", filters=dependency_filters(target)) if transitive else target
        source = self.make_flag(
            "source",
            filters=dependency_filters(dependency),
            active=mode == "restore",
            deleted=mode == "restore",
            version=7,
        )
        response = turn_flag_on(self.client, f"/api/projects/{self.team.id}/feature_flags/{source.id}/", mode)
        assert response.status_code == 400, response.json()
        problem = (
            "uses an unsupported configuration format"
            if "version" in target_filters
            else "has release conditions that can't be read"
        )
        assert response.json()["detail"] == (
            f"Flag dependency with ID {target.id} {problem}. Remove this dependency to continue."
        )
        source.refresh_from_db()
        assert source.version == 7
        assert source.active == (mode == "restore")

    @parameterized.expand(
        [
            ("unreadable", {"groups": [None]}, False, 200),
            ("unreadable_and_also_direct", {"groups": [None]}, True, 400),
            ("unsupported_format", {"version": 2}, False, 400),
        ]
    )
    def test_restoring_reads_no_release_conditions_behind_a_disabled_target(
        self, _name: str, target_filters: dict[str, JsonValue], also_direct: bool, expected: int
    ) -> None:
        target = self.make_flag("target", filters=target_filters)
        disabled = self.make_flag("disabled", filters=dependency_filters(target), active=False)
        filters = dependency_filters(disabled, value=False)
        if also_direct:
            filters["groups"] += dependency_filters(target)["groups"]  # type: ignore[operator]
        source = self.make_flag("source", filters=filters, deleted=True)
        response = turn_flag_on(self.client, f"/api/projects/{self.team.id}/feature_flags/{source.id}/", "restore")
        assert response.status_code == expected, response.json()
        source.refresh_from_db()
        assert source.deleted == (expected == 400)

    @parameterized.expand([("disable",), ("archive",), ("delete",), ("bulk_delete",)])
    def test_restrictive_actions_do_not_require_graph_repair(self, action: str) -> None:
        target = self.make_flag("target", filters={"version": 2})
        source = self.make_flag("source", filters=dependency_filters(target))
        url = f"/api/projects/{self.team.id}/feature_flags/"
        if action == "delete":
            response = self.client.patch(f"{url}{source.id}/", {"deleted": True}, format="json")
        elif action == "bulk_delete":
            response = self.client.post(f"{url}bulk_delete/", {"ids": [source.id]}, format="json")
        else:
            response = self.client.post(f"{url}{source.id}/{action}/", {}, format="json")
        assert response.status_code in (200, 204), response.content

    @parameterized.expand([("user", False), ("system", True)])
    def test_facade_writes_use_the_same_boundary(self, _name: str, system: bool) -> None:
        target = self.make_flag("target", filters={"version": 2})
        source = self.make_flag("source", filters=dependency_filters(target), active=False, version=7)
        actor = None if system else self.user
        for write in (
            lambda: create_flag(
                {"key": "new-source", "filters": dependency_filters(target)}, team=self.team, user=actor
            ),
            lambda: update_flag(source, {"filters": {"payloads": {"true": "1"}}}, team=self.team, user=actor),
            lambda: set_flag_active(source, True, team=self.team, user=actor),
        ):
            with self.assertRaises(ValidationError) as exc:
                write()
            assert exc.exception.get_codes() == {"filters": ["unsupported_dependency_config_version"]}
        source.refresh_from_db()
        assert not source.active
        assert source.version == 7

    def test_out_of_project_target_keeps_missing_reference_error(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        target = FeatureFlag.objects.create(team=other_team, key="private-target", filters={"version": 2})
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "source", "filters": dependency_filters(target)},
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["detail"] == f"Flag dependency references non-existent flag with ID {target.id}"

    @parameterized.expand([(1, 201), (2, 400)])
    def test_reference_scope_remains_project_wide(self, version: int, expected: int) -> None:
        other_team = Team.objects.create(organization=self.organization, project=self.team.project)
        target = FeatureFlag.objects.create(
            team=other_team, key="other-environment-target", filters={"version": version, "groups": []}
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "source", "filters": dependency_filters(target)},
            format="json",
        )
        assert response.status_code == expected, response.json()
        if expected == 400:
            assert response.json()["code"] == "unsupported_dependency_config_version"

    @parameterized.expand([("inactive", False, False), ("deleted", True, True)])
    def test_reference_status_errors_precede_target_format(self, _name: str, active: bool, deleted: bool) -> None:
        target = self.make_flag("target", filters={"version": 2}, active=active, deleted=deleted)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "source", "filters": dependency_filters(target)},
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_input"
        assert ("non-existent" if deleted else "disabled flag") in response.json()["detail"]

    def test_enabling_can_remove_a_forbidden_dependency(self) -> None:
        target = self.make_flag("target", filters={"version": 2})
        source = self.make_flag("source", filters=dependency_filters(target), active=False)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{source.id}/",
            {"active": True, "filters": {"groups": []}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert source.active
        assert source.filters["groups"] == []

    def test_restoring_disabled_flag_does_not_require_graph_repair(self) -> None:
        target = self.make_flag("target", filters={"version": 2})
        filters = dependency_filters(target)
        source = self.make_flag("source", filters=filters, active=False, deleted=True)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{source.id}/",
            {"deleted": False},
            format="json",
        )
        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert not source.deleted
        assert not source.active
        assert source.filters == filters

    # The query bound includes one membership lookup for the read check on dependencies.
    # The HTTP path reuses the view's cached membership and makes no such lookup.
    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_diamond_preserves_dependency_query_bound(self) -> None:
        leaf = self.make_flag("leaf", filters={"version": 1.0, "groups": []})
        branches = FeatureFlag.objects.bulk_create(
            [FeatureFlag(team=self.team, key=f"branch-{index}", filters=dependency_filters(leaf)) for index in range(2)]
        )
        candidate = dependency_filters(*branches)
        serializer = FeatureFlagSerializer(
            data={"key": "source"},
            context={
                "team_id": self.team.id,
                "project_id": self.team.project_id,
                "get_team": lambda: self.team,
                "request": ServiceRequest(self.user),
            },
        )
        with CaptureQueriesContext(connection) as queries:
            filters = serializer.validate_filters(candidate)
        assert [prop["key"] for prop in filters["groups"][0]["properties"]] == [str(flag.id) for flag in branches]
        assert len(queries) <= 9
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "source", "filters": candidate},
            format="json",
        )
        assert response.status_code == 201, response.json()

    @parameterized.expand([("narrow", 2, 2), ("wide", DEPENDENCY_BATCH_SIZE + 1, 3)])
    def test_format_walk_batches_targets_and_ends_at_a_cycle(self, _name: str, width: int, query_limit: int) -> None:
        leaf = self.make_flag("leaf", filters={"version": 1.0, "groups": []})
        leaf.filters = dependency_filters(leaf)
        leaf.save()
        branches = FeatureFlag.objects.bulk_create(
            [
                FeatureFlag(team=self.team, key=f"branch-{index}", filters=dependency_filters(leaf))
                for index in range(width)
            ]
        )
        with CaptureQueriesContext(connection) as queries:
            validate_dependency_formats(dependency_filters(*branches), project_id=self.team.project_id)
        assert len(queries) <= query_limit
        id_lists = [
            {int(flag_id) for flag_id in ids.split(",")}
            for query in queries
            for ids in re.findall(r"IN \(([^)]*)\)", query["sql"])
        ]
        assert max(len(ids) for ids in id_lists) <= DEPENDENCY_BATCH_SIZE
        assert set().union(*id_lists) == {leaf.id, *(branch.id for branch in branches)}
