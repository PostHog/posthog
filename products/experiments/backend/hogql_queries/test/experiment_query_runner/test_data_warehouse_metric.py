from datetime import UTC, datetime
from typing import cast

import time_machine
from posthog.test.base import _create_event, _create_person, flush_persons_and_events, snapshot_clickhouse_queries
from unittest.mock import patch

from django.test import override_settings

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from posthog.schema import (
    ExperimentDataWarehouseNode,
    ExperimentFunnelMetric,
    ExperimentMeanMetric,
    ExperimentMetricMathType,
    ExperimentQuery,
    ExperimentQueryResponse,
    ExperimentRatioMetric,
    PersonsOnEventsMode,
)

from posthog.hogql_queries.legacy_compatibility.clean_properties import clean_entity_properties
from posthog.models.group.util import create_group
from posthog.test.test_utils import create_group_type_mapping_without_created_at

from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import count_cohort_members
from products.experiments.backend.hogql_queries.experiment_query_runner import ExperimentQueryRunner
from products.experiments.backend.hogql_queries.test.experiment_query_runner.base import ExperimentQueryRunnerBaseTest
from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable


@override_settings(IN_UNIT_TESTING=True)
class TestExperimentQueryRunner(ExperimentQueryRunnerBaseTest):
    def test_query_runner_rejects_string_timestamp_column(self):
        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag, start_date=datetime(2023, 1, 1), end_date=datetime(2023, 1, 31)
        )
        # A saved metric whose timestamp column is a string must fail with the column named, not
        # with a ClickHouse type error from the date range comparison.
        credential = DataWarehouseCredential.objects.create(access_key="x", access_secret="x", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="string_timestamps",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            credential=credential,
            url_pattern="s3://bucket/string_timestamps/*",
            columns={"userid": "String", "created_at": "String"},
        )
        metric = ExperimentMeanMetric(
            source=ExperimentDataWarehouseNode(
                table_name=table.name,
                events_join_key="distinct_id",
                data_warehouse_join_key="userid",
                timestamp_field="created_at",
                math=ExperimentMetricMathType.TOTAL,
            ),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()
        experiment_query = ExperimentQuery(experiment_id=experiment.id, kind="ExperimentQuery", metric=metric)

        with self.assertRaises(ValidationError) as context:
            ExperimentQueryRunner(query=experiment_query, team=self.team).calculate()

        assert (
            "Column 'created_at' on data warehouse table 'string_timestamps' is not a date or datetime column"
            in str(context.exception)
        )

    @snapshot_clickhouse_queries
    def test_query_runner_group_aggregation_data_warehouse_mean_metric(self):
        feature_flag = self.create_feature_flag()
        feature_flag.filters["aggregation_group_type_index"] = 0
        feature_flag.save()

        experiment = self.create_experiment(
            feature_flag=feature_flag, start_date=datetime(2023, 1, 1), end_date=datetime(2023, 1, 31)
        )
        experiment.save()

        table_name = self.create_data_warehouse_table_with_usage()

        feature_flag_property = f"$feature/{feature_flag.key}"

        metric = ExperimentMeanMetric(
            source=ExperimentDataWarehouseNode(
                table_name=table_name,
                events_join_key="distinct_id",
                data_warehouse_join_key="userid",
                timestamp_field="ds",
                math=ExperimentMetricMathType.TOTAL,
                math_property=None,
            ),
        )
        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:1",
            properties={"name": "org 1"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:2",
            properties={"name": "org 2"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:3",
            properties={"name": "org 3"},
        )

        # Populate exposure events
        for variant, count in [("control", 7), ("test", 9)]:
            for i in range(count):
                if variant == "test":
                    group_key = "org:2" if i > 5 else "org:3"
                else:
                    group_key = "org:1"

                _create_event(
                    team=self.team,
                    event="$feature_flag_called",
                    distinct_id=f"user_{variant}_{i}",
                    properties={
                        "$feature_flag_response": variant,
                        feature_flag_property: variant,
                        "$feature_flag": feature_flag.key,
                        "$group_0": group_key,
                        "$groups": {
                            "organization": group_key,
                        },
                    },
                    timestamp=datetime(2023, 1, i + 1),
                )

        flush_persons_and_events()

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)
        with time_machine.travel("2023-01-07", tick=False):
            result = query_runner.calculate()

        assert result.variant_results is not None
        self.assertEqual(len(result.variant_results), 1)

        control_result = result.baseline
        assert control_result is not None
        test_result = result.variant_results[0]
        assert test_result is not None

        self.assertEqual(control_result.number_of_samples, 1)
        self.assertEqual(test_result.number_of_samples, 2)
        self.assertEqual(control_result.sum, 1)
        self.assertEqual(test_result.sum, 2)

    @snapshot_clickhouse_queries
    def test_query_runner_data_warehouse_count_metric(self):
        table_name = self.create_data_warehouse_table_with_usage()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag, start_date=datetime(2023, 1, 1), end_date=datetime(2023, 1, 31)
        )
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        metric = ExperimentMeanMetric(
            source=ExperimentDataWarehouseNode(
                table_name=table_name,
                events_join_key="properties.$user_id",
                data_warehouse_join_key="userid",
                timestamp_field="ds",
                math=ExperimentMetricMathType.TOTAL,
                math_property=None,
            ),
        )
        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )
        experiment.exposure_criteria = {"filterTestAccounts": False}
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        # Populate exposure events
        for variant, count in [("control", 7), ("test", 9)]:
            for i in range(count):
                _create_event(
                    team=self.team,
                    event="$feature_flag_called",
                    distinct_id=f"distinct_{variant}_{i}",
                    properties={
                        "$feature_flag_response": variant,
                        feature_flag_property: variant,
                        "$feature_flag": feature_flag.key,
                        "$user_id": f"user_{variant}_{i}",
                        "$group_0": "my_awesome_group",
                    },
                    timestamp=datetime(2023, 1, i + 1),
                )

        flush_persons_and_events()

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)
        with time_machine.travel("2023-01-07", tick=False):
            result = query_runner.calculate()

        assert result.variant_results is not None
        self.assertEqual(len(result.variant_results), 1)

        control_result = result.baseline
        assert control_result is not None
        test_result = result.variant_results[0]
        assert test_result is not None

        self.assertEqual(control_result.sum, 6)
        self.assertEqual(test_result.sum, 7)
        self.assertEqual(control_result.number_of_samples, 7)
        self.assertEqual(test_result.number_of_samples, 9)

    @snapshot_clickhouse_queries
    def test_query_runner_data_warehouse_continuous_metric(self):
        table_name = self.create_data_warehouse_table_with_usage()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag, start_date=datetime(2023, 1, 1), end_date=datetime(2023, 1, 31)
        )
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        metric = ExperimentMeanMetric(
            source=ExperimentDataWarehouseNode(
                table_name=table_name,
                events_join_key="properties.$user_id",
                data_warehouse_join_key="userid",
                timestamp_field="ds",
                math=ExperimentMetricMathType.SUM,
                math_property="usage",
            ),
        )
        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )
        experiment.exposure_criteria = {"filterTestAccounts": False}
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        # Populate exposure events
        for variant, count in [("control", 7), ("test", 9)]:
            for i in range(count):
                _create_event(
                    team=self.team,
                    event="$feature_flag_called",
                    distinct_id=f"distinct_{variant}_{i}",
                    properties={
                        "$feature_flag_response": variant,
                        feature_flag_property: variant,
                        "$feature_flag": feature_flag.key,
                        "$user_id": f"user_{variant}_{i}",
                        "$group_0": "my_awesome_group",
                    },
                    timestamp=datetime(2023, 1, i + 1),
                )

        flush_persons_and_events()

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)
        with time_machine.travel("2023-01-31", tick=False):
            result = query_runner.calculate()

        assert result.variant_results is not None
        self.assertEqual(len(result.variant_results), 1)

        control_result = result.baseline
        assert control_result is not None
        test_result = result.variant_results[0]
        assert test_result is not None

        self.assertEqual(control_result.sum, 650)
        self.assertEqual(test_result.sum, 1150)
        self.assertEqual(control_result.number_of_samples, 7)
        self.assertEqual(test_result.number_of_samples, 9)

    @parameterized.expand(
        [
            [
                "person_properties",
                {
                    "key": "email",
                    "value": "@posthog.com",
                    "operator": "not_icontains",
                    "type": "person",
                },
                {
                    "control_absolute_exposure": 7,
                    "test_absolute_exposure": 9,
                },
            ],
            [
                "event_properties",
                {
                    "key": "$host",
                    "value": "^(localhost|127\\.0\\.0\\.1)($|:)",
                    "operator": "not_regex",
                    "type": "event",
                },
                {
                    "control_absolute_exposure": 7,
                    "test_absolute_exposure": 9,
                },
            ],
            [
                "feature_flags",
                {
                    "key": "$feature/flag_doesnt_exist",
                    "type": "event",
                    "value": ["test", "control"],
                    "operator": "exact",
                },
                {
                    "control_absolute_exposure": 0,
                    "test_absolute_exposure": 0,
                },
            ],
            [
                "cohort_static",
                {
                    "key": "id",
                    "type": "cohort",
                    # value is generated in the test
                    "value": None,
                    "operator": "exact",
                },
                {
                    "control_absolute_exposure": 3,
                    "test_absolute_exposure": 3,
                },
            ],
            [
                "cohort_dynamic",
                {
                    "key": "id",
                    "type": "cohort",
                    # value is generated in the test
                    "value": None,
                    "operator": "exact",
                },
                {
                    "control_absolute_exposure": 3,
                    "test_absolute_exposure": 3,
                },
            ],
            [
                "group",
                {
                    "key": "name",
                    "type": "group",
                    # Value is generated in the test
                    "value": None,
                    "operator": "exact",
                    "group_type_index": 0,
                },
                {
                    "control_absolute_exposure": 7,
                    "test_absolute_exposure": 9,
                },
            ],
            [
                "element",
                {
                    "key": "tag_name",
                    "type": "element",
                    "value": ["button"],
                    "operator": "exact",
                },
                {
                    "control_absolute_exposure": 0,
                    "test_absolute_exposure": 0,
                },
            ],
        ]
    )
    @snapshot_clickhouse_queries
    def test_query_runner_with_data_warehouse_internal_filters(self, name, filter: dict, filter_expected: dict):
        table_name = self.create_data_warehouse_table_with_usage()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2023, 1, 1),
            end_date=datetime(2023, 1, 31),
        )

        feature_flag_property = f"$feature/{feature_flag.key}"

        cohort = None
        if name == "cohort_static":
            cohort = Cohort.objects.create(
                team=self.team,
                name="cohort_static",
                is_static=True,
            )
            filter["value"] = cohort.pk
        elif name == "cohort_dynamic":
            cohort = Cohort.objects.create(
                team=self.team,
                name="cohort_dynamic",
                groups=[
                    {
                        "properties": [
                            {"key": "email", "operator": "not_icontains", "value": "@posthog.com", "type": "person"}
                        ]
                    }
                ],
            )
            filter["value"] = cohort.pk
        elif name == "group":
            create_group_type_mapping_without_created_at(
                team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
            )
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key="my_awesome_group",
                properties={"name": "Test Group"},
            )
            filter["value"] = ["Test Group"]

        self.team.test_account_filters = [filter]
        self.team.save()

        metric = ExperimentMeanMetric(
            source=ExperimentDataWarehouseNode(
                table_name=table_name,
                events_join_key="properties.$user_id",
                data_warehouse_join_key="userid",
                timestamp_field="ds",
                math=ExperimentMetricMathType.SUM,
                math_property="usage",
            ),
        )

        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )
        experiment.exposure_criteria = {"filterTestAccounts": True}
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        # Populate exposure events
        for variant, count in [("control", 7), ("test", 9)]:
            for i in range(count):
                _create_event(
                    team=self.team,
                    event="$feature_flag_called",
                    distinct_id=f"distinct_{variant}_{i}",
                    properties={
                        "$feature_flag_response": variant,
                        feature_flag_property: variant,
                        "$feature_flag": feature_flag.key,
                        "$user_id": f"user_{variant}_{i}",
                        "$group_0": "my_awesome_group",
                    },
                    timestamp=datetime(2023, 1, i + 1),
                )

        # Create more persons to provide statistical variance
        _create_person(
            team=self.team,
            distinct_ids=["distinct_control_0"],
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_control_1"],
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_control_2"],
        )

        _create_person(
            team=self.team,
            distinct_ids=["distinct_test_3"],
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_test_4"],
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_test_5"],
        )

        _create_person(
            team=self.team,
            distinct_ids=["internal_test_1"],
            properties={"email": "internal_test_1@posthog.com"},
        )
        # 10th exposure for 'test'
        # filtered out by "event_properties" , "person_properties", and "group"
        _create_event(
            team=self.team,
            event="$feature_flag_called",
            distinct_id="internal_test_1",
            properties={
                feature_flag_property: "test",
                "$feature_flag_response": "test",
                "$feature_flag": feature_flag.key,
                "$user_id": "internal_test_1",
                "$host": "127.0.0.1",
            },
            timestamp=datetime(2023, 1, 3),
        )

        flush_persons_and_events()

        if name == "cohort_static" and cohort:
            cohort.insert_users_by_list(
                [
                    "distinct_control_0",
                    "distinct_control_1",
                    "distinct_control_2",
                    "distinct_test_3",
                    "distinct_test_4",
                    "distinct_test_5",
                ]
            )
            self.assertEqual(count_cohort_members(cohort.team_id, cohort.id, consistency="strong"), 6)
        elif name == "cohort_dynamic" and cohort:
            cohort.calculate_people_ch(pending_version=0)

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)

        # Handle cases where filters result in no exposures
        if filter_expected["control_absolute_exposure"] == 0 and filter_expected["test_absolute_exposure"] == 0:
            result = query_runner.calculate()

            assert result.variant_results is not None
            self.assertEqual(len(result.variant_results), 1)

            control_result = result.baseline
            assert control_result is not None
            test_result = result.variant_results[0]
            assert test_result is not None

            self.assertEqual(control_result.number_of_samples, filter_expected["control_absolute_exposure"])
            self.assertEqual(test_result.number_of_samples, filter_expected["test_absolute_exposure"])

        else:
            with time_machine.travel("2023-01-07", tick=False):
                result = query_runner.calculate()

            assert result.variant_results is not None
            self.assertEqual(len(result.variant_results), 1)

            control_result = result.baseline
            assert control_result is not None
            test_result = result.variant_results[0]
            assert test_result is not None

            self.assertEqual(control_result.number_of_samples, filter_expected["control_absolute_exposure"])
            self.assertEqual(test_result.number_of_samples, filter_expected["test_absolute_exposure"])

        # Run the query again without filtering
        metric = ExperimentMeanMetric(
            source=ExperimentDataWarehouseNode(
                table_name=table_name,
                events_join_key="properties.$user_id",
                data_warehouse_join_key="userid",
                timestamp_field="ds",
                math=ExperimentMetricMathType.SUM,
                math_property="usage",
            ),
        )
        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )
        experiment.exposure_criteria = {"filterTestAccounts": False}
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)
        with time_machine.travel("2023-01-07", tick=False):
            result = query_runner.calculate()

        assert result.variant_results is not None
        self.assertEqual(len(result.variant_results), 1)

        control_result = result.baseline
        assert control_result is not None
        test_result = result.variant_results[0]
        assert test_result is not None

        self.assertEqual(control_result.number_of_samples, 7)
        self.assertEqual(test_result.number_of_samples, 10)

    @snapshot_clickhouse_queries
    def test_query_runner_with_data_warehouse_subscriptions_table(self):
        subscriptions_table_name = self.create_data_warehouse_table_with_subscriptions()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2023, 1, 1),
            end_date=datetime(2023, 1, 10),
        )

        feature_flag_property = f"$feature/{feature_flag.key}"

        metric = ExperimentMeanMetric(
            source=ExperimentDataWarehouseNode(
                table_name=subscriptions_table_name,
                events_join_key="person.properties.email",
                data_warehouse_join_key="subscription_customer.customer_email",
                timestamp_field="subscription_created_at",
            ),
        )

        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )

        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        # Populate exposure events
        for variant, count in [("control", 7), ("test", 9)]:
            for i in range(count):
                _create_event(
                    team=self.team,
                    event="$feature_flag_called",
                    distinct_id=f"user_{variant}_{i}",
                    properties={
                        "$feature_flag_response": variant,
                        feature_flag_property: variant,
                        "$feature_flag": feature_flag.key,
                    },
                    timestamp=datetime(2023, 1, i + 1),
                )

        _create_person(
            team=self.team,
            distinct_ids=["user_control_0"],
            properties={"email": "john.doe@example.com"},
        )

        _create_person(
            team=self.team,
            distinct_ids=["user_test_1"],
            properties={"email": "jane.doe@example.com"},
        )

        _create_person(
            team=self.team,
            distinct_ids=["user_test_2"],
            properties={"email": "john.smith@example.com"},
        )

        _create_person(
            team=self.team,
            distinct_ids=["user_test_3"],
            properties={"email": "jane.smith@example.com"},
        )

        flush_persons_and_events()

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)

        with time_machine.travel("2023-01-10", tick=False):
            result = query_runner.calculate()

        assert result.variant_results is not None
        self.assertEqual(len(result.variant_results), 1)

        control_result = result.baseline
        assert control_result is not None
        test_result = result.variant_results[0]
        assert test_result is not None

        self.assertEqual(control_result.sum, 1)
        self.assertEqual(test_result.sum, 3)
        self.assertEqual(control_result.number_of_samples, 7)
        self.assertEqual(test_result.number_of_samples, 9)

    @parameterized.expand(
        [
            [
                "single_property_filter",
                clean_entity_properties(
                    [{"key": "plan", "operator": "exact", "value": "premium", "type": "data_warehouse"}]
                ),
                {"control_count": 500, "test_count": 750},
            ],
            [
                "multiple_property_filters",
                clean_entity_properties(
                    [
                        {"key": "plan", "operator": "exact", "value": "premium", "type": "data_warehouse"},
                        {"key": "region", "operator": "exact", "value": "us-west", "type": "data_warehouse"},
                    ]
                ),
                {"control_count": 250, "test_count": 375},
            ],
            [
                "numeric_property_filter",
                clean_entity_properties([{"key": "usage", "operator": "gt", "value": 100, "type": "data_warehouse"}]),
                {"control_count": 500, "test_count": 1000},
            ],
            [
                "mixed_property_filters",
                clean_entity_properties(
                    [
                        {"key": "plan", "operator": "exact", "value": "premium", "type": "data_warehouse"},
                        {"key": "usage", "operator": "gt", "value": 50, "type": "data_warehouse"},
                    ]
                ),
                {"control_count": 500, "test_count": 750},
            ],
        ]
    )
    @snapshot_clickhouse_queries
    def test_query_runner_data_warehouse_metric_with_property_filters(self, name, properties, expected_results):
        """Test that data warehouse metrics properly apply property filters"""
        table_name = self.create_data_warehouse_table_with_usage()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag, start_date=datetime(2023, 1, 1), end_date=datetime(2023, 1, 31)
        )
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        metric = ExperimentMeanMetric(
            source=ExperimentDataWarehouseNode(
                table_name=table_name,
                events_join_key="properties.$user_id",
                data_warehouse_join_key="userid",
                timestamp_field="ds",
                math=ExperimentMetricMathType.SUM,
                math_property="usage",
                properties=properties,
            ),
        )

        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )

        experiment.exposure_criteria = {"filterTestAccounts": False}
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        # Populate exposure events
        for variant, count in [("control", 7), ("test", 9)]:
            for i in range(count):
                _create_event(
                    team=self.team,
                    event="$feature_flag_called",
                    distinct_id=f"distinct_{variant}_{i}",
                    properties={
                        "$feature_flag_response": variant,
                        feature_flag_property: variant,
                        "$feature_flag": feature_flag.key,
                        "$user_id": f"user_{variant}_{i}",
                    },
                    timestamp=datetime(2023, 1, i + 1),
                )

        flush_persons_and_events()

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)
        with time_machine.travel("2023-01-07", tick=False):
            result = query_runner.calculate()

        assert result.variant_results is not None
        self.assertEqual(len(result.variant_results), 1)

        control_result = result.baseline
        assert control_result is not None
        test_result = result.variant_results[0]
        assert test_result is not None

        self.assertEqual(control_result.sum, expected_results["control_count"])
        self.assertEqual(test_result.sum, expected_results["test_count"])
        self.assertEqual(control_result.number_of_samples, 7)
        self.assertEqual(test_result.number_of_samples, 9)

    @snapshot_clickhouse_queries
    def test_query_runner_data_warehouse_metric_with_fixed_properties(self):
        """Test that data warehouse metrics properly apply fixedProperties"""
        table_name = self.create_data_warehouse_table_with_usage()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag, start_date=datetime(2023, 1, 1), end_date=datetime(2023, 1, 31)
        )
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        metric = ExperimentMeanMetric(
            source=ExperimentDataWarehouseNode(
                table_name=table_name,
                events_join_key="properties.$user_id",
                data_warehouse_join_key="userid",
                timestamp_field="ds",
                math=ExperimentMetricMathType.SUM,
                math_property="usage",
                fixedProperties=clean_entity_properties(
                    [
                        {"key": "plan", "operator": "exact", "value": "premium", "type": "data_warehouse"},
                    ]
                ),
            ),
        )

        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )

        experiment.exposure_criteria = {"filterTestAccounts": False}
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        # Populate exposure events
        for variant, count in [("control", 7), ("test", 9)]:
            for i in range(count):
                _create_event(
                    team=self.team,
                    event="$feature_flag_called",
                    distinct_id=f"distinct_{variant}_{i}",
                    properties={
                        "$feature_flag_response": variant,
                        feature_flag_property: variant,
                        "$feature_flag": feature_flag.key,
                        "$user_id": f"user_{variant}_{i}",
                    },
                    timestamp=datetime(2023, 1, i + 1),
                )

        flush_persons_and_events()

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)
        with time_machine.travel("2023-01-07", tick=False):
            result = query_runner.calculate()

        assert result.variant_results is not None
        self.assertEqual(len(result.variant_results), 1)

        control_result = result.baseline
        assert control_result is not None
        test_result = result.variant_results[0]
        assert test_result is not None

        # Should filter to only premium plan usage
        self.assertEqual(control_result.sum, 500)
        self.assertEqual(test_result.sum, 750)
        self.assertEqual(control_result.number_of_samples, 7)
        self.assertEqual(test_result.number_of_samples, 9)

    @snapshot_clickhouse_queries
    def test_ratio_metric_with_different_join_keys(self):
        """Test ratio metric where numerator and denominator use different join keys"""
        usage_table = self.create_data_warehouse_table_with_usage()
        subscriptions_table = self.create_data_warehouse_table_with_subscriptions()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag, start_date=datetime(2023, 1, 1), end_date=datetime(2023, 1, 10)
        )
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        # Create a ratio metric with different join keys:
        # - Numerator: usage table joined via properties.$user_id -> userid
        # - Denominator: subscriptions table joined via person.properties.email -> subscription_customer.customer_email
        metric = ExperimentRatioMetric(
            numerator=ExperimentDataWarehouseNode(
                table_name=usage_table,
                events_join_key="properties.$user_id",
                data_warehouse_join_key="userid",
                timestamp_field="ds",
                math=ExperimentMetricMathType.SUM,
                math_property="usage",
            ),
            denominator=ExperimentDataWarehouseNode(
                table_name=subscriptions_table,
                events_join_key="person.properties.email",
                data_warehouse_join_key="subscription_customer.customer_email",
                timestamp_field="subscription_created_at",
                math=ExperimentMetricMathType.TOTAL,
                math_property=None,
            ),
        )

        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )

        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        # Populate exposure events
        # Control group
        for i in range(7):
            _create_event(
                team=self.team,
                event="$feature_flag_called",
                distinct_id=f"user_control_{i}",
                properties={
                    "$feature_flag_response": "control",
                    feature_flag_property: "control",
                    "$feature_flag": feature_flag.key,
                    "$user_id": f"user_control_{i}",
                },
                timestamp=datetime(2023, 1, i + 1),
            )

        # Test group
        for i in range(9):
            _create_event(
                team=self.team,
                event="$feature_flag_called",
                distinct_id=f"user_test_{i}",
                properties={
                    "$feature_flag_response": "test",
                    feature_flag_property: "test",
                    "$feature_flag": feature_flag.key,
                    "$user_id": f"user_test_{i}",
                },
                timestamp=datetime(2023, 1, i + 1),
            )

        # Create persons with emails for the denominator join
        _create_person(
            team=self.team,
            distinct_ids=["user_control_0"],
            properties={"email": "john.doe@example.com"},
        )

        _create_person(
            team=self.team,
            distinct_ids=["user_test_1"],
            properties={"email": "jane.doe@example.com"},
        )

        _create_person(
            team=self.team,
            distinct_ids=["user_test_2"],
            properties={"email": "john.smith@example.com"},
        )

        _create_person(
            team=self.team,
            distinct_ids=["user_test_3"],
            properties={"email": "jane.smith@example.com"},
        )

        flush_persons_and_events()

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)

        with time_machine.travel("2023-01-10", tick=False):
            result = query_runner.calculate()

        assert result.variant_results is not None
        self.assertEqual(len(result.variant_results), 1)

        control_result = result.baseline
        assert control_result is not None
        test_result = result.variant_results[0]
        assert test_result is not None

        # Verify that the ratio metric has both numerator and denominator values
        # Numerator: sum of usage from usage table
        self.assertIsNotNone(control_result.sum)
        self.assertIsNotNone(test_result.sum)

        # Denominator: count of subscriptions from subscriptions table
        self.assertIsNotNone(control_result.denominator_sum)
        self.assertIsNotNone(test_result.denominator_sum)

        # Verify ratio-specific statistical fields
        self.assertIsNotNone(control_result.denominator_sum_squares)
        self.assertIsNotNone(test_result.denominator_sum_squares)
        self.assertIsNotNone(control_result.numerator_denominator_sum_product)
        self.assertIsNotNone(test_result.numerator_denominator_sum_product)

        # The test validates that queries with different join keys execute successfully
        # and produce ratio metric results with all required statistical fields

    @parameterized.expand(
        [
            # name, metric_factory, persons_on_events_mode, resolve_precomputed_persons, expected (samples, sum)
            (
                "mean_poe_disabled",
                lambda source: ExperimentMeanMetric(source=source),
                PersonsOnEventsMode.DISABLED,
                False,
                {"control": (4, 35), "test": (5, 120)},
            ),
            (
                "mean_poe_with_overrides",
                lambda source: ExperimentMeanMetric(source=source),
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
                False,
                {"control": (4, 35), "test": (5, 120)},
            ),
            (
                "mean_resolving_precomputed_persons",
                lambda source: ExperimentMeanMetric(source=source),
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
                True,
                {"control": (4, 35), "test": (5, 120)},
            ),
            (
                "funnel_poe_disabled",
                lambda source: ExperimentFunnelMetric(series=[source]),
                PersonsOnEventsMode.DISABLED,
                False,
                {"control": (4, 2), "test": (5, 3)},
            ),
            (
                "funnel_poe_with_overrides",
                lambda source: ExperimentFunnelMetric(series=[source]),
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
                False,
                {"control": (4, 2), "test": (5, 3)},
            ),
        ]
    )
    def test_metric_joined_on_person_id_reads_precomputed_exposures(
        self, _name, metric_factory, mode, resolve_precomputed_persons, expected
    ):
        self.team.modifiers = {"personsOnEventsMode": mode}
        self.team.save()
        self.enterContext(
            patch(
                "products.experiments.backend.hogql_queries.experiment_query_builder.precompute_person_resolution_enabled",
                return_value=resolve_precomputed_persons,
            )
        )
        table_name = self.create_data_warehouse_table_with_person_usage()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag, start_date=datetime(2023, 1, 1), end_date=datetime(2023, 1, 10)
        )
        metric = metric_factory(
            ExperimentDataWarehouseNode(
                table_name=table_name,
                events_join_key="person_id",
                data_warehouse_join_key="posthog_person_id",
                timestamp_field="ds",
                math=ExperimentMetricMathType.SUM,
                math_property="usage",
            )
        )
        experiment.exposure_criteria = {"filterTestAccounts": False}
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        def expose(distinct_id: str, variant: str, day: int) -> None:
            _create_event(
                team=self.team,
                event="$feature_flag_called",
                distinct_id=distinct_id,
                properties={
                    "$feature_flag_response": variant,
                    f"$feature/{feature_flag.key}": variant,
                    "$feature_flag": feature_flag.key,
                },
                timestamp=datetime(2023, 1, day, 12, 0, tzinfo=UTC),
            )

        # The UUIDs match the posthog_person_id column of person_usage.csv.
        for variant, prefix, count in (("control", "1", 4), ("test", "2", 5)):
            for i in range(count):
                _create_person(
                    team_id=self.team.pk,
                    uuid=f"00000000-0000-4000-8000-0000000000{prefix}{i}",
                    distinct_ids=[f"{variant}_{i}", f"{variant}_{i}_anonymous"],
                )
                expose(f"{variant}_{i}", variant, day=2)
        # A second distinct id of the same person, exposed later, must not add an entity.
        expose("test_0_anonymous", "test", day=3)
        _create_person(team_id=self.team.pk, uuid="00000000-0000-4000-8000-000000000030", distinct_ids=["unexposed"])
        flush_persons_and_events()

        def variant_stats(use_precomputation: bool) -> dict[str, tuple[int, float]]:
            if use_precomputation:
                self._enable_precomputation()
            else:
                self._disable_precomputation()
            query = ExperimentQuery(experiment_id=experiment.id, kind="ExperimentQuery", metric=metric)
            result = cast(ExperimentQueryResponse, ExperimentQueryRunner(query=query, team=self.team).calculate())
            assert result.is_precomputed is use_precomputation
            assert result.baseline is not None and result.variant_results is not None
            return {
                variant.key: (variant.number_of_samples, variant.sum)
                for variant in (result.baseline, *result.variant_results)
            }

        assert variant_stats(use_precomputation=False) == variant_stats(use_precomputation=True) == expected

    @parameterized.expand(
        [
            [
                "mean_metric",
                lambda usage_table, subscriptions_table: ExperimentMeanMetric(
                    source=ExperimentDataWarehouseNode(
                        table_name=usage_table,
                        events_join_key="properties.$user_id",
                        data_warehouse_join_key="userid",
                        timestamp_field="ds",
                        math=ExperimentMetricMathType.TOTAL,
                        math_property=None,
                    ),
                ),
                datetime(2023, 1, 31),
                {"control_sum": 6, "test_sum": 7, "control_samples": 7, "test_samples": 9},
            ],
            [
                "ratio_metric",
                lambda usage_table, subscriptions_table: ExperimentRatioMetric(
                    numerator=ExperimentDataWarehouseNode(
                        table_name=usage_table,
                        events_join_key="properties.$user_id",
                        data_warehouse_join_key="userid",
                        timestamp_field="ds",
                        math=ExperimentMetricMathType.SUM,
                        math_property="usage",
                    ),
                    denominator=ExperimentDataWarehouseNode(
                        table_name=subscriptions_table,
                        events_join_key="person.properties.email",
                        data_warehouse_join_key="subscription_customer.customer_email",
                        timestamp_field="subscription_created_at",
                        math=ExperimentMetricMathType.TOTAL,
                        math_property=None,
                    ),
                ),
                datetime(2023, 1, 10),
                {
                    "control_sum": 650,
                    "test_sum": 1150,
                    "control_samples": 7,
                    "test_samples": 9,
                    "control_denominator": 1,
                    "test_denominator": 3,
                },
            ],
        ]
    )
    @snapshot_clickhouse_queries
    def test_data_warehouse_metric_skips_precomputation(self, name, metric_factory, end_date, expected):
        """A data warehouse metric that doesn't join on person_id skips precomputation even when enabled"""
        usage_table = self.create_data_warehouse_table_with_usage()
        subscriptions_table = self.create_data_warehouse_table_with_subscriptions()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag, start_date=datetime(2023, 1, 1), end_date=end_date
        )

        # Enable precomputation
        self._enable_precomputation()
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        metric = metric_factory(usage_table, subscriptions_table)
        experiment_query = ExperimentQuery(
            experiment_id=experiment.id,
            kind="ExperimentQuery",
            metric=metric,
        )
        experiment.exposure_criteria = {"filterTestAccounts": False}
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        # Populate exposure events
        for variant, count in [("control", 7), ("test", 9)]:
            for i in range(count):
                _create_event(
                    team=self.team,
                    event="$feature_flag_called",
                    distinct_id=f"user_{variant}_{i}",
                    properties={
                        "$feature_flag_response": variant,
                        feature_flag_property: variant,
                        "$feature_flag": feature_flag.key,
                        "$user_id": f"user_{variant}_{i}",
                    },
                    timestamp=datetime(2023, 1, i + 1),
                )

        # Create persons for ratio metric denominator
        if name == "ratio_metric":
            _create_person(
                team=self.team,
                distinct_ids=["user_control_0"],
                properties={"email": "john.doe@example.com"},
            )
            _create_person(
                team=self.team,
                distinct_ids=["user_test_1"],
                properties={"email": "jane.doe@example.com"},
            )
            _create_person(
                team=self.team,
                distinct_ids=["user_test_2"],
                properties={"email": "john.smith@example.com"},
            )
            _create_person(
                team=self.team,
                distinct_ids=["user_test_3"],
                properties={"email": "jane.smith@example.com"},
            )

        flush_persons_and_events()

        query_runner = ExperimentQueryRunner(query=experiment_query, team=self.team)
        with time_machine.travel(end_date, tick=False):
            result = query_runner.calculate()

        # Verify that precomputation was NOT used
        self.assertFalse(result.is_precomputed)

        # Verify results are still correct
        assert result.variant_results is not None
        self.assertEqual(len(result.variant_results), 1)

        control_result = result.baseline
        assert control_result is not None
        test_result = result.variant_results[0]
        assert test_result is not None

        # Assert exact values
        self.assertEqual(control_result.sum, expected["control_sum"])
        self.assertEqual(test_result.sum, expected["test_sum"])
        self.assertEqual(control_result.number_of_samples, expected["control_samples"])
        self.assertEqual(test_result.number_of_samples, expected["test_samples"])

        # Additional assertions for ratio metrics
        if "control_denominator" in expected:
            self.assertEqual(control_result.denominator_sum, expected["control_denominator"])
            self.assertEqual(test_result.denominator_sum, expected["test_denominator"])
