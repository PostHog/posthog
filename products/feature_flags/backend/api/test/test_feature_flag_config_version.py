from typing import Any

from posthog.test.base import APIBaseTest

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from rest_framework import status

from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer
from products.feature_flags.backend.models import FeatureFlag


class TestFeatureFlagConfigVersionValidation(SimpleTestCase):
    @parameterized.expand(
        [
            (f"{mode}_{index}_{shape}", enforced_rules, version, data)
            for mode, enforced_rules in [
                ("log_only", set()),
                ("partial", {"cross_field.variant_rollout_sum_not_100"}),
                ("full", {"*"}),
            ]
            for index, version in enumerate([2, 3, "1", True, None])
            for shape, data in [
                ("omitted", {}),
                ("empty", {"filters": {}}),
                ("supplied", {"filters": {"groups": "invalid"}}),
            ]
            # A filters-less update of a stored v2 row takes the v2 path, which needs the database.
            if not (version == 2 and shape == "omitted")
        ]
    )
    def test_stored_config_rejected_before_v1_validation(
        self, _name: str, enforced_rules: set[str], version: Any, data: dict
    ) -> None:
        flag = FeatureFlag(filters={"version": version, "groups": "invalid"})
        with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=enforced_rules):
            serializer = FeatureFlagSerializer(flag, data=data, partial=True)
            assert not serializer.is_valid()
        # Version 1 filters sent to a stored v2 row get their own code.
        v1_onto_v2 = version == 2 and bool(data.get("filters"))
        expected = "v1_filters_on_v2_flag" if v1_onto_v2 else "unsupported_config_version"
        assert serializer.errors["filters"][0].code == expected

    @parameterized.expand(
        [
            (f"{mode}_{index}", enforced_rules, version)
            for mode, enforced_rules in [
                ("log_only", set()),
                ("partial", {"cross_field.variant_rollout_sum_not_100"}),
                ("full", {"*"}),
            ]
            for index, version in enumerate([1, 2, "1", True, None, 3])
        ]
    )
    def test_config_version_is_reserved(self, _name: str, enforced_rules: set[str], version: Any) -> None:
        with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=enforced_rules):
            serializer = FeatureFlagSerializer(data={"filters": {"version": version}}, partial=True)
            assert not serializer.is_valid()
        assert serializer.errors["filters"][0].code == "reserved_config_version"

    @parameterized.expand(
        [("unsupported_stored", 3, "reserved_config_version"), ("v2_stored", 2, "v1_filters_on_v2_flag")]
    )
    def test_incoming_version_error_precedes_stored_format_error(self, _name: str, stored: int, code: str) -> None:
        serializer = FeatureFlagSerializer(
            FeatureFlag(filters={"version": stored}), data={"filters": {"version": 1}}, partial=True
        )
        assert not serializer.is_valid()
        assert serializer.errors["filters"][0].code == code


@override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES={"cross_field.variant_rollout_sum_not_100"})
class TestFeatureFlagConfigVersionWrites(APIBaseTest):
    @parameterized.expand(
        [
            ("patch", {}, None, "unsupported_config_version"),
            ("patch", {"filters": {}}, "filters", "unsupported_config_version"),
            ("put", {"filters": {"groups": []}}, "filters", "v1_filters_on_v2_flag"),
        ]
    )
    def test_unsupported_stored_config_is_not_rewritten(
        self, method: str, data: dict, attr: str | None, code: str
    ) -> None:
        filters = {"version": 2, "return_type": "boolean", "default_value": False, "rules": []}
        flag = FeatureFlag.objects.create(team=self.team, key="stored-config", filters=filters, version=7)
        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"key": flag.key, "name": "Changed", **data},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == code
        assert response.json()["attr"] == attr
        flag.refresh_from_db()
        assert flag.filters == filters
        assert flag.version == 7
        assert flag.name != "Changed"

    @parameterized.expand(
        [
            (f"{method}_{shape}_{explicit}", method, data, explicit)
            for method in ["patch", "put"]
            for shape, data in [
                ("omitted", {}),
                ("empty", {"filters": {}}),
                ("merge", {"filters": {"payloads": {"true": '"enabled"'}}}),
                ("clear", {"filters": {"groups": []}}),
            ]
            for explicit in [False, True]
        ]
    )
    def test_stored_v1_write_semantics(self, _name: str, method: str, data: dict, explicit: bool) -> None:
        filters = {
            "groups": [{"properties": [], "rollout_percentage": 40, "aggregation_group_type_index": None}],
            **({"version": 1} if explicit else {}),
        }
        flag = FeatureFlag.objects.create(team=self.team, key="v1-config", filters=filters, version=7)
        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"key": flag.key, "name": "Changed", **data},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.version == 8
        assert flag.name == "Changed"
        assert flag.filters["groups"] == data.get("filters", {}).get("groups", filters["groups"])
        assert flag.filters.get("version") == (1 if explicit else None)
        if "payloads" in data.get("filters", {}):
            assert flag.filters["payloads"] == data["filters"]["payloads"]

    def test_put_without_key_is_rejected(self) -> None:
        """PUT reaches the serializer with partial=False, so a missing required field fails."""
        flag = FeatureFlag.objects.create(
            team=self.team, key="v1-config", filters={"groups": []}, version=7, name="Original"
        )
        response = self.client.put(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"name": "Changed"}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "key"
        flag.refresh_from_db()
        assert flag.name == "Original"
        assert flag.version == 7

    @parameterized.expand([("create",), ("update",)])
    def test_config_version_cannot_reach_storage(self, operation: str) -> None:
        filters = {"groups": [{"properties": [], "rollout_percentage": 40}]}
        url = f"/api/projects/{self.team.id}/feature_flags/"
        if operation == "update":
            flag = FeatureFlag.objects.create(team=self.team, key="reserved-version", filters=filters)
            response = self.client.patch(f"{url}{flag.id}/", {"filters": {"version": "1"}}, format="json")
        else:
            response = self.client.post(
                url, {"key": "reserved-version", "filters": {**filters, "version": "1"}}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "reserved_config_version"
        assert response.json()["attr"] == "filters"
        if operation == "update":
            flag.refresh_from_db()
            assert flag.filters == filters
        else:
            assert not FeatureFlag.objects.filter(team=self.team, key="reserved-version").exists()


V2_DOCUMENT = {"version": 2, "return_type": "boolean", "default_value": False, "rules": []}


class TestV2RowReads(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.v2_flag = FeatureFlag.objects.create(
            team=self.team, key="v2-flag", created_by=self.user, filters=V2_DOCUMENT
        )
        self.v1_flag = FeatureFlag.objects.create(
            team=self.team,
            key="v1-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

    def test_get_serializes_the_stored_document(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{self.v2_flag.id}/")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["filters"] == V2_DOCUMENT
        assert response.json()["is_eligible_for_experiment"] is False

    def test_list_serves_v1_and_v2_rows_together(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/")
        assert response.status_code == status.HTTP_200_OK, response.json()
        filters_by_key = {flag["key"]: flag["filters"] for flag in response.json()["results"]}
        assert filters_by_key["v2-flag"] == V2_DOCUMENT
        assert filters_by_key["v1-flag"]["groups"] == [{"properties": [], "rollout_percentage": 100}]

    def test_experiment_eligible_list_includes_a_flag_with_an_experiment_rule(self) -> None:
        experiment_rule = {
            "id": "0193a1b2-0000-7000-8000-000000000001",
            "rule_type": "experiment",
            "targeting": {"properties": []},
            "paused": False,
            "rollout_percentage": 100,
            "on_rollout_miss": "continue",
            "assignment_algorithm": "sha1_60_v1",
            "seed": "seed",
            "variants": [
                {"key": "control", "weight": 50, "value": False},
                {"key": "test", "weight": 50, "value": True},
            ],
        }
        FeatureFlag.objects.create(
            team=self.team,
            key="v2-experiment-flag",
            created_by=self.user,
            filters={**V2_DOCUMENT, "rules": [experiment_rule]},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?eligible_for_experiment=true")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [(flag["key"], flag["is_eligible_for_experiment"]) for flag in response.json()["results"]] == [
            ("v2-experiment-flag", True)
        ]

    def test_experiment_metadata_names_the_rule_each_experiment_runs_on(self) -> None:
        rule_id = "0193a1b2-0000-7000-8000-000000000002"
        flag = FeatureFlag.objects.create(
            team=self.team, key="v2-held-rule-flag", created_by=self.user, filters=V2_DOCUMENT
        )
        on_rule = create_experiment(
            team_id=self.team.id, feature_flag_id=flag.id, name="On a rule", feature_flag_rule_id=rule_id
        )
        archived = create_experiment(team_id=self.team.id, feature_flag_id=flag.id, name="Archived", archived=True)

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert sorted(
            (experiment["id"], experiment["feature_flag_rule_id"])
            for experiment in response.json()["experiment_set_metadata"]
        ) == sorted([(on_rule, rule_id), (archived, None)])

    def test_activity_and_version_history_read_the_v2_row(self) -> None:
        activity = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{self.v2_flag.id}/activity/")
        assert activity.status_code == status.HTTP_200_OK, activity.json()
        history = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{self.v2_flag.id}/versions/{self.v2_flag.version}/"
        )
        assert history.status_code == status.HTTP_200_OK, history.json()
        assert history.json()["filters"] == V2_DOCUMENT
